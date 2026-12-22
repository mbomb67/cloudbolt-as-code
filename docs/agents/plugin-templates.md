# CloudBolt Plugin Templates

Comprehensive reference for the Python entry points and templates that go inside `plugins/OHK-<id>/<OHK-id>_script.py` (and the equivalent inline scripts on other content types). The metadata layout that wires these plugins to blueprints, RSAs, recurring jobs, etc. lives in [metadata-schemas.md](metadata-schemas.md).

## Plugin Architecture

CloudBolt CMP is a Django-based hybrid cloud automation platform. In the **Source Control Repos** layout this repo uses, every plugin script lives at `plugins/OHK-<id>/OHK-<id>_script.py` next to its `OHK-<id>_metadata.json`. The plugin is wired into other content by another content unit's `dependencies.hook → "plugins/OHK-<id>"` cross-reference — there is no `<provider>/<service>/` directory structure or `build_<service>.py` naming convention anymore.

**Key Principles:**
- Use small, composable functions.
- Separate CloudBolt orchestration logic from provider/client integration logic.
- Don't introduce new frameworks unless standard or already used by CloudBolt.
- Make all progress messages descriptive and user-friendly.
- **Prefer f-strings for string formatting** — `f"Created bucket '{name}' in {region}"` over `.format()`, `%`, or `+` concatenation; they read best and keep the value next to its placeholder. The one exception is `logger.*` calls, which idiomatically use lazy `%s` args (`logger.info("Discovering buckets for handler %s", handler)`) so the message is only built when that log level is active — that pattern is used throughout these templates and should stay.
- Always consult the `typings/` stubs at the repo root as the **Source of Truth** for CloudBolt API methods. `typings/` is copied from `/var/opt/cloudbolt/proserv/typings` on your appliance and gitignored (see [docs/dev-environment-setup.md](../dev-environment-setup.md)). If it is missing, copy it; never guess the API.

## 1. Build Plugins

**Purpose:** Provision new resources in cloud providers.

**Location:** `plugins/OHK-<id>/OHK-<id>_script.py`. Wired into a blueprint via `blueprints/BP-<id>/BP-<id>_metadata.json.deployment_items[].dependencies.hook = "plugins/OHK-<id>"`.

**Entry Point:** `run(job, **kwargs)`.

**Return Format:** 3-tuple `(status, output_message, errors)`.
- Status: `"SUCCESS"`, `"FAILURE"`, or `"WARNING"`.
- Output message: user-facing.
- Errors: error details (usually empty string).

**Alternative Return:** Dictionary format
```python
return {
    "status": "SUCCESS",
    "output_message": "Resource created",
    "outputs": {"resource_id": "xyz"}  # Available to subsequent steps via {{ outputs.step_name.key }}
}
```

**Name the resource after what it provisions.** When a build plugin takes the provisioned object's name as an action input (e.g. `storage_account_name`, `bucket_name`, `vm_name`), set that value as the CloudBolt resource's own `name` before returning — not just as a custom field:

```python
resource = job.resource_set.first()
resource.name = storage_account_name
resource.set_value_for_custom_field("azure_storage_account_name", storage_account_name)  # still store it for discovery/teardown
resource.save()
```

Without this, the resource keeps the generic blueprint-derived default and the resource list no longer maps 1:1 to the real cloud objects. Store the name in a custom field **as well** — the custom field is what discovery/teardown look up; the `name` is for the human-facing list.

### Build Plugin Template

```python
"""
CloudBolt build plugin for provisioning <Service Name>.

This plugin:
- Describes what it does
- Lists key features
- Notes any special requirements
"""

import boto3  # or appropriate SDK
from botocore.exceptions import ClientError

from accounts.models import Group
from common.methods import set_progress
from infrastructure.models import CustomField, Environment
from utilities.logger import ThreadLogger

logger = ThreadLogger(__name__)


def _ensure_custom_fields():
    """
    Create custom fields needed by this blueprint.
    Uses get_or_create so this is idempotent.
    """
    CustomField.objects.get_or_create(
        name="aws_s3_bucket_name",
        defaults=dict(
            label="AWS S3 Bucket Name",
            description="Name of the AWS S3 bucket backing this resource.",
            type="STR",
        ),
    )
    CustomField.objects.get_or_create(
        name="aws_s3_bucket_region",
        defaults=dict(
            label="AWS S3 Bucket Region",
            description="AWS region where the S3 bucket is created.",
            type="STR",
        ),
    )
    CustomField.objects.get_or_create(
        name="aws_s3_bucket_rh_id",
        defaults=dict(
            label="AWS S3 Bucket Resource Handler ID",
            description="ID of the AWS resource handler used for this bucket.",
            type="INT",
        ),
    )


def _resolve_group(group):
    """The group kwarg arrives as a Group or as its name depending on caller."""
    if group is None or isinstance(group, Group):
        return group
    return Group.objects.filter(name=str(group)).first()


def generate_options_for_env_id(field, **kwargs):
    """
    RBAC-aware Environment selector for this blueprint.

    CRITICAL PATTERN: Always expose env_id (not resource_handler) to end users.
    ResourceHandler access MUST be gated through Environments to honor RBAC.

    - Entitlement comes from group.get_available_environments(): environments
      explicitly entitled to the requesting Group (and its ancestors) PLUS all
      unconstrained environments (no groups assigned). Never group__in alone.
    - Further restricts to Environments backed by an AWS handler.
    """
    group = _resolve_group(kwargs.get("group"))
    if not group:
        # Resolved convention: return [] (not None) when group is missing.
        return []

    available_ids = [env.id for env in group.get_available_environments()]
    envs = Environment.objects.filter(
        id__in=available_ids,
        resource_handler__awshandler__isnull=False,
    ).order_by("name")
    if not envs.exists():
        return [("", "------ No AWS environments available ------")]

    return [(env.id, env.name) for env in envs]


def generate_options_for_region(field, control_value=None, **kwargs):
    """
    Generate region options for the environment's AWS resource handler.

    control_value is the selected env_id.
    """
    if not control_value:
        return [("", "------ Select an environment first ------")]

    try:
        env = Environment.objects.get(id=control_value)
    except (Environment.DoesNotExist, ValueError):
        return [("", "------ Invalid environment ------")]

    rh = getattr(env, "resource_handler", None)
    if not rh or not getattr(rh, "awshandler", None):
        return [("", "------ Environment has no AWS handler ------")]

    aws_rh = rh.cast()
    try:
        client = aws_rh.get_boto3_client("us-east-1", "ec2")
        response = client.describe_regions()
    except Exception as exc:
        logger.warning("Failed to list regions for handler %s: %s", aws_rh, exc)
        return [("", "------ Could not load regions ------")]

    options = [(r["RegionName"], r["RegionName"]) for r in response.get("Regions", [])]
    options.sort(key=lambda x: x[0])
    options.insert(0, ("", "------ Select a region (optional) ------"))
    return options


def run(job, **kwargs):
    """
    Build entry point.

    Expected Action Inputs (auto-discovered from {{ }} templates):
    - env_id (INT, required): Environment ID
    - bucket_name (STR, required)
    - region (STR, optional)
    - enable_versioning (BOOL, optional)
    """
    set_progress("Starting AWS S3 bucket provisioning.")
    logger.info("Starting S3 bucket build plugin for job %s", job.id)

    _ensure_custom_fields()

    # Template-driven inputs (CloudBolt creates action inputs for these)
    env_id_str = "{{ env_id }}".strip()
    bucket_name = "{{ bucket_name }}".strip()
    region_input = "{{ region }}".strip()
    enable_versioning_str = "{{ enable_versioning }}".strip().lower()
    enable_versioning = enable_versioning_str == "true"

    if not env_id_str:
        msg = "Environment is required; please select an Environment."
        logger.error(msg)
        return "FAILURE", msg, ""

    try:
        env_id = int(env_id_str)
    except ValueError:
        msg = f"Invalid env_id value '{env_id_str}'."
        logger.error(msg)
        return "FAILURE", msg, ""

    if not bucket_name:
        msg = "S3 bucket name is required."
        logger.error(msg)
        return "FAILURE", msg, ""

    try:
        env = Environment.objects.get(id=env_id)
    except Environment.DoesNotExist:
        msg = f"Environment with id={env_id} not found."
        logger.error(msg)
        return "FAILURE", msg, ""

    # CRITICAL PATTERN: Convert Environment to ResourceHandler
    # This ensures RBAC is honored - user selected an env they have access to
    rh = env.resource_handler.cast()  # Cast to specific handler type (AWSHandler)
    region = region_input or getattr(env, "aws_region", None) or "us-east-1"

    set_progress(f"Using AWS handler '{rh}' in region '{region}'.")

    # Create boto3 client via handler (AWS pattern)
    client = rh.get_boto3_client(region, "s3")

    set_progress(f"Creating S3 bucket '{bucket_name}' in region '{region}'.")

    create_kwargs = {"Bucket": bucket_name}
    if region != "us-east-1":
        create_kwargs["CreateBucketConfiguration"] = {"LocationConstraint": region}

    try:
        client.create_bucket(**create_kwargs)
    except ClientError as exc:
        error_code = exc.response.get("Error", {}).get("Code")
        if error_code in {"BucketAlreadyOwnedByYou", "BucketAlreadyExists"}:
            msg = f"S3 bucket '{bucket_name}' already exists."
            logger.warning(msg)
            set_progress(msg)
        else:
            msg = f"Error creating S3 bucket '{bucket_name}': {exc}"
            logger.exception(msg)
            return "FAILURE", msg, ""
    else:
        set_progress(f"S3 bucket '{bucket_name}' created successfully.")

    if enable_versioning:
        set_progress(f"Enabling versioning on bucket '{bucket_name}'.")
        client.put_bucket_versioning(
            Bucket=bucket_name,
            VersioningConfiguration={"Status": "Enabled"},
        )

    # Persist metadata on the resource for discovery/teardown
    resource = job.resource_set.first()
    if resource:
        # Name the CloudBolt resource after the thing it represents.
        # When a build plugin takes the provisioned object's name as an input,
        # set it as the resource name too so the resource list reflects reality
        # instead of the generic blueprint-derived default.
        resource.name = bucket_name
        resource.set_value_for_custom_field("aws_s3_bucket_name", bucket_name)
        resource.set_value_for_custom_field("aws_s3_bucket_region", region)
        resource.set_value_for_custom_field("aws_s3_bucket_rh_id", rh.id)
        resource.save()
        set_progress("Stored S3 bucket metadata on the resource.")

    msg = f"AWS S3 bucket '{bucket_name}' is ready."
    logger.info(msg)
    return "SUCCESS", msg, ""
```

