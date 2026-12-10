"""
GKE cluster baseline, load balancer Service and persistent disk cleanup for the clusters the Google Kubernetes
Engine blueprint (see shared_modules/gcp_gke) builds or discovers.

Shared by the blueprint's Apply GKE Cluster Baseline build item, the Apply GKE Cluster Baseline action, the Google
GKE Cluster UI extension and the GKE Cluster Teardown item.

  baseline_overview(resource, cluster_json=None, pools=None, kube=True)
      One dict per baseline row for a UI: key, name, state (ok, managed,
      attention, unknown), detail, fixable. Never raises.
  apply_baseline(resource, update_pools=False, progress=None)
      Closes the gaps the overview shows. Each step is independent. Returns
      (applied, failed, notes), lists of readable strings.
  run_baseline_step(job, resource, kwargs, update_pools=False)
      The build item and the action: returns (status, output, errors);
      SUCCESS, or WARNING when any step failed. Never FAILURE, never raises.
  delete_load_balancer_services(resource, progress=None)
      Deletes the cluster's type LoadBalancer Services and waits until they are
      gone; returns (deleted, failed, addresses).
  leftover_forwarding_rules(resource, addresses)
      Names of forwarding rules that still use one of the addresses. Reports
      only; never deletes. Returns [] when Compute cannot be read.
  cluster_disks(resource)
      (deletable, kept): the Compute Engine persistent disks behind the
      cluster's PersistentVolumes, split into those Kubernetes itself would
      delete and those it keeps.
  delete_disks(resource, disks, progress=None)
      Deletes disks after the cluster is gone, each only when its own metadata
      proves the cluster's PersistentVolume created it; returns (deleted, failed).

The Kubernetes API answers only while the cluster runs: call
delete_load_balancer_services and cluster_disks before GKECluster.delete(),
and before delete_orchestrator, which removes the credentials they use.

Import from plugins as::

    from shared_modules import gke_baseline
"""

import ipaddress
import json
import re
import time

from common.methods import set_progress
from shared_modules import gcp_gke
from shared_modules.gcp_gke import GKEError
from utilities.logger import ThreadLogger

logger = ThreadLogger(__name__)

WORKLOAD_POOL_SUFFIX = "svc.id.goog"
GKE_METADATA = "GKE_METADATA"

STORAGE_CLASS = "standard-rwo"
PD_CSI_PROVISIONER = "pd.csi.storage.gke.io"
IN_TREE_PROVISIONER = "kubernetes.io/gce-pd"
STORAGE_CLASSES_PATH = "/apis/storage.k8s.io/v1/storageclasses"
# https://kubernetes.io/docs/tasks/administer-cluster/change-default-storage-class/
DEFAULT_CLASS_ANNOTATION = "storageclass.kubernetes.io/is-default-class"
PROVISIONED_BY_ANNOTATION = "pv.kubernetes.io/provisioned-by"  # https://kubernetes.io/docs/reference/labels-annotations-taints/#pv-kubernetes-io-provisioned-by
STORAGE_CLASS_WAIT_SECONDS = 120
POLL_SECONDS = 10

# The keys the Compute Engine persistent disk CSI driver writes, as JSON, in the description of every disk it
# creates for a claim, and the volume handle formats it gives a PersistentVolume:
# https://github.com/kubernetes-sigs/gcp-compute-persistent-disk-csi-driver/blob/master/pkg/parameters/constants.go
# https://github.com/kubernetes-sigs/gcp-compute-persistent-disk-csi-driver/blob/master/pkg/common/utils.go
TAG_PVC_NAMESPACE = "kubernetes.io/created-for/pvc/namespace"
TAG_PVC_NAME = "kubernetes.io/created-for/pvc/name"
TAG_PV_NAME = "kubernetes.io/created-for/pv/name"
TAG_CREATED_BY = "storage.gke.io/created-by"
VOLUME_HANDLE_RE = re.compile(r"^projects/([^/]+)/(zones|regions)/([^/]+)/disks/([^/]+)$")
ZONE_LABELS = ("topology.kubernetes.io/zone", "failure-domain.beta.kubernetes.io/zone")

LB_DELETE_SECONDS = 300  # one deadline for every Service
LB_POLL_SECONDS = 10
DISK_DELETE_SECONDS = 300  # one deadline for every disk
DISK_POLL_SECONDS = 10

RETRY_HINT = "Run Apply GKE Cluster Baseline on the cluster to try again."


def _say(progress, message):
    (progress or set_progress)(message)


def _readable(error):
    return str(error) or error.__class__.__name__


def _cluster(resource):
    return gcp_gke.cluster_for_resource(resource)


def _kube(resource):
    return gcp_gke.kube_for_resource(resource)


def _items(kube, path):
    """Every item of a Kubernetes list, following the continue token."""
    items, token = [], None
    while True:
        params = {"limit": 500}
        if token:
            params["continue"] = token
        page = kube.get(path, params=params, allow_404=True)
        if page is None:
            break
        items.extend(page.get("items") or [])
        token = (page.get("metadata") or {}).get("continue")
        if not token:
            break
    return items


