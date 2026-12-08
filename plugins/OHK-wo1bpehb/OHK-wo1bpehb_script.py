"""
CloudBolt day-2 resource action: Manage JupyterHub.

Runs on an AWS EKS cluster resource (BP-r5apcf7e). Install or upgrade puts a
JupyterHub (Zero to JupyterHub chart) on the cluster behind an internal load
balancer and registers it with CloudBolt so the Notebook Workspace blueprint
can order workspaces from it. Uninstall removes the hub again.

Install or upgrade, in order: read what the cluster has (nodes and zones,
GPUs, EBS CSI driver, StorageClasses, AWS Load Balancer Controller), install
the EBS CSI driver add-on with EKS Pod Identity when it is missing, create the
gp3 StorageClass when it is missing, run Helm in the cluster, wait for the
load balancer, save the hub's service token in a connection info labeled
jupyterhub, set the hub's environment parameters on the cluster's environment,
and check that CloudBolt can reach the hub.

Uninstall refuses while Notebook Workspace resources still use the hub. It
leaves the EBS CSI add-on and the gp3 StorageClass in place.

Action Inputs:
  - jupyterhub_operation (STR, required): install or uninstall.
  - jupyterhub_tls_secret_name (STR, optional): an existing kubernetes.io/tls
    Secret in the jupyterhub namespace; the hub then serves HTTPS.

Entry point: run(job, resource, **kwargs) -> (status, output_msg, error_msg)
"""

import json
import time
import urllib.parse

from botocore.exceptions import ClientError

from common.methods import set_progress
from infrastructure.models import CustomField, Environment
from resources.models import Resource
from utilities.logger import ThreadLogger
from utilities.models import ConnectionInfo

from shared_modules import eks_namespace, eks_nodegroups, jupyterhub_workspace as jw, stormforge

logger = ThreadLogger(__name__)

NAMESPACE = "jupyterhub"
RELEASE = "jupyterhub"
INSTALLER = "cloudbolt-jupyterhub-installer"
# Zero to JupyterHub 4.4.5 ships JupyterHub 5.5.5. JupyterHub 6 changes the body
# of the start-server call, so do not raise this without updating SHM-sihzp1eu
# (jupyterhub_workspace).
# https://z2jh.jupyter.org/en/stable/jupyterhub/installation.html
CHART_VERSION = "4.4.5"
CHART_REPO = "https://hub.jupyter.org/helm-chart/"
CHART_ARGS = ["jupyterhub", "--repo", CHART_REPO, "--version", CHART_VERSION]

ZONE_LABEL = "topology.kubernetes.io/zone"  # https://kubernetes.io/docs/reference/labels-annotations-taints/#topologykubernetesiozone
GPU_RESOURCE = "nvidia.com/gpu"
STORAGE_CLASS = "gp3"
DEFAULT_CLASS_ANNOTATION = "storageclass.kubernetes.io/is-default-class"  # https://kubernetes.io/docs/tasks/administer-cluster/change-default-storage-class/
EBS_PROVISIONER = "ebs.csi.aws.com"
SERVICE_NAME = "proxy-public"
TOKEN_SECRET = "hub"
TOKEN_KEY = "hub.services.cloudbolt.apiToken"
SERVICE_ACCOUNT_NAME = "cloudbolt"

CSI_ADDON = "aws-ebs-csi-driver"
POD_IDENTITY_ADDON = "eks-pod-identity-agent"
CSI_ROLE_NAME = "CloudBoltEbsCsiDriverRole"
CSI_SERVICE_ACCOUNT = "ebs-csi-controller-sa"
CSI_NAMESPACE = "kube-system"
# https://docs.aws.amazon.com/eks/latest/userguide/ebs-csi.html (policy
# AmazonEBSCSIDriverPolicyV2); the policy page lists this ARN:
# https://docs.aws.amazon.com/aws-managed-policy/latest/reference/AmazonEBSCSIDriverPolicyV2.html
CSI_POLICY_PATH = "iam::aws:policy/AmazonEBSCSIDriverPolicyV2"

