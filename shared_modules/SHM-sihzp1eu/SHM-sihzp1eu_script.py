"""
JupyterHub Workspace shared module.

Shared by the Notebook Workspace blueprint (build, teardown, discovery and the
day-2 actions), its UI extension, and the action that installs a hub on an EKS
cluster. It has three parts:

1. ``HubClient`` -- a small JupyterHub REST client. Every call goes to
   ``<hub URL>/hub/api`` with the service token from a ConnectionInfo.
   JupyterHub 5.5.5 REST reference:
   https://jupyterhub.readthedocs.io/en/5.5.5/reference/rest-api.html
   Sharing: https://jupyterhub.readthedocs.io/en/5.5.5/reference/sharing.html

2. CloudBolt-side helpers -- the size catalog, the resource attributes, the
   RBAC-gated list of hubs a group may order on, and ConnectionInfo lookup.
   A hub is an Environment carrying the environment parameter
   ``notebook_hub_connection``; the group's entitled environments
   (``Group.get_available_environments()``) are the only hubs it can see.

3. Storage verification -- after a workspace is removed, a read-only check on
   the hub's Kubernetes cluster that the workspace's volume claim and volume
   are gone, through the cluster's container orchestrator.

Terms: the *owner* is the hub user that owns a workspace; the *workspace* is
a JupyterHub named server of that user.

Import from plugins as::

    from shared_modules.jupyterhub_workspace import HubClient, refresh_resource, ...

Shared-module code is cached by the running CloudBolt process: after changing
this file and syncing, restart CloudBolt for the change to take effect.
"""

import json
import re
import time
import urllib.parse
from collections import OrderedDict

import requests

from accounts.models import Group
from common.methods import get_proxies, set_progress
from infrastructure.models import CustomField, Environment
from utilities.exceptions import CloudBoltException
from utilities.helpers import get_ssl_verification
from utilities.logger import ThreadLogger
from utilities.models import ConnectionInfo

logger = ThreadLogger(__name__)

# ---------------------------------------------------------------------------
# Names shared by every plugin
# ---------------------------------------------------------------------------

RESOURCE_TYPE = "notebook_workspace"

# Environment parameters that make an Environment a hub.
ENV_CONNECTION_FIELD = "notebook_hub_connection"
ENV_SIZES_FIELD = "notebook_hub_sizes"
ENV_NAMESPACE_FIELD = "notebook_hub_namespace"

# Label an administrator puts on the ConnectionInfo that holds the hub URL
# (in IP) and the hub service token (in Password).
CONNECTION_LABEL = "jupyterhub"

# Resource attributes.
F_KEY = "notebook_ws_key"                      # "<env_id>:<owner>/<ws>", discovery identifier
F_ENV = "notebook_ws_hub_env_id"
F_OWNER = "notebook_ws_owner"
F_NAME = "notebook_ws_name"
F_SIZE = "notebook_ws_size"
F_URL = "notebook_ws_url"
F_STATE = "notebook_ws_state"
F_COLLABORATORS = "notebook_ws_collaborators"  # comma list of hub usernames
F_CREATED_USERS = "notebook_ws_created_users"  # comma list of hub users CloudBolt created

REQUEST_TIMEOUT = (10, 30)  # connect, read
CONNECT_ATTEMPTS = 3
POLL_SECONDS = 5

# ---------------------------------------------------------------------------
# Sizes: the single source of truth. profile_list() renders the same entries
# as the hub's singleuser.profileList (z2jh), so the slug a workspace is
# started with always names a profile the hub has.
# https://z2jh.jupyter.org/en/stable/jupyterhub/customizing/user-environment.html#using-multiple-profiles-to-let-users-select-their-environment
# ---------------------------------------------------------------------------

