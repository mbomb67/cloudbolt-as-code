"""
Register CloudBolt resources as ServiceNow CMDB configuration items (CIs).

A blueprint opts in by carrying one blueprint parameter, servicenow_ci_definition,
with a single option holding a JSON document that says which CMDB class the
resource is, which fields identify it, which parents it hangs off, and whether
its servers get a relationship to it. A blueprint with no definition is never
touched. The definition is always read from the blueprint, never from the
resource: discovered resources do not receive blueprint pins.

Example definition (every value is a Django template rendered with CloudBolt's
own engine; the context is described at build_context):

    class         cmdb_ci_resource_group
    identity      object_id, name        (the fields ServiceNow identifies on)
    values        short_description     (optional further fields)
    depends_on    parents sent in the same payload, each with class, identity,
                  relation ("Contains::Contained by") and side (parent|child);
                  or a pointer to another CloudBolt resource ("resource" key)
    servers       relation from the resource CI to each active server's CI
    mode          match_or_create (default) | match_only
    create_parents  false (default): never insert a missing parent CI
    discovered    mode applied to resources CloudBolt did not build

Writes go through ServiceNow's Identification and Reconciliation Engine (IRE),
never straight into CMDB tables: the IRE API page says to use it "instead of
updating the CMDB directly". A dry run (POST /query) is always made first so
nothing is written when a parent is missing or the answer is unexpected.

ServiceNow references used at the call sites:
  * IRE REST API (POST /api/now/identifyreconcile and /query; request body
    items[] / relations[], response result.items[] / result.relations[]):
    https://www.servicenow.com/docs/r/api-reference/rest-apis/c_IdentifyReconcileAPI.html
  * IRE concepts (data sources, reconciliation rules rank sources):
    https://www.servicenow.com/docs/r/servicenow-platform/configuration-management-database-cmdb/ire.html
  * Relationships and the Type::Reverse type names:
    https://www.servicenow.com/docs/r/zurich/servicenow-platform/configuration-management-database-cmdb/c_CIRelationships.html
  * Cloud classes and their relationships (Object ID identification, datacenter
    Region): https://www.servicenow.com/docs/r/servicenow-platform/configuration-management-database-cmdb/class-cloud.html
  * Table API reads and the relationship inserts: REST API Explorer > Now Table API.

The ServiceNow HTTP client is the one in servicenow_requests; this module opens
no sessions of its own.
"""
import json
import re

from common.methods import generate_string_from_template
from infrastructure.models import CustomField
from shared_modules import servicenow_requests as snr
from utilities.logger import ThreadLogger

logger = ThreadLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# Blueprint parameter holding the definition (one option, JSON text).
CF_DEFINITION = "servicenow_ci_definition"

# Resource attributes this module writes. The sys_id name is shared with the
# request module, which reads it to attach a resource's CI to a RITM.
CF_CI_SYS_ID = snr.CF_RESOURCE_CI_SYS_ID
CF_CI_CLASS = "servicenow_ci_class"
CF_CI_ORIGIN = "servicenow_ci_origin"
CF_CI_LINK = "servicenow_ci_link"

ORIGIN_MATCHED = "matched"
ORIGIN_CREATED = "created"

# IRE endpoints. Docs: c_IdentifyReconcileAPI.html (see module docstring).
IRE_PATH = "/api/now/identifyreconcile"
IRE_QUERY_PATH = IRE_PATH + "/query"

# Source name CloudBolt writes as. It must be a choice of cmdb_ci.discovery_source:
# the IRE API page says sysparm_data_source and source_name "must be one of the
# choice values defined for the discovery_source field" and that a payload with
# no data source lands in the incomplete payloads table. The update set in
# docs/examples/servicenow adds the choice.
DEFAULT_DATA_SOURCE = "CloudBolt"
TABLE_CHOICE = "sys_choice"
CI_BASE_TABLE = "cmdb_ci"
DISCOVERY_SOURCE_FIELD = "discovery_source"

# Relationship tables. cmdb_rel_ci rows hold a parent CI, a child CI and a
# relationship type (c_CIRelationships.html: "a relationship is parent CI, child
# CI and type"). The literal field names below are UNCONFIRMED on an official
# page (search snippets only); verify on the instance, they are kept here so a
# correction is one edit. Same for the cmdb_rel_type name column.
REL_TYPE_TABLE = "cmdb_rel_type"
REL_TYPE_NAME_FIELD = "name"
REL_TABLE = "cmdb_rel_ci"
REL_PARENT_FIELD = "parent"
REL_CHILD_FIELD = "child"
REL_TYPE_FIELD = "type"

# IRE item operations (c_IdentifyReconcileAPI.html, response field notes).
OP_INSERT = "INSERT"
OP_NO_CHANGE = "NO_CHANGE"
OP_UPDATES = ("UPDATE", "UPDATE_WITH_DOWNGRADE", "UPDATE_WITH_SWITCH", "UPDATE_WITH_UPGRADE")
SYS_ID_UNKNOWN = "Unknown"  # sysId value when identification fails

MODE_MATCH_OR_CREATE = "match_or_create"
MODE_MATCH_ONLY = "match_only"
MODE_SKIP = "skip"
MODES = (MODE_MATCH_OR_CREATE, MODE_MATCH_ONLY)
DISCOVERED_MODES = (MODE_MATCH_OR_CREATE, MODE_MATCH_ONLY, MODE_SKIP)
SIDES = ("parent", "child")

