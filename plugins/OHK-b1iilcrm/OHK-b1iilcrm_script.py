"""
Day-2 action for the Azure Kubernetes Service blueprint: Apply AKS Cluster
Baseline.

Turns on the baseline settings a cluster lacks, the same ones a new cluster
is built with: the OIDC issuer, workload identity, and the Azure Disk, Azure
Files and snapshot CSI drivers. It is for a cluster built before the baseline
existed or adopted by discovery. Turning on the OIDC issuer of an existing
cluster restarts the API server briefly and cannot be undone; the other
settings can be switched off again later in Azure.

It then reads which StorageClass the cluster marks as default and records it,
and lists every baseline row. CoreDNS, Metrics Server, node problem detector
and node auto-repair are AKS managed and need no setting. AKS takes no change
on a stopped cluster, so the action refuses one and says how to start it.
  https://learn.microsoft.com/en-us/rest/api/aks/managed-clusters/create-or-update
  https://learn.microsoft.com/en-us/azure/aks/use-oidc-issuer
  https://learn.microsoft.com/en-us/azure/aks/workload-identity-deploy-cluster
  https://learn.microsoft.com/en-us/azure/aks/csi-storage-drivers
"""

from common.methods import set_progress
from shared_modules.azure_aks import (
    AKSError,
    apply_baseline,
    baseline_missing,
    baseline_rows,
    cluster_for_resource,
    require_running,
    stamp_cluster,
    stamp_default_storage_class,
)
from utilities.logger import ThreadLogger

logger = ThreadLogger(__name__)


def run(job, resource, **kwargs):
    try:
        cluster = cluster_for_resource(resource)
        require_running(resource, cluster)
        turned_on, cluster_json = apply_baseline(cluster)
    except AKSError as exc:
        logger.exception("Applying the AKS baseline failed")
        return "FAILURE", "", str(exc)

    # The update can take minutes; stamp_cluster saves the Resource, so reload it first.
    try:
        resource.refresh_from_db()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not reload %s before recording its state: %s", resource, exc)
    stamp_cluster(resource, cluster_json)
    storage_class = stamp_default_storage_class(resource)

    lines = [
        f"{row['label']}: {row['state']}. {row['detail']}"
        for row in baseline_rows(cluster_json, resource)
    ]
    for line in lines:
        set_progress(line)
    headline = (
        f"Cluster '{cluster.name}': turned on {', '.join(turned_on)}."
        if turned_on else f"Cluster '{cluster.name}' already has the baseline settings."
    )
    output = "\n".join([headline] + lines)

    problems = []
    still_off = baseline_missing(cluster_json)
    if still_off:
        problems.append(f"AKS did not report these settings as on: {', '.join(still_off)}.")
    if storage_class is None:
        problems.append(
            "The default StorageClass could not be read, or none is marked default. Check that CloudBolt "
            "can reach the cluster's API server, then run this action again."
        )
    if problems:
        return "WARNING", output, " ".join(problems)
    return "SUCCESS", output, ""