CONNECTION_PREFIX = "JupyterHub "
FIELD_URL = "jupyterhub_url"
FIELD_VERSION = "jupyterhub_version"

ADDON_WAIT_SECONDS = 900
LB_WAIT_SECONDS = 600
VERIFY_WAIT_SECONDS = 300
NAMESPACE_WAIT_SECONDS = 600
POLL_SECONDS = 10


class HubInstallError(Exception):
    """A step failed; the message is for the person running the action."""


# ---------------------------------------------------------------------------
# Generated options
# ---------------------------------------------------------------------------

def generate_options_for_jupyterhub_operation(field=None, **kwargs):
    return {"options": [("install", "Install or upgrade"), ("uninstall", "Uninstall")],
            "initial_value": "install", "sort": False}


# ---------------------------------------------------------------------------
# Cluster
# ---------------------------------------------------------------------------

def _cluster(job, resource, kwargs):
    """(cluster resource, Kube client, per-cluster Environment)."""
    resource = stormforge._resolve_resource(job, resource, kwargs)
    if resource is None:
        raise HubInstallError("No cluster resource was supplied.")
    kube = stormforge.Kube.for_resource(resource)
    if kube.kind != "EKS":
        raise HubInstallError("Manage JupyterHub runs on AWS EKS clusters only.")
    # The per-cluster environment points at the cluster's orchestrator and is not pinned to a namespace
    # (the same rule as SHM-sa5yqm9j cluster_resources_for_group). Filter on the foreign key itself.
    env = (Environment.objects.filter(container_orchestrator=kube.orchestrator)
           .exclude(custom_field_options__field__name=eks_namespace.ENV_NAMESPACE_FIELD)
           .order_by("id").first())
    if env is None:
        raise HubInstallError(
            f"Cluster '{resource.name}' has no CloudBolt environment of its own, so there is nowhere to "
            "record the hub. Build the cluster with the AWS EKS blueprint or add its environment."
        )
    return resource, kube, env


def _set_attrs(resource, **values):
    for name, value in values.items():
        label = name.replace("_", " ").title()
        CustomField.objects.get_or_create(
            name=name, defaults=dict(label=label, type="STR", show_on_servers=False, show_as_attribute=True,
                                     description="Set by the Manage JupyterHub action."))
        resource.set_value_for_custom_field(name, "" if value is None else str(value))


def _ready(node):
    conditions = (node.get("status") or {}).get("conditions") or []
    return any(c.get("type") == "Ready" and c.get("status") == "True" for c in conditions)


