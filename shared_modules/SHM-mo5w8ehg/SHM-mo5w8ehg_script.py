"""
AI RAG Sandbox: shared code for the blueprint, its resource actions and its
Sandbox tab.

Two halves:

* The guest stack, which is cloud-agnostic. A bash script installs an
  open-source RAG stack with Docker Compose on any GPU host that has the
  NVIDIA driver, Docker and the NVIDIA Container Toolkit: Ollama (model
  endpoint), Qdrant (vector store), Open WebUI (chat, chunking and
  embedding) and a control script (ctl.py) that bootstraps accounts and
  ingests documents from an S3-compatible bucket. CloudBolt runs it with
  Server.execute_script, so the same script works over AWS SSM, VMware Tools
  or SSH. Every image is pinned so a site can mirror it for an air gap.

* The AWS plumbing around one sandbox: the document bucket, the instance's
  IAM role and profile, the security group, the GPU instance type change,
  the quota check and the teardown with its orphan check. All AWS calls go
  through the server's resource handler (rh.get_boto3_client), which carries
  CloudBolt's credentials and proxy settings.

Every AWS object the sandbox creates carries the tag TAG_KEY = the
Resource's global id, which the teardown queries to prove nothing is left.

Nothing in this module may contain a template-variable opening (two
consecutive opening braces): CloudBolt renders plug-in source through its
template engine.
"""
import base64
import datetime
import json
import re
import secrets
import string
import time

from botocore.exceptions import BotoCoreError, ClientError

from infrastructure.models import CustomField
from utilities.logger import ThreadLogger

logger = ThreadLogger(__name__)

# ---------------------------------------------------------------------------
# Catalog and pinned versions
# ---------------------------------------------------------------------------

TAG_KEY = "cloudbolt-rag-sandbox"
NAME_PREFIX = "cb-rag-"

# Pinned images. Bump on purpose, and mirror these exact tags for an air gap.
# https://github.com/ollama/ollama/releases
# https://github.com/qdrant/qdrant/releases
# https://github.com/open-webui/open-webui/releases
IMAGES = {
    "ollama": "ollama/ollama:0.40.19",
    "qdrant": "qdrant/qdrant:v1.20.3",
    "open-webui": "ghcr.io/open-webui/open-webui:v0.13.5",
}
STACK_VERSIONS = "Ollama 0.40.19, Qdrant 1.20.3, Open WebUI 0.13.5"

EMBEDDING_MODEL = "nomic-embed-text"
DEFAULT_CHAT_MODEL = "llama3.2:3b"
ASSISTANT_ID = "rag-sandbox-assistant"
ASSISTANT_NAME = "Sandbox Assistant"
KB_NAME = "Sandbox documents"
WEBUI_PORT = 80

# GPU sizes the sandbox offers. vCPUs count against the EC2 quota
# "Running On-Demand G and VT instances" (L-DB2E81BA), which is measured in
# vCPUs. https://docs.aws.amazon.com/ec2/latest/instancetypes/ac.html
GPU_TYPES = {
    "g4dn.xlarge": {"vcpus": 4, "gpus": 1, "gpu": "T4", "label": "1x NVIDIA T4 (16 GB)"},
    "g6.xlarge": {"vcpus": 4, "gpus": 1, "gpu": "L4", "label": "1x NVIDIA L4 (24 GB)"},
    "g6.12xlarge": {"vcpus": 48, "gpus": 4, "gpu": "L4", "label": "4x NVIDIA L4 (96 GB)"},
}
G_QUOTA_CODE = "L-DB2E81BA"

# Resource parameters this content writes. (name, label, type, description)
CUSTOM_FIELDS = [
    ("rag_chat_url", "Chat URL", "URL", "Open WebUI address for this sandbox."),
    ("rag_api_url", "OpenAI-compatible endpoint", "STR", "Base URL of the sandbox's OpenAI-compatible API; authenticate with an API key from Open WebUI."),
    ("rag_chat_model", "Chat model", "STR", "Ollama model the Sandbox Assistant answers with."),
    ("rag_embedding_model", "Embedding model", "STR", "Ollama model that embeds document chunks."),
    ("rag_allowed_cidr", "Allowed network", "STR", "CIDR allowed to reach the sandbox's chat UI."),
    ("rag_bucket", "Document bucket", "STR", "S3 bucket the ingestion job reads documents from."),
    ("rag_region", "AWS region", "STR", "Region of the sandbox's AWS objects."),
    ("rag_security_group_id", "Sandbox security group", "STR", "Security group that opens the chat UI to the allowed network."),
    ("rag_iam_role", "Sandbox IAM role", "STR", "IAM role and instance profile that let the instance read its bucket."),
    ("rag_gpu_type", "GPU size", "STR", "EC2 instance type of the sandbox."),
    ("rag_gpu_summary", "GPUs", "STR", "GPUs nvidia-smi reports on the sandbox."),
    ("rag_doc_count", "Documents", "INT", "Documents in the sandbox's knowledge base."),
    ("rag_chunk_count", "Chunks", "INT", "Embedded chunks in Qdrant for the knowledge base."),
    ("rag_ingest_status", "Ingestion status", "STR", "Result of the last ingestion run."),
    ("rag_ingest_at", "Last ingestion", "STR", "UTC time of the last ingestion run."),
    ("rag_owner_email", "Sandbox sign-in", "STR", "Open WebUI account created for the sandbox owner."),
    ("rag_owner_password", "Initial password", "PWD", "Initial Open WebUI password of the sandbox owner."),
    ("rag_users", "Sandbox users", "TXT", "Open WebUI accounts on the sandbox, one per line."),
    ("rag_stack_versions", "Stack versions", "STR", "Pinned versions of the sandbox's containers."),
]


class SandboxError(Exception):
    """A sandbox operation failed with a message fit for the job output."""


def ensure_custom_fields():
    """Create the resource parameters this content writes. Idempotent."""
    for name, label, cf_type, description in CUSTOM_FIELDS:
        cf, created = CustomField.objects.get_or_create(
            name=name,
            defaults=dict(label=label, type=cf_type, description=description, show_on_servers=False),
        )
        if not created and (cf.label != label or cf.description != description):
            cf.label, cf.description = label, description
            cf.save()


def cfv(resource, name, default=None):
    value = resource.get_value_for_custom_field(name) if resource is not None else None
    return default if value in (None, "") else value


def utc_now():
    return datetime.datetime.now(datetime.timezone.utc)


def random_password(length=20):
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


# ---------------------------------------------------------------------------
# Sandbox context: the resource, its server and AWS clients
# ---------------------------------------------------------------------------

class Sandbox:
    """One sandbox Resource with its EC2 server and AWS clients."""

    def __init__(self, resource, server=None):
        self.resource = resource
        self.server = server or sandbox_server(resource)
        if self.server is None:
            raise SandboxError("The sandbox has no active server.")
        handler = self.server.resource_handler
        self.rh = handler.cast() if handler is not None else None
        if self.rh is None or not hasattr(self.rh, "get_boto3_client"):
            raise SandboxError("The sandbox server %s is not on an AWS resource handler." % self.server.hostname)
        info = getattr(self.server, "ec2serverinfo", None)
        self.instance_id = getattr(info, "instance_id", None)
        # A server whose instance never launched has no EC2 details; fall back
        # to its aws_region parameter, its environment's region, then the resource.
        environment = getattr(self.server, "environment", None)
        self.region = (
            getattr(info, "ec2_region", None)
            or self.server.get_value_for_custom_field("aws_region")
            or getattr(environment, "aws_region", None)
            or cfv(resource, "rag_region")
        )
        if not self.region:
            raise SandboxError("Cannot tell the AWS region of server %s." % self.server.hostname)
        self.tag_value = resource.global_id
        self.name = NAME_PREFIX + resource.global_id.lower()
        self._clients = {}

    def client(self, service):
        if service not in self._clients:
            self._clients[service] = self.rh.get_boto3_client(self.region, service)
        return self._clients[service]

    @property
    def ec2(self):
        return self.client("ec2")

    def tags(self, extra_name=None):
        return [
            {"Key": TAG_KEY, "Value": self.tag_value},
            {"Key": "Name", "Value": extra_name or self.name},
        ]

    def instance(self):
        resp = self.ec2.describe_instances(InstanceIds=[self.instance_id])
        return resp["Reservations"][0]["Instances"][0]

    def account_id(self):
        return self.client("sts").get_caller_identity()["Account"]

    def bucket_name(self):
        stored = cfv(self.resource, "rag_bucket")
        if stored:
            return stored
        # Bucket names are global: 3-63 lowercase letters, digits and hyphens.
        # https://docs.aws.amazon.com/AmazonS3/latest/userguide/bucketnamingrules.html
        return (self.name + "-" + self.account_id())[:63]