def _names(pools):
    return ", ".join(sorted(p.get("name", "?") for p in pools))


# ---------------------------------------------------------------------------
# What is in effect
# ---------------------------------------------------------------------------

def _addon_in_effect(addons, key, wanted):
    """True when the cluster's addonsConfig matches the wanted entry (enabled true, or disabled false).
    https://cloud.google.com/kubernetes-engine/docs/reference/rest/v1/projects.locations.clusters#AddonsConfig
    """
    current = (addons or {}).get(key) or {}
    if "enabled" in wanted:
        return bool(current.get("enabled")) is bool(wanted["enabled"])
    return bool(current.get("disabled")) is bool(wanted.get("disabled"))


def _pool_mode(pool):
    return ((pool.get("config") or {}).get("workloadMetadataConfig") or {}).get("mode") or ""


def _pools_off_metadata_server(pools):
    # A pool without a mode, or on GCE_METADATA, exposes the Compute Engine metadata server to its pods.
    # https://cloud.google.com/kubernetes-engine/docs/reference/rest/v1/NodeConfig
    return [p for p in pools if _pool_mode(p) != GKE_METADATA]


def _pools_without_repair(pools):
    return [p for p in pools if not (p.get("management") or {}).get("autoRepair")]


def _classes(kube):
    return _items(kube, STORAGE_CLASSES_PATH)


def _is_default(storage_class):
    return ((storage_class.get("metadata") or {}).get("annotations") or {}).get(DEFAULT_CLASS_ANNOTATION) == "true"


def _class_name(storage_class):
    return (storage_class.get("metadata") or {}).get("name") or ""


def _dns_detail(cluster_json):
    # networkConfig.dnsConfig.clusterDns names the provider when GKE reports it.
    # https://cloud.google.com/kubernetes-engine/docs/reference/rest/v1/projects.locations.clusters#DNSConfig
    provider = str(((cluster_json.get("networkConfig") or {}).get("dnsConfig") or {}).get("clusterDns") or "")
    names = {"CLOUD_DNS": "Cloud DNS", "KUBE_DNS": "kube-dns", "PLATFORM_DEFAULT": "kube-dns"}
    text = f"GKE runs cluster DNS ({names[provider]})." if provider in names else "GKE runs cluster DNS."
    local = ((cluster_json.get("addonsConfig") or {}).get("dnsCacheConfig") or {}).get("enabled")
    return text + (" NodeLocal DNSCache is on." if local else " NodeLocal DNSCache is off.")


def _row(key, name, state, detail, fixable=False):
    return {"key": key, "name": name, "state": state, "detail": detail, "fixable": fixable}


def _storage_class_row(classes):
    names = [_class_name(c) for c in classes]
    defaults = [c for c in classes if _is_default(c)]
    gap = ""
    if STORAGE_CLASS not in names:
        gap = f"The {STORAGE_CLASS} StorageClass does not exist."
    elif not defaults:
        gap = f"The cluster has no default StorageClass; {STORAGE_CLASS} should be the default."
    elif not any(c.get("provisioner") == PD_CSI_PROVISIONER for c in defaults) and all(
            c.get("provisioner") == IN_TREE_PROVISIONER for c in defaults):
        gap = (f"The default StorageClass {_class_name(defaults[0])} uses the in-tree gce-pd provisioner; "
               f"{STORAGE_CLASS} should be the default.")
    if gap:
        return _row("storage_class", "Default StorageClass", "attention", gap, True)
    chosen = next((c for c in defaults if c.get("provisioner") == PD_CSI_PROVISIONER), defaults[0])
    if chosen.get("provisioner") == PD_CSI_PROVISIONER:
        return _row("storage_class", "Default StorageClass", "ok",
                    f"{_class_name(chosen)} (persistent disk CSI driver) is the default.")
    return _row("storage_class", "Default StorageClass", "ok",
                f"{_class_name(chosen)} is the default; it was chosen on the cluster and is left alone.")


def _metrics_server_row(deployments):
    found = [d for d in deployments if _class_name(d).startswith("metrics-server")]
    if not found:
        return _row("metrics_server", "Metrics server", "attention",
                    "No metrics-server Deployment runs in kube-system; GKE normally runs one.")
    status = found[0].get("status") or {}
    return _row("metrics_server", "Metrics server", "managed",
                f"GKE runs {_class_name(found[0])} ({status.get('readyReplicas') or 0} ready).")


