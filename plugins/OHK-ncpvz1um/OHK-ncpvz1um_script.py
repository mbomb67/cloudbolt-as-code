"""
Discovery plugin for the Red Hat OpenShift on AWS Cluster blueprint: returns
one dictionary per ROSA Classic cluster that Red Hat OpenShift Cluster Manager
(OCM) lists for the connection, plus one per machine pool of the clusters
CloudBolt already tracks, and CloudBolt's discovery sync creates, updates or
reactivates the matching resources from them (servicecatalog/models.py,
ServiceBlueprint.sync_resources). The plugin never creates resources or
parameters itself.

Clusters and machine pools are matched by their OCM href, so a cluster of the
same name in another account is never confused with it. New clusters land in
the Unassigned group; their machine pools are recorded on the next discovery,
since a machine pool dictionary names its cluster's resource as its parent.
The OpenShift Virtualization resource handler that reaches the cluster's API
is found by its API address and recorded as rosa_rh_id when one matches.

The schedule state parameters of a machine pool (rosa_schedule_*) belong to
the power schedule and are never part of a dictionary, so discovery cannot
overwrite them.

Retirement is the plugin's call; the blueprint's auto_historical_resources
stays off. When the connection or the cluster listing fails the plugin raises,
so the sync fails and changes nothing. A cluster is never retired: Red Hat
answers 404 for a cluster the credential can no longer see, so a lost role
would look like a deleted cluster. A tracked Active cluster the listing did not
return is returned by identifier alone, with its machine pools, and the
progress log says its CloudBolt record can be deleted by hand. A tracked Active
machine pool is marked Historical only when its cluster's machine pool listing
succeeded in this run, the pool is missing from it, and a GET of its own stored
href answers that it does not exist (OCMClient.exists); the dictionary then
carries lifecycle HISTORICAL. Anything else returns the identifier alone, which
changes nothing. A cluster CloudBolt does not track yet is adopted only once
its state is ready. The sync reactivates a Historical resource when it is found
again.
  GET /api/clusters_mgmt/v1/clusters
  https://github.com/openshift-online/ocm-api-model/blob/main/model/clusters_mgmt/v1/clusters_resource.model
  GET /api/clusters_mgmt/v1/clusters/{id}/machine_pools
  https://github.com/openshift-online/ocm-api-model/blob/main/model/clusters_mgmt/v1/machine_pools_resource.model
"""

from common.methods import set_progress
from shared_modules.rosa_machine_pools import (
    OCMClient,
    RESOURCE_IDENTIFIER,
    RosaError,
    cluster_values,
    find_handler,
    pool_resource_type,
    pool_values,
)
from utilities.logger import ThreadLogger

logger = ThreadLogger(__name__)

# Lifecycle a resource has while its CloudBolt build runs. This blueprint has
# no build, so it only guards against a resource another process is creating.
BUILDING = "PROV"

# Parameters the power schedule owns; discovery never sets them.
SCHEDULE_PREFIX = "rosa_schedule_"


def _key(href):
    return str(href or "").strip()


def _known_resources(blueprint):
    """The blueprint's resources by OCM href: {key: resource}, an active
    resource winning over others with the same href."""
    known = {}
    if blueprint is None:
        return known
    for resource in blueprint.resource_set.all().order_by("id"):
        key = _key(resource.get_cf_values_as_dict().get(RESOURCE_IDENTIFIER))
        if key and (key not in known or resource.lifecycle == "ACTIVE"):
            known[key] = resource
    return known


def _stored_href(resource):
    """The href exactly as the resource stores it, which the sync matches on."""
    return resource.get_cf_values_as_dict().get(RESOURCE_IDENTIFIER)


def _untouched(resource):
    """A dictionary that matches the resource and changes nothing."""
    return {RESOURCE_IDENTIFIER: _stored_href(resource)}


def _retired(resource):
    """A dictionary that marks the resource Historical."""
    return {RESOURCE_IDENTIFIER: _stored_href(resource), "lifecycle": "HISTORICAL"}


def _confirmed_gone(ocm, resource):
    """True only when OCM answers 404 for the resource's stored href."""
    try:
        return ocm.exists(_stored_href(resource)) is False
    except RosaError as exc:
        logger.info("Could not confirm whether %s still exists: %s", resource, exc)
        return False