def sandbox_server(resource):
    """The sandbox's active server, or None."""
    if resource is None:
        return None
    return resource.server_set.filter(status="ACTIVE").order_by("id").first()


# ---------------------------------------------------------------------------
# AWS objects around the instance
# ---------------------------------------------------------------------------

def ensure_bucket(sb):
    """Create the private, encrypted document bucket. Idempotent.

    https://docs.aws.amazon.com/AmazonS3/latest/API/API_CreateBucket.html
    https://docs.aws.amazon.com/AmazonS3/latest/API/API_PutPublicAccessBlock.html
    """
    s3 = sb.client("s3")
    bucket = sb.bucket_name()
    try:
        s3.head_bucket(Bucket=bucket)
        exists = True
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") not in ("404", "NoSuchBucket", "NotFound"):
            raise SandboxError("Cannot check bucket %s: %s" % (bucket, exc))
        exists = False
    if not exists:
        kwargs = {"Bucket": bucket}
        # us-east-1 refuses a LocationConstraint; every other region needs one.
        if sb.region != "us-east-1":
            kwargs["CreateBucketConfiguration"] = {"LocationConstraint": sb.region}
        s3.create_bucket(**kwargs)
    s3.put_public_access_block(
        Bucket=bucket,
        PublicAccessBlockConfiguration={
            "BlockPublicAcls": True,
            "IgnorePublicAcls": True,
            "BlockPublicPolicy": True,
            "RestrictPublicBuckets": True,
        },
    )
    s3.put_bucket_encryption(
        Bucket=bucket,
        ServerSideEncryptionConfiguration={
            "Rules": [{"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]
        },
    )
    s3.put_bucket_tagging(Bucket=bucket, Tagging={"TagSet": sb.tags(bucket)})
    return bucket


SSM_CORE_POLICY = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"


def ensure_role_and_profile(sb, bucket, progress=None):
    """IAM role + instance profile for the instance: the AWS-managed SSM core
    policy (so CloudBolt keeps running scripts once this profile replaces the
    environment's), and bucket access granted by a bucket policy that names
    this role. No inline role policy is written, so the handler needs only
    CreateRole/AttachRolePolicy and the instance-profile calls, and the
    bucket's grant disappears with the bucket.

    https://docs.aws.amazon.com/IAM/latest/APIReference/API_CreateRole.html
    https://docs.aws.amazon.com/IAM/latest/APIReference/API_CreateInstanceProfile.html
    https://docs.aws.amazon.com/AmazonS3/latest/API/API_PutBucketPolicy.html
    https://docs.aws.amazon.com/systems-manager/latest/userguide/setup-instance-permissions.html
    """
    iam = sb.client("iam")
    role = sb.name
    trust = {
        "Version": "2012-10-17",
        "Statement": [{
            "Effect": "Allow",
            "Principal": {"Service": "ec2.amazonaws.com"},
            "Action": "sts:AssumeRole",
        }],
    }
    try:
        role_arn = iam.create_role(
            RoleName=role,
            AssumeRolePolicyDocument=json.dumps(trust),
            Description="CloudBolt AI RAG Sandbox %s" % sb.tag_value,
            Tags=sb.tags(role),
        )["Role"]["Arn"]
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "EntityAlreadyExists":
            raise
        role_arn = iam.get_role(RoleName=role)["Role"]["Arn"]
    iam.attach_role_policy(RoleName=role, PolicyArn=SSM_CORE_POLICY)
    put_bucket_policy(sb, bucket, role_arn, progress)
    try:
        iam.create_instance_profile(InstanceProfileName=role, Tags=sb.tags(role))
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "EntityAlreadyExists":
            raise
    profile = iam.get_instance_profile(InstanceProfileName=role)["InstanceProfile"]
    if not any(r["RoleName"] == role for r in profile.get("Roles", [])):
        iam.add_role_to_instance_profile(InstanceProfileName=role, RoleName=role)
    return role, profile["Arn"]


def put_bucket_policy(sb, bucket, role_arn, progress=None):
    """Let only the sandbox role list, read and write the bucket. A new role
    can take a few seconds before S3 accepts it as a principal, so retry."""
    policy = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Sid": "SandboxRoleList",
                "Effect": "Allow",
                "Principal": {"AWS": role_arn},
                "Action": ["s3:ListBucket"],
                "Resource": "arn:aws:s3:::" + bucket,
            },
            {
                "Sid": "SandboxRoleObjects",
                "Effect": "Allow",
                "Principal": {"AWS": role_arn},
                "Action": ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"],
                "Resource": "arn:aws:s3:::" + bucket + "/*",
            },
        ],
    }
    s3 = sb.client("s3")
    last = None
    for _ in range(12):
        try:
            s3.put_bucket_policy(Bucket=bucket, Policy=json.dumps(policy))
            return
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "MalformedPolicy":
                raise
            last = exc
            if progress:
                progress("Waiting for the new role to be usable in the bucket policy...")
            time.sleep(5)
    raise SandboxError("S3 did not accept the sandbox role in the bucket policy: %s" % last)


def attach_profile(sb, profile_arn, progress=None):
    """Associate the profile with the instance, replacing one the environment set.

    A new profile can take seconds to become usable by EC2, so retry.
    https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_AssociateIamInstanceProfile.html
    https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_ReplaceIamInstanceProfileAssociation.html
    """
    ec2 = sb.ec2
    last = None
    for _ in range(12):
        assocs = ec2.describe_iam_instance_profile_associations(
            Filters=[
                {"Name": "instance-id", "Values": [sb.instance_id]},
                {"Name": "state", "Values": ["associating", "associated"]},
            ]
        )["IamInstanceProfileAssociations"]
        try:
            if assocs:
                current = assocs[0]
                if current["IamInstanceProfile"]["Arn"] == profile_arn:
                    return "already attached"
                ec2.replace_iam_instance_profile_association(
                    IamInstanceProfile={"Arn": profile_arn}, AssociationId=current["AssociationId"]
                )
                return "replaced " + current["IamInstanceProfile"]["Arn"].split("/")[-1]
            ec2.associate_iam_instance_profile(
                IamInstanceProfile={"Arn": profile_arn}, InstanceId=sb.instance_id
            )
            return "attached"
        except ClientError as exc:
            last = exc
            if progress:
                progress("Instance profile not usable yet, retrying: %s" % exc.response["Error"]["Message"])
            time.sleep(10)
    raise SandboxError("Could not attach instance profile: %s" % last)


def ensure_security_group(sb, allowed_cidr):
    """Security group that opens the chat UI (TCP 80) to allowed_cidr, added to
    the instance next to the groups the environment gave it.

    https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_CreateSecurityGroup.html
    https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_ModifyInstanceAttribute.html
    """
    ec2 = sb.ec2
    inst = sb.instance()
    vpc_id = inst["VpcId"]
    found = ec2.describe_security_groups(
        Filters=[{"Name": "vpc-id", "Values": [vpc_id]}, {"Name": "group-name", "Values": [sb.name]}]
    )["SecurityGroups"]
    if found:
        group_id = found[0]["GroupId"]
    else:
        group_id = ec2.create_security_group(
            GroupName=sb.name,
            Description="CloudBolt AI RAG Sandbox %s chat UI" % sb.tag_value,
            VpcId=vpc_id,
            TagSpecifications=[{"ResourceType": "security-group", "Tags": sb.tags()}],
        )["GroupId"]
    try:
        ec2.authorize_security_group_ingress(
            GroupId=group_id,
            IpPermissions=[{
                "IpProtocol": "tcp",
                "FromPort": WEBUI_PORT,
                "ToPort": WEBUI_PORT,
                "IpRanges": [{"CidrIp": allowed_cidr, "Description": "Sandbox chat UI"}],
            }],
        )
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "InvalidPermission.Duplicate":
            raise
    groups = [g["GroupId"] for g in inst.get("SecurityGroups", [])]
    if group_id not in groups:
        ec2.modify_instance_attribute(InstanceId=sb.instance_id, Groups=groups + [group_id])
    return group_id


def tag_instance_and_volumes(sb):
    """Tag the instance and its EBS volumes so the orphan check can find them."""
    inst = sb.instance()
    ids = [sb.instance_id] + [
        m["Ebs"]["VolumeId"] for m in inst.get("BlockDeviceMappings", []) if "Ebs" in m
    ]
    sb.ec2.create_tags(Resources=ids, Tags=[{"Key": TAG_KEY, "Value": sb.tag_value}])
    return ids


# ---------------------------------------------------------------------------
# GPU size: quota, offering, change
# ---------------------------------------------------------------------------