SIZES = OrderedDict([
    ("small", dict(label="Small (1 CPU, 2 GiB)", override={
        "cpu_guarantee": 0.5, "cpu_limit": 1, "mem_guarantee": "1G", "mem_limit": "2G"})),
    ("medium", dict(label="Medium (2 CPU, 4 GiB)", override={
        "cpu_guarantee": 1, "cpu_limit": 2, "mem_guarantee": "2G", "mem_limit": "4G"})),
    ("large", dict(label="Large (4 CPU, 8 GiB)", override={
        "cpu_guarantee": 2, "cpu_limit": 4, "mem_guarantee": "4G", "mem_limit": "8G"})),
    ("gpu", dict(label="GPU (1 NVIDIA GPU, 4 CPU, 16 GiB)", override={
        "cpu_guarantee": 2, "cpu_limit": 4, "mem_guarantee": "8G", "mem_limit": "16G",
        "extra_resource_limits": {"nvidia.com/gpu": "1"},
        "tolerations": [{"key": "nvidia.com/gpu", "operator": "Exists", "effect": "NoSchedule"}]})),
])
DEFAULT_SIZES = ["small", "medium", "large"]

# 1-30 characters: lowercase letters, digits and single hyphens, starting with
# a letter and ending with a letter or digit (the JupyterHub 6 server-name rule).
WORKSPACE_NAME_RE = re.compile(r"^[a-z](?:[a-z0-9]|-(?=[a-z0-9])){0,29}$")


class HubError(Exception):
    """A JupyterHub or hub-setup problem, worded for the person who sees it."""


# ---------------------------------------------------------------------------
# Server state
# ---------------------------------------------------------------------------

def server_state(server):
    """"ready", "starting", "stopping", "stopped" or "absent" from a server entry of the user model."""
    if not server:
        return "absent"
    if server.get("ready"):
        return "ready"
    pending = server.get("pending")
    if pending == "spawn":
        return "starting"
    if pending == "stop":
        return "stopping"
    if server.get("stopped"):
        return "stopped"
    # Pending "check", or a server entry with no flag set: it is mid-transition.
    return "starting" if server.get("started") or pending else "stopped"


def _error_text(response):
    try:
        body = response.json()
    except ValueError:
        return (response.text or "")[:300]
    if isinstance(body, dict):
        for key in ("message", "detail", "error_description", "error"):
            if body.get(key):
                return str(body[key])
    return json.dumps(body)[:300]


def _quote(value):
    return urllib.parse.quote(str(value), safe="")


# ---------------------------------------------------------------------------
# Hub client
# ---------------------------------------------------------------------------

