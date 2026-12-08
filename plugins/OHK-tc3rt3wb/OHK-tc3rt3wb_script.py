"""
CloudBolt day-2 resource action: Add Collaborator (Notebook Workspace).

Shares the workspace with a member of the resource's CloudBolt group. The
collaborator needs a hub user to receive the share, so one is created when
missing (and remembered, so Remove Collaborator and retirement can delete it
again when it is unused). They open the owner's URL after signing in to the hub.

JupyterHub: POST /hub/api/shares/{owner}/{server}
https://jupyterhub.readthedocs.io/en/5.5.5/reference/sharing.html

Group membership: Group.get_active_members() returns the UserProfiles of the
group's active users (typings/accounts/models.pyi).

Action Inputs:
  - notebook_collaborator (STR, required): hub username of a group member

Entry point: run(job, resource=None, **kwargs) -> (status, output_msg, error_msg)
"""

from common.methods import set_progress
from shared_modules.jupyterhub_workspace import (
    F_COLLABORATORS,
    HubError,
    client_for_resource,
    ensure_custom_fields,
    hub_username,
    record_created_user,
    refresh_resource,
    workspace_identity,
)
from utilities.logger import ThreadLogger

logger = ThreadLogger(__name__)


def _group_members(resource):
    """{hub username: display label} for the active members of the resource's group."""
    group = getattr(resource, "group", None)
    if group is None:
        return {}
    members = {}
    for profile in group.get_active_members():
        username = hub_username(profile)
        if not username:
            continue
        full_name = ""
        try:
            full_name = profile.user.get_full_name()
        except Exception:  # noqa: BLE001
            pass
        members[username] = f"{full_name} ({username})" if full_name else username
    return members


def generate_options_for_notebook_collaborator(field=None, **kwargs):
    """Group members who are not the owner and do not have access yet."""
    resource = kwargs.get("resource")
    if resource is None:
        return [("", "------ No workspace selected ------")]
    try:
        owner, _ = workspace_identity(resource)
    except HubError:
        owner = ""
    current = {c for c in (resource.get_value_for_custom_field(F_COLLABORATORS) or "").split(",") if c}
    options = [(name, label) for name, label in sorted(_group_members(resource).items(), key=lambda kv: kv[1].lower())
               if name != owner and name not in current]
    if not options:
        return [("", "------ Everyone in your group already has access ------")]
    return options


def run(job, resource=None, **kwargs):
    if resource is None:
        resource = job.resource_set.first()
    ensure_custom_fields()

    user = "{{ notebook_collaborator }}".strip().lower()
    if not user:
        return "FAILURE", "", "Choose a person to share the workspace with."

    try:
        owner, ws = workspace_identity(resource)
        if user == owner:
            return "FAILURE", "", "That person owns the workspace already."
        # The input is a plain form value, so re-check it against the group.
        if user not in _group_members(resource):
            return "FAILURE", "", f"{user} is not an active member of the workspace's group, so it cannot be shared with them."

        client, _ = client_for_resource(resource)
        if client.get_server(owner, ws) is None:
            return "FAILURE", "", f"The workspace {owner}/{ws} no longer exists on the hub."

        if client.create_user(user):
            set_progress(f"Created hub user '{user}'.")
            record_created_user(resource, user)
        client.share(owner, ws, user)
        info = refresh_resource(resource, client)
    except HubError as exc:
        logger.exception("Add collaborator failed")
        return "FAILURE", "", str(exc)

    msg = f"{user} can open {info['url']} after signing in to the hub."
    return "SUCCESS", msg, ""
