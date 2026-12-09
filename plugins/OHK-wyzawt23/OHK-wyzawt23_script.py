"""
Day-2 action for the Azure Kubernetes Service blueprint: Start or Stop AKS
Cluster.

Stops a running cluster or starts a stopped one and waits for AKS. A stopped
cluster deallocates its control plane and nodes and keeps its state for up to
12 months; it returns with its objects except standalone pods, and its API
server address may change (CloudBolt registers it again). AKS takes only start
and delete on a stopped cluster, and a cluster with node auto-provisioning
cannot be stopped. Microsoft advises waiting 15 to 30 minutes between a stop
and a start. The cluster's power schedule, when it has one, stops and starts
it too; this action is the manual override.

Action Inputs:
  - aks_power_operation (STR, required): start or stop
  https://learn.microsoft.com/en-us/azure/aks/start-stop-cluster
  https://learn.microsoft.com/en-us/rest/api/aks/managed-clusters/stop
  https://learn.microsoft.com/en-us/rest/api/aks/managed-clusters/start
"""

from common.methods import set_progress
from shared_modules.azure_aks import (
    AKSError,
    POWER_STOPPED,
    cluster_for_resource,
    power_schedule_status,
    set_cluster_power,
    stored_power_state,
)
from utilities.logger import ThreadLogger

logger = ThreadLogger(__name__)

OPERATIONS = [
    ("start", "Start - bring a stopped cluster back"),
    ("stop", "Stop - deallocate the control plane and every node"),
]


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

def generate_options_for_aks_power_operation(field=None, **kwargs):
    """Start or Stop, preselecting Start when CloudBolt last recorded the cluster as Stopped."""
    initial = "stop"
    resource = _cluster_resource(kwargs)
    if resource is not None:
        try:
            if stored_power_state(resource) == POWER_STOPPED:
                initial = "start"
        except Exception as exc:  # noqa: BLE001 - the dialog still opens with Stop preselected
            logger.warning("Could not read the stored power state of %s: %s", resource, exc)
    return {"options": OPERATIONS, "initial_value": initial, "sort": False}


# ---------------------------------------------------------------------------
# Start or stop
# ---------------------------------------------------------------------------

def run(job, resource, **kwargs):
    operation = _text("{{ aks_power_operation }}").lower()
    if operation not in ("start", "stop"):
        return "FAILURE", "", "Choose Start or Stop."

    try:
        cluster = cluster_for_resource(resource)
        set_cluster_power(resource, cluster, operation, progress=set_progress)
    except AKSError as exc:
        logger.exception("AKS %s failed", operation)
        return "FAILURE", "", f"AKS refused or failed to {operation} '{resource.name}': {exc}"

    status = power_schedule_status(resource)
    if operation == "stop":
        message = (
            f"Cluster '{cluster.name}' is stopped. It keeps its state for up to 12 months; wait 15 to "
            "30 minutes before starting it again."
        )
        if status["has_schedule"] and status["next_start_utc"]:
            message += " Its power schedule starts it again at the next scheduled on."
    else:
        message = (
            f"Cluster '{cluster.name}' is running. Its API server address may have changed; CloudBolt "
            "registered it again."
        )
        if status["has_schedule"]:
            message += " It stays running until the next scheduled off."
    return "SUCCESS", message, ""