# ServiceNow documents two dependency levels as the maximum for identification
# (ks7hBxz46wAigzK6L1aIJQ page of the CMDB docs): a dependency entry may nest
# one more depends_on level. Chains through other CloudBolt resources stop at 3.
MAX_NESTED_LEVELS = 2
MAX_RESOURCE_CHAIN = 3

# The job type that builds a resource from a blueprint (Job.JOB_TYPES in CloudBolt).
BUILD_JOB_TYPE = "deploy_blueprint"

TOP_KEYS = (
    "class", "identity", "values", "depends_on", "servers", "mode", "create_parents", "discovered",
    "update_matched", "resource_type",
)
DEP_CLASS_KEYS = ("class", "identity", "values", "relation", "side", "depends_on")
DEP_RESOURCE_KEYS = ("resource", "relation", "side")


class CIDefinitionError(Exception):
    """The CI definition is invalid or renders to something ServiceNow cannot identify."""


class MissingParentDefinition(CIDefinitionError):
    """A depends_on entry points at a resource whose blueprint has no CI definition."""


# ---------------------------------------------------------------------------
# Definition: load and validate
# ---------------------------------------------------------------------------


def _definition_texts(blueprint):
    """Non-blank values of the blueprint's definition parameter, one per option."""
    options = list(blueprint.custom_field_options.filter(field__name=CF_DEFINITION))
    values = [getattr(option, "value", None) for option in options]
    return [v.strip() for v in values if isinstance(v, str) and v.strip()]


def has_definition(blueprint):
    """True when the blueprint carries a non-empty definition. Cheap, never raises."""
    try:
        return bool(_definition_texts(blueprint))
    except Exception as err:  # display conditions must fail closed, so log and say no
        logger.warning(f"Could not read the CI definition of blueprint {blueprint}: {err}")
        return False


def load_definition(blueprint):
    """Return the parsed, validated definition, or None when the blueprint has none."""
    texts = _definition_texts(blueprint)
    if not texts:
        return None
    if len(texts) > 1:
        raise CIDefinitionError(
            f"{CF_DEFINITION} on blueprint '{blueprint}': exactly one option expected, found {len(texts)}."
        )
    text = texts[0]
    try:
        raw = json.loads(text)
    except ValueError as err:
        raise CIDefinitionError(f"{CF_DEFINITION} on blueprint '{blueprint}' is not valid JSON: {err}") from err
    return validate_definition(raw)


def _require_str(value, where):
    if not isinstance(value, str) or not value.strip():
        raise CIDefinitionError(f"{where} must be a non-empty string.")
    return value.strip()


def _template_map(value, where, required):
    if value is None and not required:
        return {}
    if not isinstance(value, dict) or (required and not value):
        raise CIDefinitionError(
            f"{where} must be an object of field name to template" + (" and cannot be empty." if required else ".")
        )
    for field, template in value.items():
        _require_str(field, f"{where} field name")
        if not isinstance(template, str):
            raise CIDefinitionError(f"{where}.{field} must be a template string.")
    return dict(value)


def _check_keys(entry, allowed, where):
    unknown = sorted(set(entry) - set(allowed))
    if unknown:
        raise CIDefinitionError(
            f"{where} has unknown key(s) {', '.join(unknown)}; allowed keys are {', '.join(allowed)}."
        )


def _relation_name(value, where):
    name = _require_str(value, where)
    if "^" in name:
        raise CIDefinitionError(f"{where} cannot contain '^'.")
    return name


def _validate_dependency(entry, where, level):
    if not isinstance(entry, dict):
        raise CIDefinitionError(f"{where} must be an object.")
    if "resource" in entry:
        _check_keys(entry, DEP_RESOURCE_KEYS, where)
        clean = {"resource": _require_str(entry["resource"], f"{where}.resource")}
    else:
        _check_keys(entry, DEP_CLASS_KEYS, where)
        clean = {
            "class": _require_str(entry.get("class"), f"{where}.class"),
            "identity": _template_map(entry.get("identity"), f"{where}.identity", required=True),
            "values": _template_map(entry.get("values"), f"{where}.values", required=False),
        }
        nested = entry.get("depends_on") or []
        if nested and level >= MAX_NESTED_LEVELS:
            raise CIDefinitionError(
                f"{where}.depends_on nests deeper than ServiceNow's two dependency levels."
            )
        clean["depends_on"] = _validate_dependencies(nested, f"{where}.depends_on", level + 1)
    clean["relation"] = _relation_name(entry.get("relation"), f"{where}.relation")
    side = entry.get("side", "parent")
    if side not in SIDES:
        raise CIDefinitionError(f"{where}.side must be 'parent' or 'child', not {side!r}.")
    clean["side"] = side
    return clean


def _validate_dependencies(entries, where, level):
    if not isinstance(entries, list):
        raise CIDefinitionError(f"{where} must be a list.")
    return [_validate_dependency(e, f"{where}[{i}]", level) for i, e in enumerate(entries)]


