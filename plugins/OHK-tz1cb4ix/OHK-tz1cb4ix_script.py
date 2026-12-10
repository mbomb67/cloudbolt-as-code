"""
Day-2 action for the Azure Kubernetes Service blueprint: choose whether a
node pool follows the cluster's power schedule or stays on.

Follow (the default) lets the schedule stop the pool in off hours. Always on
keeps a User pool running: when at least one User pool is always on, a
scheduled off keeps the cluster running and stops only the User pools that
follow, one at a time, and the next on starts them. AKS cannot stop System
pools, so they always stay up in that mode, and a System pool marked always on
does not by itself switch the schedule to it.

The policy is CloudBolt data on the pool's AKS Node Pool sub-resource, so the
action works while the cluster is stopped. A pool the schedule stopped that is
now always on is started at once when the cluster is running; with the whole
cluster stopped, the change takes effect at the next scheduled off.
  https://learn.microsoft.com/en-us/azure/aks/start-stop-nodepools
  https://learn.microsoft.com/en-us/rest/api/aks/agent-pools/create-or-update
"""

from common.methods import set_progress
from shared_modules import cluster_power_schedule as schedule_policy
from shared_modules.azure_aks import (
    AKSError,
    AKSStoppedError,
    NODE_POOL_NAME_RE,
    cluster_for_resource,
    ensure_pool_fields,
    pool_label,
    pool_sub_resources,
    pools_stopped_by_schedule,
    power_schedule_status,
    require_running,
    schedule_off_plan,
    start_scheduled_pool,
    upsert_pool_sub_resource,
)
from utilities import events
from utilities.logger import ThreadLogger

logger = ThreadLogger(__name__)


def _text(value):
    """A rendered input as plain text; an input left empty renders as 'None'."""
    text = str(value or "").strip()
    return "" if text == "None" else text


def _cluster_resource(kwargs):
    """The cluster resource an option generator runs for, or None outside a resource."""
    resource = kwargs.get("resource")
    return resource if hasattr(resource, "get_cf_values_as_dict") else None


# ---------------------------------------------------------------------------
# Dialog options
# ---------------------------------------------------------------------------

def generate_options_for_aks_policy_pool(field=None, **kwargs):
    """The cluster's node pools with their mode and current policy.

    Read from CloudBolt's AKS Node Pool records, so the list works while the
    cluster is stopped; AKS is asked only when CloudBolt has no record yet.
    """
    resource = _cluster_resource(kwargs)
    if resource is None:
        return []
    options = []
    for sub in pool_sub_resources(resource).order_by("name"):
        values = sub.get_cf_values_as_dict()
        policy = schedule_policy.pool_policy_label(schedule_policy.pool_policy(sub))
        options.append((sub.name, f"{sub.name} ({values.get('aks_pool_mode') or 'pool'}, {policy})"))
    if options:
        return options
    try:
        pools = cluster_for_resource(resource).list_pools()
    except AKSError as exc:
        logger.warning("Could not list node pools of %s: %s", resource, exc)
        return [("", f"------ Could not list node pools: {str(exc)[:120]} ------")]
    if not pools:
        return [("", "------ This cluster has no node pools ------")]
    return [(pool.get("name"), pool_label(pool)) for pool in pools]


def generate_options_for_aks_policy_value(field=None, **kwargs):
    return {
        "options": schedule_policy.POOL_POLICY_OPTIONS,
        "initial_value": schedule_policy.POLICY_FOLLOW,
        "sort": False,
    }


# ---------------------------------------------------------------------------
# Set the policy
# ---------------------------------------------------------------------------

