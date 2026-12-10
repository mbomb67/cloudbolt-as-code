"""
Recurring job: make Azure AKS clusters follow CloudBolt's power schedule.

Runs every 15 minutes. For each ACTIVE AKS cluster resource that has a power
schedule (or a stop or start still in flight) it calls the power schedule
engine in azure_aks (SHM-ptvp0km4): the cluster is stopped at a scheduled off
and started at the next scheduled on, once per transition. The stock Auto-power
control resources job only powers servers, so it never touches these clusters.

AKS stops and starts the whole cluster with one request each, so there is
nothing to scale: the control plane and every node are deallocated and come
back with their state.
  https://learn.microsoft.com/en-us/azure/aks/start-stop-cluster
  https://learn.microsoft.com/en-us/rest/api/aks/managed-clusters/stop
  https://learn.microsoft.com/en-us/rest/api/aks/managed-clusters/start
"""

import time
from datetime import datetime, timezone

from common.methods import set_progress
from shared_modules import azure_aks

# One deadline for the whole run's waiting, so a slow cluster cannot make the
# run outlast the 15-minute schedule. A cluster still stopping or starting
# when it ends is followed up by the next run.
RUN_TIMEOUT_SECONDS = 480


def run(job=None, logger=None, **kwargs):
    started = time.time()
    now = datetime.now(timezone.utc)
    plans = []
    failures = []

    # Phase one: ask AKS to stop or start every due cluster without waiting,
    # so many clusters sharing a boundary do not queue behind each other.
    clusters = azure_aks.scheduled_clusters()
    if not clusters:
        return "SUCCESS", "No AKS cluster has a power schedule.", ""
    for cluster in clusters:
        try:
            plans.append(azure_aks.start_power_schedule(cluster, now, progress=set_progress))
        except Exception as err:  # noqa: BLE001 - one cluster must not stop the others
            failures.append(f"{cluster.name}: {err}")

    # Phase two: one loop over every cluster in flight, one deadline.
    # Phase one counts against the same budget, so the run stays inside its 15 minutes.
    budget = max(60, RUN_TIMEOUT_SECONDS - int(time.time() - started))
    try:
        results = azure_aks.finish_power_schedules(plans, timeout=budget, progress=set_progress)
    except Exception as err:  # noqa: BLE001 - report it; stopping and starting clusters are followed up next run
        failures.append(f"waiting for the clusters failed: {err}")
        results = [plan["result"] for plan in plans]

    acted = []
    waiting = []
    for result in results:
        name = result["cluster"]
        if result["action"] != "none" or result["changed"] or result["waiting"] or result["errors"]:
            set_progress(
                f"Cluster {name}: scheduled {result['action']} ({result['boundary']}): "
                f"{len(result['changed'])} changed, {len(result['skipped'])} already in state, "
                f"{len(result['waiting'])} waiting, {len(result['errors'])} error(s)"
            )
        failures.extend(result["errors"])
        waiting.extend(result["waiting"])
        if result["changed"]:
            # A follow-up of an earlier stop or start has no scheduled action of its own this run.
            acted.append(f"{name} {result['action'] if result['action'] != 'none' else 'stop or start finished'}")

    summary = (
        f"{len(clusters)} cluster(s) with a power schedule checked; "
        + ("changed: " + "; ".join(acted) if acted else "none needed a change")
        + "."
    )
    if waiting:
        summary += " Still stopping or starting, checked again on the next run: " + ", ".join(waiting) + "."
    if failures:
        return "WARNING", summary, "Retried on the next run: " + "; ".join(failures)
    return "SUCCESS", summary, ""
