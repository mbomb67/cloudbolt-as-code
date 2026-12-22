"""
Managed node groups on the EKS clusters the AWS EKS blueprint (BP-r5apcf7e)
builds or discovers.

Shared by the blueprint's Create Node Group build item (plugins/OHK-c4gue79a)
and the Add AWS EKS Nodegroup action (RSA-f9ivvn5q, plugins/OHK-bfhdr8vx), so
both create a node group the same way:

  add_nodegroup(job, resource, nodegroup_name, ami_type, instance_type,
                disk_size, min_size, max_size, desired_size)
      Checks the scaling bounds and that the instance type matches the AMI's
      architecture and is offered in every availability zone of the cluster's
      subnets, creates or reuses the shared CustomAmazonEKSNodeRole, calls
      CreateNodegroup, waits until the node group is ACTIVE, and records it as
      an eks_nodegroup sub-resource of the cluster. Raises RuntimeError with
      a readable message on any failure.
  wait_for_ready_nodes(resource, wanted)
      Waits until the cluster's Kubernetes API reports that many Ready nodes;
      returns a note instead of raising when they are late.
  AMI_FAMILIES
      The EKS-optimized AMI families the order forms offer.
  scale_nodegroup(client, cluster_resource, cluster_name, nodegroup_name,
                  min_size, max_size, desired_size, progress=None, timeout=1800)
      Applies a scaling configuration, waits for the update, and refreshes the
      node group's sub-resource (Scale AWS EKS Nodegroup and the power schedule).
  schedule_boundary / next_boundary / start_power_schedule /
  finish_power_schedules / apply_power_schedule / power_schedule_status
      Make an EKS cluster follow CloudBolt's power schedule: node groups scale
      to zero at the scheduled off and return to their saved sizes at the
      scheduled on. The recurring job Scale AWS EKS Node Groups on Power
      Schedule (RECURRING_JOB_NAME) calls apply_power_schedule.
  nodegroup_policy / nodegroup_policies / restore_held_nodegroups
      A node group's power schedule policy lives on its eks_nodegroup
      sub-resource (cluster_power_schedule, SHM-uvuwh2u4): "follow" (also when
      unset) is scaled by the schedule, "always_on" never is. A node group the
      schedule holds at zero that is switched to always on is restored from its
      saved size on the next job run, or at once by restore_held_nodegroups
      (Set AWS EKS Nodegroup Power Schedule Policy).
  node_hourly_price / savings_report
      What the power schedule saves: every off window of every node group is
      recorded in the cluster's eks_schedule_savings parameter with the hourly
      price of a node (the power_schedule_savings module, SHM-tcmqzxko, holds
      the arithmetic), and savings_report reads it back for the Power Schedule
      tab.

The two plugins keep separate inputs because one plugin bound to both a
resource action and a blueprint build item shares its input defaults between
them, which breaks the action's sync.

Import from plugins as::

    from shared_modules import eks_nodegroups

Shared-module code is cached by the running CloudBolt process: after changing
this file and syncing, restart CloudBolt for the change to take effect.
"""

import json
import time
import zlib
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from botocore.exceptions import ClientError

from common.methods import set_progress
from infrastructure.models import CustomField, Environment
from resources.models import Resource, ResourceType
from shared_modules import cluster_power_schedule
from utilities.logger import ThreadLogger

logger = ThreadLogger(__name__)

NODEGROUP_RESOURCE_TYPE = "eks_nodegroup"
NODE_ROLE_NAME = "CustomAmazonEKSNodeRole"
NODE_ROLE_POLICIES = [
    "arn:aws:iam::aws:policy/AmazonEKSWorkerNodePolicy",
    "arn:aws:iam::aws:policy/AmazonEC2ContainerRegistryReadOnly",
    "arn:aws:iam::aws:policy/AmazonEKS_CNI_Policy",
]
POLL_SECONDS = 30

# amiType, CPU architecture, label, and the SSM public parameter that holds the
# recommended AMI for a Kubernetes version. Add AWS EKS Nodegroup offers a
# family only when AWS publishes an AMI for the cluster's version (AL2 ended
# with 1.32); the build item offers the families published for every version.
# Valid amiType values: https://docs.aws.amazon.com/eks/latest/APIReference/API_CreateNodegroup.html
# Amazon Linux parameters: https://docs.aws.amazon.com/eks/latest/userguide/retrieve-ami-id.html
# Bottlerocket parameters: https://docs.aws.amazon.com/eks/latest/userguide/retrieve-ami-id-bottlerocket.html
AMI_FAMILIES = [
    (
        "AL2023_x86_64_STANDARD",
        "x86_64",
        "Amazon Linux 2023 (x86_64)",
        "/aws/service/eks/optimized-ami/{version}/amazon-linux-2023/x86_64/standard/recommended/image_id",
    ),
    (
        "AL2023_ARM_64_STANDARD",
        "arm64",
        "Amazon Linux 2023 (Arm)",
        "/aws/service/eks/optimized-ami/{version}/amazon-linux-2023/arm64/standard/recommended/image_id",
    ),
    (
        "BOTTLEROCKET_x86_64",
        "x86_64",
        "Bottlerocket (x86_64)",
        "/aws/service/bottlerocket/aws-k8s-{version}/x86_64/latest/image_id",
    ),
    (
        "BOTTLEROCKET_ARM_64",
        "arm64",
        "Bottlerocket (Arm)",
        "/aws/service/bottlerocket/aws-k8s-{version}/arm64/latest/image_id",
    ),
    (
        "AL2_x86_64",
        "x86_64",
        "Amazon Linux 2 (x86_64)",
        "/aws/service/eks/optimized-ami/{version}/amazon-linux-2/recommended/image_id",
    ),
    (
        "AL2_ARM_64",
        "arm64",
        "Amazon Linux 2 (Arm)",
        "/aws/service/eks/optimized-ami/{version}/amazon-linux-2-arm64/recommended/image_id",
    ),
]


# ---------------------------------------------------------------------------
# Cluster lookups
# ---------------------------------------------------------------------------

def get_boto_client(env_id=None, boto_service="ec2"):
    """(boto3 client, Environment) for the AWS environment env_id."""
    if env_id is None:
        return None
    env = Environment.objects.get(id=env_id)
    rh = env.resource_handler.cast()
    return rh.get_boto3_client(env.aws_region, boto_service), env


def cluster_name(resource):
    """The EKS cluster's name in AWS, which the build and discovery store."""
    return resource.get_cf_values_as_dict().get("eks_cluster_name") or resource.name


def cluster_subnets(resource):
    """Subnet ids the cluster was created with, stored as the text of a list."""
    raw = str(resource.get_cf_values_as_dict().get("eks_subnets") or "")
    return [sub.strip(" '\"[]") for sub in raw.split(",") if sub.strip(" '\"[]")]


def default_nodegroup_name(resource):
    """
    <cluster>-nodes, cut to the 63 characters EKS allows. A cluster name
    starts with a letter or digit and holds only letters, digits, hyphens,
    and underscores, as a node group name must.
    https://docs.aws.amazon.com/eks/latest/userguide/create-managed-node-group.html
    """
    return f"{cluster_name(resource)[:57]}-nodes"


def parse_ami_type(value):
    """
    (architecture, amiType) from an AMI Type option value: architecture/amiType
    on the build item, architecture/amiType/resource-id on the action.
    """
    parts = [part.strip() for part in str(value or "").split("/")]
    if len(parts) >= 2 and parts[1]:
        return parts[0], parts[1]
    for ami_type, architecture, _, _ in AMI_FAMILIES:
        if ami_type == parts[0]:
            return architecture, ami_type
    raise RuntimeError(f"Unknown AMI type '{value}'.")


# ---------------------------------------------------------------------------
# CloudBolt records
# ---------------------------------------------------------------------------

def get_or_create_custom_fields():
    """The fields stored on each eks_nodegroup sub-resource."""
    CustomField.objects.get_or_create(
        name="eks_nodegroup_name",
        type="STR",
        defaults={
            "label": "AWS EKS Cluster Node Group Name",
            "description": "Used by the AWS EKS blueprint",
            "show_as_attribute": True,
            "show_on_servers": True,
        },
    )
    for name, label in [
        ("eks_nodegroup_resource_status", "Resource status"),
        ("eks_nodegroup_arn", "Nodegroup Arn"),
        ("eks_nodegroup_ami_type", "Resource AMI Type"),
        ("eks_nodegroup_instance_types", "Resource Instance Types"),
        ("eks_nodegroup_noderole_arn", "Resource Noderole Arn"),
        ("eks_nodegroup_node_min_size", "Resource node min size"),
        ("eks_nodegroup_node_max_size", "Resource node max size"),
        ("eks_nodegroup_desired_size", "Resource node desired size"),
    ]:
        CustomField.objects.get_or_create(
            name=name,
            defaults={
                "label": label,
                "type": "STR",
                "description": "Used by the AWS EKS blueprint",
                "required": True,
                "show_as_attribute": True,
                "show_on_servers": True,
            },
        )


