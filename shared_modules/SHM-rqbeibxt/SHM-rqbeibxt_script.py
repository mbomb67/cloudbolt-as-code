"""
Shared module: rosa_machine_pools

Everything the Red Hat OpenShift on AWS (ROSA Classic) content shares: a
client for the Red Hat OpenShift Cluster Manager (OCM) API, the parameter
values discovery stores for a cluster and for each machine pool, and the power
schedule engine that scales a machine pool to zero nodes and back. ROSA has no
cluster stop (Red Hat ended hibernation), so a machine pool is scaled instead;
the OpenShift Virtualization virtual machines on its nodes are stopped first
and started again once a node is back.

  OCMClient                      the OCM REST API (clusters, machine pools)
  cluster_values / pool_values   parameter dicts for discovery
  converge                       one non-blocking step of a pool toward on or off
  run_transition                 converge in a loop (the manual action)
  scheduled_pools / apply_schedules / power_schedule_status
                                 the recurring job and what a UI shows

Import from plugins as::

    from shared_modules import rosa_machine_pools

Shared-module code is cached by the running CloudBolt process: after changing
this file and syncing, restart CloudBolt for the change to take effect.
"""

import json
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import requests

from common.methods import set_progress
from infrastructure.models import CustomField
from shared_modules.openshift_landing_zone import LandingZoneError, OpenShiftLandingZoneClient
from utilities.helpers import get_ssl_verification
from utilities.logger import ThreadLogger

logger = ThreadLogger(__name__)

CONNECTION_INFO_NAME = "Red Hat OpenShift Cluster Manager"
CLUSTER_RESOURCE_TYPE = "openshift_cluster"
POOL_RESOURCE_TYPE = "openshift_machine_pool"
RESOURCE_IDENTIFIER = "rosa_ocm_href"
RECURRING_JOB_NAME = "Scale OpenShift Machine Pools on Power Schedule"
ACTION_NAME = "Start or Stop OpenShift Machine Pool"

OCM_BASE_URL = "https://api.openshift.com"
SSO_TOKEN_URL = "https://sso.redhat.com/auth/realms/redhat-external/protocol/openid-connect/token"
# (connect, read) seconds on every outbound call.
REQUEST_TIMEOUT = (10, 60)
PAGE_SIZE = 100
POLL_SECONDS = 20

MACHINE_API_PATH = "/apis/machine.openshift.io/v1beta1/namespaces/openshift-machine-api/machines"
MACHINE_TYPE_LABEL = "machine.openshift.io/cluster-api-machine-type"
VMI_PATH = "/apis/kubevirt.io/v1/virtualmachineinstances"
KVM_DEVICE = "devices.kubevirt.io/kvm"
MERGE_PATCH = {"Content-Type": "application/merge-patch+json"}


class RosaError(Exception):
    """
    Raised with a message an operator can act on. ``partial`` is True when
    the failing converge call had already changed something (saved or halted
    VMs, changed the node count), so a transition is under way.
    """

    def __init__(self, *args, partial=False):
        super().__init__(*args)
        self.partial = partial


# ---------------------------------------------------------------------------
# Power schedule: pure schedule maths (no Django)
# ---------------------------------------------------------------------------
# The schedule maths below (schedule_events through _iso) is a deliberate copy
# of shared_modules/SHM-afng2znd (gke_power_schedule), which is itself a copy
# of SHM-uj1izdsm (eks_nodegroups), kept separate on purpose so the content
# of each cloud does not depend on another. It is a candidate for one shared
# schedule module later.
#
# A schedule is plain lists of (day_of_week, hour, time_slot) for "on" and
# "off", day_of_week 0 = Monday .. 6 = Sunday, read in an IANA time zone, the
# way CloudBolt's ScheduledTime rows hold it. Wall-clock times are converted
# to UTC with zoneinfo, so a daylight-saving change moves the UTC instant and
# not the local time. A local time that does not exist (the spring-forward
# hour) lands one hour later; an ambiguous one (the fall-back hour) takes its
# first occurrence.

LOOKBACK_DAYS = 8
LOOKAHEAD_DAYS = 8


def schedule_events(on_times, off_times, tz_name, now_utc):
    """
    Every scheduled transition from LOOKBACK_DAYS before to LOOKAHEAD_DAYS
    after now_utc, as a list of (utc datetime, "on" or "off") sorted by time.
    now_utc must be timezone-aware.
    """
    tz = ZoneInfo(tz_name)
    first_day = now_utc.astimezone(tz).date() - timedelta(days=LOOKBACK_DAYS)
    events = []
    for offset in range(LOOKBACK_DAYS + LOOKAHEAD_DAYS + 1):
        day = first_day + timedelta(days=offset)
        for kind, times in (("on", on_times), ("off", off_times)):
            for day_of_week, hour, slot in times:
                if int(day_of_week) != day.weekday():
                    continue
                local = datetime(day.year, day.month, day.day, int(hour), int(slot), tzinfo=tz)
                events.append((local.astimezone(timezone.utc), kind))
    events.sort()
    return events


def boundary_from_times(on_times, off_times, tz_name, now_utc):
    """
    The most recent transition at or before now_utc as ("on" or "off", utc
    datetime), or None when there are no times. When an on and an off share an
    instant, "on" wins (a cluster is not shut down by a clash).
    """
    past = [e for e in schedule_events(on_times, off_times, tz_name, now_utc) if e[0] <= now_utc]
    if not past:
        return None
    when, kind = past[-1]
    return kind, when


def next_boundary_from_times(on_times, off_times, tz_name, now_utc):
    """The next transition after now_utc as ("on" or "off", utc datetime), or None."""
    future = [e for e in schedule_events(on_times, off_times, tz_name, now_utc) if e[0] > now_utc]
    if not future:
        return None
    when, kind = future[0]
    return kind, when


# ---------------------------------------------------------------------------

def schedule_times(resource):
    """(on_times, off_times, tz_name) of the resource's power schedule, times as (day, hour, slot)."""
    on_rows = list(resource.power_on_scheduled_times.all())
    off_rows = list(resource.power_off_scheduled_times.all())
    on_times = [(r.day_of_week, r.hour, r.time_slot) for r in on_rows]
    off_times = [(r.day_of_week, r.hour, r.time_slot) for r in off_rows]
    rows = on_rows or off_rows
    tz_name = rows[0].timezone if rows else None
    return on_times, off_times, tz_name