def baseline_overview(resource, cluster_json=None, pools=None, kube=True):
    """List of {key, name, state, detail, fixable}, one per baseline row, in a fixed order. Never raises ([] on failure).

    state: managed (GKE runs it, nothing to set), ok (our setting is in effect), attention (a gap) or unknown (could
    not be read, for example a private control plane CloudBolt cannot reach). fixable: Apply GKE Cluster Baseline can
    fix it. Reads GKE unless cluster_json and pools are given; with kube true it also reads the Kubernetes API
    (StorageClasses, kube-system Deployments).
    """
    try:
        if cluster_json is None or pools is None:
            cluster = _cluster(resource)
            cluster_json = cluster_json if cluster_json is not None else cluster.get()
            pools = pools if pools is not None else (cluster_json.get("nodePools") or cluster.list_pools())
        pools = pools or []
    except Exception as exc:  # noqa: BLE001
        logger.warning("Baseline overview could not read GKE: %s", exc)
        return []
    try:
        return _overview_rows(resource, cluster_json, pools, kube)
    except Exception:  # noqa: BLE001
        logger.exception("Baseline overview failed")
        return []


def _overview_rows(resource, cluster_json, pools, kube):
    addons = cluster_json.get("addonsConfig") or {}
    rows = []

    datapath = (cluster_json.get("networkConfig") or {}).get("datapathProvider")
    # https://cloud.google.com/kubernetes-engine/docs/concepts/dataplane-v2 (Dataplane V2 uses cilium instead of
    # kube-proxy and can only be chosen when a cluster is created)
    rows.append(_row("networking", "Networking and kube-proxy", "managed",
                     "GKE Dataplane V2 (Cilium) runs pod networking in place of kube-proxy."
                     if datapath == "ADVANCED_DATAPATH" else
                     "GKE runs pod networking and kube-proxy; Dataplane V2 can only be chosen when a cluster is created."))
    rows.append(_row("dns", "Cluster DNS", "managed", _dns_detail(cluster_json)))

    pool = (cluster_json.get("workloadIdentityConfig") or {}).get("workloadPool") or ""
    short = _pools_off_metadata_server(pools)
    if not pool:
        rows.append(_row("workload_identity", "Workload Identity Federation", "attention",
                         "The cluster has no workload pool.", True))
    elif short:
        rows.append(_row("workload_identity", "Workload Identity Federation", "attention",
                         f"Workload pool {pool} is set; node pool(s) not on the GKE metadata server: {_names(short)}.",
                         True))
    else:
        rows.append(_row("workload_identity", "Workload Identity Federation", "ok",
                         f"Workload pool {pool}; every node pool uses the GKE metadata server."))

    csi_on = bool((addons.get("gcePersistentDiskCsiDriverConfig") or {}).get("enabled"))
    rows.append(_row("pd_csi", "Persistent Disk CSI driver", "ok" if csi_on else "attention",
                     "The Compute Engine persistent disk CSI driver is enabled." if csi_on else
                     "The Compute Engine persistent disk CSI driver is off.", not csi_on))

    classes = deployments = None
    if kube:
        client = None
        try:
            client = _kube(resource)
            classes = _classes(client)
            deployments = _items(client, "/apis/apps/v1/namespaces/kube-system/deployments")
        except Exception as exc:  # noqa: BLE001
            logger.warning("Baseline overview could not read the Kubernetes API: %s", exc)
        finally:
            if client is not None:
                client.close()
    unread = "The Kubernetes API could not be reached from CloudBolt." if kube else "Not checked."
    rows.append(_storage_class_row(classes) if classes is not None else
                _row("storage_class", "Default StorageClass", "unknown", unread))
    rows.append(_metrics_server_row(deployments) if deployments is not None else
                _row("metrics_server", "Metrics server", "unknown", unread))

    no_repair = _pools_without_repair(pools)
    if not pools:
        rows.append(_row("node_health", "Node health monitoring", "unknown", "The cluster has no node pools."))
    elif no_repair:
        rows.append(_row("node_health", "Node health monitoring", "attention",
                         f"Node auto-repair is off on: {_names(no_repair)}.", True))
    else:
        rows.append(_row("node_health", "Node health monitoring", "ok",
                         "Node auto-repair is on for every pool; the node problem detector is built into the node "
                         "images."))

    for key, name, addon_key in (("http_load_balancing", "HTTP load balancing", "httpLoadBalancing"),
                                 ("hpa", "Horizontal Pod autoscaling", "horizontalPodAutoscaling")):
        on = _addon_in_effect(addons, addon_key, gcp_gke.BASELINE_ADDONS[addon_key])
        rows.append(_row(key, name, "ok" if on else "attention",
                         f"{name} is on." if on else f"{name} is off.", not on))
    return rows


# ---------------------------------------------------------------------------
# Apply the baseline
# ---------------------------------------------------------------------------

def _set_management(cluster, pool, management):
    """nodePools.setManagement and wait.
    https://cloud.google.com/kubernetes-engine/docs/reference/rest/v1/projects.locations.clusters.nodePools/setManagement
    """
    name = pool["name"]
    what = f"Turning on node auto-repair of node pool '{name}'"
    operation = cluster.api.call(
        cluster._pools.setManagement(name=cluster.pool_path(name), body={"management": management}),
        what=what, wait_if_busy=True)
    cluster._wait(operation, what)