def get_or_create_resource_type():
    rt, _ = ResourceType.objects.get_or_create(
        name=NODEGROUP_RESOURCE_TYPE,
        defaults={"label": "EKS Node Group", "icon": "far fa-file"},
    )
    return rt


def create_nodegroup_subresource(resource, nodegroup, owner, policy=None):
    """
    Record the node group as a sub-resource of the cluster, with its power
    schedule policy (follow unless given).
    """
    res = Resource.objects.create(
        group=resource.group,
        parent_resource=resource,
        resource_type=get_or_create_resource_type(),
        name=nodegroup["nodegroupName"],
        blueprint=resource.blueprint,
        lifecycle="ACTIVE",
        owner=owner,
    )
    res.eks_nodegroup_resource_status = nodegroup["status"]
    res.eks_nodegroup_arn = nodegroup["nodegroupArn"]
    # The AWS EKS discovery matches node group records by arn.
    res.arn = nodegroup["nodegroupArn"]
    res.eks_nodegroup_ami_type = nodegroup["amiType"]
    res.eks_nodegroup_instance_types = nodegroup["instanceTypes"]
    res.eks_nodegroup_noderole_arn = nodegroup["nodeRole"]
    res.eks_nodegroup_node_min_size = nodegroup["scalingConfig"]["minSize"]
    res.eks_nodegroup_node_max_size = nodegroup["scalingConfig"]["maxSize"]
    res.eks_nodegroup_desired_size = nodegroup["scalingConfig"]["desiredSize"]
    res.save()
    try:
        cluster_power_schedule.set_pool_policy(
            res, policy or cluster_power_schedule.POLICY_FOLLOW
        )
    except Exception as err:  # noqa: BLE001 - an unset policy follows the schedule
        logger.warning(f"Could not store the power schedule policy on {res}: {err}")
    logger.info(f"Sub Resource {res} created successfully.")
    return res


# ---------------------------------------------------------------------------
# AWS calls
# ---------------------------------------------------------------------------

def get_or_create_node_role(env):
    """
    (role ARN, created) for the node role every node group shares, created
    with the policies EKS documents for nodes when it does not exist yet.
    https://docs.aws.amazon.com/eks/latest/userguide/create-node-role.html
    """
    iam_client, _ = get_boto_client(env.id, "iam")
    try:
        return iam_client.get_role(RoleName=NODE_ROLE_NAME)["Role"]["Arn"], False
    except ClientError as err:
        if err.response.get("Error", {}).get("Code") != "NoSuchEntity":
            raise RuntimeError(f"Could not read IAM role {NODE_ROLE_NAME}: {err}")

    assume_role_policy_document = json.dumps(
        {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Effect": "Allow",
                    "Principal": {"Service": "ec2.amazonaws.com"},
                    "Action": "sts:AssumeRole",
                }
            ],
        }
    )
    try:
        role = iam_client.create_role(
            Path="/",
            RoleName=NODE_ROLE_NAME,
            AssumeRolePolicyDocument=assume_role_policy_document,
            Description="Allows EC2 instances to call nodegroup on your behalf.",
            MaxSessionDuration=3600,
        )["Role"]
    except ClientError as err:
        raise RuntimeError(f"Role {NODE_ROLE_NAME} could not be created: {err}")

    for policy in NODE_ROLE_POLICIES:
        try:
            iam_client.attach_role_policy(RoleName=NODE_ROLE_NAME, PolicyArn=policy)
        except ClientError as err:
            raise RuntimeError(f"Policy {policy} could not be attached to {NODE_ROLE_NAME}: {err}")

    set_progress(f"Created IAM role {NODE_ROLE_NAME} for EKS nodes")
    return role["Arn"], True


def check_instance_type(env, subnets, instance_type, architecture):
    """
    Fail before creating anything when the instance type does not run the
    AMI's architecture or is not offered in every availability zone of the
    cluster's subnets, which would otherwise surface only as a failed node
    group many minutes later.
    https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_DescribeInstanceTypes.html
    https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_DescribeSubnets.html
    https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_DescribeInstanceTypeOfferings.html
    """
    client, _ = get_boto_client(env.id, "ec2")
    try:
        info = client.describe_instance_types(InstanceTypes=[instance_type])["InstanceTypes"]
    except ClientError as err:
        raise RuntimeError(f"Instance type {instance_type} is not available in {env.aws_region}: {err}")
    supported = []
    if info:
        supported = (info[0].get("ProcessorInfo") or {}).get("SupportedArchitectures") or []
    if architecture not in supported:
        raise RuntimeError(
            f"Instance type {instance_type} runs {', '.join(supported) or 'no known architecture'}, "
            f"not the {architecture} architecture of the chosen AMI type."
        )

    try:
        zones = sorted(
            {s["AvailabilityZone"] for s in client.describe_subnets(SubnetIds=subnets)["Subnets"]}
        )
        offered = {
            o["Location"]
            for o in client.describe_instance_type_offerings(
                LocationType="availability-zone",
                Filters=[
                    {"Name": "instance-type", "Values": [instance_type]},
                    {"Name": "location", "Values": zones},
                ],
            )["InstanceTypeOfferings"]
        }
    except ClientError as err:
        raise RuntimeError(f"Could not check where {instance_type} is offered: {err}")
    missing = [zone for zone in zones if zone not in offered]
    if missing:
        raise RuntimeError(
            f"Instance type {instance_type} is not offered in {', '.join(missing)}, where the cluster "
            "has subnets. Choose another instance type."
        )


def create_and_wait(client, cluster, params, role_created):
    """
    CreateNodegroup, then poll DescribeNodegroup until the node group leaves
    CREATING; a node group that ends in any status but ACTIVE is reported with
    its health issues.
    A node role created moments ago may not be usable by EKS yet, so its
    first create is retried for about a minute.
    https://docs.aws.amazon.com/eks/latest/APIReference/API_CreateNodegroup.html
    https://docs.aws.amazon.com/eks/latest/APIReference/API_DescribeNodegroup.html
    """
    attempts = 7 if role_created else 1
    for attempt in range(1, attempts + 1):
        try:
            nodegroup = client.create_nodegroup(clusterName=cluster, **params)["nodegroup"]
            break
        except ClientError as err:
            code = err.response.get("Error", {}).get("Code", "")
            if code == "InvalidParameterException" and attempt < attempts:
                set_progress(f"EKS does not accept the new node role yet; retrying ({err})")
                time.sleep(10)
                continue
            raise RuntimeError(f"EKS node group creation failed: {err}")

    name = nodegroup["nodegroupName"]
    while nodegroup["status"] == "CREATING":
        set_progress(f'Node group "{name}" is being created', increment_tasks=1)
        time.sleep(POLL_SECONDS)
        nodegroup = client.describe_nodegroup(clusterName=cluster, nodegroupName=name)["nodegroup"]

    logger.info(f"Node Group response: {nodegroup}")
    if nodegroup["status"] == "ACTIVE":
        return nodegroup

    issues = "; ".join(
        f"{issue.get('code')}: {issue.get('message')}"
        for issue in (nodegroup.get("health") or {}).get("issues") or []
    )
    raise RuntimeError(
        f"EKS node group {name} is {nodegroup['status']}" + (f": {issues}" if issues else "")
    )


def ready_node_count(resource):
    """
    Nodes that can run a pod (Ready and not cordoned), read through the
    cluster's CloudBolt container orchestrator the way the StormForge install
    checks them (shared_modules/SHM-2fd3bhsz, Kube and _ready_nodes).
    https://kubernetes.io/docs/reference/node/node-status/#condition
    """
    from containerorchestrators.kuberneteshandler.models import Kubernetes

    orchestrator_id = resource.get_cf_values_as_dict().get("container_orchestrator_id")
    if orchestrator_id in (None, ""):
        raise RuntimeError("the cluster has no CloudBolt container orchestrator")
    orchestrator = Kubernetes.objects.filter(id=int(str(orchestrator_id).strip())).first()
    if orchestrator is None:
        raise RuntimeError(f"container orchestrator {orchestrator_id} does not exist")
    wrapper = orchestrator.get_api_wrapper()
    base = wrapper.get_clusterrole_url("v1", skip_base_url_version=True)
    root = base[: -len("/api")] if base.endswith("/api") else base
    nodes = wrapper.requests_get(f"{root}/api/v1/nodes", expected_statuses=[200]).json()
    count = 0
    for node in nodes.get("items") or []:
        if (node.get("spec") or {}).get("unschedulable"):
            continue
        conditions = (node.get("status") or {}).get("conditions") or []
        if any(c.get("type") == "Ready" and c.get("status") == "True" for c in conditions):
            count += 1
    return count


