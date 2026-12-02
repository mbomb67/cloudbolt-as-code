"""
Notebook Workspace XUI

Adds a Workspace tab to the Notebook Workspace resources of the Notebook
Workspace blueprint (BP-4zak747g): notebook_workspace resources carrying
notebook_ws_key. The tab shows the workspace's live state, size, owner,
start and last activity times, an Open workspace button when it is ready, the
collaborators it is shared with, and a button for each Day 2 action the viewer
may run (Start, Stop, Change size, Add and Remove Collaborator).

The hub is read through the jupyterhub_workspace shared module
(SHM-sihzp1eu) with the service token of the ConnectionInfo behind the
workspace's environment, never the viewer's credentials, so the view
re-checks the viewer's CloudBolt permission on the resource. The tab is one
synchronous render: a slow or unreachable hub shows an alert and the values
last stored on the resource instead of breaking the page. The module is
imported inside the view, so a CloudBolt without it shows an alert instead of
failing to load the extension.

Each button opens CloudBolt's own dialog for one of the blueprint's resource
actions, so approvals, permissions and job history apply.

Vendor API reference (the shared module cites each call site):
    https://jupyterhub.readthedocs.io/en/5.5.5/reference/rest-api.html
    https://jupyterhub.readthedocs.io/en/5.5.5/reference/sharing.html
"""

import importlib
import re

from django.db.models import Q
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils.dateparse import parse_datetime

from cbhooks.models import ResourceAction
from extensions.views import tab_extension, TabExtensionDelegate
from resources.models import Resource
from utilities.logger import ThreadLogger
from utilities.permissions import resource_action_permitted

logger = ThreadLogger(__name__)

TEMPLATES = "notebook_workspace/templates/"

# The jupyterhub_workspace shared module (SHM-sihzp1eu), imported lazily.
SHARED_MODULE = "shared_modules.jupyterhub_workspace"

# Viewing the tab needs VIEW_PERMISSION on the resource; every button is
# shown only when resource_action_permitted allows its action for the viewer.
VIEW_PERMISSION = "resource.view"

# Resource actions of the Notebook Workspace blueprint as (global id, label):
# matched by global id, else by label.
ACTION_START = ("RSA-zs56hs8m", "Start Workspace")
ACTION_STOP = ("RSA-e87e6021", "Stop Workspace")
ACTION_CHANGE_SIZE = ("RSA-fw0i0xk4", "Change Workspace Size")
ACTION_ADD_COLLABORATOR = ("RSA-giabsvam", "Add Collaborator")
ACTION_REMOVE_COLLABORATOR = ("RSA-xis76lrw", "Remove Collaborator")

# State name -> (badge text, badge style).
STATES = {
    "ready": ("Ready", "ok"),
    "starting": ("Starting", "info"),
    "stopping": ("Stopping", "info"),
    "stopped": ("Stopped", "muted"),
    "absent": ("Not found on the hub", "warn"),
}

HREF_RE = re.compile(r'href="([^"]+)"')


def _attr(resource, name):
    """Value of a custom field on the resource (exposed as an attribute), or ''."""
    try:
        value = getattr(resource, name)
    except AttributeError:
        return ""
    return "" if value in ("", None) else str(value)


def _url(value):
    """An http(s) URL from a URL custom field, which CloudBolt may render as
    an <a href> tag; '' for anything else."""
    text = str(value or "").strip()
    match = HREF_RE.search(text)
    if match:
        text = match.group(1)
    return text if text.startswith(("https://", "http://")) else ""


def _has_permission(profile, permission, resource):
    if getattr(profile, "is_cbadmin", False):
        return True
    try:
        return bool(profile.has_permission(permission, resource))
    except Exception:
        logger.exception("Permission check '%s' failed for resource %s", permission, resource.id)
        return False


def _action_url(profile, resource, action):
    """CloudBolt's own run dialog for the action when it is enabled, applies
    to the resource's blueprint and the viewer may run it on this resource
    (the checks the resource page's action sidebar applies), else ''."""
    global_id, label = action
    try:
        candidates = ResourceAction.objects.filter(enabled=True).filter(Q(global_id=global_id) | Q(label=label))
        for candidate in sorted(candidates.distinct(), key=lambda a: a.global_id != global_id):
            blueprint_ids = list(candidate.blueprints.values_list("id", flat=True))
            if blueprint_ids and resource.blueprint_id not in blueprint_ids:
                continue
            if not resource_action_permitted(profile, resource, candidate):
                continue
            return reverse("run_resource_action", args=[resource.id, candidate.id])
    except Exception:
        logger.exception("Could not resolve the '%s' action for resource %s", label, resource.id)
    return ""