def gpu_quota(sb):
    """(quota_vcpus, used_vcpus) for Running On-Demand G and VT instances,
    or (None, None) when the handler may not call servicequotas:GetServiceQuota.

    get_service_quota returns the applied value and raises NoSuchResource when
    the account never changed it; then the AWS default applies. Usage is the
    vCPU total of running and pending G and VT instances in the region.
    https://docs.aws.amazon.com/servicequotas/2019-06-24/apireference/API_GetServiceQuota.html
    https://docs.aws.amazon.com/ec2/latest/instancetypes/ec2-instance-quotas.html
    """
    sq = sb.client("service-quotas")
    try:
        quota = sq.get_service_quota(ServiceCode="ec2", QuotaCode=G_QUOTA_CODE)["Quota"]["Value"]
    except ClientError as exc:
        code = exc.response["Error"]["Code"]
        if code in ("AccessDeniedException", "AccessDenied"):
            # The handler may not read quotas; EC2 still enforces the quota
            # when the instance starts.
            return None, None
        if code != "NoSuchResourceException":
            raise
        quota = sq.get_aws_default_service_quota(ServiceCode="ec2", QuotaCode=G_QUOTA_CODE)["Quota"]["Value"]
    used = 0
    paginator = sb.ec2.get_paginator("describe_instances")
    pages = paginator.paginate(
        Filters=[{"Name": "instance-state-name", "Values": ["pending", "running"]}]
    )
    counts = {}
    for page in pages:
        for res in page["Reservations"]:
            for inst in res["Instances"]:
                itype = inst["InstanceType"]
                if inst.get("InstanceLifecycle") == "spot":
                    continue
                if itype.startswith("g") or itype.startswith("vt"):
                    counts[itype] = counts.get(itype, 0) + 1
    if counts:
        types = sb.ec2.describe_instance_types(InstanceTypes=list(counts))["InstanceTypes"]
        for t in types:
            used += t["VCpuInfo"]["DefaultVCpus"] * counts[t["InstanceType"]]
    return int(quota), int(used)


def offered_in_zone(sb, instance_type, zone):
    """Whether EC2 offers instance_type in the instance's availability zone.
    https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_DescribeInstanceTypeOfferings.html
    """
    resp = sb.ec2.describe_instance_type_offerings(
        LocationType="availability-zone",
        Filters=[
            {"Name": "instance-type", "Values": [instance_type]},
            {"Name": "location", "Values": [zone]},
        ],
    )
    return bool(resp.get("InstanceTypeOfferings"))


def check_gpu_change(sb, target):
    """Refuse a change that cannot start: unknown size, not offered in the zone,
    or over the vCPU quota. Returns (current_type, zone, quota note)."""
    if target not in GPU_TYPES:
        raise SandboxError("Unknown GPU size %s; choose one of %s." % (target, ", ".join(GPU_TYPES)))
    inst = sb.instance()
    current = inst["InstanceType"]
    zone = inst["Placement"]["AvailabilityZone"]
    if current == target:
        raise SandboxError("The sandbox already runs on %s." % target)
    if not offered_in_zone(sb, target, zone):
        raise SandboxError("%s is not offered in %s, the sandbox's availability zone." % (target, zone))
    quota, used = gpu_quota(sb)
    if quota is None:
        return current, zone, "quota not readable by the handler; EC2 checks it at start"
    running = inst["State"]["Name"] in ("pending", "running")
    current_vcpus = GPU_TYPES.get(current, {}).get("vcpus", 0) if running else 0
    need = used - current_vcpus + GPU_TYPES[target]["vcpus"]
    if need > quota:
        raise SandboxError(
            "%s needs %s vCPUs of the 'Running On-Demand G and VT instances' quota; "
            "%s of %s are in use (including this sandbox). Request a quota increase "
            "or choose a smaller size." % (target, GPU_TYPES[target]["vcpus"], used, quota)
        )
    return current, zone, "%s of %s G-instance vCPUs in use" % (used, quota)


def wait_for_ssm(sb, timeout=900):
    """Wait until the SSM agent reports Online, so CloudBolt can run scripts.
    https://docs.aws.amazon.com/systems-manager/latest/APIReference/API_DescribeInstanceInformation.html
    """
    ssm = sb.client("ssm")
    deadline = time.time() + timeout
    while time.time() < deadline:
        info = ssm.describe_instance_information(
            Filters=[{"Key": "InstanceIds", "Values": [sb.instance_id]}]
        )["InstanceInformationList"]
        if info and info[0].get("PingStatus") == "Online":
            return True
        time.sleep(15)
    return False


def change_instance_type(sb, target, progress):
    """Stop the instance, change its type, start it; on a failed start put the
    old type back and start that, then raise.

    https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/change-instance-type-of-ebs-backed-instance.html
    https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_ModifyInstanceAttribute.html
    """
    ec2 = sb.ec2
    current, zone, quota_note = check_gpu_change(sb, target)
    progress("Preflight passed (%s). Stopping %s (%s)..." % (quota_note, sb.instance_id, current))
    ec2.stop_instances(InstanceIds=[sb.instance_id])
    ec2.get_waiter("instance_stopped").wait(
        InstanceIds=[sb.instance_id], WaiterConfig={"Delay": 10, "MaxAttempts": 90}
    )
    progress("Changing instance type %s -> %s..." % (current, target))
    ec2.modify_instance_attribute(InstanceId=sb.instance_id, InstanceType={"Value": target})
    try:
        ec2.start_instances(InstanceIds=[sb.instance_id])
        ec2.get_waiter("instance_running").wait(
            InstanceIds=[sb.instance_id], WaiterConfig={"Delay": 10, "MaxAttempts": 60}
        )
    except (ClientError, BotoCoreError) as exc:
        progress("Start on %s failed (%s); restoring %s." % (target, exc, current))
        try:
            ec2.get_waiter("instance_stopped").wait(
                InstanceIds=[sb.instance_id], WaiterConfig={"Delay": 10, "MaxAttempts": 60}
            )
            ec2.modify_instance_attribute(InstanceId=sb.instance_id, InstanceType={"Value": current})
            ec2.start_instances(InstanceIds=[sb.instance_id])
            ec2.get_waiter("instance_running").wait(InstanceIds=[sb.instance_id])
        except (ClientError, BotoCoreError) as exc2:
            raise SandboxError("Start on %s failed (%s) and restoring %s failed: %s" % (target, exc, current, exc2))
        reason = str(exc).rstrip(".")
        if isinstance(exc, ClientError) and _code(exc) == "InsufficientInstanceCapacity":
            # Capacity is per zone and changes minute to minute; the instance's
            # subnet pins the zone, so the only remedies are a retry or another type.
            # https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/troubleshooting-launch.html#troubleshooting-launch-capacity
            reason = "AWS has no %s capacity in %s right now. Try again later or pick another size" % (target, zone)
        raise SandboxError("EC2 could not start the sandbox on %s: %s. It runs on %s again." % (target, reason, current))
    progress("Instance running on %s; waiting for the SSM agent..." % target)
    if not wait_for_ssm(sb):
        raise SandboxError("The instance runs on %s but the SSM agent did not come online in 15 minutes." % target)
    return current


# ---------------------------------------------------------------------------
# Teardown and the orphan check
# ---------------------------------------------------------------------------

def _code(exc):
    return exc.response.get("Error", {}).get("Code", "")


def terminate_instance(sb, progress):
    """Terminate the instance and wait, so its security group can be deleted.
    https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_TerminateInstances.html
    """
    try:
        sb.ec2.terminate_instances(InstanceIds=[sb.instance_id])
    except ClientError as exc:
        if _code(exc) != "InvalidInstanceID.NotFound":
            raise
        return "already gone"
    progress("Terminating %s..." % sb.instance_id)
    # Poll instead of the instance_terminated waiter, which gives up at once
    # on an instance that is still stopping (for example mid-resize).
    deadline = time.time() + 1200
    state = "unknown"
    while time.time() < deadline:
        try:
            state = sb.instance()["State"]["Name"]
        except ClientError as exc:
            if _code(exc) == "InvalidInstanceID.NotFound":
                return "terminated"
            raise
        if state == "terminated":
            return "terminated"
        if state == "stopped":
            sb.ec2.terminate_instances(InstanceIds=[sb.instance_id])
        time.sleep(10)
    raise SandboxError("Instance %s is still %s after 20 minutes." % (sb.instance_id, state))


def delete_tagged_volumes(sb):
    """Delete volumes left behind when DeleteOnTermination was off."""
    deleted = []
    vols = sb.ec2.describe_volumes(
        Filters=[
            {"Name": "tag:" + TAG_KEY, "Values": [sb.tag_value]},
            {"Name": "status", "Values": ["available"]},
        ]
    )["Volumes"]
    for vol in vols:
        sb.ec2.delete_volume(VolumeId=vol["VolumeId"])
        deleted.append(vol["VolumeId"])
    return deleted


