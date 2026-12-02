"""
CloudBolt day-2 resource action: Remove Collaborator (Notebook Workspace).

Revokes one person's access to the workspace. When CloudBolt created that
person's hub user and it has no server and no other shares, the user is
deleted too; a hub user CloudBolt did not create is never deleted.

JupyterHub: PATCH /hub/api/shares/{owner}/{server} with {"user": name}
https://jupyterhub.readthedocs.io/en/5.5.5/reference/sharing.html

Action Inputs:
  - notebook_remove_collaborator (STR, required): hub username with access now

Entry point: run(job, resource=None, **kwargs) -> (status, output_msg, error_msg)
"""

from common.methods import set_progress
from shared_modules.jupyterhub_workspace import (
    F_COLLABORATORS,
    HubError,
    client_for_resource,
    created_users,
    delete_user_if_unused,
    ensure_custom_fields,
    forget_created_user,
    refresh_resource,
    workspace_identity,
)
from utilities.logger import ThreadLogger

logger = ThreadLogger(__name__)


def generate_options_for_notebook_remove_collaborator(field=None, **kwargs):
    """People the workspace is shared with now."""
    resource = kwargs.get("resource")
    current = []
    if resource is not None:
        current = [c for c in (resource.get_value_for_custom_field(F_COLLABORATORS) or "").split(",") if c]
    if not current:
        return [("", "------ This workspace is not shared with anyone ------")]
    return [(name, name) for name in sorted(current)]


def run(job, resource=None, **kwargs):
    if resource is None:
        resource = job.resource_set.first()
    ensure_custom_fields()

    user = "{{ notebook_remove_collaborator }}".strip().lower()
    if not user:
        return "FAILURE", "", "Choose a person to stop sharing with."

    try:
        owner, ws = workspace_identity(resource)
        client, _ = client_for_resource(resource)
        if client.get_server(owner, ws) is None:
            return "FAILURE", "", f"The workspace {owner}/{ws} no longer exists on the hub."

        client.revoke(owner, ws, user)
        set_progress(f"{user} no longer has access to {owner}/{ws}.")
        note = ""
        if user in created_users(resource):
            if delete_user_if_unused(client, user):
                forget_created_user(resource, user)
                note = " Their hub user was deleted because CloudBolt created it and it had nothing else."
            else:
                note = " Their hub user was kept because it still has a workspace or other shared access."
        refresh_resource(resource, client)
    except HubError as exc:
        logger.exception("Remove collaborator failed")
        return "FAILURE", "", str(exc)

    return "SUCCESS", f"{user} can no longer open {owner}/{ws}.{note}", ""
