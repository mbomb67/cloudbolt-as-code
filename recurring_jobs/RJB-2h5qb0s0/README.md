# Stop and Start AKS Clusters on Power Schedule

Recurring job that makes an Azure AKS cluster follow CloudBolt's power schedule. At a scheduled off time it stops the cluster, or only the node pools that follow the schedule when a User pool is always on; at the next scheduled on time it starts them again.

## Contents
| Role | ID | Name |
|---|---|---|
| Plugin | OHK-yxx17o6h | Stop and Start AKS Clusters on Power Schedule |
| Shared module | SHM-ptvp0km4 | azure_aks (`start_power_schedule`, `finish_power_schedules`) |

Schedule: `0,15,30,45 * * * *` (every 15 minutes). `allow_parallel_jobs` is false.

## Setup
1. The job imports enabled and has no inputs. Set the schedule on the order form when the cluster is ordered, or afterwards on the cluster resource's Power Schedule tab with CloudBolt's own power schedule dialog (on and off times, one time zone).
2. Give the account CloudBolt uses for the subscription the Azure permissions `Microsoft.ContainerService/managedClusters/stop/action` and `Microsoft.ContainerService/managedClusters/start/action`, plus read on the cluster and its node pools.

## Notes
- Acts once per scheduled transition. A change is applied when its scheduled time passed within the last 60 minutes and has not been applied yet, so a missed run or an Azure error is retried on the next run. A schedule saved at 5:30 PM with a 5:00 PM off stops the cluster on the next run; saved after 6:00 PM it waits for the next day.
- Node pool policy: each AKS Node Pool has a policy, Follow cluster schedule (the default, also when unset) or Always on, set with Set AKS Node Pool Power Schedule Policy (RSA-zt8khwrw) or when adding a pool. When every pool follows, an off stops the whole cluster. When at least one User pool is always on, the cluster keeps running and the job stops only the User pools that follow, one at a time (`aks_schedule_state` is `pools_off`, `pools_stopping` or `pools_starting`); the next on starts the pools it stopped. System pools cannot be stopped, so they stay up in that mode, and an Always on System pool does not switch modes: on AKS, keeping something up needs an always-on User pool.
- A pool made Always on while the schedule has it stopped is started on the next run if the cluster runs. While the whole cluster is stopped a policy change takes effect at the next scheduled off. A pool operation still running at the end of the run is followed up on the next one; AKS runs one operation per pool, so pools are changed one after another.
- A cluster with node auto-provisioning cannot stop node pools, so a scheduled off that would stop pools is reported as an error and skipped. Stopped pools are recorded in `aks_schedule_saved_sizes` (`stopped: true`). See https://learn.microsoft.com/en-us/azure/aks/start-stop-nodepools.
- A manual start stays until the next scheduled off. A manual stop is undone by the next scheduled on.
- A schedule with only off times stops the cluster and never starts it; one with only on times never stops it.
- Every due cluster's request is sent first, then one shared wait (8 minutes) covers them all. A cluster still stopping or starting is followed up on the next run, even when its 60 minutes have passed.
- The job reads the cluster from Azure each time, so a cluster already in the wanted state is only recorded. Before a stop it saves the node pool sizes (`aks_schedule_saved_sizes`); the cluster returns with them.
- State lives in the cluster's `aks_schedule_state`, `aks_schedule_last_applied` and `aks_schedule_saved_sizes` parameters. A cluster Azure refuses to stop is reported by name and retried while the transition is inside the 60 minutes; there is no scale-down fallback.
- Limits from Microsoft: a cluster with node auto-provisioning cannot be stopped; a stopped cluster's state is kept for 12 months; wait 15 to 30 minutes between a stop and a start; only start and delete work on a stopped cluster; the API server address may change on start (the job registers it again); standalone pods are not restored. See https://learn.microsoft.com/en-us/azure/aks/start-stop-cluster.
- Microsoft states that a stopped cluster does not accrue charges. What stays billed in the node resource group, such as disks, public IPs and load balancers, is not documented.