def delete_security_group(sb, group_id, progress):
    """Delete the group, retrying while the terminated instance's ENI lets go.
    https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_DeleteSecurityGroup.html
    """
    if not group_id:
        return "none recorded"
    for _ in range(30):
        try:
            sb.ec2.delete_security_group(GroupId=group_id)
            return "deleted"
        except ClientError as exc:
            if _code(exc) == "InvalidGroup.NotFound":
                return "already gone"
            if _code(exc) != "DependencyViolation":
                raise
            progress("Security group %s still in use, retrying..." % group_id)
            time.sleep(10)
    raise SandboxError("Security group %s is still in use after 5 minutes." % group_id)


def delete_bucket(sb, bucket):
    """Empty the bucket (every version) and delete it.
    https://docs.aws.amazon.com/AmazonS3/latest/API/API_DeleteObjects.html
    https://docs.aws.amazon.com/AmazonS3/latest/API/API_DeleteBucket.html
    """
    s3 = sb.client("s3")
    try:
        s3.head_bucket(Bucket=bucket)
    except ClientError as exc:
        if _code(exc) in ("404", "NoSuchBucket", "NotFound"):
            return "already gone"
        raise
    removed = 0
    paginator = s3.get_paginator("list_object_versions")
    for page in paginator.paginate(Bucket=bucket):
        items = [
            {"Key": v["Key"], "VersionId": v["VersionId"]}
            for v in page.get("Versions", []) + page.get("DeleteMarkers", [])
        ]
        for i in range(0, len(items), 1000):
            s3.delete_objects(Bucket=bucket, Delete={"Objects": items[i:i + 1000], "Quiet": True})
            removed += len(items[i:i + 1000])
    s3.delete_bucket(Bucket=bucket)
    return "deleted (%s objects)" % removed


def delete_role_and_profile(sb, role):
    """Remove the role from its profile, delete both and the role's policies.
    https://docs.aws.amazon.com/IAM/latest/UserGuide/id_roles_manage_delete.html
    """
    iam = sb.client("iam")
    steps = []
    try:
        profile = iam.get_instance_profile(InstanceProfileName=role)["InstanceProfile"]
        for r in profile.get("Roles", []):
            iam.remove_role_from_instance_profile(InstanceProfileName=role, RoleName=r["RoleName"])
        iam.delete_instance_profile(InstanceProfileName=role)
        steps.append("profile deleted")
    except ClientError as exc:
        if _code(exc) != "NoSuchEntity":
            raise
        steps.append("profile already gone")
    try:
        iam.get_role(RoleName=role)
    except ClientError as exc:
        if _code(exc) != "NoSuchEntity":
            raise
        steps.append("role already gone")
        return ", ".join(steps)
    attached = [SSM_CORE_POLICY]
    try:
        attached = [p["PolicyArn"] for p in iam.list_attached_role_policies(RoleName=role)["AttachedPolicies"]]
        for name in iam.list_role_policies(RoleName=role)["PolicyNames"]:
            iam.delete_role_policy(RoleName=role, PolicyName=name)
    except ClientError as exc:
        if _code(exc) not in ("AccessDenied", "AccessDeniedException"):
            raise
    for arn in attached:
        try:
            iam.detach_role_policy(RoleName=role, PolicyArn=arn)
        except ClientError as exc:
            if _code(exc) != "NoSuchEntity":
                raise
    iam.delete_role(RoleName=role)
    steps.append("role deleted")
    return ", ".join(steps)


def find_orphans(sb, bucket, role, group_id):
    """Everything tagged for this sandbox (or named for it) that still exists.

    Returns (orphans, tagged_arns, unconfirmed_arns, method). EC2 objects are
    found by tag through EC2's own tag filters; the bucket and the IAM role
    and profile by name, since IAM is not in every tag index. When the
    handler may call the Resource Groups Tagging API (tag:GetResources), its
    account-wide tag query runs too; that index can lag behind deletions, so
    an ARN it returns counts only if the owning service still has it.
    https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_DescribeInstances.html
    https://docs.aws.amazon.com/resourcegroupstagging/latest/APIReference/API_GetResources.html
    """
    orphans = []
    tagged, method = [], "EC2 tag filters plus S3 and IAM by name"
    try:
        tagging = sb.client("resourcegroupstaggingapi")
        for page in tagging.get_paginator("get_resources").paginate(
            TagFilters=[{"Key": TAG_KEY, "Values": [sb.tag_value]}]
        ):
            tagged.extend(m["ResourceARN"] for m in page.get("ResourceTagMappingList", []))
        method = "Resource Groups Tagging API, " + method
    except ClientError as exc:
        if _code(exc) not in ("AccessDeniedException", "AccessDenied", "UnauthorizedOperation"):
            raise
        method += " (tag:GetResources not permitted for the handler)"

    tag_filter = {"Name": "tag:" + TAG_KEY, "Values": [sb.tag_value]}
    ec2 = sb.ec2
    for res in ec2.describe_instances(
        Filters=[tag_filter, {"Name": "instance-state-name",
                              "Values": ["pending", "running", "shutting-down", "stopping", "stopped"]}]
    )["Reservations"]:
        for inst in res["Instances"]:
            orphans.append("instance %s (%s)" % (inst["InstanceId"], inst["State"]["Name"]))
    for vol in ec2.describe_volumes(Filters=[tag_filter])["Volumes"]:
        orphans.append("volume %s (%s)" % (vol["VolumeId"], vol["State"]))
    for grp in ec2.describe_security_groups(Filters=[tag_filter])["SecurityGroups"]:
        orphans.append("security group %s" % grp["GroupId"])
    if group_id:
        for eni in ec2.describe_network_interfaces(
            Filters=[{"Name": "group-id", "Values": [group_id]}]
        )["NetworkInterfaces"]:
            orphans.append("network interface %s" % eni["NetworkInterfaceId"])
    if bucket:
        try:
            sb.client("s3").head_bucket(Bucket=bucket)
            orphans.append("bucket %s" % bucket)
        except ClientError:
            pass
    iam = sb.client("iam")
    if role:
        for what, call, kwargs in (
            ("IAM role", iam.get_role, {"RoleName": role}),
            ("instance profile", iam.get_instance_profile, {"InstanceProfileName": role}),
        ):
            try:
                call(**kwargs)
                orphans.append("%s %s" % (what, role))
            except ClientError as exc:
                if _code(exc) != "NoSuchEntity":
                    raise
    unconfirmed = []
    for arn in tagged:
        key = arn.split(":")[-1].split("/")[-1]
        if not any(key in o for o in orphans):
            unconfirmed.append(arn)
    return orphans, tagged, unconfirmed, method


# ---------------------------------------------------------------------------
# Guest stack
# ---------------------------------------------------------------------------