class HubClient:
    """JupyterHub REST client for one hub.

    https://jupyterhub.readthedocs.io/en/5.5.5/reference/rest-api.html
    """

    def __init__(self, base_url, token):
        self.base_url = str(base_url or "").rstrip("/")
        self._token = token
        self.api = self.base_url + "/hub/api"

    @classmethod
    def from_connection_info(cls, ci):
        """Build a client from a ConnectionInfo: ``ip`` is the hub URL, ``password`` the service token."""
        host = (ci.ip or "").strip()
        if not host:
            raise HubError(
                f"The connection '{ci.name}' has no hub address. Ask an administrator to put the "
                "hub URL (for example https://hub.example.com) in its IP field."
            )
        if "://" not in host:
            protocol = (ci.protocol or "https").strip().lower()
            port = ci.port
            default = {"http": 80, "https": 443}.get(protocol)
            host = f"{protocol}://{host}"
            if port and int(port) != default:
                host = f"{host}:{int(port)}"
        host = host.rstrip("/")
        if host.endswith("/hub"):
            host = host[: -len("/hub")]
        if not ci.password:
            raise HubError(
                f"The connection '{ci.name}' has no service token. Ask an administrator to enter the "
                "hub service token in its Password field (Connection Info passwords are cleared "
                "when content is synced)."
            )
        return cls(host, ci.password)

    # -- transport ----------------------------------------------------------

    def _request(self, method, path, expected, **kwargs):
        """Send a request; return the response when its status is in ``expected``, else raise HubError."""
        url = self.api + path
        headers = {"Authorization": f"token {self._token}", "Accept": "application/json"}
        kwargs.setdefault("timeout", REQUEST_TIMEOUT)
        kwargs.setdefault("verify", get_ssl_verification())
        try:
            kwargs.setdefault("proxies", get_proxies(url))
        except Exception:  # noqa: BLE001 - a proxy misconfiguration should not hide the real call
            kwargs.setdefault("proxies", {})
        # A load balancer that is new or moving between zones can hand out an
        # address that does not answer yet. A failed connect never reached the
        # hub, so retrying it is safe for every method.
        for attempt in range(CONNECT_ATTEMPTS):
            try:
                response = requests.request(method, url, headers=headers, **kwargs)
                break
            except requests.exceptions.ConnectionError as exc:
                if attempt + 1 < CONNECT_ATTEMPTS:
                    logger.warning("Could not connect to %s (attempt %s): %s", self.base_url, attempt + 1, exc)
                    time.sleep(POLL_SECONDS)
                    continue
                raise HubError(
                    f"Could not reach the notebook hub at {self.base_url}: {exc}. "
                    "Check that the hub is running and that CloudBolt can reach it."
                )
            except requests.exceptions.RequestException as exc:
                raise HubError(
                    f"Could not reach the notebook hub at {self.base_url}: {exc}. "
                    "Check that the hub is running and that CloudBolt can reach it."
                )
        if response.status_code in expected:
            return response
        text = _error_text(response)
        if response.status_code in (401, 403):
            raise HubError(
                f"The hub refused CloudBolt's service token ({response.status_code}: {text}). Ask an "
                "administrator to check the token and that its role grants admin:users, servers and shares."
            )
        raise HubError(f"The hub answered {response.status_code} to {method} {path}: {text}")

    def _pages(self, path, params=None):
        """Follow offset/limit pagination; return every item.

        JupyterHub pages list endpoints with offset and limit (limit at most 200).
        https://jupyterhub.readthedocs.io/en/5.5.5/reference/rest-api.html#pagination
        """
        items = []
        offset = 0
        limit = 200
        while True:
            query = dict(params or {}, offset=offset, limit=limit)
            body = self._request("GET", path, (200,), params=query).json()
            page = body.get("items", []) if isinstance(body, dict) else body
            items.extend(page)
            if len(page) < limit:
                return items
            offset += len(page)

    # -- hub ----------------------------------------------------------------

    def version(self):
        """The hub's version string. GET /hub/api/ returns {"version": ...}."""
        return self._request("GET", "/", (200,)).json().get("version", "")

    # -- users --------------------------------------------------------------

    def get_user(self, name):
        """The user model with its stopped servers, or None when the user does not exist.

        GET /users/{name}?include_stopped_servers
        """
        response = self._request("GET", f"/users/{_quote(name)}", (200, 404),
                                 params={"include_stopped_servers": 1})
        return None if response.status_code == 404 else response.json()

    def create_user(self, name):
        """Create the hub user. True when created, False when it already existed.

        POST /users/{name} answers 201, or 409 when the user exists.
        """
        response = self._request("POST", f"/users/{_quote(name)}", (201, 409))
        return response.status_code == 201

    def delete_user(self, name):
        """Delete the hub user. A user that does not exist is fine.

        DELETE /users/{name} answers 204; it fails while a named server is still active.
        """
        self._request("DELETE", f"/users/{_quote(name)}", (204, 404))

    def list_users(self):
        """Every hub user with their servers, stopped ones included. GET /users."""
        return self._pages("/users", {"include_stopped_servers": 1})

    # -- servers ------------------------------------------------------------

    def get_server(self, owner, ws):
        """The server entry of the user model, or None when the user or the server is absent."""
        user = self.get_user(owner)
        if user is None:
            return None
        return (user.get("servers") or {}).get(ws)

    def start_server(self, owner, ws, profile):
        """Start the named server with a profile. Returns "started", "pending" or "already running".

        POST /users/{name}/servers/{server_name}; the body is the server's
        user_options (JupyterHub 5), here the z2jh profile slug.
        """
        response = self._request("POST", f"/users/{_quote(owner)}/servers/{_quote(ws)}", (201, 202, 400),
                                 json={"profile": profile})
        if response.status_code == 201:
            return "started"
        if response.status_code == 202:
            return "pending"
        text = _error_text(response)
        if "already running" in text:
            return "already running"
        raise HubError(f"The hub would not start the workspace: {text}")

    def stop_server(self, owner, ws):
        """Stop the named server; it stays on the hub as a stopped server.

        DELETE /users/{name}/servers/{server_name} answers 204 or 202.
        """
        path = f"/users/{_quote(owner)}/servers/{_quote(ws)}"
        for attempt in range(2):
            response = self._request("DELETE", path, (202, 204, 400, 404))
            if response.status_code != 400:
                return
            text = _error_text(response)
            if "not running" in text or "pending stop" in text:
                return
            if "pending" not in text or attempt:
                raise HubError(f"The hub would not stop the workspace: {text}")
            # Still starting: let the spawn settle, then stop it.
            self.wait_for_state(owner, ws, {"ready", "stopped", "absent"}, 900)

    def remove_server(self, owner, ws):
        """Stop and remove the named server and its shares. False when it was already gone.

        DELETE with {"remove": true} answers 204 or 202; KubeSpawner then deletes the
        server's volume claim. A server still stopping is retried once it has stopped.
        """
        path = f"/users/{_quote(owner)}/servers/{_quote(ws)}"
        for attempt in range(2):
            response = self._request("DELETE", path, (202, 204, 400, 404), json={"remove": True})
            if response.status_code == 404:
                return False
            if response.status_code != 400:
                return True
            text = _error_text(response)
            if "pending" not in text or attempt:
                raise HubError(f"The hub would not remove the workspace: {text}")
            # Still starting or stopping: wait until it settles, then remove it.
            self.wait_for_state(owner, ws, {"ready", "stopped", "absent"}, 900)
        return True

    def wait_for_state(self, owner, ws, wanted, timeout, progress=set_progress):
        """Poll until the server's state is in ``wanted`` (a set of names); return its entry (None if absent).

        Raises HubError on timeout, and when waiting for "ready" and the server ends
        stopped or absent after it started (the spawn failed).
        """
        deadline = time.time() + timeout
        last = None
        seen_active = False
        idle_polls = 0
        while True:
            server = self.get_server(owner, ws)
            state = server_state(server)
            if state != last:
                progress(f"Workspace is {state}")
                last = state
            if state in wanted:
                return server
            if state in ("starting", "ready"):
                seen_active = True
            elif "ready" in wanted and state in ("stopped", "absent"):
                idle_polls += 1
                if seen_active or idle_polls >= 3:
                    raise HubError(
                        "The workspace did not start: the hub stopped it again. The most likely causes are a "
                        "cluster with no room for the chosen size or a missing storage class; ask an "
                        "administrator to look at the hub's pod events."
                    )
            if time.time() >= deadline:
                raise HubError(
                    f"The workspace is still {state} after {timeout} seconds. Check it again later; "
                    "if it stays that way, ask an administrator to look at the hub."
                )
            time.sleep(POLL_SECONDS)

    # -- shares -------------------------------------------------------------
    # https://jupyterhub.readthedocs.io/en/5.5.5/reference/sharing.html

    def list_shares(self, owner, ws):
        """Usernames the workspace is shared with. GET /shares/{owner}/{server}."""
        items = self._pages(f"/shares/{_quote(owner)}/{_quote(ws)}")
        return [item["user"]["name"] for item in items if (item.get("user") or {}).get("name")]

    def share(self, owner, ws, user):
        """Share the workspace with an existing hub user. POST /shares/{owner}/{server}."""
        try:
            self._request("POST", f"/shares/{_quote(owner)}/{_quote(ws)}", (200,), json={"user": user})
        except HubError as exc:
            if "No such user" in str(exc):
                raise HubError(f"The hub has no user '{user}' to share with.")
            raise

    def revoke(self, owner, ws, user):
        """Revoke one user's share. PATCH /shares/{owner}/{server} with {"user": name}."""
        self._request("PATCH", f"/shares/{_quote(owner)}/{_quote(ws)}", (200, 404), json={"user": user})

    def shares_received(self, user):
        """Shares other users gave this user. GET /users/{name}/shared."""
        return self._pages(f"/users/{_quote(user)}/shared")