def validate_definition(raw):
    """Check a parsed definition and return it with defaults filled in."""
    if not isinstance(raw, dict):
        raise CIDefinitionError("The CI definition must be a JSON object.")
    _check_keys(raw, TOP_KEYS, "The CI definition")
    mode = raw.get("mode", MODE_MATCH_OR_CREATE)
    if mode not in MODES:
        raise CIDefinitionError(f"mode must be one of {', '.join(MODES)}, not {mode!r}.")
    discovered = raw.get("discovered", MODE_MATCH_OR_CREATE)
    if discovered not in DISCOVERED_MODES:
        raise CIDefinitionError(f"discovered must be one of {', '.join(DISCOVERED_MODES)}, not {discovered!r}.")
    create_parents = raw.get("create_parents", False)
    if not isinstance(create_parents, bool):
        raise CIDefinitionError("create_parents must be true or false.")
    update_matched = raw.get("update_matched", False)
    if not isinstance(update_matched, bool):
        raise CIDefinitionError("update_matched must be true or false.")
    resource_type = raw.get("resource_type")
    if resource_type is not None:
        resource_type = _require_str(resource_type, "resource_type")
    servers = raw.get("servers")
    if servers is not None:
        if not isinstance(servers, dict):
            raise CIDefinitionError("servers must be null or an object with a relation.")
        _check_keys(servers, ("relation",), "servers")
        servers = {"relation": _relation_name(servers.get("relation"), "servers.relation")}
    return {
        "class": _require_str(raw.get("class"), "class"),
        "identity": _template_map(raw.get("identity"), "identity", required=True),
        "values": _template_map(raw.get("values"), "values", required=False),
        "depends_on": _validate_dependencies(raw.get("depends_on") or [], "depends_on", 1),
        "servers": servers,
        "mode": mode,
        "create_parents": create_parents,
        "discovered": discovered,
        "update_matched": update_matched,
        "resource_type": resource_type or "",
    }


def applies_to(resource):
    """
    True when the resource's blueprint has a definition and the definition has
    no resource_type or names this resource's type (sub-resources such as node
    groups share their cluster's blueprint). Never raises.
    """
    try:
        definition = load_definition(resource.blueprint)
        if definition is None:
            return False
        wanted = definition["resource_type"]
        return not wanted or wanted == resource.resource_type.name
    except Exception as err:  # callers use this as a display condition: fail closed
        logger.warning(f"Could not decide whether the CI definition applies to resource {resource}: {err}")
        return False


# ---------------------------------------------------------------------------
# Template rendering and context
# ---------------------------------------------------------------------------


def _render_string(template, group, env, cfvs, context):
    """
    Render one Django template with CloudBolt's own engine. Signature of
    common.methods.generate_string_from_template: (template, group, env,
    os_build, cfvs=None, pcvss=None, context=None). It exposes cfvs by name,
    sets "group" and "environment" from its arguments (so the environment is
    passed as env, not in context) and "blueprint" from context["resource"].
    It fits resources: nothing in it requires a server.
    """
    return generate_string_from_template(template, group, env, None, cfvs=cfvs, context=context)


def _clean(text):
    return re.sub(r"[\r\n]+", "", text or "").strip()


def _render(template, resource, context):
    rendered = _render_string(
        template, context.get("group"), context.get("environment"), resource.attributes.all(), context
    )
    return _clean(rendered)


def _attr_values(resource):
    try:
        return resource.get_cf_values_as_dict() or {}
    except Exception as err:
        raise CIDefinitionError(f"Could not read the attributes of resource '{resource}': {err}") from err


def _int_or_none(value):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _find_environment(attrs):
    """
    Environment id comes from the attribute env_id, else the first attribute
    ending in _env_id (build plugins in this repo store azure_env_id, aws_env_id
    and similar). Returns the Environment or None.
    """
    candidates = ["env_id"] + sorted(k for k in attrs if k.endswith("_env_id") and k != "env_id")
    for name in candidates:
        env_id = _int_or_none(attrs.get(name))
        if env_id is None:
            continue
        from infrastructure.models import Environment

        env = Environment.objects.filter(id=env_id).first()
        if env is not None:
            return env
    return None


def _find_handler(env, attrs):
    """
    Handler is environment.resource_handler.cast() (the repo's RBAC pattern, see
    AGENTS.md rule 4), else the resource handler named by an attribute ending in
    _rh_id (azure_rh_id is stored by the Azure plugins in this repo).
    """
    if env is not None and env.resource_handler_id:
        return env.resource_handler.cast()
    for name in sorted(k for k in attrs if k.endswith("_rh_id")):
        rh_id = _int_or_none(attrs.get(name))
        if rh_id is None:
            continue
        from resourcehandlers.models import ResourceHandler

        rh = ResourceHandler.objects.filter(id=rh_id).first()
        if rh is not None:
            return rh.cast()
    return None


def _env_value(env, name):
    return env.get_cfv(name) if env is not None else None


def _region_from_attributes(attrs):
    """
    No Environment found: region from the resource's own attributes, aws_region
    first, else the first attribute ending in _location or _region (the Azure
    Resource Group build plugin stores azure_resource_group_location).
    """
    if attrs.get("aws_region"):
        return str(attrs["aws_region"]).strip()
    for name in sorted(attrs):
        if name.endswith(("_location", "_region")) and attrs[name]:
            return str(attrs[name]).strip()
    return ""