def wait_for_ready_nodes(resource, wanted, timeout=600):
    """
    Wait until the cluster has `wanted` Ready nodes, so a step that runs pods
    next finds them. Returns a note when they are not all Ready in time or the
    Kubernetes API cannot be read; the node group itself is fine either way.
    """
    deadline = time.time() + timeout
    ready = 0
    while True:
        try:
            ready = ready_node_count(resource)
        except Exception as err:  # noqa: BLE001 - reported, the node group is already ACTIVE
            return f"Could not read the cluster's nodes through its Kubernetes API: {err}"
        if ready >= wanted:
            set_progress(f"{ready} node(s) Ready")
            return ""
        if time.time() >= deadline:
            return f"Only {ready} of {wanted} node(s) were Ready after {timeout // 60} minutes."
        set_progress(f"{ready} of {wanted} node(s) Ready", increment_tasks=1)
        time.sleep(15)


def add_nodegroup(
    job,
    resource,
    nodegroup_name,
    ami_type,
    instance_type,
    disk_size,
    min_size,
    max_size,
    desired_size,
    power_schedule_policy=None,
):
    """
    Create a managed node group on the cluster resource and return it.
    power_schedule_policy is "follow" (the default) or "always_on": whether the
    cluster's power schedule scales the node group down in off hours.
    """
    nodegroup_name = str(nodegroup_name or "").strip()
    instance_type = str(instance_type or "").strip()
    if not nodegroup_name:
        raise RuntimeError("A node group name is required.")
    if not instance_type:
        raise RuntimeError("An instance type is required.")
    architecture, ami_type = parse_ami_type(ami_type)
    try:
        disk_size, min_size, max_size, desired_size = (
            int(str(v).strip()) for v in (disk_size, min_size, max_size, desired_size)
        )
    except ValueError:
        raise RuntimeError("Disk size and the min, max, and desired node counts must be whole numbers.")
    if max_size < desired_size:
        raise RuntimeError(f"Desired nodes {desired_size} should be equal or less than Max nodes {max_size}")
    if min_size > desired_size:
        raise RuntimeError(f"Min nodes {min_size} should not be greater than desired nodes {desired_size}")

    cluster = cluster_name(resource)
    subnets = cluster_subnets(resource)
    if not subnets:
        raise RuntimeError(f"Cluster {cluster} has no subnets recorded on its resource.")
    env_id = resource.get_cf_values_as_dict().get("env_id")
    if not env_id:
        raise RuntimeError(f"Cluster {cluster} has no AWS environment recorded on its resource.")

    set_progress(
        f"Creating node group {nodegroup_name} on {cluster}: {ami_type}, {instance_type}, "
        f"{disk_size} GiB disk, {min_size}-{max_size} nodes ({desired_size} desired)"
    )
    get_or_create_custom_fields()
    get_or_create_resource_type()

    client, env = get_boto_client(int(str(env_id).strip()), "eks")
    check_instance_type(env, subnets, instance_type, architecture)
    role_arn, role_created = get_or_create_node_role(env)

    nodegroup = create_and_wait(
        client,
        cluster,
        {
            "nodegroupName": nodegroup_name,
            "scalingConfig": {
                "minSize": min_size,
                "maxSize": max_size,
                "desiredSize": desired_size,
            },
            "diskSize": disk_size,
            "subnets": subnets,
            "instanceTypes": [instance_type],
            "amiType": ami_type,
            "nodeRole": role_arn,
        },
        role_created,
    )
    create_nodegroup_subresource(
        resource,
        nodegroup,
        job.owner if job else resource.owner,
        cluster_power_schedule.normalize_pool_policy(power_schedule_policy),
    )
    set_progress(f"Node group {nodegroup_name} is ACTIVE with {desired_size} node(s)")
    return nodegroup


# ---------------------------------------------------------------------------
# Scaling a node group
# ---------------------------------------------------------------------------

SCALE_POLL_SECONDS = 15
SCALE_TIMEOUT_SECONDS = 1800


class NodegroupBusyError(RuntimeError):
    """EKS refused the change because another update is running on the node group."""


def cluster_handler_and_region(resource):
    """
    (AWS resource handler, region) of the cluster: the environment the
    cluster was ordered into (env_id), or the handler and region the build
    and discovery plugins store on the resource (aws_rh_id, aws_region).
    """
    from resourcehandlers.aws.models import AWSHandler

    values = resource.get_cf_values_as_dict()
    env_id = values.get("env_id")
    if env_id:
        env = Environment.objects.get(id=int(str(env_id).strip()))
        return env.resource_handler.cast(), env.aws_region
    rh = AWSHandler.objects.get(id=int(str(values["aws_rh_id"]).strip()))
    return rh, values["aws_region"]


def get_eks_client(resource):
    """EKS client for the cluster's account and region."""
    rh, region = cluster_handler_and_region(resource)
    return rh.get_boto3_client(region, "eks")


def list_nodegroups(client, cluster):
    """
    Every managed node group in the cluster. The API pages with nextToken.
    https://docs.aws.amazon.com/eks/latest/APIReference/API_ListNodegroups.html
    """
    names = []
    token = None
    while True:
        params = {"clusterName": cluster}
        if token:
            params["nextToken"] = token
        page = client.list_nodegroups(**params)
        names.extend(page.get("nodegroups", []))
        token = page.get("nextToken")
        if not token:
            break
    return sorted(names)


def cluster_and_nodegroup(resource):
    """
    (cluster resource, node group name or None) for an action's resource. An
    action started on a node group's own page receives the eks_nodegroup
    sub-resource, which has none of the cluster's parameters; its cluster is
    the parent, and the node group is the one the action was started on.
    """
    resource_type = getattr(resource, "resource_type", None)
    parent = getattr(resource, "parent_resource", None)
    if (
        resource_type is not None
        and resource_type.name == NODEGROUP_RESOURCE_TYPE
        and parent is not None
    ):
        return parent, resource.name
    return resource, None


def nodegroup_subresource(cluster_resource, nodegroup_name):
    """The cluster's ACTIVE eks_nodegroup sub-resource with this node group's name, or None."""
    return Resource.objects.filter(
        parent_resource=cluster_resource,
        resource_type__name=NODEGROUP_RESOURCE_TYPE,
        name=nodegroup_name,
        lifecycle="ACTIVE",
    ).first()


def nodegroup_policy(cluster_resource, nodegroup_name):
    """
    The node group's power schedule policy, POLICY_FOLLOW or POLICY_ALWAYS_ON
    (cluster_power_schedule). A node group without a sub-resource or value
    follows the cluster's schedule.
    """
    return cluster_power_schedule.pool_policy(
        nodegroup_subresource(cluster_resource, nodegroup_name)
    )


def nodegroup_policies(cluster_resource):
    """{node group name: policy} for the cluster's ACTIVE eks_nodegroup sub-resources, from the database only."""
    return {
        sub.name: cluster_power_schedule.pool_policy(sub)
        for sub in Resource.objects.filter(
            parent_resource=cluster_resource,
            resource_type__name=NODEGROUP_RESOURCE_TYPE,
            lifecycle="ACTIVE",
        ).order_by("name")
    }


def refresh_nodegroup_subresource(cluster_resource, nodegroup_name, nodegroup, progress=None):
    """Copy the node group's scaling and status onto its eks_nodegroup sub-resource, when one exists."""
    progress = progress or set_progress
    scaling = nodegroup.get("scalingConfig", {})
    sub_resource = nodegroup_subresource(cluster_resource, nodegroup_name)
    if sub_resource is None:
        progress(
            f"No eks_nodegroup sub-resource is named {nodegroup_name}; run "
            "List AWS EKS Nodegroup to create it."
        )
        return False
    # Custom field values are separate rows: no Resource.save(), which would
    # rewrite every column from a copy that may be stale after a long wait.
    for field, value in (
        ("eks_nodegroup_node_min_size", scaling.get("minSize")),
        ("eks_nodegroup_node_max_size", scaling.get("maxSize")),
        ("eks_nodegroup_desired_size", scaling.get("desiredSize")),
        ("eks_nodegroup_resource_status", nodegroup.get("status")),
    ):
        if value is not None:
            sub_resource.set_value_for_custom_field(field, value)
    return True


