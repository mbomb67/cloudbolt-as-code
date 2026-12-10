# Scale GKE Node Pools on Power Schedule

Recurring job that makes a Google Kubernetes Engine cluster follow CloudBolt's power schedule. At a scheduled off time it resizes every node pool of the cluster to zero nodes, except pools set to Always on; at the next scheduled on time it restores the sizes it saved.

## Contents
| Role | ID | Name |
|---|---|---|
| Plugin | OHK-k5dwomc6 | Scale GKE Node Pools on Power Schedule |
| Shared module | SHM-afng2znd | gke_power_schedule (`apply_power_schedule`) |
| Shared module | SHM-4yw92b8x | gcp_gke (GKE calls) |
| Shared module | SHM-uvuwh2u4 | cluster_power_schedule (the node pool policy) |

Schedule: `0,15,30,45 * * * *` (every 15 minutes). `allow_parallel_jobs` is false.

## Setup
1. The job imports enabled. Set the schedule on the cluster resource with CloudBolt's own power schedule dialog (on and off times, one time zone).
2. Give the Google Cloud account behind the GCP resource handler these permissions: `container.clusters.get`, `container.clusters.update` (node pool resize and autoscaling), `container.operations.get`, and `compute.instanceGroupManagers.get` (to read each pool's current size). `roles/container.admin` or `roles/container.clusterAdmin` plus `roles/compute.viewer` cover them.

## Notes
- Acts once per scheduled transition. A change is applied when its scheduled time passed within the last 60 minutes and has not been applied yet, so a missed run or a GKE error is retried on the next run, and a manual scale-up after the on time stays until the next off. A schedule saved at 5:30 PM with a 5:00 PM off scales down on the next run; saved after 6:00 PM it waits for the next day.
- A schedule with only off times scales down and never restores; one with only on times never scales down.
- GKE counts nodes per zone: a pool in a regional cluster runs the chosen number in each zone. Off saves each running pool's nodes per zone, its total, and its autoscaling settings, then resizes it to 0. Pools already at 0 with autoscaling off are skipped. On restores the saved nodes per zone for pools now at 0; pools with nothing saved are left alone.
- Google says not to combine the cluster autoscaler with a manual resize, so off turns a pool's autoscaling off before the resize and on turns it back on, with the saved limits, after the restore.
- A node pool whose GKE Node Pool sub-resource has the policy Always on (set with Set GKE Node Pool Power Schedule Policy or Add GKE Node Pool; no policy means Follow cluster schedule) is never scaled down: nothing is saved for it, its autoscaling is left alone, and the job log names it. On every run, an Always on pool the schedule still holds at zero is restored at once and its saved entry dropped, so switching a pool to Always on during an off period takes effect within 15 minutes (the action itself restores it immediately).
- Clusters with node auto-provisioning are not supported: it would create new node pools after the scale to zero. The job reports an error and changes nothing.
- Every due cluster's changes are issued first, then one shared wait (8 minutes) covers them all. GKE runs one operation per node pool at a time, so a pool that is busy (an upgrade, a repair) is retried; one still changing at the deadline is checked again on the next run.
- State lives in the cluster's `gke_schedule_state`, `gke_schedule_last_applied` and `gke_schedule_saved_sizes` parameters. The stamp is written only after every node pool succeeded.
- At zero nodes the system Pods (DNS, metrics) stay Pending. Pods owned by controllers (Deployments, StatefulSets, DaemonSets) come back when the nodes return. Standalone pods and running jobs do not.
- While nodes are off, the GKE cluster management fee, persistent disks, load balancers and reserved IP addresses keep billing; only the node compute stops.
- Scale GKE Node Pool on a pool the schedule holds at zero goes ahead, and the size chosen replaces the one the schedule saved. The schedule scales the pool to zero again at its next off time.
- The stock Auto-power control resources job only powers servers; this job is the engine for the cluster itself.