def schedule_boundary(resource, now_utc):
    """
    The most recent scheduled transition at or before now_utc (aware UTC) on
    the resource's power schedule: ("on" or "off", utc datetime), or None when
    it has no power schedule.
    """
    on_times, off_times, tz_name = schedule_times(resource)
    if not tz_name:
        return None
    return boundary_from_times(on_times, off_times, tz_name, now_utc)


def next_boundary(resource, now_utc):
    """The next scheduled transition after now_utc: ("on" or "off", utc datetime), or None."""
    on_times, off_times, tz_name = schedule_times(resource)
    if not tz_name:
        return None
    return next_boundary_from_times(on_times, off_times, tz_name, now_utc)


def _iso(when):
    return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# Power schedule: parameters on the machine pool resource
# ---------------------------------------------------------------------------

# A boundary is acted on only while it is at most this old, so a schedule set
# in the evening does not shut a pool down at once, and a missed tick is still
# caught by the next one.
MAX_BOUNDARY_AGE = timedelta(minutes=60)
# A stopping or starting state the job keeps continuing (no boundary due) is
# given up on after this long, and becomes STATE_STOP_FAILED / STATE_START_FAILED.
MAX_TRANSITION_AGE = timedelta(hours=3)
STATE_STOP_FAILED = "stop failed"
STATE_START_FAILED = "start failed"

SCHEDULE_STATE_FIELD = "rosa_schedule_state"
SCHEDULE_LAST_APPLIED_FIELD = "rosa_schedule_last_applied"
SAVED_REPLICAS_FIELD = "rosa_schedule_saved_replicas"
SAVED_VMS_FIELD = "rosa_schedule_saved_vms"
TRANSITION_STARTED_FIELD = "rosa_schedule_transition_started"
POOL_REPLICAS_FIELD = "rosa_pool_replicas"

SCHEDULE_FIELDS = [
    (
        SCHEDULE_STATE_FIELD,
        "Power Schedule State",
        "STR",
        "on when the machine pool runs at its normal size, off when it was scaled to zero, "
        "stopping or starting while a change is in progress.",
    ),
    (
        SCHEDULE_LAST_APPLIED_FIELD,
        "Power Schedule Last Applied",
        "STR",
        "UTC time of the scheduled on or off the power schedule engine last applied.",
    ),
    (
        TRANSITION_STARTED_FIELD,
        "Power Schedule Transition Started",
        "STR",
        "UTC time the current stopping or starting change began; the job gives up on it after 3 hours.",
    ),
    (
        SAVED_REPLICAS_FIELD,
        "Power Schedule Saved Nodes",
        "STR",
        "Node count saved when the machine pool was scaled to zero, restored at the next on.",
    ),
    (
        SAVED_VMS_FIELD,
        "Power Schedule Saved VMs",
        "TXT",
        "Virtual machines stopped before the machine pool was scaled to zero, as JSON, "
        "started again at the next on.",
    ),
]


def ensure_schedule_fields():
    """Create the power schedule parameters on first use; visible, not order inputs."""
    for name, label, cf_type, description in SCHEDULE_FIELDS:
        CustomField.objects.get_or_create(
            name=name,
            defaults={
                "label": label,
                "type": cf_type,
                "description": description,
                "required": False,
                "show_as_attribute": True,
                "show_on_servers": False,
            },
        )


def _store(resource, **values):
    """
    Write power schedule parameters to the resource. A custom field value is
    its own database row attached to the resource, so no model save is needed
    (common/mixins.py, set_value_for_custom_field); saving the Resource here
    would rewrite every column from a copy that may be minutes old and could
    undo an edit or delete made meanwhile.
    """
    ensure_schedule_fields()
    for name, value in values.items():
        resource.set_value_for_custom_field(name, value)


def _values(resource):
    return resource.get_cf_values_as_dict()


def load_saved_vms(values):
    """The saved VM list from a pool's parameter values: [{"namespace", "name", "run_strategy"}]; [] when unreadable."""
    raw = values.get(SAVED_VMS_FIELD)
    if not raw:
        return []
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return []
    out = []
    for item in data if isinstance(data, list) else []:
        if isinstance(item, dict) and item.get("namespace") and item.get("name"):
            out.append({
                "namespace": item["namespace"],
                "name": item["name"],
                "run_strategy": item.get("run_strategy") or "Always",
            })
    return out


def load_saved_replicas(values):
    """The saved node count as an int, or None."""
    raw = values.get(SAVED_REPLICAS_FIELD)
    try:
        number = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _store_saved_vms(pool_resource, saved):
    _store(pool_resource, **{SAVED_VMS_FIELD: json.dumps(saved)})


# ---------------------------------------------------------------------------
# OCM client
# ---------------------------------------------------------------------------

def _reason(resp):
    """OCM's error text: the ``reason`` of its JSON error, else the start of the body."""
    try:
        data = resp.json()
        if isinstance(data, dict):
            text = data.get("reason") or data.get("error_description") or data.get("error")
            if text:
                return str(text)[:300]
    except ValueError:
        pass
    return (resp.text or "")[:300]