def _preflight(kube, progress):
    """Read-only look at the cluster; returns what the install decides from."""
    progress("Reading the cluster: nodes, storage and load balancer controller")
    nodes = [n for n in (kube.get("/api/v1/nodes") or {}).get("items") or []
             if _ready(n) and not (n.get("spec") or {}).get("unschedulable")]
    zones = {}
    for node in nodes:
        # Ordinary user pods have no tolerations, so nodes that repel pods do not count.
        taints = (node.get("spec") or {}).get("taints") or []
        if any(t.get("effect") in ("NoSchedule", "NoExecute") for t in taints):
            continue
        zone = ((node.get("metadata") or {}).get("labels") or {}).get(ZONE_LABEL)
        if zone:
            zones[zone] = zones.get(zone, 0) + 1
    if not zones:
        raise HubInstallError(
            "The cluster has no Ready, schedulable nodes without taints that carry a "
            f"{ZONE_LABEL} label, so notebook servers have nowhere to run. Add a node group first.")
    zone = sorted(zones, key=lambda z: (-zones[z], z))[0]

    gpu_zones = {}
    for node in nodes:
        allocatable = (node.get("status") or {}).get("allocatable") or {}
        try:
            count = int(str(allocatable.get(GPU_RESOURCE, "0")))
        except ValueError:
            count = 0
        if count > 0:
            node_zone = ((node.get("metadata") or {}).get("labels") or {}).get(ZONE_LABEL)
            gpu_zones[node_zone] = gpu_zones.get(node_zone, 0) + count

    # https://kubernetes.io/docs/reference/kubernetes-api/config-and-storage-resources/csi-driver-v1/
    csi = kube.get(f"/apis/storage.k8s.io/v1/csidrivers/{EBS_PROVISIONER}") is not None
    # https://kubernetes.io/docs/reference/kubernetes-api/config-and-storage-resources/storage-class-v1/
    classes = (kube.get("/apis/storage.k8s.io/v1/storageclasses") or {}).get("items") or []
    names = [(c.get("metadata") or {}).get("name") for c in classes]
    default_class = next((((c.get("metadata") or {}).get("name")) for c in classes
                         if ((c.get("metadata") or {}).get("annotations") or {}).get(DEFAULT_CLASS_ANNOTATION) == "true"),
                         None)
    lbc = bool(((kube.get("/apis/apps/v1/deployments",
                          params={"labelSelector": "app.kubernetes.io/name=aws-load-balancer-controller"}) or {})
                .get("items")))
    info = {"zone": zone, "zones": zones, "gpu_zones": gpu_zones, "csi": csi, "classes": names,
            "default_class": default_class, "lbc": lbc, "nodes": len(nodes)}
    summary = (f"Ready nodes: {len(nodes)}; schedulable per zone: {json.dumps(zones, sort_keys=True)}; "
               f"GPUs per zone: {json.dumps(gpu_zones, sort_keys=True) or 'none'}; "
               f"EBS CSI driver: {'present' if csi else 'missing'}; StorageClasses: {', '.join(n for n in names if n) or 'none'} "
               f"(default: {default_class or 'none'}); AWS Load Balancer Controller: {'installed' if lbc else 'not installed'}")
    logger.info(summary)
    progress(summary)
    return info


# ---------------------------------------------------------------------------
# EBS CSI driver add-on with EKS Pod Identity
# ---------------------------------------------------------------------------

def _code(exc):
    return ((getattr(exc, "response", None) or {}).get("Error") or {}).get("Code", "")


def _wait_addon(eks, cluster_name, addon, progress):
    """Wait until the add-on is ACTIVE. Statuses: CREATING, ACTIVE, CREATE_FAILED, DEGRADED, UPDATING, ...
    https://docs.aws.amazon.com/boto3/latest/reference/services/eks/client/describe_addon.html
    """
    deadline = time.time() + ADDON_WAIT_SECONDS
    while True:
        info = eks.describe_addon(clusterName=cluster_name, addonName=addon)["addon"]
        status = info.get("status")
        if status == "ACTIVE":
            return info
        if status in ("CREATE_FAILED", "DEGRADED", "UPDATE_FAILED", "DELETE_FAILED"):
            issues = "; ".join(i.get("message", "") for i in (info.get("health") or {}).get("issues") or [])
            raise HubInstallError(f"The EKS add-on {addon} is {status}. {issues}".strip())
        if time.time() > deadline:
            raise HubInstallError(f"The EKS add-on {addon} is still {status} after {ADDON_WAIT_SECONDS // 60} minutes.")
        progress(f"Waiting for the EKS add-on {addon} ({status})")
        time.sleep(POLL_SECONDS)


def _create_addon(eks, cluster_name, addon, progress, **extra):
    """https://docs.aws.amazon.com/boto3/latest/reference/services/eks/client/create_addon.html"""
    try:
        eks.describe_addon(clusterName=cluster_name, addonName=addon)
        progress(f"The EKS add-on {addon} already exists; waiting for it to be ACTIVE")
    except ClientError as exc:
        if _code(exc) != "ResourceNotFoundException":
            raise
        progress(f"Creating the EKS add-on {addon}")
        for attempt in range(4):
            try:
                eks.create_addon(clusterName=cluster_name, addonName=addon, resolveConflicts="OVERWRITE", **extra)
                break
            except ClientError as exc2:
                # A role created seconds ago may not be visible to EKS yet.
                if _code(exc2) == "InvalidParameterException" and attempt < 3:
                    time.sleep(10)
                    continue
                raise
    _wait_addon(eks, cluster_name, addon, progress)


