"""
Recurring job: make OpenShift machine pools follow CloudBolt's power schedule.

Runs every 15 minutes. For each ACTIVE machine pool resource that has a power
schedule, or is part way through a scheduled stop or start, it calls
rosa_machine_pools.apply_schedules (SHM-rqbeibxt). At a scheduled off that
stops the OpenShift Virtualization VMs on the pool's nodes, saves them, and
scales the pool to zero nodes; at the next scheduled on it scales the pool back
and starts the same VMs again. The stock Auto-power control resources job only
powers servers, so it never touches these pools.
"""

from datetime import datetime, timezone

from common.methods import set_progress
from shared_modules import rosa_machine_pools
from utilities.logger import ThreadLogger

logger = ThreadLogger(__name__)

# One deadline for the whole run's waiting, so a slow node cannot make the run
# outlast the 15-minute schedule; an unfinished pool continues on the next run.
RUN_TIMEOUT_SECONDS = 480


def run(job=None, logger=None, **kwargs):
    now = datetime.now(timezone.utc)
    pools = rosa_machine_pools.scheduled_pools()
    results = rosa_machine_pools.apply_schedules(
        pools, now, timeout=RUN_TIMEOUT_SECONDS, progress=set_progress
    )

    acted = []
    waiting = []
    failures = []
    for result in results:
        if result["action"] == "none" and not result["waiting"] and not result["errors"]:
            continue
        name = f"{result['cluster']}/{result['pool']}"
        set_progress(f"Machine pool {name}: scheduled {result['action']} ({result['boundary']})")
        failures.extend(f"{name}: {err}" for err in result["errors"])
        if result["waiting"]:
            waiting.append(f"{name} ({result['waiting']})")
        if not result["errors"] and not result["waiting"]:
            acted.append(f"{name} {result['action']}")

    if not acted and not waiting and not failures:
        return "SUCCESS", "No machine pools are due for a schedule change.", ""

    summary = "Power schedule applied to: " + ("; ".join(acted) or "no machine pools") + "."
    if waiting:
        summary += " Still changing, will be checked on the next run: " + ", ".join(waiting) + "."
    if failures:
        return (
            "WARNING",
            summary,
            "Failed, retried on the next run: " + "; ".join(failures),
        )
    return "SUCCESS", summary, ""
