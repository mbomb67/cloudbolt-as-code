# Scale OpenShift Machine Pools on Power Schedule

Recurring job that makes an OpenShift machine pool of a ROSA Classic cluster follow CloudBolt's power schedule. At a scheduled off time it stops the OpenShift Virtualization VMs on the pool's nodes, saves them and the pool's node count, and scales the pool to zero nodes; at the next scheduled on time it scales the pool back and starts the same VMs again.

## Contents
| Role | ID | Name |
|---|---|---|
| Plugin | OHK-ellx76iz | Scale OpenShift Machine Pools on Power Schedule |
| Shared module | SHM-rqbeibxt | rosa_machine_pools (`scheduled_pools`, `apply_schedules`) |

Schedule: `0,15,30,45 * * * *` (every 15 minutes). `allow_parallel_jobs` is false.

## Setup
1. The job imports enabled. Set the schedule on the machine pool resource from its Power Schedule tab.
2. Needs the setup of [BP-cxdjsgis](../../blueprints/BP-cxdjsgis/): the Red Hat OpenShift Cluster Manager connection and an OpenShift Virtualization resource handler for the cluster.

## Notes
- Acts once per scheduled transition. A change is applied when its scheduled time passed within the last 60 minutes and has not been applied yet, so a missed run or an error is retried on the next run, and a manual start after the on time stays until the next off.
- A pool with only off times scales down and never restores; one with only on times never scales down.
- A pool still stopping or starting at the end of a run (8 minutes) continues on the next run. A manual Start or Stop on the pool replaces a change the job had under way.
- A pool with autoscaling is reported as an error and left alone. A node with a virtual machine that no VirtualMachine owns is refused, so the pool is not scaled.
- The stock Auto-power control resources job only powers servers; this job is the engine for the machine pool itself.