def _trust_statements(document):
    """A comparable form of a trust policy: (effect, principals, actions) per statement, order ignored."""
    statements = document.get("Statement") or []
    if isinstance(statements, dict):
        statements = [statements]
    result = set()
    for st in statements:
        principal = st.get("Principal") or {}
        services = principal.get("Service") if isinstance(principal, dict) else principal
        services = [services] if isinstance(services, str) else list(services or [])
        actions = st.get("Action") or []
        actions = [actions] if isinstance(actions, str) else list(actions)
        result.add((st.get("Effect"), tuple(sorted(services)), tuple(sorted(actions))))
    return result


def _ensure_csi_role(iam, partition):
    """Create or reuse the role EKS Pod Identity gives the EBS CSI controller; returns its ARN.

    Trust policy: https://docs.aws.amazon.com/eks/latest/userguide/pod-id-role.html
    iam.create_role / attach_role_policy:
    https://docs.aws.amazon.com/boto3/latest/reference/services/iam/client/create_role.html
    https://docs.aws.amazon.com/boto3/latest/reference/services/iam/client/attach_role_policy.html
    """
    trust_doc = {
        "Version": "2012-10-17",
        "Statement": [{
            "Sid": "AllowEksAuthToAssumeRoleForPodIdentity",
            "Effect": "Allow",
            "Principal": {"Service": "pods.eks.amazonaws.com"},
            "Action": ["sts:AssumeRole", "sts:TagSession"],
        }],
    }
    trust = json.dumps(trust_doc)
    try:
        role = iam.get_role(RoleName=CSI_ROLE_NAME)["Role"]
        # Rewrite the trust policy only when it differs, so reusing the role on a
        # later install needs no iam:UpdateAssumeRolePolicy. boto3 returns
        # AssumeRolePolicyDocument already decoded to a dict.
        # https://docs.aws.amazon.com/boto3/latest/reference/services/iam/client/get_role.html
        current = role.get("AssumeRolePolicyDocument") or {}
        if isinstance(current, str):
            current = json.loads(urllib.parse.unquote(current))
        if _trust_statements(current) != _trust_statements(trust_doc):
            iam.update_assume_role_policy(RoleName=CSI_ROLE_NAME, PolicyDocument=trust)
    except ClientError as exc:
        if _code(exc) != "NoSuchEntity":
            raise
        role = iam.create_role(
            RoleName=CSI_ROLE_NAME, AssumeRolePolicyDocument=trust,
            Description="Lets the Amazon EBS CSI driver of an EKS cluster manage EBS volumes (created by CloudBolt).",
            Tags=[{"Key": "cloudbolt.io/managed-by", "Value": "CloudBolt"}])["Role"]
    iam.attach_role_policy(RoleName=CSI_ROLE_NAME, PolicyArn=f"arn:{partition}:{CSI_POLICY_PATH}")
    return role["Arn"]


