"""
Teardown plugin for the Google Kubernetes Engine blueprint.

Deletes the cluster's type LoadBalancer Services, lists its persistent disks,
deletes the GKE cluster (GKE deletes its node pools and nodes with it), deletes
the disks the cluster provisioned (GKE retains them), then removes the
Kubernetes container orchestrator and per-cluster Environment CloudBolt
registered for it, and the GKE Node Pool sub-resources.

The Services and disks are read through the Kubernetes API, which needs the
cluster running and the orchestrator's credentials: the KubeClient must be used
before cluster.delete() and before delete_orchestrator. A Service, disk or
forwarding rule that cannot be handled never fails the teardown: the item ends
with a warning that names what was left in Google Cloud. A failed cluster
delete still returns FAILURE and then no disk is deleted.

Namespace landing zones (GKE Namespace blueprint) are sub-resources of the
cluster owned by their teams. Deleting the cluster would take them all down,
so the teardown refuses while any remain; a FAILURE from this teardown item
stops the Delete before CloudBolt touches the sub-resources.
  https://cloud.google.com/kubernetes-engine/docs/reference/rest/v1/projects.locations.clusters/delete
"""

from common.methods import set_progress
from shared_modules.gcp_gke import (
    NODE_POOL_RESOURCE_TYPE,
    GKEError,
    active_namespaces,
    cluster_for_resource,
    delete_orchestrator,
    pool_sub_resources,
)
from utilities.logger import ThreadLogger

logger = ThreadLogger(__name__)


def node_pool_teardown(resource):
    """Deleting a GKE Node Pool sub-resource in CloudBolt.

    Node pool sub-resources carry the cluster's blueprint, so CloudBolt runs
    this teardown for them too. The record goes only when its pool no longer
    exists in GKE (or its cluster is gone); a live pool is deleted with the
    cluster's Delete GKE Node Pool action, which keeps the last pool.
    """
    pool_name = resource.get_cf_values_as_dict().get("gke_pool_name") or resource.name
    parent = resource.parent_resource
    if parent is None or not parent.get_cf_values_as_dict().get("gke_cluster_name"):
        return "SUCCESS", f"Removed node pool record '{pool_name}'; it belongs to no GKE cluster.", ""
    try:
        cluster = cluster_for_resource(parent)
        live = cluster.get(allow_404=True) is not None and cluster.get_pool(pool_name, allow_404=True) is not None
    except GKEError as exc:
        return "FAILURE", "", f"Could not check node pool '{pool_name}' in GKE: {exc}"
    if live:
        return ("FAILURE", "", f"Node pool '{pool_name}' still runs in GKE cluster '{cluster.name}'. Delete it with "
                f"the cluster's Delete GKE Node Pool action instead.")
    return "SUCCESS", f"Removed the record of node pool '{pool_name}', which GKE no longer has.", ""


def _baseline():
    from shared_modules import gke_baseline  # imported here so a missing module only produces a warning

    return gke_baseline


def delete_load_balancers(resource, warnings):
    """Delete the type LoadBalancer Services while the cluster still runs; returns (names deleted, addresses).

    GKE only attempts to delete load balancer resources with the cluster.
    https://cloud.google.com/kubernetes-engine/docs/how-to/deleting-a-cluster
    """
    try:
        deleted, failed, addresses = _baseline().delete_load_balancer_services(resource, progress=set_progress)
    except Exception as err:  # noqa: BLE001 - the teardown goes on without them
        logger.exception("Could not remove the cluster's load balancer Services")
        warnings.append(
            "The cluster's Services could not be listed, so load balancers it created may be left in Google Cloud "
            f"({err}). Look for forwarding rules and backend services of the cluster under Network services > "
            "Load balancing in the Google Cloud console."
        )
        return [], []
    if failed:
        warnings.append(
            "These Services' load balancers may be left in Google Cloud: "
            + "; ".join(f"{name} ({reason})" for name, reason in failed.items())
            + ". Delete them under Network services > Load balancing in the Google Cloud console."
        )
    return deleted, addresses


def list_disks(resource, warnings):
    """(deletable, kept) persistent disks of the cluster's PersistentVolumes; empty when they cannot be read.

    GKE retains persistent disks when a cluster is deleted, so they are listed through the Kubernetes API first.
    https://cloud.google.com/kubernetes-engine/docs/concepts/persistent-volumes#persistent-storage-cluster-deletion
    """
    try:
        return _baseline().cluster_disks(resource)
    except Exception as err:  # noqa: BLE001 - the teardown goes on without them
        logger.exception("Could not list the cluster's persistent disks")
        warnings.append(
            "The cluster's persistent disks could not be listed, so any disks it provisioned were not deleted "
            f"({err}). Look for them under Compute Engine > Disks in the Google Cloud console."
        )
        return [], []


