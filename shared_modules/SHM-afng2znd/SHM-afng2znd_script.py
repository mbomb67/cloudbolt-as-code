"""
Shared module: gke_power_schedule

Makes a Google Kubernetes Engine Standard cluster follow CloudBolt's power
schedule. CloudBolt's own resource power schedule (the on and off times on the
cluster resource) only acts on servers, so the recurring job Scale GKE Node
Pools on Power Schedule (RECURRING_JOB_NAME, plugins/OHK-k5dwomc6) calls this
module every 15 minutes. GKE has no cluster stop: at a scheduled off every
node pool is resized to zero nodes, and at the next scheduled on the sizes
saved at the off are restored. A node pool whose GKE Node Pool sub-resource has
the power schedule policy "always_on" (cluster_power_schedule, SHM-uvuwh2u4)
is never scaled down; one that is always_on yet held at zero is restored.

  start_power_schedule / finish_power_schedules / apply_power_schedule
      The two phases of one run, and both for one cluster.
  restore_always_on_pools(cluster_resource, now_utc, only=None)
      Restores always_on pools the schedule still holds at zero, now.
  next_step(kind, pool_json, total_nodes, entry, zones)
      What a node pool still needs for a scheduled on or off (pure).
  schedule_boundary / next_boundary / power_schedule_status
      What a UI shows about a cluster's schedule; never raises.

Import from plugins as::

    from shared_modules import gke_power_schedule

Shared-module code is cached by the running CloudBolt process: after changing
this file and syncing, restart CloudBolt for the change to take effect.
"""

import json
import math
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from common.methods import set_progress
from infrastructure.models import CustomField
from shared_modules.cluster_power_schedule import POLICY_ALWAYS_ON, pool_policy
from shared_modules.gcp_gke import (
    SCHEDULE_SAVED_SIZES_FIELD,
    GKEError,
    cluster_for_resource,
    describe_hold,
    is_busy_error,
    pool_sub_resources,
    pool_zones,
    schedule_holds,
    upsert_pool_sub_resource,
)
from utilities.logger import ThreadLogger

logger = ThreadLogger(__name__)

POLL_SECONDS = 15

# The schedule maths below (schedule_events through _iso) is a copy of
# shared_modules/SHM-uj1izdsm (eks_nodegroups), kept separate on purpose so
# the two clouds do not depend on each other. It is a candidate for one
# shared schedule module later.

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


# ---------------------------------------------------------------------------
# Power schedule: the cluster resource
# ---------------------------------------------------------------------------

RECURRING_JOB_NAME = "Scale GKE Node Pools on Power Schedule"
SCHEDULE_STATE_FIELD = "gke_schedule_state"
SCHEDULE_LAST_APPLIED_FIELD = "gke_schedule_last_applied"
# A boundary is acted on only while it is at most this old, so a schedule set
# in the evening does not shut the cluster down at once, and a missed tick is
# still caught by the next one.
MAX_BOUNDARY_AGE = timedelta(minutes=60)

# Cluster statuses in which no node pool change can be made now; the next run
# tries again. RECONCILING and DEGRADED still take node pool operations (GKE
# refuses one that clashes, which is retried).
# https://cloud.google.com/kubernetes-engine/docs/reference/rest/v1/projects.locations.clusters#Status
CLUSTER_BUSY_STATUSES = ("PROVISIONING", "STOPPING", "ERROR")
# Node pool statuses in which GKE takes a new operation.
# https://cloud.google.com/kubernetes-engine/docs/reference/rest/v1/projects.locations.clusters.nodePools#status
POOL_SETTLED_STATUSES = ("RUNNING", "RUNNING_WITH_ERROR")

SCHEDULE_FIELDS = [
    (
        SCHEDULE_STATE_FIELD,
        "Power Schedule State",
        "STR",
        "on when the node pools run at their normal size, off when the power schedule "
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
        "Node pool sizes and autoscaling settings saved when the power schedule scaled them to zero, "
        "as JSON, restored at the next scheduled on.",
    ),
]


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
                "show_as_attribute": True,
                "show_on_servers": False,
            },
        )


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


