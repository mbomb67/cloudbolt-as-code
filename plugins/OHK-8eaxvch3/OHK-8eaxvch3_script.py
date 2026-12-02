"""
CloudBolt day-2 resource action: Start Workspace (Notebook Workspace).

Starts a stopped workspace with the size it last ran with, for example after
the hub's idle culler stopped it. Idempotent: a workspace that is running or
starting is reported as such.

JupyterHub: POST /hub/api/users/{name}/servers/{server_name}
https://jupyterhub.readthedocs.io/en/5.5.5/reference/rest-api.html

Entry point: run(job, resource=None, **kwargs) -> (status, output_msg, error_msg)
"""

from shared_modules.jupyterhub_workspace import (
    F_SIZE,
    SIZES,
    HubError,
    client_for_resource,
    ensure_custom_fields,
    refresh_resource,
    server_state,
    sizes_for_env,
    workspace_identity,
)
from utilities.logger import ThreadLogger

logger = ThreadLogger(__name__)

READY_TIMEOUT_SECONDS = 900


def run(job, resource=None, **kwargs):
    if resource is None:
        resource = job.resource_set.first()
    ensure_custom_fields()
    try:
        owner, ws = workspace_identity(resource)
        client, env = client_for_resource(resource)
        server = client.get_server(owner, ws)
        if server is None:
            return "FAILURE", "", f"The workspace {owner}/{ws} no longer exists on the hub, so it cannot be started."
        state = server_state(server)
        if state == "ready":
            info = refresh_resource(resource, client)
            return "SUCCESS", f"The workspace is already running at {info['url']}.", ""
        if state == "stopping":
            client.wait_for_state(owner, ws, {"stopped", "absent"}, 300)

        profile = ((server.get("user_options") or {}).get("profile")
                   or resource.get_value_for_custom_field(F_SIZE))
        if profile not in SIZES:
            profile = sizes_for_env(env)[0]
        if state != "starting":
            client.start_server(owner, ws, profile)
        client.wait_for_state(owner, ws, {"ready"}, READY_TIMEOUT_SECONDS)
        info = refresh_resource(resource, client)
    except HubError as exc:
        logger.exception("Start workspace failed")
        return "FAILURE", "", str(exc)
    return "SUCCESS", f"The workspace is running. Sign in to the hub and open {info['url']}.", ""