## 2. Discovery Plugins

**Purpose:** Inventory existing resources from cloud providers and sync them into CloudBolt.

**Location:** `plugins/OHK-<id>/OHK-<id>_script.py`. Wired into a blueprint via `blueprints/BP-<id>/BP-<id>_metadata.json.discovery_plugin.dependencies.hook = "plugins/OHK-<id>"`.

**Entry Point:** `discover_resources(**kwargs)`. CloudBolt calls it as `discover_resources(blueprint=<ServiceBlueprint>)` (`servicecatalog/models.py`, `_get_resource_dicts`), so a plugin can read the blueprint's pinned parameters (`blueprint.custom_field_options`), its deployment items and its existing `blueprint.resource_set`. Raise to fail the sync with no changes. Returning a list commits every dictionary in it and, when the blueprint's `auto_historical_resources` is on, marks every active resource it leaves out Historical, so an empty list retires them all.

**Retire only on proof.** Keep `auto_historical_resources` false on every blueprint, so a dropped connection to an endpoint never retires anything, and let the plugin retire resources itself. A dictionary holding the identifier and `"lifecycle": "HISTORICAL"` retires exactly that resource, because `lifecycle` is a key the sync sets; a matched Historical resource returned without `lifecycle` goes back to Active. Retire a tracked Active resource only when the listing that should contain it succeeded, it is missing from that listing, and a direct describe or GET of it returns the vendor's not-found error, cited at the call site. A child goes with a parent proven gone. Any other error proves nothing, so return the identifier alone. Never retire a resource that is not Active or has a job still running on it. Never return an object the vendor reports as being deleted as if it were found (a Kubernetes namespace in phase `Terminating`): its teardown may have timed out and already made the resource Historical, and returning it, even by identifier alone, sets it back to Active. Sub-resources carry the parent's blueprint and appear in its `resource_set`, so give them a value under the same identifier parameter. Worked examples: `plugins/OHK-e9qppbei` (EKS clusters, and node groups under `arn`) and `plugins/OHK-ow9x0amc` (EKS namespaces).

**Return Format:** List of dictionaries, each representing a resource.

**Return dictionaries; the sync does the rest.** `ServiceBlueprint.sync_resources` (`servicecatalog/models.py`) matches each dictionary to one of the blueprint's resources by `RESOURCE_IDENTIFIER`, creates the resource when none matches (`_create_discovered_resource`), creates a parameter for any key that is not one yet (`_create_new_cf`), sets every key on the resource, and sets a matched Historical resource back to Active. Never create `Resource` or `CustomField` objects, or set resource attributes, in a discovery plugin: the sync still marks any resource missing from the returned list Historical, however the plugin touched it. An object the sync cannot create, such as a container orchestrator, may be created idempotently in the plugin and its ID returned as a key (`plugins/OHK-e9qppbei`).

**Required Module-Level Variable:** `RESOURCE_IDENTIFIER`, a parameter name or a list of names holding the cloud-native unique ID. It is matched against the blueprint's own resources only (set `GLOBAL_RESOURCE_MATCHING = True` to match any resource), and a dictionary missing it is skipped. The Sync Resources job refuses to run a discovery plugin without it ("No resource identifier(s) specified").

### Discovery Plugin Template

```python
"""
CloudBolt discovery plugin for AWS S3 buckets.

This plugin discovers S3 buckets across all configured AWS resource handlers
and returns data suitable for creating/updating CloudBolt Resources.
"""

from typing import Any
import boto3
from botocore.exceptions import ClientError

from utilities.logger import ThreadLogger

logger = ThreadLogger(__name__)

# CloudBolt uses this to know which custom field uniquely identifies the resource
RESOURCE_IDENTIFIER = "aws_s3_bucket_name"


def _get_all_aws_handlers():
    """
    Return all AWS resource handlers known to CloudBolt.

    We import lazily to avoid issues if AWS is not configured.
    """
    from resourcehandlers.aws.models import AWSHandler

    return AWSHandler.objects.all()


def _get_s3_client(handler) -> Any:
    """
    Obtain an S3 client from an AWS handler.
    """
    if hasattr(handler, "get_boto3_client"):
        return handler.get_boto3_client("us-east-1", "s3")

    session = boto3.Session(
        aws_access_key_id=getattr(handler, "serviceaccount", None),
        aws_secret_access_key=getattr(handler, "servicepasswd", None),
        region_name="us-east-1",
    )
    return session.client("s3")


def _unchanged(blueprint, handler):
    """
    The identifier alone for each of the blueprint's active buckets on a
    handler that could not be listed. The sync matches them and changes
    nothing, instead of marking them Historical.
    """
    if blueprint is None:
        return []
    found = []
    for resource in blueprint.resource_set.filter(lifecycle="ACTIVE"):
        values = resource.get_cf_values_as_dict()
        if values.get("aws_s3_bucket_rh_id") == handler.id and values.get(RESOURCE_IDENTIFIER):
            found.append({RESOURCE_IDENTIFIER: values[RESOURCE_IDENTIFIER]})
    return found


def discover_resources(**kwargs):
    """
    Discover existing S3 buckets across all AWS handlers. CloudBolt's sync
    creates, updates or reactivates the resources from the returned list.

    Returns:
        list[dict]: Each dict describes a potential CloudBolt Resource and MUST include:
          - "name": Display name for the resource
          - "aws_s3_bucket_name": Unique identifier (RESOURCE_IDENTIFIER)
          - "aws_s3_bucket_rh_id": ID of the AWS Resource Handler for the bucket
          - All other keys should be namespaced custom fields
    """
    blueprint = kwargs.get("blueprint")
    discovered = []

    for handler in _get_all_aws_handlers():
        try:
            client = _get_s3_client(handler)
        except Exception as exc:
            logger.info("Skipping AWS handler %s due to client error: %s", handler, exc)
            discovered.extend(_unchanged(blueprint, handler))
            continue

        logger.info("Discovering S3 buckets for AWS handler %s", handler)
        try:
            resp = client.list_buckets()
        except ClientError as exc:
            logger.info("Skipping AWS handler %s, buckets could not be listed: %s", handler, exc)
            discovered.extend(_unchanged(blueprint, handler))
            continue

        for bucket in resp.get("Buckets", []):
            name = bucket.get("Name")
            if not name:
                continue

            # Optionally get region (non-fatal if it fails)
            region = None
            try:
                loc = client.get_bucket_location(Bucket=name)
                region = loc.get("LocationConstraint") or "us-east-1"
            except ClientError:
                region = "us-east-1"

            discovered.append({
                "name": name,
                "aws_s3_bucket_name": name,  # RESOURCE_IDENTIFIER
                "aws_s3_bucket_region": region,
                "aws_s3_bucket_rh_id": handler.id,
            })

    return discovered
```