def _blank_result(cluster, action="none", boundary=None):
    return {
        "cluster": cluster,
        "action": action,
        "boundary": boundary,
        "changed": [],
        "skipped": [],
        "waiting": [],
        "kept_on": [],
        "errors": [],
    }


def always_on_pools(cluster_resource):
    """Names of the node pools whose sub-resource says always_on (a pool without one follows the schedule)."""
    return {
        sub.name for sub in pool_sub_resources(cluster_resource) if pool_policy(sub) == POLICY_ALWAYS_ON
    }


# ---------------------------------------------------------------------------
# Power schedule: what one node pool needs (pure, no I/O)
# ---------------------------------------------------------------------------

def next_step(kind, pool_json, total_nodes, entry, zones):
    """
    The next change a node pool needs for a scheduled "on" or "off", or None
    when it is where the boundary wants it. Returns ("autoscaling",
    NodePoolAutoscaling dict) or ("size", nodes per zone). Raises ValueError
    when the pool's size could not be read.

    Off: the cluster autoscaler is turned off first (Google says not to
    combine it with a manual resize), then the pool is resized to 0.
    On: ``entry`` is what the off saved for the pool ({"node_count" per zone,
    "total", "autoscaling"}); a pool with none is left alone. A pool at 0 is
    resized back to node_count first, and the saved autoscaling is put back
    second; a pool somebody already scaled above 0 is not resized but still
    gets its autoscaler back.
    https://cloud.google.com/kubernetes-engine/docs/how-to/resizing-a-cluster
    https://cloud.google.com/kubernetes-engine/docs/reference/rest/v1/projects.locations.clusters.nodePools#NodePoolAutoscaling
    """
    if total_nodes is None:
        raise ValueError("the node pool's current size could not be read")
    autoscaling = (pool_json or {}).get("autoscaling") or {}
    if kind == "off":
        if autoscaling.get("enabled"):
            return ("autoscaling", {"enabled": False})
        if total_nodes > 0:
            return ("size", 0)
        return None
    if not entry:
        return None
    if total_nodes == 0 and int(entry.get("node_count") or 0) > 0:
        return ("size", int(entry["node_count"]))
    saved_autoscaling = entry.get("autoscaling")
    if (saved_autoscaling or {}).get("enabled") and not autoscaling.get("enabled"):
        return ("autoscaling", saved_autoscaling)
    return None


def saved_entry(pool_json, total_nodes, zones, existing=None):
    """
    What a scheduled off saves for a pool before it changes it:
    {"node_count": nodes per zone, "total": nodes across zones, "autoscaling":
    the pool's NodePoolAutoscaling as GKE returned it, or None when it was
    off}. An existing entry (an earlier run of this off, or a restore that
    never finished) is kept, except that a pool running above 0 now refreshes
    node_count and total from its live size and takes its live autoscaling
    when that is on.
    """
    live = (pool_json or {}).get("autoscaling") or {}
    live = live if live.get("enabled") else None
    count = max(len(zones), 1)
    if existing is None:
        return {
            "node_count": int(math.ceil(total_nodes / count)) if total_nodes else 0,
            "total": int(total_nodes),
            "autoscaling": live,
        }
    entry = dict(existing)
    if total_nodes > 0:
        entry["node_count"] = int(math.ceil(total_nodes / count))
        entry["total"] = int(total_nodes)
        entry["autoscaling"] = live if live else existing.get("autoscaling")
    return entry


# ---------------------------------------------------------------------------
# Power schedule: running it
# ---------------------------------------------------------------------------

def _update_saved(plan, name, entry):
    """
    Set one pool's saved entry in the cluster parameter, or drop it when
    ``entry`` is None. The parameter is read again first and only this pool's
    key changes, so an entry Scale GKE Node Pool released while this run was
    waiting is never written back.
    """
    holds = schedule_holds(plan["resource"])
    if entry is None:
        changed = holds.pop(name, None) is not None
    else:
        changed = holds.get(name) != entry
        holds[name] = entry
    if changed:
        _store(plan["resource"], **{SCHEDULE_SAVED_SIZES_FIELD: json.dumps(holds)})
    plan["saved"] = holds


