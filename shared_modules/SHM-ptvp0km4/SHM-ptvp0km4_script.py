"""
Shared module: azure_aks

Azure Kubernetes Service helpers for the Azure Kubernetes Service blueprint,
its day-2 actions, the AKS Namespace blueprint, and the Azure AKS Cluster UI
extension. It has four parts:

1. ``ArmClient`` -- Azure Resource Manager over HTTPS, authenticated as a
   CloudBolt Azure resource handler's service principal. Plain REST rather
   than the azure-mgmt-containerservice SDK, so the plugins do not depend on
   the SDK version an appliance ships. Long-running operations are followed
   through their Azure-AsyncOperation or Location header.

2. ``AKSCluster`` -- one managed cluster: read it, its upgrade profile, its
   agent pools (node pools), and their upgrade profiles; create, scale,
   upgrade, and delete node pools; upgrade the control plane; read the
   admin and user kubeconfigs. Every call cites the REST reference it follows
   (docs/agents/external-apis.md).

3. CloudBolt-side helpers -- the custom fields stamped on a Kubernetes
   Cluster resource and on its AKS Node Pool sub-resources, the Azure
   environments a group may order into, the Kubernetes container orchestrator
   and per-cluster Environment that let CloudBolt (and the namespace
   blueprint) reach the cluster's API server, and the CloudBolt groups
   entitled to that Environment (who may order namespaces on the cluster).

4. Generic ARM helpers the namespace module builds on: role assignments and
   user-assigned managed identities with federated credentials.

5. Day-2 power and baseline helpers: ``require_running`` (the guard day-2
   actions call, because AKS takes only start and delete on a stopped
   cluster), ``set_cluster_power`` (start or stop by hand), ``apply_baseline``
   with ``baseline_properties`` / ``baseline_missing`` / ``baseline_rows`` /
   ``stamp_default_storage_class`` (the default settings that stand in for the
   EKS default add-ons), and the power schedule engine
   (``scheduled_clusters``, ``start_power_schedule``,
   ``finish_power_schedules``, ``power_schedule_status``) that the recurring
   job Stop and Start AKS Clusters on Power Schedule runs. Each node pool has a
   power schedule policy (follow or always_on, ``cluster_power_schedule``): when
   a User pool is always on, a scheduled off stops only the User pools that
   follow (``schedule_off_plan``) and keeps the cluster running.

The Kubernetes Cluster resource type is shared with the AWS EKS blueprint;
an AKS cluster is told apart by its ``aks_cluster_name`` value.

Import from plugins as::

    from shared_modules.azure_aks import AKSCluster, AKSError, cluster_for_resource, ...

Shared-module code is cached by the running CloudBolt process: after changing
this file and syncing, restart CloudBolt for the change to take effect.
"""

import base64
import datetime
import json
import re
import time
import uuid

import requests
import yaml
from django.db.models import Q
from zoneinfo import ZoneInfo

from common.methods import set_progress
from infrastructure.models import CustomField, Environment
from resources.models import Resource, ResourceType
from shared_modules import cluster_power_schedule
from utilities.helpers import get_ssl_verification
from utilities.logger import ThreadLogger

logger = ThreadLogger(__name__)

# ---------------------------------------------------------------------------
# API versions (stable, non-preview), one per resource provider
# ---------------------------------------------------------------------------

# https://learn.microsoft.com/en-us/rest/api/aks/managed-clusters
# https://learn.microsoft.com/en-us/rest/api/aks/agent-pools
# https://learn.microsoft.com/en-us/rest/api/aks/managed-namespaces
AKS_API_VERSION = "2026-07-01"
# https://learn.microsoft.com/en-us/rest/api/authorization/role-assignments
AUTHORIZATION_API_VERSION = "2022-04-01"
# https://learn.microsoft.com/en-us/rest/api/managedidentity/user-assigned-identities
# https://learn.microsoft.com/en-us/rest/api/managedidentity/federated-identity-credentials
MSI_API_VERSION = "2024-11-30"
# https://learn.microsoft.com/en-us/rest/api/kubernetesconfiguration/extensions/extensions/list
EXTENSIONS_API_VERSION = "2025-03-01"
# https://learn.microsoft.com/en-us/rest/api/resources/resource-groups
RESOURCES_API_VERSION = "2021-04-01"

REQUEST_TIMEOUT = 60
POLL_SECONDS = 15

# Entra ID login and ARM endpoints per Azure cloud, keyed by the handler's
# cloud_environment value. Mirrors shared_modules/azure_management_locks.
_CLOUD_ENDPOINTS = {
    "PUBLIC": ("https://login.microsoftonline.com", "https://management.azure.com",
               "https://portal.azure.com"),
    "US_GOV": ("https://login.microsoftonline.us", "https://management.usgovcloudapi.net",
               "https://portal.azure.us"),
    "CHINA": ("https://login.chinacloudapi.cn", "https://management.chinacloudapi.cn",
              "https://portal.azure.cn"),
    "GERMAN": ("https://login.microsoftonline.de", "https://management.microsoftazure.de",
               "https://portal.microsoftazure.de"),
}

# The resource types this module stamps. kubernetes_cluster is shared with the
# AWS EKS blueprint; aks_node_pool is the AKS counterpart of eks_nodegroup.
CLUSTER_RESOURCE_TYPE = "kubernetes_cluster"
NODE_POOL_RESOURCE_TYPE = "aks_node_pool"
NAMESPACE_RESOURCE_TYPE = "kubernetes_namespace"
CLUSTER_ORCHESTRATOR_FIELD = "container_orchestrator_id"

# The field that marks a Kubernetes Cluster resource as an AKS cluster.
AKS_MARKER_FIELD = "aks_cluster_name"

# Azure resource names: AKS cluster names are 1-63 characters of letters,
# digits, underscores, and hyphens, starting and ending with a letter or digit.
# https://learn.microsoft.com/en-us/azure/azure-resource-manager/management/resource-name-rules#microsoftcontainerservice
CLUSTER_NAME_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9_-]{0,61}[A-Za-z0-9])?$")
# Linux node pool names: 1-12 lowercase letters and digits, starting with a letter.
# https://learn.microsoft.com/en-us/azure/aks/create-node-pools#limitations
NODE_POOL_NAME_RE = re.compile(r"^[a-z][a-z0-9]{0,11}$")
GUID_RE = re.compile(r"^[0-9a-fA-F]{8}-([0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}$")


class AKSError(Exception):
    """A readable Azure or AKS failure. ``code`` is the ARM error code when known."""

    def __init__(self, message, status_code=None, code=""):
        super().__init__(message)
        self.status_code = status_code
        self.code = code or ""


class AKSStoppedError(AKSError):
    """The cluster is stopped, or is stopping or starting, so AKS takes no other operation on it."""


POWER_RUNNING = "Running"
POWER_STOPPED = "Stopped"
# Plugin names of the two day-2 actions this module's messages point to.
POWER_ACTION_NAME = "Start or Stop AKS Cluster"
POOL_POLICY_ACTION_NAME = "Set AKS Node Pool Power Schedule Policy"
BASELINE_ACTION_NAME = "Apply AKS Cluster Baseline"


# ---------------------------------------------------------------------------
# Azure Resource Manager client
# ---------------------------------------------------------------------------

def cloud_endpoints(rh):
    """(login_base, arm_base, portal_base) for the handler's Azure cloud."""
    cloud = getattr(rh, "cloud_environment", "PUBLIC") or "PUBLIC"
    return _CLOUD_ENDPOINTS.get(cloud, _CLOUD_ENDPOINTS["PUBLIC"])


def _error_parts(resp):
    """(code, message) from an ARM or Entra error body; never includes headers."""
    try:
        body = resp.json() or {}
    except ValueError:
        body = {}
    err = body.get("error") if isinstance(body, dict) else None
    if isinstance(err, dict):
        return err.get("code") or "", err.get("message") or ""
    if err:
        return str(err), str(body.get("error_description", ""))
    return "", f"HTTP {resp.status_code}: {(resp.text or '')[:300]}"


class ArmClient:
    """ARM calls for one Azure resource handler's subscription."""

    def __init__(self, rh):
        self.rh = rh
        self.login_base, self.arm_base, self.portal_base = cloud_endpoints(rh)
        # The Azure subscription id is the handler's inherited `serviceaccount`.
        self.subscription_id = getattr(rh, "serviceaccount", None)
        if not self.subscription_id:
            raise AKSError(f"Azure handler '{rh}' has no subscription id (serviceaccount).")
        self.tenant_id = getattr(rh, "azure_tenant_id", "") or ""
        self._token = None
        self._token_expiry = 0.0

    # ---- auth --------------------------------------------------------------
    def _get_token(self):
        """A bearer token for ARM, cached until shortly before it expires.

        The handler's own service principal through the OAuth2
        client-credentials grant; when the handler has no client secret
        (certificate or managed identity), the SDK credential CloudBolt
        already built for it.
        https://learn.microsoft.com/en-us/entra/identity-platform/v2-oauth2-client-creds-grant-flow
        """
        if self._token and time.time() < self._token_expiry - 60:
            return self._token
        client_id = getattr(self.rh, "client_id", None)
        secret = getattr(self.rh, "secret", None)
        if client_id and secret and self.tenant_id:
            try:
                resp = requests.post(
                    f"{self.login_base}/{self.tenant_id}/oauth2/v2.0/token",
                    data={
                        "grant_type": "client_credentials",
                        "client_id": client_id,
                        "client_secret": secret,
                        "scope": f"{self.arm_base}/.default",
                    },
                    timeout=REQUEST_TIMEOUT,
                    verify=get_ssl_verification(),
                )
            except requests.exceptions.RequestException as exc:
                raise AKSError(f"Could not reach {self.login_base}: {exc}")
            if resp.status_code != 200:
                code, message = _error_parts(resp)
                raise AKSError(f"Token request failed: {code}: {message}", resp.status_code, code)
            body = resp.json()
            self._token = body["access_token"]
            self._token_expiry = time.time() + int(body.get("expires_in", 3000))
            return self._token
        try:
            access = self.rh.get_api_wrapper().credentials.get_token(f"{self.arm_base}/.default")
        except Exception as exc:  # noqa: BLE001 - any credential failure is a token failure
            raise AKSError(f"Could not obtain an ARM token from the handler credential: {exc}")
        self._token = access.token
        self._token_expiry = float(getattr(access, "expires_on", time.time() + 3000))
        return self._token

    # ---- transport ---------------------------------------------------------
    def request(self, method, path, body=None, params=None, api_version=AKS_API_VERSION):
        """One ARM call; returns the response whatever its status.

        ``path`` is relative to the ARM base, or an absolute URL (a nextLink or
        an async-operation URL) that already carries its api-version. One 429
        is retried after Retry-After.
        """
        absolute = path.startswith("http")
        url = path if absolute else f"{self.arm_base}{path}"
        query = dict(params or {})
        if not absolute and api_version:
            query.setdefault("api-version", api_version)
        headers = {"Authorization": f"Bearer {self._get_token()}", "Content-Type": "application/json"}
        for attempt in range(2):
            try:
                resp = requests.request(
                    method, url, headers=headers, json=body, params=query,
                    timeout=REQUEST_TIMEOUT, verify=get_ssl_verification(),
                )
            except requests.exceptions.RequestException as exc:
                raise AKSError(f"Could not reach {self.arm_base}: {exc}")
            if resp.status_code != 429 or attempt:
                return resp
            try:
                delay = min(int(resp.headers.get("Retry-After", "10")), 60)
            except ValueError:
                delay = 10
            logger.warning("ARM throttled %s %s; retrying in %ss", method, url, delay)
            time.sleep(delay)
        return resp

    def call(self, method, path, body=None, params=None, api_version=AKS_API_VERSION,
             ok=(200, 201, 202, 204), allow_404=False, what=""):
        """``request`` that raises AKSError unless the status is in ``ok``.

        Returns the response, or None for a 404 when ``allow_404``.
        """
        resp = self.request(method, path, body=body, params=params, api_version=api_version)
        if resp.status_code == 404 and allow_404:
            return None
        if resp.status_code not in ok:
            code, message = _error_parts(resp)
            prefix = f"{what} failed" if what else f"{method} {path.split('?')[0]} failed"
            raise AKSError(f"{prefix}: {code + ': ' if code else ''}{message}", resp.status_code, code)
        return resp

    def get_json(self, path, api_version=AKS_API_VERSION, params=None, allow_404=False, what=""):
        resp = self.call("GET", path, params=params, api_version=api_version,
                         ok=(200,), allow_404=allow_404, what=what)
        if resp is None:
            return None
        return resp.json() if resp.content else {}

    def list_json(self, path, api_version=AKS_API_VERSION, params=None, what=""):
        """GET a list result, following nextLink; returns the ``value`` items."""
        items, next_path, next_params = [], path, params
        while next_path:
            data = self.get_json(next_path, api_version=api_version, params=next_params, what=what)
            items.extend(data.get("value") or [])
            next_path, next_params = data.get("nextLink"), None
        return items

    def wait(self, resp, what="operation", timeout=3600, progress=True):
        """Follow a long-running operation to its end. Returns the final status text.

        Azure-AsyncOperation (preferred) answers {status: InProgress |
        Succeeded | Failed | Canceled, error}; a Location URL answers 202
        until done, then 200 or 204. A response with neither header finished
        synchronously.
        https://learn.microsoft.com/en-us/azure/azure-resource-manager/management/async-operations
        """
        async_url = resp.headers.get("Azure-AsyncOperation") or resp.headers.get("azure-asyncoperation")
        location = resp.headers.get("Location") or resp.headers.get("location")
        if not async_url and not location:
            return "Succeeded"
        started = time.time()
        deadline = started + timeout
        last_report = started
        while time.time() < deadline:
            delay = POLL_SECONDS
            try:
                delay = max(5, min(int(resp.headers.get("Retry-After", POLL_SECONDS)), 60))
            except (TypeError, ValueError):
                pass
            time.sleep(delay)
            if async_url:
                resp = self.request("GET", async_url, api_version=None)
                if resp.status_code >= 400:
                    code, message = _error_parts(resp)
                    raise AKSError(f"{what} status check failed: {code}: {message}", resp.status_code, code)
                body = resp.json() if resp.content else {}
                status = str(body.get("status") or "InProgress")
                if status.lower() in ("succeeded",):
                    return "Succeeded"
                if status.lower() in ("failed", "canceled", "cancelled"):
                    err = body.get("error") or {}
                    raise AKSError(
                        f"{what} {status.lower()}: {err.get('code', '')}: {err.get('message', '')}".strip(),
                        code=err.get("code", ""),
                    )
            else:
                resp = self.request("GET", location, api_version=None)
                if resp.status_code in (200, 201, 204):
                    return "Succeeded"
                if resp.status_code != 202:
                    code, message = _error_parts(resp)
                    raise AKSError(f"{what} failed: {code}: {message}", resp.status_code, code)
                status = "InProgress"
            if progress and time.time() - last_report >= 60:
                last_report = time.time()
                set_progress(f"{what} is {status} ({int((last_report - started) // 60)} min)", increment_tasks=1)
        raise AKSError(f"{what} did not finish within {timeout // 60} minutes.")