def delete_disks(resource, disks, warnings):
    """Delete the disks the cluster provisioned once it is gone; returns the names deleted."""
    if not disks:
        return []
    set_progress(f"Deleting {len(disks)} persistent disk(s) the cluster provisioned")
    try:
        deleted, failed = _baseline().delete_disks(resource, disks, progress=set_progress)
    except Exception as err:  # noqa: BLE001
        logger.exception("Deleting the cluster's persistent disks failed")
        warnings.append(
            f"The cluster's persistent disks were not deleted ({err}). Look for them under Compute Engine > Disks "
            "in the Google Cloud console."
        )
        return []
    if failed:
        warnings.append(
            "These persistent disks were left behind: "
            + "; ".join(f"{name} ({reason})" for name, reason in failed.items())
            + ". Delete them under Compute Engine > Disks in the Google Cloud console."
        )
    return deleted


def check_forwarding_rules(resource, addresses, warnings):
    """Report forwarding rules that still use a deleted Service's address; never deletes one."""
    if not addresses:
        return
    try:
        rules = _baseline().leftover_forwarding_rules(resource, addresses)
    except Exception:  # noqa: BLE001
        logger.exception("Could not look for leftover forwarding rules")
        return
    if rules:
        warnings.append(
            "These forwarding rules still use the load balancer addresses of the deleted Services: "
            + ", ".join(rules)
            + ". Delete them, and the backend services and health checks behind them, under Network services > "
            "Load balancing in the Google Cloud console."
        )


def run(job, *args, **kwargs):
    resource = kwargs.get("resource") or (kwargs.get("resources").first() if kwargs.get("resources") else None)
    if resource is None:
        return "SUCCESS", "No resource was supplied.", ""
    if getattr(resource.resource_type, "name", "") == NODE_POOL_RESOURCE_TYPE:
        return node_pool_teardown(resource)

    namespaces = active_namespaces(resource)
    if namespaces.exists():
        listing = ", ".join(
            f"{ns.name} ({ns.group.name if ns.group else 'no group'})" for ns in namespaces[:10]
        )
        more = f" and {namespaces.count() - 10} more" if namespaces.count() > 10 else ""
        return (
            "FAILURE",
            "",
            f"Cluster {resource.name} still hosts {namespaces.count()} namespace landing zone(s): "
            f"{listing}{more}. Delete those namespace resources first, then delete the cluster.",
        )

    values = resource.get_cf_values_as_dict()
    cluster = None
    if not all(values.get(key) for key in ("gke_cluster_name", "gke_project_id", "gke_location")):
        set_progress(f"'{resource.name}' records no GKE cluster; removing it from CloudBolt only.")
    else:
        # A cluster that is recorded but cannot be reached (handler gone or
        # failing) stops the teardown, so CloudBolt never forgets a live cluster.
        try:
            cluster = cluster_for_resource(resource)
        except GKEError as exc:
            return "FAILURE", "", f"Could not reach GKE cluster '{values.get('gke_cluster_name')}': {exc}"

    warnings = []
    deleted_services, deleted_disks, kept_disks, addresses = [], [], [], []
    disks = []
    if cluster is not None:
        # A cluster GKE no longer has answers no Kubernetes call; its Services and disks cannot be listed, and that
        # is not worth a warning. A failed read is treated as a live cluster.
        try:
            live = cluster.get(allow_404=True) is not None
        except GKEError:
            live = True
        if live:
            # The Kubernetes API answers, and the controller removes load balancers, only while the cluster runs,
            # and it needs the orchestrator's credentials, which delete_orchestrator removes below.
            deleted_services, addresses = delete_load_balancers(resource, warnings)
            disks, kept_disks = list_disks(resource, warnings)

        set_progress(f"Deleting GKE cluster '{cluster.name}' in {cluster.location} (project {cluster.project})...")
        try:
            existed = cluster.delete()
        except GKEError as exc:
            logger.exception("GKE delete failed")
            note = ""
            if deleted_services:
                note = (" The cluster is still there, but these load balancer Services were already deleted and "
                        "must be created again if it stays: " + ", ".join(deleted_services) + ".")
            return "FAILURE", "", f"GKE could not delete '{cluster.name}': {exc}{note}"
        set_progress(f"GKE cluster '{cluster.name}' {'deleted' if existed else 'was already gone'}.")

        # The disks are detached once the cluster is gone.
        deleted_disks = delete_disks(resource, disks, warnings)
        check_forwarding_rules(resource, addresses, warnings)

    set_progress(delete_orchestrator(resource))
    pools = pool_sub_resources(resource)
    removed = pools.count()  # delete() would also count the rows it cascades to
    pools.delete()
    if removed:
        set_progress(f"Removed {removed} GKE Node Pool sub-resource(s).")

    if cluster is None:
        return "SUCCESS", f"Removed '{resource.name}' from CloudBolt; it recorded no GKE cluster to delete.", ""
    output = f"GKE cluster '{resource.name}' deleted."
    if deleted_services:
        output += " Deleted load balancer Service(s): " + ", ".join(deleted_services) + "."
    if deleted_disks:
        output += f" Deleted {len(deleted_disks)} persistent disk(s)."
    if kept_disks:
        output += " Kept on purpose: " + ", ".join(f"{d['disk']} ({d['reason']})" for d in kept_disks) + "."
    if warnings:
        return "WARNING", output, " ".join(warnings)
    return "SUCCESS", output, ""