def _item_kind(plan, item):
    """"on" or "off" for one pool: the plan's, except an always_on pool is only ever restored ("on")."""
    return item.get("kind") or plan["kind"]


def _begin_step(plan, item, pool_json, total, step, progress):
    """
    Issue ``step`` for a pool without waiting. Off saves the pool's entry to
    the cluster parameter first, so a crash cannot lose it. Returns True when
    GKE accepted the change and False when it was refused as busy (retried);
    any other GKEError is raised.
    https://cloud.google.com/kubernetes-engine/docs/reference/rest/v1/projects.locations.clusters.nodePools/setSize
    https://cloud.google.com/kubernetes-engine/docs/reference/rest/v1/projects.locations.clusters.nodePools/setAutoscaling
    https://cloud.google.com/kubernetes-engine/docs/troubleshooting/concurrent-operations
    """
    cluster, resource, name = plan["gke"], plan["resource"], item["name"]
    if _item_kind(plan, item) == "off":
        zones = pool_zones(pool_json, plan["cluster_json"])
        _update_saved(plan, name, saved_entry(pool_json, total, zones, schedule_holds(resource).get(name)))
    what, value = step
    try:
        if what == "autoscaling":
            progress(f"Setting autoscaling of node pool {name} on {cluster.name} to "
                     f"{'on' if value.get('enabled') else 'off'}")
            operation = cluster.start_pool_autoscaling(name, value)
        else:
            progress(f"Scaling node pool {name} on {cluster.name} to {value} node(s) per zone")
            operation = cluster.start_pool_size(name, value)
    except GKEError as exc:
        if is_busy_error(exc):
            return False
        raise
    item["op"] = operation
    item["ran"] = True
    return True


def _open_cluster(plan, progress):
    """
    Read the cluster and its node pools into ``plan``. Returns (pools, sizes),
    or None after recording why not (a busy cluster is an error only when
    ``plan["kind"]`` says a scheduled change is due, or a caller named pools).
    https://cloud.google.com/kubernetes-engine/docs/reference/rest/v1/projects.locations.clusters/get
    """
    result, resource = plan["result"], plan["resource"]
    cluster_name = result["cluster"]
    try:
        cluster = cluster_for_resource(resource)
        cluster_json = cluster.get() or {}
    except Exception as err:  # noqa: BLE001 - reported, retried on the next run
        result["errors"].append(f"{cluster_name}: could not read the cluster: {err}")
        return None
    plan.update(gke=cluster, cluster_json=cluster_json)
    status = str(cluster_json.get("status") or "")
    if status in CLUSTER_BUSY_STATUSES:
        if plan["kind"] or plan["explicit"]:
            result["errors"].append(f"{cluster_name} is {status}; node pools cannot be changed now, retried on "
                                    "the next run")
        return None
    try:
        pools = cluster.list_pools()
        sizes = cluster.pool_sizes(pools)
    except Exception as err:  # noqa: BLE001 - reported, retried on the next run
        result["errors"].append(f"{cluster_name}: could not list node pools: {err}")
        return None
    names = {p.get("name") for p in pools}
    # Entries for pools that no longer exist are dropped.
    plan["saved"] = {k: v for k, v in schedule_holds(resource).items() if k in names}
    return pools, sizes