# ---------------------------------------------------------------------------
# Resource ids
# ---------------------------------------------------------------------------

def parse_resource_id(resource_id):
    """(subscription, resource_group, name) of an ARM resource id; missing parts are ''.

    /subscriptions/{sub}/resourceGroups/{rg}/providers/{ns}/{type}/{name}
    See docs/agents/common-patterns.md (Parsing Azure Resource IDs).
    """
    parts = str(resource_id or "").strip("/").split("/")
    lowered = [p.lower() for p in parts]
    sub = parts[lowered.index("subscriptions") + 1] if "subscriptions" in lowered else ""
    rg = parts[lowered.index("resourcegroups") + 1] if "resourcegroups" in lowered else ""
    return sub, rg, parts[-1] if parts and parts[-1] else ""


# Codes ARM answers a GET with (HTTP 404) when the resource itself, its parent
# resource, or its resource group does not exist. Anything else proves
# nothing: SubscriptionNotFound also covers a principal that lost access, and
# AuthorizationFailed, throttling, and timeouts say nothing about the resource.
#   https://learn.microsoft.com/en-us/azure/azure-resource-manager/troubleshooting/error-not-found
#   https://learn.microsoft.com/en-us/azure/azure-resource-manager/troubleshooting/common-deployment-errors
GONE_ERROR_CODES = ("ResourceNotFound", "NotFound", "ParentResourceNotFound", "ResourceGroupNotFound")


def resource_gone(arm, resource_id, api_version=AKS_API_VERSION):
    """True when Azure confirms the resource no longer exists, False when it
    exists. Raises AKSError when the answer proves neither."""
    try:
        arm.call("GET", resource_id, api_version=api_version, ok=(200,),
                 what=f"Checking whether {resource_id} still exists")
        return False
    except AKSError as exc:
        if exc.status_code == 404 and exc.code in GONE_ERROR_CODES:
            return True
        raise


def cluster_id(subscription_id, resource_group, name):
    return (
        f"/subscriptions/{subscription_id}/resourceGroups/{resource_group}"
        f"/providers/Microsoft.ContainerService/managedClusters/{name}"
    )


# ---------------------------------------------------------------------------
# One managed cluster
# ---------------------------------------------------------------------------

# Properties ARM reports but a PUT must not send back. AKS ignores most
# read-only properties, but sending fewer keeps the round trip predictable.
# https://learn.microsoft.com/en-us/rest/api/aks/agent-pools/create-or-update
_POOL_READ_ONLY = (
    "provisioningState", "currentOrchestratorVersion", "nodeImageVersion", "eTag",
)
# https://learn.microsoft.com/en-us/rest/api/aks/managed-clusters/create-or-update
_CLUSTER_READ_ONLY = (
    "provisioningState", "powerState", "maxAgentPools", "currentKubernetesVersion",
    "fqdn", "azurePortalFQDN", "privateFQDN", "resourceUID", "eTag",
)


class AKSCluster:
    """A managed cluster, addressed by subscription (through ``arm``), resource group, and name."""

    def __init__(self, arm, resource_group, name):
        self.arm = arm
        self.resource_group = resource_group
        self.name = name
        self.id = cluster_id(arm.subscription_id, resource_group, name)

    # -- the cluster ----------------------------------------------------------
    def get(self, allow_404=False):
        """GET managedClusters/{name}.
        https://learn.microsoft.com/en-us/rest/api/aks/managed-clusters/get
        """
        return self.arm.get_json(self.id, allow_404=allow_404, what=f"Reading AKS cluster '{self.name}'")

    def upgrade_profile(self):
        """GET managedClusters/{name}/upgradeProfiles/default.

        properties.controlPlaneProfile {kubernetesVersion, upgrades[{kubernetesVersion, isPreview}]}
        and properties.agentPoolProfiles[] the same per pool.
        https://learn.microsoft.com/en-us/rest/api/aks/managed-clusters/get-upgrade-profile
        """
        return self.arm.get_json(
            f"{self.id}/upgradeProfiles/default", what=f"Reading upgrades for '{self.name}'"
        )

    def put(self, body, what=""):
        """PUT managedClusters/{name} and wait for it. Returns the cluster as AKS reports it.
        https://learn.microsoft.com/en-us/rest/api/aks/managed-clusters/create-or-update
        """
        label = what or f"Updating AKS cluster '{self.name}'"
        resp = self.arm.call("PUT", self.id, body=body, ok=(200, 201), what=label)
        self.arm.wait(resp, what=label)
        return self.get()

    def update(self, mutate, what=""):
        """Read the cluster, let ``mutate(properties)`` change it, and PUT it back.

        AKS has no PATCH for cluster properties (PATCH only updates tags), so
        changes are a GET, change, PUT round trip, as the Azure CLI does.
        https://learn.microsoft.com/en-us/rest/api/aks/managed-clusters/update-tags
        """
        current = self.get()
        body = {
            "location": current["location"],
            "tags": current.get("tags") or {},
            "sku": current.get("sku"),
            "identity": _writable_identity(current.get("identity")),
            "properties": dict(current.get("properties") or {}),
        }
        body = {k: v for k, v in body.items() if v is not None}
        # mutate sees the read-only values too (currentOrchestratorVersion, ...);
        # they are dropped before the PUT.
        mutate(body["properties"])
        for key in _CLUSTER_READ_ONLY:
            body["properties"].pop(key, None)
        for profile in body["properties"].get("agentPoolProfiles") or []:
            for key in _POOL_READ_ONLY:
                profile.pop(key, None)
        return self.put(body, what=what)

    def upgrade_control_plane(self, version, include_node_pools=False):
        """Upgrade the control plane to ``version``; node pools follow only when asked.

        The AKS API upgrades the control plane through kubernetesVersion; an
        agentPoolProfiles entry whose orchestratorVersion is left as it is
        stays on its version, which is what ``az aks upgrade
        --control-plane-only`` sends.
        https://learn.microsoft.com/en-us/azure/aks/upgrade-aks-cluster
        """
        def mutate(props):
            props["kubernetesVersion"] = version
            for profile in props.get("agentPoolProfiles") or []:
                if include_node_pools:
                    profile["orchestratorVersion"] = version
                elif not profile.get("orchestratorVersion"):
                    # Pin the pool explicitly so it is not upgraded with the control plane.
                    profile["orchestratorVersion"] = profile.get("currentOrchestratorVersion") or ""
        return self.update(mutate, what=f"Upgrading '{self.name}' to Kubernetes {version}")

    def request_start(self):
        """POST managedClusters/{name}/start without waiting; returns the response (202 with a Location header).
        https://learn.microsoft.com/en-us/rest/api/aks/managed-clusters/start
        https://learn.microsoft.com/en-us/azure/aks/start-stop-cluster
        """
        return self.arm.call("POST", f"{self.id}/start", ok=(200, 202, 204), what=f"Starting '{self.name}'")

    def request_stop(self):
        """POST managedClusters/{name}/stop without waiting; returns the response (202 with a Location header).
        https://learn.microsoft.com/en-us/rest/api/aks/managed-clusters/stop
        https://learn.microsoft.com/en-us/azure/aks/start-stop-cluster
        """
        return self.arm.call("POST", f"{self.id}/stop", ok=(200, 202, 204), what=f"Stopping '{self.name}'")

    def start(self):
        """POST managedClusters/{name}/start and wait.
        https://learn.microsoft.com/en-us/rest/api/aks/managed-clusters/start
        """
        self.arm.wait(self.request_start(), what=f"Starting '{self.name}'")

    def stop(self):
        """POST managedClusters/{name}/stop and wait.
        https://learn.microsoft.com/en-us/rest/api/aks/managed-clusters/stop
        """
        self.arm.wait(self.request_stop(), what=f"Stopping '{self.name}'")

    def delete(self):
        """DELETE managedClusters/{name} and wait. Returns False when it was already gone.
        https://learn.microsoft.com/en-us/rest/api/aks/managed-clusters/delete
        """
        resp = self.arm.call("DELETE", self.id, ok=(200, 202, 204), allow_404=True,
                             what=f"Deleting AKS cluster '{self.name}'")
        if resp is None or resp.status_code == 204:
            return resp is not None
        self.arm.wait(resp, what=f"Deleting AKS cluster '{self.name}'")
        return True

    # -- credentials -----------------------------------------------------------
    def _kubeconfig(self, action, params=None):
        resp = self.arm.call("POST", f"{self.id}/{action}", params=params, ok=(200,),
                             what=f"Reading credentials of '{self.name}'")
        kubeconfigs = (resp.json() or {}).get("kubeconfigs") or []
        if not kubeconfigs:
            raise AKSError(f"AKS returned no kubeconfig for '{self.name}'.")
        return base64.b64decode(kubeconfigs[0]["value"]).decode("utf-8")

    def admin_kubeconfig(self):
        """POST listClusterAdminCredential: the local admin kubeconfig (a secret).

        Fails with BadRequest when the cluster disables local accounts.
        https://learn.microsoft.com/en-us/rest/api/aks/managed-clusters/list-cluster-admin-credentials
        """
        return self._kubeconfig("listClusterAdminCredential")

    def user_kubeconfig(self, exec_format=True):
        """POST listClusterUserCredential, format=exec for Entra ID clusters.

        For a cluster with Microsoft Entra ID integration the kubeconfig holds
        no secret: the cluster CA and an exec block that runs kubelogin.
        https://learn.microsoft.com/en-us/rest/api/aks/managed-clusters/list-cluster-user-credentials
        """
        return self._kubeconfig("listClusterUserCredential", params={"format": "exec"} if exec_format else None)

    # -- node pools ------------------------------------------------------------
    def pools_path(self, pool=""):
        return f"{self.id}/agentPools" + (f"/{pool}" if pool else "")

    def list_pools(self):
        """GET agentPools: every node pool, sorted by name.
        https://learn.microsoft.com/en-us/rest/api/aks/agent-pools/list
        """
        pools = self.arm.list_json(self.pools_path(), what=f"Listing node pools of '{self.name}'")
        return sorted(pools, key=lambda p: p.get("name", ""))

    def get_pool(self, pool, allow_404=False):
        """GET agentPools/{pool}.
        https://learn.microsoft.com/en-us/rest/api/aks/agent-pools/get
        """
        return self.arm.get_json(self.pools_path(pool), allow_404=allow_404, what=f"Reading node pool '{pool}'")

    def put_pool(self, pool, properties, what=""):
        """PUT agentPools/{pool} with ``properties`` and wait. Returns the pool as AKS reports it.
        https://learn.microsoft.com/en-us/rest/api/aks/agent-pools/create-or-update
        """
        label = what or f"Updating node pool '{pool}'"
        resp = self.arm.call("PUT", self.pools_path(pool), body={"properties": properties},
                             ok=(200, 201), what=label)
        self.arm.wait(resp, what=label)
        return self.get_pool(pool)

    def update_pool(self, pool, mutate, what=""):
        """Read the pool, let ``mutate(properties)`` change it, and PUT it back.

        Agent pools have no PATCH; a PUT carries the whole pool, so the
        current properties are sent back with the change applied.
        """
        current = self.get_pool(pool)
        props = dict(current.get("properties") or {})
        mutate(props)
        for key in _POOL_READ_ONLY:
            props.pop(key, None)
        return self.put_pool(pool, props, what=what)

    def delete_pool(self, pool):
        """DELETE agentPools/{pool} and wait. Returns False when it was already gone.
        https://learn.microsoft.com/en-us/rest/api/aks/agent-pools/delete
        """
        label = f"Deleting node pool '{pool}'"
        resp = self.arm.call("DELETE", self.pools_path(pool), ok=(200, 202, 204), allow_404=True, what=label)
        if resp is None:
            return False
        if resp.status_code != 204:
            self.arm.wait(resp, what=label)
        return True

    def pool_upgrade_profile(self, pool):
        """GET agentPools/{pool}/upgradeProfiles/default.

        properties {kubernetesVersion, upgrades[{kubernetesVersion, isPreview}], latestNodeImageVersion}
        https://learn.microsoft.com/en-us/rest/api/aks/agent-pools/get-upgrade-profile
        """
        return self.arm.get_json(f"{self.pools_path(pool)}/upgradeProfiles/default",
                                 what=f"Reading upgrades for node pool '{pool}'")

    def upgrade_node_image(self, pool):
        """POST agentPools/{pool}/upgradeNodeImageVersion and wait.
        https://learn.microsoft.com/en-us/rest/api/aks/agent-pools/upgrade-node-image-version
        """
        label = f"Updating the node image of '{pool}'"
        resp = self.arm.call("POST", f"{self.pools_path(pool)}/upgradeNodeImageVersion",
                             ok=(200, 202), what=label)
        self.arm.wait(resp, what=label)
        return self.get_pool(pool)

    def request_pool_power(self, pool, code, saved=None):
        """PUT agentPools/{pool} with properties.powerState.code Stopped or Running, without waiting.

        A node pool is stopped or started by setting powerState on the pool,
        the way az aks nodepool stop and start do: the pool is read and put
        back with the new power state. Only a User pool that is Running with
        provisioningState Succeeded can be stopped; only a Stopped pool can be
        started; the cluster must be running; a cluster with node
        auto-provisioning cannot stop pools. ``saved`` is the size remembered
        before a stop ({"count", "min", "max"}); on a start it restores a count
        the GET reports as null or 0, since ARM may report no nodes for a
        stopped pool. Returns the response.
        https://learn.microsoft.com/en-us/rest/api/aks/agent-pools/create-or-update
        https://learn.microsoft.com/en-us/azure/aks/start-stop-nodepools
        """
        verb = "Stopping" if code == POWER_STOPPED else "Starting"
        current = self.get_pool(pool)
        props = dict(current.get("properties") or {})
        props["powerState"] = {"code": code}
        if code == POWER_RUNNING and saved and not props.get("count") and saved.get("count"):
            props["count"] = saved["count"]
            if props.get("enableAutoScaling"):
                for key, saved_key in (("minCount", "min"), ("maxCount", "max")):
                    if saved.get(saved_key) is not None:
                        props[key] = saved[saved_key]
        for key in _POOL_READ_ONLY:
            props.pop(key, None)
        return self.arm.call("PUT", self.pools_path(pool), body={"properties": props},
                             ok=(200, 201), what=f"{verb} node pool '{pool}'")

    def set_pool_power(self, pool, code, saved=None):
        """Stop (code Stopped) or start (code Running) a node pool and wait. Returns the pool."""
        resp = self.request_pool_power(pool, code, saved=saved)
        self.arm.wait(resp, what=f"{'Stopping' if code == POWER_STOPPED else 'Starting'} node pool '{pool}'")
        return self.get_pool(pool)

    # -- extensions --------------------------------------------------------------
    def list_extensions(self):
        """Cluster extensions (Flux, Dapr, ...) with their versions; [] when none or unreadable.

        GET {cluster}/providers/Microsoft.KubernetesConfiguration/extensions
        https://learn.microsoft.com/en-us/rest/api/kubernetesconfiguration/extensions/extensions/list
        """
        try:
            return self.arm.list_json(
                f"{self.id}/providers/Microsoft.KubernetesConfiguration/extensions",
                api_version=EXTENSIONS_API_VERSION, what="Listing cluster extensions",
            )
        except AKSError as exc:
            logger.info("No extensions listed for %s: %s", self.name, exc)
            return []