# ---------------------------------------------------------------------------
# Custom fields
# ---------------------------------------------------------------------------

# (name, label, type, description, show_as_attribute)
RESOURCE_FIELDS = [
    (F_OWNER, "Owner", "STR", "Hub user that owns the workspace.", True),
    (F_NAME, "Workspace", "STR", "Name of the workspace on the hub.", True),
    (F_SIZE, "Size", "STR", "Size the workspace runs with: small, medium, large or gpu.", True),
    (F_URL, "URL", "URL", "Address that opens the workspace after signing in to the hub.", True),
    (F_STATE, "State", "STR", "Whether the workspace is ready, starting, stopping or stopped.", True),
    (F_COLLABORATORS, "Collaborators", "STR", "Hub users the workspace is shared with.", True),
    (F_KEY, "Workspace Key", "STR", "Hub environment, owner and workspace; the identifier discovery uses.", False),
    (F_ENV, "Hub Environment ID", "INT", "ID of the environment that holds the hub's connection.", False),
    (F_CREATED_USERS, "Hub Users Created", "STR", "Hub users CloudBolt created for this workspace.", False),
]

ENVIRONMENT_FIELDS = [
    (ENV_CONNECTION_FIELD, "Notebook Hub Connection", "STR",
     "Name or ID of the connection labeled jupyterhub that holds the notebook hub's URL and service token."),
    (ENV_SIZES_FIELD, "Notebook Hub Sizes", "STR",
     "Comma-separated sizes the hub offers: small, medium, large, gpu. Default small,medium,large."),
    (ENV_NAMESPACE_FIELD, "Notebook Hub Namespace", "STR",
     "Kubernetes namespace the hub runs in; lets CloudBolt confirm storage is removed with a workspace."),
]