def scale_nodegroup(
    client,
    cluster_resource,
    cluster_name,
    nodegroup_name,
    min_size,
    max_size,
    desired_size,
    progress=None,
    timeout=SCALE_TIMEOUT_SECONDS,
):
    """
    Apply a scaling configuration to a managed node group, wait for the update
    AWS returns to finish, and refresh the node group's eks_nodegroup
    sub-resource. Returns the node group's scalingConfig as AWS then reports
    it. Raises NodegroupBusyError when another update is running on the node
    group and RuntimeError for any other failure, including a wait longer
    than `timeout` seconds.

    minSize and desiredSize may be 0; maxSize must be at least 1. Lowering
    desiredSize terminates nodes immediately.
    https://docs.aws.amazon.com/eks/latest/APIReference/API_NodegroupScalingConfig.html
    https://docs.aws.amazon.com/eks/latest/APIReference/API_UpdateNodegroupConfig.html
    """
    progress = progress or set_progress
    wanted = {
        "minSize": int(min_size),
        "maxSize": int(max_size),
        "desiredSize": int(desired_size),
    }
    try:
        update = client.update_nodegroup_config(
            clusterName=cluster_name, nodegroupName=nodegroup_name, scalingConfig=wanted
        )["update"]
    except ClientError as err:
        code = err.response.get("Error", {}).get("Code", "")
        if code == "ResourceInUseException":
            raise NodegroupBusyError(
                f"Node group {nodegroup_name} already has an update in progress: {err}"
            )
        raise RuntimeError(f"EKS refused the scaling change for {nodegroup_name}: {err}")

    # Track the update AWS returned; its status is InProgress, Failed,
    # Cancelled, or Successful.
    # https://docs.aws.amazon.com/eks/latest/APIReference/API_DescribeUpdate.html
    deadline = time.time() + timeout
    while update["status"] == "InProgress":
        if time.time() >= deadline:
            raise RuntimeError(
                f"Node group {nodegroup_name} update {update['id']} was still InProgress "
                f"after {timeout // 60} minutes."
            )
        progress(
            f'Node group "{nodegroup_name}" update {update["id"]} is {update["status"]}',
            increment_tasks=1,
        )
        time.sleep(SCALE_POLL_SECONDS)
        update = client.describe_update(
            name=cluster_name, nodegroupName=nodegroup_name, updateId=update["id"]
        )["update"]

    if update["status"] != "Successful":
        errors = "; ".join(
            f"{e.get('errorCode')}: {e.get('errorMessage')}" for e in update.get("errors", [])
        )
        raise RuntimeError(
            f"Node group update finished with status {update['status']}"
            + (f": {errors}" if errors else "")
        )

    nodegroup = client.describe_nodegroup(
        clusterName=cluster_name, nodegroupName=nodegroup_name
    )["nodegroup"]
    refresh_nodegroup_subresource(cluster_resource, nodegroup_name, nodegroup, progress)
    scaling = nodegroup.get("scalingConfig", {})
    logger.info(f"node group {nodegroup_name} on {cluster_name} scaled to {scaling}")
    return scaling


# ---------------------------------------------------------------------------
# Power schedule: pure schedule maths (no Django)
# ---------------------------------------------------------------------------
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
# Power schedule: the cluster resource
# ---------------------------------------------------------------------------

RECURRING_JOB_NAME = "Scale AWS EKS Node Groups on Power Schedule"
SCHEDULE_STATE_FIELD = "eks_schedule_state"
SCHEDULE_LAST_APPLIED_FIELD = "eks_schedule_last_applied"
SCHEDULE_SAVED_SIZES_FIELD = "eks_schedule_saved_sizes"
SCHEDULE_SAVINGS_FIELD = "eks_schedule_savings"
SCHEDULE_RATES_FIELD = "eks_schedule_node_rates"
# A boundary is acted on only while it is at most this old, so a schedule set
# in the evening does not shut the cluster down at once, and a missed tick is
# still caught by the next one.
MAX_BOUNDARY_AGE = timedelta(minutes=60)

SCHEDULE_FIELDS = [
    (
        SCHEDULE_STATE_FIELD,
        "Power Schedule State",
        "STR",
        "on when the node groups run at their normal size, off when the power schedule "
        "scaled them to zero.",
    ),
    (
        SCHEDULE_LAST_APPLIED_FIELD,
        "Power Schedule Last Applied",
        "STR",
        "UTC time of the scheduled on or off the power schedule engine last applied.",
    ),
    (
        SCHEDULE_SAVED_SIZES_FIELD,
        "Power Schedule Saved Sizes",
        "TXT",
        "Node group sizes saved when the power schedule scaled them to zero, as JSON, "
        "restored at the next scheduled on.",
    ),
    (
        SCHEDULE_SAVINGS_FIELD,
        "Power Schedule Savings",
        "TXT",
        "Ledger of the node-hours the power schedule kept off and what they would have "
        "cost, as JSON; the Power Schedule tab draws it.",
    ),
    (
        SCHEDULE_RATES_FIELD,
        "Power Schedule Node Rates",
        "STR",
        "Optional hourly price of one node per instance type, used for power schedule "
        "savings in place of the AWS list price, for example m5.large=0.07, m5.xlarge=0.14. "
        "An entry for * prices every other instance type.",
    ),
]
# The ledger is JSON for the tab to draw, not something to read on the
# resource's own page.
HIDDEN_SCHEDULE_FIELDS = {SCHEDULE_SAVINGS_FIELD}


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
                "show_as_attribute": name not in HIDDEN_SCHEDULE_FIELDS,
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


def _iso(when):
    return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _saved_sizes(resource):
    """The saved node group sizes as a dict; an unreadable value counts as none."""
    raw = resource.get_cf_values_as_dict().get(SCHEDULE_SAVED_SIZES_FIELD)
    try:
        data = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _store(resource, **values):
    """
    Write power schedule parameters to the cluster resource. A custom field
    value is its own database row attached to the resource, so no model save
    is needed (common/mixins.py, set_value_for_custom_field); saving the
    Resource here would rewrite every column from a copy that may be minutes
    old and could undo an edit or delete made meanwhile.
    """
    ensure_schedule_fields()
    for name, value in values.items():
        resource.set_value_for_custom_field(name, value)


# ---------------------------------------------------------------------------
# Power schedule: what a node costs an hour
# ---------------------------------------------------------------------------

# The Price List Query API answers from us-east-1, eu-central-1 and
# ap-south-1 only; the region of the product is a filter, not the endpoint.
# https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/using-price-list-query-api.html
PRICING_ENDPOINT_REGION = "us-east-1"
PRICE_CACHE_SECONDS = 24 * 3600
SPOT_PRICE_CACHE_SECONDS = 3600
PRICE_MISS_CACHE_SECONDS = 900
SAVINGS_CURRENCY = "USD"


def parse_rate_overrides(text):
    """
    {instance type: hourly price} from the eks_schedule_node_rates text, such
    as "m5.large=0.07, m5.xlarge=0.14, *=0.05". Entries are separated by
    commas, semicolons or new lines; one that cannot be read is skipped.
    """
    rates = {}
    for part in str(text or "").replace(";", ",").replace("\n", ",").split(","):
        name, _, value = part.partition("=")
        try:
            rate = float(value.strip().lstrip("$"))
        except ValueError:
            continue
        if name.strip() and rate >= 0:
            rates[name.strip()] = rate
    return rates


def on_demand_hourly_price(rh, region, instance_type):
    """
    The on-demand list price in USD of an hour of one Linux `instance_type`
    in `region`, shared tenancy and no pre-installed software, or None when
    AWS lists none. Needs pricing:GetProducts.
    https://docs.aws.amazon.com/aws-cost-management/latest/APIReference/API_pricing_GetProducts.html
    The filter fields are the attribute names of the published EC2 price list:
    https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonEC2/current/us-east-2/index.json
    """
    client = rh.get_boto3_client(PRICING_ENDPOINT_REGION, "pricing")
    filters = [
        {"Type": "TERM_MATCH", "Field": field, "Value": value}
        for field, value in (
            ("instanceType", instance_type),
            ("regionCode", region),
            ("operatingSystem", "Linux"),
            ("tenancy", "Shared"),
            ("preInstalledSw", "NA"),
            ("capacitystatus", "Used"),
        )
    ]
    page = client.get_products(
        ServiceCode="AmazonEC2", Filters=filters, FormatVersion="aws_v1", MaxResults=100
    )
    prices = []
    # Each PriceList element is a JSON string.
    # https://docs.aws.amazon.com/boto3/latest/reference/services/pricing/client/get_products.html
    for raw in page.get("PriceList", []):
        product = json.loads(raw) if isinstance(raw, str) else raw
        for term in product.get("terms", {}).get("OnDemand", {}).values():
            for dimension in term.get("priceDimensions", {}).values():
                if str(dimension.get("unit", "")).lower() not in ("hrs", "hours"):
                    continue
                try:
                    price = float(dimension.get("pricePerUnit", {}).get(SAVINGS_CURRENCY))
                except (TypeError, ValueError):
                    continue
                if price > 0:
                    prices.append(price)
    return min(prices) if prices else None