def _region(env, attrs=None):
    """
    Environment region. AWS: env.aws_region; Azure: env.node_location (both are
    environment parameters, read with Environment.get_cfv). GCP's attribute is
    unconfirmed, gcp_region is tried last. The environment comes first; the
    resource's attributes are the fallback.
    """
    for name in ("aws_region", "node_location", "gcp_region"):
        value = _env_value(env, name)
        if value:
            return str(value).strip()
    return _region_from_attributes(attrs or {})


def _account(handler, env):
    """
    Cloud account: AWS handler.account_id (AWSHandler model); Azure
    handler.serviceaccount is the subscription id (used that way by the Azure
    plugins in this repo); GCP the project id (GCPProject.gcp_id, found through
    the environment's gcp_project parameter).
    """
    if handler is None:
        return ""
    kind = type(handler).__name__.lower()
    if "aws" in kind:
        return str(getattr(handler, "account_id", "") or "")
    if "azure" in kind:
        return str(getattr(handler, "serviceaccount", "") or "")
    if "gcp" in kind:
        project_id = _env_value(env, "gcp_project")
        project = handler.gcp_projects.filter(id=project_id).first() if project_id else None
        return str(project.gcp_id) if project is not None else ""
    return ""


def build_context(resource, job=None):
    """
    Template context: resource, blueprint, group, owner, job (may be None),
    environment, handler and cloud (a dict with account and region). The
    resource's own attributes by name are added by the renderer. Anything that
    cannot be found stays None or an empty string, which renders as nothing.
    """
    attrs = _attr_values(resource)
    env = _find_environment(attrs)
    handler = _find_handler(env, attrs)
    return {
        "resource": resource,
        "blueprint": resource.blueprint,
        "group": resource.group,
        "owner": resource.owner,
        "job": job,
        "environment": env,
        "handler": handler,
        "cloud": {"account": _account(handler, env), "region": _region(env, attrs)},
    }


def _render_map(templates, resource, context, label):
    rendered = {}
    for field in sorted(templates):
        text = _render(templates[field], resource, context)
        if text:
            rendered[field] = text
    return rendered


def _render_identity(templates, resource, context, class_name):
    identity = _render_map(templates, resource, context, class_name)
    empty = sorted(set(templates) - set(identity))
    if empty:
        raise CIDefinitionError(
            f"Identity field(s) {', '.join(empty)} of {class_name} rendered empty for resource "
            f"'{resource.name}'. Check the templates and the resource's attributes; ServiceNow "
            f"cannot identify a CI without them."
        )
    return identity


# ---------------------------------------------------------------------------
# Payload
# ---------------------------------------------------------------------------


def _find_resource(reference):
    from resources.models import Resource

    key = (reference or "").strip()
    if not key:
        raise CIDefinitionError("A depends_on resource reference rendered empty.")
    found = Resource.objects.filter(id=int(key)).first() if key.isdigit() else Resource.objects.filter(global_id=key).first()
    if found is None:
        raise CIDefinitionError(f"depends_on resource '{key}' is not a CloudBolt resource id or global id.")
    return found


def _resource_item(reference, resource, context, chain):
    """CI item (class and identity only) for another CloudBolt resource."""
    other = _find_resource(_render(reference, resource, context))
    if other.id in chain:
        raise CIDefinitionError(f"depends_on resources form a cycle through '{other.name}'.")
    if len(chain) > MAX_RESOURCE_CHAIN:
        raise CIDefinitionError(f"depends_on resources are nested deeper than {MAX_RESOURCE_CHAIN} levels.")
    chain = chain + (other.id,)
    other_def = load_definition(other.blueprint)
    if other_def is None:
        raise MissingParentDefinition(
            f"Resource '{other.name}' is a dependency but its blueprint '{other.blueprint}' has no "
            f"{CF_DEFINITION} parameter, so its CI cannot be identified. Add a definition to that "
            f"blueprint or remove the dependency."
        )
    other_context = build_context(other)
    identity = _render_identity(other_def["identity"], other, other_context, other_def["class"])
    _check_resource_chain(other_def["depends_on"], other, other_context, chain)
    return {"className": other_def["class"], "values": identity}


def _check_resource_chain(entries, resource, context, chain):
    """Follow resource references below a referenced resource so the cycle and depth guards fire."""
    for entry in entries:
        if "resource" in entry:
            _resource_item(entry["resource"], resource, context, chain)
        _check_resource_chain(entry.get("depends_on") or [], resource, context, chain)


def _dependency_item(entry, resource, context, chain, with_values):
    if "resource" in entry:
        return _resource_item(entry["resource"], resource, context, chain)
    identity = _render_identity(entry["identity"], resource, context, entry["class"])
    if not with_values:  # parents are identified, never decorated
        return {"className": entry["class"], "values": identity}
    values = _render_map(entry["values"], resource, context, entry["class"])
    return {"className": entry["class"], "values": dict(values, **identity)}


def _add_dependencies(entries, owner_index, resource, context, items, relations, chain, with_values):
    for entry in entries:
        items.append(_dependency_item(entry, resource, context, chain, with_values))
        index = len(items) - 1
        if entry["side"] == "parent":
            relations.append({"parent": index, "child": owner_index, "type": entry["relation"]})
        else:
            relations.append({"parent": owner_index, "child": index, "type": entry["relation"]})
        _add_dependencies(
            entry.get("depends_on") or [], index, resource, context, items, relations, chain, with_values
        )


