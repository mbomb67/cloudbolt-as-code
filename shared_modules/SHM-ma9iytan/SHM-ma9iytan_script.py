"""
EKS managed add-ons, load balancer Service and EBS volume cleanup for the clusters the AWS EKS
blueprint (BP-r5apcf7e) builds or discovers.

Shared by the blueprint's Install Cluster Add-ons build item, the Install AWS
EKS Cluster Add-ons action, the Manage JupyterHub action and the Delete Cluster
teardown item.

  DEFAULT_ADDONS
      The add-ons every cluster gets: vpc-cni, coredns, kube-proxy,
      eks-pod-identity-agent, aws-ebs-csi-driver, metrics-server and
      eks-node-monitoring-agent.
  install_default_addons(resource, adopt_networking=True, progress=None)
      Installs each default add-on that is not yet an EKS managed add-on, at
      the newest version AWS lists for the cluster's Kubernetes version, then
      makes sure the gp3 StorageClass exists. One failing add-on does not stop
      the others. Returns (installed, failed): installed is a list of readable
      strings ("coredns v1.11.4-eksbuild.2"), failed maps an add-on name to
      the reason.
  ensure_ebs_csi(resource, progress=None)
      Pod Identity agent, the EBS CSI role and the aws-ebs-csi-driver add-on
      only. Raises AddonError. Used by Manage JupyterHub.
  ensure_storage_class(kube, progress=None)
      Creates the gp3 StorageClass (default only when the cluster has none).
  run_install_step(job, resource, kwargs, adopt_networking=True)
      The build item and the action: runs install_default_addons and returns
      (status, output, errors); SUCCESS, or WARNING when any add-on failed.
      Never returns FAILURE and never raises.
  addon_overview(resource)
      One dict per add-on (name, state, version, status) for a UI. Never raises.
  delete_load_balancer_services(resource, progress=None)
      Deletes the cluster's type LoadBalancer Services and waits until their
      load balancers are gone; returns (deleted, failed) with namespace/name.
  cluster_ebs_volumes(resource)
      (deletable, kept): the EBS volumes behind the cluster's PersistentVolumes,
      split into those Kubernetes itself would delete and those it keeps.
  delete_ebs_volumes(resource, volumes, progress=None)
      Deletes volumes through EC2; returns (deleted, failed).

Import from plugins as::

    from shared_modules import eks_addons
"""

import json
import re
import time
import urllib.parse

from botocore.exceptions import ClientError

from common.methods import set_progress
from utilities.logger import ThreadLogger

logger = ThreadLogger(__name__)

DEFAULT_ADDONS = [
    "vpc-cni",
    "coredns",
    "kube-proxy",
    "eks-pod-identity-agent",
    "aws-ebs-csi-driver",
    "metrics-server",
    "eks-node-monitoring-agent",
]

# These three exist on every cluster as self-managed copies; creating the
# add-on of the same name adopts them.
# https://docs.aws.amazon.com/eks/latest/userguide/managing-vpc-cni.html
NETWORKING_ADDONS = ("vpc-cni", "coredns", "kube-proxy")

# Where the self-managed copy of a networking component runs, for the version
# shown by addon_overview: (API collection, object name, container name).
SELF_MANAGED_WORKLOADS = {
    "vpc-cni": ("/apis/apps/v1/namespaces/kube-system/daemonsets", "aws-node", "aws-node"),
    "coredns": ("/apis/apps/v1/namespaces/kube-system/deployments", "coredns", "coredns"),
    "kube-proxy": ("/apis/apps/v1/namespaces/kube-system/daemonsets", "kube-proxy", "kube-proxy"),
}

POD_IDENTITY_ADDON = "eks-pod-identity-agent"
CSI_ADDON = "aws-ebs-csi-driver"
CSI_ROLE_NAME = "CloudBoltEbsCsiDriverRole"
CSI_SERVICE_ACCOUNT = "ebs-csi-controller-sa"
# https://docs.aws.amazon.com/eks/latest/userguide/ebs-csi.html (policy
# AmazonEBSCSIDriverPolicyV2); the policy page lists this ARN:
# https://docs.aws.amazon.com/aws-managed-policy/latest/reference/AmazonEBSCSIDriverPolicyV2.html
CSI_POLICY_PATH = "iam::aws:policy/AmazonEBSCSIDriverPolicyV2"

