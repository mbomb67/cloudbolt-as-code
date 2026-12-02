"""
AI RAG Sandbox day-2 action: Change GPU Size.

Moves the sandbox to another GPU instance type: checks the type is offered
in the instance's availability zone and fits the account's "Running
On-Demand G and VT instances" vCPU quota, stops the instance, changes the
type, starts it (restoring the old type if EC2 cannot start the new one),
then confirms the GPUs with nvidia-smi through SSM and updates CloudBolt's
server record (CPU, memory, instance type, rate). The containers restart on
their own and Ollama uses every GPU it finds. Documents and accounts live on
the root volume and are kept.

Action input: rag_gpu_instance_type (STR; options list each size with quota
headroom).

Entry point: run(job, resource=None, **kwargs) -> (status, output, error)
"""
import html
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


def generate_options_for_rag_gpu_instance_type(resource=None, **kwargs):
    """Each GPU size with its vCPUs and whether it fits the quota now."""
    rag = _rag()
    resource = resource or kwargs.get("resource")
    current, quota, used = None, None, None
    if resource is not None:
        try:
            sb = rag.Sandbox(resource)
            current = sb.instance()["InstanceType"]
            quota, used = rag.gpu_quota(sb)
        except Exception:
            current = rag.cfv(resource, "rag_gpu_type")
    options = []
    for itype, spec in rag.GPU_TYPES.items():
        label = "%s: %s, %s vCPU" % (itype, spec["label"], spec["vcpus"])
        if itype == current:
            label += " (current)"
        elif quota is not None and used is not None:
            current_vcpus = rag.GPU_TYPES.get(current, {}).get("vcpus", 0)
            free = quota - used + current_vcpus
            if spec["vcpus"] > free:
                label += " - exceeds G quota (%s of %s vCPU free)" % (free, quota)
        options.append((itype, label))
    return options


def run(job, resource=None, **kwargs):
    rag = _rag()
    resource = _resolve_resource(job, resource, kwargs)
    target = html.unescape("{{ rag_gpu_instance_type }}").strip()
    try:
        sb = rag.Sandbox(resource)
        previous = rag.change_instance_type(sb, target, set_progress)

        set_progress("Updating CloudBolt's record of %s..." % sb.server.hostname)
        server = sb.server
        server.refresh_info()
        server.refresh_from_db()
        server.set_value_for_custom_field("instance_type", target)
        server.save()

        set_progress("Confirming the GPUs with nvidia-smi...")
        result, gpus = rag.run_guest(server, "status", {}, timeout=900)
        rag.verify_gpus(gpus, target)
    except rag.SandboxError as exc:
        return "FAILURE", "", str(exc)
    except Exception as exc:
        return "FAILURE", "", "GPU size change failed: %s" % exc
    rag.record_status(resource, result, gpus, target)
    return "SUCCESS", "Changed %s -> %s. nvidia-smi: %s. Chat: %s" % (
        previous, target, rag.gpu_summary(gpus), rag.cfv(resource, "rag_chat_url", "")), ""
