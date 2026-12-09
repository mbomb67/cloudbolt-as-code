"""
Build item of the Google Kubernetes Engine blueprint: verify the cluster
baseline on the new cluster (workload pool and GKE metadata server, persistent
disk CSI driver, HTTP load balancing, horizontal Pod autoscaling, node
auto-repair, the default StorageClass) and close any gap.

Runs after the node pool is built with continue on failure. A problem is
returned as a warning so the order still completes; Apply GKE Cluster Baseline
(RSA-laab6zzf) retries it. All of the work is in shared_modules/SHM-h95djet7
(gke_baseline).

Entry point: run(job, resource, **kwargs) -> (status, output_msg, error_msg)
"""


def run(job, resource=None, **kwargs):
    # The cluster is already built here, and a FAILURE from a build item fails the whole order, so
    # nothing may escape as an exception: a missing or broken shared module is a warning too.
    try:
        from shared_modules import gke_baseline

        return gke_baseline.run_baseline_step(job, resource, kwargs)
    except Exception as exc:  # noqa: BLE001
        return (
            "WARNING",
            "",
            f"The cluster baseline was not applied: {exc}. Run Apply GKE Cluster Baseline on the cluster to try again.",
        )