STORAGE_CLASS = "gp3"
EBS_PROVISIONER = "ebs.csi.aws.com"
IN_TREE_PROVISIONER = "kubernetes.io/aws-ebs"
DEFAULT_CLASS_ANNOTATION = "storageclass.kubernetes.io/is-default-class"  # https://kubernetes.io/docs/tasks/administer-cluster/change-default-storage-class/
# Tags that show who created an EBS volume. The EBS CSI driver tags every volume with CSIVolumeName (the name of the
# CSI volume it was asked to create, which the external provisioner sets to the PV name) and ebs.csi.aws.com/cluster:
# https://github.com/kubernetes-sigs/aws-ebs-csi-driver/blob/master/docs/tagging.md
# The in-tree provisioner, and the CSI provisioner with extra create metadata, tag kubernetes.io/created-for/pv/name.
# Tags are returned by DescribeVolumes (Volume.tagSet):
# https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_DescribeVolumes.html
TAG_CSI_VOLUME_NAME = "CSIVolumeName"
TAG_CREATED_FOR_PV = "kubernetes.io/created-for/pv/name"
PROVISIONED_BY_ANNOTATION = "pv.kubernetes.io/provisioned-by"  # https://kubernetes.io/docs/reference/labels-annotations-taints/#pv-kubernetes-io-provisioned-by

ADDON_WAIT_SECONDS = 1200  # one deadline for the whole install
POLL_SECONDS = 10
VOLUME_DELETE_SECONDS = 300  # one deadline for every volume
VOLUME_POLL_SECONDS = 15


class AddonError(Exception):
    """A step failed; the message is for the person reading the job."""


def _say(progress, message):
    (progress or set_progress)(message)


def _code(exc):
    return ((getattr(exc, "response", None) or {}).get("Error") or {}).get("Code", "")


def version_key(version):
    """Sortable form of an add-on version such as v1.19.0-eksbuild.1."""
    return tuple(int(part) for part in re.findall(r"\d+", str(version or "")))


# ---------------------------------------------------------------------------
# AWS access
# ---------------------------------------------------------------------------

def _aws(resource, services):
    """(clients by service name, partition) for the cluster's account and region."""
    from shared_modules import eks_namespace

    rh, region = eks_namespace.cluster_aws(resource)
    clients = {name: rh.get_boto3_client(region, name) for name in services}
    arn = str(resource.get_cf_values_as_dict().get("arn") or "")
    parts = arn.split(":")
    partition = parts[1] if arn.startswith("arn:") and len(parts) > 1 else "aws"
    return clients, partition


def _cluster_name(resource):
    from shared_modules import eks_namespace

    return eks_namespace.eks_cluster_name(resource)


def _kube(resource):
    from shared_modules import stormforge

    return stormforge.Kube.for_resource(resource)


# ---------------------------------------------------------------------------
# Add-on versions and creation
# ---------------------------------------------------------------------------

def list_addons(eks, cluster_name):
    """Names of the managed add-ons on the cluster; the API pages with nextToken.
    https://docs.aws.amazon.com/eks/latest/APIReference/API_ListAddons.html
    """
    names, token = [], None
    while True:
        params = {"clusterName": cluster_name}
        if token:
            params["nextToken"] = token
        page = eks.list_addons(**params)
        names.extend(page.get("addons", []))
        token = page.get("nextToken")
        if not token:
            return sorted(names)


def latest_version(eks, addon, kubernetes_version):
    """Newest add-on version AWS lists for the Kubernetes version, or None when none is listed.

    The versions come back in no documented order, so they are compared by the
    numbers in them (v1.19.0-eksbuild.1 beats v1.9.0-eksbuild.3).
    https://docs.aws.amazon.com/eks/latest/APIReference/API_DescribeAddonVersions.html
    """
    versions, token = [], None
    while True:
        params = {"addonName": addon, "kubernetesVersion": kubernetes_version}
        if token:
            params["nextToken"] = token
        page = eks.describe_addon_versions(**params)
        for entry in page.get("addons", []):
            for info in entry.get("addonVersions", []):
                compat = info.get("compatibilities") or []
                if compat and not any(c.get("clusterVersion") == kubernetes_version for c in compat):
                    continue
                if info.get("addonVersion"):
                    versions.append(info["addonVersion"])
        token = page.get("nextToken")
        if not token:
            break
    return max(versions, key=version_key) if versions else None


