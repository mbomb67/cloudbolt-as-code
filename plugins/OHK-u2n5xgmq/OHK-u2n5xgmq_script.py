"""
CloudBolt day-2 resource action: Apply GKE Cluster Baseline.

Runs on a Google Kubernetes Engine cluster resource. Verifies the baseline
(workload pool, persistent disk CSI driver, HTTP load balancing, horizontal Pod
autoscaling, node auto-repair, the default StorageClass) and closes any gap; a
setting already in effect is left alone. All of the work is in
shared_modules/SHM-h95djet7 (gke_baseline), the same code the Apply GKE Cluster
Baseline build item runs.

Action Inputs:
  - gke_baseline_update_pools (BOOL, optional): also move existing node pools
    still on the Compute Engine metadata server to the GKE metadata server,
    which can disrupt running workloads.

Entry point: run(job, resource, **kwargs) -> (status, output_msg, error_msg)
"""

from shared_modules import gke_baseline


def run(job, resource=None, **kwargs):
    update_pools = "{{ gke_baseline_update_pools }}".strip().lower() in ("true", "1", "yes", "on")
    return gke_baseline.run_baseline_step(job, resource, kwargs, update_pools=update_pools)
