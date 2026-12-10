# Start or Stop OpenShift Machine Pool

Day-2 action on the Red Hat OpenShift on AWS Cluster blueprint ([BP-cxdjsgis](../../blueprints/BP-cxdjsgis/)), shown only on OpenShift Machine Pool resources. Stop stops the OpenShift Virtualization VMs on the pool's nodes, saves them, and scales the pool to zero nodes. Start scales the pool back up and starts the same VMs again.

## Contents
| Role | ID | Name |
|---|---|---|
| Plugin | [OHK-169diyux](../../plugins/OHK-169diyux/) | Start or Stop OpenShift Machine Pool |
| Display condition | [OHK-j5dxku89](../../plugins/OHK-j5dxku89/) | Show on OpenShift Machine Pools |
| Shared module | [SHM-rqbeibxt](../../shared_modules/SHM-rqbeibxt/) | rosa_machine_pools (`run_transition`) |

Inputs: Operation (Start or Stop; opens on Start when the pool is recorded as off, stopping or failed to start) and Nodes (nodes to run when starting, ignored on stop; an entered value wins over the saved size, empty uses the saved size, or 1 when nothing was saved).

## Notes
- A machine pool on bare metal hosts takes 15 to 25 minutes to come back. The action waits up to 40 minutes; if the change is still going, the result is a warning and the recurring job finishes it.
- With a power schedule on the pool, a start by hand stays until the next scheduled off, and a stop by hand is undone at the next scheduled on.
- The default worker pool cannot go to zero, and a pool with autoscaling is refused.
- Containers on the node are rescheduled by Kubernetes and do not move back.