def _wait_addons(eks, cluster_name, addons, progress, deadline):
    """Poll the add-ons together until each is ACTIVE or the shared deadline passes.

    Returns ({name: addon description} for ACTIVE ones, {name: reason} for the rest). Only CREATE_FAILED ends a
    wait early: DEGRADED can clear once nodes come up. At the deadline whatever is not ACTIVE fails with its status
    and the health issues AWS reports.
    https://docs.aws.amazon.com/eks/latest/APIReference/API_DescribeAddon.html
    """
    active, failed = {}, {}
    waiting = list(addons)
    last = {}
    while waiting:
        for addon in list(waiting):
            try:
                info = eks.describe_addon(clusterName=cluster_name, addonName=addon)["addon"]
            except Exception as exc:  # noqa: BLE001
                failed[addon] = _readable(exc)
                waiting.remove(addon)
                continue
            status = info.get("status")
            last[addon] = info
            if status == "ACTIVE":
                active[addon] = info
                waiting.remove(addon)
            elif status == "CREATE_FAILED":
                failed[addon] = f"The EKS add-on {addon} is {status}. {_issues(info)}".strip()
                waiting.remove(addon)
        if not waiting:
            break
        if time.time() > deadline:
            for addon in waiting:
                info = last.get(addon) or {}
                failed[addon] = (f"The EKS add-on {addon} is {info.get('status') or 'unknown'} and not ACTIVE at the "
                                 f"deadline. {_issues(info)}").strip()
            break
        _say(progress, "Waiting for the EKS add-ons " + ", ".join(
            f"{a} ({(last.get(a) or {}).get('status', '?')})" for a in waiting))
        time.sleep(POLL_SECONDS)
    return active, failed


def _issues(info):
    text = "; ".join(i.get("message", "") for i in (info.get("health") or {}).get("issues") or [])
    return f"Health issues: {text}" if text else ""


def _denied(exc):
    code = _code(exc)
    return code.startswith("AccessDenied") or code.startswith("UnauthorizedOperation")


def _pick_version(eks, addon, kubernetes_version, progress, state):
    """Newest compatible version, or None to let AWS use its default (also when the lookup is not permitted)."""
    if kubernetes_version:
        try:
            return latest_version(eks, addon, kubernetes_version)
        except ClientError as exc:
            if not _denied(exc):
                raise
    if not state.get("noted"):
        state["noted"] = True
        _say(progress, "The AWS handler may not call eks:DescribeCluster or eks:DescribeAddonVersions, so the "
                       "default add-on versions are used.")
    return None


def _start_addon(eks, cluster_name, addon, kubernetes_version, progress, state, overwrite=False, **extra):
    """Create the add-on unless it already exists. Returns (existing add-on description or None).

    resolveConflicts OVERWRITE changes a self-managed copy's field values to
    the EKS add-on defaults (adoption); NONE leaves them and the create may
    fail on a conflict; with no self-managed copy the add-on is installed with
    default values whichever is sent.
    https://docs.aws.amazon.com/eks/latest/APIReference/API_CreateAddon.html
    """
    try:
        return eks.describe_addon(clusterName=cluster_name, addonName=addon)["addon"]
    except ClientError as exc:
        if _code(exc) != "ResourceNotFoundException":
            raise
    version = _pick_version(eks, addon, kubernetes_version, progress, state)
    params = dict(clusterName=cluster_name, addonName=addon,
                  resolveConflicts="OVERWRITE" if overwrite else "NONE", **extra)
    if version:
        params["addonVersion"] = version
    _say(progress, f"Creating the EKS add-on {addon}" + (f" {version}" if version else ""))
    for attempt in range(4):
        try:
            eks.create_addon(**params)
            break
        except ClientError as exc:
            # A role created seconds ago may not be visible to EKS yet.
            if _code(exc) == "InvalidParameterException" and extra and attempt < 3:
                time.sleep(10)
                continue
            raise
    return None


# ---------------------------------------------------------------------------
# EBS CSI role
# ---------------------------------------------------------------------------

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
        try:
            role = iam.create_role(
                RoleName=CSI_ROLE_NAME, AssumeRolePolicyDocument=trust,
                Description="Lets the Amazon EBS CSI driver of an EKS cluster manage EBS volumes (created by CloudBolt).",
                Tags=[{"Key": "cloudbolt.io/managed-by", "Value": "CloudBolt"}])["Role"]
        except ClientError as exc2:
            # Another build created it a moment ago: use that role (EntityAlreadyExists).
            # https://docs.aws.amazon.com/IAM/latest/APIReference/API_CreateRole.html
            if _code(exc2) != "EntityAlreadyExists":
                raise
            role = iam.get_role(RoleName=CSI_ROLE_NAME)["Role"]
    iam.attach_role_policy(RoleName=CSI_ROLE_NAME, PolicyArn=f"arn:{partition}:{CSI_POLICY_PATH}")
    return role["Arn"]


