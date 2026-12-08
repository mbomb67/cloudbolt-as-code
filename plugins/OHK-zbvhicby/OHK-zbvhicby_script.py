"""
CloudBolt day-2 resource action: Change Workspace Size (Notebook Workspace).

Stops the workspace, starts it again with the chosen size profile, and waits
until it is ready. Only CPU and memory change: the workspace's disk is created
once and keeps its original size.

JupyterHub: DELETE then POST /hub/api/users/{name}/servers/{server_name}
https://jupyterhub.readthedocs.io/en/5.5.5/reference/rest-api.html

Action Inputs:
  - notebook_new_size (STR, required): a size the hub offers, other than the current one

Entry point: run(job, resource=None, **kwargs) -> (status, output_msg, error_msg)
"""

from common.methods import set_progress
from shared_modules.jupyterhub_workspace import (
    F_SIZE,
    HubError,
    client_for_resource,
    ensure_custom_fields,
    refresh_resource,
    size_label,
    sizes_for_env,
    workspace_identity,
)
from utilities.logger import ThreadLogger

logger = ThreadLogger(__name__)

STOP_TIMEOUT_SECONDS = 300
READY_TIMEOUT_SECONDS = 900


def generate_options_for_notebook_new_size(field=None, **kwargs):
    """The hub's sizes except the one the workspace has now."""
    resource = kwargs.get("resource")
    if resource is None:
        return [("", "------ No workspace selected ------")]
    try:
        _, env = client_for_resource(resource)
    except HubError as exc:
        return [("", f"------ {exc} ------")]
    current = resource.get_value_for_custom_field(F_SIZE)
    slugs = [s for s in sizes_for_env(env) if s != current]
    if not slugs:
        return [("", "------ The hub offers no other size ------")]
    return [(s, size_label(s)) for s in slugs]


def run(job, resource=None, **kwargs):
    if resource is None:
        resource = job.resource_set.first()
    ensure_custom_fields()

    new_size = "{{ notebook_new_size }}".strip().lower()
    if not new_size:
        return "FAILURE", "", "Choose a size."

    try:
        owner, ws = workspace_identity(resource)
        client, env = client_for_resource(resource)
        if new_size not in sizes_for_env(env):
            return "FAILURE", "", f"The hub '{env.name}' does not offer the size '{new_size}'."
        server = client.get_server(owner, ws)
        if server is None:
            return "FAILURE", "", f"The workspace {owner}/{ws} no longer exists on the hub."
        current = (server.get("user_options") or {}).get("profile")
        if current == new_size and server.get("ready"):
            refresh_resource(resource, client)
            return "SUCCESS", f"The workspace already runs at {size_label(new_size)}.", ""

        set_progress("Stopping the workspace...")
        client.stop_server(owner, ws)
        client.wait_for_state(owner, ws, {"stopped", "absent"}, STOP_TIMEOUT_SECONDS)
        if client.get_server(owner, ws) is None:
            return "FAILURE", "", f"The workspace {owner}/{ws} disappeared while stopping; its disk may be gone."

        set_progress(f"Starting the workspace at {size_label(new_size)}...")
        client.start_server(owner, ws, new_size)
        client.wait_for_state(owner, ws, {"ready"}, READY_TIMEOUT_SECONDS)
        info = refresh_resource(resource, client)
    except HubError as exc:
        logger.exception("Change size failed")
        try:
            refresh_resource(resource)
        except Exception:  # noqa: BLE001
            pass
        return "FAILURE", "", str(exc)

    msg = (f"The workspace now runs at {size_label(new_size)} and is ready at {info['url']}. "
           "Only CPU and memory changed; the disk keeps its original size.")
    return "SUCCESS", msg, ""