class OCMClient:
    """
    Red Hat OpenShift Cluster Manager API client. Authenticates with a service
    account (client credentials) or an offline token and reuses the access
    token until 60 seconds before it expires.
    """

    def __init__(self, client_id, secret, base_url=OCM_BASE_URL):
        # client_id empty: ``secret`` is an offline token.
        self.client_id = client_id or ""
        self._secret = secret
        self.base_url = base_url.rstrip("/")
        self._token = None
        self._expires = 0

    @classmethod
    def from_connection(cls):
        """Build the client from the ConnectionInfo named CONNECTION_INFO_NAME."""
        from utilities.models import ConnectionInfo

        conn = ConnectionInfo.objects.filter(name=CONNECTION_INFO_NAME).first()
        if conn is None:
            raise RosaError(
                f"No connection info named '{CONNECTION_INFO_NAME}'. Create it in Admin > Connection Info "
                "with the Red Hat service account client ID as Username and its client secret as Password "
                "(or leave Username empty and enter an offline token as Password)."
            )
        if not conn.password:
            raise RosaError(
                f"Connection info '{CONNECTION_INFO_NAME}' has no password. Enter the service account client "
                "secret (with the client ID as Username) or an offline token (Username empty)."
            )
        return cls(conn.username, conn.password)

    def _access_token(self):
        if self._token and time.time() < self._expires - 60:
            return self._token
        if self.client_id:
            data = {
                "grant_type": "client_credentials",
                "client_id": self.client_id,
                "client_secret": self._secret,
                "scope": "openid",
            }
        else:
            data = {"grant_type": "refresh_token", "client_id": "cloud-services", "refresh_token": self._secret}
        # https://github.com/openshift-online/ocm-sdk-go/blob/main/authentication/transport_wrapper.go
        try:
            resp = requests.post(SSO_TOKEN_URL, data=data, timeout=REQUEST_TIMEOUT, verify=get_ssl_verification())
        except requests.exceptions.RequestException as exc:
            raise RosaError(f"Could not reach the Red Hat SSO token endpoint: {type(exc).__name__}") from exc
        if not resp.ok:
            raise RosaError(
                f"Red Hat SSO refused the credentials in '{CONNECTION_INFO_NAME}' "
                f"(HTTP {resp.status_code}): {_reason(resp)}"
            )
        try:
            body = resp.json()
            token = body["access_token"]
        except (ValueError, KeyError, TypeError) as exc:
            raise RosaError("Red Hat SSO answered without an access token") from exc
        self._token = token
        self._expires = time.time() + float(body.get("expires_in") or 300)
        return token

    def _request(self, method, path, params=None, body=None, allow_404=False):
        """Issue an OCM call; the parsed JSON, or None on 404 when allow_404."""
        url = f"{self.base_url}/{path.lstrip('/')}"
        headers = {"Authorization": f"Bearer {self._access_token()}", "Accept": "application/json"}
        try:
            # https://github.com/openshift-online/ocm-api-model/blob/main/model/clusters_mgmt/v1/clusters_resource.model
            # https://github.com/openshift-online/ocm-api-model/blob/main/model/clusters_mgmt/v1/machine_pools_resource.model
            # https://github.com/openshift-online/ocm-api-model/blob/main/model/clusters_mgmt/v1/machine_pool_resource.model
            resp = requests.request(
                method, url, params=params, json=body, headers=headers,
                timeout=REQUEST_TIMEOUT, verify=get_ssl_verification(),
            )
        except requests.exceptions.RequestException as exc:
            raise RosaError(f"{method} {path} could not reach OCM: {type(exc).__name__}") from exc
        if resp.status_code == 404 and allow_404:
            return None
        if not resp.ok:
            raise RosaError(f"OCM {method} {path} failed (HTTP {resp.status_code}): {_reason(resp)}")
        try:
            return resp.json()
        except ValueError as exc:
            raise RosaError(f"OCM {method} {path} did not return JSON") from exc

    def _list(self, path):
        items, page = [], 1
        while True:
            data = self._request("GET", path, params={"page": page, "size": PAGE_SIZE}) or {}
            got = data.get("items") or []
            items.extend(got)
            if len(got) < PAGE_SIZE or len(items) >= int(data.get("total") or 0):
                return items
            page += 1

    def list_clusters(self):
        """ROSA Classic clusters only (not ROSA with hosted control planes, not other products)."""
        out = []
        for cluster in self._list("/api/clusters_mgmt/v1/clusters"):
            if (cluster.get("product") or {}).get("id") != "rosa":
                continue
            if (cluster.get("hypershift") or {}).get("enabled"):
                continue
            out.append(cluster)
        return out

    def list_machine_pools(self, cluster_id):
        return self._list(f"/api/clusters_mgmt/v1/clusters/{cluster_id}/machine_pools")

    def get_machine_pool(self, cluster_id, pool_id):
        """The machine pool, or None when OCM answers 404."""
        return self._request(
            "GET", f"/api/clusters_mgmt/v1/clusters/{cluster_id}/machine_pools/{pool_id}", allow_404=True)

    def set_replicas(self, cluster_id, pool_id, replicas):
        """PATCH the pool's node count; returns the updated pool."""
        return self._request(
            "PATCH", f"/api/clusters_mgmt/v1/clusters/{cluster_id}/machine_pools/{pool_id}",
            body={"replicas": int(replicas)})

    def exists(self, href):
        """False only when a GET of ``href`` answers 404; True on 200; anything else raises."""
        return self._request("GET", href, allow_404=True) is not None


# ---------------------------------------------------------------------------
# Parameter values and lookups
# ---------------------------------------------------------------------------

def _clean(values):
    return {k: v for k, v in values.items() if v is not None and v != ""}


def find_handler(api_url):
    """The OpenShift Virtualization handler whose "api." + ip is the host of ``api_url``, or None; never raises."""
    try:
        from resourcehandlers.ovirt.models import OVirtHandler

        host = (urlparse(api_url or "").hostname or "").lower()
        if not host:
            return None
        for handler in OVirtHandler.objects.all():
            ip = str(getattr(handler, "ip", "") or "").strip().lower()
            if ip and "api." + ip == host:
                return handler
    except Exception as err:  # noqa: BLE001 - discovery must not fail on a lookup
        logger.warning(f"could not match a resource handler to {api_url}: {err}")
    return None


def cluster_values(cluster):
    """The parameter dict of a cluster resource from an OCM cluster JSON; empty values dropped."""
    api_url = (cluster.get("api") or {}).get("url")
    handler = find_handler(api_url)
    return _clean({
        RESOURCE_IDENTIFIER: cluster.get("href"),
        "rosa_cluster_id": cluster.get("id"),
        "rosa_cluster_name": cluster.get("name"),
        "rosa_cluster_state": cluster.get("state"),
        "rosa_openshift_version": cluster.get("openshift_version"),
        "rosa_region": (cluster.get("region") or {}).get("id"),
        "rosa_api_url": api_url,
        "rosa_console_url": (cluster.get("console") or {}).get("url"),
        "rosa_infra_id": cluster.get("infra_id"),
        "rosa_multi_az": "yes" if cluster.get("multi_az") else "no",
        "rosa_rh_id": getattr(handler, "id", None) if handler is not None else None,
    })