### Discovery Best Practices

1. **Global Discovery:** Loop through ALL resource handlers, not just one.
2. **`name`:** Include a `name` key; without one the sync names a new resource after its first identifier value.
3. **Namespace Fields:** All keys except `name` should be namespaced (e.g., `aws_s3_bucket_*`).
4. **Cloud IDs:** Use cloud-native unique IDs (ARN, Azure Resource ID) as `RESOURCE_IDENTIFIER`.
5. **Hydration:** If `list()` returns "thin" objects, call `get()` for each to fetch full properties.
6. **Auto-Creation:** Discovery auto-creates custom fields from returned dictionaries.
7. **`RESOURCE_IDENTIFIER`:** Must match a custom field name that contains the unique cloud ID.
8. **Existing resources:** a dictionary whose identifier matches a resource of the blueprint updates it; every key is set as an attribute (`name`, `group` (a `Group`), `owner`, `lifecycle` and custom fields), so omit `name` / `group` for resources you do not want renamed or regrouped. Values must be `str`, `int`, `float`, `Decimal`, `datetime`, `date`, `bool` or `list` (`VALID_RESOURCE_DICT_VALUE_TYPES`); a `dict` is skipped. A new resource goes to the group named exactly `Unassigned` unless the dictionary has a `group`. Return the value types the build plugin stores: a `list` turns the parameter into a multi-value one (`allow_multiple`), so return a list as text when other content reads it as a string.
9. **Historical marking:** with the blueprint's `auto_historical_resources` on, every ACTIVE resource of the blueprint that no returned dictionary matches is marked Historical, including deployments still provisioning. An empty list, or one missing a handler that failed, therefore retires real resources. Prefer leaving it off and returning `{"<identifier>": ..., "lifecycle": "HISTORICAL"}` for a resource whose cloud object is confirmed gone (e.g. a 404).
10. **A handler that fails:** log it and return the identifier alone for each of that handler's active resources (`_unchanged` above), which the sync matches without changing anything, or raise to fail the whole sync. Never just `continue` past it.

## 3. Teardown Plugins

**Purpose:** Delete/deprovision resources from cloud providers.

**Location:** `plugins/OHK-<id>/OHK-<id>_script.py`. Wired into a blueprint via `blueprints/BP-<id>/BP-<id>_metadata.json.teardown_items[].dependencies.hook = "plugins/OHK-<id>"`.

**Entry Point:** `run(job, **kwargs)`.

**Critical Requirement:** MUST be idempotent — return `WARNING` (not `FAILURE`) if already deleted.

### Teardown Plugin Template

```python
"""
CloudBolt teardown plugin for deleting an AWS S3 bucket.

This plugin:
- Looks up the bucket name and AWS handler from Resource custom fields.
- Attempts to delete the S3 bucket.
- Returns WARNING (not FAILURE) if the bucket is already gone or not empty.
"""

import boto3
from botocore.exceptions import ClientError

from common.methods import set_progress
from utilities.logger import ThreadLogger

logger = ThreadLogger(__name__)


def _get_resource(job):
    resource = job.resource_set.first()
    if resource is None:
        raise RuntimeError("No resource associated with this job.")
    return resource


def _get_bucket_metadata(resource):
    name = resource.get_value_for_custom_field("aws_s3_bucket_name")
    region = resource.get_value_for_custom_field("aws_s3_bucket_region") or "us-east-1"
    rh_id = resource.get_value_for_custom_field("aws_s3_bucket_rh_id")
    return name, region, rh_id


def _get_s3_client(handler, region: str):
    if hasattr(handler, "get_boto3_client"):
        return handler.get_boto3_client(region, "s3")

    session = boto3.Session(
        aws_access_key_id=getattr(handler, "serviceaccount", None),
        aws_secret_access_key=getattr(handler, "servicepasswd", None),
        region_name=region,
    )
    return session.client("s3")


def run(job, **kwargs):
    """
    Teardown entry point.
    """
    set_progress("Starting teardown of AWS S3 bucket.")
    logger.info("Starting S3 bucket teardown plugin for job %s", job.id)

    try:
        resource = _get_resource(job)
    except Exception as exc:
        msg = f"Unable to locate resource for job: {exc}"
        logger.exception(msg)
        return "WARNING", msg, ""

    bucket_name, region, rh_id = _get_bucket_metadata(resource)

    if not bucket_name:
        msg = "Resource is missing 'aws_s3_bucket_name'; assuming bucket is already deleted."
        logger.warning(msg)
        set_progress(msg)
        return "WARNING", msg, ""

    if not rh_id:
        msg = "Resource is missing 'aws_s3_bucket_rh_id'; cannot rehydrate AWS handler. Assuming bucket already deleted."
        logger.warning(msg)
        set_progress(msg)
        return "WARNING", msg, ""

    set_progress(f"Preparing to delete S3 bucket '{bucket_name}' in region '{region}'.")

    try:
        from resourcehandlers.aws.models import AWSHandler
        handler = AWSHandler.objects.get(id=rh_id)
    except Exception as exc:
        msg = f"Failed to load AWS handler (id={rh_id}): {exc}"
        logger.warning(msg)
        return "WARNING", msg, ""

    try:
        client = _get_s3_client(handler, region)
    except Exception as exc:
        msg = f"Failed to create S3 client for handler {handler}: {exc}"
        logger.exception(msg)
        return "WARNING", msg, ""

    try:
        client.delete_bucket(Bucket=bucket_name)
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code")
        if code in {"NoSuchBucket", "404"}:
            msg = f"S3 bucket '{bucket_name}' not found; assuming already deleted."
            logger.warning(msg)
            set_progress(msg)
            return "WARNING", msg, ""
        if code == "BucketNotEmpty":
            msg = f"S3 bucket '{bucket_name}' is not empty; manual clean-up required."
            logger.warning(msg)
            set_progress(msg)
            return "WARNING", msg, ""

        msg = f"Error deleting S3 bucket '{bucket_name}': {exc}"
        logger.exception(msg)
        return "FAILURE", msg, ""

    msg = f"S3 bucket '{bucket_name}' deleted successfully."
    logger.info(msg)
    set_progress(msg)
    return "SUCCESS", msg, ""
```

## 4. Day 2 Resource Actions

**Purpose:** Manage resources post-provisioning (scale, update, configure, etc.).