def _ensure_ebs_csi(resource, progress):
    try:
        rh, region = eks_namespace.cluster_aws(resource)
        eks = rh.get_boto3_client(region, "eks")
        iam = rh.get_boto3_client(region, "iam")
    except Exception as exc:  # noqa: BLE001
        raise HubInstallError(f"Could not get AWS access for the cluster: {exc}")
    cluster_name = eks_namespace.eks_cluster_name(resource)
    arn = str(resource.get_cf_values_as_dict().get("arn") or "")
    partition = arn.split(":")[1] if arn.startswith("arn:") and len(arn.split(":")) > 1 else "aws"
    try:
        # Pod Identity needs its agent on the nodes. https://docs.aws.amazon.com/eks/latest/userguide/pod-id-agent-setup.html
        _create_addon(eks, cluster_name, POD_IDENTITY_ADDON, progress)
        progress(f"Creating or reusing IAM role {CSI_ROLE_NAME}")
        role_arn = _ensure_csi_role(iam, partition)
        _create_addon(eks, cluster_name, CSI_ADDON, progress, podIdentityAssociations=[
            {"serviceAccount": CSI_SERVICE_ACCOUNT, "roleArn": role_arn}])
    except ClientError as exc:
        raise HubInstallError(
            f"AWS refused the EBS CSI driver setup ({_code(exc)}): {exc}. The AWS handler needs "
            "iam:GetRole, iam:CreateRole, iam:UpdateAssumeRolePolicy, iam:AttachRolePolicy, iam:PassRole, "
            "eks:DescribeAddon, eks:CreateAddon and eks:CreatePodIdentityAssociation.")


def _ensure_storage_class(kube, info, progress):
    if STORAGE_CLASS in info["classes"]:
        return
    make_default = info["default_class"] is None
    progress(f"Creating StorageClass {STORAGE_CLASS}" + (" as the default" if make_default else ""))
    body = {
        "apiVersion": "storage.k8s.io/v1", "kind": "StorageClass",
        "metadata": {"name": STORAGE_CLASS, "labels": dict(stormforge.MANAGED_LABELS)},
        "provisioner": EBS_PROVISIONER,
        "parameters": {"type": "gp3"},
        "volumeBindingMode": "WaitForFirstConsumer",
        "reclaimPolicy": "Delete",
        "allowVolumeExpansion": True,
    }
    if make_default:
        body["metadata"]["annotations"] = {DEFAULT_CLASS_ANNOTATION: "true"}
    kube.request("POST", "/apis/storage.k8s.io/v1/storageclasses", body=body)


# ---------------------------------------------------------------------------
# Chart values
# ---------------------------------------------------------------------------

def _lb_annotations(lbc, subnets, tls):
    """Annotations that make proxy-public an internal Network Load Balancer in the cluster's subnets.

    Without the AWS Load Balancer Controller the cluster's legacy service controller builds the load
    balancer. https://cloud-provider-aws.sigs.k8s.io/service_controller/ lists aws-load-balancer-type
    (nlb), aws-load-balancer-internal and aws-load-balancer-subnets. A Network Load Balancer has no
    idle-timeout annotation there (its TCP idle timeout is fixed), so JupyterLab's own websocket
    keep-alive pings keep connections open; a Classic Load Balancer would need
    aws-load-balancer-connection-idle-timeout.

    With the controller the Service is handed to it with aws-load-balancer-type external; the scheme,
    subnets and TCP listener idle timeout (seconds) annotations are from
    https://kubernetes-sigs.github.io/aws-load-balancer-controller/latest/guide/service/annotations/
    """
    prefix = "service.beta.kubernetes.io/"
    ports = ("80", "443") if tls else ("80",)
    if lbc:
        annotations = {
            prefix + "aws-load-balancer-type": "external",
            prefix + "aws-load-balancer-nlb-target-type": "instance",
            prefix + "aws-load-balancer-scheme": "internal",
        }
        for port in ports:
            annotations[prefix + f"aws-load-balancer-listener-attributes.TCP-{port}"] = "tcp.idle_timeout.seconds=400"
    else:
        annotations = {
            prefix + "aws-load-balancer-type": "nlb",
            prefix + "aws-load-balancer-internal": "true",
        }
    if subnets:
        annotations[prefix + "aws-load-balancer-subnets"] = ",".join(subnets)
    return annotations