def ensure_custom_fields():
    """Create the resource attributes and the environment parameters. Idempotent.

    The notebook_ws_* fields belong to this blueprint, so their label,
    description and show_as_attribute are kept in line with the table above.
    The environment parameters are only created, never rewritten.
    """
    for name, label, cf_type, description, show in RESOURCE_FIELDS:
        cf, created = CustomField.objects.get_or_create(
            name=name,
            defaults=dict(label=label, description=description, type=cf_type,
                          show_on_servers=False, show_as_attribute=show),
        )
        if created:
            continue
        changed = False
        for attr, value in (("label", label), ("description", description), ("show_as_attribute", show)):
            if getattr(cf, attr, None) != value:
                setattr(cf, attr, value)
                changed = True
        if changed:
            cf.save()
    for name, label, cf_type, description in ENVIRONMENT_FIELDS:
        CustomField.objects.get_or_create(
            name=name,
            defaults=dict(label=label, description=description, type=cf_type,
                          show_on_servers=False, show_as_attribute=False),
        )


# ---------------------------------------------------------------------------
# Hubs, groups and connections
# ---------------------------------------------------------------------------

def resolve_group(group):
    """The group kwarg arrives as a Group or as its name depending on caller."""
    if group is None or isinstance(group, Group):
        return group
    return Group.objects.filter(name=str(group)).first()


def hub_environments_for_group(group):
    """Hub environments the group may use.

    ``Group.get_available_environments()`` returns the environments entitled to
    the group (and its ancestors) plus every unconstrained one; the result is
    narrowed to those carrying notebook_hub_connection. docs/agents/rbac-and-security.md
    """
    group = resolve_group(group)
    if group is None:
        return []
    available_ids = [env.id for env in group.get_available_environments()]
    return list(
        Environment.objects.filter(id__in=available_ids,
                                   custom_field_options__field__name=ENV_CONNECTION_FIELD)
        .distinct().order_by("name")
    )


def hub_env_options(group):
    """[(environment id, label), ...] for the order form's hub dropdown."""
    options = []
    for env in hub_environments_for_group(group):
        try:
            label = connection_for_env(env).name
        except Exception:  # noqa: BLE001 - a broken hub still shows, by environment name
            label = env.name
        options.append((env.id, label))
    return options


def env_value(env, field_name):
    """An environment parameter's value as stripped text, or None when unset."""
    value = env.get_cfv(field_name)
    value = "" if value is None else str(value).strip()
    return value or None


def connection_for_env(env):
    """The ConnectionInfo labeled ``jupyterhub`` that the environment names.

    The label is enforced even though the reference comes from an environment
    parameter: it is what an administrator uses to mark a connection as safe
    for this integration.
    """
    ref = env_value(env, ENV_CONNECTION_FIELD)
    if not ref:
        raise HubError(
            f"The environment '{env.name}' is not set up as a notebook hub. Ask an administrator to set its "
            f"environment parameter {ENV_CONNECTION_FIELD} to the name of the hub's connection."
        )
    labeled = ConnectionInfo.objects.filter(labels__name=CONNECTION_LABEL)
    connection = labeled.filter(global_id=ref).first() or labeled.filter(name=ref).first()
    if connection is None:
        raise HubError(
            f"No connection labeled '{CONNECTION_LABEL}' matches '{ref}'. Ask an administrator to check that "
            f"the connection exists, carries the '{CONNECTION_LABEL}' label (Admin > Connection Info), and "
            f"matches the {ENV_CONNECTION_FIELD} value on the environment '{env.name}'."
        )
    return connection