**Location:** Plugin script at `plugins/OHK-<id>/OHK-<id>_script.py`; the action itself at `resource_actions/RSA-<id>/RSA-<id>_metadata.json` with `dependencies.hook = "plugins/OHK-<id>"`. The RSA is wired into a blueprint via the blueprint's `management_actions[].dependencies.resource_action = "resource_actions/RSA-<id>"`, or it can be standalone (no blueprint reference).

**Entry Point:** `run(job, resource, **kwargs)` — note the `resource` parameter.

**Bulk runs.** CloudBolt builds a hook job's kwargs from `HookParameters.as_dict()` (`jobs/models.py`): `resources` and `servers` are always passed (querysets, possibly empty) and the singular `resource` / `server` only when exactly one target was selected. A bulk run from the resource or server list (and an API or MCP call naming several targets) arrives as **one job** carrying every target, so an action marked "Allow Bulk Operation" (`list_view_visible`) must declare `run(job, resource=None, resources=None, server=None, servers=None, **kwargs)`, iterate the plural kwargs, continue past a failure on one target, and return the worst status with a per-target summary. Worked example: `plugins/OHK-4y8f1vff` (Deploy Latest Version).

### Day 2 Action Template

```python
"""
A CloudBolt resource action to resize an Azure VM.
"""

def run(job, resource, logger=None, **kwargs):
    """
    Resize the VM.

    Note: resource parameter is provided directly.
    """
    new_size = "{{ new_size }}"
    if new_size is None:
        return "FAILURE", "", "ERROR, did not receive a new size"

    server = kwargs.get("server", None)
    if server is None:
        return (
            "FAILURE",
            "",
            "This plugin only runs against a Server, no Server object given",
        )

    rh = server.resource_handler.cast()
    rh.resize_server(server, new_size)
    server.refresh_info()
    server.refresh_from_db()

    updated_size = server.azurearmserverinfo.node_size
    if updated_size != new_size:
        return (
            "FAILURE",
            "",
            f"After resize, server size is {updated_size}, though we requested {new_size}",
        )

    # Update value of Node Size parameter on the server in CB Database
    server.set_value_for_custom_field("node_size", new_size)

    return (
        "SUCCESS",
        f"VM size updated to {updated_size}",
        "",
    )


def generate_options_for_new_size(**kwargs):
    """
    Get available VM sizes from the server's environment.
    """
    server = kwargs.get("server", None)
    if server:
        env = server.environment
        cfvs = env.get_cfvs_for_custom_field("node_size")
        return [cfv.value for cfv in cfvs]
    return None
```

## 5. XUI (eXtended User Interface) Extensions

**Purpose:** Custom Django-based UI extensions for CloudBolt.

**Location:** `extensions/XUI-<id>/` containing `XUI-<id>_metadata.json` and a nested Django package directory named by metadata `name`. On sync, CloudBolt unpacks the package into `proserv/xui/<name>/` on the running server. The metadata `package_contents` array lists every file in the package; default exported extensions are `.py`, `.html`, `.png`, `.svg`, `.jpg`, `.js`, `.css`, `.json`, `.yaml`, `.yml`, `.rst`, `.md`, `.xml`.

### XUI Package Directory Structure

The package directory inside `extensions/XUI-<id>/<name>/` mirrors the Django app shape CloudBolt installs:

```
extensions/XUI-<id>/
├── XUI-<id>_metadata.json
├── <name>.png                              # optional icon (matches metadata.icon)
└── <name>/                                 # package_contents lists every file below
    ├── __init__.py
    ├── views.py
    ├── urls.py
    ├── forms.py                            # optional
    ├── templates/
    │   └── <name>/
    │       └── *.html
    ├── static/
    │   └── <name>/
    │       ├── css/
    │       ├── js/
    │       └── images/
    └── README.md
```

### XUI URLs Pattern

CloudBolt registers an XUI's URLs at install time; you do not edit a global `xui/urls.py`. The extension's own `urls.py` exports `xui_urlpatterns`:

```python
from django.conf.urls import url
from . import views

xui_urlpatterns = [
    url(
        r"^my-extension/(?P<server_id>\d+)/data-json/$",
        views.data_json,
        name="my_extension_data_json",
    ),
    url(
        r"^my-extension/(?P<server_id>\d+)/action/$",
        views.perform_action,
        name="my_extension_action",
    ),
]
```

### XUI Views Pattern

```python
import time
from django.shortcuts import render, get_object_or_404
from django.contrib import messages
from django.urls import reverse
from django.http import HttpResponseRedirect
from django.utils.html import format_html
from django.utils.translation import ugettext as _

from extensions.views import tab_extension, TabExtensionDelegate
from infrastructure.models import Server
from utilities.decorators import json_view, dialog_view
from utilities.logger import ThreadLogger
from utilities.templatetags import helper_tags

logger = ThreadLogger(__name__)


class TabDelegate(TabExtensionDelegate):
    """Controls when the tab should be displayed."""
    def should_display(self):
        # Add logic to determine if tab should show
        # Example: only show for AWS servers
        return self.instance.resource_handler.resource_technology.slug == "aws"


@tab_extension(
    model=Server,
    title="My Tab",
    delegate=TabDelegate,
    description="Custom tab for servers"
)
def server_tab_my_extension(request, obj_id):
    """Renders the main tab view."""
    server = get_object_or_404(Server, pk=obj_id)

    return render(request, 'my_extension/templates/server_tab.html', dict(
        server=server,
    ))


@json_view
def data_json(request, server_id):
    """Returns JSON data for DataTables or AJAX requests."""
    server = get_object_or_404(Server, pk=server_id)

    # Get data
    data = get_my_data(server)

    # DataTables pagination
    start = int(request.GET.get('iDisplayStart', 0))
    length = int(request.GET.get('iDisplayLength', 10))
    search = request.GET.get('sSearch', '')

    # Filter and paginate
    filtered_data = [row for row in data if search.lower() in str(row).lower()]
    paged_data = filtered_data[start:start + length]

    return {
        "sEcho": int(request.GET.get("sEcho", 1)),
        "iTotalRecords": len(data),
        "iTotalDisplayRecords": len(filtered_data),
        "aaData": paged_data,
    }


@dialog_view
def perform_action(request, server_id):
    """Renders a dialog form for user actions."""
    server = get_object_or_404(Server, pk=server_id)
    action_url = reverse("my_extension_action", args=[server_id])

    if request.method == "POST":
        form = MyActionForm(request.POST)
        if form.is_valid():
            # Process the form
            result = form.save()

            # Create a job
            hook = get_my_hook()
            job = hook.run_as_job(server=server, **result)[0]

            msg = format_html(
                _("Job {job_name} has been created.").format(
                    job_name=helper_tags.render_simple_link(job)
                )
            )
            messages.info(request, msg)
            return HttpResponseRedirect(request.META["HTTP_REFERER"])
    else:
        form = MyActionForm()

    return {
        "title": "Perform Action",
        "form": form,
        "use_ajax": True,
        "action_url": action_url,
        "submit": "Execute",
    }
```

### Replacing a built-in tab, and tab order

Verified against `ExtensionManager.merge_tabs` in the CloudBolt source (CMP-3592, 2026.1.73 and later). Working example: `extensions/XUI-8a1jocmr`.

- `tab_extension(replaces="<slug>")` puts the tab in a built-in tab's slot when the delegate's `should_display()` is true; when it is false the built-in tab stays, unless `hide_ootb_tab=True`. Resource detail slugs, in order: `overview`, `servers`, `sub-resources`, `parameters`, `jobs`, `history`, `output`, `power-schedule`, `kubernetes`. A slug the page does not have (Servers on a resource without servers) appends the tab instead. Older appliances reject the argument, so pass it only when `"replaces" in inspect.signature(tab_extension).parameters`.
- **One slug, one visible tab.** The last extension tab processed that names a slug decides that slot even when it is hidden, which drops another tab's visible replacement and keeps the built-in tab. Tabs that share a slug across resource types (the cluster and namespace tabs of the EKS, AKS, GKE and OpenShift extensions all name `overview`) pass a `str` subclass that is false while their own tab is hidden (`_BuiltInTab` in the example).
- **There is no order setting.** A tab is placed only by `replaces`; every other extension tab follows the built-in ones, by extension folder (`os.listdir`) and then by view function name (`dir(module)`, alphabetical).
- **Carry over what the built-in tab showed.** A tab that replaces Overview shows the resource's owner, group, install date, status and parent resource itself (`_facts.html` in the example), with CloudBolt's `link_or_label` and `how_long_ago` filters.

