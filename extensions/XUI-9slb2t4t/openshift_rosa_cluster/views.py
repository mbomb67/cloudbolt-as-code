"""
Red Hat OpenShift on AWS Cluster XUI

Adds two tabs for Red Hat OpenShift Service on AWS (ROSA Classic) clusters
that CloudBolt discovered (blueprint BP-cxdjsgis):

- Machine Pools, on resources of type openshift_cluster: one summary card of
  the cluster's facts (state, OpenShift version, region, API URL, console, and
  whether an OpenShift Virtualization resource handler is linked, which the
  power schedule needs to stop virtual machines first), then a table of the
  cluster's machine pools with node count, autoscaling, zones, the pool's
  power schedule state, and its next scheduled change.
- Power Schedule, on resources of type openshift_machine_pool that have no
  servers (CloudBolt then shows its own tab, which takes the same slug): the
  pool's weekly schedule in the summary CloudBolt's own tab draws, its state,
  last applied change, next change, saved node count, the virtual machines
  that will be started again, and a button that opens the Start or Stop
  OpenShift Machine Pool action.

Both tabs read CloudBolt's database only (the cluster and machine pool
resources and their custom fields); no call to Red Hat is made when a page
loads. The rosa_machine_pools shared module (SHM-rqbeibxt) supplies the
schedule status. It is imported inside each view, so a CloudBolt without it
shows an alert instead of failing to load the extension. Every panel
re-checks the viewer's CloudBolt permission on the resource. The button starts
a resource action as a CloudBolt job, so approvals, permissions and job
history apply; it appears only when the action is synced, applies to the
resource's blueprint and the viewer may run it (resource_action_permitted).
"""

import importlib
import inspect
import threading
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from django.core.exceptions import PermissionDenied
from django.db.models import Q
from django.http import Http404, HttpResponseRedirect
from django.shortcuts import get_object_or_404, render
from django.urls import NoReverseMatch, reverse

from cbhooks.models import ResourceAction
from extensions.views import tab_extension, TabExtensionDelegate
from resources.models import Resource
from utilities.decorators import dialog_view
from utilities.logger import ThreadLogger
from utilities.permissions import resource_action_permitted

logger = ThreadLogger(__name__)

TEMPLATES = "openshift_rosa_cluster/templates/"

# The rosa_machine_pools shared module (SHM-rqbeibxt), imported lazily.
SHARED_MODULE = "shared_modules.rosa_machine_pools"

# Resource types the tabs belong on; the module's CLUSTER_RESOURCE_TYPE and
# POOL_RESOURCE_TYPE hold the same names.
CLUSTER_RESOURCE_TYPE = "openshift_cluster"
POOL_RESOURCE_TYPE = "openshift_machine_pool"
# Used when the shared module is not on this CloudBolt (the button is then
# still offered, as the action may exist without the module).
DEFAULT_ACTION_NAME = "Start or Stop OpenShift Machine Pool"
DEFAULT_JOB_NAME = "Scale OpenShift Machine Pools on Power Schedule"

# Viewing the tabs needs VIEW_PERMISSION on the resource.
VIEW_PERMISSION = "resource.view"

# CloudBolt's own permissions for a resource's power schedule, and the URL
# name of the stock dialog that edits it (resources/views.py
# resource_edit_power_schedule). The dialog needs no servers on the resource.
PERM_VIEW_POWER_SCHEDULE = "resource.view_power_schedule"
PERM_MANAGE_POWER_SCHEDULE = "resource.manage_power_schedule"
EDIT_POWER_SCHEDULE_URL = "resource_edit_power_schedule"
# The Machine Pools table opens its own wrapper of that dialog so that saving
# returns to the cluster's Machine Pools tab (the tab slug is its lower-cased
# title).
CLUSTER_TAB_HASH = "#tab-machine-pools"
# Machine pool id of the default pool; the schedule job refuses to scale it to
# zero (rosa_machine_pools._converge_off), and it refuses autoscaled pools.
DEFAULT_POOL_ID = "worker"


class PanelError(Exception):
    """A readable problem the panel shows instead of a traceback."""