def _own_item(resource, definition, context, data_source):
    identity = _render_identity(definition["identity"], resource, context, definition["class"])
    values = _render_map(definition["values"], resource, context, definition["class"])
    merged = dict(values, **identity)
    merged.setdefault("name", resource.name)
    merged.setdefault(
        "short_description", f"Managed by CloudBolt: {resource.name} ({resource.global_id})"
    )
    return {
        "className": definition["class"],
        "values": merged,
        "sys_object_source_info": {"source_name": data_source, "source_native_key": resource.global_id},
    }


def build_payload(resource, definition, job=None, snow=None, data_source=DEFAULT_DATA_SOURCE):
    """
    Build the IRE request body: item 0 is the resource's own CI; later items are
    its dependencies (parents or children), linked by index in relations.
    snow is accepted for the public signature and not used: building needs no
    ServiceNow call.
    """
    context = build_context(resource, job)
    items = [_own_item(resource, definition, context, data_source)]
    relations = []
    _add_dependencies(
        definition["depends_on"], 0, resource, context, items, relations, (resource.id,),
        definition["create_parents"],
    )
    return {"items": items, "relations": relations}


# ---------------------------------------------------------------------------
# IRE calls
# ---------------------------------------------------------------------------


def _check_data_source(snow, data_source):
    """Once per client: the data source must be a choice of cmdb_ci.discovery_source."""
    checked = getattr(snow, "_cloudbolt_data_sources", None)
    if checked is None:
        checked = set()
        snow._cloudbolt_data_sources = checked
    if data_source in checked:
        return
    rows = snow.query(
        TABLE_CHOICE,
        f"name={CI_BASE_TABLE}^element={DISCOVERY_SOURCE_FIELD}^value={data_source}",
        fields=("sys_id", "value"),
        limit=1,
    )
    if not rows:
        raise snr.ServiceNowError(
            f"'{data_source}' is not a choice of {CI_BASE_TABLE}.{DISCOVERY_SOURCE_FIELD} on this "
            f"ServiceNow instance, and IRE only accepts writes from a defined discovery source. Import "
            f"the CloudBolt update set (docs/examples/servicenow) or add the choice, then retry."
        )
    checked.add(data_source)


def _ire(snow, path, payload, data_source):
    # sysparm_data_source is documented as a request parameter of the IRE API
    # (c_IdentifyReconcileAPI.html); it is sent on the query string here.
    return snow._request(
        "POST", path, params={"sysparm_data_source": data_source}, body=payload, ok=(200, 201)
    )


def _item_errors(item):
    messages = []
    for err in item.get("errors") or []:
        if isinstance(err, dict):
            messages.append(f"{err.get('error', 'error')}: {err.get('message', '')}".strip())
        else:
            messages.append(str(err))
    return messages


def _input_indices(row):
    """Request indexes a response row answers (inputIndices, or the mainIndex of an object entry)."""
    found = []
    for entry in row.get("inputIndices") or []:
        value = entry.get("mainIndex") if isinstance(entry, dict) else entry
        if isinstance(value, int):
            found.append(value)
    return found


def _pair_rows(rows, expected, what):
    """
    Map request index -> response row. The IRE API page documents inputIndices
    on every result item and relation: the index of the request entry it
    answers (c_IdentifyReconcileAPI.html). Without inputIndices the rows are
    paired by position, only when the counts are equal.
    """
    if not isinstance(rows, list):
        raise snr.ServiceNowError(f"ServiceNow IRE answered without a result.{what} list.")
    by_input = {}
    for position, row in enumerate(rows):
        for index in _input_indices(row):
            by_input[index] = row
    if not by_input:
        if len(rows) != expected:
            raise snr.ServiceNowError(
                f"ServiceNow IRE returned {len(rows)} result.{what} for {expected} sent and no "
                f"inputIndices to pair them."
            )
        return dict(enumerate(rows))
    missing = [i for i in range(expected) if i not in by_input]
    if missing:
        raise snr.ServiceNowError(
            f"ServiceNow IRE result.{what} does not answer request {what} {missing} (by inputIndices)."
        )
    return by_input


def read_items(response, payload):
    """
    Pair the payload's items with result.items[] of the IRE response (by
    inputIndices; each row carries className, operation, sysId, errors[]).
    Returns a list of {index, class, operation, sys_id, errors} in request order.
    """
    rows = response.get("items") if isinstance(response, dict) else None
    sent = payload["items"]
    paired = _pair_rows(rows, len(sent), "items")
    items = []
    for index in range(len(sent)):
        row = paired[index]
        sys_id = row.get("sysId") or ""
        items.append(
            {
                "index": index,
                "class": row.get("className") or sent[index]["className"],
                "operation": (row.get("operation") or "").upper(),
                "sys_id": "" if sys_id == SYS_ID_UNKNOWN else sys_id,
                "errors": _item_errors(row),
            }
        )
    return items


def relation_problems(response, payload):
    """
    Describe every relation in result.relations[] that has errors or an
    INSERT_AS_ operation (INSERT_AS_INCOMPLETE / INSERT_AS_PARTIAL: ServiceNow
    kept the relation aside because an end was not identified). The relation
    type is named. Docs: c_IdentifyReconcileAPI.html.
    """
    sent = payload["relations"]
    if not sent:
        return []
    rows = response.get("relations") if isinstance(response, dict) else None
    paired = _pair_rows(rows, len(sent), "relations")
    problems = []
    for index, relation in enumerate(sent):
        row = paired[index]
        operation = (row.get("operation") or "").upper()
        errors = _item_errors(row)
        if errors or operation.startswith("INSERT_AS_"):
            detail = "; ".join(errors) or f"operation {operation}"
            problems.append(
                f"relationship '{relation['type']}' between items {relation['parent']} and "
                f"{relation['child']}: {detail}"
            )
    return problems