PERMISSIONS = ("iam:GetRole, iam:CreateRole, iam:TagRole, iam:AttachRolePolicy, iam:PassRole (and "
               "iam:UpdateAssumeRolePolicy when the trust policy of " + CSI_ROLE_NAME + " differs), eks:DescribeCluster, "
               "eks:DescribeAddonVersions, eks:ListAddons, eks:DescribeAddon, eks:CreateAddon and "
               "eks:CreatePodIdentityAssociation")


def _csi_permissions_hint(exc):
    return f"AWS refused the EBS CSI driver setup ({_code(exc)}): {exc}. The AWS handler needs {PERMISSIONS}."


def ensure_ebs_csi(resource, progress=None):
    """Install the Pod Identity agent and the EBS CSI driver add-on with its role; wait until both are ACTIVE.

    Pod Identity needs its agent on the nodes.
    https://docs.aws.amazon.com/eks/latest/userguide/pod-id-agent-setup.html
    """
    try:
        clients, partition = _aws(resource, ("eks", "iam"))
    except Exception as exc:  # noqa: BLE001
        raise AddonError(f"Could not get AWS access for the cluster: {exc}")
    eks, iam = clients["eks"], clients["iam"]
    name = _cluster_name(resource)
    deadline = time.time() + ADDON_WAIT_SECONDS
    state = {}
    try:
        k8s_version = _cluster_version(eks, name)
        _start_addon(eks, name, POD_IDENTITY_ADDON, k8s_version, progress, state)
        _, failed = _wait_addons(eks, name, [POD_IDENTITY_ADDON], progress, deadline)
        if failed:
            raise AddonError(failed[POD_IDENTITY_ADDON])
        _say(progress, f"Creating or reusing IAM role {CSI_ROLE_NAME}")
        role_arn = _ensure_csi_role(iam, partition)
        _start_addon(eks, name, CSI_ADDON, k8s_version, progress, state, podIdentityAssociations=[
            {"serviceAccount": CSI_SERVICE_ACCOUNT, "roleArn": role_arn}])
        _, failed = _wait_addons(eks, name, [CSI_ADDON], progress, deadline)
        if failed:
            raise AddonError(failed[CSI_ADDON])
    except ClientError as exc:
        raise AddonError(_csi_permissions_hint(exc))


def _cluster_version(eks, name):
    """The cluster's Kubernetes version, or None when DescribeCluster is not permitted.
    https://docs.aws.amazon.com/eks/latest/APIReference/API_DescribeCluster.html
    """
    try:
        return eks.describe_cluster(name=name)["cluster"]["version"]
    except ClientError as exc:
        if _denied(exc):
            return None
        raise


def ensure_storage_class(kube, progress=None):
    """Create the gp3 StorageClass when missing; it becomes the default only when the cluster has none."""
    # https://kubernetes.io/docs/reference/kubernetes-api/config-and-storage-resources/storage-class-v1/
    classes = (kube.get("/apis/storage.k8s.io/v1/storageclasses") or {}).get("items") or []
    names = [(c.get("metadata") or {}).get("name") for c in classes]
    if STORAGE_CLASS in names:
        return
    has_default = any(((c.get("metadata") or {}).get("annotations") or {}).get(DEFAULT_CLASS_ANNOTATION) == "true"
                      for c in classes)
    make_default = not has_default
    _say(progress, f"Creating StorageClass {STORAGE_CLASS}" + (" as the default" if make_default else ""))
    from shared_modules import stormforge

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
# Default add-ons
# ---------------------------------------------------------------------------

def _readable(error):
    if isinstance(error, ClientError):
        return f"{_code(error)}: {error}"
    return str(error) or error.__class__.__name__