def _writable_identity(identity):
    """The cluster identity as a PUT accepts it (principalId and tenantId are read-only)."""
    if not identity:
        return None
    result = {"type": identity.get("type")}
    if identity.get("userAssignedIdentities"):
        result["userAssignedIdentities"] = {key: {} for key in identity["userAssignedIdentities"]}
    return result


# ---------------------------------------------------------------------------
# Kubernetes versions in a region
# ---------------------------------------------------------------------------

def kubernetes_versions(arm, location):
    """Supported minor versions in ``location``, newest first.

    GET /subscriptions/{sub}/providers/Microsoft.ContainerService/locations/{location}/kubernetesVersions
    values[] {version, isDefault, isPreview, patchVersions{patch: {upgrades}}, capabilities.supportPlan}
    https://learn.microsoft.com/en-us/rest/api/aks/managed-clusters/list-kubernetes-versions
    Returns [{"version", "is_default", "is_preview", "latest_patch", "support_plans"}].
    """
    data = arm.get_json(
        f"/subscriptions/{arm.subscription_id}/providers/Microsoft.ContainerService"
        f"/locations/{location}/kubernetesVersions",
        what=f"Listing Kubernetes versions in {location}",
    )
    versions = []
    for item in data.get("values") or []:
        patches = sorted((item.get("patchVersions") or {}).keys(), key=version_key)
        versions.append({
            "version": item.get("version"),
            "is_default": bool(item.get("isDefault")),
            "is_preview": bool(item.get("isPreview")),
            "latest_patch": patches[-1] if patches else item.get("version"),
            "support_plans": list((item.get("capabilities") or {}).get("supportPlan") or []),
        })
    return sorted(versions, key=lambda v: version_key(v["version"]), reverse=True)


def version_key(version):
    """Sort key for '1.31' or '1.31.2'."""
    return tuple(int(p) if p.isdigit() else 0 for p in re.split(r"[.-]", str(version or "")))


def minor(version):
    """'1.31.2' -> '1.31'."""
    return ".".join(str(version or "").split(".")[:2])


# ---------------------------------------------------------------------------
# CloudBolt: environments, resources, and custom fields
# ---------------------------------------------------------------------------

def resolve_group(group):
    """The group kwarg arrives as a Group or as its name depending on caller."""
    from accounts.models import Group

    if group is None or isinstance(group, Group):
        return group
    return Group.objects.filter(name=str(group)).first()


def azure_environments_for_group(group):
    """Azure environments the group may order into, sorted by name.

    ``Group.get_available_environments()`` returns the environments entitled
    to the group (and its ancestors) plus every unconstrained environment;
    only those backed by an Azure resource handler are kept
    (docs/agents/rbac-and-security.md).
    """
    if group is None:
        return []
    available_ids = [env.id for env in group.get_available_environments()]
    return list(
        Environment.objects.filter(
            id__in=available_ids, resource_handler__resource_technology__slug="azure_arm"
        ).order_by("name")
    )


def handler_for_environment(env):
    """The cast Azure handler behind an Environment, or raise AKSError."""
    rh = env.resource_handler.cast() if env and env.resource_handler_id else None
    if rh is None or not hasattr(rh, "azure_tenant_id"):
        raise AKSError(f"Environment '{env}' is not backed by an Azure resource handler.")
    return rh


def environment_resource_groups(env):
    """Resource groups an Azure environment offers (its resource_group_arm options)."""
    values = env.custom_field_options.filter(field__name="resource_group_arm")
    return sorted({v.str_value for v in values if v.str_value}, key=str.lower)


def environment_node_sizes(env):
    """VM sizes an Azure environment offers (its node_size options)."""
    return sorted({str(v.value) for v in env.get_cfvs_for_custom_field("node_size") if v.value}, key=str.lower)


def is_aks_cluster(resource):
    """True for a Kubernetes Cluster resource of the Azure Kubernetes Service blueprint."""
    if resource is None or getattr(resource.resource_type, "name", "") != CLUSTER_RESOURCE_TYPE:
        return False
    return bool(resource.get_cf_values_as_dict().get(AKS_MARKER_FIELD))


def cluster_for_resource(resource):
    """An ``AKSCluster`` for a Kubernetes Cluster resource of this blueprint.

    The handler comes from the environment the cluster was ordered into
    (``env_id``) or, for a discovered cluster, from ``azure_rh_id``; the
    resource group and name from ``aks_resource_group`` and
    ``aks_cluster_name``. The handler stays server-side
    (docs/agents/rbac-and-security.md).
    """
    from resourcehandlers.azure_arm.models import AzureARMHandler

    values = resource.get_cf_values_as_dict()
    name = values.get(AKS_MARKER_FIELD)
    resource_group = values.get("aks_resource_group")
    if not name or not resource_group:
        raise AKSError(
            f"Resource '{resource.name}' records no AKS cluster (aks_cluster_name and "
            "aks_resource_group); run the Azure Kubernetes Service blueprint's discovery."
        )
    rh = None
    env_id = values.get("env_id")
    if env_id:
        env = Environment.objects.filter(id=int(str(env_id).strip())).first()
        if env is not None and env.resource_handler_id:
            rh = env.resource_handler.cast()
    if rh is None and values.get("azure_rh_id"):
        rh = AzureARMHandler.objects.filter(id=int(str(values["azure_rh_id"]).strip())).first()
    if rh is None:
        raise AKSError(f"Resource '{resource.name}' records no Azure environment or handler (env_id, azure_rh_id).")
    return AKSCluster(ArmClient(rh), resource_group, name)


def portal_url(arm, resource_id, blade="overview"):
    """Azure portal link to a resource: {portal}/#@{tenant}/resource{id}/{blade}."""
    tenant = f"@{arm.tenant_id}" if arm.tenant_id else ""
    return f"{arm.portal_base}/#{tenant}/resource{resource_id}/{blade}"


# https://learn.microsoft.com/en-us/rest/api/resources/subscriptions/get
SUBSCRIPTIONS_API_VERSION = "2022-12-01"


def subscription_display_name(arm):
    """The display name of the handler's subscription, as the Azure portal shows it.

    GET /subscriptions/{subscriptionId} -> {displayName, subscriptionId, state}
    https://learn.microsoft.com/en-us/rest/api/resources/subscriptions/get
    Read-only; raises AKSError when the handler may not read the subscription.
    """
    data = arm.get_json(f"/subscriptions/{arm.subscription_id}", api_version=SUBSCRIPTIONS_API_VERSION,
                        what="Reading the subscription")
    return (data or {}).get("displayName") or ""


# The Azure resource ID of a cluster or node pool: the identifier the
# blueprint's discovery matches resources by (RESOURCE_IDENTIFIER).
# (name, label, type, description, show_as_attribute)
RESOURCE_ID_FIELD = (
    "aks_resource_id", "AKS Resource ID", "STR", "Azure resource ID of the AKS cluster or node pool.", False,
)

DEFAULT_CLASS_FIELD = "aks_default_storage_class"

# The custom fields on a Kubernetes Cluster resource of this blueprint.
CLUSTER_FIELDS = [
    ("aks_cluster_name", "AKS Cluster Name", "STR", "Name of the AKS managed cluster.", True),
    ("aks_resource_group", "Resource Group", "STR", "Azure resource group of the AKS cluster.", True),
    RESOURCE_ID_FIELD,
    ("aks_location", "Azure Region", "STR", "Azure region of the AKS cluster.", True),
    ("azure_rh_id", "Azure RH ID", "STR", "Azure resource handler that manages the cluster.", False),
    ("env_id", "Environment ID", "STR", "CloudBolt Environment the cluster was ordered into.", False),
    ("kubernetes_version", "Kubernetes Version", "STR", "Kubernetes version of the control plane.", True),
    ("aks_provisioning_state", "Provisioning State", "STR", "Last provisioning state AKS reported.", True),
    ("aks_power_state", "Power State", "STR", "Running or Stopped.", True),
    ("aks_fqdn", "API Server Address", "STR", "Fully qualified name of the Kubernetes API server.", True),
    ("aks_sku_tier", "Pricing Tier", "STR", "AKS pricing tier: Free, Standard, or Premium.", True),
    ("aks_network", "Network Configuration", "STR", "Network plugin, mode, dataplane, and policy engine.", True),
    ("aks_authentication", "Authentication", "STR", "Kubernetes authentication and authorization mode.", True),
    ("aks_node_resource_group", "Node Resource Group", "STR", "Resource group AKS manages for the nodes.", False),
    ("aks_upgrade_channel", "Upgrade Channel", "STR", "Automatic Kubernetes upgrade channel.", False),
    ("aks_default_storage_class", "Default StorageClass", "STR",
     "StorageClass the cluster uses for a volume claim that names none, as read from the cluster.", True),
    ("container_orchestrator_id", "Container Orchestrator ID", "INT",
     "Kubernetes container orchestrator CloudBolt uses to reach the cluster.", False),
]

# The custom fields on an AKS Node Pool sub-resource.
POOL_FIELDS = [
    ("aks_pool_name", "Node Pool", "STR", "Name of the AKS node pool.", True),
    ("aks_pool_mode", "Mode", "STR", "System or User node pool.", True),
    ("aks_pool_vm_size", "Node Size", "STR", "Azure VM size of the nodes.", True),
    ("aks_pool_os", "Operating System", "STR", "OS type and SKU of the nodes.", True),
    ("aks_pool_scale_method", "Scale Method", "STR", "Manual or Autoscale.", True),
    ("aks_pool_node_count", "Node Count", "INT", "Current number of nodes.", True),
    ("aks_pool_min_count", "Autoscale Minimum", "INT", "Fewest nodes the cluster autoscaler keeps.", True),
    ("aks_pool_max_count", "Autoscale Maximum", "INT", "Most nodes the cluster autoscaler adds.", True),
    ("aks_pool_kubernetes_version", "Kubernetes Version", "STR", "Kubernetes version of the nodes.", True),
    ("aks_pool_node_image", "Node Image Version", "STR", "Node image the nodes run.", True),
    ("aks_pool_zones", "Availability Zones", "STR", "Availability zones the nodes span.", True),
    ("aks_pool_state", "Provisioning State", "STR", "Last provisioning state AKS reported.", True),
    ("aks_pool_power_state", "Power State", "STR", "Running or Stopped.", True),
    RESOURCE_ID_FIELD,
]


def _ensure_fields(definitions):
    """Create each custom field, and keep label, description, and visibility in sync."""
    for name, label, cf_type, description, show_as_attribute in definitions:
        cf, created = CustomField.objects.get_or_create(
            name=name,
            defaults=dict(label=label, description=description, type=cf_type,
                          show_on_servers=False, show_as_attribute=show_as_attribute),
        )
        if created or not name.startswith("aks_"):
            # Fields shared with other content (env_id, kubernetes_version, ...) are only created.
            continue
        changed = False
        for attr, value in (("label", label), ("description", description),
                            ("show_as_attribute", show_as_attribute)):
            if getattr(cf, attr, None) != value:
                setattr(cf, attr, value)
                changed = True
        if changed:
            cf.save()


def ensure_cluster_fields():
    _ensure_fields(CLUSTER_FIELDS)


def ensure_pool_fields():
    _ensure_fields(POOL_FIELDS)


def node_pool_resource_type():
    """The AKS Node Pool resource type, created on first use."""
    rt, _ = ResourceType.objects.get_or_create(
        name=NODE_POOL_RESOURCE_TYPE,
        defaults={"label": "AKS Node Pool", "plural_label": "AKS Node Pools", "icon": "fas fa-server"},
    )
    return rt


def describe_network(profile):
    """'Azure CNI Overlay, Cilium dataplane, Cilium network policy' from a networkProfile."""
    profile = profile or {}
    plugin = {"azure": "Azure CNI", "kubenet": "Kubenet", "none": "BYO CNI"}.get(
        str(profile.get("networkPlugin") or "").lower(), profile.get("networkPlugin") or "")
    if str(profile.get("networkPluginMode") or "").lower() == "overlay":
        plugin += " Overlay"
    parts = [plugin] if plugin else []
    if profile.get("networkDataplane"):
        parts.append(f"{str(profile['networkDataplane']).capitalize()} dataplane")
    policy = profile.get("networkPolicy")
    parts.append(f"{str(policy).capitalize()} network policy" if policy else "no network policy engine")
    return ", ".join(parts)


def describe_authentication(props):
    """'Microsoft Entra ID with Azure RBAC' (or with Kubernetes RBAC, or local accounts)."""
    aad = props.get("aadProfile") or {}
    if aad.get("managed") or aad.get("tenantID"):
        mode = "Microsoft Entra ID with Azure RBAC" if aad.get("enableAzureRBAC") else \
            "Microsoft Entra ID with Kubernetes RBAC"
    else:
        mode = "Local accounts with Kubernetes RBAC" if props.get("enableRBAC", True) else "Local accounts"
    if props.get("disableLocalAccounts"):
        mode += " (local accounts disabled)"
    return mode


def cluster_values(cluster_json):
    """The CLUSTER_FIELDS values for a managedCluster as GET returns it."""
    props = cluster_json.get("properties") or {}
    _, resource_group, _ = parse_resource_id(cluster_json.get("id"))
    return {
        "aks_cluster_name": cluster_json.get("name"),
        "aks_resource_group": resource_group,
        "aks_resource_id": cluster_json.get("id"),
        "aks_location": cluster_json.get("location"),
        "kubernetes_version": props.get("currentKubernetesVersion") or props.get("kubernetesVersion"),
        "aks_provisioning_state": props.get("provisioningState"),
        "aks_power_state": (props.get("powerState") or {}).get("code"),
        "aks_fqdn": props.get("fqdn") or props.get("privateFQDN"),
        "aks_sku_tier": (cluster_json.get("sku") or {}).get("tier"),
        "aks_network": describe_network(props.get("networkProfile")),
        "aks_authentication": describe_authentication(props),
        "aks_node_resource_group": props.get("nodeResourceGroup"),
        "aks_upgrade_channel": (props.get("autoUpgradeProfile") or {}).get("upgradeChannel") or "none",
    }