def check_relations(response, payload, what):
    """Raise when relation_problems finds any (used by the dry run)."""
    problems = relation_problems(response, payload)
    if problems:
        raise snr.ServiceNowError(f"ServiceNow IRE {what} could not record the " + " | ".join(problems))


def failed_item_lines(items, payload):
    """One text line per refused item, real errors before ABANDONED ones; empty when none failed."""
    failed = [item for item in items if item["errors"] or item["operation"] == "DELETE"]
    failed.sort(key=lambda item: all("ABANDONED" in error.upper() for error in item["errors"]) if item["errors"] else False)
    lines = []
    for item in failed:
        ident = json.dumps(payload["items"][item["index"]]["values"], sort_keys=True)
        detail = "; ".join(item["errors"]) or "operation DELETE"
        lines.append(f"item {item['index']} {item['class']} {ident}: {detail}")
    return lines


def _raise_on_errors(items, payload, what):
    """
    Raise one error that lists every item ServiceNow refused. IRE marks the
    other items of a failed payload ABANDONED, so the items with a real error
    come first: the ABANDONED ones only say that something else went wrong.
    """
    lines = failed_item_lines(items, payload)
    if lines:
        raise snr.ServiceNowError(f"ServiceNow IRE {what} refused the payload. " + " | ".join(lines))


def _would_insert(item):
    return item["operation"] == OP_INSERT


def _describe(payload, index):
    item = payload["items"][index]
    return f"{item['className']} {json.dumps(item['values'], sort_keys=True)}"


# ---------------------------------------------------------------------------
# Resource state
# ---------------------------------------------------------------------------


def ensure_custom_fields():
    """Create the four resource attributes this module writes, when missing."""
    specs = (
        (CF_CI_SYS_ID, "ServiceNow CI sys_id", "STR", False, "sys_id of the CI that represents this resource in the ServiceNow CMDB."),
        (CF_CI_CLASS, "ServiceNow CI class", "STR", False, "CMDB class of the CI that represents this resource."),
        (CF_CI_ORIGIN, "ServiceNow CI origin", "STR", False, "How the CI came to be: matched an existing CI or created by CloudBolt."),
        (CF_CI_LINK, "ServiceNow CI", "URL", True, "Link to the ServiceNow CI that represents this resource."),
    )
    for name, label, kind, shown, description in specs:
        CustomField.objects.get_or_create(
            name=name,
            defaults={
                "label": label,
                "type": kind,
                "description": description,
                "show_on_servers": False,
                "show_as_attribute": shown,
            },
        )


def is_discovered(resource):
    """
    True when CloudBolt did not build the resource. Resource.jobs links every
    job that touched the resource, and a blueprint build adds its job of type
    deploy_blueprint (jobengine/jobmodules/deploy_blueprint_job.py); day-2
    action jobs are linked too, so the type is what counts. A resource whose
    build job history was purged reads as discovered.
    """
    return not resource.jobs.filter(type=BUILD_JOB_TYPE).exists()


def _effective_mode(resource, definition):
    return definition["discovered"] if is_discovered(resource) else definition["mode"]


def _stored(resource, name):
    value = resource.get_value_for_custom_field(name)
    return str(value).strip() if value else ""


def _ci_exists(snow, class_name, sys_id):
    rows = snow.query(class_name, f"sys_id={sys_id}", fields=("sys_id",), limit=1)
    return bool(rows)


def _source_text(value):
    """Plain text of a field value that may arrive as a string or as a value/display_value object."""
    if isinstance(value, dict):
        return [str(value.get("value") or ""), str(value.get("display_value") or "")]
    return [str(value or "")]


def _origin_for_existing(snow, resource, class_name, sys_id, data_source):
    """
    Origin for a CI that already existed. An origin already stored on the
    resource is kept by _store_ci. Otherwise a CI whose discovery_source is the
    CloudBolt data source was written by CloudBolt earlier (created), any other
    source means matched. discovery_source is a cmdb_ci base field (class
    docs: class-cloud.html lists the cloud classes that inherit it; the field
    itself is unconfirmed on those pages). Read before any commit: IRE updates
    discovery_source on every write.
    """
    if _stored(resource, CF_CI_ORIGIN):
        return ORIGIN_MATCHED
    rows = snow.query(class_name, f"sys_id={sys_id}", fields=("sys_id", DISCOVERY_SOURCE_FIELD), limit=1)
    texts = _source_text(rows[0].get(DISCOVERY_SOURCE_FIELD)) if rows else []
    if any(t.strip().lower() == data_source.lower() for t in texts):
        return ORIGIN_CREATED
    return ORIGIN_MATCHED


def _store_ci(snow, resource, class_name, sys_id, origin):
    ensure_custom_fields()
    resource.set_value_for_custom_field(CF_CI_SYS_ID, sys_id)
    resource.set_value_for_custom_field(CF_CI_CLASS, class_name)
    resource.set_value_for_custom_field(CF_CI_ORIGIN, _stored(resource, CF_CI_ORIGIN) or origin)
    resource.set_value_for_custom_field(CF_CI_LINK, f"{snow.base_url}/{class_name}.do?sys_id={sys_id}")