def _values(info, sizes, subnets, tls_secret):
    """z2jh values. Reference: https://z2jh.jupyter.org/en/stable/resources/reference.html
    Sharing roles: https://jupyterhub.readthedocs.io/en/5.5.5/reference/sharing.html
    """
    proxy = {"service": {"type": "LoadBalancer", "annotations": _lb_annotations(info["lbc"], subnets, bool(tls_secret))}}
    if tls_secret:
        # A kubernetes.io/tls Secret in this namespace; the proxy then serves HTTPS itself.
        # https://z2jh.jupyter.org/en/stable/administrator/security.html
        proxy["https"] = {"enabled": True, "type": "secret", "secret": {"name": tls_secret}}
    else:
        proxy["https"] = {"enabled": False}
    return {
        "hub": {
            "allowNamedServers": True,
            "namedServerLimitPerUser": 10,
            "config": {
                "JupyterHub": {"authenticator_class": "native"},
                "Authenticator": {"allow_all": False, "allow_existing_users": True},
                "NativeAuthenticator": {"open_signup": False, "minimum_password_length": 12},
            },
            # No api_token: the chart generates one into Secret hub.
            "services": {SERVICE_ACCOUNT_NAME: {}},
            "loadRoles": {
                SERVICE_ACCOUNT_NAME: {
                    "description": "CloudBolt creates users, starts, stops and removes named servers, and manages shares",
                    "scopes": ["admin:users", "servers", "shares"],
                    "services": [SERVICE_ACCOUNT_NAME],
                },
                "user": {"scopes": ["self", "shares!user", "read:users:name", "read:groups:name"]},
            },
            "db": {"pvc": {"storageClassName": STORAGE_CLASS}},
        },
        "singleuser": {
            "defaultUrl": "/lab",
            "storage": {"type": "dynamic", "capacity": "10Gi", "dynamic": {"storageClass": STORAGE_CLASS}},
            # EBS volumes belong to one zone, so user pods stay in the zone with the most nodes.
            "nodeSelector": {ZONE_LABEL: info["zone"]},
            "profileList": jw.profile_list(sizes),
        },
        "cull": {"enabled": True, "timeout": 3600, "every": 600, "users": False, "removeNamedServers": False},
        "proxy": proxy,
    }


# ---------------------------------------------------------------------------
# Hub registration
# ---------------------------------------------------------------------------

def _wait_for_load_balancer(kube, progress):
    deadline = time.time() + LB_WAIT_SECONDS
    while True:
        service = kube.get(f"/api/v1/namespaces/{NAMESPACE}/services/{SERVICE_NAME}") or {}
        ingress = ((service.get("status") or {}).get("loadBalancer") or {}).get("ingress") or []
        host = next((i.get("hostname") or i.get("ip") for i in ingress if i.get("hostname") or i.get("ip")), None)
        if host:
            return host
        if time.time() > deadline:
            raise HubInstallError(
                f"Service {SERVICE_NAME} has no load balancer address after {LB_WAIT_SECONDS // 60} minutes. "
                f"Check its events in namespace {NAMESPACE}: the subnets or IAM permissions of the cluster "
                "may not allow a load balancer.")
        progress("Waiting for the load balancer address")
        time.sleep(POLL_SECONDS)


def _read_token(kube):
    secret = kube.get(f"/api/v1/namespaces/{NAMESPACE}/secrets/{TOKEN_SECRET}")
    token = stormforge._secret_value(secret, TOKEN_KEY)
    if not token:
        raise HubInstallError(f"Secret {TOKEN_SECRET} has no {TOKEN_KEY}. The chart did not generate the service token.")
    return token


def _save_connection(cluster, url, token):
    name = (CONNECTION_PREFIX + cluster.name)[:50]
    ci = ConnectionInfo.objects.filter(name=name).first()
    if ci is None:
        ci = ConnectionInfo(name=name)
    ci.ip = url
    ci.protocol = url.split("://", 1)[0]
    ci.port = None
    ci.username = SERVICE_ACCOUNT_NAME
    ci.password = token
    ci.description = "JupyterHub service token, set by the Manage JupyterHub action."
    ci.save()
    ci.labels.add(jw.CONNECTION_LABEL)
    return ci