def _move_pool_to_metadata_server(cluster, pool):
    """nodePools.update with workloadMetadataConfig and wait.

    The reference marks nodeVersion and imageType as required, so the pool's current values are sent back: its own
    version (never '-', which would upgrade it) and image type.
    https://cloud.google.com/kubernetes-engine/docs/reference/rest/v1/projects.locations.clusters.nodePools/update
    https://cloud.google.com/kubernetes-engine/docs/how-to/workload-identity (existing node pools)
    """
    name = pool["name"]
    version = pool.get("version")
    image_type = (pool.get("config") or {}).get("imageType")
    if not version or not image_type:
        raise GKEError(f"GKE reports no node version or image type for node pool '{name}'")
    what = f"Moving node pool '{name}' to the GKE metadata server"
    operation = cluster.api.call(
        cluster._pools.update(name=cluster.pool_path(name), body={
            "nodeVersion": version, "imageType": image_type, "workloadMetadataConfig": {"mode": GKE_METADATA}}),
        what=what, wait_if_busy=True)
    cluster._wait(operation, what)


def _wait_for_class(kube, progress):
    """The StorageClasses once standard-rwo exists, or None after STORAGE_CLASS_WAIT_SECONDS."""
    deadline = time.time() + STORAGE_CLASS_WAIT_SECONDS
    while True:
        classes = _classes(kube)
        if STORAGE_CLASS in [_class_name(c) for c in classes]:
            return classes
        if time.time() > deadline:
            return None
        _say(progress, f"Waiting for GKE to install the {STORAGE_CLASS} StorageClass")
        time.sleep(POLL_SECONDS)


def _ensure_default_class(kube, progress, applied, failed, notes):
    """Make standard-rwo the default StorageClass when the cluster has none or only the in-tree gce-pd default.

    Kubernetes: more than one default is allowed and the newest wins, but only one should be marked, so the old
    in-tree default is unmarked; the annotation is storageclass.kubernetes.io/is-default-class.
    https://kubernetes.io/docs/concepts/storage/storage-classes/#default-storageclass
    https://kubernetes.io/docs/tasks/administer-cluster/change-default-storage-class/
    GKE's pages disagree about Standard clusters: the persistent disk CSI driver page says the default class on
    Standard uses the in-tree gcePersistentDisk plugin, the persistent volumes concept page says GKE defaults to
    standard-rwo. So the default is read, never assumed.
    https://cloud.google.com/kubernetes-engine/docs/how-to/persistent-volumes/gce-pd-csi-driver
    https://cloud.google.com/kubernetes-engine/docs/concepts/persistent-volumes
    A StorageClass is never created or deleted here.
    """
    classes = _wait_for_class(kube, progress)
    if classes is None:
        failed.append(f"The {STORAGE_CLASS} StorageClass did not appear within two minutes of enabling the persistent "
                      f"disk CSI driver. {RETRY_HINT}")
        return
    defaults = [c for c in classes if _is_default(c)]
    if any(c.get("provisioner") == PD_CSI_PROVISIONER for c in defaults):
        return
    if defaults and not all(c.get("provisioner") == IN_TREE_PROVISIONER for c in defaults):
        notes.append("The default StorageClass " + ", ".join(_class_name(c) for c in defaults)
                     + " was chosen on the cluster and was left as it is.")
        return
    old = [_class_name(c) for c in defaults]
    try:
        _say(progress, f"Making {STORAGE_CLASS} the default StorageClass")
        kube.merge_patch(f"{STORAGE_CLASSES_PATH}/{STORAGE_CLASS}",
                         {"metadata": {"annotations": {DEFAULT_CLASS_ANNOTATION: "true"}}})
        for name in old:
            kube.merge_patch(f"{STORAGE_CLASSES_PATH}/{name}",
                             {"metadata": {"annotations": {DEFAULT_CLASS_ANNOTATION: "false"}}})
        now = [_class_name(c) for c in _classes(kube) if _is_default(c)]
    except Exception as exc:  # noqa: BLE001
        logger.exception("Changing the default StorageClass failed")
        failed.append(f"Could not make {STORAGE_CLASS} the default StorageClass: {_readable(exc)}")
        return
    if now == [STORAGE_CLASS]:
        applied.append(f"{STORAGE_CLASS} is now the default StorageClass" + (f" (was {', '.join(old)})" if old else ""))
    else:
        failed.append(f"The default StorageClass did not change to {STORAGE_CLASS} (it is now "
                      f"{', '.join(now) or 'none'}); GKE may have reset it. {RETRY_HINT}")