def pool_values(pool):
    """The parameter dict of a machine pool resource from an OCM machine pool JSON; empty values dropped."""
    autoscaling = pool.get("autoscaling") or {}
    if autoscaling:
        mode = f"{autoscaling.get('min_replicas')}-{autoscaling.get('max_replicas')}"
        replicas = autoscaling.get("min_replicas")
    else:
        mode = "off"
        replicas = pool.get("replicas")
    taints = ",".join(
        f"{t.get('key')}={t.get('value') or ''}:{t.get('effect')}" for t in (pool.get("taints") or []))
    return _clean({
        RESOURCE_IDENTIFIER: pool.get("href"),
        "rosa_pool_id": pool.get("id"),
        "rosa_pool_instance_type": pool.get("instance_type"),
        POOL_REPLICAS_FIELD: replicas,
        "rosa_pool_autoscaling": mode,
        "rosa_pool_availability_zones": ",".join(pool.get("availability_zones") or []),
        "rosa_pool_taints": taints,
    })


def pool_resource_type():
    """The OpenShift Machine Pool resource type, created on first use."""
    from resources.models import ResourceType

    rt, _ = ResourceType.objects.get_or_create(
        name=POOL_RESOURCE_TYPE,
        defaults={
            "label": "OpenShift Machine Pool",
            "plural_label": "OpenShift Machine Pools",
            "icon": "fas fa-server",
        },
    )
    return rt


def pool_target(pool_resource):
    """(cluster resource, OCM cluster id, machine pool id) of a machine pool resource."""
    rtype = getattr(getattr(pool_resource, "resource_type", None), "name", None)
    if rtype != POOL_RESOURCE_TYPE:
        raise RosaError(f"'{pool_resource.name}' is not an OpenShift machine pool.")
    cluster = getattr(pool_resource, "parent_resource", None)
    if cluster is None:
        raise RosaError(f"Machine pool '{pool_resource.name}' has no parent cluster resource; run discovery.")
    pool_id = _values(pool_resource).get("rosa_pool_id")
    cluster_id = _values(cluster).get("rosa_cluster_id")
    if not pool_id or not cluster_id:
        raise RosaError(
            f"Machine pool '{pool_resource.name}' has no OCM cluster or pool ID; run discovery to refresh it.")
    return cluster, cluster_id, pool_id


def _handler_id(cluster_resource):
    return _values(cluster_resource).get("rosa_rh_id") or None


def kube_client(cluster_resource):
    """A Kubernetes client for the cluster through its matching OpenShift Virtualization handler."""
    rh_id = _handler_id(cluster_resource)
    if not rh_id:
        raise RosaError(
            f"No OpenShift Virtualization resource handler matches cluster '{cluster_resource.name}'. "
            "Add one for the cluster's API address in Admin > Resource Handlers, then run discovery again."
        )
    from resourcehandlers.ovirt.models import OVirtHandler

    handler = OVirtHandler.objects.filter(id=rh_id).first()
    if handler is None:
        raise RosaError(
            f"The OpenShift Virtualization resource handler (id {rh_id}) of cluster "
            f"'{cluster_resource.name}' no longer exists; run discovery again."
        )
    try:
        return OpenShiftLandingZoneClient.from_handler(handler.cast())
    except LandingZoneError as exc:
        raise RosaError(str(exc)) from exc


# ---------------------------------------------------------------------------
# Pure decisions: what the next step is, given live state
# ---------------------------------------------------------------------------

def run_strategy_of(vm):
    """A VirtualMachine's run strategy; the deprecated spec.running true with no strategy is Always."""
    spec = (vm or {}).get("spec") or {}
    if spec.get("runStrategy"):
        return spec["runStrategy"]
    return "Always" if spec.get("running") else "Halted"


def machine_node_names(machines):
    """Node names of the machines that have one (status.nodeRef.name)."""
    out = []
    for machine in machines or []:
        name = (((machine.get("status") or {}).get("nodeRef")) or {}).get("name")
        if name:
            out.append(name)
    return out


def vmi_owner(vmi):
    """The VirtualMachine name that owns an instance, or None for a standalone one."""
    for ref in (vmi.get("metadata") or {}).get("ownerReferences") or []:
        if ref.get("kind") == "VirtualMachine":
            return ref.get("name")
    return None


def vmis_on_nodes(vmis, nodes):
    """The VM instances scheduled on one of ``nodes``."""
    nodes = set(nodes)
    return [v for v in vmis or [] if (v.get("status") or {}).get("nodeName") in nodes]


def node_ready_for_vms(node):
    """
    True when the node is Ready, schedulable (not cordoned, no
    node.kubernetes.io/unschedulable taint) and advertises KVM devices.
    https://kubernetes.io/docs/reference/kubernetes-api/cluster-resources/node-v1/
    KubeVirt advertises devices.kubevirt.io/kvm as a Kubernetes quantity that
    is commonly rendered "1k", so it is VM capable when present, non-empty and not "0".
    """
    node = node or {}
    status = node.get("status") or {}
    spec = node.get("spec") or {}
    ready = any(c.get("type") == "Ready" and c.get("status") == "True" for c in status.get("conditions") or [])
    if spec.get("unschedulable"):
        return False
    if any(t.get("key") == "node.kubernetes.io/unschedulable" for t in spec.get("taints") or []):
        return False
    kvm = str((status.get("allocatable") or {}).get(KVM_DEVICE) or "").strip()
    return ready and kvm not in ("", "0")


def merge_saved_vms(existing, found):
    """
    Merge freshly read VMs into the saved list, keyed by namespace/name. An
    existing entry keeps its saved run strategy; a new one is added unless it
    is already Halted (nothing to bring back). ``found`` is
    [{"namespace","name","run_strategy"}].
    """
    merged = {(e["namespace"], e["name"]): dict(e) for e in existing}
    for entry in found:
        key = (entry["namespace"], entry["name"])
        if key in merged or entry["run_strategy"] == "Halted":
            continue
        merged[key] = dict(entry)
    return list(merged.values())