def install_default_addons(resource, adopt_networking=True, progress=None):
    """Install DEFAULT_ADDONS; returns (installed, failed).

    Already-managed add-ons are left alone (no upgrade). With adopt_networking
    false, vpc-cni, coredns and kube-proxy that are still self-managed are left
    as they are, because adopting them resets their settings to the EKS
    defaults. Each add-on is its own try block: one failing does not stop the
    others. All waits share one 20 minute deadline.
    """
    installed, failed = [], {}
    deadline = time.time() + ADDON_WAIT_SECONDS
    state = {}
    try:
        clients, partition = _aws(resource, ("eks", "iam"))
        eks, iam = clients["eks"], clients["iam"]
        name = _cluster_name(resource)
        k8s_version = _cluster_version(eks, name)
        existing = set(list_addons(eks, name))
    except Exception as exc:  # noqa: BLE001
        logger.exception("Could not start the add-on install")
        reason = f"could not read the cluster from AWS ({_readable(exc)})"
        return [], {addon: reason for addon in DEFAULT_ADDONS}

    pending = []  # created now, or existing but not ACTIVE yet

    def create(addon, **extra):
        try:
            info = _start_addon(eks, name, addon, k8s_version, progress, state,
                                overwrite=addon in NETWORKING_ADDONS, **extra)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Creating add-on %s failed", addon)
            failed[addon] = _readable(exc)
            return
        if info is None:
            pending.append(addon)
            return
        status = info.get("status")
        if status == "ACTIVE":
            installed.append(" ".join(p for p in (addon, info.get("addonVersion"), "(already managed)") if p))
        elif status == "CREATE_FAILED":
            failed[addon] = (f"already exists in status {status}. {_issues(info)} Fix or delete it in AWS, then run "
                             "the action again.").replace("  ", " ")
        else:
            pending.append(addon)

    def settle(addons):
        active, bad = _wait_addons(eks, name, addons, progress, deadline)
        for addon in addons:
            if addon in active:
                installed.append(" ".join(p for p in (addon, active[addon].get("addonVersion")) if p))
        failed.update(bad)

    for addon in DEFAULT_ADDONS:
        if addon in NETWORKING_ADDONS and addon not in existing and not adopt_networking:
            installed.append(f"{addon} (self-managed, left as it is)")
            continue
        if addon == CSI_ADDON:
            continue  # after the agent, below
        create(addon)

    # The EBS CSI driver gets its role through Pod Identity, which needs the agent running first.
    if POD_IDENTITY_ADDON in pending:
        pending.remove(POD_IDENTITY_ADDON)
        settle([POD_IDENTITY_ADDON])
    if POD_IDENTITY_ADDON in failed:
        failed[CSI_ADDON] = "not installed because the eks-pod-identity-agent add-on failed"
    else:
        try:
            _say(progress, f"Creating or reusing IAM role {CSI_ROLE_NAME}")
            role_arn = _ensure_csi_role(iam, partition)
            create(CSI_ADDON, podIdentityAssociations=[
                {"serviceAccount": CSI_SERVICE_ACCOUNT, "roleArn": role_arn}])
        except Exception as exc:  # noqa: BLE001
            logger.exception("EBS CSI role setup failed")
            failed[CSI_ADDON] = ("IAM role setup failed: " + (_csi_permissions_hint(exc)
                                 if isinstance(exc, ClientError) else _readable(exc)))

    settle(list(pending))

    if CSI_ADDON not in failed:
        try:
            ensure_storage_class(_kube(resource), progress)
        except Exception as exc:  # noqa: BLE001
            logger.exception("StorageClass %s failed", STORAGE_CLASS)
            failed["StorageClass " + STORAGE_CLASS] = _readable(exc)
    return installed, failed


RETRY_HINT = "Run Install AWS EKS Cluster Add-ons on the cluster to try again."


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


def run_install_step(job, resource, kwargs, adopt_networking=True):
    """The build item and the action: returns (status, output, errors).

    SUCCESS when every default add-on is in place, WARNING when any failed.
    Never FAILURE and never raises: the cluster itself is built, and a FAILURE
    from a build item fails the whole order.
    """
    try:
        resource = _resolve_resource(job, resource, kwargs or {})
        if resource is None:
            return "WARNING", "", f"The add-ons were not installed: no cluster resource was supplied. {RETRY_HINT}"
        installed, failed = install_default_addons(resource, adopt_networking=adopt_networking)
    except Exception as exc:  # noqa: BLE001
        logger.exception("Add-on install failed")
        return "WARNING", "", f"The add-ons were not installed: {_readable(exc)}. {RETRY_HINT}"
    output = ("In place: " + ", ".join(installed) + ".") if installed else ""
    if not failed:
        return "SUCCESS", output, ""
    problems = "; ".join(f"{name}: {reason}" for name, reason in failed.items())
    return "WARNING", output, f"Not installed: {problems}. {RETRY_HINT}"


