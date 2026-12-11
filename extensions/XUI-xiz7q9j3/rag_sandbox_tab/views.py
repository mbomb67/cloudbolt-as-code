"""
AI RAG Sandbox XUI

Adds a Sandbox tab to resources of resource type rag_sandbox (blueprint
BP-8q96hrmd). The tab takes the built-in Overview tab's place and starts with
what Overview held about the resource (owner, group, status, installed,
labels, rate) in one row under its title. Below that it makes no live call to
the sandbox: it renders the parameters the blueprint's actions record on the
Resource (chat and API URLs, models, GPU, document and chunk counts, ingestion
status, owner sign-in, users, bucket, allowed network, lease).

The tab's Add documents form posts to the rag_sandbox_upload route, which puts
the files in the sandbox's S3 bucket under uploads/ through the sandbox
server's AWS resource handler and then starts the Add AI RAG Sandbox Documents
resource action as a job, so ingestion is audited like any other action.
"""
import datetime
import importlib
import inspect
import os
import re
import threading

from django.http import JsonResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from cbhooks.models import ResourceAction
from extensions.views import tab_extension, TabExtensionDelegate
from resources.models import Resource
from utilities.logger import ThreadLogger
from utilities.permissions import resource_action_permitted

logger = ThreadLogger(__name__)


def _rag():
    """The blueprint's shared module, imported per call so a missing or
    failing module never stops CloudBolt from loading this extension."""
    return importlib.import_module("shared_modules.rag_sandbox")


def cfv(resource, name, default=None):
    value = resource.get_value_for_custom_field(name)
    return default if value in (None, "") else value


TEMPLATES = "rag_sandbox_tab/templates/"
RESOURCE_TYPE_NAME = "rag_sandbox"

# The pencil next to Labels opens CloudBolt's own label dialog, as on Overview.
LABELS_PERMISSION = "resource.manage_labels"

# Add AI RAG Sandbox Documents (plugins/OHK-1trxn0x6). The global id survives a
# repo sync; the name is the fallback for a copy imported without it.
ADD_DOCUMENTS_HOOK_ID = "OHK-1trxn0x6"
ADD_DOCUMENTS_HOOK_NAME = "Add AI RAG Sandbox Documents"

ALLOWED_EXTENSIONS = {".pdf", ".txt", ".md", ".docx", ".html", ".csv"}
MAX_FILES = 10
MAX_FILE_BYTES = 50 * 1024 * 1024


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _is_sandbox(resource):
    resource_type = getattr(resource, "resource_type", None)
    return bool(resource_type) and getattr(resource_type, "name", "") == RESOURCE_TYPE_NAME


def _is_admin(profile):
    # UserProfile.is_cbadmin: Django superuser or CloudBolt super admin
    # (accounts/models.py).
    return bool(getattr(profile, "is_cbadmin", False))


def _has_permission(profile, permission, resource):
    if _is_admin(profile):
        return True
    try:
        return bool(profile.has_permission(permission, resource))
    except Exception:
        logger.exception("Permission check '%s' failed for resource %s", permission, resource.id)
        return False


def _rate_display(resource):
    """The resource's rate as CloudBolt's Overview tab prints it, or '' when
    it has none (Overview leaves the row out then)."""
    try:
        return resource.get_rate_display() if resource.get_rate() else ""
    except Exception:
        logger.exception("Could not read the rate of resource %s", resource.id)
        return ""


def _add_documents_action(resource):
    """The enabled Add Documents ResourceAction that applies to this resource, or None."""
    try:
        actions = list(ResourceAction.objects.filter(enabled=True, hook__global_id=ADD_DOCUMENTS_HOOK_ID))
        if not actions:
            actions = list(ResourceAction.objects.filter(enabled=True, hook__name=ADD_DOCUMENTS_HOOK_NAME))
        for action in actions:
            blueprint_ids = list(action.blueprints.values_list("id", flat=True))
            if blueprint_ids and resource.blueprint_id not in blueprint_ids:
                continue
            return action
    except Exception:
        logger.exception("Could not resolve the Add Documents action for resource %s", resource.id)
    return None


def _can_run(profile, resource, action):
    if action is None:
        return False
    try:
        return bool(resource_action_permitted(profile, resource, action))
    except Exception:
        logger.exception("Permission check failed for resource %s", resource.id)
        return False