def stamp_cluster(resource, cluster_json, rh=None, env=None):
    """Write the cluster's values onto its CloudBolt resource (and save it)."""
    ensure_cluster_fields()
    for key, value in cluster_values(cluster_json).items():
        if value not in (None, ""):
            resource.set_value_for_custom_field(key, value)
    if rh is not None:
        resource.set_value_for_custom_field("azure_rh_id", str(rh.id))
    if env is not None:
        resource.set_value_for_custom_field("env_id", str(env.id))
    resource.save()


# The pool values AKS may not report truthfully while a cluster or pool is stopped.
_POOL_COUNT_FIELDS = ("aks_pool_node_count", "aks_pool_min_count", "aks_pool_max_count")


def pool_is_stopped(pool_json):
    """True when the agentPool reports power state Stopped."""
    props = (pool_json or {}).get("properties") or {}
    return str((props.get("powerState") or {}).get("code") or "") == POWER_STOPPED


def pool_values(pool_json, keep_counts=False):
    """The POOL_FIELDS values for an agentPool as GET returns it.

    ``keep_counts`` leaves the node count and autoscale range out, so a caller
    writing the values keeps what the sub-resource already holds: AKS does not
    say what it reports for them while a cluster is stopped.
    https://learn.microsoft.com/en-us/rest/api/aks/agent-pools/get
    """
    props = pool_json.get("properties") or {}
    autoscale = bool(props.get("enableAutoScaling"))
    os_parts = [props.get("osType") or "Linux"]
    if props.get("osSKU"):
        os_parts.append(props["osSKU"])
    values = {
        "aks_pool_name": pool_json.get("name"),
        "aks_pool_mode": props.get("mode"),
        "aks_pool_vm_size": props.get("vmSize"),
        "aks_pool_os": " / ".join(os_parts),
        "aks_pool_scale_method": "Autoscale" if autoscale else "Manual",
        "aks_pool_node_count": props.get("count"),
        "aks_pool_min_count": props.get("minCount") if autoscale else None,
        "aks_pool_max_count": props.get("maxCount") if autoscale else None,
        "aks_pool_kubernetes_version": props.get("currentOrchestratorVersion") or props.get("orchestratorVersion"),
        "aks_pool_node_image": props.get("nodeImageVersion"),
        "aks_pool_zones": ", ".join(str(z) for z in props.get("availabilityZones") or []) or "None",
        "aks_pool_state": props.get("provisioningState"),
        "aks_pool_power_state": (props.get("powerState") or {}).get("code"),
        "aks_resource_id": pool_json.get("id"),
    }
    if keep_counts:
        for key in _POOL_COUNT_FIELDS:
            values.pop(key, None)
    return values


def pool_label(pool_json):
    """'userpool (User, 3 x Standard_D4s_v5, autoscale 1-5, Succeeded)' for dropdowns."""
    values = pool_values(pool_json)
    scale = (
        f"autoscale {values['aks_pool_min_count']}-{values['aks_pool_max_count']}"
        if values["aks_pool_scale_method"] == "Autoscale" else "manual"
    )
    return (
        f"{values['aks_pool_name']} ({values['aks_pool_mode']}, {values['aks_pool_node_count']} x "
        f"{values['aks_pool_vm_size']}, {scale}, Kubernetes {values['aks_pool_kubernetes_version']}, "
        f"{values['aks_pool_state']})"
    )


def stamp_pool(sub_resource, pool_json, keep_counts=False):
    """Write the pool's values onto its sub-resource; a value AKS no longer reports is cleared.

    The node count and autoscale range are left as they are when ``keep_counts``
    is set or the pool itself is Stopped.
    """
    for key, value in pool_values(pool_json, keep_counts or pool_is_stopped(pool_json)).items():
        sub_resource.set_value_for_custom_field(key, None if value in (None, "") else value, ignore_none_value=True)
    sub_resource.save()


def pool_sub_resources(resource):
    return Resource.objects.filter(
        parent_resource=resource, resource_type__name=NODE_POOL_RESOURCE_TYPE, lifecycle="ACTIVE"
    )


def upsert_pool_sub_resource(resource, pool_json, keep_counts=False):
    """Create or refresh the AKS Node Pool sub-resource for one pool. Returns (sub, created)."""
    ensure_pool_fields()
    name = pool_json.get("name")
    sub = pool_sub_resources(resource).filter(name=name).first()
    created = sub is None
    if created:
        sub = Resource.objects.create(
            name=name,
            group=resource.group,
            owner=resource.owner,
            parent_resource=resource,
            resource_type=node_pool_resource_type(),
            blueprint=resource.blueprint,
            lifecycle="ACTIVE",
        )
    stamp_pool(sub, pool_json, keep_counts)
    return sub, created


def remove_pool_sub_resource(resource, pool_name):
    """Delete the sub-resource of a pool that no longer exists. Returns how many were removed."""
    # Count first: delete() also counts the rows it cascades to.
    stale = pool_sub_resources(resource).filter(name=pool_name)
    removed = stale.count()
    stale.delete()
    return removed


def sync_pool_sub_resources(resource, pools, cluster_stopped=False):
    """Make the AKS Node Pool sub-resources match ``pools``. Returns (created, updated, removed).

    While the cluster is stopped AKS does not say what it reports for the
    pools, so ``cluster_stopped`` keeps each sub-resource's last known node
    counts and deletes no sub-resource the listing does not return.
    """
    created = updated = removed = 0
    if not cluster_stopped:
        names = {p.get("name") for p in pools}
        stale = pool_sub_resources(resource).exclude(name__in=names)
        removed = stale.count()
        stale.delete()
    for pool in pools:
        _, was_created = upsert_pool_sub_resource(resource, pool, keep_counts=cluster_stopped)
        created += int(was_created)
        updated += int(not was_created)
    return created, updated, removed


# ---------------------------------------------------------------------------
# Kubernetes container orchestrator and per-cluster Environment
# ---------------------------------------------------------------------------

def parse_admin_kubeconfig(text):
    """(server, ca_data, cert_data, key_data, token) from an AKS admin kubeconfig.

    Data fields stay base64, which the orchestrator's certificate fields accept.
    https://kubernetes.io/docs/concepts/configuration/organize-cluster-access-kubeconfig/
    """
    config = yaml.safe_load(text) or {}
    context_name = config.get("current-context")
    contexts = {c.get("name"): c.get("context") or {} for c in config.get("contexts") or []}
    context = contexts.get(context_name) or (next(iter(contexts.values())) if contexts else {})
    clusters = {c.get("name"): c.get("cluster") or {} for c in config.get("clusters") or []}
    users = {u.get("name"): u.get("user") or {} for u in config.get("users") or []}
    cluster = clusters.get(context.get("cluster")) or (next(iter(clusters.values())) if clusters else {})
    user = users.get(context.get("user")) or (next(iter(users.values())) if users else {})
    return (
        cluster.get("server", ""),
        cluster.get("certificate-authority-data", ""),
        user.get("client-certificate-data", ""),
        user.get("client-key-data", ""),
        user.get("token", ""),
    )


def _orchestrator_credentials(cluster):
    """Kubernetes orchestrator fields from the cluster's admin kubeconfig.

    Client-certificate authentication verifies the API server against the
    cluster's own CA; a token-only kubeconfig falls back to bearer-token auth.
    """
    from urllib.parse import urlparse

    server, ca, cert, key, token = parse_admin_kubeconfig(cluster.admin_kubeconfig())
    parsed = urlparse(server)
    fields = {"ip": parsed.hostname or "", "port": parsed.port or 443, "protocol": parsed.scheme or "https",
              "serviceaccount": "clusterAdmin"}
    if cert and key:
        fields.update(auth_type="CERTIFICATE", cert_file_contents=cert, key_file_contents=key,
                      ca_file_contents=ca, servicepasswd="")
    elif token:
        fields.update(auth_type="TOKEN", servicepasswd=token, ca_file_contents=ca)
    else:
        raise AKSError(f"The admin kubeconfig of '{cluster.name}' has neither a client certificate nor a token.")
    return fields


def cluster_environment_name(cluster_name, location):
    return f"Resource-{cluster_name} Environment#{location}"


def _cluster_environment(orchestrator):
    """The per-cluster Environment on the orchestrator (not a namespace's), or None."""
    return (
        Environment.objects.filter(container_orchestrator=orchestrator, resource_handler__isnull=True,
                                   name__startswith="Resource-")
        .exclude(custom_field_options__field__name=NAMESPACE_ENV_FIELD)
        .order_by("id")
        .first()
    )


def ensure_orchestrator(cluster, location, current_id=None):
    """Create (or refresh) the cluster's Kubernetes orchestrator and per-cluster Environment.

    The orchestrator lets CloudBolt, the namespace blueprint, and container
    blueprints reach the API server; the Environment on it is what groups
    are entitled to when they may order namespaces on the cluster. Reuses
    the orchestrator ``current_id`` names, else one already registered for
    the cluster's API server, so discovery never registers a cluster twice.
    Touches no resource. Returns (orchestrator, environment, created).
    """
    from containerorchestrators.kuberneteshandler.models import Kubernetes
    from containerorchestrators.models import ContainerOrchestratorTechnology

    fields = _orchestrator_credentials(cluster)
    orchestrator = None
    try:
        if current_id not in (None, ""):
            orchestrator = Kubernetes.objects.filter(id=int(str(current_id).strip())).first()
    except (TypeError, ValueError):
        orchestrator = None
    if orchestrator is None and fields["ip"]:
        orchestrator = Kubernetes.objects.filter(ip=fields["ip"]).order_by("id").first()
    created = orchestrator is None
    if created:
        tech = ContainerOrchestratorTechnology.objects.get(name="Kubernetes")
        orchestrator = Kubernetes.objects.create(name=cluster.name, container_technology=tech, **fields)
    else:
        for key, value in fields.items():
            setattr(orchestrator, key, value)
        orchestrator.save()

    env = _cluster_environment(orchestrator)
    if env is None:
        env = Environment.objects.create(
            name=cluster_environment_name(cluster.name, location),
            container_orchestrator=orchestrator,
            description=f"AKS cluster {cluster.name} ({location}).",
        )
    return orchestrator, env, created


def register_orchestrator(resource, cluster, location):
    """``ensure_orchestrator`` for a cluster resource, recording the orchestrator on it.
    Returns (orchestrator, environment, created)."""
    current_id = resource.get_cf_values_as_dict().get(CLUSTER_ORCHESTRATOR_FIELD)
    orchestrator, env, created = ensure_orchestrator(cluster, location, current_id)
    resource.set_value_for_custom_field(CLUSTER_ORCHESTRATOR_FIELD, orchestrator.id)
    resource.save()
    return orchestrator, env, created


# Mirrors shared_modules/eks_namespace: the field that pins an Environment to a namespace.
NAMESPACE_ENV_FIELD = "kubernetes_namespace"


def delete_orchestrator(resource):
    """Remove the cluster's orchestrator and the per-cluster Environment(s) without a handler.

    Environment.container_orchestrator is SET_NULL, so the environments would
    otherwise be orphaned. Returns a message.
    """
    from containerorchestrators.kuberneteshandler.models import Kubernetes

    orchestrator_id = resource.get_cf_values_as_dict().get(CLUSTER_ORCHESTRATOR_FIELD)
    if not orchestrator_id:
        return "No container orchestrator was recorded."
    orchestrator = Kubernetes.objects.filter(id=int(orchestrator_id)).first()
    if orchestrator is None:
        return "The container orchestrator was already gone."
    environments = Environment.objects.filter(
        container_orchestrator=orchestrator, resource_handler__isnull=True
    )
    removed = environments.count()
    environments.delete()
    name = orchestrator.name
    orchestrator.delete()
    return f"Removed container orchestrator {name} and {removed} environment(s)."


# ---------------------------------------------------------------------------
# CloudBolt groups entitled to the per-cluster Environment
# ---------------------------------------------------------------------------
# A group may order AKS namespaces on a cluster when the cluster's Environment
# is in Group.get_available_environments(): entitled to the group or an
# ancestor, or unconstrained (no groups at all). With the global preference
# that restricts new environments on, CloudBolt puts each new Environment in
# the Unassigned group, a placeholder that entitles no real group. Changes
# follow CloudBolt's own Edit groups dialog for an environment: the group set
# changes, descendant groups inherit (or lose) the environment, and the
# environment's history records the change.

GROUP_ID_RE = re.compile(r"GRP-[A-Za-z0-9]+")

UNCONSTRAINED = "unconstrained"
RESTRICTED = "restricted"
ENTITLED = "entitled"


def cluster_environment(resource):
    """The per-cluster Environment of a cluster resource, or raise AKSError."""
    from containerorchestrators.kuberneteshandler.models import Kubernetes

    orchestrator = None
    orchestrator_id = resource.get_cf_values_as_dict().get(CLUSTER_ORCHESTRATOR_FIELD)
    try:
        if orchestrator_id not in (None, ""):
            orchestrator = Kubernetes.objects.filter(id=int(str(orchestrator_id).strip())).first()
    except (TypeError, ValueError):
        orchestrator = None
    env = _cluster_environment(orchestrator) if orchestrator is not None else None
    if env is None:
        raise AKSError(
            f"Cluster '{resource.name}' has no CloudBolt environment: CloudBolt never registered it as a "
            "container orchestrator. Run the Azure Kubernetes Service blueprint's discovery."
        )
    return env


def assignable_groups():
    """Every group a cluster may be entitled to (all but the Unassigned placeholders), by name."""
    from accounts.models import Group

    return list(Group.without_unassigned.order_by("name"))


def group_ids_in(text):
    """Group global IDs in a rendered input, in order, without repeats.

    A multi-select input renders as a Python list ("['GRP-...', ...]"); the
    IDs are matched, never evaluated.
    """
    return list(dict.fromkeys(GROUP_ID_RE.findall(str(text or ""))))


def groups_for_ids(group_ids):
    """(groups, unknown): the assignable groups with these global IDs, and the IDs that match none."""
    from accounts.models import Group

    found = {g.global_id: g for g in Group.without_unassigned.filter(global_id__in=group_ids)}
    return [found[i] for i in group_ids if i in found], [i for i in group_ids if i not in found]


