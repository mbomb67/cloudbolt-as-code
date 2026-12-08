"""
AI RAG Sandbox build step 3: install the RAG stack on the GPU server.

Runs the shared module's cloud-agnostic install script through CloudBolt's
script channel (AWS Systems Manager here): checks the NVIDIA driver, Docker
and the NVIDIA Container Toolkit, pulls the pinned images, starts Ollama,
Qdrant and Open WebUI with Docker Compose, pulls the chat and embedding
models, and bootstraps Open WebUI: the owner's admin account, the "Sandbox
documents" knowledge base and the "Sandbox Assistant" model that answers
from it with citations. Then confirms the GPUs with nvidia-smi.

The owner's initial password is generated here, sent inside the script (SSM
deletes the temporary document right after sending) and stored on the
resource as an encrypted parameter; it is never printed.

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


def _owner(resource, job):
    profile = resource.owner or (job.owner if job is not None else None)
    user = getattr(profile, "user", None)
    email = (getattr(user, "email", "") or "").strip()
    username = getattr(user, "username", "") or "owner"
    name = (" ".join(filter(None, [getattr(user, "first_name", ""), getattr(user, "last_name", "")])) or username)
    if not email or "@" not in email:
        email = "%s@rag-sandbox.internal" % "".join(c for c in username.lower() if c.isalnum() or c in "._-")
    return email, name


def run(job, resource=None, **kwargs):
    rag = _rag()
    resource = _resolve_resource(job, resource, kwargs)
    if resource is None:
        return "FAILURE", "", "No resource on this job."
    rag.ensure_custom_fields()
    try:
        sb = rag.Sandbox(resource)
        chat_model = rag.cfv(resource, "rag_chat_model") or rag.DEFAULT_CHAT_MODEL
        email, name = _owner(resource, job)
        password = rag.cfv(resource, "rag_owner_password") or rag.random_password()
        resource.set_value_for_custom_field("rag_owner_email", email)
        resource.set_value_for_custom_field("rag_owner_password", password)
        resource.set_value_for_custom_field("rag_chat_model", chat_model)
        resource.set_value_for_custom_field("rag_embedding_model", rag.EMBEDDING_MODEL)

        set_progress("Waiting for the SSM agent on %s..." % sb.instance_id)
        if not rag.wait_for_ssm(sb):
            return "FAILURE", "", "The SSM agent on %s did not come online in 15 minutes." % sb.instance_id

        set_progress(
            "Installing the RAG stack (%s) and pulling %s and %s; this takes 10 to 20 minutes..."
            % (rag.STACK_VERSIONS, chat_model, rag.EMBEDDING_MODEL)
        )
        result, gpus = rag.run_guest(
            sb.server,
            "bootstrap",
            {"owner_email": email, "owner_name": name, "owner_password": password},
            install_settings=rag.guest_settings(sb, chat_model),
            timeout=3600,
        )
        itype = sb.instance()["InstanceType"]
        rag.verify_gpus(gpus, itype)
    except rag.SandboxError as exc:
        return "FAILURE", "", str(exc)
    except Exception as exc:
        return "FAILURE", "", "Install failed: %s" % exc

    chat_url = "http://%s" % sb.server.ip
    resource.set_value_for_custom_field("rag_chat_url", chat_url)
    resource.set_value_for_custom_field("rag_api_url", chat_url + "/api")
    resource.set_value_for_custom_field("rag_stack_versions", rag.STACK_VERSIONS)
    if not rag.cfv(resource, "rag_ingest_status"):
        resource.set_value_for_custom_field("rag_ingest_status", "No documents ingested yet")
    rag.record_status(resource, result, gpus, itype)

    owner = result.get("owner") or {}
    warm = result.get("warm") or {}
    if "chat_seconds" in warm:
        warm_note = " Chat model loaded and warmed up on the GPU in %ss." % warm["chat_seconds"]
    else:
        warm_note = " The chat model was not preloaded (%s); the first question loads it." % (
            warm.get("error") or "no result")
    return "SUCCESS", (
        "Sandbox ready at %s. GPUs: %s. Models: %s.%s Sign in as %s (%s); the initial password is on the "
        "resource's Sandbox tab."
        % (chat_url, rag.gpu_summary(gpus), ", ".join(result.get("models") or []), warm_note, email,
           "new account" if owner.get("created") else "existing account")
    ), ""