def spot_hourly_price(rh, region, instance_type):
    """
    The current Linux Spot price in USD of an hour of one `instance_type` in
    `region`, averaged over its availability zones, or None. The price list
    has no Spot prices; a history request starting now returns the price in
    effect in each zone. Needs ec2:DescribeSpotPriceHistory.
    https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_DescribeSpotPriceHistory.html
    """
    client = rh.get_boto3_client(region, "ec2")
    page = client.describe_spot_price_history(
        InstanceTypes=[instance_type],
        ProductDescriptions=["Linux/UNIX"],
        StartTime=datetime.now(timezone.utc),
        MaxResults=100,
    )
    latest = {}
    for item in page.get("SpotPriceHistory", []):
        zone = item.get("AvailabilityZone")
        if zone not in latest or item.get("Timestamp") > latest[zone].get("Timestamp"):
            latest[zone] = item
    prices = []
    for item in latest.values():
        try:
            prices.append(float(item.get("SpotPrice")))
        except (TypeError, ValueError):
            continue
    return sum(prices) / len(prices) if prices else None


def node_hourly_price(rh, region, instance_type, capacity_type="ON_DEMAND"):
    """
    (USD an hour, "list" or "spot") for one node, or (None, None) when no
    price could be found. Looked up once a day per instance type (Spot once
    an hour) and kept in CloudBolt's cache; a failed lookup is retried after
    15 minutes. Never raises.
    """
    from django.core.cache import cache

    spot = str(capacity_type or "").upper() == "SPOT"
    source = "spot" if spot else "list"
    key = f"eks_node_price:{source}:{region}:{instance_type}"
    try:
        cached = cache.get(key)
    except Exception:  # noqa: BLE001 - a cache outage must not stop a price lookup
        cached = None
    if cached is not None:
        return (cached, source) if cached > 0 else (None, None)
    try:
        lookup = spot_hourly_price if spot else on_demand_hourly_price
        price = lookup(rh, region, instance_type)
    except Exception as err:  # noqa: BLE001 - savings are optional, the schedule is not
        logger.warning(f"no {source} price for {instance_type} in {region}: {err}")
        price = None
    try:
        if price:
            cache.set(key, price, SPOT_PRICE_CACHE_SECONDS if spot else PRICE_CACHE_SECONDS)
        else:
            cache.set(key, 0, PRICE_MISS_CACHE_SECONDS)
    except Exception:  # noqa: BLE001
        pass
    return (price, source) if price else (None, None)


def ebs_gb_month_price(rh, region, volume_type="gp2"):
    """
    The price in USD of a GB-month of an EBS `volume_type` (gp2, gp3, ...) in
    `region`, or None when AWS lists none. Looked up once a day per volume
    type and kept in CloudBolt's cache; a failed lookup is retried after 15
    minutes. Never raises. Needs pricing:GetProducts.
    https://docs.aws.amazon.com/aws-cost-management/latest/APIReference/API_pricing_GetProducts.html
    The filter fields are the attribute names of the published EC2 price list:
    https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonEC2/current/us-east-1/index.json
    """
    from django.core.cache import cache

    key = f"eks_ebs_price:{region}:{volume_type}"
    try:
        cached = cache.get(key)
    except Exception:  # noqa: BLE001 - a cache outage must not stop a price lookup
        cached = None
    if cached is not None:
        return cached if cached > 0 else None
    price = None
    try:
        client = rh.get_boto3_client(PRICING_ENDPOINT_REGION, "pricing")
        filters = [
            {"Type": "TERM_MATCH", "Field": field, "Value": value}
            for field, value in (
                ("productFamily", "Storage"),
                ("volumeApiName", volume_type),
                ("regionCode", region),
                ("locationType", "AWS Region"),
            )
        ]
        page = client.get_products(
            ServiceCode="AmazonEC2", Filters=filters, FormatVersion="aws_v1", MaxResults=100
        )
        prices = []
        for raw in page.get("PriceList", []):
            product = json.loads(raw) if isinstance(raw, str) else raw
            usage = str(product.get("product", {}).get("attributes", {}).get("usagetype", ""))
            # The usage type ends in VolumeUsage.<type>; this drops the
            # Multi-AZ product, which shares the volumeApiName.
            if not usage.endswith(f"VolumeUsage.{volume_type}"):
                continue
            for term in product.get("terms", {}).get("OnDemand", {}).values():
                for dimension in term.get("priceDimensions", {}).values():
                    if str(dimension.get("unit", "")).lower() != "gb-mo":
                        continue
                    try:
                        value = float(dimension.get("pricePerUnit", {}).get(SAVINGS_CURRENCY))
                    except (TypeError, ValueError):
                        continue
                    if value > 0:
                        prices.append(value)
        price = min(prices) if prices else None
    except Exception as err:  # noqa: BLE001 - estimates are optional
        logger.warning(f"no {volume_type} volume price in {region}: {err}")
        price = None
    try:
        if price:
            cache.set(key, price, PRICE_CACHE_SECONDS)
        else:
            cache.set(key, 0, PRICE_MISS_CACHE_SECONDS)
    except Exception:  # noqa: BLE001
        pass
    return price


def price_nodegroup(rh, region, nodegroup, overrides=None):
    """
    {"type", "rate", "source"} for one node of a node group as
    DescribeNodegroup returns it. An entry in `overrides` for an instance
    type (or for *) wins over AWS's price, source "override". A node group
    with several instance types is priced at the cheapest of them. A node
    group built from a launch template reports no instance types and gets no
    price unless * is overridden. Never raises.
    https://docs.aws.amazon.com/eks/latest/APIReference/API_Nodegroup.html
    """
    overrides = overrides or {}
    types = [t for t in (nodegroup.get("instanceTypes") or []) if t]
    best = {"type": types[0] if types else None, "rate": None, "source": None}
    for instance_type in types:
        if instance_type in overrides:
            rate, source = overrides[instance_type], "override"
        elif "*" in overrides:
            rate, source = overrides["*"], "override"
        else:
            rate, source = node_hourly_price(
                rh, region, instance_type, nodegroup.get("capacityType")
            )
        if rate is not None and (best["rate"] is None or rate < best["rate"]):
            best = {"type": instance_type, "rate": rate, "source": source}
    if not types and "*" in overrides:
        best = {"type": None, "rate": overrides["*"], "source": "override"}
    return best


# ---------------------------------------------------------------------------
# Power schedule: the savings ledger
# ---------------------------------------------------------------------------

class _SavingsBook:
    """
    The cluster's savings ledger during one run of the schedule. Each method
    logs and swallows its own failure: the ledger is bookkeeping, and a
    missing power_schedule_savings module, an unreadable value or a failed
    price lookup must never stop or fail a scheduled change.
    """

    def __init__(self, resource):
        self.resource = resource
        self.module = None
        self.ledger = None
        self.dirty = False
        self._pricing = None
        try:
            from shared_modules import power_schedule_savings

            self.module = power_schedule_savings
            values = resource.get_cf_values_as_dict()
            self.ledger = power_schedule_savings.load(values.get(SCHEDULE_SAVINGS_FIELD))
            self.overrides = parse_rate_overrides(values.get(SCHEDULE_RATES_FIELD))
            self.tz_name = schedule_times(resource)[2]
        except Exception as err:  # noqa: BLE001
            self.module = None
            logger.warning(f"power schedule savings are not being recorded: {err}")

    def _run(self, what, action):
        if self.module is None:
            return
        try:
            if action():
                self.dirty = True
        except Exception as err:  # noqa: BLE001
            logger.warning(f"power schedule savings: could not record {what}: {err}")

    def went_off(self, name, when, nodes, nodegroup):
        """Node group `name` is at zero because of the schedule, since `when`."""

        def action():
            if not nodes:
                return False
            if name in self.ledger["open"] and not self.module.is_closing(self.ledger, name):
                return False
            if self._pricing is None:
                self._pricing = cluster_handler_and_region(self.resource)
            price = price_nodegroup(self._pricing[0], self._pricing[1], nodegroup, self.overrides)
            return self.module.open_window(
                self.ledger, name, when, nodes, price["type"], price["rate"], price["source"]
            )

        self._run(f"{name} off", action)

    def restoring(self, name, when):
        """The node group's restore was requested at `when`: the window ends there."""
        self._run(f"{name} restoring", lambda: self.module.mark_closing(self.ledger, name, when))

    def restored(self, name):
        """The restore finished: count the window."""

        def action():
            if name not in self.ledger["open"]:
                return False
            self.module.close_window(self.ledger, name, self.tz_name)
            return True

        self._run(f"{name} restored", action)

    def not_held(self, name):
        """
        The node group has nodes again without a restore from this run. When
        an earlier run requested the restore the window counts up to that
        request; otherwise someone scaled it up by hand at an unknown time,
        and the window is dropped rather than guessed at.
        """

        def action():
            if name not in self.ledger["open"]:
                return False
            credit = self.module.is_closing(self.ledger, name)
            self.module.close_window(self.ledger, name, self.tz_name, credit=credit)
            return True

        self._run(f"{name} not held", action)

    def keep_only(self, names):
        """Drop windows of node groups that no longer exist."""

        def action():
            gone = [name for name in self.ledger["open"] if name not in names]
            for name in gone:
                self.module.close_window(self.ledger, name, self.tz_name, credit=False)
            return bool(gone)

        self._run("removed node groups", action)

    def save(self, when, applied=None):
        """
        Write the ledger when it changed. `applied` is "off" once every node
        group is at zero: what is then held off becomes the baseline the
        projection uses.
        """

        def action():
            if applied == "off" and self.ledger["open"]:
                groups = {
                    name: {key: entry.get(key) for key in ("nodes", "type", "rate", "source")}
                    for name, entry in self.ledger["open"].items()
                }
                self.module.set_baseline(self.ledger, groups, when)
                self.dirty = True
            if not self.dirty:
                return False
            self.module.prune(self.ledger)
            _store(self.resource, **{SCHEDULE_SAVINGS_FIELD: self.module.dump(self.ledger)})
            self.dirty = False
            return False

        self._run("the ledger", action)