COMPOSE_TEMPLATE = """name: rag-sandbox
services:
  ollama:
    image: __OLLAMA_IMAGE__
    restart: unless-stopped
    environment:
      OLLAMA_HOST: 0.0.0.0:11434
      OLLAMA_KEEP_ALIVE: 24h
      # Ollama picks its CUDA 13 build by default, which has no prebuilt
      # kernels for the T4 and compiles them on first use: the first prompt
      # took about 60 s and each new input size up to 13 s more. The CUDA 12
      # build ships T4 and L4 kernels; cold loads take about 2 s.
      OLLAMA_LLM_LIBRARY: cuda_v12
      # Any kernel that still compiles on first use is cached on the volume.
      CUDA_CACHE_PATH: /root/.ollama/cuda-cache
    volumes:
      - ollama:/root/.ollama
    ports:
      - "127.0.0.1:11434:11434"
    deploy:
      resources:
        reservations:
          devices:
            - driver: nvidia
              count: all
              capabilities: [gpu]
  qdrant:
    image: __QDRANT_IMAGE__
    restart: unless-stopped
    environment:
      QDRANT__SERVICE__API_KEY: ${QDRANT_API_KEY}
      QDRANT__TELEMETRY_DISABLED: "true"
    volumes:
      - qdrant:/qdrant/storage
    ports:
      - "127.0.0.1:6333:6333"
  open-webui:
    image: __WEBUI_IMAGE__
    restart: unless-stopped
    depends_on: [ollama, qdrant]
    ports:
      - "${WEBUI_PORT}:8080"
    environment:
      WEBUI_NAME: AI RAG Sandbox
      WEBUI_URL: ${WEBUI_URL}
      WEBUI_SECRET_KEY: ${WEBUI_SECRET_KEY}
      WEBUI_ADMIN_EMAIL: ${ADMIN_EMAIL}
      WEBUI_ADMIN_PASSWORD: ${ADMIN_PASSWORD}
      WEBUI_ADMIN_NAME: CloudBolt automation
      ENABLE_SIGNUP: "false"
      ENABLE_INITIAL_ADMIN_SIGNUP: "true"
      DEFAULT_USER_ROLE: user
      DEFAULT_MODELS: ${ASSISTANT_ID}
      ENABLE_OPENAI_API: "false"
      ENABLE_API_KEY: "true"
      ENABLE_API_KEYS: "true"
      OLLAMA_BASE_URL: http://ollama:11434
      VECTOR_DB: qdrant
      QDRANT_URI: http://qdrant:6333
      QDRANT_API_KEY: ${QDRANT_API_KEY}
      RAG_EMBEDDING_ENGINE: ollama
      RAG_EMBEDDING_MODEL: ${EMBEDDING_MODEL}
      RAG_OLLAMA_BASE_URL: http://ollama:11434
      # Search with the user's own words: the small chat model sometimes
      # rewrites a question into an empty query, which retrieves nothing.
      ENABLE_RETRIEVAL_QUERY_GENERATION: "false"
      OFFLINE_MODE: "true"
      HF_HUB_OFFLINE: "1"
      ANONYMIZED_TELEMETRY: "false"
      DO_NOT_TRACK: "true"
      SCARF_NO_ANALYTICS: "true"
    volumes:
      - open-webui:/app/backend/data
  ctl:
    image: __WEBUI_IMAGE__
    profiles: ["tools"]
    network_mode: host
    entrypoint: ["python3", "/opt/rag/ctl.py"]
    env_file: .env
    volumes:
      - ./ctl.py:/opt/rag/ctl.py:ro
      - ./state:/state
      - ./docs:/docs
volumes:
  ollama:
  qdrant:
  open-webui:
"""

