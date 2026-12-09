# Apply GKE Cluster Baseline

Day-2 action on the Google Kubernetes Engine cluster blueprint. Verifies the cluster baseline and closes any gap: the workload pool (Workload Identity Federation for GKE), the persistent disk CSI driver, HTTP load balancing, horizontal Pod autoscaling, node auto-repair on every pool, and `standard-rwo` as the default StorageClass. A setting already in effect is left alone. GKE itself runs pod networking, cluster DNS and metrics-server; the action only reports them.

## Contents
| Role | ID | Name |
|---|---|---|
| Plugin | [OHK-u2n5xgmq](../../plugins/OHK-u2n5xgmq/) | Apply GKE Cluster Baseline |
| Shared module | [SHM-h95djet7](../../shared_modules/SHM-h95djet7/) | gke_baseline |

Input: Move node pools to the GKE metadata server (default off). Checked, node pools still on the Compute Engine metadata server are updated to the GKE metadata server, which GKE applies to the nodes and can disrupt running workloads. Left off, the job names those pools in its output.

## Notes
- Each step is independent: one failing does not stop the others. The job ends with a warning that names each failed step; run the action again to retry.
- The default StorageClass is changed only when the cluster has none or its default uses the in-tree `gce-pd` provisioner; a default someone chose is left alone. No StorageClass is created or deleted.
- The Google Cloud handler needs `roles/container.admin` (cluster, node pool and Kubernetes API access). The Kubernetes API must be reachable from CloudBolt; without it the StorageClass step is reported as failed.
- The same code runs as the Apply GKE Cluster Baseline (Build) item (OHK-7u62sky9) on new clusters.