def _plan_pools(plan, pools, sizes, progress, only=None):
    """
    Add every pool that may need a step to the work list and issue its first
    step. An always_on pool is never scaled down: at an off it is skipped
    (and named in result["kept_on"]) unless the schedule still holds it, in
    which case it is restored like at an on. ``only`` limits the pools looked
    at to those names. A pool whose status is not RUNNING, or that GKE refused
    as busy, stays in the work list and is retried in phase two.
    """
    result, cluster_json = plan["result"], plan["cluster_json"]
    kind = plan["kind"]
    keep_on = always_on_pools(plan["resource"])
    kept = []
    for pool in pools:
        name = pool.get("name")
        if only is not None and name not in only:
            continue
        item = {"name": name, "op": None, "ran": False, "done": False, "kind": kind}
        if name in keep_on and kind != "on":
            if name in plan["saved"]:
                item["kind"] = "on"
            elif kind == "off":
                item["done"] = True
                kept.append(name)
                plan["work"].append(item)
                continue
        if item["kind"] is None:
            continue
        plan["work"].append(item)
        if str(pool.get("status") or "") not in POOL_SETTLED_STATUSES:
            continue
        try:
            total = sizes.get(name)
            step = next_step(item["kind"], pool, total, plan["saved"].get(name),
                             pool_zones(pool, cluster_json))
            if step is not None:
                _begin_step(plan, item, pool, total, step, progress)
        except Exception as err:  # noqa: BLE001 - one node pool must not stop the others
            result["errors"].append(f"{result['cluster']}/{name}: {err}")
            item["done"] = True
    if kept:
        result["kept_on"] = kept
        progress(f"Keeping node pool(s) {', '.join(kept)} on {result['cluster']} running: their power schedule "
                 "policy is always on")


def _blank_plan(cluster_resource, now_utc):
    cluster_name = cluster_resource.get_cf_values_as_dict().get("gke_cluster_name") or cluster_resource.name
    return {
        "resource": cluster_resource,
        "result": _blank_result(cluster_name),
        "kind": None,
        "explicit": False,
        "when": None,
        "stamp": None,
        "now": now_utc,
        "saved": {},
        "gke": None,
        "cluster_json": None,
        "work": [],
    }


def restore_always_on_pools(cluster_resource, now_utc, progress=None, only=None, timeout=600,
                            poll_seconds=POLL_SECONDS):
    """
    Restore, at once, the always_on node pools the schedule still holds at zero
    (a saved-size entry): size first, then the saved autoscaling, then the
    entry is dropped. ``only`` limits it to those pool names. Waits up to
    ``timeout`` seconds and returns the result dict of finish_power_schedules
    (action "none" when nothing needed restoring). It does not stamp the
    schedule state, so a scheduled off or on is still applied on its own.
    """
    progress = progress or set_progress
    plan = start_power_schedule(cluster_resource, now_utc, progress, restore_only=True, only=only)
    if plan["result"]["action"] == "none":
        return plan["result"]
    return finish_power_schedules([plan], timeout, progress, poll_seconds=poll_seconds)[0]


def start_power_schedule(cluster_resource, now_utc, progress=None, max_age=MAX_BOUNDARY_AGE, restore_only=False,
                         only=None):
    """
    Phase one for a cluster: decide whether its latest scheduled transition is
    due and, when it is, issue the first step of every node pool that needs
    one without waiting. Returns a plan for finish_power_schedules; its
    plan["result"] is final when nothing was due.

    Due means the transition is at most `max_age` old and differs from the
    gke_schedule_last_applied stamp. The cluster must be in a status that
    takes node pool changes, and must not use node auto-provisioning, which
    would create new pools after an off. A pool GKE refuses as busy, or whose
    status is not RUNNING, stays in the work list and is retried in phase two.

    Node pools whose sub-resource policy is always_on are never scaled down.
    On every call (due or not, or with restore_only) an always_on pool that is
    still held at zero is restored, so switching a pool to always on takes
    effect on the next run; a call with nothing due and nothing to restore
    makes no Google Cloud request. A restore-only plan has action "restore".
    https://cloud.google.com/kubernetes-engine/docs/reference/rest/v1/projects.locations.clusters#ClusterAutoscaling
    """
    progress = progress or set_progress
    plan = _blank_plan(cluster_resource, now_utc)
    plan["explicit"] = only is not None
    result = plan["result"]
    due = None
    found = None if restore_only else schedule_boundary(cluster_resource, now_utc)
    if found is not None:
        kind, when = found
        stamp = _iso(when)
        result["boundary"] = stamp
        if now_utc - when <= max_age and cluster_resource.get_cf_values_as_dict().get(
                SCHEDULE_LAST_APPLIED_FIELD) != stamp:
            due = (kind, when, stamp)

    if due is None:
        # Nothing is due: only an always_on pool still held at zero needs a look.
        pending = set(schedule_holds(cluster_resource)) & always_on_pools(cluster_resource)
        if only is not None:
            pending &= set(only)
        if not pending:
            return plan
        result["action"] = "restore"
        result["boundary"] = None
        pools_sizes = _open_cluster(plan, progress)
        if pools_sizes is None:
            return plan
        _plan_pools(plan, *pools_sizes, progress, only=pending)
        return plan

    kind, when, stamp = due
    result["action"] = kind
    plan.update(stamp=stamp, kind=kind, when=when)
    pools_sizes = _open_cluster(plan, progress)
    if pools_sizes is None:
        return plan
    if (plan["cluster_json"].get("autoscaling") or {}).get("enableNodeAutoprovisioning"):
        result["errors"].append(
            f"{result['cluster']}: the power schedule does not support clusters with node auto-provisioning, "
            "which would create new node pools after a scale to zero; no node pools were changed")
        return plan
    _plan_pools(plan, *pools_sizes, progress)
    return plan