def environment_groups(env):
    """(state, groups) for an Environment: UNCONSTRAINED when it has no groups,
    RESTRICTED when it has only Unassigned placeholders, else ENTITLED with
    its real groups by name."""
    groups = list(env.group_set.order_by("name"))
    real = [g for g in groups if not g.is_unassigned]
    if real:
        return ENTITLED, real
    return (RESTRICTED if groups else UNCONSTRAINED), []


def _grant(env, group):
    env.group_set.add(group)
    try:
        group.add_env_to_descendants(env)
    except Exception as exc:
        logger.warning("Could not propagate env %s to descendants of %s: %s", env, group, exc)


def _revoke(env, group):
    env.group_set.remove(group)
    try:
        group.remove_env_from_descendants(env)
    except Exception as exc:
        logger.warning("Could not remove env %s from descendants of %s: %s", env, group, exc)


def _escaped(names):
    """Names for a history message, HTML-escaped as CloudBolt's own Edit groups dialog does."""
    from django.utils.html import escape

    return ", ".join(escape(name) for name in names)


def _record(env, message, profile=None, job=None):
    """Add an environment history event; message holds names already escaped."""
    try:
        env.add_event("INFO", message, profile=profile, job=job)
    except Exception as exc:
        logger.warning("Could not record a history event on environment %s: %s", env, exc)


def add_environment_groups(env, groups, profile=None, job=None):
    """Entitle groups to the Environment, dropping any Unassigned placeholder.
    Returns the names of the groups added."""
    current = set(env.group_set.all())
    added = [g for g in groups if g not in current]
    if not added:
        return []
    for group in current:
        if group.is_unassigned:
            _revoke(env, group)
    for group in added:
        _grant(env, group)
    names = [g.name for g in added]
    _record(env, f"Entitled group(s) {_escaped(names)} to environment '{_escaped([env.name])}'.", profile, job)
    return names


def remove_environment_groups(env, groups, profile=None, job=None):
    """Remove groups from the Environment. When no real group is left, the
    Environment becomes unconstrained (any Unassigned placeholder goes too).
    Returns the names of the groups removed."""
    current = set(env.group_set.all())
    removed = [g for g in groups if g in current]
    if not removed:
        return []
    for group in removed:
        _revoke(env, group)
    if environment_groups(env)[0] == RESTRICTED:
        for group in list(env.group_set.all()):
            _revoke(env, group)
    names = [g.name for g in removed]
    message = f"Removed group(s) {_escaped(names)} from environment '{_escaped([env.name])}'."
    if environment_groups(env)[0] == UNCONSTRAINED:
        message += " No groups remain, so every group may use it."
    _record(env, message, profile, job)
    return names


def allow_all_groups(env, profile=None, job=None):
    """Remove every group, Unassigned included, so every group may use the
    Environment. Returns the names of the groups removed."""
    groups = list(env.group_set.order_by("name"))
    for group in groups:
        _revoke(env, group)
    names = [g.name for g in groups]
    if names:
        _record(env, f"Removed every group ({_escaped(names)}) from environment '{_escaped([env.name])}'; "
                     "every group may use it.", profile, job)
    return names


def active_namespaces(resource):
    """Namespace landing zones hosted on the cluster (sub-resources), oldest first."""
    return Resource.objects.filter(
        parent_resource=resource, resource_type__name=NAMESPACE_RESOURCE_TYPE, lifecycle="ACTIVE"
    ).order_by("name")


# ---------------------------------------------------------------------------
# Role assignments
# ---------------------------------------------------------------------------
# https://learn.microsoft.com/en-us/rest/api/authorization/role-assignments/create
# https://learn.microsoft.com/en-us/rest/api/authorization/role-assignments/list-for-scope
# https://learn.microsoft.com/en-us/rest/api/authorization/role-assignments/delete
# Assignment names are GUIDs. They are derived from (scope, role, principal)
# so assigning twice is idempotent and the assignment can be found again.

def role_definition_id(arm, role_guid):
    return (
        f"/subscriptions/{arm.subscription_id}/providers/Microsoft.Authorization"
        f"/roleDefinitions/{role_guid}"
    )


def assignment_name(scope, role_guid, principal_id):
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"cloudbolt|{scope.lower()}|{role_guid}|{principal_id.lower()}"))


def assign_role(arm, scope, role_guid, principal_id, principal_type="", description=""):
    """Assign a role at ``scope``. Returns True when created, False when it already existed.

    ``principal_type`` (User, Group, ServicePrincipal) avoids the replication
    delay error for a principal created moments ago.
    """
    body = {"properties": {
        "roleDefinitionId": role_definition_id(arm, role_guid),
        "principalId": principal_id,
    }}
    if principal_type:
        body["properties"]["principalType"] = principal_type
    if description:
        body["properties"]["description"] = description[:1024]
    path = f"{scope}/providers/Microsoft.Authorization/roleAssignments/{assignment_name(scope, role_guid, principal_id)}"
    resp = arm.request("PUT", path, body=body, api_version=AUTHORIZATION_API_VERSION)
    if resp.status_code in (200, 201):
        return resp.status_code == 201
    code, message = _error_parts(resp)
    if code == "RoleAssignmentExists":
        return False
    raise AKSError(f"Assigning a role at {scope} failed: {code}: {message}", resp.status_code, code)


def list_role_assignments(arm, scope, at_scope_only=True):
    """Role assignments at (or above, unless ``at_scope_only``) ``scope``."""
    params = {"$filter": "atScope()"} if at_scope_only else None
    return arm.list_json(
        f"{scope}/providers/Microsoft.Authorization/roleAssignments",
        api_version=AUTHORIZATION_API_VERSION, params=params, what=f"Listing role assignments at {scope}",
    )


def delete_role_assignment(arm, assignment_id):
    """Delete a role assignment by its full id. Returns False when it was already gone."""
    resp = arm.call("DELETE", assignment_id, api_version=AUTHORIZATION_API_VERSION,
                    ok=(200, 204), allow_404=True, what="Deleting a role assignment")
    return resp is not None and resp.status_code == 200


def guid_or_none(text):
    text = str(text or "").strip()
    return text.lower() if GUID_RE.match(text) else None


def now_utc():
    """An aware UTC timestamp (CloudBolt's own clock is naive local time)."""
    return datetime.datetime.now(datetime.timezone.utc)


def to_json(value):
    return json.dumps(value, sort_keys=True)


# ---------------------------------------------------------------------------
# Power state and the stopped-cluster guard
# ---------------------------------------------------------------------------
# powerState.code is only Running or Stopped; provisioningState carries
# Stopping and Starting while a stop or start is in flight. AKS accepts only
# start and delete on a stopped cluster, so a day-2 action that would change
# the cluster calls require_running first and fails with a plain sentence.
# https://learn.microsoft.com/en-us/azure/aks/start-stop-cluster
# https://learn.microsoft.com/en-us/rest/api/aks/managed-clusters/get

# Provisioning states in which AKS takes a new operation on the cluster.
_TERMINAL_STATES = ("succeeded", "failed", "canceled", "cancelled")
# After a stop or start request is accepted, AKS may still report the old
# state for a moment; a mismatch inside this many seconds is not yet a failure.
_TRANSITION_GRACE_SECONDS = 60


def _is_terminal(provisioning_state):
    return str(provisioning_state or "").lower() in _TERMINAL_STATES


def _provisioning_state(cluster_json):
    return str(((cluster_json or {}).get("properties") or {}).get("provisioningState") or "")


def power_state(cluster_json):
    """properties.powerState.code of a managedCluster ('Running' or 'Stopped'), or ''."""
    props = (cluster_json or {}).get("properties") or {}
    return str((props.get("powerState") or {}).get("code") or "")


def is_stopped(cluster_json):
    return power_state(cluster_json) == POWER_STOPPED


def stored_power_state(resource):
    """The aks_power_state parameter CloudBolt last recorded, '' when unset."""
    return str(resource.get_cf_values_as_dict().get("aks_power_state") or "")


