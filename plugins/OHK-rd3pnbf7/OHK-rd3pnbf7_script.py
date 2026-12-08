"""
AI RAG Sandbox build step 2: AWS access for the GPU server CloudBolt built.

Creates the sandbox's private S3 document bucket, an IAM role and instance
profile (AWS-managed SSM core policy, so CloudBolt can keep running scripts)
that the bucket's policy lets read and write only that bucket, and a security group that opens the chat UI (TCP 80)
to the allowed network. Attaches the profile and the group to the instance
and tags the instance and its volumes so the teardown can prove cleanup.

Every call goes through the server's AWS resource handler; the order form
never shows a handler. Idempotent: a rerun reuses what exists.

Entry point: run(job, resource=None, **kwargs) -> (status, output, error)
"""
import importlib
import ipaddress

from common.methods import set_progress


def _rag():
    """The shared module, re-read so a synced fix applies without a restart."""
    return importlib.reload(importlib.import_module("shared_modules.rag_sandbox"))


def _resolve_resource(job, resource, kwargs):
    if resource is not None:
        return resource
    for candidate in [kwargs.get("resource")] + list(kwargs.get("resources") or []):
        if candidate is not None:
            return candidate
    return job.resource_set.first() if job is not None else None


def run(job, resource=None, **kwargs):
    rag = _rag()
    resource = _resolve_resource(job, resource, kwargs)
    if resource is None:
        return "FAILURE", "", "No resource on this job."
    rag.ensure_custom_fields()
    try:
        sb = rag.Sandbox(resource)
    except rag.SandboxError as exc:
        return "FAILURE", "", str(exc)

    allowed = (rag.cfv(resource, "rag_allowed_cidr") or "10.0.0.0/8").strip()
    try:
        allowed = str(ipaddress.ip_network(allowed, strict=False))
    except ValueError:
        return "FAILURE", "", "Allowed network '%s' is not a CIDR such as 10.0.0.0/8." % allowed
    if allowed in ("0.0.0.0/0",):
        return "FAILURE", "", "Refusing to open the sandbox to the whole internet (0.0.0.0/0)."

    try:
        inst = sb.instance()
        itype = inst["InstanceType"]
        if itype not in rag.GPU_TYPES:
            return "FAILURE", "", (
                "The server was built as %s, which is not a sandbox GPU size. Order one of: %s."
                % (itype, ", ".join(rag.GPU_TYPES))
            )
        resource.set_value_for_custom_field("rag_region", sb.region)
        resource.set_value_for_custom_field("rag_gpu_type", itype)
        resource.set_value_for_custom_field("rag_allowed_cidr", allowed)

        set_progress("Creating document bucket...")
        bucket = rag.ensure_bucket(sb)
        resource.set_value_for_custom_field("rag_bucket", bucket)

        set_progress("Creating IAM role and instance profile %s..." % sb.name)
        role, profile_arn = rag.ensure_role_and_profile(sb, bucket, progress=set_progress)
        resource.set_value_for_custom_field("rag_iam_role", role)
        how = rag.attach_profile(sb, profile_arn, progress=set_progress)

        set_progress("Creating security group for the chat UI (TCP %s from %s)..." % (rag.WEBUI_PORT, allowed))
        group_id = rag.ensure_security_group(sb, allowed)
        resource.set_value_for_custom_field("rag_security_group_id", group_id)

        tagged = rag.tag_instance_and_volumes(sb)
    except rag.SandboxError as exc:
        return "FAILURE", "", str(exc)
    except Exception as exc:  # boto3 ClientError and friends
        return "FAILURE", "", "AWS refused a sandbox setup call: %s" % exc

    return "SUCCESS", (
        "Bucket %s; IAM role and profile %s (%s); security group %s; tagged %s (%s)."
        % (bucket, role, how, group_id, ", ".join(tagged), rag.TAG_KEY)
    ), ""
