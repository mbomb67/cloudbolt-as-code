"""
Day-2 action for the AWS EKS blueprint: choose whether the cluster's power
schedule scales a managed node group down in off hours.

The policy is stored on the node group's eks_nodegroup sub-resource
(cluster_power_schedule, SHM-uvuwh2u4): "follow" is scaled to zero at a
scheduled off like every other node group, "always_on" is never scaled. When a
node group is switched to always on while the schedule holds it at zero, it is
restored from its saved size at once by the eks_nodegroups shared module
(SHM-uj1izdsm), the same code the recurring job runs.

The action runs from the cluster, where it lists every node group, or from a
node group's own page, where it offers that node group only.
"""

from common.methods import set_progress
from shared_modules import cluster_power_schedule, eks_nodegroups
from utilities import events


def generate_options_for_nodegroup_name(server=None, **kwargs):
    """The cluster's node groups as AWS lists them, each with its current policy."""
    resource = kwargs.get("resource", None)
    if resource is None:
        return []

    resource, own_nodegroup = eks_nodegroups.cluster_and_nodegroup(resource)
    policies = eks_nodegroups.nodegroup_policies(resource)
    if own_nodegroup:
        names = [own_nodegroup]
    else:
        client = eks_nodegroups.get_eks_client(resource)
        names = eks_nodegroups.list_nodegroups(client, eks_nodegroups.cluster_name(resource))

    options = []
    for name in names:
        label = cluster_power_schedule.pool_policy_label(policies.get(name))
        options.append((name, f"{name} ({label})"))
    return options


def generate_options_for_power_schedule_policy(server=None, **kwargs):
    """Both policies; from a node group's own page its current policy is preselected."""
    initial = cluster_power_schedule.POLICY_FOLLOW
    resource = kwargs.get("resource", None)
    if resource is not None:
        _, own_nodegroup = eks_nodegroups.cluster_and_nodegroup(resource)
        if own_nodegroup:
            initial = cluster_power_schedule.pool_policy(resource)
    return {
        "initial_value": initial,
        "options": cluster_power_schedule.POOL_POLICY_OPTIONS,
    }


def run(job, resource, **kwargs):
    nodegroup_name = "{{ nodegroup_name }}".strip()
    chosen = "{{ power_schedule_policy }}".strip()

    if not nodegroup_name:
        return "FAILURE", "", "No node group was chosen."
    if chosen not in {value for value, _ in cluster_power_schedule.POOL_POLICY_OPTIONS}:
        return "FAILURE", "", f"Unknown power schedule policy {chosen!r}."
    policy = cluster_power_schedule.normalize_pool_policy(chosen)

    resource, own_nodegroup = eks_nodegroups.cluster_and_nodegroup(resource)
    if own_nodegroup and nodegroup_name != own_nodegroup:
        return (
            "FAILURE",
            "",
            f"This action was started on node group {own_nodegroup}; it cannot change "
            f"{nodegroup_name}.",
        )

    sub_resource = eks_nodegroups.nodegroup_subresource(resource, nodegroup_name)
    if sub_resource is None:
        return (
            "FAILURE",
            "",
            f"No eks_nodegroup sub-resource is named {nodegroup_name}; run List AWS "
            "EKS Nodegroup (Sync from AWS on the Node groups tab) to create it, then try again.",
        )

    previous = cluster_power_schedule.pool_policy(sub_resource)
    cluster_power_schedule.set_pool_policy(sub_resource, policy)
    label = cluster_power_schedule.pool_policy_label(policy)
    if previous != policy:
        events.add_resource_event(
            "MODIFICATION",
            resource,
            f'The power schedule policy of node group {nodegroup_name} was changed from '
            f'"{cluster_power_schedule.pool_policy_label(previous)}" to "{label}".',
            job=job,
        )
    set_progress(f'Node group {nodegroup_name}: power schedule policy "{label}"')

    if policy == cluster_power_schedule.POLICY_FOLLOW:
        return (
            "SUCCESS",
            f"Node group {nodegroup_name} follows the cluster's power schedule. This takes "
            "effect at the next scheduled off; a node group that is running now is left running.",
            "",
        )

    message = (
        f"Node group {nodegroup_name} is always on: the power schedule never scales it down."
    )
    result = eks_nodegroups.restore_held_nodegroups(
        resource, names=[nodegroup_name], progress=set_progress
    )
    if result["errors"]:
        return (
            "WARNING",
            message + " It was held at zero by the schedule and could not be restored now.",
            "; ".join(result["errors"]) + " The recurring job retries on its next run.",
        )
    if result["changed"]:
        message += " The schedule had scaled it to zero; it was restored to its saved size."
    elif result["waiting"]:
        message += (
            " The schedule had scaled it to zero; its restore was still running when this "
            "job stopped waiting."
        )
    return "SUCCESS", message, ""