def _lease(resource):
    """(date text, note, state) for the Lease card; state is ok, warn, bad or none."""
    try:
        expiry = _rag().lease_expiry(resource)
    except Exception:
        expiry = None
    if not expiry:
        return "", "", "none"
    days = (expiry - datetime.date.today()).days
    if days < 0:
        return expiry.isoformat(), "expired", "bad"
    if days == 0:
        return expiry.isoformat(), "expires today", "warn"
    note = "%d day%s left" % (days, "" if days == 1 else "s")
    return expiry.isoformat(), note, ("warn" if days <= 3 else "ok")


def _users(resource):
    raw = cfv(resource, "rag_users", "") or ""
    return [line.strip() for line in str(raw).splitlines() if line.strip()]


def _safe_name(name):
    name = os.path.basename(name or "").replace(" ", "_")
    return re.sub(r"[^A-Za-z0-9._-]", "_", name).lstrip(".") or "document"


# ---------------------------------------------------------------------------
# Tab
# ---------------------------------------------------------------------------
# CloudBolt 2026.1.73 and later let a tab extension take a built-in tab's
# place: tab_extension(replaces="<slug>") puts the tab in that tab's slot
# (CMP-3592). On an AI RAG Sandbox, Sandbox takes Overview's slot and shows
# what Overview held about the resource (owner, group, status, installed,
# labels, rate) under its title. Older appliances have no such argument, and
# there the tab follows the built-in ones as before.
_REPLACES_SUPPORTED = "replaces" in inspect.signature(tab_extension).parameters
_tab_state = threading.local()


class _BuiltInTab(str):
    """Slug of the built-in tab an extension tab replaces, true only while
    that tab is shown. CloudBolt lets the last extension that names a slug
    decide that slot whether or not its own tab is shown, and the EKS, AKS,
    GKE, OpenShift, HCP Terraform and Notebook Workspace extensions' tabs
    also name Overview. A hidden tab whose slug is false names nothing and
    leaves the slot to the tab that is shown. The tab delegate records in
    _tab_state whether an AI RAG Sandbox is on the page, just before CloudBolt
    reads the slug, per thread because every request shares the extension
    object."""

    def __new__(cls, slug, kind):
        tab = super().__new__(cls, slug)
        tab.kind = kind
        return tab

    def __bool__(self):
        return bool(getattr(_tab_state, self.kind, False))


def _replaces(slug, kind):
    """tab_extension arguments that put a tab in a built-in tab's slot on
    resources of its kind."""
    return {"replaces": _BuiltInTab(slug, kind)} if _REPLACES_SUPPORTED else {}


class SandboxTabDelegate(TabExtensionDelegate):
    def should_display(self):
        shown = _is_sandbox(self.instance)
        _tab_state.sandbox = shown
        return shown


@tab_extension(
    model=Resource,
    title="Sandbox",
    delegate=SandboxTabDelegate,
    description="Owner, group, status and labels of an AI RAG Sandbox with its chat link, endpoints, ingestion status, access and document upload",
    **_replaces("overview", "sandbox")
)
def sandbox_tab(request, obj_id):
    resource = get_object_or_404(Resource, pk=obj_id)
    profile = request.get_user_profile()
    chat_url = cfv(resource, "rag_chat_url", "")
    lease_date, lease_note, lease_state = _lease(resource)

    show_password = _is_admin(profile) or (resource.owner is not None and resource.owner == profile)
    password = cfv(resource, "rag_owner_password", "") if show_password else ""

    upload_url = ""
    action = _add_documents_action(resource)
    if _can_run(profile, resource, action) and cfv(resource, "rag_bucket"):
        try:
            upload_url = reverse("rag_sandbox_upload", args=[resource.id])
        except Exception:
            # The route loads after the web service restarts following the
            # first sync; hide the form until then.
            upload_url = ""

    context = {
        "resource": resource,
        "profile": profile,
        # What the built-in Overview tab held, for the row under the title.
        "rate_display": _rate_display(resource),
        "labels_url": (
            reverse("resource_edit_tags", args=[resource.id])
            if _has_permission(profile, LABELS_PERMISSION, resource) else ""
        ),
        "ready": bool(chat_url),
        "chat_url": chat_url,
        "api_url": cfv(resource, "rag_api_url", ""),
        "chat_model": cfv(resource, "rag_chat_model", ""),
        "embedding_model": cfv(resource, "rag_embedding_model", ""),
        "stack_versions": cfv(resource, "rag_stack_versions", ""),
        "gpu_type": cfv(resource, "rag_gpu_type", ""),
        "gpu_summary": cfv(resource, "rag_gpu_summary", ""),
        "doc_count": cfv(resource, "rag_doc_count", 0),
        "chunk_count": cfv(resource, "rag_chunk_count", 0),
        "lease_date": lease_date,
        "lease_note": lease_note,
        "lease_state": lease_state,
        "ingest_status": cfv(resource, "rag_ingest_status", ""),
        "ingest_at": cfv(resource, "rag_ingest_at", ""),
        "bucket": cfv(resource, "rag_bucket", ""),
        "region": cfv(resource, "rag_region", ""),
        "owner_email": cfv(resource, "rag_owner_email", ""),
        "show_password": show_password,
        "password": password,
        "users": _users(resource),
        "allowed_cidr": cfv(resource, "rag_allowed_cidr", ""),
        "upload_url": upload_url,
        "allowed_extensions": ",".join(sorted(ALLOWED_EXTENSIONS)),
        "max_files": MAX_FILES,
        "max_mb": MAX_FILE_BYTES // (1024 * 1024),
    }
    return render(request, TEMPLATES + "rag_sandbox_tab.html", context)