def apply_baseline(resource, update_pools=False, progress=None):
    """Close the gaps baseline_overview shows; returns (applied, failed, notes), lists of readable strings.

    Steps (each skipped when already in effect, each independent): the add-ons in gcp_gke.BASELINE_ADDONS, the
    workload pool, node auto-repair per pool, the GKE metadata server per pool (only with update_pools, because it
    can disrupt running workloads), the default StorageClass, and a check that metrics-server runs.
    ClusterUpdate takes exactly one field per request, so each field is its own waited call.
    https://cloud.google.com/kubernetes-engine/docs/reference/rest/v1/ClusterUpdate
    """
    applied, failed, notes = [], [], []
    try:
        cluster = _cluster(resource)
        cluster_json = cluster.get()
        pools = cluster_json.get("nodePools") or cluster.list_pools()
    except Exception as exc:  # noqa: BLE001
        logger.exception("Could not read the cluster from GKE")
        return [], [f"Could not read the cluster from GKE: {_readable(exc)}"], []

    # a. add-ons
    csi_ok = True
    wanted = {k: dict(v) for k, v in gcp_gke.BASELINE_ADDONS.items()
              if not _addon_in_effect(cluster_json.get("addonsConfig"), k, v)}
    if wanted:
        try:
            _say(progress, "Enabling the baseline add-ons: " + ", ".join(sorted(wanted)))
            cluster_json = cluster.update({"desiredAddonsConfig": wanted},
                                          what=f"Enabling baseline add-ons on '{cluster.name}'")
            applied.append("add-ons enabled: " + ", ".join(sorted(wanted)))
        except Exception as exc:  # noqa: BLE001
            logger.exception("Enabling add-ons failed")
            failed.append(f"Could not enable the add-ons ({', '.join(sorted(wanted))}): {_readable(exc)}")
            csi_ok = "gcePersistentDiskCsiDriverConfig" not in wanted

    # b. workload pool
    pool_name = f"{cluster.project}.{WORKLOAD_POOL_SUFFIX}"
    identity_ok = bool((cluster_json.get("workloadIdentityConfig") or {}).get("workloadPool"))
    if not identity_ok:
        try:
            _say(progress, f"Setting the workload pool {pool_name}")
            cluster_json = cluster.update({"desiredWorkloadIdentityConfig": {"workloadPool": pool_name}},
                                          what=f"Setting the workload pool of '{cluster.name}'")
            identity_ok = True
            applied.append(f"workload pool {pool_name} set")
        except Exception as exc:  # noqa: BLE001
            logger.exception("Setting the workload pool failed")
            failed.append(f"Could not set the workload pool: {_readable(exc)}")
    try:
        pools = cluster.list_pools()  # the cluster update may have changed the pools
    except Exception as exc:  # noqa: BLE001
        logger.warning("Node pools were not re-read: %s", exc)

    # c. node auto-repair
    for pool in _pools_without_repair(pools):
        try:
            _say(progress, f"Turning on auto-repair of node pool {pool['name']}")
            _set_management(cluster, pool, {"autoUpgrade": bool((pool.get("management") or {}).get("autoUpgrade")),
                                            "autoRepair": True})
            applied.append(f"auto-repair on for node pool {pool['name']}")
        except Exception as exc:  # noqa: BLE001
            logger.exception("setManagement failed")
            failed.append(f"Could not turn on auto-repair of node pool {pool.get('name')}: {_readable(exc)}")

    # d. GKE metadata server on existing pools
    off = _pools_off_metadata_server(pools)
    if off and not update_pools:
        notes.append(f"Node pool(s) not on the GKE metadata server: {_names(off)}. Run Apply GKE Cluster Baseline "
                     "with 'Move node pools to the GKE metadata server' to update them; this can disrupt running "
                     "workloads.")
    elif off and not identity_ok:
        failed.append(f"Node pool(s) {_names(off)} were not moved to the GKE metadata server because the cluster has "
                      "no workload pool.")
    else:
        for pool in off:
            try:
                _say(progress, f"Moving node pool {pool['name']} to the GKE metadata server")
                _move_pool_to_metadata_server(cluster, pool)
                applied.append(f"node pool {pool['name']} moved to the GKE metadata server")
            except Exception as exc:  # noqa: BLE001
                logger.exception("Moving a node pool failed")
                failed.append(f"Could not move node pool {pool.get('name')} to the GKE metadata server: "
                              f"{_readable(exc)}")

    # e and f. Kubernetes API: default StorageClass, metrics-server
    kube = None
    try:
        kube = _kube(resource)
        if csi_ok:
            _ensure_default_class(kube, progress, applied, failed, notes)
        else:
            failed.append(f"The default StorageClass was not checked because the persistent disk CSI driver could "
                          f"not be enabled. {RETRY_HINT}")
        deployments = _items(kube, "/apis/apps/v1/namespaces/kube-system/deployments")
        if not any(_class_name(d).startswith("metrics-server") for d in deployments):
            notes.append("No metrics-server Deployment runs in kube-system; GKE manages it, so check the cluster's "
                         "status in the Google Cloud console.")
    except Exception as exc:  # noqa: BLE001
        logger.exception("Kubernetes API step failed")
        failed.append(f"The default StorageClass and metrics-server were not checked: the Kubernetes API could not be "
                      f"used ({_readable(exc)})")
    finally:
        if kube is not None:
            kube.close()
    return applied, failed, notes