def _not_held_nodegroups(cluster_resource):
    """
    Names of node groups the schedule cannot be holding at zero, from the
    cluster's sub-resources: those showing a desired size above zero, and
    those whose only records are no longer active (the node group was
    deleted). A node group with no sub-resource at all is not named.
    """
    running, active, retired = set(), set(), set()
    for sub_resource in Resource.objects.filter(
        parent_resource=cluster_resource, resource_type__name=NODEGROUP_RESOURCE_TYPE
    ):
        if sub_resource.lifecycle != "ACTIVE":
            retired.add(sub_resource.name)
            continue
        active.add(sub_resource.name)
        try:
            desired = int(sub_resource.get_cf_values_as_dict().get("eks_nodegroup_desired_size") or 0)
        except (TypeError, ValueError):
            continue
        if desired > 0:
            running.add(sub_resource.name)
    return running | (retired - active)


def current_baseline(cluster_resource):
    """
    {node group: {"nodes", "type", "rate", "source"}} of what runs now, read
    from AWS and priced, for a cluster the schedule has not turned off yet.
    Node groups set to always on are left out: the schedule never stops them.
    Kept in CloudBolt's cache for an hour. Raises when AWS cannot be read.
    """
    from django.core.cache import cache

    rates_text = str(cluster_resource.get_cf_values_as_dict().get(SCHEDULE_RATES_FIELD) or "")
    # The rates are part of the key, so a changed override shows at once.
    key = f"eks_schedule_baseline:{cluster_resource.id}:{zlib.crc32(rates_text.encode())}"
    try:
        cached = cache.get(key)
    except Exception:  # noqa: BLE001
        cached = None
    if cached is not None:
        return cached
    rh, region = cluster_handler_and_region(cluster_resource)
    client = rh.get_boto3_client(region, "eks")
    cluster = cluster_name(cluster_resource)
    overrides = parse_rate_overrides(rates_text)
    groups = {}
    for name in list_nodegroups(client, cluster):
        nodegroup = client.describe_nodegroup(clusterName=cluster, nodegroupName=name)["nodegroup"]
        nodes = int(nodegroup.get("scalingConfig", {}).get("desiredSize") or 0)
        if nodegroup_policy(cluster_resource, name) == cluster_power_schedule.POLICY_ALWAYS_ON:
            continue
        if nodes > 0:
            groups[name] = dict(price_nodegroup(rh, region, nodegroup, overrides), nodes=nodes)
    try:
        cache.set(key, groups, 3600)
    except Exception:  # noqa: BLE001
        pass
    return groups


def savings_report(cluster_resource, now_utc=None, lookahead_days=30):
    """
    What the power schedule has saved and is set to save, for a UI; never
    raises. Keys: available (False when the power_schedule_savings module is
    missing or the ledger could not be read), currency, amount and
    month_amount (to date and this calendar month in the schedule's zone),
    node_hours, unpriced_node_hours, first_day (ISO date or None), series
    ([(ISO date, cumulative amount)] to today), hourly (what an hour off
    avoids), unpriced_nodes, monthly_projection, projected ([(ISO date,
    cumulative amount)] from today ahead; empty without a schedule that has
    both on and off times), groups ([{"name", "nodes", "type", "rate",
    "source"}] the projection is built on), groups_from ("held" while the
    schedule holds them at zero, "last_off" for the sizes at the last
    scheduled off, "live" for what runs now, None when unknown), always_on
    (names left out of groups because they are set to always on now).
    """
    report = {
        "available": False,
        "currency": SAVINGS_CURRENCY,
        "amount": 0.0,
        "month_amount": 0.0,
        "node_hours": 0.0,
        "unpriced_node_hours": 0.0,
        "first_day": None,
        "series": [],
        "hourly": 0.0,
        "unpriced_nodes": 0,
        "monthly_projection": 0.0,
        "projected": [],
        "groups": [],
        "groups_from": None,
        "always_on": [],
    }
    try:
        from shared_modules import power_schedule_savings as savings

        now_utc = now_utc or datetime.now(timezone.utc)
        values = cluster_resource.get_cf_values_as_dict()
        ledger = savings.load(values.get(SCHEDULE_SAVINGS_FIELD))
        on_times, off_times, tz_name = schedule_times(cluster_resource)
        try:
            today = now_utc.astimezone(ZoneInfo(tz_name)).date() if tz_name else now_utc.date()
        except Exception:  # noqa: BLE001 - an unknown zone name
            today = now_utc.date()
        view = savings.accrued(ledger, now_utc, tz_name, _not_held_nodegroups(cluster_resource))
        totals = savings.summary(view, today)
        report.update(
            available=True,
            amount=totals["amount"],
            month_amount=totals["month_amount"],
            node_hours=totals["node_hours"],
            unpriced_node_hours=totals["unpriced_node_hours"],
            first_day=totals["first_day"],
            series=totals["series"],
        )
    except Exception as err:  # noqa: BLE001 - a report must not break a page
        logger.warning(f"power schedule savings unavailable: {err}")
        return report

    try:
        held = {n: e for n, e in ledger["open"].items() if not savings.is_closing(ledger, n)}
        groups, groups_from = {}, None
        if values.get(SCHEDULE_STATE_FIELD) == "off" and held:
            groups, groups_from = held, "held"
        elif (ledger.get("baseline") or {}).get("groups"):
            groups, groups_from = ledger["baseline"]["groups"], "last_off"
        elif tz_name:
            groups, groups_from = current_baseline(cluster_resource), "live"
        # A node group set to always on since those sizes were recorded is no
        # longer stopped, so it saves nothing from here on.
        try:
            always_on = {
                name
                for name, policy in nodegroup_policies(cluster_resource).items()
                if policy == cluster_power_schedule.POLICY_ALWAYS_ON
            }
        except Exception:  # noqa: BLE001 - the projection then counts every group
            always_on = set()
        report["always_on"] = sorted(name for name in groups if name in always_on)
        groups = {name: entry for name, entry in groups.items() if name not in always_on}
        hourly, unpriced_nodes = savings.hourly_amount(groups)
        off_hours = savings.off_hours_by_weekday(on_times, off_times) if tz_name else [0.0] * 7
        report.update(
            hourly=hourly,
            unpriced_nodes=unpriced_nodes,
            monthly_projection=savings.monthly_projection(off_hours, hourly),
            groups=[
                {
                    "name": name,
                    "nodes": int(entry.get("nodes") or 0),
                    "type": entry.get("type"),
                    "rate": entry.get("rate"),
                    "source": entry.get("source"),
                }
                for name, entry in sorted(groups.items())
            ],
            groups_from=groups_from if groups else None,
        )
        if hourly > 0 and sum(off_hours) > 0:
            report["projected"] = savings.projection(
                off_hours, hourly, totals["amount"], today, lookahead_days
            )
    except Exception as err:  # noqa: BLE001 - the measured figures still stand
        logger.warning(f"power schedule projection unavailable: {err}")
    return report