def _verify(url, token, progress):
    deadline = time.time() + VERIFY_WAIT_SECONDS
    last = ""
    while True:
        try:
            return jw.HubClient(url, token).version()
        except Exception as exc:  # noqa: BLE001 - DNS for a new load balancer takes a few minutes
            last = str(exc)
        if time.time() > deadline:
            raise HubInstallError(
                f"CloudBolt could not reach the hub at {url} within {VERIFY_WAIT_SECONDS // 60} minutes ({last}). "
                "The load balancer is internal: CloudBolt must have a network route to the cluster's subnets.")
        progress(f"Waiting for the hub to answer at {url}")
        time.sleep(POLL_SECONDS)


def _helm_image(resource):
    return stormforge._environment_setting(resource, stormforge.ENV_HELM_IMAGE) or stormforge.DEFAULT_HELM_IMAGE


# ---------------------------------------------------------------------------
# Operations
# ---------------------------------------------------------------------------

def install(resource, kube, env, tls_secret, progress=set_progress):
    progress("Step 1 of 9: resolved the cluster and its environment")
    jw.ensure_custom_fields()
    progress("Step 2 of 9: preflight")
    info = _preflight(kube, progress)

    progress("Step 3 of 9: EBS CSI driver")
    if info["csi"]:
        progress("The EBS CSI driver is already installed")
    else:
        _ensure_ebs_csi(resource, progress)

    progress("Step 4 of 9: StorageClass")
    _ensure_storage_class(kube, info, progress)

    progress("Step 5 of 9: chart values")
    sizes = list(jw.DEFAULT_SIZES)
    if info["zone"] in info["gpu_zones"]:
        sizes.append("gpu")
    elif info["gpu_zones"]:
        progress("GPU nodes exist only outside the zone that holds the notebook volumes; the GPU size is not offered")
    subnets = eks_nodegroups.cluster_subnets(resource)
    values = _values(info, sizes, subnets, tls_secret)

    if tls_secret and kube.get(f"/api/v1/namespaces/{NAMESPACE}/secrets/{tls_secret}") is None:
        # The Secret must exist before the proxy starts, but the namespace is created by Helm. Make it first.
        stormforge._ensure_namespace(kube, NAMESPACE)
        raise HubInstallError(
            f"Secret '{tls_secret}' does not exist in namespace {NAMESPACE}. Create a kubernetes.io/tls Secret with "
            f"that name in {NAMESPACE} (the namespace now exists), then run Install or upgrade again.")

    progress("Step 6 of 9: running Helm (this takes several minutes)")
    ok, output = stormforge.run_helm(
        kube, values, CHART_VERSION, _helm_image(resource), [], progress, chart_args=CHART_ARGS,
        release=RELEASE, namespace=NAMESPACE, installer=INSTALLER, create_namespace=True,
        label="JupyterHub")
    if output:
        logger.info("Helm output:\n%s", output)
    if not ok:
        raise HubInstallError(f"Helm could not install JupyterHub: {output}")
    host = _wait_for_load_balancer(kube, progress)
    url = ("https://" if tls_secret else "http://") + host

    progress("Step 7 of 9: saving the hub's service token in a connection info")
    token = _read_token(kube)
    ci = _save_connection(resource, url, token)

    progress("Step 8 of 9: setting the environment parameters")
    env.set_cfv(jw.ENV_CONNECTION_FIELD, ci.global_id)
    env.set_cfv(jw.ENV_SIZES_FIELD, ",".join(sizes))
    env.set_cfv(jw.ENV_NAMESPACE_FIELD, NAMESPACE)

    progress("Step 9 of 9: checking that CloudBolt can reach the hub")
    version = _verify(url, token, progress)
    _set_attrs(resource, **{FIELD_URL: url, FIELD_VERSION: version})
    return ("SUCCESS",
            f"JupyterHub {version} is running at {url}. Sizes: {', '.join(sizes)}. Users the Notebook Workspace "
            f"blueprint creates choose a password once at {url}/hub/signup. Connection info: {ci.name}.", "")