def _finish_pool(plan, item, pool_json, total):
    """A pool is where the boundary wants it: record it as changed or skipped and refresh its sub-resource."""
    name, result = item["name"], plan["result"]
    if _item_kind(plan, item) == "on":
        _update_saved(plan, name, None)
    upsert_pool_sub_resource(plan["resource"], pool_json, plan["cluster_json"], total)
    (result["changed"] if item["ran"] else result["skipped"]).append(name)
    item["done"] = True


def _advance(plan, item, progress):
    """One round for one unfinished pool; raises on an error that ends it."""
    cluster, name = plan["gke"], item["name"]
    if item["op"] is not None:
        # https://cloud.google.com/kubernetes-engine/docs/reference/rest/v1/projects.locations.operations/get
        operation = cluster.operation(item["op"])
        if str(operation.get("status") or "") != "DONE":
            return
        if operation.get("error"):
            err = operation["error"]
            message = err.get("message") if isinstance(err, dict) else err
            raise GKEError(f"the GKE operation failed: {message}")
        item["op"] = None
    pool = cluster.get_pool(name, allow_404=True)
    if pool is None:
        # The pool was deleted meanwhile; nothing is left to scale or restore.
        _update_saved(plan, name, None)
        item["done"] = True
        return
    if str(pool.get("status") or "") not in POOL_SETTLED_STATUSES:
        return
    total = cluster.pool_sizes([pool]).get(name)
    # The saved entry is read again: Scale GKE Node Pool may have released it since the run began.
    entry = schedule_holds(plan["resource"]).get(name)
    step = next_step(_item_kind(plan, item), pool, total, entry, pool_zones(pool, plan["cluster_json"]))
    if step is None:
        _finish_pool(plan, item, pool, total)
        return
    _begin_step(plan, item, pool, total, step, progress)