def _resolve_resource(job, resource, kwargs):
    """Accept the resource from any of the slots CloudBolt may use."""
    if resource is not None:
        return resource
    if kwargs.get("resource") is not None:
        return kwargs["resource"]
    for candidate in kwargs.get("resources") or []:
        if candidate is not None:
            return candidate
    if job is not None:
        return job.resource_set.first()
    return None


def run_baseline_step(job, resource, kwargs, update_pools=False):
    """The build item and the action: returns (status, output, errors).

    SUCCESS when nothing failed, WARNING naming each failure. Never FAILURE and never raises: the cluster itself is
    built, and a FAILURE from a build item fails the whole order.
    """
    try:
        resource = _resolve_resource(job, resource, kwargs or {})
        if resource is None:
            return "WARNING", "", f"The baseline was not applied: no cluster resource was supplied. {RETRY_HINT}"
        applied, failed, notes = apply_baseline(resource, update_pools=update_pools)
    except Exception as exc:  # noqa: BLE001
        logger.exception("Applying the baseline failed")
        return "WARNING", "", f"The baseline was not applied: {_readable(exc)}. {RETRY_HINT}"
    if applied:
        output = "Applied: " + "; ".join(applied) + "."
    elif not failed:
        output = "The cluster already meets the GKE baseline."
    else:
        output = ""
    if notes:
        output = (output + " " if output else "") + " ".join(notes)
    if not failed:
        return "SUCCESS", output, ""
    return "WARNING", output, "Not applied: " + "; ".join(failed) + f". {RETRY_HINT}"


# ---------------------------------------------------------------------------
# Load balancer Services
# ---------------------------------------------------------------------------

def delete_load_balancer_services(resource, progress=None):
    """Delete the cluster's type LoadBalancer Services and wait until they are gone; returns (deleted, failed, addresses).

    Names are "namespace/name"; failed maps a name to the reason; addresses lists the IP addresses the Services had
    (status.loadBalancer.ingress[].ip), for leftover_forwarding_rules. GKE only attempts to delete load balancer
    resources with the cluster:
    https://cloud.google.com/kubernetes-engine/docs/how-to/deleting-a-cluster
    The service controller puts the finalizer service.kubernetes.io/load-balancer-cleanup on every such Service and
    the Service is not removed until the cloud load balancer is deleted, so a Service that is gone means its load
    balancer is gone:
    https://kubernetes.io/docs/tasks/access-application-cluster/create-external-load-balancer/#garbage-collecting-load-balancers
    Services API: https://kubernetes.io/docs/reference/kubernetes-api/service-resources/service-v1/
    One shared deadline of five minutes covers every Service. Raises only when the Services cannot be listed.
    Makes no Google Cloud calls.
    """
    kube = _kube(resource)
    try:
        services = _items(kube, "/api/v1/services")  # lists every namespace
        deleted, failed, waiting, addresses = [], {}, {}, []
        for svc in services:
            if (svc.get("spec") or {}).get("type") != "LoadBalancer":
                continue
            meta = svc.get("metadata") or {}
            label = f"{meta.get('namespace')}/{meta.get('name')}"
            path = f"/api/v1/namespaces/{meta.get('namespace')}/services/{meta.get('name')}"
            for ingress in ((svc.get("status") or {}).get("loadBalancer") or {}).get("ingress") or []:
                if ingress.get("ip") and ingress["ip"] not in addresses:
                    addresses.append(ingress["ip"])
            try:
                kube.delete(path)  # the finalizer keeps the object until the load balancer is removed
            except Exception as exc:  # noqa: BLE001
                failed[label] = f"could not delete the Service ({_readable(exc)})"
                continue
            _say(progress, f"Deleting Service {label} and waiting for its load balancer to go")
            waiting[label] = path
        deadline = time.time() + LB_DELETE_SECONDS
        while waiting:
            for label, path in list(waiting.items()):
                try:
                    gone = kube.get(path, allow_404=True) is None
                except Exception as exc:  # noqa: BLE001
                    failed[label] = f"could not check the Service ({_readable(exc)})"
                    del waiting[label]
                    continue
                if gone:
                    deleted.append(label)
                    del waiting[label]
            if not waiting:
                break
            if time.time() > deadline:
                for label in waiting:
                    failed[label] = ("the Service still exists after five minutes, so its load balancer may still "
                                     "be in Google Cloud")
                break
            time.sleep(LB_POLL_SECONDS)
        return deleted, failed, addresses
    finally:
        kube.close()


def _region_of(location):
    """A zonal cluster's region is its zone without the last '-x'; a regional cluster's location is the region."""
    return location.rsplit("-", 1)[0] if re.match(r"^[a-z]+-[a-z]+\d+-[a-z]$", location or "") else location