def _effect_text(resource, name, policy, mode, started):
    """When the change takes effect, in plain sentences."""
    plan = schedule_off_plan(resource)
    status = power_schedule_status(resource)
    lines = []
    if started:
        lines.append(f"The schedule had stopped '{name}', so it was started now.")
    elif policy == schedule_policy.POLICY_ALWAYS_ON and name in pools_stopped_by_schedule(resource):
        lines.append(f"'{name}' is stopped by the schedule and could not be started now; the schedule job starts "
                     "it on its next run once the cluster is running.")
    if policy == schedule_policy.POLICY_ALWAYS_ON and mode == "System":
        lines.append("System pools always stay up when the schedule stops only some pools, but a System pool "
                     "does not switch the schedule to that mode by itself: mark a User pool Always on for that.")
    if not status["has_schedule"]:
        lines.append("The cluster has no power schedule yet, so nothing is stopped; the policy applies once one is set.")
    elif plan["nap"] or plan["no_effect"]:
        lines.append(plan["no_effect"])
    elif plan["mode"] == "pools":
        lines.append(
            "From the next scheduled off the cluster keeps running and the schedule stops only the User pools "
            f"that follow it ({', '.join(plan['stop'])}); always on: {', '.join(plan['keep_user'])}."
        )
    else:
        lines.append("Every pool follows the schedule, so the next scheduled off stops the whole cluster.")
    if status["stopped_by_schedule"]:
        lines.append("The whole cluster is stopped by the schedule now, so this takes effect at the next "
                     "scheduled off.")
    return " ".join(lines)


def run(job, resource, **kwargs):
    name = _text("{{ aks_policy_pool }}")
    policy_text = _text("{{ aks_policy_value }}") or schedule_policy.POLICY_FOLLOW

    if not NODE_POOL_NAME_RE.match(name):
        return "FAILURE", "", "Choose a node pool."
    known = (schedule_policy.POLICY_FOLLOW, schedule_policy.POLICY_ALWAYS_ON)
    policy = schedule_policy.normalize_pool_policy(policy_text)
    if policy_text.strip().lower().replace(" ", "_").replace("-", "_") not in known:
        return "FAILURE", "", "Policy must be Follow cluster schedule or Always on."

    sub = pool_sub_resources(resource).filter(name=name).first()
    cluster = None
    pool_json = None
    if sub is None:
        # No record yet: read the pool from AKS, which needs a running cluster.
        try:
            cluster = cluster_for_resource(resource)
            require_running(resource, cluster)
            pool_json = cluster.get_pool(name, allow_404=True)
        except AKSError as exc:
            return "FAILURE", "", f"CloudBolt has no record of node pool '{name}' yet and AKS could not be read: {exc}"
        if pool_json is None:
            return "FAILURE", "", f"Cluster '{cluster.name}' has no node pool named '{name}'. Run List AKS Node Pools."
        sub, _ = upsert_pool_sub_resource(resource, pool_json)

    ensure_pool_fields()
    before = schedule_policy.pool_policy(sub)
    schedule_policy.set_pool_policy(sub, policy)
    mode = str(sub.get_cf_values_as_dict().get("aks_pool_mode") or "")
    label = schedule_policy.pool_policy_label(policy)
    try:
        events.add_resource_event(
            "MODIFICATION", resource, f"Node pool '{name}' power schedule policy set to {label}."
        )
    except Exception as exc:  # noqa: BLE001 - the policy is saved; the history entry is a courtesy
        logger.warning("Could not write the history event for %s: %s", resource, exc)
    set_progress(f"Node pool '{name}': {schedule_policy.pool_policy_label(before)} -> {label}.")

    # A pool the schedule stopped that is now always on starts at once when the cluster runs.
    started = False
    warning = ""
    if policy == schedule_policy.POLICY_ALWAYS_ON and name in pools_stopped_by_schedule(resource):
        try:
            cluster = cluster or cluster_for_resource(resource)
            require_running(resource, cluster)
            started = True
            start_scheduled_pool(resource, cluster, name, progress=set_progress)
        except AKSStoppedError:
            started = False
        except Exception as exc:  # noqa: BLE001 - the policy is saved whatever happens here
            started = False
            warning = f"The policy was saved but the pool was not started: {exc}"
            set_progress(warning)

    if warning:
        return "WARNING", f"Node pool '{name}' is now set to {label}.", warning
    return "SUCCESS", f"Node pool '{name}' is now set to {label}. " + _effect_text(resource, name, policy, mode, started), ""
