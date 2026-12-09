# gke_baseline

Shared module for GKE clusters built or discovered by the Google Kubernetes Engine blueprint, built on [SHM-4yw92b8x](../SHM-4yw92b8x/) (`gcp_gke`). Import it as `from shared_modules import gke_baseline`.

## Contents
| Function | What it does |
|---|---|
| `baseline_overview(resource, cluster_json=None, pools=None, kube=True)` | One row per baseline item: `key`, `name`, `state` (ok, managed, attention, unknown), `detail`, `fixable`; never raises |
| `apply_baseline(resource, update_pools=False, progress=None)` | Closes the gaps; returns `(applied, failed, notes)` |
| `run_baseline_step(job, resource, kwargs, update_pools=False)` | Plug-in body for the build item and the action; SUCCESS or WARNING, never FAILURE |
| `delete_load_balancer_services(resource, progress=None)` | Deletes type LoadBalancer Services and waits; returns `(deleted, failed, addresses)` |
| `leftover_forwarding_rules(resource, addresses)` | Names of forwarding rules still using those addresses; reports only |
| `cluster_disks(resource)` | `(deletable, kept)` persistent disks behind the cluster's PersistentVolumes |
| `delete_disks(resource, disks, progress=None)` | Deletes disks after the cluster is gone, each only when its own metadata proves the claim created it; returns `(deleted, failed)` |

## Baseline
| Item | GKE |
|---|---|
| Networking, kube-proxy | Managed by GKE (Dataplane V2 replaces kube-proxy). Dataplane V2 can only be chosen when a cluster is created; the build sets it. Reported only. |
| Cluster DNS | Managed by GKE. NodeLocal DNSCache is shown but never changed, because changing it recreates nodes. |
| Workload Identity Federation | Cluster workload pool `PROJECT.svc.id.goog` and the GKE metadata server on every node pool. Both can be set later; moving an existing node pool can disrupt workloads. |
| Persistent disk CSI driver, default StorageClass | Driver enabled; `standard-rwo` is the default. |
| Metrics server | Managed by GKE; checked, never installed. |
| Node health | Node problem detector is built into the node images; auto-repair on every pool. |
| HTTP load balancing, horizontal Pod autoscaling | Enabled. |

## Notes
- ClusterUpdate takes one field per request, so each cluster setting is a separate waited update.
- Node pools are moved to the GKE metadata server only when asked (`update_pools`); the update sends each pool's current version and image type, which the node pool update requires.
- `cluster_disks` returns as deletable only disks Kubernetes itself would delete: reclaim policy Delete and provisioned dynamically. GKE keeps disks when a cluster is deleted. `delete_disks` runs after the cluster is deleted and deletes a disk only when it is in the cluster's project, is attached to nothing, and its description names the PersistentVolume and claim (the JSON the CSI driver writes).
- The Kubernetes API answers only while the cluster runs and is reachable from CloudBolt: use `delete_load_balancer_services` and `cluster_disks` before the cluster is deleted.
- Google Cloud permissions: `roles/container.admin` for the cluster, node pools and the Kubernetes API; `roles/compute.storageAdmin` (or `compute.disks.get` and `compute.disks.delete`) for disk cleanup; `compute.forwardingRules.list` and `compute.globalForwardingRules.list` (for example `roles/compute.viewer`) for the leftover forwarding rule check.
- Shared-module code is cached by CloudBolt processes: restart them after syncing.