def _clear_ci(resource):
    for name in (CF_CI_SYS_ID, CF_CI_CLASS, CF_CI_LINK):
        resource.set_value_for_custom_field(name, "")


# ---------------------------------------------------------------------------
# Server relationships
# ---------------------------------------------------------------------------


def _relation_type_id(snow, relation):
    rows = snow.query(REL_TYPE_TABLE, f"{REL_TYPE_NAME_FIELD}={relation}", fields=("sys_id",), limit=1)
    if not rows:
        raise snr.ServiceNowError(
            f"Relationship type '{relation}' was not found in {REL_TYPE_TABLE} (field "
            f"{REL_TYPE_NAME_FIELD}). Use the type's name exactly as ServiceNow spells it, for "
            f"example 'Depends on::Used by'."
        )
    return rows[0]["sys_id"]


def _link_server(snow, ci_sys_id, server, type_id):
    child = snow.find_server_ci(server)
    if not child:
        return {"server": server.hostname, "result": "no_ci"}
    clause = f"{REL_PARENT_FIELD}={ci_sys_id}^{REL_CHILD_FIELD}={child}^{REL_TYPE_FIELD}={type_id}"
    if snow.query(REL_TABLE, clause, fields=("sys_id",), limit=1):
        return {"server": server.hostname, "child": child, "result": "exists"}
    snow.insert(REL_TABLE, {REL_PARENT_FIELD: ci_sys_id, REL_CHILD_FIELD: child, REL_TYPE_FIELD: type_id})
    return {"server": server.hostname, "child": child, "result": "added"}


def _server_relationships(snow, resource, ci_sys_id, relation):
    """
    Link the resource CI to each active server's CI. Returns (rows, warnings):
    a failure is recorded per server and never loses the stored CI.
    """
    try:
        type_id = _relation_type_id(snow, relation)
    except snr.ServiceNowError as err:
        return [], [f"Server relationships skipped: {err}"]
    rows, warnings = [], []
    for server in resource.server_set.filter(status="ACTIVE"):
        try:
            rows.append(_link_server(snow, ci_sys_id, server, type_id))
        except snr.ServiceNowError as err:
            warnings.append(f"Relationship to server {server.hostname} failed: {err}")
    return rows, warnings


def _relationship_note(relationships):
    if not relationships:
        return ""
    counts = {}
    for row in relationships:
        counts[row["result"]] = counts.get(row["result"], 0) + 1
    parts = [f"{n} {name}" for name, n in sorted(counts.items())]
    missing = [r["server"] for r in relationships if r["result"] == "no_ci"]
    note = " Server relationships: " + ", ".join(parts) + "."
    if missing:
        note += " No CI found for server(s): " + ", ".join(missing) + "."
    return note


# ---------------------------------------------------------------------------
# Public engine
# ---------------------------------------------------------------------------


def _result(status, message, definition=None, sys_id="", payload=None, response=None, relationships=None,
            warnings=None):
    return {
        "warnings": warnings or [],
        "status": status,
        "sys_id": sys_id,
        "class": definition["class"] if definition else "",
        "message": message,
        "payload": payload,
        "response": response,
        "relationships": relationships or [],
    }


def _check_known_ci(snow, resource, definition, dry_run):
    """Return the stored CI sys_id when it still exists; clear it when it is gone."""
    known = _stored(resource, CF_CI_SYS_ID)
    if not known:
        return ""
    if _ci_exists(snow, definition["class"], known):
        return known
    if not dry_run:
        _clear_ci(resource)
    logger.info(f"CI {known} stored on resource {resource.id} no longer exists in ServiceNow.")
    return ""


def _missing_parent(items, payload, definition):
    if definition["create_parents"]:
        return None
    for item in items[1:]:
        if _would_insert(item):
            return _describe(payload, item["index"])
    return None