def next_off_step(replicas, nodes, vmis):
    """
    What a pool needs to go off, from its replicas, its node names and the VM
    instances on those nodes. Returns ("done", None), ("refuse", vmi_name),
    ("stop_vms", [VMI dicts]) or ("scale", None).
    """
    if replicas == 0 and not nodes:
        return ("done", None)
    for vmi in vmis:
        if vmi_owner(vmi) is None:
            meta = vmi.get("metadata") or {}
            return ("refuse", f"{meta.get('namespace')}/{meta.get('name')}")
    if vmis:
        return ("stop_vms", vmis)
    if replicas > 0:
        return ("scale", None)
    return ("done", None)


def next_on_step(replicas, saved_replicas, default_replicas, saved_vms, explicit=None):
    """
    What a pool needs to go on. Returns ("done", None), ("scale", target) or
    ("restore", None). The target of a pool at 0 is the explicit count when
    given, else the saved count, else the default.
    """
    if replicas == 0:
        target = explicit or saved_replicas or default_replicas
        if not target:
            return ("done", None)
        return ("scale", int(target))
    if not saved_vms:
        return ("done", None)
    return ("restore", None)


# ---------------------------------------------------------------------------
# Transitions: converge
# ---------------------------------------------------------------------------

def _vm_path(namespace, name):
    # https://kubevirt.io/api-reference/
    return f"/apis/kubevirt.io/v1/namespaces/{namespace}/virtualmachines/{name}"


def _mark_server(handler_id, namespace, name, power_status):
    """Reflect a VM's power state on its CloudBolt server; a failure only logs."""
    try:
        from infrastructure.models import Server

        Server.objects.filter(
            resource_handler_id=handler_id, hostname=name, ovirtserverinfo__namespace=namespace
        ).exclude(status="HISTORICAL").update(power_status=power_status)
    except Exception as err:  # noqa: BLE001
        logger.warning(f"could not mark server {namespace}/{name} {power_status}: {err}")


def _set_strategy(kube, namespace, name, strategy):
    # https://kubevirt.io/user-guide/compute/run_strategies/
    kube._request(
        "PATCH", _vm_path(namespace, name),
        json={"spec": {"running": None, "runStrategy": strategy}}, headers=MERGE_PATCH)


def _start_manual(kube, namespace, name):
    """A Manual run strategy does not start a VM by being set; call the start subresource."""
    # https://kubevirt.io/api-reference/
    try:
        kube._request(
            "PUT", f"/apis/subresources.kubevirt.io/v1/namespaces/{namespace}/virtualmachines/{name}/start",
            headers={"Accept": "*/*"})
    except LandingZoneError as exc:
        if "(409)" not in str(exc):  # 409: already running
            raise


def _pool_machines(kube, pool_id):
    """
    The pool's Machine objects. A 404 means the Machine API could not be
    read, which is an error: an empty answer must never look like "no nodes".
    https://docs.redhat.com/en/documentation/openshift_container_platform/4.19/html/machine_apis/machine-machine-openshift-io-v1beta1
    """
    data = kube.get(MACHINE_API_PATH, params={"labelSelector": f"{MACHINE_TYPE_LABEL}={pool_id}"})
    if data is None:
        raise RosaError(
            "The Machine API of the cluster could not be read (HTTP 404), so the machines and virtual machines "
            f"of pool {pool_id} cannot be checked; the pool was not changed.")
    return data.get("items") or []


def _pool_nodes(kube, pool_id, include_deleting):
    """Node names of the pool's machines; machines being deleted only when ``include_deleting``."""
    machines = _pool_machines(kube, pool_id)
    if not include_deleting:
        machines = [m for m in machines if not (m.get("metadata") or {}).get("deletionTimestamp")]
    return machine_node_names(machines)


def _list_vmis(kube):
    """
    All VM instances. A 404 means OpenShift Virtualization is not installed,
    so there are none; any other failure raises.
    https://kubevirt.io/api-reference/
    """
    data = kube.get(VMI_PATH)
    return (data or {}).get("items") or []


def _set_pool_replicas(pool_resource, ocm, cluster_id, pool_id, replicas, trace):
    ocm.set_replicas(cluster_id, pool_id, replicas)
    trace["mutated"] = True
    try:
        _store(pool_resource, **{POOL_REPLICAS_FIELD: replicas})
    except Exception as err:  # noqa: BLE001 - the OCM change is what matters
        logger.warning(f"could not refresh the node count of {pool_resource.name}: {err}")


def _converge_off(pool_resource, cluster, cluster_id, pool_id, ocm, replicas, progress, trace):
    if replicas == 0 and not _handler_id(cluster):
        return {"done": True, "waiting": None}  # nothing to scale, and no way to look for leftover nodes
    if pool_id == "worker" and replicas > 0:
        raise RosaError(
            "The default worker machine pool cannot be scaled to zero. Put the power schedule on an additional "
            "machine pool instead.")
    kube = kube_client(cluster)
    try:
        machines = _pool_machines(kube, pool_id)
        if replicas > 0 and not machines:
            raise RosaError(
                f"No machines were found for pool {pool_id}, so running virtual machines cannot be checked; "
                "the pool was not scaled.")
        nodes = machine_node_names(machines)  # machines being deleted still count: VMs may run there
        vmis = vmis_on_nodes(_list_vmis(kube), nodes) if nodes else []
        step, detail = next_off_step(replicas, nodes, vmis)
        if step == "done":
            return {"done": True, "waiting": None}
        if step == "refuse":
            raise RosaError(_orphan_message(detail))
        if step == "stop_vms":
            return _stop_vms(pool_resource, cluster, kube, detail, progress, trace)
        # step == "scale": no virtual machines are left on the pool's nodes.
        _store(pool_resource, **{SAVED_REPLICAS_FIELD: str(replicas)})
        progress(f"Scaling machine pool {pool_id} to 0 node(s)")
        try:
            _set_pool_replicas(pool_resource, ocm, cluster_id, pool_id, 0, trace)
        except RosaError as err:
            if load_saved_vms(_values(pool_resource)):
                raise RosaError(
                    f"{err} The virtual machines in the saved list are stopped and the pool was not scaled; fix "
                    f"the cause and run {ACTION_NAME}.") from err
            raise
        return {"done": True, "waiting": None}
    finally:
        getattr(kube, "close", lambda: None)()