def _local_text(iso_utc, tz_name):
    """'Mon 08:00 America/New_York' for an ISO UTC stamp."""
    when = datetime.datetime.strptime(iso_utc, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
    return f"{when.astimezone(ZoneInfo(tz_name)).strftime('%a %H:%M')} {tz_name}"


def stopped_message(resource, cluster_json=None):
    """Why the cluster is stopped and what to do, in one or two plain sentences. Never raises.

    ``cluster_json`` (optional) is the cluster as AKS just reported it; without
    it the stored power state is used.
    """
    name = getattr(resource, "name", "") or "cluster"
    fallback = f"Cluster '{name}' is stopped. Run {POWER_ACTION_NAME} to start it."
    try:
        name = resource.get_cf_values_as_dict().get(AKS_MARKER_FIELD) or name
        fallback = f"Cluster '{name}' is stopped. Run {POWER_ACTION_NAME} to start it."
        status = power_schedule_status(resource, cluster_json=cluster_json)
        if not status["stopped_by_schedule"]:
            # Stopped by hand: a schedule on the cluster still starts it at its next on time.
            if status["next_start_utc"]:
                when = _local_text(status["next_start_utc"], status["timezone"])
                return (f"Cluster '{name}' is stopped. Its power schedule starts it {when}; to use it "
                        f"sooner, run {POWER_ACTION_NAME}.")
            return fallback
        if status["orphaned"]:
            return (f"Cluster '{name}' was stopped by a power schedule that has since been removed, so "
                    f"nothing will start it. Run {POWER_ACTION_NAME} to start it.")
        if status["next_start_utc"]:
            when = _local_text(status["next_start_utc"], status["timezone"])
            return (f"Cluster '{name}' is stopped by its power schedule and starts again {when}. "
                    f"To use it sooner, run {POWER_ACTION_NAME}.")
        return (f"Cluster '{name}' is stopped by its power schedule, which has no later on time. "
                f"Run {POWER_ACTION_NAME} to start it.")
    except Exception as exc:  # noqa: BLE001 - a message builder must not hide the real failure
        logger.warning("Could not build the stopped-cluster message: %s", exc)
        return fallback


def require_running(resource, cluster=None, cluster_json=None):
    """The cluster's JSON when it is running; AKSStoppedError when it is stopped, stopping or starting.

    ``cluster`` defaults to ``cluster_for_resource(resource)`` and the cluster
    is read from AKS unless ``cluster_json`` is given. Other AKSErrors
    propagate. AKS answers only start and delete on a stopped cluster.
    https://learn.microsoft.com/en-us/rest/api/aks/managed-clusters/get
    https://learn.microsoft.com/en-us/azure/aks/start-stop-cluster
    """
    cluster = cluster or cluster_for_resource(resource)
    if cluster_json is None:
        cluster_json = cluster.get()
    provisioning = _provisioning_state(cluster_json)
    # A cluster that is starting still reports power state Stopped; say what is
    # happening rather than that it is stopped.
    if provisioning in ("Stopping", "Starting"):
        raise AKSStoppedError(
            f"Cluster '{cluster.name}' is {provisioning.lower()}; try again in a few minutes."
        )
    if is_stopped(cluster_json):
        raise AKSStoppedError(stopped_message(resource, cluster_json))
    return cluster_json


# ---------------------------------------------------------------------------
# Stop or start by hand
# ---------------------------------------------------------------------------

def _store(resource, **values):
    """
    Write cluster parameters (the power schedule fields) with
    set_value_for_custom_field only. A custom field value is its own database
    row attached to the resource, so no model save is needed; saving the
    Resource here would rewrite every column from a copy that may be minutes
    old and could undo an edit or delete made meanwhile. None or '' clears the
    parameter.
    """
    ensure_schedule_fields()
    for name, value in values.items():
        if value in (None, ""):
            resource.set_value_for_custom_field(name, None, ignore_none_value=True)
        else:
            resource.set_value_for_custom_field(name, value)


def _saved_sizes(resource):
    """The saved node pool sizes as a dict; an unreadable value counts as none."""
    raw = resource.get_cf_values_as_dict().get(SCHEDULE_SAVED_SIZES_FIELD)
    try:
        data = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _size_entry(pool_json):
    """One pool's saved size: {"count", "min", "max", "mode"}, as AKS reports a running pool."""
    props = pool_json.get("properties") or {}
    autoscale = bool(props.get("enableAutoScaling"))
    return {
        "count": props.get("count"),
        "min": props.get("minCount") if autoscale else None,
        "max": props.get("maxCount") if autoscale else None,
        "mode": props.get("mode"),
    }


def _forget_sizes(resource):
    """Drop the saved sizes after a cluster start, keeping the pools the schedule stopped."""
    kept = {name: entry for name, entry in _saved_sizes(resource).items()
            if isinstance(entry, dict) and entry.get("stopped")}
    _store(resource, **{SCHEDULE_SAVED_SIZES_FIELD: json.dumps(kept)})


def _save_pool_sizes(resource, cluster):
    """Remember each node pool's size just before a stop, from AKS. Best effort.

    AKS does not say what agentPoolProfiles count reports while stopped, so
    the sizes are read from the running cluster and kept on the resource: the
    UI shows them as what the cluster returns with.
    https://learn.microsoft.com/en-us/rest/api/aks/agent-pools/list
    """
    try:
        pools = cluster.list_pools()
    except AKSError as exc:
        logger.warning("Could not save the node pool sizes of %s before the stop: %s", cluster.name, exc)
        return
    previous = _saved_sizes(resource)
    sizes = {}
    for pool in pools:
        name = pool.get("name")
        if (previous.get(name) or {}).get("stopped"):
            # A pool the schedule stopped earlier keeps the size saved then and its marker.
            sizes[name] = previous[name]
        else:
            sizes[name] = _size_entry(pool)
    _store(resource, **{SCHEDULE_SAVED_SIZES_FIELD: json.dumps(sizes)})


def _refresh_after_power_change(resource, cluster, cluster_json, started, progress):
    """Record what AKS reports after a stop or start (the shared tail of the manual and scheduled paths).

    A start also registers the cluster again, because the API server address
    may change, and refreshes the node pools; a stop keeps the pools' last
    known counts. Each best-effort step reports and carries on.
    https://learn.microsoft.com/en-us/azure/aks/start-stop-cluster
    """
    # stamp_cluster saves the Resource; read it fresh so a long wait cannot write back a stale copy.
    try:
        resource.refresh_from_db()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not reload %s before recording its state: %s", resource, exc)
    stamp_cluster(resource, cluster_json)
    if started:
        try:
            register_orchestrator(resource, cluster, cluster_json.get("location") or "")
        except Exception as exc:  # noqa: BLE001 - the cluster is up; discovery registers it later
            progress(f"The cluster started, but CloudBolt could not register its API server yet: {exc}")
    try:
        pools = cluster.list_pools()
        # A cluster always has a system pool, so an empty listing is not trusted to remove records.
        if pools or not started:
            sync_pool_sub_resources(resource, pools, cluster_stopped=not started)
        else:
            progress("AKS returned no node pools; the node pool records were left as they are.")
    except AKSError as exc:
        progress(f"Node pools were not refreshed: {exc}")
    if started:
        _forget_sizes(resource)


def set_cluster_power(resource, cluster, operation, progress=None, timeout=1800):
    """Start or stop the cluster and wait. ``operation`` is 'start' or 'stop'. Returns the cluster JSON.

    No-op when the cluster is already in that state. Before a stop the node
    pool sizes are saved from AKS. A manual stop leaves aks_schedule_state
    alone; a manual start sets it to on when a power schedule recorded one.
    Raises AKSError when AKS refuses, the operation does not finish within
    ``timeout`` seconds, or the power state did not change.
    https://learn.microsoft.com/en-us/rest/api/aks/managed-clusters/stop
    https://learn.microsoft.com/en-us/rest/api/aks/managed-clusters/start
    https://learn.microsoft.com/en-us/azure/aks/start-stop-cluster
    """
    progress = progress or set_progress
    operation = str(operation or "").strip().lower()
    if operation not in ("start", "stop"):
        raise AKSError(f"The operation must be start or stop, not '{operation}'.")
    stopping = operation == "stop"
    want = POWER_STOPPED if stopping else POWER_RUNNING
    transition = "Stopping" if stopping else "Starting"

    current = cluster.get()
    provisioning = _provisioning_state(current)
    if provisioning == transition:
        progress(f"Cluster '{cluster.name}' is already {transition.lower()}; waiting for it.")
    elif not _is_terminal(provisioning):
        raise AKSError(
            f"Cluster '{cluster.name}' is {provisioning}; AKS runs one operation at a time. "
            "Try again once it has finished."
        )
    elif power_state(current) == want:
        progress(f"Cluster '{cluster.name}' is already {want.lower()}.")
        stamp_cluster(resource, current)
        return current
    else:
        if stopping:
            _save_pool_sizes(resource, cluster)
        progress(f"{transition} cluster '{cluster.name}'...")
        resp = cluster.request_stop() if stopping else cluster.request_start()
        cluster.arm.wait(resp, what=f"{transition} '{cluster.name}'", timeout=timeout)

    deadline = time.time() + timeout
    grace_until = time.time() + _TRANSITION_GRACE_SECONDS
    while True:
        current = cluster.get()
        provisioning = _provisioning_state(current)
        if _is_terminal(provisioning) and (power_state(current) == want or time.time() >= grace_until):
            break
        if time.time() >= deadline:
            raise AKSError(f"Cluster '{cluster.name}' is still {provisioning} after {timeout // 60} minutes.")
        time.sleep(POLL_SECONDS)
    if power_state(current) != want:
        raise AKSError(
            f"Cluster '{cluster.name}' did not {operation}: provisioning state {provisioning}, "
            f"power state {power_state(current) or 'unknown'}."
        )

    _refresh_after_power_change(resource, cluster, current, not stopping, progress)
    if not stopping and resource.get_cf_values_as_dict().get(SCHEDULE_STATE_FIELD):
        _store(resource, **{SCHEDULE_STATE_FIELD: STATE_POOLS_OFF if pools_stopped_by_schedule(resource) else "on"})
    return current


# ---------------------------------------------------------------------------
# Default baseline
# ---------------------------------------------------------------------------
# What the EKS default add-ons set is covered on AKS by cluster properties:
# the OIDC issuer and workload identity (the EKS Pod Identity agent's
# counterpart) and the storage drivers (the EBS CSI driver's counterpart).
# CoreDNS, Metrics Server, node problem detector and auto-repair are AKS
# managed and have no property. No StorageClass is created: AKS creates its
# built-in classes and reconciles them, so the default is read, not written.

BASELINE_KEYS = ("oidc_issuer", "workload_identity", "disk_csi", "file_csi", "snapshot_controller")
# (storageProfile key, baseline key); the driver is on when its key is absent
# from the GET, because the REST default for each is true.
_STORAGE_DRIVERS = (
    ("diskCSIDriver", "disk_csi"),
    ("fileCSIDriver", "file_csi"),
    ("snapshotController", "snapshot_controller"),
)
DEFAULT_CLASS_ANNOTATION = "storageclass.kubernetes.io/is-default-class"


def baseline_properties():
    """The properties fragment the build merges into the create PUT.

    https://learn.microsoft.com/en-us/azure/aks/workload-identity-deploy-cluster
    https://learn.microsoft.com/en-us/azure/aks/csi-storage-drivers
    https://learn.microsoft.com/en-us/rest/api/aks/managed-clusters/create-or-update
    """
    return {
        # https://learn.microsoft.com/en-us/azure/aks/use-oidc-issuer
        "oidcIssuerProfile": {"enabled": True},
        "securityProfile": {"workloadIdentity": {"enabled": True}},
        # The REST default for these three is true, but the build sends them so
        # the baseline does not depend on a default AKS may change.
        "storageProfile": {
            "diskCSIDriver": {"enabled": True},
            "fileCSIDriver": {"enabled": True},
            "snapshotController": {"enabled": True},
        },
    }


def _driver_enabled(storage_profile, key):
    entry = (storage_profile or {}).get(key)
    if not isinstance(entry, dict) or "enabled" not in entry:
        return True
    return bool(entry["enabled"])


def baseline_missing(cluster_json):
    """Keys of the baseline settings that are not on in the cluster.

    A storage driver whose key is absent counts as on (the REST default is
    true); an absent OIDC issuer or workload identity counts as off.
    https://learn.microsoft.com/en-us/rest/api/aks/managed-clusters/get
    """
    props = (cluster_json or {}).get("properties") or {}
    missing = []
    if not (props.get("oidcIssuerProfile") or {}).get("enabled"):
        missing.append("oidc_issuer")
    if not ((props.get("securityProfile") or {}).get("workloadIdentity") or {}).get("enabled"):
        missing.append("workload_identity")
    storage = props.get("storageProfile") or {}
    for key, name in _STORAGE_DRIVERS:
        if not _driver_enabled(storage, key):
            missing.append(name)
    return missing


def apply_baseline(cluster, progress=None):
    """Turn on the baseline settings the cluster lacks, in one update. Returns (keys turned on, cluster JSON).

    No PUT when nothing is missing. Turning on the OIDC issuer of an existing
    cluster restarts its API server briefly and cannot be undone.
    https://learn.microsoft.com/en-us/rest/api/aks/managed-clusters/create-or-update
    https://learn.microsoft.com/en-us/azure/aks/use-oidc-issuer
    https://learn.microsoft.com/en-us/azure/aks/workload-identity-deploy-cluster
    https://learn.microsoft.com/en-us/azure/aks/csi-storage-drivers
    """
    progress = progress or set_progress
    current = cluster.get()
    missing = baseline_missing(current)
    if not missing:
        return [], current
    if "oidc_issuer" in missing:
        progress("Turning on the OIDC issuer restarts the API server briefly and cannot be undone.")
    progress(f"Updating cluster '{cluster.name}': turning on {', '.join(missing)}...")

    def mutate(props):
        if "oidc_issuer" in missing:
            props.setdefault("oidcIssuerProfile", {})["enabled"] = True
        if "workload_identity" in missing:
            props.setdefault("securityProfile", {}).setdefault("workloadIdentity", {})["enabled"] = True
        storage = props.setdefault("storageProfile", {})
        for key, name in _STORAGE_DRIVERS:
            if name in missing:
                storage.setdefault(key, {})["enabled"] = True

    updated = cluster.update(mutate, what=f"Applying the baseline to '{cluster.name}'")
    return missing, updated


def _kubernetes_root(wrapper):
    """The API server base URL of an orchestrator's wrapper, without the /api suffix (as aks_namespace does)."""
    base = wrapper.get_clusterrole_url("v1", skip_base_url_version=True)
    return base[: -len("/api")] if base.endswith("/api") else base


def _describe_class(item):
    """'default (disk.csi.azure.com, StandardSSD_LRS)' for a StorageClass object."""
    parameters = item.get("parameters") or {}
    sku = parameters.get("skuName") or parameters.get("skuname") or ""
    detail = [item.get("provisioner") or ""] + ([sku] if sku else [])
    return f"{(item.get('metadata') or {}).get('name')} ({', '.join(p for p in detail if p)})"


def read_default_storage_class(resource):
    """The cluster's default StorageClass as '<name> (<provisioner>, <sku>)', or None when none is marked.

    Reads the cluster's StorageClasses through its CloudBolt container
    orchestrator (the wrapper CloudBolt builds with the endpoint, credential
    and SSL settings), and picks the class annotated
    storageclass.kubernetes.io/is-default-class "true". Raises AKSError when
    the API cannot be read, for example while the cluster is stopped.
    https://kubernetes.io/docs/reference/kubernetes-api/config-and-storage-resources/storage-class-v1/
    https://kubernetes.io/docs/tasks/administer-cluster/change-default-storage-class/
    https://learn.microsoft.com/en-us/azure/aks/concepts-storage
    """
    from containerorchestrators.kuberneteshandler.models import Kubernetes

    orchestrator_id = resource.get_cf_values_as_dict().get(CLUSTER_ORCHESTRATOR_FIELD)
    orchestrator = None
    try:
        if orchestrator_id not in (None, ""):
            orchestrator = Kubernetes.objects.filter(id=int(str(orchestrator_id).strip())).first()
    except (TypeError, ValueError):
        orchestrator = None
    if orchestrator is None:
        raise AKSError(
            f"Cluster '{resource.name}' has no container orchestrator, so its StorageClasses cannot be read. "
            "Run the Azure Kubernetes Service blueprint's discovery."
        )
    try:
        wrapper = orchestrator.get_api_wrapper()
        response = wrapper.requests_get(f"{_kubernetes_root(wrapper)}/apis/storage.k8s.io/v1/storageclasses")
        items = (response.json() or {}).get("items") or []
    except Exception as exc:  # noqa: BLE001 - wrapper, network and JSON errors all mean "could not read"
        raise AKSError(f"The cluster's StorageClasses could not be read: {exc}")
    defaults = [
        item for item in items
        if str(((item.get("metadata") or {}).get("annotations") or {}).get(DEFAULT_CLASS_ANNOTATION)).lower() == "true"
    ]
    if not defaults:
        return None
    defaults.sort(key=lambda item: (item.get("metadata") or {}).get("name") or "")
    return _describe_class(defaults[0])


def stamp_default_storage_class(resource):
    """Record the default StorageClass on the resource. Never raises; None when it could not be read.

    A cluster with no class marked default clears the stored value and also
    returns None.
    """
    try:
        text = read_default_storage_class(resource)
    except Exception as exc:  # noqa: BLE001 - recording this must never fail a build or an action
        logger.warning("Could not read the default StorageClass of %s: %s", resource, exc)
        return None
    try:
        ensure_cluster_fields()
        resource.set_value_for_custom_field(DEFAULT_CLASS_FIELD, text, ignore_none_value=True)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not record the default StorageClass of %s: %s", resource, exc)
    return text


def baseline_rows(cluster_json, resource=None):
    """Rows for the UI and for action output: [{"key", "label", "state", "detail", "docs"}].

    state is on, off, managed or unknown.
    https://learn.microsoft.com/en-us/rest/api/aks/managed-clusters/get
    """
    props = (cluster_json or {}).get("properties") or {}
    missing = set(baseline_missing(cluster_json))

    def row(key, label, state, detail, docs):
        return {"key": key, "label": label, "state": state, "detail": detail, "docs": docs}

    def switch(key, label, detail_on, docs):
        on = key not in missing
        return row(key, label, "on" if on else "off", detail_on if on else "Not turned on", docs)

    issuer = (props.get("oidcIssuerProfile") or {}).get("issuerURL") or "Tokens for workload identity"
    stored = ""
    if resource is not None:
        stored = str(resource.get_cf_values_as_dict().get(DEFAULT_CLASS_FIELD) or "")
    dataplane = str((props.get("networkProfile") or {}).get("networkDataplane") or "").lower()
    docs_aks = "https://learn.microsoft.com/en-us/azure/aks/"
    return [
        switch("oidc_issuer", "OIDC issuer", issuer, docs_aks + "use-oidc-issuer"),
        switch("workload_identity", "Workload identity", "Pods sign in to Microsoft Entra ID without stored secrets",
               docs_aks + "workload-identity-overview"),
        switch("disk_csi", "Azure Disk CSI driver", "Volumes on Azure managed disks", docs_aks + "csi-storage-drivers"),
        switch("file_csi", "Azure Files CSI driver", "Shared volumes on Azure Files", docs_aks + "csi-storage-drivers"),
        switch("snapshot_controller", "Volume snapshot controller", "Snapshots of disk volumes", docs_aks + "csi-storage-drivers"),
        row("default_storage_class", "Default StorageClass", "on" if stored else "unknown",
            stored or f"Not read yet. Run {BASELINE_ACTION_NAME}.", docs_aks + "concepts-storage"),
        row("dns", "CoreDNS", "managed", "Cluster DNS", docs_aks + "support-policies"),
        row("metrics_server", "Metrics Server", "managed", "CPU and memory metrics for autoscaling",
            docs_aks + "use-metrics-server-vertical-pod-autoscaler"),
        row("network", "Service routing", "managed",
            "Cilium (no kube-proxy)" if dataplane == "cilium" else "kube-proxy, managed by AKS",
            docs_aks + "azure-cni-powered-by-cilium"),
        row("node_health", "Node problem detector and auto-repair", "managed", "Built in on Linux nodes",
            docs_aks + "node-auto-repair"),
    ]


# ---------------------------------------------------------------------------
# Power schedule: pure schedule maths (no Django)
# ---------------------------------------------------------------------------
# These are a copy of the same functions in shared_modules/SHM-uj1izdsm (AWS
# EKS node groups) and should move to one shared schedule module when the
# three Kubernetes blueprints are consolidated.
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
    first_day = now_utc.astimezone(tz).date() - datetime.timedelta(days=LOOKBACK_DAYS)
    events = []
    for offset in range(LOOKBACK_DAYS + LOOKAHEAD_DAYS + 1):
        day = first_day + datetime.timedelta(days=offset)
        for kind, times in (("on", on_times), ("off", off_times)):
            for day_of_week, hour, slot in times:
                if int(day_of_week) != day.weekday():
                    continue
                local = datetime.datetime(day.year, day.month, day.day, int(hour), int(slot), tzinfo=tz)
                events.append((local.astimezone(datetime.timezone.utc), kind))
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


def _iso(when):
    return when.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# Power schedule: the cluster resource
# ---------------------------------------------------------------------------

RECURRING_JOB_NAME = "Stop and Start AKS Clusters on Power Schedule"
SCHEDULE_STATE_FIELD = "aks_schedule_state"
SCHEDULE_LAST_APPLIED_FIELD = "aks_schedule_last_applied"
SCHEDULE_SAVED_SIZES_FIELD = "aks_schedule_saved_sizes"
# A boundary is acted on only while it is at most this old, so a schedule set
# in the evening does not stop the cluster at once, and a missed tick is
# still caught by the next one.
MAX_BOUNDARY_AGE = datetime.timedelta(minutes=60)

SCHEDULE_FIELDS = [
    (
        SCHEDULE_STATE_FIELD,
        "Power Schedule State",
        "STR",
        "on when the cluster runs, off when the power schedule stopped it; stopping and starting while "
        "AKS carries out the change; pools_off while the schedule keeps the cluster running with some "
        "node pools stopped, pools_stopping and pools_starting while it changes them.",
    ),
    (
        SCHEDULE_LAST_APPLIED_FIELD,
        "Power Schedule Last Applied",
        "STR",
        "UTC time of the scheduled on or off the power schedule engine last acted on.",
    ),
    (
        SCHEDULE_SAVED_SIZES_FIELD,
        "Power Schedule Saved Sizes",
        "TXT",
        "Node pool sizes saved just before the power schedule stopped the cluster, as JSON; the cluster "
        "returns with them at the next scheduled on. A pool the schedule stopped on its own carries "
        "stopped: true until it is started again.",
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


def scheduled_clusters():
    """Active AKS cluster resources that have power on or off times, or a stop or start still in flight.

    The Kubernetes Cluster resource type is shared with EKS and GKE, so only
    resources carrying aks_cluster_name count. A cluster whose schedule was
    removed while its stop or start was in flight, or while node pools are
    stopped, stays in the list until that finishes.
    """
    base = Resource.objects.filter(resource_type__name=CLUSTER_RESOURCE_TYPE, lifecycle="ACTIVE")
    pending_ids = base.filter(
        attributes__field__name=SCHEDULE_STATE_FIELD,
        attributes__str_value__in=("stopping", "starting") + POOL_SCHEDULE_STATES,
    ).values_list("id", flat=True)
    candidates = (
        base.filter(
            Q(power_on_scheduled_times__isnull=False)
            | Q(power_off_scheduled_times__isnull=False)
            | Q(id__in=list(pending_ids))
        )
        .distinct()
        .order_by("name")
    )
    found = [r for r in candidates if r.get_cf_values_as_dict().get(AKS_MARKER_FIELD)]
    # A cluster with a pool the schedule stopped is included even after its schedule was removed.
    seen = {r.id for r in found}
    for r in base.filter(attributes__field__name=SCHEDULE_SAVED_SIZES_FIELD).distinct().order_by("name"):
        if r.id not in seen and r.get_cf_values_as_dict().get(AKS_MARKER_FIELD) and pools_stopped_by_schedule(r):
            found.append(r)
    return found


# ---------------------------------------------------------------------------
# Power schedule: node pools that stay up
# ---------------------------------------------------------------------------
# Every AKS Node Pool sub-resource has a power schedule policy (follow or
# always_on, stored by cluster_power_schedule, SHM-uvuwh2u4). A scheduled off
# has two modes. When every pool follows, the whole cluster is stopped. When at
# least one USER pool is always_on, the cluster keeps running and only the User
# pools that follow are stopped, one at a time; System pools cannot be stopped
# (AKS refuses) and so always stay up, and a System pool marked always_on is no
# reason to switch modes. The pools the schedule stopped are remembered in the
# saved sizes JSON ("stopped": true) so the next on, or a policy change to
# always_on, starts exactly those.
# https://learn.microsoft.com/en-us/azure/aks/start-stop-nodepools
# https://learn.microsoft.com/en-us/rest/api/aks/agent-pools/create-or-update

STATE_POOLS_OFF = "pools_off"
STATE_POOLS_STOPPING = "pools_stopping"
STATE_POOLS_STARTING = "pools_starting"
POOL_SCHEDULE_STATES = (STATE_POOLS_OFF, STATE_POOLS_STOPPING, STATE_POOLS_STARTING)
POOL_MODE_USER = "User"
POOL_MODE_SYSTEM = "System"
POLICY_FOLLOW = cluster_power_schedule.POLICY_FOLLOW
POLICY_ALWAYS_ON = cluster_power_schedule.POLICY_ALWAYS_ON


def pool_policies(resource):
    """{pool name: policy} for the cluster's AKS Node Pool sub-resources; a pool without one follows."""
    return {sub.name: cluster_power_schedule.pool_policy(sub) for sub in pool_sub_resources(resource)}


def has_node_auto_provisioning(cluster_json):
    """True when the cluster uses node auto-provisioning, which cannot stop node pools.

    properties.nodeProvisioningProfile.mode is Auto (Manual is the default).
    https://learn.microsoft.com/en-us/azure/aks/use-node-auto-provisioning
    https://learn.microsoft.com/en-us/azure/aks/start-stop-nodepools
    """
    props = (cluster_json or {}).get("properties") or {}
    return str((props.get("nodeProvisioningProfile") or {}).get("mode") or "").lower() == "auto"


def pools_stopped_by_schedule(resource):
    """Names of the node pools the power schedule stopped on their own and has not started again."""
    return sorted(name for name, entry in _saved_sizes(resource).items()
                  if isinstance(entry, dict) and entry.get("stopped"))


def schedule_off_plan(resource, cluster_json=None):
    """What the next scheduled off does, from CloudBolt's records only (no Azure call).

    Keys: mode ("cluster" stops the whole cluster, "pools" keeps it running
    and stops only ``stop``), stop (User pools that follow), keep_user (User
    pools that are always on), system (System pools, never stopped),
    system_always_on (System pools marked always on, which change nothing),
    nap (cluster_json shows node auto-provisioning) and no_effect (one
    sentence on why the schedule can do nothing, or "").
    """
    stop, keep_user, system, system_always_on = [], [], [], []
    for sub in pool_sub_resources(resource):
        mode = str(sub.get_cf_values_as_dict().get("aks_pool_mode") or "")
        always_on = cluster_power_schedule.pool_policy(sub) == POLICY_ALWAYS_ON
        if mode == POOL_MODE_SYSTEM:
            system.append(sub.name)
            if always_on:
                system_always_on.append(sub.name)
        elif always_on:
            keep_user.append(sub.name)
        else:
            stop.append(sub.name)
    nap = has_node_auto_provisioning(cluster_json)
    mode = "pools" if keep_user else "cluster"
    no_effect = ""
    if nap:
        no_effect = ("The cluster uses node auto-provisioning, which AKS cannot stop, so the power schedule "
                     "cannot stop the cluster or its node pools.")
    elif mode == "pools" and not stop:
        no_effect = ("Every User node pool is set to always on and System pools cannot be stopped, so a "
                     "scheduled off stops nothing.")
    return {"mode": mode, "stop": sorted(stop), "keep_user": sorted(keep_user), "system": sorted(system),
            "system_always_on": sorted(system_always_on), "nap": nap, "no_effect": no_effect}


def _mark_pool(resource, name, pool_json):
    """Remember that the schedule is stopping a pool, with the size it runs now."""
    sizes = _saved_sizes(resource)
    entry = _size_entry(pool_json)
    entry["stopped"] = True
    sizes[name] = entry
    _store(resource, **{SCHEDULE_SAVED_SIZES_FIELD: json.dumps(sizes)})


def _unmark_pool(resource, name):
    sizes = _saved_sizes(resource)
    if name in sizes:
        del sizes[name]
        _store(resource, **{SCHEDULE_SAVED_SIZES_FIELD: json.dumps(sizes)})


def _pool_settled(pool_json):
    return _is_terminal(((pool_json or {}).get("properties") or {}).get("provisioningState"))


def stopped_pool_message(resource, pool_name):
    """Why a node pool is stopped, for the day-2 actions that cannot run on it. Never raises."""
    try:
        if pool_name not in pools_stopped_by_schedule(resource):
            return (f"Node pool '{pool_name}' is stopped, not by the power schedule. Start it in Azure "
                    "(the portal, or az aks nodepool start).")
        status = power_schedule_status(resource)
        text = f"Node pool '{pool_name}' is stopped by the cluster's power schedule"
        if status["next_start_utc"]:
            text += f" and starts again {_local_text(status['next_start_utc'], status['timezone'])}"
        return (text + f". To use it now, set its policy to Always on with {POOL_POLICY_ACTION_NAME}, "
                "which starts it at once.")
    except Exception as exc:  # noqa: BLE001 - a message builder must not hide the real failure
        logger.warning("Could not build the stopped-pool message: %s", exc)
        return f"Node pool '{pool_name}' is stopped by the cluster's power schedule."


def start_scheduled_pool(resource, cluster, name, progress=None):
    """Start a node pool the schedule stopped, wait, and clear its marker. Returns the pool.

    The cluster must be running. https://learn.microsoft.com/en-us/azure/aks/start-stop-nodepools
    """
    progress = progress or set_progress
    pool = cluster.get_pool(name)
    if pool_is_stopped(pool):
        progress(f"Starting node pool '{name}' of '{cluster.name}'...")
        pool = cluster.set_pool_power(name, POWER_RUNNING, saved=_saved_sizes(resource).get(name))
    if not pool_is_stopped(pool):
        _unmark_pool(resource, name)
    upsert_pool_sub_resource(resource, pool, keep_counts=pool_is_stopped(pool))
    return pool


def _pool_want(resource, kind, due, state):
    """What the node pool engine should do on this pass: "off" (stop the pools that follow), "on" (start
    every pool the schedule stopped), "release" (start only the stopped pools that are now always on), or None."""
    marked = pools_stopped_by_schedule(resource)
    if kind == "off" and (due or state == STATE_POOLS_STOPPING) and schedule_off_plan(resource)["mode"] == "pools":
        return "off"
    if marked:
        if kind in ("on", None):
            return "on"
        policies = pool_policies(resource)
        if any(policies.get(name) == POLICY_ALWAYS_ON for name in marked):
            return "release"
    if state in (STATE_POOLS_STOPPING, STATE_POOLS_STARTING):
        # Nothing left to do for an earlier pass: settle the state.
        return "release"
    return None


def _next_pool_op(resource, cluster, want):
    """The next node pool power change, as ((pool name, Stopped or Running) or None, busy).

    One pool at a time. Pools the schedule stopped are started first when
    ``want`` is "on", or when their policy is now always on. With ``want`` "off"
    the next running User pool that follows is stopped. ``busy`` is True when a
    pool that matters is still changing, so the caller waits.
    """
    pools = cluster.list_pools()
    policies = pool_policies(resource)
    by_name = {pool.get("name"): pool for pool in pools}
    busy = False
    for name in pools_stopped_by_schedule(resource):
        pool = by_name.get(name)
        if pool is None:
            _unmark_pool(resource, name)
            continue
        if want != "on" and policies.get(name) != POLICY_ALWAYS_ON:
            continue
        if not _pool_settled(pool):
            busy = True
            continue
        if not pool_is_stopped(pool):
            _unmark_pool(resource, name)
            continue
        return (name, POWER_RUNNING), busy
    if want == "off":
        for pool in pools:
            name = pool.get("name")
            props = pool.get("properties") or {}
            if props.get("mode") != POOL_MODE_USER or policies.get(name) == POLICY_ALWAYS_ON:
                continue
            if pool_is_stopped(pool):
                continue
            if not _pool_settled(pool):
                busy = True
                continue
            state = str(props.get("provisioningState") or "")
            if state.lower() != "succeeded":
                # AKS stops only a pool whose provisioningState is Succeeded.
                set_progress(f"Node pool '{name}' is {state}, not Succeeded, so the schedule leaves it running.")
                continue
            return (name, POWER_STOPPED), busy
    return None, busy


def _issue_pool_op(plan, op, progress):
    """Ask AKS for one node pool power change without waiting, and record it."""
    resource, cluster, pool = plan["resource"], plan["cluster"], plan["pool"]
    name, code = op
    stopping = code == POWER_STOPPED
    if stopping:
        _mark_pool(resource, name, cluster.get_pool(name))
    try:
        cluster.request_pool_power(name, code, saved=_saved_sizes(resource).get(name))
    except AKSError:
        if stopping:
            _unmark_pool(resource, name)
        raise
    progress(f"Scheduled: {'stopping' if stopping else 'starting'} node pool '{name}' of cluster '{cluster.name}'")
    pool["op"], pool["issued_at"] = op, time.time()
    _store(resource, **{SCHEDULE_STATE_FIELD: STATE_POOLS_STOPPING if pool["want"] == "off" else STATE_POOLS_STARTING})


def _finalize_pools(plan, progress, failed=False):
    """No node pool change is left: refresh the pool records and record the state."""
    resource, cluster, pool, result = plan["resource"], plan["cluster"], plan["pool"], plan["result"]
    if not failed:
        try:
            pools = cluster.list_pools()
            if pools:
                sync_pool_sub_resources(resource, pools)
        except AKSError as exc:
            progress(f"Node pools were not refreshed: {exc}")
    values = {SCHEDULE_STATE_FIELD: STATE_POOLS_OFF if pools_stopped_by_schedule(resource) else "on"}
    if failed and plan["stamp"]:
        # Retry the boundary on the next run while it is inside the window.
        values[SCHEDULE_LAST_APPLIED_FIELD] = None
    _store(resource, **values)
    if pool["changed"]:
        result["changed"].append(result["cluster"])
        result["notes"].extend(pool["changed"])


def _advance_pool_plan(plan, progress):
    """Follow the node pool change in flight and issue the next one. True while it still waits on AKS."""
    resource, cluster, pool, result = plan["resource"], plan["cluster"], plan["pool"], plan["result"]
    if pool["op"] is not None:
        pname, code = pool["op"]
        current = cluster.get_pool(pname, allow_404=True)
        if current is None:
            _unmark_pool(resource, pname)
        elif not _pool_settled(current):
            return True
        elif pool_is_stopped(current) == (code == POWER_STOPPED):
            if code == POWER_RUNNING:
                _unmark_pool(resource, pname)
            upsert_pool_sub_resource(resource, current, keep_counts=pool_is_stopped(current))
            pool["changed"].append(f"{pname} {'stopped' if code == POWER_STOPPED else 'started'}")
        else:
            issued = pool["issued_at"]
            if issued is not None and time.time() - issued < _TRANSITION_GRACE_SECONDS:
                return True
            if code == POWER_STOPPED:
                _unmark_pool(resource, pname)
            power = str((((current.get("properties") or {}).get("powerState")) or {}).get("code") or "unknown")
            result["errors"].append(
                f"{result['cluster']}: node pool '{pname}' did not {'stop' if code == POWER_STOPPED else 'start'}: "
                f"power state {power}"
            )
            _finalize_pools(plan, progress, failed=True)
            return False
        pool["op"] = None
    op, busy = _next_pool_op(resource, cluster, pool["want"])
    if op is None:
        if busy:
            return True
        _finalize_pools(plan, progress)
        return False
    _issue_pool_op(plan, op, progress)
    return True


def _start_pool_work(plan, current, want, due, stamp, progress):
    """Phase one of the node pool modes: issue the first node pool change, or settle when there is none."""
    resource, cluster, result = plan["resource"], plan["cluster"], plan["result"]
    name = result["cluster"]
    provisioning = _provisioning_state(current)
    if not _is_terminal(provisioning):
        result["waiting"].append(f"{name} (another operation is in progress: {provisioning})")
        return
    if want == "off" and has_node_auto_provisioning(current):
        result["errors"].append(
            f"{name}: AKS cannot stop node pools of a cluster with node auto-provisioning, so the scheduled "
            "off was not applied"
        )
        return
    plan["pool"] = {"want": want, "op": None, "issued_at": None, "changed": []}
    if due and stamp:
        plan["stamp"] = stamp
        _store(resource, **{SCHEDULE_LAST_APPLIED_FIELD: stamp})
    try:
        op, busy = _next_pool_op(resource, cluster, want)
        if op is not None:
            _issue_pool_op(plan, op, progress)
            return
    except AKSError as exc:
        result["errors"].append(f"{name}: {exc}")
        plan["pool"] = None
        if due and stamp:
            _store(resource, **{SCHEDULE_LAST_APPLIED_FIELD: None})
        return
    if busy:
        # A pool is still changing: the shared wait follows it up.
        _store(resource, **{SCHEDULE_STATE_FIELD: STATE_POOLS_STOPPING if want == "off" else STATE_POOLS_STARTING})
        return
    _finalize_pools(plan, progress)
    result["skipped"].append(name)


def _blank_result(cluster, action="none", boundary=None):
    return {
        "cluster": cluster,
        "action": action,
        "boundary": boundary,
        "changed": [],
        "skipped": [],
        "waiting": [],
        "errors": [],
        "notes": [],
    }


def _is_gone(exc):
    return exc.status_code == 404 and exc.code in GONE_ERROR_CODES


def _finalize_power(plan, cluster_json, kind, progress):
    """The cluster is in the state the schedule wanted: record it (the tail of a stop or start)."""
    resource, cluster = plan["resource"], plan["cluster"]
    _refresh_after_power_change(resource, cluster, cluster_json, kind == "on", progress)
    values = {SCHEDULE_STATE_FIELD: kind}
    if plan["stamp"]:
        values[SCHEDULE_LAST_APPLIED_FIELD] = plan["stamp"]
    _store(resource, **values)


def start_power_schedule(resource, now_utc, progress=None, max_age=MAX_BOUNDARY_AGE):
    """
    Phase one for a cluster: decide whether its latest scheduled transition is
    due and, when it is, ask AKS to stop or start it without waiting. Returns
    a plan for finish_power_schedules; plan["result"] is final when nothing
    was due. Makes no ARM call unless something is due or in flight.

    Due means the transition is at most `max_age` old and differs from the
    aks_schedule_last_applied stamp. In flight means aks_schedule_state is
    stopping or starting. A cluster already in the wanted power state is
    recorded without a request; one with another operation running is listed
    under waiting; a refused request is an error and nothing is stamped, so
    the next run retries while the transition is inside max_age.

    When a User node pool is always on, a due off keeps the cluster running
    and stops only the User pools that follow, one pool per request (see
    schedule_off_plan); a due on, or a pool whose policy became always on,
    starts the pools the schedule stopped. The plan then carries a "pool" dict
    that finish_power_schedules follows up.
    https://learn.microsoft.com/en-us/rest/api/aks/managed-clusters/stop
    https://learn.microsoft.com/en-us/rest/api/aks/managed-clusters/start
    https://learn.microsoft.com/en-us/azure/aks/start-stop-cluster
    """
    progress = progress or set_progress
    values = resource.get_cf_values_as_dict()
    name = values.get(AKS_MARKER_FIELD) or resource.name
    result = _blank_result(name)
    plan = {"resource": resource, "result": result, "cluster": None, "kind": None, "stamp": None,
            "issued_at": None, "pool": None}

    state = values.get(SCHEDULE_STATE_FIELD) or ""
    last_applied = values.get(SCHEDULE_LAST_APPLIED_FIELD) or ""
    kind = stamp = None
    due = False
    try:
        found = schedule_boundary(resource, now_utc)
    except Exception as exc:  # noqa: BLE001 - a time zone name that is not IANA must not crash the run
        found = None
        result["errors"].append(f"{name}: the power schedule could not be read ({exc})")
    if found is not None:
        kind, when = found
        stamp = _iso(when)
        result["boundary"] = stamp
        due = now_utc - when <= max_age and stamp != last_applied
    pending = state in ("stopping", "starting")
    want_pool = None
    try:
        want_pool = _pool_want(resource, kind, due, state)
    except Exception as exc:  # noqa: BLE001 - the node pool modes must not break the whole-cluster path
        # Do not fall through to a whole-cluster stop when the policies cannot be read.
        result["errors"].append(f"{name}: the node pool policies could not be read ({exc}); nothing was changed")
        return plan
    if not due and not pending and not want_pool:
        return plan
    if due:
        result["action"] = kind

    try:
        cluster = cluster_for_resource(resource)
        current = cluster.get()
    except AKSError as exc:
        if pending and _is_gone(exc):
            _store(resource, **{SCHEDULE_STATE_FIELD: None})
            result["errors"].append(f"{name}: the cluster no longer exists in Azure")
        else:
            result["errors"].append(f"{name}: {exc}")
        return plan
    plan["cluster"] = cluster

    # Node pool modes: the cluster runs and no cluster stop or start is in flight.
    if want_pool and not pending and power_state(current) != POWER_STOPPED:
        _start_pool_work(plan, current, want_pool, due, stamp, progress)
        return plan

    if want_pool == "off" and pending and due:
        # The schedule keeps pools running, so never stop the whole cluster: wait for the operation in flight.
        result["waiting"].append(f"{name} (the cluster is {state}; the scheduled off is retried on the next run)")
        plan["kind"] = "off" if state == "stopping" else "on"
        return plan

    if not due:
        # A stop or start from an earlier run: follow it up.
        if pending:
            plan["kind"] = "off" if state == "stopping" else "on"
        return plan

    want = POWER_STOPPED if kind == "off" else POWER_RUNNING
    transition = "Stopping" if kind == "off" else "Starting"
    provisioning = _provisioning_state(current)
    if not _is_terminal(provisioning):
        if provisioning == transition:
            _store(resource, **{SCHEDULE_LAST_APPLIED_FIELD: stamp,
                                SCHEDULE_STATE_FIELD: "stopping" if kind == "off" else "starting"})
            plan.update(kind=kind, stamp=stamp)
        else:
            result["waiting"].append(f"{name} (another operation is in progress: {provisioning})")
        return plan
    if power_state(current) == want:
        plan.update(stamp=stamp)
        try:
            _finalize_power(plan, current, kind, progress)
        except Exception as exc:  # noqa: BLE001 - reported, retried on the next run
            result["errors"].append(f"{name}: {exc}")
        else:
            result["skipped"].append(name)
        return plan

    try:
        if kind == "off":
            _save_pool_sizes(resource, cluster)
            cluster.request_stop()
        else:
            cluster.request_start()
    except AKSError as exc:
        result["errors"].append(f"{name}: {exc}")
        return plan
    progress(f"Scheduled {kind}: {'stopping' if kind == 'off' else 'starting'} cluster '{name}'")
    _store(resource, **{SCHEDULE_LAST_APPLIED_FIELD: stamp,
                        SCHEDULE_STATE_FIELD: "stopping" if kind == "off" else "starting"})
    plan.update(kind=kind, stamp=stamp, issued_at=time.time())
    return plan


def finish_power_schedules(plans, timeout=480, progress=None, poll_seconds=POLL_SECONDS):
    """
    Phase two for every plan from start_power_schedule: one loop reads each
    cluster in flight until its provisioning state is terminal, with a single
    deadline of `timeout` seconds for the whole run. A cluster in the wanted
    power state is recorded (parameters, node pools, and for a start the
    container orchestrator); one that is not is an error, and its boundary is
    retried while it is inside the window. Clusters still stopping or starting
    at the deadline are listed under "waiting"; their state stays stopping or
    starting, so the next run follows them up. Returns the per-cluster result
    dicts: {"cluster", "action", "boundary", "changed", "skipped", "waiting",
    "errors"}.
    https://learn.microsoft.com/en-us/rest/api/aks/managed-clusters/get
    https://learn.microsoft.com/en-us/azure/aks/start-stop-cluster
    """
    progress = progress or set_progress
    deadline = time.time() + timeout
    live = [p for p in plans if (p["kind"] or p["pool"]) and p["cluster"] is not None]
    while live:
        still = []
        for plan in live:
            result = plan["result"]
            name = result["cluster"]
            kind = plan["kind"]
            if plan["pool"]:
                # A node pool mode: one pool change at a time, followed up here.
                try:
                    if _advance_pool_plan(plan, progress):
                        still.append(plan)
                except Exception as exc:  # noqa: BLE001 - the state stays as it is; the next run reads the pools again
                    result["errors"].append(f"{name}: {exc}")
                continue
            want = POWER_STOPPED if kind == "off" else POWER_RUNNING
            try:
                try:
                    current = plan["cluster"].get()
                except AKSError as exc:
                    if _is_gone(exc):
                        _store(plan["resource"], **{SCHEDULE_STATE_FIELD: None})
                        result["errors"].append(f"{name}: the cluster no longer exists in Azure")
                    else:
                        result["errors"].append(f"{name}: could not read the cluster: {exc}")
                    continue
                provisioning = _provisioning_state(current)
                if not _is_terminal(provisioning):
                    still.append(plan)
                    continue
                power = power_state(current)
                if power != want:
                    # AKS may report the old state for a moment after accepting the request.
                    issued = plan["issued_at"]
                    if issued is not None and time.time() - issued < _TRANSITION_GRACE_SECONDS:
                        still.append(plan)
                        continue
                    result["errors"].append(
                        f"{name} did not {'stop' if kind == 'off' else 'start'}: provisioning state "
                        f"{provisioning}, power state {power or 'unknown'}"
                    )
                    # Retry the boundary on the next run while it is inside the window.
                    _store(plan["resource"], **{
                        SCHEDULE_STATE_FIELD: "off" if power == POWER_STOPPED else "on",
                        SCHEDULE_LAST_APPLIED_FIELD: None,
                    })
                    continue
                _finalize_power(plan, current, kind, progress)
                result["changed"].append(name)
            except Exception as exc:  # noqa: BLE001 - one cluster must not lose the others' results
                # The state stays stopping or starting, so the next run reads the cluster again.
                result["errors"].append(f"{name}: {exc}")
        live = still
        if live:
            if time.time() >= deadline:
                break
            progress(f"{len(live)} cluster(s) still stopping or starting", increment_tasks=1)
            time.sleep(poll_seconds)

    for plan in live:
        plan["result"]["waiting"].append(plan["result"]["cluster"])
    return [plan["result"] for plan in plans]


def power_schedule_status(resource, now_utc=None, cluster_json=None):
    """
    What a UI or message shows about the cluster's power schedule; never
    raises. Keys: has_schedule, timezone, state, last_applied, next_action,
    next_time_utc and next_start_utc (ISO UTC; the latter is the next "on",
    None when there is none), saved_sizes ({pool: {"count", "min", "max",
    "mode", "stopped"}}), stopped_pools (node pools the schedule stopped on their own), off_plan
    (schedule_off_plan), engine_enabled (True or False for whether the RECURRING_JOB_NAME
    recurring job exists and is enabled; None when that lookup failed),
    power_state (from cluster_json when given, else the stored one), stopped,
    stopped_by_schedule (stopped and the schedule stopped or is stopping it),
    and orphaned (stopped by a schedule that has since been removed).
    """
    status = {
        "has_schedule": False,
        "timezone": None,
        "state": None,
        "last_applied": None,
        "next_action": None,
        "next_time_utc": None,
        "next_start_utc": None,
        "saved_sizes": {},
        "stopped_pools": [],
        "off_plan": None,
        "engine_enabled": None,
        "power_state": "",
        "stopped": False,
        "stopped_by_schedule": False,
        "orphaned": False,
    }
    try:
        now = now_utc or datetime.datetime.now(datetime.timezone.utc)
        values = resource.get_cf_values_as_dict()
        on_times, off_times, tz_name = schedule_times(resource)
        status["has_schedule"] = bool(tz_name)
        status["timezone"] = tz_name
        status["state"] = values.get(SCHEDULE_STATE_FIELD) or None
        status["last_applied"] = values.get(SCHEDULE_LAST_APPLIED_FIELD) or None
        status["saved_sizes"] = _saved_sizes(resource)
        status["stopped_pools"] = pools_stopped_by_schedule(resource)
        if tz_name:
            upcoming = next_boundary_from_times(on_times, off_times, tz_name, now)
            if upcoming:
                status["next_action"], status["next_time_utc"] = upcoming[0], _iso(upcoming[1])
            starts = [e for e in schedule_events(on_times, off_times, tz_name, now) if e[0] > now and e[1] == "on"]
            if starts:
                status["next_start_utc"] = _iso(starts[0][0])
        current = power_state(cluster_json) if cluster_json is not None else str(values.get("aks_power_state") or "")
        status["power_state"] = current
        status["stopped"] = current == POWER_STOPPED
        status["stopped_by_schedule"] = status["stopped"] and status["state"] in ("off", "stopping")
        status["orphaned"] = status["stopped_by_schedule"] and not status["has_schedule"]
    except Exception as exc:  # noqa: BLE001 - a status read must not break a page
        logger.warning("power schedule status unavailable: %s", exc)
    try:
        status["off_plan"] = schedule_off_plan(resource, cluster_json)
    except Exception as exc:  # noqa: BLE001 - the plan alone may fail without blanking the rest
        logger.warning("power schedule off plan unavailable: %s", exc)
    try:
        from jobs.models import RecurringJob

        status["engine_enabled"] = RecurringJob.objects.filter(name=RECURRING_JOB_NAME, enabled=True).exists()
    except Exception as exc:  # noqa: BLE001
        status["engine_enabled"] = None
        logger.warning("could not look up the power schedule recurring job: %s", exc)
    return status