def _saved_desired(saved, name):
    """The desired size saved for a node group, or None when the entry is not the dict the engine writes."""
    entry = saved.get(name)
    return entry.get("desired") if isinstance(entry, dict) else None


def _refresh_quietly(cluster_resource, name, nodegroup, progress):
    """Refresh the node group's sub-resource; a failure is logged, never raised."""
    try:
        refresh_nodegroup_subresource(cluster_resource, name, nodegroup, progress)
    except Exception as err:  # noqa: BLE001
        logger.warning(f"could not refresh the sub-resource of node group {name}: {err}")


def _blank_result(cluster, action="none", boundary=None):
    return {
        "cluster": cluster,
        "action": action,
        "boundary": boundary,
        "changed": [],
        "skipped": [],
        "waiting": [],
        "errors": [],
        "kept_on": [],
    }


def _new_plan(cluster_resource, now_utc):
    """An empty plan for finish_power_schedules; its result has action "none"."""
    return {
        "resource": cluster_resource,
        "result": _blank_result(cluster_name(cluster_resource)),
        "pending": [],
        "client": None,
        "saved": {},
        "names": [],
        "prepare_failed": False,
        "stamp": None,
        "kind": None,
        "when": None,
        "now": now_utc,
        "book": None,
    }


def _plan_book(plan):
    """The plan's savings ledger, opened on first use."""
    if plan["book"] is None:
        plan["book"] = _SavingsBook(plan["resource"])
    return plan["book"]


def _save_book(plan):
    """Write the plan's savings ledger when one was opened and changed."""
    if plan.get("book") is not None:
        plan["book"].save(plan["now"])


def start_power_schedule(cluster_resource, now_utc, progress=None, max_age=MAX_BOUNDARY_AGE):
    """
    Phase one for a cluster: decide whether its latest scheduled transition is
    due and, when it is, issue UpdateNodegroupConfig for every node group that
    needs it without waiting. Returns a plan for finish_power_schedules; its
    plan["result"] is final when nothing was due.

    Due means the transition is at most `max_age` old and differs from the
    eks_schedule_last_applied stamp. "off": a node group at desired 0 is done;
    otherwise its minSize and desiredSize are saved and it is set to 0 with
    maxSize unchanged. "on": a node group with saved sizes at desired 0 is set
    back to them (desired capped at maxSize); one with saved sizes already
    above 0 is done and its saved entry is cleared; one without saved sizes is
    left alone. A node group whose power schedule policy is always_on is
    never scaled down at an "off": it is listed in result["kept_on"], gets no
    saved entry, and the line naming it goes to the job log.
    Independently of any transition, every call first restores each node group
    that has a saved entry, is at desired 0 and is now always on (see
    _start_restores), so a policy change made while the schedule held it takes
    effect on the next run; result["action"] is "restore" when that is all
    that happened.
    https://docs.aws.amazon.com/eks/latest/APIReference/API_UpdateNodegroupConfig.html

    Each node group's off window is recorded in the savings ledger as the
    changes are seen (plan["book"]); that bookkeeping never fails a change.
    """
    progress = progress or set_progress
    plan = _new_plan(cluster_resource, now_utc)
    result = plan["result"]
    cluster = result["cluster"]
    found = schedule_boundary(cluster_resource, now_utc)
    due = False
    kind = None
    if found is not None:
        kind, when = found
        stamp = _iso(when)
        result["boundary"] = stamp
        due = now_utc - when <= max_age and (
            cluster_resource.get_cf_values_as_dict().get(SCHEDULE_LAST_APPLIED_FIELD) != stamp
        )
        if due:
            result["action"] = kind
            plan.update(stamp=stamp, kind=kind, when=when)

    # On every pass, whether or not a transition is due: a node group that was
    # held at zero and is now always on is restored at once.
    try:
        restored = _start_restores(plan, progress=progress)
    except Exception as err:  # noqa: BLE001 - must not skip a due off or on
        restored = set()
        result["errors"].append(f"{cluster}: could not restore always-on node groups: {err}")
    if result["action"] == "none" and (plan["pending"] or result["errors"]):
        result["action"] = "restore"
    if not due:
        _save_book(plan)
        return plan
    if not _prepare_plan(plan):
        _save_book(plan)
        return plan
    client = plan["client"]
    saved = plan["saved"]
    book = _plan_book(plan)
    book.keep_only(plan["names"])

    for name in plan["names"]:
        if name in restored:
            continue
        try:
            if kind == "off" and nodegroup_policy(cluster_resource, name) == cluster_power_schedule.POLICY_ALWAYS_ON:
                result["kept_on"].append(name)
                continue
            nodegroup = client.describe_nodegroup(clusterName=cluster, nodegroupName=name)["nodegroup"]
            scaling = nodegroup.get("scalingConfig", {})
            minimum = int(scaling.get("minSize") or 0)
            maximum = int(scaling.get("maxSize") or 1)
            desired = int(scaling.get("desiredSize") or 0)
            if kind == "off":
                if desired == 0:
                    if name in saved:
                        # An earlier run asked for zero and it has now happened.
                        _refresh_quietly(cluster_resource, name, nodegroup, progress)
                        book.went_off(name, now_utc, _saved_desired(saved, name), nodegroup)
                    result["skipped"].append(name)
                    continue
                # It has nodes, so any window still on the books ended at an
                # unknown time (an "on" that never ran, a scale-up by hand):
                # settle it before this off starts a new one.
                book.not_held(name)
                saved[name] = {"min": minimum, "desired": desired}
                _store(cluster_resource, **{SCHEDULE_SAVED_SIZES_FIELD: json.dumps(saved)})
                target = {"minSize": 0, "maxSize": maximum, "desiredSize": 0}
            else:
                memo = saved.get(name)
                if memo is None:
                    book.not_held(name)
                    result["skipped"].append(name)
                    continue
                if desired > 0:
                    saved.pop(name, None)
                    _store(cluster_resource, **{SCHEDULE_SAVED_SIZES_FIELD: json.dumps(saved)})
                    _refresh_quietly(cluster_resource, name, nodegroup, progress)
                    book.not_held(name)
                    result["skipped"].append(name)
                    continue
                target = _restore_target(memo, maximum)
            progress(f"Scaling node group {name} on {cluster} to {target['desiredSize']} node(s)")
            update = client.update_nodegroup_config(
                clusterName=cluster, nodegroupName=name, scalingConfig=target
            )["update"]
            plan["pending"].append({"name": name, "update": update})
            if kind == "on":
                book.restoring(name, now_utc)
        except ClientError as err:
            code = err.response.get("Error", {}).get("Code", "")
            note = "has an update in progress" if code == "ResourceInUseException" else "was refused"
            result["errors"].append(f"{cluster}/{name} {note}: {err}")
        except Exception as err:  # noqa: BLE001 - one node group must not stop the others
            result["errors"].append(f"{cluster}/{name}: {err}")
    if result["kept_on"]:
        progress(
            f"Node group(s) {', '.join(result['kept_on'])} on {cluster} stay on in off hours "
            "(power schedule policy: always on)"
        )
    _save_book(plan)
    return plan


def _restore_target(memo, maximum):
    """The scalingConfig that puts a node group back to its saved sizes, desired capped at maxSize."""
    want = min(int(memo["desired"]), maximum)
    return {"minSize": min(int(memo["min"]), want), "maxSize": maximum, "desiredSize": want}


def _prepare_plan(plan):
    """
    List the cluster's node groups once for a plan and set plan["client"],
    plan["names"] and plan["saved"] (the saved sizes of node groups AWS still
    has). Returns False, with the error recorded once, when that fails.
    """
    if plan["client"] is not None:
        return True
    if plan["prepare_failed"]:
        return False
    cluster = plan["result"]["cluster"]
    try:
        client = get_eks_client(plan["resource"])
        names = list_nodegroups(client, cluster)
    except Exception as err:  # noqa: BLE001 - reported, retried on the next run
        plan["prepare_failed"] = True
        plan["result"]["errors"].append(f"{cluster}: could not list node groups: {err}")
        return False
    plan["client"] = client
    plan["names"] = names
    plan["saved"] = {k: v for k, v in _saved_sizes(plan["resource"]).items() if k in names}
    return True