def _orphan_message(name):
    return (f"Virtual machine instance {name} has no readable VirtualMachine owner, so it cannot be started "
            "again after the power off. Stop or move it by hand, then run the power off again.")


def _stop_vms(pool_resource, cluster, kube, vmis, progress, trace):
    found = []
    for vmi in vmis:  # every instance is checked before anything is stopped
        namespace, owner = vmi["metadata"].get("namespace"), vmi_owner(vmi)
        vm = kube.get(_vm_path(namespace, owner)) if owner else None
        if vm is None:
            raise RosaError(_orphan_message(f"{namespace}/{vmi['metadata'].get('name')}"))
        found.append({"namespace": namespace, "name": owner, "run_strategy": run_strategy_of(vm)})
    # Read the stored list again right before merging, so entries written
    # meanwhile are kept.
    existing = load_saved_vms(_values(pool_resource))
    merged = merge_saved_vms(existing, found)
    if merged != existing:
        trace["mutated"] = True
        _store_saved_vms(pool_resource, merged)  # saved before anything is stopped
    handler_id = _handler_id(cluster)
    for entry in found:
        if entry["run_strategy"] != "Halted":
            progress(f"Stopping virtual machine {entry['namespace']}/{entry['name']}")
            trace["mutated"] = True
            _set_strategy(kube, entry["namespace"], entry["name"], "Halted")
        _mark_server(handler_id, entry["namespace"], entry["name"], "POWEROFF")
    return {"done": False, "waiting": f"stopping {len(vmis)} virtual machine(s)"}


def _converge_on(
    pool_resource, cluster, cluster_id, pool_id, ocm, replicas, default_replicas, explicit, progress, trace
):
    values = _values(pool_resource)
    saved = load_saved_vms(values)
    step, target = next_on_step(replicas, load_saved_replicas(values), default_replicas, saved, explicit)
    if step == "done":
        if replicas > 0 and values.get(SAVED_REPLICAS_FIELD):
            _store(pool_resource, **{SAVED_REPLICAS_FIELD: ""})
        return {"done": True, "waiting": None}
    if step == "scale":
        progress(f"Scaling machine pool {pool_id} to {target} node(s)")
        _set_pool_replicas(pool_resource, ocm, cluster_id, pool_id, target, trace)
        return {"done": False, "waiting": f"scaling to {target} node(s)"}
    kube = kube_client(cluster)
    try:
        # https://kubernetes.io/docs/reference/kubernetes-api/cluster-resources/node-v1/
        ready = [n for n in _pool_nodes(kube, pool_id, False)
                 if node_ready_for_vms(kube.get(f"/api/v1/nodes/{n}"))]
        if not ready:
            return {"done": False, "waiting": "waiting for a node to be ready for virtual machines"}
        _restore_vms(pool_resource, cluster, kube, saved, progress, trace)
        _store(pool_resource, **{SAVED_REPLICAS_FIELD: ""})
        return {"done": True, "waiting": None}
    finally:
        getattr(kube, "close", lambda: None)()


def _forget_vm(pool_resource, namespace, name):
    """Remove one VM from the stored list, re-reading it first so entries merged in meanwhile survive."""
    current = [e for e in load_saved_vms(_values(pool_resource))
               if (e["namespace"], e["name"]) != (namespace, name)]
    _store_saved_vms(pool_resource, current)


def _restore_vms(pool_resource, cluster, kube, saved, progress, trace):
    """Start every saved VM again; the list is rewritten after each so a crash loses nothing."""
    handler_id = _handler_id(cluster)
    failures = []
    for entry in saved:
        namespace, name, strategy = entry["namespace"], entry["name"], entry["run_strategy"]
        try:
            if kube.get(_vm_path(namespace, name)) is not None:
                progress(f"Starting virtual machine {namespace}/{name}")
                trace["mutated"] = True
                _set_strategy(kube, namespace, name, strategy)
                if strategy == "Manual":
                    _start_manual(kube, namespace, name)
                _mark_server(handler_id, namespace, name, "POWERON")
            _forget_vm(pool_resource, namespace, name)  # gone (404) or started
        except Exception as err:  # noqa: BLE001 - kept in the list, reported below
            failures.append(f"{namespace}/{name}: {err}")
    if failures:
        raise RosaError("Could not start virtual machine(s): " + "; ".join(failures))


def converge(pool_resource, kind, progress=None, ocm=None, default_replicas=None, replicas=None):
    """
    One non-blocking step of a machine pool toward ``kind`` ("on" or "off"),
    decided from live state only, so it is safe to call again after a crash or
    from another caller. Returns {"done": bool, "waiting": str or None}.
    ``replicas`` is an explicit node count for an "on" of a pool at 0; it beats
    the saved count and the default. Raises RosaError when the pool cannot be scheduled (autoscaling, a VM
    instance that cannot be restarted, no handler, an OCM or OpenShift error).
    """
    if kind not in ("on", "off"):
        raise RosaError(f"unknown power change '{kind}'")
    progress = progress or set_progress
    cluster, cluster_id, pool_id = pool_target(pool_resource)
    ocm = ocm or OCMClient.from_connection()
    pool = ocm.get_machine_pool(cluster_id, pool_id)
    if pool is None:
        raise RosaError(f"machine pool {pool_id} no longer exists on cluster {cluster_id}")
    if pool.get("autoscaling"):
        raise RosaError(
            f"Machine pool {pool_id} uses autoscaling; the power schedule only handles pools with a fixed node "
            "count. Turn autoscaling off for this pool.")
    current = int(pool.get("replicas") or 0)
    trace = {"mutated": False}
    try:
        if kind == "off":
            return _converge_off(pool_resource, cluster, cluster_id, pool_id, ocm, current, progress, trace)
        return _converge_on(
            pool_resource, cluster, cluster_id, pool_id, ocm, current, default_replicas, replicas, progress, trace)
    except RosaError as exc:
        exc.partial = exc.partial or trace["mutated"]
        raise
    except Exception as exc:  # noqa: BLE001 - LandingZoneError and anything unexpected
        message = f"OpenShift API error: {exc}" if isinstance(exc, LandingZoneError) else str(exc)
        raise RosaError(message, partial=trace["mutated"]) from exc


