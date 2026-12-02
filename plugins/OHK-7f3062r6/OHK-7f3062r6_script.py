"""
CloudBolt day-2 resource action: Stop Workspace (Notebook Workspace).

Stops a running workspace. Its disk is kept, so Start Workspace brings it back
with all files. Idempotent: a workspace that is already stopped is reported as such.

JupyterHub: DELETE /hub/api/users/{name}/servers/{server_name}
https://jupyterhub.readthedocs.io/en/5.5.5/reference/rest-api.html

Entry point: run(job, resource=None, **kwargs) -> (status, output_msg, error_msg)
"""

from shared_modules.jupyterhub_workspace import (
    HubError,
    client_for_resource,
    ensure_custom_fields,
    refresh_resource,
    server_state,
    workspace_identity,
)
from utilities.logger import ThreadLogger

logger = ThreadLogger(__name__)

STOP_TIMEOUT_SECONDS = 300


def run(job, resource=None, **kwargs):
    if resource is None:
        resource = job.resource_set.first()
    ensure_custom_fields()
    try:
        owner, ws = workspace_identity(resource)
        client, _ = client_for_resource(resource)
        server = client.get_server(owner, ws)
        if server is None:
            return "FAILURE", "", f"The workspace {owner}/{ws} no longer exists on the hub."
        state = server_state(server)
        if state == "stopped":
            refresh_resource(resource, client)
            return "SUCCESS", "The workspace is already stopped.", ""
        if state != "stopping":
            client.stop_server(owner, ws)
        client.wait_for_state(owner, ws, {"stopped", "absent"}, STOP_TIMEOUT_SECONDS)
        refresh_resource(resource, client)
    except HubError as exc:
        logger.exception("Stop workspace failed")
        return "FAILURE", "", str(exc)
    return "SUCCESS", "The workspace is stopped and its files are kept. Use Start Workspace to open it again.", ""