# ---------------------------------------------------------------------------
# Shared module, resource and permission helpers
# ---------------------------------------------------------------------------
def _rosa():
    """The rosa_machine_pools shared module, or PanelError when it is not synced."""
    try:
        return importlib.import_module(SHARED_MODULE)
    except ImportError:
        raise PanelError("The rosa_machine_pools shared module (SHM-rqbeibxt) is not on this CloudBolt.")
    except Exception as exc:
        # A half-synced or broken module must never fail a tab.
        logger.warning("The rosa_machine_pools shared module could not be imported", exc_info=True)
        raise PanelError("The rosa_machine_pools shared module could not be loaded: {}".format(exc))


def _attr(resource, name):
    """Value of a custom field on the resource (exposed as an attribute), or None."""
    try:
        value = getattr(resource, name)
    except AttributeError:
        return None
    if value in ("", None):
        return None
    return value


def _type_name(resource):
    return getattr(getattr(resource, "resource_type", None), "name", "") or ""


def _has_permission(profile, permission, resource):
    if getattr(profile, "is_cbadmin", False):
        return True
    try:
        return bool(profile.has_permission(permission, resource))
    except Exception:
        logger.exception("Permission check '%s' failed for resource %s", permission, resource.id)
        return False


def _can_view(profile, resource):
    return _has_permission(profile, VIEW_PERMISSION, resource)


def _action_for(profile, resource, name):
    """The enabled resource action labelled ``name`` (or whose plugin is named
    ``name``), when it applies to the resource's blueprint and the viewer may
    run it on this resource (the checks the resource page's action sidebar
    applies), else None."""
    try:
        actions = ResourceAction.objects.filter(enabled=True).filter(Q(label=name) | Q(hook__name=name))
        for action in actions.distinct():
            blueprint_ids = list(action.blueprints.values_list("id", flat=True))
            if blueprint_ids and resource.blueprint_id not in blueprint_ids:
                continue
            if not resource_action_permitted(profile, resource, action):
                continue
            return action
    except Exception:
        logger.exception("Could not resolve the '%s' action for resource %s", name, resource.id)
    return None


def _action_url(profile, resource, name):
    """CloudBolt's own run dialog for the action, or '' when unavailable."""
    action = _action_for(profile, resource, name)
    if action is None:
        return ""
    return reverse("run_resource_action", args=[resource.id, action.id])


def _action_name():
    try:
        return _rosa().ACTION_NAME
    except PanelError:
        return DEFAULT_ACTION_NAME


def _job_name():
    try:
        return _rosa().RECURRING_JOB_NAME
    except PanelError:
        return DEFAULT_JOB_NAME


def _cluster_name(resource):
    return _attr(resource, "rosa_cluster_name") or resource.name


# ---------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------
def _pill(text, style, icon, spin=False):
    return {"text": text, "style": style, "icon": icon, "spin": spin}


# Cluster.state values the OpenShift Cluster Manager reports.
# https://github.com/openshift-online/ocm-api-model/blob/main/model/clusters_mgmt/v1/cluster_state_type.model
CLUSTER_STATE_TEXT = {
    "ready": "Ready",
    "installing": "Installing",
    "pending": "Pending",
    "validating": "Validating",
    "waiting": "Waiting",
    "uninstalling": "Uninstalling",
    "error": "Error",
    "hibernating": "Hibernating",
    "resuming": "Resuming",
    "powering_down": "Powering down",
}


def _state_pill(state):
    """The cluster state, as last recorded by discovery, as a pill."""
    state = str(state or "").lower()
    text = CLUSTER_STATE_TEXT.get(state, state.replace("_", " ").capitalize() or "Unknown")
    if state == "ready":
        return _pill(text, "ok", "bi-check-circle-fill")
    if state == "error":
        return _pill(text, "bad", "bi-x-circle-fill")
    if state in ("installing", "pending", "validating", "waiting", "uninstalling", "resuming", "powering_down"):
        return _pill(text, "live", "bi-arrow-repeat", spin=True)
    if state == "hibernating":
        return _pill(text, "muted", "bi-moon-stars-fill")
    return _pill(text, "muted", "bi-question-circle")