def client_for_env(env):
    return HubClient.from_connection_info(connection_for_env(env))


def client_for_resource(resource):
    """(HubClient, Environment) for the hub a workspace resource lives on."""
    try:
        env_id = int(str(resource.get_value_for_custom_field(F_ENV)).strip())
    except (TypeError, ValueError):
        raise HubError("This workspace does not record which hub it is on. Ask an administrator to check it.")
    env = Environment.objects.filter(id=env_id).first()
    if env is None:
        raise HubError("The hub environment of this workspace no longer exists. Ask an administrator to restore it.")
    return client_for_env(env), env


def sizes_for_env(env):
    """Size slugs the hub offers, in catalog order; default small, medium, large."""
    text = env_value(env, ENV_SIZES_FIELD)
    if not text:
        return list(DEFAULT_SIZES)
    wanted = {part.strip().lower() for part in text.split(",") if part.strip()}
    slugs = [slug for slug in SIZES if slug in wanted]
    return slugs or list(DEFAULT_SIZES)


def size_label(slug):
    entry = SIZES.get(slug)
    return entry["label"] if entry else str(slug)


def profile_list(slugs):
    """z2jh ``singleuser.profileList`` entries for the slugs; the first is the default."""
    profiles = []
    for index, slug in enumerate(s for s in slugs if s in SIZES):
        profile = {"display_name": SIZES[slug]["label"], "slug": slug,
                   "kubespawner_override": json.loads(json.dumps(SIZES[slug]["override"]))}
        if index == 0:
            profile["default"] = True
        profiles.append(profile)
    return profiles


def hub_username(user_or_profile):
    """A CloudBolt user's name as a hub username: stripped and lower-cased."""
    user = getattr(user_or_profile, "user", None) or user_or_profile
    name = getattr(user, "username", None)
    if name is None:
        name = str(user_or_profile or "")
    return str(name).strip().lower()


def validate_workspace_name(name):
    """Return the cleaned name, or raise ValueError saying the rule in plain words."""
    name = str(name or "").strip()
    if not WORKSPACE_NAME_RE.match(name):
        raise ValueError(
            "A workspace name is 1 to 30 characters: lowercase letters, digits and single hyphens, "
            "starting with a letter and ending with a letter or digit (for example 'forecasting-2').",
        )
    return name


def workspace_url(client, server, owner=None, ws=None):
    """Address that opens the workspace: the server's full_url, else the hub URL plus its path."""
    server = server or {}
    if server.get("full_url"):
        return server["full_url"]
    path = server.get("url")
    if not path and owner and ws:
        path = f"/user/{_quote(owner)}/{_quote(ws)}/"
    return client.base_url + path if path else ""


# ---------------------------------------------------------------------------
# Resource state
# ---------------------------------------------------------------------------

def workspace_identity(resource):
    """(owner, workspace) recorded on a workspace resource."""
    owner = resource.get_value_for_custom_field(F_OWNER)
    ws = resource.get_value_for_custom_field(F_NAME)
    if (not owner or not ws) and "/" in (resource.name or ""):
        owner, ws = resource.name.split("/", 1)
    if not owner or not ws:
        raise HubError("This workspace does not record its owner and name. Ask an administrator to check it.")
    return str(owner), str(ws)


def refresh_resource(resource, client=None):
    """Read the workspace from the hub and write state, size, URL and collaborators on the resource."""
    if client is None:
        client, _ = client_for_resource(resource)
    owner, ws = workspace_identity(resource)
    server = client.get_server(owner, ws)
    state = server_state(server)
    profile = ((server or {}).get("user_options") or {}).get("profile")
    size = profile if profile in SIZES else resource.get_value_for_custom_field(F_SIZE)
    url = workspace_url(client, server, owner, ws)
    try:
        collaborators = client.list_shares(owner, ws) if server else []
    except HubError as exc:
        logger.warning("Could not list shares of %s/%s: %s", owner, ws, exc)
        collaborators = [c for c in (resource.get_value_for_custom_field(F_COLLABORATORS) or "").split(",") if c]
    resource.set_value_for_custom_field(F_STATE, state)
    if size:
        resource.set_value_for_custom_field(F_SIZE, size)
    if url:
        resource.set_value_for_custom_field(F_URL, url)
    resource.set_value_for_custom_field(F_COLLABORATORS, ",".join(sorted(collaborators)))
    return {"state": state, "size": size, "url": url, "collaborators": sorted(collaborators),
            "last_activity": (server or {}).get("last_activity"), "started": (server or {}).get("started")}