# Runs inside the Open WebUI image (it ships Python, requests and boto3) on
# the host network. Prints exactly one line "RAG_RESULT <json>".
CTL_PY = r'''#!/usr/bin/env python3
# AI RAG Sandbox control script. Commands: bootstrap, ingest, add-user,
# ask, status, api-paths. Argument 2 is a base64 JSON payload.
import base64, datetime, json, mimetypes, os, re, secrets, string, sys, time
import requests

ENV = os.environ
WEBUI = 'http://127.0.0.1:' + ENV.get('WEBUI_PORT', '80')
OLLAMA = 'http://127.0.0.1:11434'
QDRANT = 'http://127.0.0.1:6333'
STATE = '/state'
DOCS = '/docs'
LEDGER = os.path.join(STATE, 'ingested.json')
STATUS = os.path.join(STATE, 'status.json')


def out(result, code=0):
    sys.stdout.write('RAG_RESULT ' + json.dumps(result, default=str) + '\n')
    sys.stdout.flush()
    sys.exit(code)


def now():
    return datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def new_password(n=20):
    alphabet = string.ascii_letters + string.digits
    return ''.join(secrets.choice(alphabet) for _ in range(n))


def load(path, default):
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def save(path, data):
    tmp = path + '.tmp'
    with open(tmp, 'w') as fh:
        json.dump(data, fh, indent=1)
    os.replace(tmp, path)


class ApiError(Exception):
    pass


class Api:
    def __init__(self):
        self.s = requests.Session()
        self.token = None

    def call(self, method, path, ok=(200,), timeout=120, **kw):
        headers = kw.pop('headers', None) or dict()
        if self.token:
            headers['Authorization'] = 'Bearer ' + self.token
        r = self.s.request(method, WEBUI + path, headers=headers, timeout=timeout, **kw)
        if r.status_code not in ok:
            raise ApiError('%s %s -> %s %s' % (method, path, r.status_code, r.text[:300]))
        try:
            return r.json()
        except ValueError:
            return r.text

    def wait_ready(self, timeout=900):
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                if self.s.get(WEBUI + '/health', timeout=10).status_code == 200:
                    return
            except requests.RequestException:
                pass
            time.sleep(5)
        raise ApiError('Open WebUI did not answer /health within %s s' % timeout)

    def login(self):
        email, pw = ENV['ADMIN_EMAIL'], ENV['ADMIN_PASSWORD']
        r = self.s.post(WEBUI + '/api/v1/auths/signin', json=dict(email=email, password=pw), timeout=60)
        if r.status_code == 200:
            self.token = r.json()['token']
            return 'signin'
        # Images without WEBUI_ADMIN_* support: the first sign-up becomes admin.
        r2 = self.s.post(WEBUI + '/api/v1/auths/signup',
                         json=dict(name='CloudBolt automation', email=email, password=pw), timeout=60)
        if r2.status_code == 200 and r2.json().get('role') == 'admin':
            self.token = r2.json()['token']
            return 'signup'
        raise ApiError('Cannot sign in the automation account: signin %s %s; signup %s %s'
                       % (r.status_code, r.text[:200], r2.status_code, r2.text[:200]))


def items(data, *keys):
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for k in keys + ('items', 'data'):
            if isinstance(data.get(k), list):
                return data[k]
    return []


# ---- users ----

def list_users(api):
    for path in ('/api/v1/users/all', '/api/v1/users/'):
        try:
            users, page = [], 1
            while True:
                data = api.call('GET', path, params=dict(page=page))
                batch = items(data, 'users')
                users.extend(batch)
                total = data.get('total') if isinstance(data, dict) else None
                if not batch or total is None or len(users) >= total or path.endswith('/all'):
                    break
                page += 1
            return users
        except ApiError:
            continue
    return []


def find_user(api, email):
    email = email.lower()
    for u in list_users(api):
        if str(u.get('email', '')).lower() == email:
            return u
    return None


def ensure_user(api, email, name, role, password=None):
    existing = find_user(api, email)
    if existing:
        return dict(email=existing.get('email'), role=existing.get('role'), created=False)
    password = password or new_password()
    created = api.call('POST', '/api/v1/auths/add',
                       json=dict(name=name or email.split('@')[0], email=email, password=password, role=role))
    return dict(email=created.get('email', email), role=created.get('role', role), created=True)


# ---- knowledge base and assistant model ----

def find_kb(api):
    data = api.call('GET', '/api/v1/knowledge/')
    for kb in items(data, 'knowledge'):
        if kb.get('name') == ENV['KB_NAME']:
            return kb
    return None


# Everyone signed in may read: Open WebUI's wildcard grant.
PUBLIC_READ = [dict(principal_type='user', principal_id='*', permission='read')]


def ensure_kb(api):
    kb = find_kb(api)
    if kb is None:
        kb = api.call('POST', '/api/v1/knowledge/create', json=dict(
            name=ENV['KB_NAME'], description='Documents ingested from the sandbox bucket',
            access_grants=PUBLIC_READ))
    if not kb.get('access_grants'):
        try:
            api.call('POST', '/api/v1/knowledge/%s/update' % kb['id'], json=dict(
                name=kb.get('name'), description=kb.get('description') or '',
                access_grants=PUBLIC_READ))
        except ApiError:
            pass
    return kb


def kb_files(api, kb_id):
    try:
        files, page = [], 1
        while True:
            data = api.call('GET', '/api/v1/knowledge/%s/files' % kb_id, params=dict(page=page))
            batch = items(data, 'files')
            files.extend(batch)
            total = data.get('total') if isinstance(data, dict) else None
            if not batch or total is None or len(files) >= total:
                break
            page += 1
        return files
    except ApiError:
        return items(api.call('GET', '/api/v1/knowledge/%s' % kb_id), 'files')


def ensure_retrieval_settings(api):
    """Turn off retrieval query generation. With it on, Open WebUI asks the
    chat model to rewrite each question into search queries; the 3B model
    sometimes returns an empty query, and Open WebUI then searches nothing
    (it falls back to the user's message only when no query comes back).
    The compose environment sets this for new sandboxes; the stored setting
    wins after first start, so existing sandboxes get it here.
    https://docs.openwebui.com/getting-started/env-configuration/ (ENABLE_RETRIEVAL_QUERY_GENERATION)
    """
    cfg = api.call('GET', '/api/v1/tasks/config')
    if cfg.get('ENABLE_RETRIEVAL_QUERY_GENERATION') is False:
        return 'unchanged'
    cfg['ENABLE_RETRIEVAL_QUERY_GENERATION'] = False
    api.call('POST', '/api/v1/tasks/config/update', json=cfg)
    return 'updated'


def ensure_model(api, kb):
    ensure_retrieval_settings(api)
    knowledge = [dict(id=kb['id'], name=kb.get('name'), description=kb.get('description', ''),
                      type='collection')]
    body = dict(
        id=ENV['ASSISTANT_ID'], base_model_id=ENV['CHAT_MODEL'], name=ENV['ASSISTANT_NAME'],
        meta=dict(description='Answers from the sandbox documents and cites them.',
                  profile_image_url='/static/favicon.png', knowledge=knowledge,
                  capabilities=dict(citations=True)),
        # 'legacy' makes Open WebUI retrieve from the attached knowledge on
        # every turn and cite it; the default (native tools) leaves retrieval
        # to the model, which small models skip.
        params=dict(function_calling='legacy',
                    system='Answer using the provided documents. Cite the source of each fact. '
                           'If the documents do not contain the answer, say so.'),
        access_grants=PUBLIC_READ, is_active=True)
    try:
        api.call('GET', '/api/v1/models/model', params=dict(id=ENV['ASSISTANT_ID']))
        exists = True
    except ApiError:
        exists = False
    if exists:
        api.call('POST', '/api/v1/models/model/update', params=dict(id=ENV['ASSISTANT_ID']), json=body)
        return 'updated'
    api.call('POST', '/api/v1/models/create', json=body)
    return 'created'


# ---- Ollama ----

def ollama_models():
    r = requests.get(OLLAMA + '/api/tags', timeout=30)
    r.raise_for_status()
    return sorted(m['name'] for m in r.json().get('models', []))


def pull(model):
    if model in ollama_models() or (model + ':latest') in ollama_models():
        return 'present'
    r = requests.post(OLLAMA + '/api/pull', json=dict(model=model, stream=False), timeout=3600)
    if r.status_code != 200 or r.json().get('status') != 'success':
        raise ApiError('Ollama could not pull %s: %s %s' % (model, r.status_code, r.text[:300]))
    return 'pulled'


WARM_SENTENCE = 'A sandbox answers questions from uploaded documents and cites the passages it used. '
# Short, medium and long inputs: the GPU kernels differ by batch size, and
# each one compiles on first use. The long one (~950 tokens) spans more than
# one 512-token batch, like a question with retrieved passages.
WARM_INPUTS = ('What is in the documents?', (WARM_SENTENCE * 3).strip(), (WARM_SENTENCE * 60).strip())


def warm_models():
    """Load the chat and embedding models into GPU memory and run real inputs
    through each, so the first question does not wait for a model load. With
    the CUDA 12 build (OLLAMA_LLM_LIBRARY) a cold load takes about 2 s; on a
    GPU whose kernels still compile on first use, kernels differ by batch
    size, so short, medium and long inputs are all run (CUDA_CACHE_PATH keeps
    the results). num_predict 2 adds decode steps. OLLAMA_KEEP_ALIVE keeps
    both models resident. Already-warm models return at once. Never fatal:
    a failed warm-up only means the first question waits.
    https://github.com/ollama/ollama/blob/main/docs/api.md#generate-a-completion
    https://github.com/ollama/ollama/blob/main/docs/api.md#generate-embeddings
    """
    took = dict()
    try:
        t0 = time.time()
        for text in WARM_INPUTS:
            r = requests.post(OLLAMA + '/api/generate', json=dict(
                model=ENV['CHAT_MODEL'], prompt=text, stream=False, options=dict(num_predict=2)), timeout=900)
            r.raise_for_status()
        took['chat_seconds'] = round(time.time() - t0, 1)
        t0 = time.time()
        for text in WARM_INPUTS:
            r = requests.post(OLLAMA + '/api/embed', json=dict(model=ENV['EMBEDDING_MODEL'], input=text),
                              timeout=900)
            r.raise_for_status()
        took['embed_seconds'] = round(time.time() - t0, 1)
    except Exception as exc:
        took['error'] = '%s: %s' % (type(exc).__name__, str(exc)[:200])
    return took


# ---- Qdrant ----

def chunk_count(kb_id):
    headers = {'api-key': ENV['QDRANT_API_KEY']}
    prefix = ENV.get('QDRANT_COLLECTION_PREFIX', 'open-webui')
    body = dict(exact=True, filter=dict(must=[dict(key='tenant_id', match=dict(value=kb_id))]))
    r = requests.post(QDRANT + '/collections/' + prefix + '_knowledge/points/count',
                      json=body, headers=headers, timeout=60)
    if r.status_code == 200:
        return r.json()['result']['count']
    r = requests.post(QDRANT + '/collections/' + prefix + '_' + kb_id + '/points/count',
                      json=dict(exact=True), headers=headers, timeout=60)
    if r.status_code == 200:
        return r.json()['result']['count']
    return 0


# ---- S3 ----

def s3():
    import boto3
    kw = dict(region_name=ENV.get('S3_REGION') or None)
    if ENV.get('S3_ENDPOINT_URL'):
        kw['endpoint_url'] = ENV['S3_ENDPOINT_URL']
    return boto3.client('s3', **kw)


def bucket_objects(client):
    objs = dict()
    for page in client.get_paginator('list_objects_v2').paginate(Bucket=ENV['S3_BUCKET']):
        for o in page.get('Contents', []):
            if not o['Key'].endswith('/') and o['Size'] > 0:
                objs[o['Key']] = o['ETag'].strip('"')
    return objs


def safe_name(key):
    base = key.split('/')[-1]
    return re.sub(r'[^A-Za-z0-9._-]+', '_', base) or 'document'


def fetch_urls(client, urls):
    added = []
    for url in urls:
        if not re.match(r'^https?://', url):
            raise ApiError('Only http and https URLs are allowed: %s' % url)
        r = requests.get(url, stream=True, timeout=300)
        r.raise_for_status()
        name = safe_name(url.split('?')[0].rstrip('/'))
        if not os.path.splitext(name)[1] or os.path.splitext(name)[1].lstrip('.').isdigit():
            ctype = (r.headers.get('Content-Type') or '').split(';')[0].strip()
            name += mimetypes.guess_extension(ctype) or ''
        key = 'uploads/' + name
        client.upload_fileobj(r.raw, ENV['S3_BUCKET'], key)
        added.append(key)
    return added


def upload_file(api, path, name):
    mime = mimetypes.guess_type(name)[0] or 'application/octet-stream'
    with open(path, 'rb') as fh:
        f = api.call('POST', '/api/v1/files/', params=dict(process='true'),
                     files=dict(file=(name, fh, mime)), timeout=600)
    file_id = f['id']
    deadline = time.time() + 900
    while time.time() < deadline:
        try:
            st = api.call('GET', '/api/v1/files/%s/process/status' % file_id, timeout=60)
            status = st.get('status') if isinstance(st, dict) else None
        except ApiError:
            data = api.call('GET', '/api/v1/files/%s' % file_id)
            status = ((data.get('data') or dict()).get('status')) or 'completed'
            st = data
        if status == 'completed':
            return file_id
        if status == 'failed':
            raise ApiError('Processing failed for %s: %s' % (name, st.get('error')))
        time.sleep(3)
    raise ApiError('Processing %s did not finish in 15 minutes' % name)


def ingest(api, payload):
    client = s3()
    fetched = fetch_urls(client, payload.get('urls') or [])
    kb = ensure_kb(api)
    ensure_model(api, kb)
    ledger = load(LEDGER, dict())
    objects = bucket_objects(client)
    added, updated, removed, failed = [], [], [], []
    os.makedirs(DOCS, exist_ok=True)
    for key, etag in sorted(objects.items()):
        prev = ledger.get(key)
        if prev and prev.get('etag') == etag:
            continue
        name = safe_name(key)
        path = os.path.join(DOCS, name)
        try:
            client.download_file(ENV['S3_BUCKET'], key, path)
            file_id = upload_file(api, path, name)
            try:
                api.call('POST', '/api/v1/knowledge/%s/file/add' % kb['id'], json=dict(file_id=file_id))
            except ApiError as exc:
                if 'duplicate' not in str(exc).lower():
                    raise
            if prev and prev.get('file_id'):
                try:
                    api.call('POST', '/api/v1/knowledge/%s/file/remove' % kb['id'],
                             json=dict(file_id=prev['file_id']))
                except ApiError:
                    pass
                updated.append(key)
            else:
                added.append(key)
            ledger[key] = dict(etag=etag, file_id=file_id, at=now())
            save(LEDGER, ledger)
        except Exception as exc:
            failed.append(dict(key=key, error=str(exc)[:300]))
    for key in [k for k in ledger if k not in objects]:
        try:
            api.call('POST', '/api/v1/knowledge/%s/file/remove' % kb['id'],
                     json=dict(file_id=ledger[key].get('file_id')))
        except ApiError:
            pass
        removed.append(key)
        del ledger[key]
        save(LEDGER, ledger)
    docs = len(kb_files(api, kb['id']))
    chunks = chunk_count(kb['id'])
    state = 'failed' if failed and not (added or updated) else ('partial' if failed else 'succeeded')
    status = dict(state=state, at=now(), added=added, updated=updated, removed=removed,
                  failed=failed, fetched=fetched, documents=docs, chunks=chunks, kb_id=kb['id'])
    save(STATUS, status)
    return status


def ask(api, question):
    """One question to the Sandbox Assistant through Open WebUI's
    OpenAI-compatible API, with the documents it cited: the same retrieval a
    chat UI user gets from the assistant's attached knowledge. The reply is
    streamed because only the stream carries the sources."""
    body = dict(model=ENV['ASSISTANT_ID'], messages=[dict(role='user', content=question)], stream=True)
    r = api.s.post(WEBUI + '/api/chat/completions', json=body, stream=True, timeout=900,
                   headers={'Authorization': 'Bearer ' + api.token})
    if r.status_code != 200:
        raise ApiError('POST /api/chat/completions -> %s %s' % (r.status_code, r.text[:300]))
    parts, records = [], []
    # Server-sent events are always UTF-8, but requests decodes a text/* reply
    # that names no charset as ISO-8859-1, which garbles accented and Greek
    # letters. Split the raw bytes and decode each line as UTF-8.
    # https://html.spec.whatwg.org/multipage/server-sent-events.html#parsing-an-event-stream
    # https://requests.readthedocs.io/en/latest/api/#requests.Response.iter_lines
    for raw in r.iter_lines():
        line = raw.decode('utf-8', errors='replace')
        if not line or not line.startswith('data:'):
            continue
        data = line[5:].strip()
        if data == '[DONE]':
            break
        try:
            obj = json.loads(data)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        records.extend(obj.get('sources') or obj.get('citations') or [])
        for choice in obj.get('choices') or []:
            piece = (choice.get('delta') or dict()).get('content')
            if piece:
                parts.append(piece)
    sources = []
    for src in records:
        if not isinstance(src, dict):
            continue
        for meta in src.get('metadata') or []:
            if not isinstance(meta, dict):
                continue
            name = meta.get('name') or meta.get('source')
            if not name:
                continue
            page = meta.get('page_label')
            if page is None and isinstance(meta.get('page'), int):
                page = meta['page'] + 1
            label = '%s p.%s' % (name, page) if page is not None else str(name)
            if label not in sources:
                sources.append(label)
        if not src.get('metadata'):
            name = (src.get('source') or dict()).get('name')
            if name and name not in sources:
                sources.append(name)
    return dict(answer=''.join(parts).strip(), sources=sources)


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else 'status'
    payload = json.loads(base64.b64decode(sys.argv[2]).decode()) if len(sys.argv) > 2 else dict()
    api = Api()
    api.wait_ready()
    how = api.login()
    if cmd == 'api-paths':
        spec = api.call('GET', '/openapi.json')
        paths = sorted(p for p in spec.get('paths', dict())
                       if re.search(payload.get('pattern', 'knowledge|files|models|auths|users'), p))
        out(dict(ok=True, login=how, paths=paths, version=spec.get('info', dict()).get('version')))
    if cmd == 'bootstrap':
        pulled = dict((m, pull(m)) for m in (ENV['EMBEDDING_MODEL'], ENV['CHAT_MODEL']))
        owner = ensure_user(api, payload['owner_email'], payload.get('owner_name'), 'admin',
                           payload.get('owner_password'))
        kb = ensure_kb(api)
        model = ensure_model(api, kb)
        users = [u.get('email') for u in list_users(api) if u.get('email') != ENV['ADMIN_EMAIL']]
        out(dict(ok=True, login=how, pulled=pulled, owner=owner, kb_id=kb['id'], assistant=model,
                 users=users, models=ollama_models(), warm=warm_models(),
                 documents=len(kb_files(api, kb['id'])), chunks=chunk_count(kb['id'])))
    if cmd == 'add-user':
        user = ensure_user(api, payload['email'], payload.get('name'), payload.get('role') or 'user',
                          payload.get('password'))
        users = [u.get('email') for u in list_users(api) if u.get('email') != ENV['ADMIN_EMAIL']]
        out(dict(ok=True, user=user, users=users))
    if cmd == 'ingest':
        status = ingest(api, payload)
        status['warm'] = warm_models()
        out(dict(ok=status['state'] != 'failed', **status), 0 if status['state'] != 'failed' else 1)
    if cmd == 'ask':
        out(dict(ok=True, **ask(api, payload['question'])))
    if cmd == 'status':
        kb = find_kb(api)
        users = [u.get('email') for u in list_users(api) if u.get('email') != ENV['ADMIN_EMAIL']]
        out(dict(ok=True, kb_id=kb and kb['id'], users=users, models=ollama_models(), warm=warm_models(),
                 documents=len(kb_files(api, kb['id'])) if kb else 0,
                 chunks=chunk_count(kb['id']) if kb else 0, last_ingest=load(STATUS, None)))
    out(dict(ok=False, error='Unknown command %s' % cmd), 2)


if __name__ == '__main__':
    try:
        main()
    except SystemExit:
        raise
    except Exception as exc:
        out(dict(ok=False, error='%s: %s' % (type(exc).__name__, str(exc)[:1500])), 1)
'''