## 6. Inbound Webhook Plugins

**Purpose:** Synchronous HTTP endpoints (`webhooks/IWH-*` → `dependencies.hook` → `plugins/OHK-*`). Typical use in this repo: serving dropdown options to SurveyJS custom forms via `choicesByUrl`, for fields inside a Dynamic Panel that are not plugin inputs (so `generate_options_for_*` cannot serve them). Runtime contract and auth: [metadata-schemas.md §9](metadata-schemas.md#runtime-contract-verified-against-cloudbolt-source). Working example: `plugins/OHK-fx500o2r` (Form Options) with `shared_modules/SHM-r0oq14r7` (`env_options`).

```python
from utilities.logger import ThreadLogger
from shared_modules.env_options import (
    entitled_environment, options_for, profile_may_act_for_group, resolve_group,
)

logger = ThreadLogger(__name__)


def _fail(status, message):
    # Non-200: return BOTH keys; anything else in the dict is dropped.
    return {"iwh_status_code": status, "iwh_embedded_response": {"options": [], "error": message}}


def inbound_web_hook_get(*args, parameters=None, profile=None, **kwargs):
    """GET: `parameters` is request.GET (strings). `profile` is the caller's
    UserProfile, or None for token-mode/anonymous calls. No request object."""
    if profile is None:
        return _fail(403, "Authentication required.")
    group = resolve_group(parameters.get("group"))          # href, global ID or name
    if group is None or not profile_may_act_for_group(profile, group):
        return _fail(403, "Not a member of that group.")
    if not parameters.get("env_id"):
        # SurveyJS fires every choicesByUrl on load, before controllers have
        # values: return an empty list. (An empty-value "hint" option renders
        # as "[object Object]" in the dropdown, so don't.)
        return {"options": []}
    env = entitled_environment(group, parameters.get("env_id"), profile=profile)
    if env is None:
        return _fail(403, "Group is not entitled to that environment.")
    try:
        return {"options": options_for(parameters.get("source"), env)}
    except Exception as exc:  # noqa: BLE001 -- an uncaught exception is a 500 whose text reaches the browser
        logger.exception("webhook failed")
        return _fail(400, str(exc))
```

Rules:
- The IWH endpoint does **no RBAC** — any authenticated user (normal mode) or anyone with the token (token mode) can call it. Enforce membership and entitlement yourself, as above.
- Query-string names `filter` and `last` are reserved; do not use them. Values arrive as strings.
- Return a plain dict for 200; the `iwh_status_code` / `iwh_embedded_response` pair for anything else.
- `action_inputs` on the IWH or its plugin have no runtime effect. Read every input from `parameters`.
- Prefer `authentication_method: "normal"` for browser-called hooks. Token mode has no user, and a missing `token` in metadata imports as an empty token that an empty `?token=` satisfies.
- The form side: `choicesByUrl: {"url": "/api/v3/cmp/inboundWebHooks/<uri_path>/run/?source=…&group={group}&env_id={plugin-bdi-<id>.env_id}", "path": "options", "valueName": "value", "titleName": "title", "allowEmptyResponse": true}`. `{group}` is the relative href the standard group dropdown submits (`/api/v3/cmp/groups/GRP-…/`).
- To read a blueprint's pinned values server-side instead of accepting them from the query string: `env_options.blueprint_pinned_inputs(blueprint, names)` returns `{name: value}` for each named blueprint parameter that has exactly one option on the blueprint (`blueprint.custom_field_options`). Resolve the blueprint from a `blueprint=BP-…` query parameter (or the `blueprint` of a `service_item=BDI-…`).

## Parameter Handling Patterns

### Custom forms and pinned defaults

**Observed on a live instance (2026-09): when a custom form is attached, a deployment item's `parameter_defaults` are not applied to the plugin's inputs.** Every pinned coordinate must therefore also appear in the form as a hidden text question with a `defaultValue`, e.g. `{"type": "text", "name": "plugin-bdi-<id>.tfc_project", "visible": false, "defaultValue": "...", "isRequired": true}` (see `forms/FRM-t3v8zpb7`, `forms/FRM-84n18crj`). A BDI `parameter_defaults` copy is optional once the form carries the values (`BP-b0qm83lh` omits it); if you keep one, keep the two copies identical. Server-side code that needs a pinned value (e.g. an inbound webhook) should read it from the blueprint rather than accept it from the query string.

**Preferred for a blueprint that creates a Resource: pin per-blueprint values as blueprint parameters** (`parameters[]` with `destination: "Resource"` and exactly one `options[]` value; see `blueprints/BP-00meiwwz`). CloudBolt treats a single-option parameter as *provided*: it is hidden on every order form, custom ones included, and `jobengine/jobmodules/deploy_blueprint_job.py` copies it onto the deployed resource before any build item starts, so the build plugin reads it with `resource.get_value_for_custom_field(name)` and the form carries nothing. Blueprint parameters never render into a plugin's `{{ }}` inputs (`RunHookServiceItemMixIn.create_hook_context` reads only the hook's own `HookInput`s), so this works only for values read off the resource. Server-side code with a blueprint but no resource (discovery, generated options, webhooks) reads them with `env_options.blueprint_pinned_inputs(blueprint, names)`. A `gen_options_hooks` action on such a parameter receives `blueprint=` in the admin's *Add option* dialog (`AddParameterValueForm` → `form_field_for_cf(constrained=False, blueprint=…)`, no `group`), so it can offer live choices there and return `None` at order time; CloudBolt intersects generated options with the pinned one anyway. A sync re-imports `parameters[].options` from the metadata, so a value pinned in the UI must be exported or copied into the metadata to survive the next sync. Only a **required** parameter with one option is provided: for an optional one `get_provided_cfvs` inserts an empty choice first, and a parameter with several options is never provided, so neither reaches the resource on a custom-form order (the custom form submits no blueprint-level parameters). Read such a parameter's pinned options from `blueprint.custom_field_options.filter(field__name=…)` instead, as `plugins/OHK-cwqouaqn` does for its optional multi-value `ansible_job_template_maps`.

**Server tiers on a custom form** (read from `customforms/api/v3/services.py`, 2026-10; untested live): copy what *Generate Default Form* emits (`_build_server_elements`), a dropdown `server-bdi-<id>.environment` with `choicesByUrl` `/api/v3/cmp/blueprints/{blueprint_id}/tierItems/BDI-<id>/enabledEnvironments?group={group}&fields=name,id` (`path: environments`, `valueName: id`, `titleName: name`) plus an empty panel `server-bdi-<id>.environment_panel` that CloudBolt fills with the chosen environment's parameters. `build_blueprint_deployment` passes every `server-bdi-<id>.<name>` key straight through as a server parameter (`environment`, `osBuild` and `applications` are resolved to objects). A table of rows for a later plugin item, such as a list of data disks, is a `matrixdynamic` named `plugin-bdi-<id>.<input>` on a TXT input, parsed with `ast.literal_eval` (see `forms/FRM-jqnr84d0`, `plugins/OHK-1m6n3gq9`).