def _latest_stamp(pool_resource, now):
    """The stamp of the latest schedule boundary at or before ``now``, or None; never raises."""
    try:
        found = schedule_boundary(pool_resource, now)
        return _iso(found[1]) if found else None
    except Exception:  # noqa: BLE001
        return None


def _begin_marker(pool_resource, marker, now, stamp=None):
    """
    Record that a change is in progress: the state becomes ``marker``
    (stopping/starting) and its start time is stored, unless the state
    already was that marker from an earlier run, whose start time stays.
    """
    keep = _values(pool_resource).get(SCHEDULE_STATE_FIELD) == marker
    values = {SCHEDULE_STATE_FIELD: marker}
    if not keep or not _values(pool_resource).get(TRANSITION_STARTED_FIELD):
        values[TRANSITION_STARTED_FIELD] = _iso(now)
    if stamp:
        values[SCHEDULE_LAST_APPLIED_FIELD] = stamp
    _store(pool_resource, **values)


def _finish_state(pool_resource, kind, stamp=None):
    """The change is done: state on/off, the start time cleared, the boundary stamped when there was one."""
    values = {SCHEDULE_STATE_FIELD: kind, TRANSITION_STARTED_FIELD: ""}
    if stamp:
        values[SCHEDULE_LAST_APPLIED_FIELD] = stamp
    _store(pool_resource, **values)


def run_transition(
    pool_resource, kind, timeout, progress=None, default_replicas=None, replicas=None, poll_seconds=POLL_SECONDS
):
    """
    Move one pool to ``kind`` and wait: converge runs until it is done, fails
    or ``timeout`` seconds pass. The state becomes stopping/starting only
    after the first converge returned without raising (a refusal leaves the
    stored state as it was), and on/off when done. A timed-out pool keeps
    stopping/starting, so the recurring job continues it. Returns {"pool",
    "action", "done", "waiting", "error"}.
    """
    progress = progress or set_progress
    result = {"pool": pool_resource.name, "action": kind, "done": False, "waiting": None, "error": None}
    deadline = time.time() + timeout
    marker = "stopping" if kind == "off" else "starting"
    marked = False
    try:
        ocm = OCMClient.from_connection()
        # A manual change acknowledges the schedule: the boundary now in force
        # is stamped as handled, so the job does not undo this change.
        stamp = _latest_stamp(pool_resource, datetime.now(timezone.utc))
        while True:
            step = converge(pool_resource, kind, progress=progress, ocm=ocm,
                            default_replicas=default_replicas, replicas=replicas)
            result["done"], result["waiting"] = step["done"], step["waiting"]
            if step["done"]:
                _finish_state(pool_resource, kind, stamp)
                return result
            if not marked:
                _begin_marker(pool_resource, marker, datetime.now(timezone.utc), stamp)
                marked = True
            if time.time() >= deadline:
                return result
            progress(step["waiting"] or "working")
            time.sleep(poll_seconds)
    except Exception as err:  # noqa: BLE001 - reported to the caller
        result["error"] = str(err)
        if getattr(err, "partial", False) and not marked:
            try:
                _begin_marker(pool_resource, marker, datetime.now(timezone.utc), _latest_stamp(
                    pool_resource, datetime.now(timezone.utc)))
            except Exception as store_err:  # noqa: BLE001
                logger.warning(f"could not record the transition state: {store_err}")
        return result


# ---------------------------------------------------------------------------
# The recurring job
# ---------------------------------------------------------------------------

def scheduled_pools():
    """ACTIVE machine pool resources with power on or off times, or a stopping/starting state."""
    from resources.models import Resource

    out = []
    for resource in Resource.objects.filter(resource_type__name=POOL_RESOURCE_TYPE, lifecycle="ACTIVE"):
        on_times, off_times, _tz = schedule_times(resource)
        if on_times or off_times or _values(resource).get(SCHEDULE_STATE_FIELD) in ("stopping", "starting"):
            out.append(resource)
    return out


def _cluster_name(pool_resource):
    try:
        parent = pool_resource.parent_resource
        return _values(parent).get("rosa_cluster_name") or parent.name
    except Exception:  # noqa: BLE001
        return None


def _plan_pool(pool_resource, now_utc, max_age):
    """
    The work item for one pool: the due boundary, else the unfinished
    transition its state shows, else nothing.
    """
    item = {
        "pool": pool_resource.name, "cluster": _cluster_name(pool_resource), "action": "none",
        "boundary": None, "done": True, "waiting": None, "errors": [],
        "resource": pool_resource, "marker": None, "stamp": None,
    }
    values = _values(pool_resource)
    found = schedule_boundary(pool_resource, now_utc)
    if found is not None:
        kind, when = found
        stamp = _iso(when)
        item["boundary"] = stamp
        if now_utc - when <= max_age and values.get(SCHEDULE_LAST_APPLIED_FIELD) != stamp:
            item.update(action=kind, stamp=stamp, done=False,
                        marker="stopping" if kind == "off" else "starting")
            return item
    state = values.get(SCHEDULE_STATE_FIELD)
    if state in ("stopping", "starting"):
        if _transition_expired(values.get(TRANSITION_STARTED_FIELD), now_utc):
            failed = STATE_STOP_FAILED if state == "stopping" else STATE_START_FAILED
            _store(pool_resource, **{SCHEDULE_STATE_FIELD: failed})
            item["errors"].append(
                f"{item['pool']}: the {'stop' if state == 'stopping' else 'start'} did not finish within "
                f"{int(MAX_TRANSITION_AGE.total_seconds() // 3600)} hours; use {ACTION_NAME} to run it again")
            return item
        item.update(action="off" if state == "stopping" else "on", boundary=None, done=False, marker=state)
    return item