# Bash run on the guest. Placeholders are replaced with base64 strings, so no
# user value ever reaches the shell unquoted.
# Shell script run on the guest. CloudBolt's SSM channel returns stdout only
# when the script exits 0, so the script always exits 0 and reports failures
# as RAG_ERROR lines; plain sh syntax, since SSM may not run it with bash.
# Placeholders are replaced with base64 strings, so no value reaches the
# shell unquoted.
GUEST_HEADER = r"""#!/bin/sh
set -u
RAG_DIR=/opt/rag-sandbox
LOG=/var/log/rag-sandbox.log
mkdir -p "$RAG_DIR/state" "$RAG_DIR/docs"
touch "$LOG"; chmod 600 "$LOG"
log() { echo "$(date -u +%FT%TZ) $*" >> "$LOG"; }
die() { echo "RAG_ERROR $*"; log "ERROR $*"; tail -n 25 "$LOG" | sed 's/^/RAG_LOG /'; exit 0; }
echo "__CTL_B64__" | base64 -d > "$RAG_DIR/ctl.py" || die "Cannot write ctl.py"
chmod 644 "$RAG_DIR/ctl.py"
"""

GUEST_INSTALL = r"""
log "install: checking prerequisites"
command -v nvidia-smi >/dev/null 2>&1 && nvidia-smi -L >> "$LOG" 2>&1 || die "No working NVIDIA driver (nvidia-smi failed). Use a GPU image such as the AWS Deep Learning Base GPU AMI or the site's GPU image."
if ! command -v docker >/dev/null 2>&1; then
  command -v apt-get >/dev/null 2>&1 || die "Docker is not installed and this is not an apt-based host."
  log "installing docker.io and docker-compose-v2"
  DEBIAN_FRONTEND=noninteractive apt-get update -q >> "$LOG" 2>&1
  DEBIAN_FRONTEND=noninteractive apt-get install -y -q docker.io docker-compose-v2 >> "$LOG" 2>&1 || die "Docker install failed"
fi
systemctl enable --now docker >> "$LOG" 2>&1 || true
docker compose version >> "$LOG" 2>&1 || die "Docker Compose v2 is not available (docker compose version failed)."
command -v nvidia-ctk >/dev/null 2>&1 || die "The NVIDIA Container Toolkit is not installed (nvidia-ctk not found)."
echo "__COMPOSE_B64__" | base64 -d > "$RAG_DIR/compose.yaml" || die "Cannot write compose.yaml"
umask 077
if [ ! -s "$RAG_DIR/secrets.env" ]; then
  log "generating secrets"
  {
    echo "WEBUI_SECRET_KEY=$(openssl rand -hex 32)"
    echo "QDRANT_API_KEY=$(openssl rand -hex 24)"
    echo "ADMIN_PASSWORD=$(openssl rand -hex 16)"
  } > "$RAG_DIR/secrets.env"
fi
echo "__CONFIG_B64__" | base64 -d > "$RAG_DIR/config.env" || die "Cannot write config.env"
cat "$RAG_DIR/secrets.env" "$RAG_DIR/config.env" > "$RAG_DIR/.env"
chmod 600 "$RAG_DIR/.env" "$RAG_DIR/secrets.env" "$RAG_DIR/config.env"
umask 022
cd "$RAG_DIR" || die "No $RAG_DIR"
log "pulling images"
ok=0
for i in 1 2 3; do
  if docker compose --profile tools pull -q >> "$LOG" 2>&1; then ok=1; break; fi
  sleep 15
done
[ "$ok" = 1 ] || die "Image pull failed three times; check the host's access to the registries or the mirror."
docker run --rm --gpus all --entrypoint nvidia-smi __OLLAMA_IMAGE__ -L >> "$LOG" 2>&1 || die "Containers cannot see the GPU; configure the NVIDIA Container Toolkit for Docker (nvidia-ctk runtime configure --runtime=docker)."
log "starting the stack"
docker compose up -d --remove-orphans >> "$LOG" 2>&1 || die "docker compose up failed"
for url in http://127.0.0.1:11434/api/version http://127.0.0.1:6333/readyz; do
  i=0
  until curl -sf "$url" > /dev/null; do
    i=$((i + 1)); [ $i -gt 60 ] && die "$url did not answer in 5 minutes"
    sleep 5
  done
done
"""