def ensure_resource_ci(snow, resource, dry_run=False, job=None, data_source=DEFAULT_DATA_SOURCE):
    """
    Register one resource's CI. Returns a dict with status (matched, created,
    updated, would_create, would_match, skipped, no_definition), sys_id, class,
    message, payload, response (raw IRE result), relationships and warnings.
    Expected outcomes (no definition, missing parent, match_only without a
    match) come back as a status; real failures raise snr.ServiceNowError or
    CIDefinitionError. An existing CI is only matched, and written to through
    IRE only when the definition sets update_matched.
    """
    definition = load_definition(resource.blueprint)
    if definition is None:
        return _result("no_definition", f"Blueprint '{resource.blueprint}' has no {CF_DEFINITION} parameter; nothing to do.")
    if not applies_to(resource):
        return _result(
            "no_definition",
            f"The CI definition of blueprint '{resource.blueprint}' is for resource type "
            f"'{definition['resource_type']}', not this resource; nothing to do.",
            definition,
        )
    mode = _effective_mode(resource, definition)
    if mode == MODE_SKIP:
        return _result("skipped", "Resource was not built by CloudBolt and the definition says discovered=skip.", definition)
    known = _check_known_ci(snow, resource, definition, dry_run)
    try:
        payload = build_payload(resource, definition, job, snow, data_source)
    except MissingParentDefinition as err:
        return _result("skipped", str(err), definition)
    _check_data_source(snow, data_source)

    response = _ire(snow, IRE_QUERY_PATH, payload, data_source)
    items = read_items(response, payload)
    _raise_on_errors(items, payload, "dry run")
    check_relations(response, payload, "dry run")
    own = items[0]
    if known and (_would_insert(own) or (own["sys_id"] and own["sys_id"] != known)):
        raise snr.ServiceNowError(
            f"Resource '{resource.name}' stores CI {known} and it still exists, but ServiceNow no longer "
            f"identifies it from this definition ({_describe(payload, 0)}). Check that the identity "
            f"templates still render the values the CI carries and that no duplicate CI exists; nothing "
            f"was written."
        )
    missing = _missing_parent(items, payload, definition)
    if missing:
        return _result(
            "skipped",
            f"Parent CI {missing} does not exist in ServiceNow and create_parents is false; nothing was written.",
            definition, payload=payload, response=response,
        )
    if _would_insert(own) and mode == MODE_MATCH_ONLY:
        return _result(
            "skipped",
            f"No existing CI matches {_describe(payload, 0)} and the mode is match_only; nothing was written.",
            definition, payload=payload, response=response,
        )
    if dry_run:
        status = "would_create" if _would_insert(own) else "would_match"
        return _result(status, f"Dry run: IRE would {'insert' if _would_insert(own) else 'match'} {_describe(payload, 0)}.",
                       definition, own["sys_id"], payload, response)
    origin = ORIGIN_CREATED
    if not _would_insert(own) and own["sys_id"]:
        origin = _origin_for_existing(snow, resource, definition["class"], own["sys_id"], data_source)
        everything_exists = not any(_would_insert(i) for i in items)
        if everything_exists and not definition["update_matched"]:
            return _match_only_write(snow, resource, definition, payload, response, own["sys_id"], origin)
    return _commit(snow, resource, definition, payload, data_source, origin)


def _finish(snow, resource, definition, sys_id, origin, status, text, payload, response, notes=None):
    """Store the CI on the resource, add server relationships and build the result."""
    _store_ci(snow, resource, definition["class"], sys_id, origin)
    relationships, warnings = [], list(notes or [])
    if definition["servers"]:
        relationships, more = _server_relationships(snow, resource, sys_id, definition["servers"]["relation"])
        warnings += more
    message = text + _relationship_note(relationships) + "".join(f" Warning: {w}" for w in warnings)
    return _result(status, message, definition, sys_id, payload, response, relationships, warnings)


def _match_only_write(snow, resource, definition, payload, response, sys_id, origin=ORIGIN_MATCHED):
    """The CI exists and update_matched is false: record it on the resource, write nothing to the CI."""
    text = f"Matched {_describe(payload, 0)} (sys_id {sys_id}); nothing was written to the CI."
    return _finish(snow, resource, definition, sys_id, origin, "matched", text, payload, response)


def _commit_warnings(items, response, payload):
    """Everything in a commit response other than item 0 that ServiceNow refused, as warning texts."""
    notes = ["ServiceNow IRE did not write " + line for line in failed_item_lines(items[1:], payload)]
    try:
        notes += ["ServiceNow IRE did not record the " + line for line in relation_problems(response, payload)]
    except snr.ServiceNowError as err:
        notes.append(str(err))
    return notes


def _commit(snow, resource, definition, payload, data_source, origin=ORIGIN_CREATED):
    """
    IRE commits item by item, not atomically: item 0 can be written while a
    parent fails. Item 0 is therefore stored on the resource before anything
    else is judged; failures of other items and relations come back as warnings.
    """
    response = _ire(snow, IRE_PATH, payload, data_source)
    items = read_items(response, payload)
    own = items[0]
    own_lines = failed_item_lines([own], payload)
    if own_lines:
        raise snr.ServiceNowError("ServiceNow IRE commit refused the payload. " + " | ".join(own_lines))
    if not own["sys_id"]:
        raise snr.ServiceNowError(f"ServiceNow IRE returned no sys_id for {_describe(payload, 0)}.")
    created = own["operation"] == OP_INSERT
    _store_ci(snow, resource, definition["class"], own["sys_id"], ORIGIN_CREATED if created else origin)
    if created:
        status, verb = "created", "Created"
    elif own["operation"] in OP_UPDATES:
        status, verb = "updated", "Matched and updated"
    else:
        status, verb = "matched", "Matched"
    text = f"{verb} {_describe(payload, 0)} (sys_id {own['sys_id']})."
    notes = _commit_warnings(items, response, payload)
    final_origin = ORIGIN_CREATED if created else origin
    return _finish(snow, resource, definition, own["sys_id"], final_origin, status, text, payload, response, notes)


def resolve_ci(snow, obj, create=True, job=None):
    """
    sys_id of the CI for a Server (found through servicenow_requests) or a
    Resource (the stored sys_id, else registered now when create is true).
    Returns None when there is none.
    """
    if hasattr(obj, "hostname"):
        return snow.find_server_ci(obj)
    stored = _stored(obj, CF_CI_SYS_ID)
    if stored:
        return stored
    if not create:
        return None
    outcome = ensure_resource_ci(snow, obj, job=job)
    return outcome["sys_id"] or None