def _transition_expired(started, now_utc):
    """True when the stored start time is missing, unreadable or older than MAX_TRANSITION_AGE."""
    try:
        when = datetime.strptime(str(started), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return True
    return now_utc - when > MAX_TRANSITION_AGE


def _advance_pool(item, ocm, progress, default_replicas, first_round, now_utc):
    """One converge round for a pool; finishes it on done, on error or when it was superseded."""
    pool_resource = item["resource"]
    try:
        if not first_round and _values(pool_resource).get(SCHEDULE_STATE_FIELD) != item["marker"]:
            item.update(done=True, waiting="superseded by a manual start or stop")
            return
        step = converge(pool_resource, item["action"], progress=progress, ocm=ocm, default_replicas=default_replicas)
        item["waiting"] = step["waiting"]
        if step["done"]:
            _finish_state(pool_resource, item["action"], item["stamp"])
            item.update(done=True, waiting=None)
        elif first_round:
            # Marked only after the first converge returned without raising.
            _begin_marker(pool_resource, item["marker"], now_utc)
    except Exception as err:  # noqa: BLE001 - one pool must not stop the others
        if first_round and getattr(err, "partial", False):
            # The call changed something before failing: mark the change as under way so the next run continues it.
            try:
                _begin_marker(pool_resource, item["marker"], now_utc)
            except Exception as store_err:  # noqa: BLE001
                logger.warning(f"could not record the transition state: {store_err}")
        item["errors"].append(f"{item['pool']}: {err}")
        item["done"] = True


def apply_schedules(
    pool_resources, now_utc, timeout=480, progress=None, poll_seconds=POLL_SECONDS, max_age=MAX_BOUNDARY_AGE
):
    """
    Bring each pool to where its power schedule wants it. Phase one decides per
    pool whether its latest boundary is due (at most ``max_age`` old and not
    the rosa_schedule_last_applied stamp) or whether an unfinished stopping or
    starting state is to be continued (only within MAX_TRANSITION_AGE of its
    rosa_schedule_transition_started; later it becomes "stop failed" or "start
    failed" with one error) and calls converge once; the in-progress state is
    written only after that call returned without raising. Phase two loops over the unfinished pools under one
    deadline; before each round it re-reads the stored state and drops a pool
    whose state no longer equals the marker this run set, because a manual
    start or stop took over. Pools unfinished at the deadline keep their
    stopping/starting state and are continued by the next run. Returns one
    {"pool", "cluster", "action", "boundary", "done", "waiting", "errors"} per pool.
    """
    progress = progress or set_progress
    items = []
    ocm = None
    for pool_resource in pool_resources:
        try:
            item = _plan_pool(pool_resource, now_utc, max_age)
        except Exception as err:  # noqa: BLE001
            item = {"pool": getattr(pool_resource, "name", "?"), "cluster": None, "action": "none",
                    "boundary": None, "done": True, "waiting": None,
                    "errors": [f"{getattr(pool_resource, 'name', '?')}: {err}"], "resource": pool_resource,
                    "marker": None, "stamp": None}
        items.append(item)
    work = [i for i in items if not i["done"]]
    if work:
        try:
            ocm = OCMClient.from_connection()
        except Exception as err:  # noqa: BLE001
            for item in work:
                item["errors"].append(f"{item['pool']}: {err}")
                item["done"] = True
            work = []
    for item in work:
        _advance_pool(item, ocm, progress, None, True, now_utc)

    deadline = time.time() + timeout
    while True:
        live = [i for i in work if not i["done"]]
        if not live or time.time() >= deadline:
            break
        progress(f"{len(live)} machine pool change(s) still in progress")
        time.sleep(poll_seconds)
        for item in live:
            _advance_pool(item, ocm, progress, None, False, datetime.now(timezone.utc))

    for item in items:
        if not item["done"]:
            item["waiting"] = item["waiting"] or "still in progress, continued by the next run"
        for key in ("resource", "marker", "stamp"):
            item.pop(key, None)
    return items


def power_schedule_status(pool_resource, now_utc=None):
    """
    What a UI shows about the pool's power schedule; never raises. Keys:
    has_schedule, timezone, state, last_applied, next_action, next_time_utc
    (ISO UTC), transition_started (ISO UTC of the change in progress), saved_replicas (int or None), saved_vms (list), engine_enabled
    (whether the RECURRING_JOB_NAME recurring job exists and is enabled; None
    when that lookup itself failed).
    """
    status = {
        "has_schedule": False,
        "timezone": None,
        "state": None,
        "last_applied": None,
        "next_action": None,
        "next_time_utc": None,
        "transition_started": None,
        "saved_replicas": None,
        "saved_vms": [],
        "engine_enabled": None,
    }
    try:
        now_utc = now_utc or datetime.now(timezone.utc)
        values = _values(pool_resource)
        on_times, off_times, tz_name = schedule_times(pool_resource)
        status["has_schedule"] = bool(tz_name)
        status["timezone"] = tz_name
        status["state"] = values.get(SCHEDULE_STATE_FIELD) or None
        status["last_applied"] = values.get(SCHEDULE_LAST_APPLIED_FIELD) or None
        status["transition_started"] = values.get(TRANSITION_STARTED_FIELD) or None
        status["saved_replicas"] = load_saved_replicas(values)
        status["saved_vms"] = load_saved_vms(values)
        if tz_name:
            upcoming = next_boundary_from_times(on_times, off_times, tz_name, now_utc)
            if upcoming:
                status["next_action"], status["next_time_utc"] = upcoming[0], _iso(upcoming[1])
    except Exception as err:  # noqa: BLE001 - a status read must not break a page
        logger.warning(f"power schedule status unavailable: {err}")
    try:
        from jobs.models import RecurringJob

        status["engine_enabled"] = RecurringJob.objects.filter(
            name=RECURRING_JOB_NAME, enabled=True
        ).exists()
    except Exception as err:  # noqa: BLE001
        status["engine_enabled"] = None
        logger.warning(f"could not look up the power schedule recurring job: {err}")
    return status
