"""
CloudBolt build plugin: Create Notebook Workspace.

Creates a named JupyterHub workspace (a named server with its own persistent
disk) for the person who ordered it. The work lives in
shared_modules/SHM-sihzp1eu (jupyterhub_workspace):

  1. Resolve the hub: an Environment the ordering group can use that carries
     the notebook_hub_connection parameter. The order form's dropdown and this
     plugin both use the group's entitlement query, so a tampered form value
     is refused here.
  2. Create the owner's hub user (the CloudBolt username, lower-cased) when it
     does not exist, and remember that CloudBolt created it.
  3. Start the named server with the chosen size profile and wait until ready.

Expected Action Inputs (declared in OHK-4e9u85zs_metadata.json):
  - notebook_hub_env (INT, required)       : hub Environment id (RBAC gate)
  - notebook_workspace_name (STR, required): workspace name
  - notebook_size (STR, required)          : small | medium | large | gpu

RBAC: end users never see the connection; the service token is read from the
labeled ConnectionInfo only here, on the server (docs/agents/rbac-and-security.md).

Returns a 3-tuple: (status, output_msg, error_msg)
"""

from common.methods import set_progress
from shared_modules.jupyterhub_workspace import (
    F_COLLABORATORS,
    F_CREATED_USERS,
    F_ENV,
    F_KEY,
    F_NAME,
    F_OWNER,
    F_SIZE,
    F_STATE,
    SIZES,
    HubError,
    client_for_env,
    delete_user_if_unused,
    ensure_custom_fields,
    hub_env_options,
    hub_environments_for_group,
    hub_username,
    record_created_user,
    refresh_resource,
    resolve_group,
    size_label,
    sizes_for_env,
    validate_workspace_name,
)
from utilities.logger import ThreadLogger

logger = ThreadLogger(__name__)

READY_TIMEOUT_SECONDS = 900


# ---------------------------------------------------------------------------
# Order-form option generators
# ---------------------------------------------------------------------------

def generate_options_for_notebook_hub_env(field, **kwargs):
    """Notebook hubs the ordering group may use."""
    group = resolve_group(kwargs.get("group"))
    options = hub_env_options(group)
    if not options:
        return [("", "------ No notebook hub is available to this group ------")]
    return options


def generate_options_for_notebook_size(field, **kwargs):
    """Sizes offered by any hub the group can use, in catalog order."""
    group = resolve_group(kwargs.get("group"))
    offered = set()
    for env in hub_environments_for_group(group):
        offered.update(sizes_for_env(env))
    slugs = [slug for slug in SIZES if slug in offered]
    if not slugs:
        return [("", "------ No notebook hub is available to this group ------")]
    return {"options": [(slug, size_label(slug)) for slug in slugs], "initial_value": slugs[0], "sort": False}


# ---------------------------------------------------------------------------
# Build
# ---------------------------------------------------------------------------

def run(job, resource, **kwargs):
    """Create the workspace and wait until it is ready."""
    set_progress("Starting Notebook Workspace build...")
    logger.info("Notebook workspace build plugin started for job %s", job.id)

    ensure_custom_fields()

    env_id_str = "{{ notebook_hub_env }}".strip()
    ws = "{{ notebook_workspace_name }}".strip()
    size = "{{ notebook_size }}".strip().lower()

    if not env_id_str:
        return "FAILURE", "", "Choose a notebook hub. If the list is empty, ask an administrator to give your group access to one."
    try:
        env_id = int(env_id_str)
    except ValueError:
        return "FAILURE", "", "The notebook hub you chose is not valid. Choose one from the list."

    try:
        ws = validate_workspace_name(ws)
    except ValueError as exc:
        return "FAILURE", "", str(exc)

    # ---- The hub must be one this group may use -------------------------
    group = resolve_group(getattr(resource, "group", None))
    env = next((e for e in hub_environments_for_group(group) if e.id == env_id), None)
    if env is None:
        return "FAILURE", "", (
            "Your group cannot use that notebook hub. Choose another, or ask an administrator "
            "to give your group access to it."
        )

    if size not in sizes_for_env(env):
        offered = ", ".join(size_label(s) for s in sizes_for_env(env))
        return "FAILURE", "", f"The hub '{env.name}' does not offer that size. It offers: {offered}."

    owner = hub_username(job.owner)
    if not owner:
        return "FAILURE", "", "CloudBolt could not tell who ordered this workspace."

    try:
        client = client_for_env(env)

        # ---- Refuse a name that is taken, in any state ------------------
        set_progress(f"Checking that {owner}/{ws} does not exist yet...")
        if client.get_server(owner, ws) is not None:
            return "FAILURE", "", (
                f"You already have a workspace named '{ws}' on this hub. Choose another name, "
                "or retire the existing one first."
            )

    except HubError as exc:
        logger.exception("Notebook workspace build failed")
        return "FAILURE", "", str(exc)

    # ---- Record the identity first, so Retire and discovery can find this
    # workspace even if the start below fails or is still running.
    resource.name = f"{owner}/{ws}"
    resource.save()
    resource.set_value_for_custom_field(F_KEY, f"{env.id}:{owner}/{ws}")
    resource.set_value_for_custom_field(F_ENV, env.id)
    resource.set_value_for_custom_field(F_OWNER, owner)
    resource.set_value_for_custom_field(F_NAME, ws)
    resource.set_value_for_custom_field(F_SIZE, size)
    resource.set_value_for_custom_field(F_STATE, "starting")
    resource.set_value_for_custom_field(F_COLLABORATORS, "")
    if resource.get_value_for_custom_field(F_CREATED_USERS) is None:
        resource.set_value_for_custom_field(F_CREATED_USERS, "")

    created = False
    try:
        # ---- Hub user ---------------------------------------------------
        if client.create_user(owner):
            created = True
            set_progress(f"Created hub user '{owner}'.")
            record_created_user(resource, owner)
        else:
            set_progress(f"Hub user '{owner}' already exists; using it.")

        # ---- Start and wait ---------------------------------------------
        set_progress(f"Starting workspace '{ws}' at size {size_label(size)}...")
        outcome = client.start_server(owner, ws, size)
        set_progress(f"The hub accepted the start request ({outcome}); waiting for the workspace to be ready.")
        client.wait_for_state(owner, ws, {"ready"}, READY_TIMEOUT_SECONDS)
    except HubError as exc:
        logger.exception("Notebook workspace build failed")
        # Best effort: leave nothing behind on the hub, so the same name can be ordered again.
        try:
            client.remove_server(owner, ws)
            client.wait_for_state(owner, ws, {"absent"}, 300)
            if created:
                delete_user_if_unused(client, owner)
        except Exception as cleanup_exc:
            logger.warning("Cleanup after the failed build did not finish: %s", cleanup_exc)
        resource.set_value_for_custom_field(F_STATE, "failed")
        return "FAILURE", "", str(exc)

    resource.set_value_for_custom_field(F_STATE, "ready")
    try:
        info = refresh_resource(resource, client)
    except HubError as exc:
        logger.warning("Could not refresh workspace after build: %s", exc)
        info = {"url": ""}

    url = info.get("url") or ""
    msg = f"Workspace '{ws}' is ready. Sign in to the hub as {owner} and open {url}"
    logger.info(msg)
    return "SUCCESS", msg, ""