GUEST_RUN = r"""
cd "$RAG_DIR" 2>/dev/null || die "The sandbox stack is not installed in $RAG_DIR"
[ -f "$RAG_DIR/.env" ] || die "The sandbox stack is not installed (no $RAG_DIR/.env)"
docker compose up -d >> "$LOG" 2>&1 || die "docker compose up failed"
nvidia-smi --query-gpu=index,name,memory.total --format=csv,noheader 2>/dev/null | sed 's/^/RAG_GPU /'
log "ctl __COMMAND__"
docker compose run --rm -T ctl __COMMAND__ __PAYLOAD_B64__ 2>> "$LOG"
rc=$?
if [ $rc -ne 0 ]; then log "ctl __COMMAND__ exited $rc"; tail -n 15 "$LOG" | sed 's/^/RAG_LOG /'; fi
exit 0
"""


def _b64(text):
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def render_compose():
    return (
        COMPOSE_TEMPLATE.replace("__OLLAMA_IMAGE__", IMAGES["ollama"])
        .replace("__QDRANT_IMAGE__", IMAGES["qdrant"])
        .replace("__WEBUI_IMAGE__", IMAGES["open-webui"])
    )


def render_config(settings):
    """Non-secret settings, rewritten on every install. Values are validated
    so a newline can never inject another variable."""
    lines = []
    for key, value in settings.items():
        value = str(value if value is not None else "")
        if not re.match(r"^[A-Z][A-Z0-9_]*$", key) or re.search(r"[\r\n]", value):
            raise SandboxError("Invalid setting %s" % key)
        lines.append("%s=%s" % (key, value))
    return "\n".join(lines) + "\n"


def guest_settings(sb, chat_model):
    return {
        "WEBUI_PORT": WEBUI_PORT,
        "WEBUI_URL": "http://%s" % sb.server.ip,
        "ADMIN_EMAIL": "cloudbolt@rag-sandbox.internal",
        "EMBEDDING_MODEL": EMBEDDING_MODEL,
        "CHAT_MODEL": chat_model,
        "ASSISTANT_ID": ASSISTANT_ID,
        "ASSISTANT_NAME": ASSISTANT_NAME,
        "KB_NAME": KB_NAME,
        "S3_BUCKET": sb.bucket_name(),
        "S3_REGION": sb.region,
        "S3_ENDPOINT_URL": "",
    }


def build_script(command, payload=None, install_settings=None):
    """The bash script for one guest command; with install_settings it first
    (re)installs the stack."""
    script = GUEST_HEADER.replace("__CTL_B64__", _b64(CTL_PY))
    if install_settings is not None:
        script += (
            GUEST_INSTALL.replace("__COMPOSE_B64__", _b64(render_compose()))
            .replace("__CONFIG_B64__", _b64(render_config(install_settings)))
            .replace("__OLLAMA_IMAGE__", IMAGES["ollama"])
        )
    script += (
        GUEST_RUN.replace("__COMMAND__", command)
        .replace("__PAYLOAD_B64__", _b64(json.dumps(payload or {})))
    )
    return script


def parse_output(text):
    """(result dict or None, gpus list, error lines, log lines) from script output."""
    result, gpus, errors, logs = None, [], [], []
    for line in (text or "").splitlines():
        line = line.strip()
        if line.startswith("RAG_RESULT "):
            try:
                result = json.loads(line[len("RAG_RESULT "):])
            except ValueError:
                errors.append("Unreadable result line: %s" % line[:300])
        elif line.startswith("RAG_GPU "):
            parts = [p.strip() for p in line[len("RAG_GPU "):].split(",")]
            if len(parts) >= 3:
                gpus.append({"index": parts[0], "name": parts[1], "memory": parts[2]})
        elif line.startswith("RAG_ERROR "):
            errors.append(line[len("RAG_ERROR "):])
        elif line.startswith("RAG_LOG "):
            logs.append(line[len("RAG_LOG "):])
    return result, gpus, errors, logs


def run_guest(server, command, payload=None, install_settings=None, timeout=1800):
    """Run a guest command through CloudBolt's script channel (SSM on AWS).

    The server is switched to tech-specific script execution, which on AWS is
    Systems Manager Run Command; without it CloudBolt would try SSH. Output is
    not streamed into the job log. Returns (result, gpus); raises SandboxError
    with the guest's own error and log tail when the command fails.
    """
    if not server.get_value_for_custom_field("tech_specific_script_execution"):
        server.set_value_for_custom_field("tech_specific_script_execution", True)
    script = build_script(command, payload, install_settings)
    output, failure = "", None
    try:
        output = server.execute_script(
            script_contents=script, timeout=timeout, show_streaming_output=False
        ) or ""
    except Exception as exc:
        output = getattr(exc, "output", "") or ""
        failure = exc
    result, gpus, errors, logs = parse_output(output)
    if failure is not None or errors or not result or not result.get("ok"):
        detail = "; ".join(errors) or (result or {}).get("error") or str(failure or "the guest returned no result")
        tail = chr(10).join(logs[-12:])
        raise SandboxError("Sandbox command '%s' failed: %s%s" % (command, detail, (chr(10) + tail) if tail else ""))
    return result, gpus


def gpu_summary(gpus):
    if not gpus:
        return ""
    names = {}
    for g in gpus:
        key = "%s (%s)" % (g["name"], g["memory"])
        names[key] = names.get(key, 0) + 1
    return ", ".join("%sx %s" % (n, k) for k, n in names.items())


def verify_gpus(gpus, instance_type):
    """Raise unless nvidia-smi shows the GPUs the instance type should have."""
    want = GPU_TYPES.get(instance_type)
    if not want:
        return
    match = [g for g in gpus if want["gpu"] in g["name"]]
    if len(match) != want["gpus"]:
        raise SandboxError(
            "nvidia-smi shows %s; %s should have %s." % (gpu_summary(gpus) or "no GPUs", instance_type, want["label"])
        )


def record_status(resource, result=None, gpus=None, instance_type=None):
    """Write what the guest reported to the resource for the Sandbox tab."""
    result = result or {}
    if "documents" in result:
        resource.set_value_for_custom_field("rag_doc_count", int(result.get("documents") or 0))
    if "chunks" in result:
        resource.set_value_for_custom_field("rag_chunk_count", int(result.get("chunks") or 0))
    if result.get("users") is not None:
        resource.set_value_for_custom_field("rag_users", "\n".join(result["users"]))
    if gpus:
        resource.set_value_for_custom_field("rag_gpu_summary", gpu_summary(gpus))
    if instance_type:
        resource.set_value_for_custom_field("rag_gpu_type", instance_type)


def record_ingest(resource, status):
    added = len(status.get("added") or []) + len(status.get("updated") or [])
    failed = status.get("failed") or []
    text = "%s: %s new or changed, %s removed, %s failed" % (
        (status.get("state") or "unknown").capitalize(), added, len(status.get("removed") or []), len(failed)
    )
    resource.set_value_for_custom_field("rag_ingest_status", text[:250])
    resource.set_value_for_custom_field("rag_ingest_at", status.get("at") or utc_now().strftime("%Y-%m-%dT%H:%M:%SZ"))
    record_status(resource, status)
    return text


# ---------------------------------------------------------------------------
# Lease
# ---------------------------------------------------------------------------

def to_date(value):
    if value in (None, ""):
        return None
    if isinstance(value, datetime.datetime):
        return value.date()
    if isinstance(value, datetime.date):
        return value
    text = str(value).strip()[:10]
    try:
        return datetime.date.fromisoformat(text)
    except ValueError:
        return None


def lease_expiry(resource):
    return to_date(resource.get_value_for_custom_field("expiration_date"))


def set_lease_expiry(resource, new_date):
    value = datetime.datetime.combine(new_date, datetime.time(hour=23, minute=59))
    resource.set_value_for_custom_field("expiration_date", value)
