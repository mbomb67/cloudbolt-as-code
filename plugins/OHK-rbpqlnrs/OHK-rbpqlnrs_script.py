"""
Recurring job: make AWS EKS clusters follow CloudBolt's power schedule.

Runs every 15 minutes. For each ACTIVE EKS cluster resource that has a power
schedule it calls eks_nodegroups.apply_power_schedule (SHM-uj1izdsm), which
scales every managed node group to zero at a scheduled off and restores the
saved sizes at the next scheduled on, once per transition. A node group whose
power schedule policy is always on (set with Set AWS EKS Nodegroup Power Schedule
Policy) is never scaled down, and one that is always on but still held at zero
from before the policy changed is restored on the next run. The stock Auto-power
control resources job only powers servers, so it never touches these clusters.
"""

from datetime import datetime, timezone

from django.db.models import Q

from common.methods import set_progress
from resources.models import Resource
from shared_modules import eks_nodegroups
from utilities.logger import ThreadLogger

logger = ThreadLogger(__name__)

# The Kubernetes Cluster resource type is shared with the Azure Kubernetes
# Service blueprint, so only resources carrying the eks_cluster_name the AWS
# EKS build and discovery stamp are EKS clusters (node groups are
# eks_nodegroup sub-resources and never match the type).
CLUSTER_RESOURCE_TYPE = "kubernetes_cluster"
# One deadline for the whole run's waiting, so a stuck node group cannot make
# the run outlast the 15-minute schedule.
RUN_TIMEOUT_SECONDS = 480


def scheduled_eks_clusters():
    """Active EKS cluster resources that have power on or off times."""
    candidates = (
        Resource.objects.filter(
            resource_type__name=CLUSTER_RESOURCE_TYPE, lifecycle="ACTIVE"
        )
        .filter(
            Q(power_on_scheduled_times__isnull=False)
            | Q(power_off_scheduled_times__isnull=False)
        )
        .distinct()
        .order_by("name")
    )
    return [
        r for r in candidates if r.get_cf_values_as_dict().get("eks_cluster_name")
    ]


def run(job=None, logger=None, **kwargs):
    now = datetime.now(timezone.utc)
    plans = []
    failures = []

    # Phase one: for every due cluster, issue the node group updates without
    # waiting, so many clusters sharing a boundary do not queue behind each
    # other's waits.
    for cluster in scheduled_eks_clusters():
        try:
            plan = eks_nodegroups.start_power_schedule(cluster, now, progress=set_progress)
        except Exception as err:  # noqa: BLE001 - one cluster must not stop the others
            failures.append(f"{cluster.name}: {err}")
            continue
        if plan["result"]["action"] != "none":
            plans.append(plan)

    if not plans and not failures:
        return "SUCCESS", "No EKS clusters are due for a schedule change.", ""

    # Phase two: one poll loop over every issued update, one deadline.
    results = eks_nodegroups.finish_power_schedules(
        plans, timeout=RUN_TIMEOUT_SECONDS, progress=set_progress
    )

    acted = []
    waiting = []
    for result in results:
        name = result["cluster"]
        what = (
            "always-on node groups restored"
            if result["action"] == "restore"
            else f"scheduled {result['action']} ({result['boundary']})"
        )
        set_progress(f"Cluster {name}: {what}, {len(result['changed'])} node group(s) changed")
        failures.extend(result["errors"])
        waiting.extend(f"{name}/{ng}" for ng in result["waiting"])
        if not result["errors"] and not result["waiting"]:
            note = f", kept on: {', '.join(result['kept_on'])}" if result["kept_on"] else ""
            acted.append(f"{name} {result['action']} ({len(result['changed'])} changed{note})")

    summary = "Power schedule applied to: " + ("; ".join(acted) or "no clusters") + "."
    if waiting:
        summary += " Still scaling, will be checked on the next run: " + ", ".join(waiting) + "."
    if failures:
        return (
            "WARNING",
            summary,
            "Failed, retried on the next run: " + "; ".join(failures),
        )
    return "SUCCESS", summary, ""
