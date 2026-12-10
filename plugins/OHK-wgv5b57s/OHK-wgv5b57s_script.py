"""
Day-2 action for the Google Kubernetes Engine blueprint: choose whether the
cluster's power schedule scales a node pool down.

Each GKE Node Pool sub-resource carries a power schedule policy:
  * Follow cluster schedule (the default, also when none is set): the
    recurring job Scale GKE Node Pools on Power Schedule resizes the pool to
    zero at the cluster's scheduled off and restores it at the next on.
  * Always on: the schedule never scales the pool down.
Switching a pool to Always on while the schedule holds it at zero restores it
at once, with the size and autoscaling the schedule saved
(gke_power_schedule.restore_always_on_pools). Switching to Follow changes
nothing now; the pool is scaled down at the next scheduled off.
  https://cloud.google.com/kubernetes-engine/docs/how-to/resizing-a-cluster
  https://cloud.google.com/kubernetes-engine/docs/reference/rest/v1/projects.locations.clusters.nodePools/setSize
"""

from datetime import datetime, timezone

from common.methods import set_progress
from shared_modules import gke_power_schedule
from shared_modules.cluster_power_schedule import (
    POLICY_ALWAYS_ON,
    POLICY_FOLLOW,
    POOL_POLICY_OPTIONS,
    normalize_pool_policy,
    pool_policy,
    pool_policy_label,
    set_pool_policy,
)
from shared_modules.gcp_gke import (
    GKEError,
    NODE_POOL_NAME_RE,
    cluster_for_resource,
    pool_label,
    pool_sub_resources,
    schedule_holds,
    text_input,
    upsert_pool_sub_resource,
)
from utilities.events import add_resource_event
from utilities.logger import ThreadLogger

logger = ThreadLogger(__name__)

# How long the restore of a held pool may wait for GKE, in seconds.
RESTORE_TIMEOUT = 1200


def _cluster_resource(kwargs):
    """The cluster resource an option generator runs for, or None outside a resource."""
    resource = kwargs.get("resource")
    return resource if hasattr(resource, "get_cf_values_as_dict") else None


# ---------------------------------------------------------------------------
# Dialog options
# ---------------------------------------------------------------------------

def generate_options_for_gke_policy_pool(field=None, **kwargs):
    """The cluster's node pools as GKE reports them, with their power schedule policy."""
    resource = _cluster_resource(kwargs)
    if resource is None:
        return []
    try:
        cluster = cluster_for_resource(resource)
        pools = cluster.list_pools()
        sizes = cluster.pool_sizes(pools)
    except GKEError as exc:
        logger.warning("Could not list node pools of %s: %s", resource, exc)
        return [("", f"------ Could not list node pools: {str(exc)[:120]} ------")]
    if not pools:
        return [("", "------ This cluster has no node pools ------")]
    holds = schedule_holds(resource)
    policies = {sub.name: pool_policy(sub) for sub in pool_sub_resources(resource)}
    options = []
    for pool in pools:
        name = pool.get("name")
        label = pool_label(pool, total_nodes=sizes.get(name), held=holds.get(name))
        options.append((name, f"{label} - {pool_policy_label(policies.get(name))}"))
    return options


def generate_options_for_gke_policy_value(field=None, **kwargs):
    return {"options": POOL_POLICY_OPTIONS, "initial_value": POLICY_FOLLOW, "sort": False}


# ---------------------------------------------------------------------------
# Set the policy
# ---------------------------------------------------------------------------

def run(job, resource, **kwargs):
    name = text_input("{{ gke_policy_pool }}")
    policy = normalize_pool_policy(text_input("{{ gke_policy_value }}"))

    if not NODE_POOL_NAME_RE.match(name):
        return "FAILURE", "", "Choose a node pool."

    try:
        cluster = cluster_for_resource(resource)
        cluster_json = cluster.get()
        pool = cluster.get_pool(name, allow_404=True)
    except GKEError as exc:
        return "FAILURE", "", str(exc)
    if pool is None:
        return ("FAILURE", "", f"Cluster '{cluster.name}' has no node pool named '{name}'. Run List GKE Node "
                "Pools to refresh CloudBolt.")

    # The policy lives on the node pool's sub-resource, which is created here
    # when List GKE Node Pools has not made it yet.
    sub = pool_sub_resources(resource).filter(name=name).first()
    if sub is None:
        sub, _ = upsert_pool_sub_resource(resource, pool, cluster_json,
                                          cluster.pool_sizes([pool]).get(name))
    before = pool_policy(sub)
    set_pool_policy(sub, policy)
    label = pool_policy_label(policy)
    set_progress(f"Node pool '{name}' on '{cluster.name}' now has the power schedule policy '{label}'.")
    try:
        add_resource_event(
            "MODIFICATION", resource,
            f"Power schedule policy of node pool '{name}' set to '{label}' (was '{pool_policy_label(before)}').",
            profile=getattr(job, "owner", None),
        )
    except Exception as exc:  # noqa: BLE001 - the policy is saved; the history entry is a courtesy
        logger.warning("Could not write the history event for node pool %s: %s", name, exc)

    if policy == POLICY_FOLLOW:
        return ("SUCCESS", f"Node pool '{name}' follows the cluster's power schedule: it is scaled to zero at the "
                "next scheduled off, and nothing changes now.", "")

    # Always on: a pool the schedule holds at zero is restored now.
    if name not in schedule_holds(resource):
        return ("SUCCESS", f"Node pool '{name}' is always on: the power schedule never scales it down.", "")
    set_progress(f"The power schedule holds node pool '{name}' at zero; restoring it...")
    try:
        result = gke_power_schedule.restore_always_on_pools(
            resource, datetime.now(timezone.utc), progress=set_progress, only={name}, timeout=RESTORE_TIMEOUT)
    except Exception as exc:  # noqa: BLE001 - the policy is saved; the next schedule run restores the pool
        logger.exception("Restoring node pool %s failed", name)
        return ("WARNING", "", f"Node pool '{name}' is now always on, but restoring it failed: {exc} The power "
                "schedule job restores it on its next run (every 15 minutes).")
    if result["errors"]:
        return ("WARNING", "", f"Node pool '{name}' is now always on, but restoring it failed: "
                f"{'; '.join(result['errors'])} The power schedule job retries every 15 minutes.")
    if result["waiting"]:
        return ("WARNING", "", f"Node pool '{name}' is now always on; GKE is still restoring it, and the power "
                "schedule job checks on it every 15 minutes.")
    return ("SUCCESS", f"Node pool '{name}' is always on and was restored from the power schedule's scale to "
            "zero; the power schedule never scales it down.", "")
