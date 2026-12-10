"""
Day-2 action for the Red Hat OpenShift on AWS Cluster blueprint: Start or Stop
OpenShift Machine Pool.

Stop stops the OpenShift Virtualization VMs running on the pool's nodes, saves
them and the pool's node count, and scales the pool to zero nodes. Start scales
the pool back to the count entered, else the saved node count, else 1,
and starts the same VMs again once a node is ready. Red Hat does not
support stopping the EC2 instances directly, which is why the pool is scaled.
The pool's power schedule, when it has one, does the same on its own; this
action is the manual override. If the wait runs out the recurring job finishes
the change, because the pool stays marked as stopping or starting.

Action Inputs:
  - rosa_pool_operation (STR, required): start or stop
  - rosa_pool_nodes (INT, optional): nodes to run when starting
  https://access.redhat.com/articles/7012966
  https://github.com/openshift-online/ocm-api-model/blob/main/model/clusters_mgmt/v1/machine_pool_resource.model
"""

from common.methods import set_progress
from shared_modules import rosa_machine_pools
from shared_modules.rosa_machine_pools import RosaError
from utilities.logger import ThreadLogger

logger = ThreadLogger(__name__)

OPERATIONS = [
    ("start", "Start - scale the machine pool back up and start its virtual machines"),
    ("stop", "Stop - stop its virtual machines and scale the machine pool to zero"),
]

# A metal node takes 15 to 25 minutes to come back, so the wait is long; the
# recurring job continues a change that is still going after this.
TRANSITION_TIMEOUT_SECONDS = 2400


def _text(value):
    """A rendered input as plain text; an input left empty renders as 'None'."""
    text = str(value or "").strip()
    return "" if text == "None" else text


def _pool_resource(kwargs):
    """The machine pool resource an option generator runs for, or None outside a resource."""
    resource = kwargs.get("resource")
    return resource if hasattr(resource, "get_cf_values_as_dict") else None


# ---------------------------------------------------------------------------
# Dialog options
# ---------------------------------------------------------------------------

def generate_options_for_rosa_pool_operation(field=None, **kwargs):
    """Start or Stop, preselecting Start when CloudBolt last recorded the pool as off, stopping or failed to start."""
    initial = "stop"
    resource = _pool_resource(kwargs)
    if resource is not None:
        try:
            state = resource.get_cf_values_as_dict().get("rosa_schedule_state")
            if state in ("off", "stopping", "start failed"):
                initial = "start"
        except Exception as exc:  # noqa: BLE001 - the dialog still opens with Stop preselected
            logger.warning("Could not read the stored power state of %s: %s", resource, exc)
    return {"options": OPERATIONS, "initial_value": initial, "sort": False}


# ---------------------------------------------------------------------------
# Start or stop
# ---------------------------------------------------------------------------

def run(job, resource, **kwargs):
    operation = _text("{{ rosa_pool_operation }}").lower()
    if operation not in ("start", "stop"):
        return "FAILURE", "", "Choose Start or Stop."
    kind = "on" if operation == "start" else "off"

    nodes_text = _text("{{ rosa_pool_nodes }}")
    nodes = None
    if nodes_text and kind == "on":
        try:
            nodes = int(nodes_text)
        except ValueError:
            return "FAILURE", "", f"Nodes must be a whole number, not '{nodes_text}'."
        if nodes < 1:
            return "FAILURE", "", f"Nodes must be 1 or more to start a machine pool, not {nodes}; use Stop to scale it to zero."

    try:
        rosa_machine_pools.pool_target(resource)
    except RosaError as exc:
        return "FAILURE", "", f"'{resource.name}' is not an OpenShift machine pool this action can change: {exc}"

    try:
        result = rosa_machine_pools.run_transition(
            resource, kind, timeout=TRANSITION_TIMEOUT_SECONDS, progress=set_progress,
            replicas=nodes, default_replicas=1,
        )
    except RosaError as exc:
        logger.exception("Machine pool %s failed", operation)
        return "FAILURE", "", f"Could not {operation} machine pool '{resource.name}': {exc}"

    if result.get("error"):
        return "FAILURE", "", f"Could not {operation} machine pool '{resource.name}': {result['error']}"
    if not result.get("done"):
        waiting = result.get("waiting") or "still changing"
        return (
            "WARNING",
            f"Machine pool '{resource.name}' is not finished: {waiting}. The Scale OpenShift Machine Pools "
            "on Power Schedule recurring job finishes the change.",
            "",
        )

    status = rosa_machine_pools.power_schedule_status(resource)
    if kind == "off":
        message = f"Machine pool '{resource.name}' is stopped: its virtual machines are stopped and it runs no nodes."
        if status["has_schedule"] and status["next_action"] == "on":
            message += " Its power schedule starts it again at the next scheduled on."
    else:
        message = f"Machine pool '{resource.name}' is running and its virtual machines are started again."
        if status["has_schedule"]:
            message += " It stays running until the next scheduled off."
    return "SUCCESS", message, ""
