# Scale AWS EKS Node Groups on Power Schedule

Recurring job that makes an AWS EKS cluster follow CloudBolt's power schedule. At a scheduled off time it scales every managed node group of the cluster to zero nodes, except those whose power schedule policy is Always on; at the next scheduled on time it restores the sizes it saved.

## Contents
| Role | ID | Name |
|---|---|---|
| Plugin | OHK-rbpqlnrs | Scale AWS EKS Node Groups on Power Schedule |
| Shared module | SHM-uj1izdsm | eks_nodegroups (`apply_power_schedule`) |
| Shared module | SHM-tcmqzxko | power_schedule_savings (the savings ledger) |

Schedule: `0,15,30,45 * * * *` (every 15 minutes). `allow_parallel_jobs` is false.

## Setup
1. The job imports enabled. Set the schedule on the order form when the cluster is ordered, or afterwards on the cluster resource's Power Schedule tab with CloudBolt's own power schedule dialog (on and off times, one time zone).
2. Give the account CloudBolt uses for the cluster these AWS permissions: `eks:ListNodegroups`, `eks:DescribeNodegroup`, `eks:UpdateNodegroupConfig`, `eks:DescribeUpdate`. To price what the schedule saves, also `pricing:GetProducts` and, for Spot node groups, `ec2:DescribeSpotPriceHistory`; without them the schedule still runs and the savings show node-hours without an amount.

## Notes
- Acts once per scheduled transition. A change is applied when its scheduled time passed within the last 60 minutes and has not been applied yet, so a missed run or an AWS error is retried on the next run, and a manual scale-up after the on time stays until the next off. A schedule saved at 5:30 PM with a 5:00 PM off scales down on the next run; saved after 6:00 PM it waits for the next day.
- A schedule with only off times scales down and never restores; one with only on times never scales down.
- Off saves each running node group's minimum and desired size, then sets both to 0 (maximum unchanged). Node groups already at 0 are skipped. On restores the saved sizes (desired capped at the current maximum) for node groups now at 0; node groups with nothing saved are left alone.
- A node group set to Always on (action Set AWS EKS Nodegroup Power Schedule Policy, stored on its `eks_nodegroup` sub-resource) is never scaled down and has no saved size; the job log names the node groups it left running. Every run, due or not, for every cluster that has a power schedule, also restores an Always-on node group that still has a saved size and sits at 0 (a policy change made while it was held), then drops the saved size.
- Every due cluster's node group updates are issued first, then one shared wait (8 minutes) covers them all; an update still running is checked again on the next run.
- State lives in the cluster's `eks_schedule_state`, `eks_schedule_last_applied` and `eks_schedule_saved_sizes` parameters. The stamp is written only after every node group succeeded; a node group with an update in progress is reported and retried.
- Each window a node group spends at zero is recorded in the cluster's `eks_schedule_savings` parameter, from when EKS reports the scale to zero done until the restore is requested, with the node count and the hourly price of a node at that moment. The AWS EKS Cluster extension's Power Schedule tab draws it ([XUI-8a1jocmr](../../extensions/XUI-8a1jocmr/)). AWS can take about 15 more minutes to terminate the nodes, so a window slightly overstates the time off. A node group scaled up by hand during the window is not counted, and recording never fails a scheduled change.
- Only clusters whose resource is Active are scheduled; one left in Provision Failed is skipped until it is set back to Active.
- After an off, AWS cordons and drains the nodes before it terminates them. In testing they were still listed 12 minutes later, so allow about 15 minutes to reach zero nodes.
- Pods owned by controllers (Deployments, StatefulSets, DaemonSets) come back when the nodes return. Standalone pods and running jobs do not.
- While nodes are off, the EKS control plane, EBS volumes and load balancers keep billing.
- The stock Auto-power control resources job only powers servers; this job is the engine for the cluster itself.