def _when(value):
    """A hub timestamp (ISO 8601, UTC) as text for people, or '' when absent."""
    if not value:
        return ""
    try:
        parsed = parse_datetime(str(value))
    except ValueError:
        parsed = None
    return parsed.strftime("%Y-%m-%d %H:%M UTC") if parsed else str(value)


def _stored(resource, jhw):
    """The values last stored on the resource: the fallback when the hub
    cannot be read."""
    return {
        "state": _attr(resource, jhw.F_STATE),
        "size": _attr(resource, jhw.F_SIZE),
        "url": _url(_attr(resource, jhw.F_URL)),
        "collaborators": [c.strip() for c in _attr(resource, jhw.F_COLLABORATORS).split(",") if c.strip()],
        "started": "",
        "last_activity": "",
    }


def _live(resource, jhw):
    """Live values from the hub; refresh_resource also rewrites the
    resource's attributes from them."""
    client, _env = jhw.client_for_resource(resource)
    info = jhw.refresh_resource(resource, client) or {}
    return {
        "state": info.get("state") or "absent",
        "size": info.get("size") or _attr(resource, jhw.F_SIZE),
        "url": info.get("url") or _url(_attr(resource, jhw.F_URL)),
        "collaborators": list(info.get("collaborators") or []),
        "started": info.get("started") or "",
        "last_activity": info.get("last_activity") or "",
    }


def _context(request, resource):
    profile = request.get_user_profile()
    context = {"resource": resource, "title": _attr(resource, "notebook_ws_name") or resource.name}
    if not _has_permission(profile, VIEW_PERMISSION, resource):
        context["error"] = "You do not have permission to view this resource."
        return context
    try:
        jhw = importlib.import_module(SHARED_MODULE)
    except ImportError:
        context["error"] = "The jupyterhub_workspace shared module (SHM-sihzp1eu) is not on this CloudBolt."
        return context

    stale = False
    try:
        values = _live(resource, jhw)
    except Exception as exc:
        # HubError carries an admin-facing message; anything else is logged
        # and shown generically so the resource page still loads.
        if isinstance(exc, jhw.HubError):
            logger.warning("Hub call failed for resource %s: %s", resource.id, exc)
            context["error"] = str(exc)
        else:
            logger.exception("Workspace tab failed for resource %s", resource.id)
            context["error"] = "Could not read the workspace: {}".format(exc)
        values = _stored(resource, jhw)
        stale = True

    state = values["state"]
    if state:
        badge_text, badge_style = STATES.get(state, (state.capitalize(), "muted"))
    else:
        badge_text, badge_style = "Unknown", "muted"
    size = values["size"]
    try:
        size_text = jhw.size_label(size) if size else ""
    except Exception:
        size_text = size
    collaborators = values["collaborators"]

    context.update({
        "stale": stale,
        "state_text": badge_text,
        "state_style": "muted" if stale else badge_style,
        "size_text": size_text or size or "",
        "owner": _attr(resource, jhw.F_OWNER),
        "workspace_name": _attr(resource, jhw.F_NAME),
        "started": _when(values["started"]),
        "last_activity": _when(values["last_activity"]),
        "open_url": values["url"] if state == "ready" and not stale else "",
        "last_known_url": values["url"] if stale else "",
        "collaborators": sorted(collaborators),
        # An action that cannot apply to the current state is left out. With
        # the hub unreachable the state is only last known, so lifecycle
        # buttons stay off; the others still run their own checks.
        "start_url": _action_url(profile, resource, ACTION_START) if not stale and state in ("stopped", "absent") else "",
        "stop_url": _action_url(profile, resource, ACTION_STOP) if not stale and state == "ready" else "",
        "size_url": _action_url(profile, resource, ACTION_CHANGE_SIZE),
        "add_url": _action_url(profile, resource, ACTION_ADD_COLLABORATOR),
        "remove_url": _action_url(profile, resource, ACTION_REMOVE_COLLABORATOR) if collaborators else "",
    })
    return context


class WorkspaceTabDelegate(TabExtensionDelegate):
    """Notebook Workspace resources of the Notebook Workspace blueprint."""

    def should_display(self):
        resource_type = getattr(self.instance, "resource_type", None)
        if getattr(resource_type, "name", "") != "notebook_workspace":
            return False
        return bool(_attr(self.instance, "notebook_ws_key"))


@tab_extension(
    model=Resource,
    title="Workspace",
    delegate=WorkspaceTabDelegate,
    description="State, size, owner and collaborators of a notebook workspace, with its Open workspace button and Day 2 actions",
)
def notebook_workspace_tab(request, obj_id):
    resource = get_object_or_404(Resource, pk=obj_id)
    try:
        context = _context(request, resource)
    except Exception as exc:
        logger.exception("Workspace tab failed for resource %s", resource.id)
        context = {"resource": resource, "title": resource.name,
                   "error": "Could not load this tab: {}".format(exc)}
    return render(request, TEMPLATES + "workspace_tab.html", context)