def created_users(resource):
    value = resource.get_value_for_custom_field(F_CREATED_USERS) or ""
    return [name for name in (part.strip() for part in str(value).split(",")) if name]


def record_created_user(resource, name):
    names = created_users(resource)
    if name not in names:
        names.append(name)
        resource.set_value_for_custom_field(F_CREATED_USERS, ",".join(names))


def forget_created_user(resource, name):
    names = [n for n in created_users(resource) if n != name]
    resource.set_value_for_custom_field(F_CREATED_USERS, ",".join(names))


def _server_in_use(server_name, server):
    """Whether a server entry means the user still has work on the hub.

    Every named server counts. The hub creates a stopped default server ("") for
    each user the first time it builds the user model, so the default server counts
    only when it is running or has ever been used (it has a start or activity time);
    a default server that was used may own the user's home volume.
    """
    if server_name != "":
        return True
    if server_state(server) != "stopped":
        return True
    return bool((server or {}).get("started") or (server or {}).get("last_activity"))


def _share_server_name(item):
    """"owner/server" from a share model (its server.user is a name or a {"name": ...} dict)."""
    server = item.get("server") or {}
    owner = server.get("user")
    owner = owner.get("name") if isinstance(owner, dict) else owner
    return f"{owner}/{server.get('name', '')}"


def delete_user_if_unused(client, name, progress=set_progress):
    """Delete a hub user only when it has no workspace (named server, or a default server
    that was ever used) and has received no shares. Returns True when the user was deleted."""
    user = client.get_user(name)
    if user is None:
        return False
    in_use = sorted(n or "(default)" for n, srv in (user.get("servers") or {}).items() if _server_in_use(n, srv))
    if in_use:
        progress(f"Keeping hub user '{name}': it still has server(s) {', '.join(in_use)}.")
        return False
    received = client.shares_received(name)
    if received:
        shared = sorted({_share_server_name(item) for item in received})
        progress(f"Keeping hub user '{name}': other workspaces are shared with it ({', '.join(shared)}).")
        return False
    client.delete_user(name)
    progress(f"Deleted hub user '{name}'.")
    return True


# ---------------------------------------------------------------------------
# Storage verification (Kubernetes, read only)
# ---------------------------------------------------------------------------

# KubeSpawner 7.1.0 labels a user's volume claim component=singleuser-storage and
# hub.jupyter.org/username=<safe slug of the username>; the server name is only in
# the annotations hub.jupyter.org/username and hub.jupyter.org/servername, unescaped.
# The label value is a slug (hashed when the name is not a valid label), so claims are
# listed by the component label and matched on the annotations.
# https://github.com/jupyterhub/kubespawner/blob/7.1.0/kubespawner/spawner.py
# (get_pvc_manifest, _build_common_labels, _build_common_annotations)
PVC_COMPONENT_SELECTOR = "component=singleuser-storage"
ANNOTATION_USERNAME = "hub.jupyter.org/username"
ANNOTATION_SERVERNAME = "hub.jupyter.org/servername"


