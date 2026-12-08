"""
AI RAG Sandbox teardown: delete everything the sandbox created and prove it.

Runs before CloudBolt deletes the resource. Terminates the EC2 instance and
waits, deletes volumes left behind, the security group, the document bucket
(every object) and the IAM role and instance profile, then queries the
sandbox tag (EC2 tag filters, S3 and IAM by name, and the Resource Groups
Tagging API when the handler may call it) and fails unless zero orphans
remain, so a resource is never deleted while it still
costs money. The server record is retired with a decommission event, so
CloudBolt keeps its history and does not decommission it a second time.

Entry point: run(job, resource=None, **kwargs) -> (status, output, error)
"""
import importlib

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

    live = list(resource.server_set.exclude(status="HISTORICAL").order_by("id"))
    anchor = live[0] if live else resource.server_set.order_by("-id").first()
    if anchor is None:
        return "SUCCESS", "No server was ever built for this sandbox; nothing to delete.", ""
    try:
        sb = rag.Sandbox(resource, anchor)
    except Exception as exc:
        return "FAILURE", "", "Cannot reach the sandbox's AWS account: %s" % exc

    bucket = rag.cfv(resource, "rag_bucket")
    role = rag.cfv(resource, "rag_iam_role") or sb.name
    group_id = rag.cfv(resource, "rag_security_group_id")
    report = []
    try:
        for server in live:
            info = getattr(server, "ec2serverinfo", None)
            instance_id = getattr(info, "instance_id", None)
            if instance_id:
                sb.instance_id = instance_id
                report.append("Instance %s: %s" % (instance_id, rag.terminate_instance(sb, set_progress)))
        set_progress("Deleting leftover volumes, security group, bucket and IAM role...")
        vols = rag.delete_tagged_volumes(sb)
        report.append("Leftover volumes: %s" % (", ".join(vols) if vols else "none"))
        if not group_id:
            found = sb.ec2.describe_security_groups(
                Filters=[{"Name": "tag:" + rag.TAG_KEY, "Values": [sb.tag_value]}]
            )["SecurityGroups"]
            group_id = found[0]["GroupId"] if found else None
        report.append("Security group %s: %s" % (group_id or "-", rag.delete_security_group(sb, group_id, set_progress)))
        if not bucket:
            try:
                bucket = sb.bucket_name()
            except Exception:
                bucket = None
        if bucket:
            report.append("Bucket %s: %s" % (bucket, rag.delete_bucket(sb, bucket)))
        report.append("IAM role and profile %s: %s" % (role, rag.delete_role_and_profile(sb, role)))

        set_progress("Verifying cleanup by tag %s=%s..." % (rag.TAG_KEY, sb.tag_value))
        orphans, tagged, unconfirmed, method = rag.find_orphans(sb, bucket, role, group_id)
    except rag.SandboxError as exc:
        return "FAILURE", "\n".join(report), str(exc)
    except Exception as exc:
        return "FAILURE", "\n".join(report), "AWS refused a teardown call: %s" % exc

    report.append("Orphan check for tag %s=%s (%s)." % (rag.TAG_KEY, sb.tag_value, method))
    if tagged:
        report.append(
            "Tag index lists %s ARN(s)%s."
            % (len(tagged), (", %s of them already deleted (index lag)" % len(unconfirmed)) if unconfirmed else "")
        )
    if orphans:
        report.append("Orphans: %s" % len(orphans))
        return "FAILURE", "\n".join(report), "Still present: %s" % "; ".join(orphans)
    report.append("Orphans: 0")

    owner = job.owner if job is not None else None
    for server in live:
        server.status = "HISTORICAL"
        server.save()
        try:
            server.update_or_create_decommission_event(
                "Instance terminated by the AI RAG Sandbox teardown", job, owner
            )
        except Exception as exc:  # history is nice to have; cleanup already passed
            set_progress("Could not add the decommission event for %s: %s" % (server.hostname, exc))
    return "SUCCESS", "\n".join(report), ""