# ---------------------------------------------------------------------------
# Upload
# ---------------------------------------------------------------------------
def _error(message, status):
    return JsonResponse({"ok": False, "error": message}, status=status)


@require_POST
def upload(request, resource_id):
    """Put uploaded documents in the sandbox's bucket, then run Add Documents."""
    resource = get_object_or_404(Resource, pk=resource_id)
    profile = request.get_user_profile()
    if not _is_sandbox(resource):
        return _error("This resource is not an AI RAG Sandbox.", 404)

    action = _add_documents_action(resource)
    if action is None:
        return _error("The Add Documents action is not available for this sandbox.", 404)
    if not _can_run(profile, resource, action):
        return _error("You do not have permission to add documents to this sandbox.", 403)

    files = request.FILES.getlist("files")
    if not 1 <= len(files) <= MAX_FILES:
        return _error("Choose between 1 and %d files." % MAX_FILES, 400)
    for f in files:
        ext = os.path.splitext(f.name or "")[1].lower()
        if ext not in ALLOWED_EXTENSIONS:
            return _error(
                "%s: file type not allowed (use %s)." % (f.name, ", ".join(sorted(ALLOWED_EXTENSIONS))), 400
            )
        if f.size > MAX_FILE_BYTES:
            return _error("%s is larger than %d MB." % (f.name, MAX_FILE_BYTES // (1024 * 1024)), 400)

    bucket = cfv(resource, "rag_bucket")
    if not bucket:
        return _error("The sandbox has no document bucket recorded yet.", 409)

    # Failures below are logged with their details; the browser gets a fixed
    # message so exception text (AWS errors, paths) never reaches the page.
    keys = []
    try:
        rag = _rag()
    except Exception:
        logger.exception("The rag_sandbox shared module did not import")
        return _error("The AI RAG Sandbox shared module is not installed. Details are in the CloudBolt log.", 500)
    try:
        s3 = rag.Sandbox(resource).client("s3")
        for f in files:
            key = "uploads/" + _safe_name(f.name)
            f.seek(0)
            s3.upload_fileobj(f, bucket, key)
            keys.append(key)
    except Exception:
        logger.exception("Upload to bucket %s failed for resource %s", bucket, resource.id)
        return _error("Upload to the sandbox's bucket failed. Details are in the CloudBolt log.", 502)

    try:
        started = action.run_hook_as_job(
            owner=profile, resources=[resource], context={"rag_document_urls": ""}
        )
    except Exception:
        logger.exception("Could not start Add Documents for resource %s", resource.id)
        return _error("Files uploaded, but Add Documents did not start. Run it from the Actions menu; "
                      "details are in the CloudBolt log.", 502)

    jobs = [j for j in (started if isinstance(started, (list, tuple)) else []) if getattr(j, "id", None)]
    if not jobs:
        return JsonResponse({
            "ok": True, "uploaded": keys, "job_id": None, "job_url": "",
            "message": "Files uploaded. Add Documents needs approval or did not start; run it from the Actions menu.",
        })
    job = jobs[0]
    return JsonResponse({
        "ok": True, "uploaded": keys, "job_id": job.id, "job_url": "/jobs/%s/" % job.id,
        "message": "Uploaded %d file%s. Add Documents is running." % (len(keys), "" if len(keys) == 1 else "s"),
    })