# ---------------------------------------------------------------------------
# Overview for the UI
# ---------------------------------------------------------------------------

def _image_tag(image):
    image = str(image or "").split("@", 1)[0]
    last = image.rsplit("/", 1)[-1]
    return last.split(":", 1)[1] if ":" in last else ""


def _self_managed_version(kube, addon):
    collection, name, container = SELF_MANAGED_WORKLOADS[addon]
    obj = kube.get(f"{collection}/{name}")
    if not obj:
        return None
    containers = (((obj.get("spec") or {}).get("template") or {}).get("spec") or {}).get("containers") or []
    chosen = next((c for c in containers if c.get("name") == container), containers[0] if containers else {})
    return _image_tag(chosen.get("image"))


def addon_overview(resource, managed=None):
    """List of {name, state, version, status}: DEFAULT_ADDONS first, then other managed add-ons.

    managed is optional: a dict of add-on name -> {"version", "status"} the caller already read from
    EKS. When given, the module does not call ListAddons or DescribeAddon itself.

    state is "managed" (an EKS add-on), "self-managed" (vpc-cni, coredns or
    kube-proxy not listed by EKS) or "missing". Never raises.
    """
    rows = {}
    if managed is not None:
        try:
            for addon, info in managed.items():
                rows[addon] = {"name": addon, "state": "managed",
                               "version": (info or {}).get("version") or "", "status": (info or {}).get("status") or ""}
        except Exception as exc:  # noqa: BLE001
            logger.warning("Add-on overview ignored the managed add-ons it was given: %s", exc)
            rows = {}
        managed = sorted(rows)
    else:
        managed = []
        try:
            clients, _ = _aws(resource, ("eks",))
            eks = clients["eks"]
            name = _cluster_name(resource)
            managed = list_addons(eks, name)
            for addon in managed:
                try:
                    # https://docs.aws.amazon.com/eks/latest/APIReference/API_DescribeAddon.html
                    info = eks.describe_addon(clusterName=name, addonName=addon)["addon"]
                    rows[addon] = {"name": addon, "state": "managed",
                                   "version": info.get("addonVersion") or "", "status": info.get("status") or ""}
                except Exception as exc:  # noqa: BLE001
                    logger.warning("describe_addon %s failed: %s", addon, exc)
                    rows[addon] = {"name": addon, "state": "managed", "version": "", "status": ""}
        except Exception as exc:  # noqa: BLE001
            logger.warning("Add-on overview could not read EKS: %s", exc)
    kube = None
    result = []
    for addon in DEFAULT_ADDONS + [a for a in managed if a not in DEFAULT_ADDONS]:
        if addon in rows:
            result.append(rows[addon])
            continue
        if addon in NETWORKING_ADDONS:
            # Not listed by EKS: self-managed when its workload runs, missing when it is absent. When the
            # Kubernetes API cannot be read, assume the self-managed copy every API-created cluster has.
            version = ""
            state = "self-managed"
            try:
                kube = kube or _kube(resource)
                found = _self_managed_version(kube, addon)
                if found is None:
                    state = "missing"
                else:
                    version = found
            except Exception as exc:  # noqa: BLE001
                logger.warning("Could not read the self-managed %s: %s", addon, exc)
            result.append({"name": addon, "state": state, "version": version, "status": ""})
        else:
            result.append({"name": addon, "state": "missing", "version": "", "status": ""})
    return result


# ---------------------------------------------------------------------------
# EBS volumes of the cluster's PersistentVolumes
# ---------------------------------------------------------------------------

def _volume_id(pv_spec):
    """The EBS volume id of a PV spec, or ''. CSI: spec.csi.volumeHandle; in-tree: spec.awsElasticBlockStore.volumeID
    (aws://zone/vol-xxxx or vol-xxxx).
    https://kubernetes.io/docs/concepts/storage/volumes/#awselasticblockstore
    """
    csi = pv_spec.get("csi") or {}
    if csi.get("driver") == EBS_PROVISIONER:
        return str(csi.get("volumeHandle") or "")
    legacy = pv_spec.get("awsElasticBlockStore") or {}
    if legacy.get("volumeID"):
        return str(legacy["volumeID"]).rsplit("/", 1)[-1]
    return ""