def _active_workspaces(env):
    names = []
    for res in Resource.objects.filter(resource_type__name=jw.RESOURCE_TYPE, lifecycle="ACTIVE"):
        if str(res.get_cf_values_as_dict().get(jw.F_ENV) or "").strip() == str(env.id):
            names.append(res.name)
    return sorted(names)


def uninstall(resource, kube, env, progress=set_progress):
    workspaces = _active_workspaces(env)
    if workspaces:
        raise HubInstallError(f"Retire these {len(workspaces)} workspaces first: {', '.join(workspaces)}")
    if kube.get(f"/api/v1/namespaces/{NAMESPACE}") is not None:
        progress("Running Helm uninstall")
        ok, output = stormforge.run_helm(
            kube, {}, CHART_VERSION, _helm_image(resource), [], progress, release=RELEASE, namespace=NAMESPACE,
            installer=INSTALLER, uninstall=True)
        if not ok and "not found" not in (output or "").lower():
            raise HubInstallError(f"Helm could not uninstall JupyterHub: {output}")
        progress("Deleting the remaining pods and volume claims")
        kube.delete(f"/api/v1/namespaces/{NAMESPACE}/pods")
        for pvc in (kube.get(f"/api/v1/namespaces/{NAMESPACE}/persistentvolumeclaims") or {}).get("items") or []:
            kube.delete(f"/api/v1/namespaces/{NAMESPACE}/persistentvolumeclaims/{pvc['metadata']['name']}")
        kube.delete(f"/api/v1/namespaces/{NAMESPACE}")
        deadline = time.time() + NAMESPACE_WAIT_SECONDS
        while kube.get(f"/api/v1/namespaces/{NAMESPACE}") is not None:
            if time.time() > deadline:
                raise HubInstallError(f"Namespace {NAMESPACE} is still terminating after {NAMESPACE_WAIT_SECONDS // 60} minutes.")
            progress(f"Waiting for namespace {NAMESPACE} to be deleted")
            time.sleep(POLL_SECONDS)
    # With the namespace gone, the Service is gone and AWS removes its load balancer.
    if kube.get(f"/api/v1/namespaces/{NAMESPACE}/services/{SERVICE_NAME}") is not None:
        raise HubInstallError(f"Service {SERVICE_NAME} still exists, so its load balancer is still there.")

    progress("Removing the environment parameters and the connection info")
    ref = env.get_cfv(jw.ENV_CONNECTION_FIELD)
    for field in (jw.ENV_CONNECTION_FIELD, jw.ENV_SIZES_FIELD, jw.ENV_NAMESPACE_FIELD):
        env.clear_cfv(field)
    if ref:
        ci = ConnectionInfo.objects.filter(labels__name=jw.CONNECTION_LABEL, global_id=str(ref)).first()
        if ci is not None:
            ci.delete()
    _set_attrs(resource, **{FIELD_URL: "", FIELD_VERSION: ""})
    return ("SUCCESS",
            "JupyterHub is uninstalled: the release, its volumes, the namespace and the load balancer are removed. "
            "The EBS CSI driver add-on and the gp3 StorageClass are left in place.", "")


def run(job, resource=None, **kwargs):
    operation = "{{ jupyterhub_operation }}".strip().lower()
    tls_secret = "{{ jupyterhub_tls_secret_name }}".strip()
    try:
        resource, kube, env = _cluster(job, resource, kwargs)
        if operation == "uninstall":
            return uninstall(resource, kube, env)
        if operation != "install":
            raise HubInstallError("Choose Install or upgrade, or Uninstall.")
        return install(resource, kube, env, tls_secret)
    except (HubInstallError, stormforge.StormForgeError, jw.HubError) as exc:
        return "FAILURE", "", str(exc)
    except Exception as exc:  # noqa: BLE001
        logger.exception("Manage JupyterHub failed")
        return "FAILURE", "", f"Manage JupyterHub failed: {exc}"