def leftover_forwarding_rules(resource, addresses):
    """Names of forwarding rules (regional in the cluster's region, and global) that still use one of the addresses.

    Reports only; a forwarding rule is never deleted. Returns [] and logs when Compute cannot be read.
    https://cloud.google.com/compute/docs/reference/rest/v1/forwardingRules/list
    https://cloud.google.com/compute/docs/reference/rest/v1/globalForwardingRules/list
    """
    found = []
    try:
        cluster = _cluster(resource)
        compute = cluster.api.compute
        region = _region_of(cluster.location)
        for address in addresses or []:
            try:
                ipaddress.ip_address(address)
            except ValueError:
                continue
            flt = f'IPAddress="{address}"'
            for request in (compute.forwardingRules().list(project=cluster.project, region=region, filter=flt),
                            compute.globalForwardingRules().list(project=cluster.project, filter=flt)):
                page = cluster.api.call(request, what=f"Listing forwarding rules for {address}") or {}
                for rule in page.get("items") or []:
                    if rule.get("name") and rule["name"] not in found:
                        found.append(rule["name"])
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not look for leftover forwarding rules: %s", exc)
        return []
    return found


# ---------------------------------------------------------------------------
# Persistent disks of the cluster's PersistentVolumes
# ---------------------------------------------------------------------------

def _pv_disk(spec, labels):
    """(project, "zones"|"regions", location, disk name) of a PV's Compute Engine disk, or None; project may be ''.

    CSI: spec.csi.volumeHandle is projects/P/zones/Z/disks/NAME or projects/P/regions/R/disks/NAME (the driver
    builds it so; a multi-zone handle has the zone 'multi-zone'). In-tree: spec.gcePersistentDisk.pdName, with the
    zone in the PV's topology label.
    https://github.com/kubernetes-sigs/gcp-compute-persistent-disk-csi-driver/blob/master/pkg/common/utils.go
    https://kubernetes.io/docs/concepts/storage/volumes/#gcepersistentdisk
    """
    csi = spec.get("csi") or {}
    if csi.get("driver") == PD_CSI_PROVISIONER:
        match = VOLUME_HANDLE_RE.match(str(csi.get("volumeHandle") or ""))
        return match.groups() if match else ("", "", "", str(csi.get("volumeHandle") or "?"))
    legacy = spec.get("gcePersistentDisk") or {}
    if legacy.get("pdName"):
        zone = next((labels[k] for k in ZONE_LABELS if labels.get(k)), "")
        return "", "zones", zone, legacy["pdName"]
    return None


def cluster_disks(resource):
    """(deletable, kept) Compute Engine persistent disks behind the cluster's PersistentVolumes.

    deletable: reclaim policy Delete and provisioned dynamically (annotation pv.kubernetes.io/provisioned-by), the
    disks Kubernetes itself deletes with their claim. GKE retains disks of deleted clusters, Delete policy included:
    https://cloud.google.com/kubernetes-engine/docs/concepts/persistent-volumes#persistent-storage-cluster-deletion
    kept: every other disk-backed PV, left in Google Cloud on purpose. Each entry is {"pv", "claim", "project",
    "zone" or "region", "disk", "reason"}. Raises when the Kubernetes API is unreachable. Call it before the cluster
    is deleted.
    """
    project = str(resource.get_cf_values_as_dict().get("gke_project_id") or "")
    kube = _kube(resource)
    try:
        pvs = _items(kube, "/api/v1/persistentvolumes")
    finally:
        kube.close()
    deletable, kept = [], []
    for pv in pvs:
        meta = pv.get("metadata") or {}
        spec = pv.get("spec") or {}
        disk = _pv_disk(spec, meta.get("labels") or {})
        if disk is None:
            continue
        disk_project, kind, location, name = disk
        claim_ref = spec.get("claimRef") or {}
        claim = f"{claim_ref.get('namespace')}/{claim_ref.get('name')}" if claim_ref.get("name") else ""
        entry = {"pv": meta.get("name") or "", "claim": claim, "project": disk_project or project,
                 "disk": name, "reason": ""}
        entry["zone" if kind == "zones" else "region"] = location
        policy = spec.get("persistentVolumeReclaimPolicy") or "Retain"
        provisioned_by = (meta.get("annotations") or {}).get(PROVISIONED_BY_ANNOTATION, "")
        if not location or location == "multi-zone":
            entry["reason"] = "its zone cannot be told"
        elif entry["project"] != project:
            entry["reason"] = f"in project {entry['project']}, not the cluster's project"
        elif policy != "Delete":
            entry["reason"] = f"reclaim policy {policy}"
        elif provisioned_by not in (PD_CSI_PROVISIONER, IN_TREE_PROVISIONER):
            entry["reason"] = "not provisioned dynamically"
        else:
            deletable.append(entry)
            continue
        kept.append(entry)
    return deletable, kept