def _list_pvs(kube):
    items, token = [], None
    while True:
        params = {"limit": 500}
        if token:
            params["continue"] = token
        page = kube.get("/api/v1/persistentvolumes", params=params)
        if page is None:
            break
        items.extend(page.get("items") or [])
        token = (page.get("metadata") or {}).get("continue")
        if not token:
            break
    return items


def cluster_ebs_volumes(resource):
    """(deletable, kept) EBS volumes behind the cluster's PersistentVolumes.

    deletable: provisioned dynamically by the EBS CSI driver or the in-tree
    aws-ebs provisioner (annotation pv.kubernetes.io/provisioned-by) with
    reclaim policy Delete: the volumes Kubernetes deletes with their claim.
    kept: every other EBS-backed PV (reclaim policy Retain or Recycle, or
    created by hand), which is left in AWS on purpose. Each entry is
    {"volume_id", "pv", "claim", "reason"}. Raises when the Kubernetes API is
    unreachable.
    """
    kube = _kube(resource)
    deletable, kept = [], []
    for pv in _list_pvs(kube):
        meta = pv.get("metadata") or {}
        spec = pv.get("spec") or {}
        volume_id = _volume_id(spec)
        if not volume_id.startswith("vol-"):
            continue
        claim_ref = spec.get("claimRef") or {}
        claim = f"{claim_ref.get('namespace')}/{claim_ref.get('name')}" if claim_ref.get("name") else ""
        entry = {"volume_id": volume_id, "pv": meta.get("name") or "", "claim": claim, "reason": ""}
        provisioned_by = (meta.get("annotations") or {}).get(PROVISIONED_BY_ANNOTATION, "")
        policy = spec.get("persistentVolumeReclaimPolicy") or "Delete"
        if policy != "Delete":
            entry["reason"] = f"reclaim policy {policy}"
            kept.append(entry)
        elif provisioned_by not in (EBS_PROVISIONER, IN_TREE_PROVISIONER):
            entry["reason"] = "not provisioned dynamically"
            kept.append(entry)
        else:
            deletable.append(entry)
    return deletable, kept


def _describe_volumes(ec2, ids):
    """{volume id: volume} for the ids that exist; ids EC2 does not know are left out.

    A batch with an unknown id fails as a whole (InvalidVolume.NotFound), so it is retried one id at a time.
    https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_DescribeVolumes.html
    """
    found = {}

    def page(batch):
        token = None
        while True:
            params = {"VolumeIds": batch}
            if token:
                params["NextToken"] = token
            result = ec2.describe_volumes(**params)
            for vol in result.get("Volumes") or []:
                found[vol["VolumeId"]] = vol
            token = result.get("NextToken")
            if not token:
                return

    for start in range(0, len(ids), 50):
        batch = ids[start:start + 50]
        try:
            page(batch)
        except ClientError as exc:
            if _code(exc) != "InvalidVolume.NotFound":
                raise
            for vid in batch:
                try:
                    page([vid])
                except ClientError as exc2:
                    if _code(exc2) != "InvalidVolume.NotFound":
                        raise
    return found


def _created_for(volume, pv_name):
    """True when the volume's tags show the EBS CSI driver or the in-tree provisioner created it for this PV."""
    tags = {t.get("Key"): t.get("Value") for t in volume.get("Tags") or []}
    return bool(pv_name) and pv_name in (tags.get(TAG_CSI_VOLUME_NAME), tags.get(TAG_CREATED_FOR_PV))