def finish_power_schedules(
    plans, timeout=480, progress=None, poll_seconds=POLL_SECONDS, max_age=MAX_BOUNDARY_AGE
):
    """
    Phase two for every plan from start_power_schedule: one loop with a single
    deadline of `timeout` seconds for the whole run. Each round reads the
    operation of every unfinished pool (operations.get) or, with none in
    flight, re-reads the pool and its size and issues what is still needed, so
    every decision comes from the live pool plus its saved entry and the next
    run simply continues an unfinished transition. A failed operation or
    refusal is an error for that pool; a busy refusal is retried. Plans with
    action "restore" (always_on pools held at zero) are never stamped. Pools
    still unfinished at the deadline are listed under "waiting" (checked on
    the next run) and become errors only when the next run, 15 minutes later,
    would fall outside max_age. A cluster is stamped as applied only when it
    has no errors and nothing waiting.
    https://cloud.google.com/kubernetes-engine/docs/reference/rest/v1/projects.locations.operations/get
    Returns the per-cluster result dicts: {"cluster", "action" ("on", "off",
    "restore" or "none"), "boundary", "changed", "skipped", "waiting",
    "kept_on" (always_on pools an off left running), "errors"}.
    """
    progress = progress or set_progress
    started = time.time()
    deadline = started + timeout
    while True:
        live = [(p, i) for p in plans for i in p["work"] if not i["done"]]
        if not live:
            break
        for plan, item in live:
            try:
                _advance(plan, item, progress)
            except Exception as err:  # noqa: BLE001 - one pool must not stop the others
                plan["result"]["errors"].append(f"{plan['result']['cluster']}/{item['name']}: {err}")
                item["done"] = True
        live = [(p, i) for p in plans for i in p["work"] if not i["done"]]
        if not live or time.time() >= deadline:
            break
        progress(f"{len(live)} node pool change(s) still in progress", increment_tasks=1)
        time.sleep(poll_seconds)

    elapsed = timedelta(seconds=time.time() - started)
    for plan in plans:
        result = plan["result"]
        for item in plan["work"]:
            if item["done"]:
                continue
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
        if plan["kind"] and not result["errors"] and not result["waiting"]:
            try:
                # Entries of pools that no longer exist go; the rest are as stored now.
                names = {item["name"] for item in plan["work"]}
                holds = {k: v for k, v in schedule_holds(plan["resource"]).items() if k in names}
                _store(
                    plan["resource"],
                    **{
                        SCHEDULE_STATE_FIELD: plan["kind"],
                        SCHEDULE_LAST_APPLIED_FIELD: plan["stamp"],
                        SCHEDULE_SAVED_SIZES_FIELD: json.dumps(holds),
                    },
                )
            except Exception as err:  # noqa: BLE001
                result["errors"].append(f"{result['cluster']}: could not record the schedule state: {err}")
        results.append(result)
    return results


def apply_power_schedule(
    cluster_resource, now_utc, progress=None, timeout=600, max_age=MAX_BOUNDARY_AGE, poll_seconds=POLL_SECONDS
):
    """
    Both phases for one cluster (start_power_schedule, then
    finish_power_schedules with a `timeout` second deadline); returns its
    result dict {"cluster", "action" ("on", "off", "restore" or "none"),
    "boundary", "changed", "skipped", "waiting", "kept_on", "errors"}, action
    "none" when nothing was due. The recurring
    job runs the phases itself so every cluster shares one wait.
    """
    plan = start_power_schedule(cluster_resource, now_utc, progress, max_age)
    return finish_power_schedules([plan], timeout, progress, poll_seconds=poll_seconds, max_age=max_age)[0]


def power_schedule_status(cluster_resource, now_utc=None):
    """
    What a UI shows about the cluster's power schedule; never raises. Keys:
    has_schedule, timezone, state, last_applied, next_action, next_time_utc
    (ISO UTC), saved_sizes ({node pool: {"node_count", "total",
    "autoscaling"}}), held_pools (sorted names in saved_sizes), held ({pool:
    text such as "2 node(s) per zone"}), always_on_pools (sorted names of the
    pools whose policy is always_on), engine_enabled (True or False for
    whether the RECURRING_JOB_NAME recurring job exists and is enabled; None
    when that lookup itself failed).
    """
    status = {
        "has_schedule": False,
        "timezone": None,
        "state": None,
        "last_applied": None,
        "next_action": None,
        "next_time_utc": None,
        "saved_sizes": {},
        "held_pools": [],
        "held": {},
        "always_on_pools": [],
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
        holds = schedule_holds(cluster_resource)
        status["saved_sizes"] = holds
        status["held_pools"] = sorted(holds)
        status["held"] = {name: describe_hold(entry) for name, entry in holds.items()}
        status["always_on_pools"] = sorted(always_on_pools(cluster_resource))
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