**Reshaping an environment parameter on a custom form** (read from `templates/customforms/survey_*_initialization*.js` and `customforms/api/v3/services.py`, 2026-10; checked on an appliance's order page). Order forms load SurveyJS 1.12.22. Each time the environment changes, `getEnvironmentPanel` clears and removes every element of `server-bdi-<id>.environment_panel` and refills it with `panel.fromJSON` from `/customForms/<id>/surveyPanel/`. Each parameter becomes a question named `server-bdi-<id>.<name>` (TXT → `comment`, a parameter with options → `dropdown`), and a tier without a pinned OS build gets a `server-bdi-<id>.osBuild` dropdown whose values are numeric OS build ids. Form function code is inlined with `mark_safe`, so a function can reshape the panel: `forms/FRM-58d5rxg8` boots `form_functions/FJS-1h4v6wx2` from a hidden question's `defaultValueExpression`, which hides the TXT `disk_map` question, inserts a `matrixdynamic` after it, and writes the rows back to it as JSON. Build an inserted question in full (`Survey.Serializer.createClass`, `fromJSON`) before `panel.addElement`, and change it afterwards only through reactive properties such as a column's `visible`, `title` and `isRequired`: the order page does not redraw a matrix whose column list is replaced with `fromJSON` once it is shown, though a headless SurveyJS test passes. Name an inserted question without the `server-bdi-<id>.` prefix, because the submit sends every key with that prefix as a tier parameter and rejects one the environment does not have. `/api/v3/cmp/osBuilds/` needs API admin rights, so a form function cannot read an OS build's family for end users.

Two ways a custom form fills a dropdown:
- **A declared plugin input** → `/api/v3/cmp/customForms/{custom_form_id}/parameterOptions/plugin-bdi-<id>.<input>/?group={group}&blueprint={blueprint_id}&service_item=BDI-<id>[&inputs={"env_id": "{plugin-bdi-<id>.env_id}"}]`, which runs the plugin's `generate_options_for_<input>`. `inputs` is parsed into `control_value_dict`; `control_value` is set only when exactly one controller exists, and only REGENOPTIONS dependencies count.
- **A field inside a Dynamic Panel** (not a plugin input) → an inbound webhook (section 6 above).

### Custom forms on resource and server actions

Verified against CloudBolt source (2026-09); the generic rules above still apply.

- **Question names:** `action-input.<input_name>`. Only keys with that prefix map to hook inputs (prefix stripped, matched against the cleaned input names). The whole `survey.data` also reaches the plugin JSON-encoded as the `custom_form_data` kwarg, password answers included.
- **Hidden fields:** *Generate Default Form* writes `custom_form_id`, `object_type` and `action_id` as hidden text questions with a `defaultValue`. CMP adds `object_id` (the target's numeric pk; the first selected object for a bulk run) and `object_ids` on page 1 at render time, so never declare `object_id` yourself. On submit the server reads only `object_id`/`object_ids`, `action-input.*`, `scheduledTime` and `scheduledTimezone`; the action is resolved from the form's reverse link, so never share one form between two actions.
- **Payload shape:** no type conversion. A `paneldynamic` arrives in the plugin's kwargs as a native `list[dict]`; it is a repr string only when the script reads it through template rendering.
- **No server-side validation:** the submit calls `run_action` directly, `/validate/` always answers valid, generated options are not re-evaluated, and a submitted value wins over a generator's. The plugin must validate its own input.
- **Rendering:** a full page, not the modal. `dialog_message` is not shown. When the action allows scheduling, CMP appends the scheduling questions to the last page.
- **Pre-fill:** only choice questions whose `choicesByUrl` targets `/api/v3/cmp/customForms/{custom_form_id}/parameterOptions/action-input.<input>/?object_id={object_id}` get the generator's `initialValue` applied. That endpoint calls `generate_options_for_<input>` with `resource=`, `group=resource.group`, `blueprint=resource.blueprint`, `profile` and `action` (no environment or server) and answers `{"field": ..., "initialValue": ..., "options": [...]}` with keys camelCased recursively. Text and panel questions are never pre-filled; a form function can read `/api/v3/cmp/resources/{object_id}/` instead (pk or global ID; `attributes` is `[{name, value}]`, PWD values masked).
- **Form functions:** the code is inlined at the top level of the page script and registered with `Survey.FunctionFactory.Instance.register(name, fn, isAsync)`, so it must declare a global function named exactly like the CustomFormFunction. Async functions return through SurveyJS's `this.returnResult(value)`. Import attaches functions only from the form's `dependencies.form_functions[]` (`asynchronous` honored; an existing function's name is never refreshed and attachments are never removed).
- **Worked example:** `forms/FRM-h4py5w3a` on `resource_actions/RSA-dxrh4m6j` (the shared Terraform Update action). Its variables panel starts empty; the async function `form_functions/FJS-ylyi1tc0` fetches the panel spec from the form-options webhook (`source=day2_panel&resource={object_id}`, built by `tfc_api.day2_form_panel` from the blueprint's order form and the resource's `tfc_var_*` mirrors) and installs it with `panel.fromJSON({templateElements})`. One action and one form serve every blueprint.
- **Repo shape:** the action metadata carries `has_custom_form: true` and `dependencies.custom_form: "forms/FRM-..."`; import reads only the dependency (missing means the form is detached). There is no ID rewriting for action forms: the JSON is stored verbatim and a repo refresh keeps the FRM global ID.

### Basic Template Variables
```python
# String
api_key = "{{ api_key }}"

# Integer
port = int("{{ port }}")

# Boolean
enabled = "{{ enabled }}".lower() == "true"

# List (from multi-select)
import ast
items = ast.literal_eval("""{{ items }}""")
```

**Inputs come from the source, not only the metadata** (verified against CloudBolt source, `OrchestrationHook.save` → `update_action_inputs`, 2026-10). Every save of a CloudBolt Plug-in or Remote Script re-reads its file, creates an input for each bare `{{ name }}` variable (names under `server.`, `resource.`, `job.`, `group.`, `environment.`, `blueprint.`, `blueprint_context.` and `outputs.` excepted) and **deletes every input the file does not mention**. Three consequences:
- A plug-in that reads its inputs only from `run()` kwargs loses them all after the sync. Name each one in a block that never renders: `# {% if False %}"{{ task }}" """{{ task_inputs }}"""{% endif %}` (`plugins/OHK-o4tgygjs`).
- A filter inside the variable makes a stray input: `{{ name|urlencode }}` creates an input literally named `name|urlencode`. Apply filters with block tags around a bare variable instead, for example `{% autoescape off %}{% filter urlencode:"" %}{{ name }}{% endfilter %}{% endautoescape %}` (the Remote Scripts used by `server_actions/SVA-4sin3s0q`). Autoescape must be off inside, or the value is HTML-escaped before it is encoded.
- A refresh from the repo derives the inputs from the file that was on the appliance before the sync (observed 2026-10-16): after changing which variables a file uses, sync it twice.
- The importer sets an input's `global_options` only when it creates the input (`c2_wrapper.update_or_create_hook_input`); an input that already exists, including one the token parser re-created, keeps the options it has. To change or restore options, delete the input on the appliance (the action's Action Inputs), then sync again.
- An input's validation regex is `regex_constraint` (stored on its global `CustomFieldMapping`, applied with `re.match` to STR, TXT and PWD values), not `value_pattern_string`: that is the display "Formatter pattern", a Python format string such as `{:,.2f}` that CloudBolt runs on every displayed value, and the importer overwrites it from the export's `formatter_pattern` key. Like options, `regex_constraint` is set only when the mapping has none.
- Code that creates an action (the Actions tab of `extensions/XUI-jbm5ac9e`, `action_library.create_action`) must therefore save the file first: that save creates one input per bare variable, and an input made before the file names it is deleted by it. Then set each input's type and label, its regex as the `regex_constraint` of its global constraint mapping, replace its options with `field.get_global_mapping().options.set([...])` (CloudBolt's own helper only adds options to a new input), and save the hook once more to check the options and regex survive.
- Only string inputs are backslash-escaped before a plug-in renders (`_escape_action_inputs`). A list or dict, such as a custom form's Dynamic Panel, renders as its Python repr with nothing escaped, so `"""{{ panel }}"""` can be ended by a value containing three double quotes. Read such inputs from kwargs.

### Generate Options Functions

**Basic Options**:
```python
def generate_options_for_field_name(**kwargs):
    """Return list of tuples (value, label)."""
    return [
        ("value1", "Label 1"),
        ("value2", "Label 2"),
    ]
```

**With Dependencies**:
```python
def generate_options_for_region(control_value=None, **kwargs):
    """
    control_value is the value of the controlling field.
    """
    if not control_value:
        return [("", "------ Select environment first ------")]

    env = Environment.objects.get(id=control_value)
    # ... fetch regions for this environment
    return [(r.name, r.name) for r in regions]
```

**Multiple Dependencies**:
```python
def generate_options_for_disk_size(control_value_dict=None, **kwargs):
    """
    control_value_dict contains multiple controlling fields.
    """
    if not control_value_dict:
        return []

    node_size = control_value_dict.get('node_size')
    os_build = control_value_dict.get('os_build')

    # Logic using both values
    return options
```

> Both dependency forms above require a matching `REGENOPTIONS` field dependency in the action's metadata for **each** controller — otherwise `control_value`/`control_value_dict` arrives empty and the generator never re-fires. Declare them per [metadata-schemas.md → Parameter dependencies](metadata-schemas.md#parameter-dependencies-field_dependency__set).

**Rich UI Options**:
```python
def get_options_list(field, **kwargs):
    """Advanced return format for rich UI."""
    options = [
        {
            'value': 'v1',
            'label': 'Standard',
            'description': 'Standard performance tier',
            'icon': 'fa-server'
        },
        {
            'value': 'v2',
            'label': 'Premium',
            'description': 'High performance tier',
            'icon': 'fa-bolt'
        },
    ]
    return {
        'options': options,
        'initial_value': 'v1',
        'sort': False,  # Don't sort alphabetically
        'override': True,  # Bypass standard constraints
    }
```

**Type-ahead (suggest options)**: a Generated Parameter Options plugin that defines `suggest_options` turns its parameter into a search-as-you-type field (`CustomField.get_suggest_options_action` in `infrastructure/models.py`). CloudBolt calls it from the order form (`/suggest_options_for_selectize/<field>/`), from a custom form (`customForms/<id>/suggestOptions/`), and once with the saved value when a form opens on one (`common/fields.py`). It receives **only the field and the typed text**: no environment, group, server, or other form values, so it cannot depend on another parameter. Return `(value, label)` pairs; return `[]` until the text is long enough. Define `get_options_list` returning `None` in the same plugin so validation and the API see no fixed option list. Example: `plugins/OHK-z9qrccyu` (Active Directory OUs for `domain_ou`), linked to that global parameter through its metadata `parameters` list ([metadata-schemas.md](metadata-schemas.md), plugin optional fields).

```python
def get_options_list(field, **kwargs):
    return None

def suggest_options(field, query=None, **kwargs):
    text = str(query or "").strip()
    if len(text) < 3:
        return []
    return [(value, label) for value, label in search(text)]
```

### Rate hooks on build items

A blueprint build item can have a rate hook: a "CloudBolt Plug-in" that defines `def compute_rate(group, cfvs, pcvss, static_rate=None, **kwargs)`. CloudBolt calls it on the order form each time one of that item's values changes, and on the order page.
- `cfvs` holds only that item's own inputs as `CustomFieldValue` objects, with field names carrying an `_a<id>` suffix (`instance_type_a123`); read them with `cfv.field.name` and `cfv.value`. No environment is passed; `group` is a `Group`, its name, or None.
- Return a number or a dict `{label: amount}`. The amount is the item's total in CloudBolt's global rate time unit (default month); `costs.utils.hourly_rate(Decimal(1))` converts to hourly.
- It must never raise: an exception shows as an error on the order form. Catch everything and return a smaller estimate.
- Wire it with `deployment_items[].dependencies.rate_hook` (`"plugins/OHK-..."`) and a `rate_action_name` equal to the plugin's name.
- The values show on the order form and the order page, but they are not charged to rate quotas and do not reach `Resource.misc_rate`.

Example: `plugins/OHK-6bwmr2z0` (Estimate EKS Node Group Rate).

## Custom Field Management

### Creating Custom Fields

Pick the visibility flags deliberately: on a Resource, `show_on_servers=True` is what lists a value on the Parameters tab, and `show_as_attribute=True` promotes it to the Overview attributes panel (reserve that for the few values an operator looks for first). Leave both `False` only for bookkeeping fields nobody needs to see. `get_or_create` applies them on first creation only. Shared example: `ensure_custom_field` in `shared_modules/SHM-jlguerjr` (`tfc_api`).

```python
from infrastructure.models import CustomField

# Method 1: get_or_create (idempotent)
CustomField.objects.get_or_create(
    name="aws_s3_bucket_name",
    defaults=dict(
        label="AWS S3 Bucket Name",
        description="Name of the AWS S3 bucket backing this resource.",
        type="STR",
        show_on_servers=False,
    ),
)

# Method 2: Using c2_wrapper (for hooks)
from c2_wrapper import create_custom_field

create_custom_field(
    "azure_key_vault_id",
    "Azure Key Vault ID",
    "STR",
    description="Azure Resource ID for the Key Vault",
    show_on_servers=False,
)
```

### Setting Custom Field Values

```python
# On a Resource
resource.set_value_for_custom_field("aws_s3_bucket_name", "my-bucket")

# On a Server
server.set_value_for_custom_field("node_size", "Standard_D2s_v3")
```

### Getting Custom Field Values

```python
# Get casted value (STR, INT, etc.)
bucket_name = resource.get_value_for_custom_field("aws_s3_bucket_name")

# Get CustomFieldValue object
cfv = resource.get_cfv_for_custom_field("aws_s3_bucket_name")
value = cfv.value if cfv else None
```

### Custom Field Types
- `STR`: String
- `INT`: Integer
- `DT`: DateTime
- `BOOL`: Boolean
- `TXT`: Text (long string)
- `PWD`: Password (encrypted)
- `URL`: URL
- `IP`: IP Address
- `CODE`: Code (monospace)

Full enum: see [metadata-schemas.md §0 Universal Rules](metadata-schemas.md#0-universal-rules) for the complete CustomField `ATTR_TYPES` set.

## Common Import Patterns

```python
# Progress and Logging
from common.methods import set_progress
from utilities.logger import ThreadLogger

# Models
from accounts.models import Group
from infrastructure.models import CustomField, Environment, Server
from resources.models import Resource
from resourcehandlers.aws.models import AWSHandler
from resourcehandlers.azure_arm.models import AzureARMHandler

# Utilities
from utilities.decorators import json_view, dialog_view
from c2_wrapper import create_custom_field, create_hook

# Cloud SDKs
import boto3
from botocore.exceptions import ClientError
from azure.mgmt.keyvault import KeyVaultManagementClient
from resourcehandlers.azure_arm.azure_wrapper import configure_arm_client
```

## Testing and Debugging

### Logging Best Practices

```python
from utilities.logger import ThreadLogger
from common.methods import set_progress

logger = ThreadLogger(__name__)

# User-facing progress (shows in UI)
set_progress("Creating S3 bucket...")

# Background logging (for debugging)
logger.info("Starting bucket creation for job %s", job.id)
logger.warning("Bucket already exists: %s", bucket_name)
logger.error("Failed to create bucket: %s", exc)
logger.exception("Unhandled exception occurred")  # Includes traceback
```

### Error Handling

```python
try:
    # Cloud operation
    client.create_bucket(Bucket=bucket_name)
except ClientError as exc:
    error_code = exc.response.get("Error", {}).get("Code")

    # Handle specific errors
    if error_code == "BucketAlreadyExists":
        return "WARNING", "Bucket already exists", ""
    elif error_code == "AccessDenied":
        return "FAILURE", "Insufficient permissions", ""
    else:
        logger.exception("Unexpected error")
        return "FAILURE", f"Failed to create bucket: {exc}", ""
```

## Blueprint Metadata JSON

For the authoritative metadata JSON shape of a blueprint (and every other content type), see [metadata-schemas.md](metadata-schemas.md). The blueprint's `BP-<id>_metadata.json` declares the build/teardown plugin wiring, day-2 actions, parameters, and resource type — but the Python code remains here as templates.

## Type Stubs and API Discovery

**Location:** `typings/` at the repo root.

These are the **Source of Truth** for CloudBolt's internal API. When you need to know what methods or fields are available on CloudBolt models, check here.

**Common Type Stub Paths**:
- `typings/resources/models.pyi` — Resource model
- `typings/infrastructure/models.pyi` — Server, Environment, CustomField models
- `typings/resourcehandlers/*/models.pyi` — Resource handler models
- `typings/cbhooks/models.pyi` — Hook models
- `typings/jobs/models.pyi` — Job models

**Example Usage**:
```bash
# Find methods available on Resource
grep "def " typings/resources/models.pyi
```

## Provider-Specific Integration Patterns

### Azure Integration

```python
from resourcehandlers.azure_arm.models import AzureARMHandler
from resourcehandlers.azure_arm.azure_wrapper import configure_arm_client
from azure.mgmt.keyvault import KeyVaultManagementClient

def run(job, **kwargs):
    # Get handler from environment
    env_id = int("{{ env_id }}")
    env = Environment.objects.get(id=env_id)
    rh = env.resource_handler.cast()  # Returns AzureARMHandler

    # Get API wrapper
    wrapper = rh.get_api_wrapper()

    # Configure specific ARM client
    kv_client = configure_arm_client(wrapper, KeyVaultManagementClient)

    # Get subscription and tenant from handler (never hard-code)
    subscription_id = wrapper.subscription_id
    tenant_id = wrapper.tenant_id

    # Use client
    vaults = kv_client.vaults.list_by_subscription()
```

**Key Points:**
- Use `handler.get_api_wrapper()` for Azure operations.
- Use `configure_arm_client(wrapper, ClientClass)` to get SDK clients.
- Get tenant/subscription from handler, never hard-code.
- If `list()` returns thin objects, call `get()` to hydrate full properties.

### AWS Integration

```python
from resourcehandlers.aws.models import AWSHandler

def run(job, **kwargs):
    # Get handler from environment
    env_id = int("{{ env_id }}")
    env = Environment.objects.get(id=env_id)
    rh = env.resource_handler.cast()  # Returns AWSHandler

    # Get region from env or input
    region = "{{ region }}" or env.aws_region or "us-east-1"

    # Get boto3 client via handler
    client = rh.get_boto3_client(region, "s3")

    # For paginated results, use paginators
    paginator = client.get_paginator('list_objects_v2')
    for page in paginator.paginate(Bucket=bucket_name):
        for obj in page.get('Contents', []):
            # Process object
            pass
```

**Key Points:**
- Use `rh.get_boto3_client(region, service)` for AWS operations.
- Use paginators for large result sets.
- Get region from environment or parameter.

## Shared Modules

**Purpose:** Reusable integration classes for external systems.

**Location:** `shared_modules/SHM-<id>/SHM-<id>_script.py`. The metadata's `module_name` field declares the import path: `from shared_modules.<module_name> import ClassName`.

### Shared Module Template

```python
from utilities.models import ConnectionInfo
from resources.models import Resource
from common.methods import set_progress
from utilities.logger import ThreadLogger
import requests

logger = ThreadLogger(__name__)

class MyIntegration:
    """Integration with External System."""

    def __init__(self, conn_info_id):
        self.conn_info = ConnectionInfo.objects.get(id=conn_info_id)
        self.base_url = f"{self.conn_info.protocol}://{self.conn_info.ip}"
        self.headers = self._get_headers()

    def _get_headers(self):
        """Build authentication headers."""
        import base64
        creds = f"{self.conn_info.username}:{self.conn_info.password}"
        auth = base64.b64encode(creds.encode()).decode()
        return {
            "Authorization": f"Basic {auth}",
            "Content-Type": "application/json"
        }

    def request(self, method, endpoint, data=None):
        """Generic request wrapper."""
        url = f"{self.base_url}{endpoint}"
        r = requests.request(method, url, headers=self.headers, json=data, verify=False)
        r.raise_for_status()
        return r.json()

    def sync_to_resource(self, resource: Resource, data: dict):
        """Map external data to CloudBolt custom fields."""
        for key, value in data.items():
            resource.set_value_for_custom_field(f"my_integration_{key}", value)
```

**Best Practices:**
- Wrap external APIs in classes that accept `ConnectionInfo` or `ResourceHandler`.
- Provide clear CRUD methods.
- Include polling/waiting methods for async operations.
- Add mapping methods to write results to Resource custom fields.
- Use `ThreadLogger` for background logging, `set_progress` for user-facing messages.
- **Never guess external APIs** — see [external-apis.md](external-apis.md). Reference the vendor's official docs at every call site.

## Checklist for New Blueprints

1. **Create Folders:** `blueprints/BP-<id>/` for the blueprint metadata, plus one or more `plugins/OHK-<id>/` folders for the plugin scripts.
2. **Build Plugin:**
   - [ ] Create `plugins/OHK-<id>/OHK-<id>_script.py` with `run(job, **kwargs)`.
   - [ ] Pair it with `plugins/OHK-<id>/OHK-<id>_metadata.json` (`type: "CloudBolt Plug-in"`, `script_filename`).
   - [ ] Wire it from `blueprints/BP-<id>/BP-<id>_metadata.json.deployment_items[].dependencies.hook = "plugins/OHK-<id>"`.
   - [ ] Create custom fields with `_ensure_custom_fields()`.
   - [ ] Implement RBAC-aware `generate_options_for_env_id()` built from `group.get_available_environments()` — entitled + unconstrained envs, never `group__in=[group]` alone (NEVER expose `resource_handler` directly).
   - [ ] Convert `env_id` to ResourceHandler in `run()` using `rh = env.resource_handler.cast()`.
   - [ ] Add dependent field generators as needed.
   - [ ] Store metadata: RH ID (not env ID), cloud ID, region, etc.
   - [ ] Use provider-specific patterns (Azure: `get_api_wrapper`; AWS: `get_boto3_client`).
   - [ ] Test with multiple environments.
3. **Discovery Plugin:**
   - [ ] Create `plugins/OHK-<id>/OHK-<id>_script.py` with `discover_resources(**kwargs)`.
   - [ ] Wire it via `blueprints/BP-<id>/BP-<id>_metadata.json.discovery_plugin.dependencies.hook`.
   - [ ] Define `RESOURCE_IDENTIFIER` (namespaced cloud ID field).
   - [ ] Loop through ALL handlers, not just one.
   - [ ] Include `name` key in all returned dicts.
   - [ ] Namespace all other keys.
   - [ ] Hydrate thin objects with `get()` calls (especially for Azure).
4. **Teardown Plugin:**
   - [ ] Create `plugins/OHK-<id>/OHK-<id>_script.py` with `run(job, **kwargs)`.
   - [ ] Wire it via `blueprints/BP-<id>/BP-<id>_metadata.json.teardown_items[].dependencies.hook`.
   - [ ] Make idempotent (return `WARNING` if already gone).
   - [ ] Handle missing metadata gracefully.
5. **Day 2 Actions** (optional):
   - [ ] Create `resource_actions/RSA-<id>/RSA-<id>_metadata.json` referencing a plugin via `dependencies.hook`.
   - [ ] Wire each into the blueprint's `management_actions[]` if you want them on the Management tab; otherwise leave standalone.
   - [ ] Implement `run(job, resource, **kwargs)` in the referenced plugin.
6. **Documentation:**
   - [ ] Add inline docstrings.
   - [ ] Note any external APIs used and link to vendor docs (see [external-apis.md](external-apis.md)).
7. **Testing:**
   - [ ] Test build → discovery → teardown flow.
   - [ ] Test RBAC (different groups, verify `env_id` gating).
   - [ ] Test idempotency.
   - [ ] Test error conditions.
   - [ ] Verify all progress messages are user-friendly.