def delete_ebs_volumes(resource, volumes, progress=None):
    """Delete the volumes (entries from cluster_ebs_volumes) through EC2; returns (deleted, failed).

    A volume is deleted only when its tags (CSIVolumeName or kubernetes.io/created-for/pv/name) carry the name of
    its PV; any other volume is left alone and returned in failed with the reason. deleted is a list of volume ids
    (already-deleted ones count); failed maps a volume id to the reason. A volume still attached is retried until one
    shared deadline of five minutes for the whole list.
    https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_DeleteVolume.html
    https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_DescribeVolumes.html
    """
    deleted, failed = [], {}
    entries = [v if isinstance(v, dict) else {"volume_id": str(v), "pv": ""} for v in volumes]
    if not entries:
        return deleted, failed
    ids = [e["volume_id"] for e in entries]
    try:
        clients, _ = _aws(resource, ("ec2",))
        ec2 = clients["ec2"]
        found = _describe_volumes(ec2, ids)
    except Exception as exc:  # noqa: BLE001
        return deleted, {vid: f"could not check it in AWS ({_readable(exc)})" for vid in ids}
    todo = []
    for entry in entries:
        vid = entry["volume_id"]
        volume = found.get(vid)
        if volume is None or volume.get("State") == "deleted":
            deleted.append(vid)
            _say(progress, f"EBS volume {vid} was already gone")
        elif not _created_for(volume, entry.get("pv")):
            failed[vid] = (f"kept: its tags do not show it was created for PersistentVolume "
                           f"'{entry.get('pv') or 'unknown'}' ({TAG_CSI_VOLUME_NAME} or {TAG_CREATED_FOR_PV})")
        else:
            todo.append(vid)
    deadline = time.time() + VOLUME_DELETE_SECONDS
    while todo:
        for vid in list(todo):
            try:
                ec2.delete_volume(VolumeId=vid)
                deleted.append(vid)
                todo.remove(vid)
                _say(progress, f"Deleted EBS volume {vid}")
            except ClientError as exc:
                code = _code(exc)
                if code == "InvalidVolume.NotFound":
                    deleted.append(vid)
                    todo.remove(vid)
                elif code == "VolumeInUse":
                    continue
                else:
                    failed[vid] = _readable(exc)
                    todo.remove(vid)
            except Exception as exc:  # noqa: BLE001
                failed[vid] = _readable(exc)
                todo.remove(vid)
        if not todo:
            break
        if time.time() > deadline:
            for vid in todo:
                failed[vid] = "still attached to an instance when the five minute limit passed"
            break
        _say(progress, f"{len(todo)} EBS volume(s) still attached; waiting")
        time.sleep(VOLUME_POLL_SECONDS)
    return deleted, failed


LB_DELETE_SECONDS = 300  # one deadline for every Service
LB_POLL_SECONDS = 10


def delete_load_balancer_services(resource, progress=None):
    """Delete the cluster's type LoadBalancer Services and wait until they are gone; returns (deleted, failed).

    Names are "namespace/name". AWS says Services fronted by a load balancer must be deleted in Kubernetes before
    the cluster so the load balancer and its resources are released:
    https://docs.aws.amazon.com/eks/latest/userguide/delete-cluster.html
    The service controller puts the finalizer service.kubernetes.io/load-balancer-cleanup on every such Service, and
    the Service is not removed until the cloud load balancer is deleted, so a Service that is gone means its load
    balancer is gone:
    https://kubernetes.io/docs/tasks/access-application-cluster/create-external-load-balancer/#garbage-collecting-load-balancers
    Services API: https://kubernetes.io/docs/reference/kubernetes-api/service-resources/service-v1/
    One shared deadline of five minutes covers every Service; any not gone by then, or whose delete failed, is in
    failed with the reason. Raises only when the Services cannot be listed. Makes no AWS calls.
    """
    kube = _kube(resource)
    services = []
    token = None
    while True:  # GET /api/v1/services lists every namespace
        params = {"limit": 500}
        if token:
            params["continue"] = token
        page = kube.get("/api/v1/services", params=params)
        if page is None:
            break
        services.extend(page.get("items") or [])
        token = (page.get("metadata") or {}).get("continue")
        if not token:
            break
    deleted, failed, waiting = [], {}, {}
    for svc in services:
        if (svc.get("spec") or {}).get("type") != "LoadBalancer":
            continue
        meta = svc.get("metadata") or {}
        namespace, name = meta.get("namespace"), meta.get("name")
        label = f"{namespace}/{name}"
        path = f"/api/v1/namespaces/{namespace}/services/{name}"
        try:
            kube.delete(path)  # DELETE; the finalizer keeps the object until the load balancer is removed
        except Exception as exc:  # noqa: BLE001
            failed[label] = f"could not delete the Service ({_readable(exc)})"
            continue
        _say(progress, f"Deleting Service {label} and waiting for its load balancer to go")
        waiting[label] = path
    deadline = time.time() + LB_DELETE_SECONDS
    while waiting:
        for label, path in list(waiting.items()):
            try:
                gone = kube.get(path) is None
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
                failed[label] = ("the Service still exists after five minutes, so its load balancer may still be "
                                 "in AWS")
            break
        time.sleep(LB_POLL_SECONDS)
    return deleted, failed
