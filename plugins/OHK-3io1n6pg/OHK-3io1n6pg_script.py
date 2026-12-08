"""
CloudBolt teardown plugin: Retire Notebook Workspace.

Removes the workspace from its hub and cleans up after it:

  1. Look up the workspace's volume claim and volume (read only), so the
     removal can be confirmed afterwards.
  2. Remove the named server. JupyterHub also deletes its shares, and
     KubeSpawner deletes the server's volume claim.
  3. Wait until the server is gone.
  4. Delete each hub user CloudBolt created for this workspace, but only when
     that user has no server at all (a stopped or default server counts) and
     has received no shares. A hub user CloudBolt did not create is never
     deleted.
  5. Confirm the storage is gone when the hub's environment names its
     Kubernetes namespace.

Idempotent: a workspace that is already gone is not an error.

Returns a 3-tuple: (status, output_msg, error_msg)
"""

from common.methods import set_progress
from shared_modules.jupyterhub_workspace import (
    F_ENV,
    HubError,
    client_for_resource,
    created_users,
    delete_user_if_unused,
    storage_for_server,
    verify_storage_removed,
    workspace_identity,
)
from utilities.logger import ThreadLogger

logger = ThreadLogger(__name__)

REMOVE_TIMEOUT_SECONDS = 600


def run(job, resource, **kwargs):
    """Remove the workspace, its unused hub users and its storage."""
    set_progress("Starting Notebook Workspace retirement...")
    logger.info("Notebook workspace teardown plugin started for job %s", job.id)

    if resource is None:
        return "WARNING", "No resource is attached to this job; nothing to retire.", ""
    if not resource.get_value_for_custom_field(F_ENV):
        msg = "This workspace was never recorded on a hub, so there is nothing to remove."
        set_progress(msg)
        return "WARNING", msg, ""

    try:
        owner, ws = workspace_identity(resource)
        client, env = client_for_resource(resource)
    except HubError as exc:
        return "FAILURE", "", str(exc)

    removed, kept = [], []
    try:
        storage = storage_for_server(env, owner, ws)
        if client.remove_server(owner, ws):
            set_progress(f"Removing workspace '{ws}'...")
            client.wait_for_state(owner, ws, {"absent"}, REMOVE_TIMEOUT_SECONDS)
            removed.append(f"workspace {owner}/{ws}")
        else:
            set_progress(f"Workspace '{ws}' is already gone from the hub.")

        for name in created_users(resource):
            if delete_user_if_unused(client, name):
                removed.append(f"hub user {name}")
            else:
                kept.append(f"hub user {name} (it still has a workspace or shared access, or is already gone)")

        storage_message = verify_storage_removed(env, owner, ws, storage=storage)
    except HubError as exc:
        logger.exception("Notebook workspace teardown failed")
        return "FAILURE", "", str(exc)

    parts = []
    parts.append("Removed: " + (", ".join(removed) if removed else "nothing (already gone)") + ".")
    if kept:
        parts.append("Kept: " + "; ".join(kept) + ".")
    if storage_message:
        parts.append(storage_message)
    msg = " ".join(parts)
    status = "WARNING" if storage_message and ("still exists" in storage_message or "could not" in storage_message) else "SUCCESS"
    logger.info(msg)
    return status, msg, ""