def _schedule_time(iso_utc, tz_name, with_date=False):
    """An ISO UTC time (2026-12-14T14:00:00Z) as 'Monday 8:00 AM' in the
    schedule's time zone, or '' when it cannot be read."""
    try:
        when = datetime.strptime(iso_utc, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return ""
    suffix = ""
    try:
        local = when.astimezone(ZoneInfo(tz_name))
    except Exception:
        # No usable zone: say so rather than print UTC under another zone's name.
        local, suffix = when, " UTC"
    clock = local.strftime("%I:%M %p").lstrip("0")
    if with_date:
        return "{} {}, {}{}".format(local.strftime("%a"), local.strftime("%b %d"), clock, suffix)
    return "{} {}{}".format(local.strftime("%A"), clock, suffix)


def _state_text(state):
    """The pool's schedule state as a pill."""
    if state == "on":
        return _pill("Running", "ok", "bi-check-circle-fill")
    if state == "off":
        return _pill("Scaled to zero", "muted", "bi-moon-stars-fill")
    if state == "stopping":
        return _pill("Stopping", "live", "bi-arrow-repeat", spin=True)
    if state == "starting":
        return _pill("Starting", "live", "bi-arrow-repeat", spin=True)
    if state == "stop failed":
        return _pill("Stop failed", "bad", "bi-x-circle-fill")
    if state == "start failed":
        return _pill("Start failed", "bad", "bi-x-circle-fill")
    return _pill("Not applied yet", "muted", "bi-dash-circle")


# Stored schedule states that say something the node count cannot.
_TRANSITION_STATES = ("stopping", "starting", "stop failed", "start failed")


def _pool_status(state, nodes):
    """The pool's power state as a pill, for every pool whether or not it has a
    schedule: an in-progress or failed change the job recorded, else Running
    or Scaled to zero from the node count (the stored on/off state when the
    count is unknown), else None."""
    if state in _TRANSITION_STATES:
        return _state_text(state)
    try:
        count = int(nodes)
    except (TypeError, ValueError):
        count = None
    if count is None:
        return _state_text(state) if state in ("on", "off") else None
    return _state_text("on" if count > 0 else "off")


def _next_change(status, tz_name):
    """'Scales to zero Mon, Dec 14, 8:00 AM' or 'Starts ...', or ''."""
    when = _schedule_time(status.get("next_time_utc"), tz_name, with_date=True)
    if not when:
        return ""
    if status.get("next_action") == "off":
        return "Scales to zero {}".format(when)
    if status.get("next_action") == "on":
        return "Starts {}".format(when)
    return ""


def _pool_resources(cluster):
    """The cluster's ACTIVE machine pool sub-resources, by name."""
    return Resource.objects.filter(
        parent_resource=cluster, resource_type__name=POOL_RESOURCE_TYPE, lifecycle="ACTIVE"
    ).order_by("name")


# ---------------------------------------------------------------------------
# Panels (HTML fragments loaded asynchronously by the tabs)
# ---------------------------------------------------------------------------
def _panel(request, resource_id, template, build):
    resource = get_object_or_404(Resource, pk=resource_id)
    profile = request.get_user_profile()
    if not _can_view(profile, resource):
        context = {"error": "You do not have permission to view this resource."}
    else:
        try:
            context = build(resource, profile)
        except PanelError as exc:
            context = {"error": str(exc)}
        except Exception as exc:
            logger.exception("Panel %s failed for resource %s", template, resource.id)
            context = {"error": "Could not load this panel: {}".format(exc)}
    context["resource"] = resource
    return render(request, TEMPLATES + template, context)


# ---------------------------------------------------------------------------
# Machine Pools tab (cluster resources)
# ---------------------------------------------------------------------------
def _schedule_form_class():
    """CloudBolt's own power schedule form (infrastructure/forms.py), or None
    on a CloudBolt that does not have it."""
    try:
        from infrastructure.forms import PowerScheduleForm
    except ImportError:
        return None
    return PowerScheduleForm


def _edit_schedule_url(cluster, pool):
    """The dialog the pencil on a pool's row opens: this extension's wrapper
    of the stock dialog, or the stock dialog itself when the form class is
    missing (saving then returns to the pool's page)."""
    try:
        if _schedule_form_class() is None:
            return reverse(EDIT_POWER_SCHEDULE_URL, args=[pool.id])
        return reverse("openshift_rosa_edit_pool_schedule", args=[cluster.id, pool.id])
    except NoReverseMatch:
        return ""


def _machine_pools_context(resource, profile):
    if _type_name(resource) != CLUSTER_RESOURCE_TYPE:
        raise PanelError("This resource is not an OpenShift cluster.")
    rosa = _rosa()

    # The handler itself is never shown to viewers, only whether one is linked.
    virtualization = bool(_attr(resource, "rosa_rh_id"))

    rows = []
    for pool in _pool_resources(resource):
        status = rosa.power_schedule_status(pool) or {}
        tz_name = status.get("timezone") or ""
        has_schedule = bool(status.get("has_schedule"))
        try:
            url = pool.get_absolute_url()
        except Exception:
            url = ""
        autoscaling = _attr(pool, "rosa_pool_autoscaling") or "off"
        zones = [z.strip() for z in str(_attr(pool, "rosa_pool_availability_zones") or "").split(",") if z.strip()]
        state = status.get("state") or ""
        nodes = _attr(pool, "rosa_pool_replicas")
        is_default = _attr(pool, "rosa_pool_id") == DEFAULT_POOL_ID
        edit_url, edit_blocked = "", ""
        if _has_permission(profile, PERM_MANAGE_POWER_SCHEDULE, pool):
            if is_default:
                edit_blocked = "The default worker pool cannot be scheduled"
            elif autoscaling != "off":
                edit_blocked = "Turn autoscaling off to schedule this pool"
            else:
                edit_url = _edit_schedule_url(resource, pool)
        rows.append({
            "name": pool.name,
            "url": url,
            "instance_type": _attr(pool, "rosa_pool_instance_type") or "",
            "nodes": nodes,
            "autoscaling": autoscaling,
            "autoscaled": autoscaling != "off",
            "zones": zones,
            "has_schedule": has_schedule,
            "timezone": tz_name if has_schedule else "",
            "status": _pool_status(state, nodes),
            "next": _next_change(status, tz_name) if has_schedule else "",
            "edit_url": edit_url,
            "edit_blocked": edit_blocked,
        })

    return {
        "cluster": {
            "state": _state_pill(_attr(resource, "rosa_cluster_state")),
            "version": _attr(resource, "rosa_openshift_version") or "",
            "region": _attr(resource, "rosa_region") or "",
            "api_url": _attr(resource, "rosa_api_url") or "",
            "console_url": _attr(resource, "rosa_console_url") or "",
            "virtualization": virtualization,
        },
        "rows": rows,
    }


def machine_pools_panel(request, resource_id):
    return _panel(request, resource_id, "machine_pools_panel.html", _machine_pools_context)


@dialog_view
def edit_pool_schedule(request, resource_id, pool_id):
    """CloudBolt's own Edit Power Control Schedule dialog (resources/views.py
    resource_edit_power_schedule) for one machine pool, built, validated and
    saved the way that view does, except that saving returns to the cluster's
    Machine Pools tab. The stock view returns to the page the dialog was opened
    from, which is not a page of this extension when opened from the table."""
    cluster = get_object_or_404(Resource, pk=resource_id)
    pool = get_object_or_404(Resource, pk=pool_id, parent_resource=cluster, resource_type__name=POOL_RESOURCE_TYPE)
    profile = request.get_user_profile()
    if _type_name(cluster) != CLUSTER_RESOURCE_TYPE:
        raise Http404("This resource is not an OpenShift cluster.")
    if not _can_view(profile, cluster) or not _has_permission(profile, PERM_MANAGE_POWER_SCHEDULE, pool):
        raise PermissionDenied("You do not have permission to edit this machine pool's power schedule.")
    form_class = _schedule_form_class()
    if form_class is None:
        raise Http404("This CloudBolt has no power schedule form.")

    if request.method == "POST":
        form = form_class(request.POST, resource=pool)
        if form.is_valid():
            form.save(pool, profile=profile)
            # A new query string makes the browser reload the page; the same
            # address with only a tab anchor would not.
            target = "{}?schedule={}{}".format(
                cluster.get_absolute_url(), int(datetime.now().timestamp()), CLUSTER_TAB_HASH
            )
            # dialog_view turns a redirect response into the JSON the dialog
            # script follows; any other response object is not accepted.
            return HttpResponseRedirect(target)
    else:
        form = form_class(resource=pool)

    return {
        "title": "Edit power schedule: {}".format(pool.name),
        "dialog_view_custom_template": "v5/power_schedule/edit_power_schedule.html",
        "server_or_resource": pool,
        "server_or_resource_str": "resource",
        "form": form,
        "use_ajax": True,
        "action_url": reverse("openshift_rosa_edit_pool_schedule", args=[cluster.id, pool.id]),
        "submit": "Save",
    }


# ---------------------------------------------------------------------------
# Power Schedule tab (machine pool resources)
# ---------------------------------------------------------------------------
# The schedule itself is CloudBolt's own: the fields every Resource carries,
# edited with the stock dialog (resource_edit_power_schedule), which works on
# a resource without servers. The built-in tab is hidden on such a resource,
# so this tab shows the same weekly summary. The recurring job applies the
# schedule to the pool; the rosa_machine_pools shared module reports what it
# last did.
def _power_schedule_status(resource):
    """The module's power_schedule_status dict, or None when the module cannot
    be loaded or the lookup fails (database only)."""
    try:
        rosa = _rosa()
    except PanelError:
        return None
    try:
        return rosa.power_schedule_status(resource)
    except Exception:
        logger.exception("Power schedule status failed for resource %s", resource.id)
        return None


MINUTES_PER_WEEK = 7 * 24 * 60


def _hours_on_per_week(on_times, off_times):
    """Hours per week a schedule is in the on state, from its (day, hour, slot)
    on and off times, or None unless it has both kinds. Events are ordered by
    (day, hour, slot) and the week wraps: the state before the first event is
    the state the last one set."""
    if not on_times or not off_times:
        return None
    events = sorted(
        [(d * 1440 + h * 60 + slot, 1) for d, h, slot in on_times]
        + [(d * 1440 + h * 60 + slot, 0) for d, h, slot in off_times]
    )
    on_minutes = 0
    for index, (minute, kind) in enumerate(events):
        if kind != 1:
            continue
        following = events[(index + 1) % len(events)][0]
        on_minutes += (following - minute) % MINUTES_PER_WEEK
    return on_minutes / 60.0


def _hours_text(value):
    return "{:.2f}".format(value).rstrip("0").rstrip(".")


def _schedule_hours(resource):
    """{"on", "off"} text for hours per week, a dash for each when the
    schedule has only on times or only off times."""
    dash = {"on": "—", "off": "—"}
    try:
        on_times = [(r.day_of_week, r.hour, r.time_slot) for r in resource.power_on_scheduled_times.all()]
        off_times = [(r.day_of_week, r.hour, r.time_slot) for r in resource.power_off_scheduled_times.all()]
        hours_on = _hours_on_per_week(on_times, off_times)
    except Exception:
        logger.warning("Power schedule hours unavailable for resource %s", resource.id)
        return dash
    if hours_on is None:
        return dash
    return {"on": _hours_text(hours_on), "off": _hours_text(MINUTES_PER_WEEK / 60.0 - hours_on)}


def _power_schedule_context(resource, profile):
    if _type_name(resource) != POOL_RESOURCE_TYPE:
        raise PanelError("This resource is not an OpenShift machine pool.")
    if not _has_permission(profile, PERM_VIEW_POWER_SCHEDULE, resource):
        raise PanelError("You do not have permission to view this resource's power schedule.")
    raw = _power_schedule_status(resource)
    # A schedule exists when it has on times or off times, as the engine reads
    # it (the stock has_power_schedule counts on times only).
    if raw is not None:
        has_schedule = bool(raw.get("has_schedule"))
    else:
        has_schedule = bool(
            resource.power_on_scheduled_times.exists() or resource.power_off_scheduled_times.exists()
        )
    tz_name = ""
    if has_schedule:
        tz_name = (raw or {}).get("timezone") or ""
        if not tz_name:
            row = resource.power_on_scheduled_times.first() or resource.power_off_scheduled_times.first()
            tz_name = row.timezone if row is not None else resource.power_schedule_timezone

    envelope = ""
    if has_schedule:
        try:
            envelope = resource.power_schedule_envelope()
        except Exception:
            logger.exception("Could not build the power schedule envelope of resource %s", resource.id)

    edit_url = ""
    if _has_permission(profile, PERM_MANAGE_POWER_SCHEDULE, resource):
        try:
            edit_url = reverse(EDIT_POWER_SCHEDULE_URL, args=[resource.id])
        except NoReverseMatch:
            edit_url = ""

    status = None
    saved_vms = []
    if raw is not None:
        saved = raw.get("saved_replicas")
        saved_vms = [
            {
                "namespace": vm.get("namespace") or "",
                "name": vm.get("name") or "",
                "run_strategy": vm.get("run_strategy") or "",
            }
            for vm in raw.get("saved_vms") or []
        ]
        status = {
            "state": _state_text(raw.get("state") or ""),
            "since": (
                _schedule_time(raw.get("transition_started"), tz_name, with_date=True)
                if raw.get("state") in ("stopping", "starting") else ""
            ),
            "failed": raw.get("state") in ("stop failed", "start failed"),
            "last_applied": _schedule_time(raw.get("last_applied"), tz_name, with_date=True),
            "next": _next_change(raw, tz_name) if has_schedule else "",
            "saved_replicas": saved,
        }

    return {
        "has_schedule": has_schedule,
        "timezone": tz_name,
        "envelope": envelope,
        "edit_url": edit_url,
        "status": status,
        "status_unavailable": raw is None,
        "hours": _schedule_hours(resource) if has_schedule else None,
        # True only when the module found the job missing or disabled.
        "engine_missing": raw is not None and raw.get("engine_enabled") is False,
        "job_name": _job_name(),
        "saved_vms": saved_vms,
    }


def power_schedule_panel(request, resource_id):
    return _panel(request, resource_id, "pool_schedule_panel.html", _power_schedule_context)


# ---------------------------------------------------------------------------
# Tabs
# ---------------------------------------------------------------------------
# CloudBolt 2026.1.73 and later let a tab extension take a built-in tab's
# place: tab_extension(replaces="<slug>") puts the tab in that tab's slot
# (CMP-3592). On a cluster, Machine Pools takes Sub-Resources' slot. Older
# appliances have no such argument, and there the tab follows the built-in
# ones as before.
_REPLACES_SUPPORTED = "replaces" in inspect.signature(tab_extension).parameters
_tab_state = threading.local()


class _BuiltInTab(str):
    """Slug of the built-in tab an extension tab replaces, true only while
    that tab is shown. CloudBolt lets the last extension that names a slug
    decide that slot whether or not its own tab is shown, and the cluster tabs
    of several extensions name the same slug. A hidden tab whose slug is false
    names nothing and leaves the slot to the tab that is shown. The delegate
    records in _tab_state whether its kind of resource is on the page, just
    before CloudBolt reads the slug, per thread because every request shares
    the extension object."""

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


class ClusterTabDelegate(TabExtensionDelegate):
    """OpenShift cluster resources discovered from Red Hat OpenShift Cluster Manager."""

    def should_display(self):
        shown = _type_name(self.instance) == CLUSTER_RESOURCE_TYPE
        _tab_state.cluster = shown
        return shown


class PowerScheduleTabDelegate(TabExtensionDelegate):
    """Machine pools, for viewers who may see the resource's power schedule.
    Not when the resource has servers: CloudBolt then shows its own Power
    Schedule tab, which takes the same slug (power-schedule)."""

    def should_display(self):
        if _type_name(self.instance) != POOL_RESOURCE_TYPE:
            return False
        if self.instance.server_set.exclude(status="HISTORICAL").exists():
            return False
        return _has_permission(self.viewer, PERM_VIEW_POWER_SCHEDULE, self.instance)


@tab_extension(
    model=Resource,
    title="Machine Pools",
    delegate=ClusterTabDelegate,
    description="OpenShift cluster facts and its machine pools with their power schedule state",
    **_replaces("sub-resources", "cluster")
)
def openshift_rosa_machine_pools_tab(request, obj_id):
    resource = get_object_or_404(Resource, pk=obj_id)
    return render(request, TEMPLATES + "machine_pools_tab.html", {
        "resource": resource,
        "cluster_name": _cluster_name(resource),
        "panel_url": reverse("openshift_rosa_machine_pools_panel", args=[resource.id]),
    })


@tab_extension(
    model=Resource,
    title="Power Schedule",
    delegate=PowerScheduleTabDelegate,
    description="Weekly power schedule that scales an OpenShift machine pool to zero and back, with its current state",
)
def openshift_rosa_power_schedule_tab(request, obj_id):
    resource = get_object_or_404(Resource, pk=obj_id)
    return render(request, TEMPLATES + "pool_schedule_tab.html", {
        "resource": resource,
        "pool_name": resource.name,
        "schedule_url": reverse("openshift_rosa_power_schedule_panel", args=[resource.id]),
        "action_url": _action_url(request.get_user_profile(), resource, _action_name()),
    })