class _KubeClient:
    """Reads PersistentVolumeClaims and PersistentVolumes through the cluster's orchestrator wrapper."""

    def __init__(self, wrapper):
        self._wrapper = wrapper
        base = wrapper.get_clusterrole_url("v1", skip_base_url_version=True)
        self._root = base[: -len("/api")] if base.endswith("/api") else base

    def _get(self, path, params=None, allow_404=False):
        expected = [200] + ([404] if allow_404 else [])
        kwargs = {"expected_statuses": expected}
        if params:
            kwargs["params"] = params
        try:
            response = self._wrapper.requests_get(f"{self._root}{path}", **kwargs)
        except CloudBoltException as exc:
            raise HubError(str(exc))
        except requests.exceptions.RequestException as exc:
            raise HubError(f"Could not reach the Kubernetes API: {exc}")
        return None if response.status_code == 404 else response.json()

    def list_workspace_claims(self, namespace, owner, ws):
        """Volume claims in the namespace that belong to owner/ws.

        https://kubernetes.io/docs/reference/kubernetes-api/config-and-storage-resources/persistent-volume-claim-v1/#list-list-or-watch-objects-of-kind-persistentvolumeclaim
        """
        body = self._get(f"/api/v1/namespaces/{_quote(namespace)}/persistentvolumeclaims",
                         {"labelSelector": PVC_COMPONENT_SELECTOR}) or {}
        found = []
        for item in body.get("items", []):
            annotations = (item.get("metadata") or {}).get("annotations") or {}
            if annotations.get(ANNOTATION_USERNAME) == owner and annotations.get(ANNOTATION_SERVERNAME, "") == ws:
                found.append(item)
        return found

    def get_volume(self, name):
        """https://kubernetes.io/docs/reference/kubernetes-api/config-and-storage-resources/persistent-volume-v1/#get-read-the-specified-persistentvolume"""
        return self._get(f"/api/v1/persistentvolumes/{_quote(name)}", allow_404=True)


def _kube_for_env(env):
    """(_KubeClient, namespace) when the hub environment can be checked, else None."""
    namespace = env_value(env, ENV_NAMESPACE_FIELD)
    if not namespace or not env.container_orchestrator_id:
        return None
    from containerorchestrators.kuberneteshandler.models import Kubernetes

    orchestrator = Kubernetes.objects.filter(id=env.container_orchestrator_id).first()
    if orchestrator is None:
        return None
    return _KubeClient(orchestrator.get_api_wrapper()), namespace


def storage_for_server(env, owner, ws):
    """The workspace's volume claim and volume, read before the workspace is removed.

    Returns {"namespace", "pvc", "pv", "volume_handle"} (pvc is None when no claim exists),
    or None when the storage cannot be looked up from this environment.
    """
    try:
        kube = _kube_for_env(env)
        if kube is None:
            return None
        client, namespace = kube
        claims = client.list_workspace_claims(namespace, owner, ws)
        if not claims:
            return {"namespace": namespace, "pvc": None, "pv": None, "volume_handle": None}
        pvc = claims[0]
        pv_name = (pvc.get("spec") or {}).get("volumeName")
        handle = None
        if pv_name:
            pv = client.get_volume(pv_name)
            handle = (((pv or {}).get("spec") or {}).get("csi") or {}).get("volumeHandle")
        return {"namespace": namespace, "pvc": pvc["metadata"]["name"], "pv": pv_name, "volume_handle": handle}
    except Exception as exc:  # noqa: BLE001 - storage lookup must never block a teardown
        logger.warning("Could not look up workspace storage: %s", exc)
        return None


def verify_storage_removed(env, owner, ws, timeout=300, progress=set_progress, storage=None):
    """Confirm the workspace's volume claim and volume are gone; return a sentence for the job output.

    ``storage`` is what storage_for_server returned before the removal. Returns None when
    the storage cannot be checked from this environment.
    """
    try:
        kube = _kube_for_env(env)
        if kube is None:
            return None
        client, namespace = kube
        pv_name = (storage or {}).get("pv")
        deadline = time.time() + timeout
        while True:
            claims = client.list_workspace_claims(namespace, owner, ws)
            volume = client.get_volume(pv_name) if pv_name else None
            if not claims and volume is None:
                what = f"volume claim {storage['pvc']} and volume {pv_name}" if pv_name else "volume claim"
                return f"Storage removed: the {what} no longer exist in namespace {namespace}."
            if time.time() >= deadline:
                left = []
                if claims:
                    left.append(f"volume claim {claims[0]['metadata']['name']}")
                if volume is not None:
                    handle = (storage or {}).get("volume_handle")
                    left.append(f"volume {pv_name}" + (f" (disk {handle})" if handle else ""))
                return (f"Storage still exists after {timeout} seconds: {' and '.join(left)} in namespace {namespace}. "
                        "An administrator should check the storage class's reclaim policy and delete it if it is orphaned.")
            progress("Waiting for the workspace's storage to be removed")
            time.sleep(POLL_SECONDS)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not verify workspace storage: %s", exc)
        return f"Storage could not be checked: {exc}"
