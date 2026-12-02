"""
CloudBolt discovery plugin: Notebook Workspaces.

Inventories the named workspaces (JupyterHub named servers) on every notebook
hub, that is every Environment carrying notebook_hub_connection, and returns
one dict per workspace for CloudBolt to create or update Resources under the
"Notebook Workspace" blueprint. A user's default server (the unnamed one) is
not a workspace and is ignored.

Discovery contract (docs/agents/plugin-templates.md, section 2):
  - Only dicts are returned; the sync creates and updates the resources.
  - RESOURCE_IDENTIFIER is notebook_ws_key, "<environment id>:<owner>/<workspace>".
    Environments that share one hub (the same connection) are listed once, and a
    workspace that already has a resource keeps that resource's key.
  - A tracked workspace is retired (lifecycle HISTORICAL) only when its hub was
    listed without it and a direct GET of its user shows no such server. A hub
    that cannot be reached proves nothing: its resources are returned by
    identifier alone, which changes nothing. A resource with a job running is
    never retired. auto_historical_resources stays false.
  - The new resource goes to the Unassigned group; an owner who matches a
    CloudBolt username becomes the resource owner.

JupyterHub: GET /hub/api/users?include_stopped_servers
https://jupyterhub.readthedocs.io/en/5.5.5/reference/rest-api.html

Entry point: discover_resources(**kwargs) -> list[dict]
"""

from common.methods import set_progress
from infrastructure.models import Environment
from jobs.models import Job
from shared_modules.jupyterhub_workspace import (
    ENV_CONNECTION_FIELD,
    F_COLLABORATORS,
    F_ENV,
    F_KEY,
    F_NAME,
    F_OWNER,
    F_SIZE,
    F_STATE,
    F_URL,
    SIZES,
    HubClient,
    HubError,
    connection_for_env,
    server_state,
    workspace_url,
)
from utilities.logger import ThreadLogger

logger = ThreadLogger(__name__)

RESOURCE_IDENTIFIER = F_KEY


def _has_running_job(resource):
    """A job still running on the resource may be about to create or remove its workspace."""
    return (
        resource.jobs.filter(status__in=Job.ACTIVE_STATUSES).exists()
        or Job.objects.filter(
            status__in=Job.ACTIVE_STATUSES,
            job_parameters__hookparameters__resources=resource,
        ).exists()
    )


def _owner_profile(username):
    from accounts.models import UserProfile

    return UserProfile.objects.filter(user__username__iexact=username).first()


def _hubs():
    """[{"envs": [ids], "client": HubClient or None}, ...] one entry per distinct connection."""
    hubs = {}
    for env in Environment.objects.filter(custom_field_options__field__name=ENV_CONNECTION_FIELD).distinct().order_by("id"):
        try:
            connection = connection_for_env(env)
            key = connection.pk
        except HubError as exc:
            set_progress(f"Skipping environment {env.name}: {exc}")
            hubs.setdefault(("env", env.id), {"envs": [], "connection": None})["envs"].append(env.id)
            continue
        entry = hubs.setdefault(key, {"envs": [], "connection": connection})
        entry["envs"].append(env.id)
    return list(hubs.values())


def discover_resources(**kwargs):
    blueprint = kwargs.get("blueprint")
    existing = []
    if blueprint is not None:
        existing = list(blueprint.resource_set.filter(lifecycle="ACTIVE"))

    discovered = []
    returned = set()
    listed_hub_of_env = {}   # env id -> HubClient for hubs listed successfully

    for hub in _hubs():
        env_ids = hub["envs"]
        if hub["connection"] is None:
            continue
        try:
            client = HubClient.from_connection_info(hub["connection"])
            set_progress(f"Discovering workspaces on {client.base_url}...")
            users = client.list_users()
        except HubError as exc:
            set_progress(f"Could not list the hub for environments {env_ids}: {exc}")
            logger.warning("Notebook hub could not be listed: %s", exc)
            continue
        for env_id in env_ids:
            listed_hub_of_env[env_id] = client

        # Resources already tracking a workspace on this hub keep their key and environment.
        known = {}
        for resource in existing:
            values = resource.get_cf_values_as_dict()
            try:
                resource_env = int(str(values.get(F_ENV)).strip())
            except (TypeError, ValueError):
                continue
            if resource_env in env_ids and values.get(F_OWNER) and values.get(F_NAME):
                known[(values[F_OWNER], values[F_NAME])] = (values.get(F_KEY), resource_env)

        for user in users:
            owner = user.get("name")
            for ws, server in (user.get("servers") or {}).items():
                if not owner or not ws:
                    continue
                key, env_id = known.get((owner, ws), (None, env_ids[0]))
                key = key or f"{env_id}:{owner}/{ws}"
                profile = ((server or {}).get("user_options") or {}).get("profile")
                record = {
                    "name": f"{owner}/{ws}",
                    RESOURCE_IDENTIFIER: key,
                    F_ENV: env_id,
                    F_OWNER: owner,
                    F_NAME: ws,
                    F_STATE: server_state(server),
                    F_URL: workspace_url(client, server, owner, ws),
                    F_SIZE: profile if profile in SIZES else None,
                }
                try:
                    record[F_COLLABORATORS] = ",".join(sorted(client.list_shares(owner, ws)))
                except HubError as exc:
                    logger.warning("Could not list shares of %s/%s: %s", owner, ws, exc)
                profile_obj = _owner_profile(owner)
                if profile_obj is not None:
                    record["owner"] = profile_obj
                discovered.append({k: v for k, v in record.items() if v is not None})
                returned.add(key)

    # ---- Tracked workspaces the listing did not return --------------------
    for resource in existing:
        values = resource.get_cf_values_as_dict()
        key = values.get(F_KEY)
        if not key or key in returned:
            continue
        client = None
        try:
            client = listed_hub_of_env.get(int(str(values.get(F_ENV)).strip()))
        except (TypeError, ValueError):
            pass
        gone = False
        if client is not None and not _has_running_job(resource):
            try:
                # GET /users/{name} answers 404 for a user that does not exist; a user without
                # the named server has no entry in "servers". Either proves the workspace is gone.
                gone = client.get_server(values.get(F_OWNER), values.get(F_NAME)) is None
            except HubError:
                gone = False
        if gone:
            set_progress(f"Workspace {resource.name} no longer exists on the hub; retiring it")
            discovered.append({RESOURCE_IDENTIFIER: key, "lifecycle": "HISTORICAL"})
        else:
            discovered.append({RESOURCE_IDENTIFIER: key})

    set_progress(f"Discovered {len(returned)} notebook workspace(s).")
    return discovered