def _start_restores(plan, only=None, progress=None):
    """
    Restore the node groups the power schedule holds at zero (they have a saved
    size) that are now set to always on, or only those named in `only`: each
    one at desired 0 gets UpdateNodegroupConfig back to its saved sizes and is
    added to plan["pending"] marked "restore"; one already above 0 just has its
    saved entry dropped. Costs no AWS call when no saved size is on an always-on
    node group. Returns the set of node group names handled.
    https://docs.aws.amazon.com/eks/latest/APIReference/API_UpdateNodegroupConfig.html
    """
    progress = progress or set_progress
    cluster_resource, result = plan["resource"], plan["result"]
    cluster = result["cluster"]
    held = [
        name
        for name in _saved_sizes(cluster_resource)
        if (only is None or name in only)
        and nodegroup_policy(cluster_resource, name) == cluster_power_schedule.POLICY_ALWAYS_ON
    ]
    handled = set()
    if not held or not _prepare_plan(plan):
        return handled
    client = plan["client"]
    for name in sorted(held):
        if name not in plan["names"]:
            continue
        handled.add(name)
        try:
            nodegroup = client.describe_nodegroup(clusterName=cluster, nodegroupName=name)["nodegroup"]
            scaling = nodegroup.get("scalingConfig", {})
            maximum = int(scaling.get("maxSize") or 1)
            desired = int(scaling.get("desiredSize") or 0)
            if desired > 0:
                plan["saved"].pop(name, None)
                _store(cluster_resource, **{SCHEDULE_SAVED_SIZES_FIELD: json.dumps(plan["saved"])})
                _plan_book(plan).not_held(name)
                continue
            target = _restore_target(plan["saved"][name], maximum)
            progress(
                f"Node group {name} on {cluster} is set to stay on: restoring it to "
                f"{target['desiredSize']} node(s)"
            )
            update = client.update_nodegroup_config(
                clusterName=cluster, nodegroupName=name, scalingConfig=target
            )["update"]
            plan["pending"].append({"name": name, "update": update, "restore": True})
            _plan_book(plan).restoring(name, plan["now"])
        except ClientError as err:
            code = err.response.get("Error", {}).get("Code", "")
            note = "has an update in progress" if code == "ResourceInUseException" else "was refused"
            result["errors"].append(f"{cluster}/{name} {note}: {err}")
        except Exception as err:  # noqa: BLE001 - one node group must not stop the others
            result["errors"].append(f"{cluster}/{name}: {err}")
    return handled


def restore_held_nodegroups(cluster_resource, names=None, progress=None, timeout=900):
    """
    Restore, now, the node groups the power schedule holds at zero that are set
    to always on (only `names` when given), waiting up to `timeout` seconds for
    AWS. The recurring job does the same on every run; this is for a policy
    change that should not wait for it. Returns the result dict {"cluster",
    "action", "boundary", "changed", "skipped", "waiting", "errors", "kept_on"}:
    "changed" lists the node groups restored, and is empty with no errors when
    nothing was held.
    """
    plan = _new_plan(cluster_resource, datetime.now(timezone.utc))
    _start_restores(plan, only=set(names) if names else None, progress=progress)
    if plan["pending"]:
        plan["result"]["action"] = "restore"
    return finish_power_schedules([plan], timeout, progress)[0]


def finish_power_schedules(
    plans, timeout=480, progress=None, poll_seconds=SCALE_POLL_SECONDS, max_age=MAX_BOUNDARY_AGE
):
    """
    Phase two for every plan from start_power_schedule: one poll loop over all
    issued updates (DescribeUpdate) with a single deadline of `timeout`
    seconds for the whole run. Completed updates refresh the node group
    sub-resource (and, for "on" or a restore, clear its saved sizes). A cluster is stamped
    as applied only when none of its node groups failed or is still scaling.
    Each plan's savings ledger is written last.
    A failure is an error; an update still running at the deadline is listed
    under "waiting" (checked on the next run) and becomes an error only when
    the next run, 15 minutes later, would fall outside max_age.
    https://docs.aws.amazon.com/eks/latest/APIReference/API_DescribeUpdate.html
    Returns the per-cluster result dicts: {"cluster", "action", "boundary",
    "changed", "skipped", "waiting", "errors", "kept_on"}.
    """
    progress = progress or set_progress
    started = time.time()
    deadline = started + timeout
    live = [(p, item) for p in plans for item in p["pending"]]
    while live:
        still = []
        for plan, item in live:
            name, result = item["name"], plan["result"]
            cluster = result["cluster"]
            try:
                update = plan["client"].describe_update(
                    name=cluster, nodegroupName=name, updateId=item["update"]["id"]
                )["update"]
            except Exception as err:  # noqa: BLE001
                result["errors"].append(f"{cluster}/{name}: could not read update status: {err}")
                continue
            if update["status"] == "InProgress":
                still.append((plan, item))
                continue
            if update["status"] != "Successful":
                detail = "; ".join(
                    f"{e.get('errorCode')}: {e.get('errorMessage')}" for e in update.get("errors", [])
                )
                result["errors"].append(
                    f"{cluster}/{name} update finished with status {update['status']}"
                    + (f": {detail}" if detail else "")
                )
                continue
            try:
                nodegroup = plan["client"].describe_nodegroup(
                    clusterName=cluster, nodegroupName=name
                )["nodegroup"]
                refresh_nodegroup_subresource(plan["resource"], name, nodegroup, progress)
                book = plan.get("book")
                if plan["kind"] == "on" or item.get("restore"):
                    plan["saved"].pop(name, None)
                    _store(plan["resource"], **{SCHEDULE_SAVED_SIZES_FIELD: json.dumps(plan["saved"])})
                    if book is not None:
                        book.restored(name)
                elif book is not None:
                    # Counted from when the nodes are gone, not from the request.
                    book.went_off(
                        name,
                        datetime.now(timezone.utc),
                        _saved_desired(plan["saved"], name),
                        nodegroup,
                    )
                result["changed"].append(name)
            except Exception as err:  # noqa: BLE001
                result["errors"].append(f"{cluster}/{name}: {err}")
        live = still
        if live:
            if time.time() >= deadline:
                break
            progress(f"{len(live)} node group update(s) still in progress", increment_tasks=1)
            time.sleep(poll_seconds)

    elapsed = timedelta(seconds=time.time() - started)
    for plan, item in live:
        result = plan["result"]
        # The next run is 15 minutes after this one started.
        next_run = plan["now"] + elapsed + timedelta(seconds=900)
        text = f"{result['cluster']}/{item['name']} is still scaling, will be checked on the next run"
        if plan["when"] is not None and next_run - plan["when"] > max_age:
            result["errors"].append(text + ", but its 60-minute window closes first")
        else:
            result["waiting"].append(item["name"])

    results = []
    for plan in plans:
        result = plan["result"]
        applied = bool(plan["kind"] and not result["errors"] and not result["waiting"])
        if applied:
            _store(
                plan["resource"],
                **{
                    SCHEDULE_STATE_FIELD: plan["kind"],
                    SCHEDULE_LAST_APPLIED_FIELD: plan["stamp"],
                    SCHEDULE_SAVED_SIZES_FIELD: json.dumps(plan["saved"]),
                },
            )
        if plan.get("book") is not None:
            plan["book"].save(plan["now"], plan["kind"] if applied else None)
        results.append(result)
    return results


def apply_power_schedule(
    cluster_resource, now_utc, progress=None, timeout=600, max_age=MAX_BOUNDARY_AGE
):
    """
    Both phases for one cluster (start_power_schedule, then
    finish_power_schedules with a `timeout` second deadline); returns its
    result dict {"cluster", "action", "boundary", "changed", "skipped",
    "waiting", "errors", "kept_on"}, action "none" when nothing was due. The recurring
    job runs the phases itself so every cluster shares one wait.
    """
    plan = start_power_schedule(cluster_resource, now_utc, progress, max_age)
    return finish_power_schedules([plan], timeout, progress, max_age=max_age)[0]


def power_schedule_status(cluster_resource, now_utc=None):
    """
    What a UI shows about the cluster's power schedule; never raises. Keys:
    has_schedule, timezone, state, last_applied, next_action, next_time_utc
    (ISO UTC), saved_sizes ({node group: {"min", "desired"}}), engine_enabled
    (True or False for whether the RECURRING_JOB_NAME recurring job exists and
    is enabled; None when that lookup itself failed).
    """
    status = {
        "has_schedule": False,
        "timezone": None,
        "state": None,
        "last_applied": None,
        "next_action": None,
        "next_time_utc": None,
        "saved_sizes": {},
        "engine_enabled": None,
    }
    try:
        now_utc = now_utc or datetime.now(timezone.utc)
        values = cluster_resource.get_cf_values_as_dict()
        on_times, off_times, tz_name = schedule_times(cluster_resource)
        status["has_schedule"] = bool(tz_name)
        status["timezone"] = tz_name
        status["state"] = values.get(SCHEDULE_STATE_FIELD) or None
        status["last_applied"] = values.get(SCHEDULE_LAST_APPLIED_FIELD) or None
        status["saved_sizes"] = _saved_sizes(cluster_resource)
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
