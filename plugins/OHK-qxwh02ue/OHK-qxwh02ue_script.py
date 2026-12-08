"""
AI RAG Sandbox day-2 action: Add User.

Creates an Open WebUI account on the sandbox for a named person, with the
role chosen (user or admin). A person who already has an account is left as
is. The temporary password is generated here, sent inside the script (never
printed by the guest) and shown once in this job's output for the requester
to pass on; for production, connect Open WebUI to the site's identity
provider instead.

Action inputs:
  rag_user_email (STR, required), rag_user_name (STR), rag_user_role (user|admin)

Entry point: run(job, resource=None, **kwargs) -> (status, output, error)
"""
import html
import importlib
import re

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
    email = html.unescape("{{ rag_user_email }}").strip().lower()
    name = html.unescape("{{ rag_user_name }}").strip()
    role = html.unescape("{{ rag_user_role }}").strip().lower() or "user"
    if not re.match(r"^[^@\s]+@[^@\s]+\.[A-Za-z0-9-]+$", email):
        return "FAILURE", "", "'%s' is not an email address." % email
    if role not in ("user", "admin"):
        return "FAILURE", "", "Role must be user or admin."
    try:
        sb = rag.Sandbox(resource)
        password = rag.random_password()
        set_progress("Creating an Open WebUI account for %s (%s)..." % (email, role))
        result, _gpus = rag.run_guest(
            sb.server, "add-user", {"email": email, "name": name, "role": role, "password": password}, timeout=600
        )
    except rag.SandboxError as exc:
        return "FAILURE", "", str(exc)
    rag.record_status(resource, result)
    user = result.get("user") or {}
    chat_url = rag.cfv(resource, "rag_chat_url", "")
    if user.get("created"):
        return "SUCCESS", (
            "Created %s as %s on %s. Temporary password: %s (ask them to change it under Settings > Account)."
            % (email, user.get("role", role), chat_url, password)
        ), ""
    return "SUCCESS", "%s already has an account on %s (role %s); nothing changed." % (
        email, chat_url, user.get("role")), ""