def ownership_problem(disk, entry, project):
    """Why the disk may not be deleted for this PV entry, or '' when its own metadata proves the claim created it.

    Required: the disk is in the cluster's project, nothing uses it (users is empty), its description is the JSON
    the CSI driver writes with this PV's name and this claim's name and namespace, and, when present, the
    created-by tag names the driver.
    https://cloud.google.com/compute/docs/reference/rest/v1/disks (users, description)
    https://github.com/kubernetes-sigs/gcp-compute-persistent-disk-csi-driver/blob/master/pkg/parameters/parameters.go
    """
    if entry.get("project") != project:
        return f"it is in project {entry.get('project')}, not the cluster's project"
    if disk.get("users"):
        return "it is still attached to " + ", ".join(str(u).rsplit("/", 1)[-1] for u in disk["users"])
    try:
        tags = json.loads(disk.get("description") or "")
    except ValueError:
        tags = None
    if not isinstance(tags, dict):
        return "its description does not show it was created for a PersistentVolume"
    namespace, _, claim_name = str(entry.get("claim") or "").partition("/")
    if not entry.get("pv") or not claim_name:
        return "the PersistentVolume has no claim to compare with"
    if tags.get(TAG_PV_NAME) != entry["pv"]:
        return f"its description does not name PersistentVolume '{entry['pv']}'"
    if tags.get(TAG_PVC_NAME) != claim_name or tags.get(TAG_PVC_NAMESPACE) != namespace:
        return f"its description does not name claim '{entry['claim']}'"
    if TAG_CREATED_BY in tags and tags[TAG_CREATED_BY] != PD_CSI_PROVISIONER:
        return f"it was created by {tags[TAG_CREATED_BY]}, not {PD_CSI_PROVISIONER}"
    return ""


def _disk_requests(compute, project, entry):
    """(get request, delete request) for a zonal or regional disk.
    https://cloud.google.com/compute/docs/reference/rest/v1/disks/get
    https://cloud.google.com/compute/docs/reference/rest/v1/disks/delete
    https://cloud.google.com/compute/docs/reference/rest/v1/regionDisks/get
    https://cloud.google.com/compute/docs/reference/rest/v1/regionDisks/delete
    """
    if entry.get("zone"):
        res = compute.disks()
        args = dict(project=project, zone=entry["zone"], disk=entry["disk"])
    else:
        res = compute.regionDisks()
        args = dict(project=project, region=entry["region"], disk=entry["disk"])
    return res.get(**args), res.delete(**args), res, args


def delete_disks(resource, disks, progress=None):
    """Delete the disks (entries from cluster_disks) after the cluster is gone; returns (deleted, failed).

    deleted is a list of disk names (already-gone ones count); failed maps a disk name to the reason. Before each
    delete the disk's own metadata must prove the PersistentVolume created it (ownership_problem); a disk that
    fails any check is left alone. The cluster delete can finish before its node VMs are gone, so a disk whose only
    problem is that a VM still uses it is checked again until the deadline. One shared deadline of five minutes
    covers that and waiting for the deletions to finish.
    """
    deleted, failed = [], {}
    entries = list(disks or [])
    if not entries:
        return deleted, failed
    try:
        cluster = _cluster(resource)
        api, project = cluster.api, cluster.project
    except Exception as exc:  # noqa: BLE001
        return deleted, {e["disk"]: f"could not reach Google Cloud ({_readable(exc)})" for e in entries}
    waiting = []
    deadline = time.time() + DISK_DELETE_SECONDS
    while entries or waiting:
        for entry in list(entries):
            name = entry["disk"]
            try:
                get_req, delete_req, res, args = _disk_requests(api.compute, project, entry)
                disk = api.call(get_req, what=f"Reading disk {name}", allow_404=True)
                if disk is None:
                    deleted.append(name)
                    _say(progress, f"Disk {name} was already gone")
                    entries.remove(entry)
                    continue
                problem = ownership_problem(disk, entry, project)
                if (problem and disk.get("users") and time.time() < deadline
                        and not ownership_problem(dict(disk, users=[]), entry, project)):
                    continue  # only still attached to a node VM that is being deleted: look again
                entries.remove(entry)
                if problem:
                    failed[name] = f"kept: {problem}"
                    continue
                api.call(delete_req, what=f"Deleting disk {name}", allow_404=True)
                _say(progress, f"Deleting disk {name}")
                waiting.append((name, res, args))
            except Exception as exc:  # noqa: BLE001
                failed[name] = _readable(exc)
                if entry in entries:
                    entries.remove(entry)
        for item in list(waiting):
            name, res, args = item
            try:
                if api.call(res.get(**args), what=f"Checking disk {name}", allow_404=True) is None:
                    deleted.append(name)
                    waiting.remove(item)
            except Exception as exc:  # noqa: BLE001
                failed[name] = _readable(exc)
                waiting.remove(item)
        if not entries and not waiting:
            break
        if time.time() > deadline:
            for name, _, _ in waiting:
                failed[name] = "the delete was sent but the disk still exists after five minutes"
            waiting = []
            if not entries:
                break
            continue  # one last pass: past the deadline a disk still attached is reported as kept
        time.sleep(DISK_POLL_SECONDS)
    return deleted, failed