def _without_none(values):
    return {k: v for k, v in values.items() if v not in (None, "")}


def cluster_dict(item, resource):
    """The values the sync sets on a cluster's resource. ``resource`` is the
    resource already tracking the cluster, if any."""
    values = cluster_values(item)
    values.update({
        "name": item.get("name"),
        RESOURCE_IDENTIFIER: item.get("href"),
    })
    handler = find_handler((item.get("api") or {}).get("url"))
    if handler is not None:
        values["rosa_rh_id"] = str(handler.id)
    if resource is not None:
        values[RESOURCE_IDENTIFIER] = _stored_href(resource)
    return _without_none(values)


def pool_dict(pool, cluster_resource, record):
    """The values the sync sets on a machine pool's OpenShift Machine Pool
    sub-resource, creating it under the cluster's resource when ``record`` is
    None. The schedule state is never included."""
    values = {k: v for k, v in pool_values(pool).items() if not k.startswith(SCHEDULE_PREFIX)}
    values.update({
        "name": pool.get("id"),
        RESOURCE_IDENTIFIER: pool.get("href"),
        "resource_type": pool_resource_type(),
        "parent_resource": cluster_resource,
        "group": cluster_resource.group,
    })
    if cluster_resource.owner is not None:
        values["owner"] = cluster_resource.owner
    if record is not None:
        values[RESOURCE_IDENTIFIER] = _stored_href(record)
    return _without_none(values)


def _pool_records(cluster_resource, known):
    """The cluster's active machine pool records by href."""
    return {
        key: resource for key, resource in known.items()
        if resource.parent_resource_id == cluster_resource.id and resource.lifecycle == "ACTIVE"
    }


def discover_resources(**kwargs):
    known = _known_resources(kwargs.get("blueprint"))

    # A connection or listing failure raises on purpose: the sync fails and
    # changes nothing, so nothing is retired on a guess.
    ocm = OCMClient.from_connection()
    clusters = ocm.list_clusters()
    set_progress(f"Red Hat OpenShift Cluster Manager: {len(clusters)} ROSA Classic cluster(s).")

    discovered = []
    returned = set()

    for item in clusters:
        key = _key(item.get("href"))
        if not key or key in returned:
            continue
        returned.add(key)
        name = item.get("name")
        resource = known.get(key)
        records = _pool_records(resource, known) if resource is not None else {}
        if resource is not None and resource.lifecycle == BUILDING:
            set_progress(f"Skipping '{name}': CloudBolt is still creating its resource.")
            discovered.extend(_untouched(r) for r in records.values())
            continue
        if resource is None and item.get("state") != "ready":
            set_progress(f"Skipping '{name}': its state is '{item.get('state')}'; the next discovery adopts it once it is ready.")
            continue
        discovered.append(cluster_dict(item, resource))
        if resource is None or resource.lifecycle != "ACTIVE":
            continue

        # Machine pools of a cluster CloudBolt already tracks.
        try:
            pools = ocm.list_machine_pools(item.get("id"))
        except RosaError as exc:
            set_progress(f"Machine pools of '{name}' could not be read; their records are left as they are: {exc}")
            discovered.extend(_untouched(r) for r in records.values())
            continue
        listed = set()
        for pool in pools:
            pool_key = _key(pool.get("href"))
            if not pool_key:
                continue
            listed.add(pool_key)
            discovered.append(pool_dict(pool, resource, records.get(pool_key)))
        for pool_key, record in records.items():
            if pool_key in listed:
                continue
            if _confirmed_gone(ocm, record):
                set_progress(f"Machine pool '{record.name}' of '{name}' no longer exists; marking it Historical.")
                discovered.append(_retired(record))
            else:
                discovered.append(_untouched(record))

    # Tracked Active clusters the listing did not return are never retired.
    for key, resource in known.items():
        if resource.lifecycle != "ACTIVE" or key in returned or resource.parent_resource_id:
            continue
        pools = list(_pool_records(resource, known).values())
        set_progress(f"ROSA cluster '{resource.name}' was not returned by Red Hat OpenShift Cluster Manager. "
                     "Its record is left as it is; if the cluster is gone, delete the record in CloudBolt "
                     "(deleting only removes the record).")
        discovered.append(_untouched(resource))
        discovered.extend(_untouched(r) for r in pools)

    return discovered
