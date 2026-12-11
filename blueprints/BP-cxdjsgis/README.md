# Red Hat OpenShift on AWS Cluster

Discovers Red Hat OpenShift Service on AWS (ROSA Classic) clusters through Red Hat OpenShift Cluster Manager and records each as an OpenShift Cluster resource, with its machine pools as OpenShift Machine Pool sub-resources. A machine pool can be stopped and started on demand or on a CloudBolt power schedule: its OpenShift Virtualization VMs are stopped first, the pool is scaled to zero nodes, and on the way back the pool is scaled up and the same VMs are started again. The blueprint is discovery only: it has no build or teardown, and it cannot be ordered. Deleting the resource in CloudBolt removes only the record, never the cluster.

## Contents
| Role | ID | Name |
|---|---|---|
| Discovery | OHK-ncpvz1um | ROSA Cluster Discovery |
| Day-2 action | RSA-tjvzdwz6 | Start or Stop OpenShift Machine Pool (hook OHK-169diyux, display condition OHK-j5dxku89) |
| Shared module | SHM-rqbeibxt | rosa_machine_pools |
| Recurring job | RJB-8faytshv | Scale OpenShift Machine Pools on Power Schedule (in the package) |
| UI extension | XUI-9slb2t4t | Red Hat OpenShift on AWS Cluster (in the package) |

## Setup
1. Create a Connection Info named `Red Hat OpenShift Cluster Manager`. Username is a Red Hat service account client ID and password its client secret; or leave the username empty and put an offline token in the password. The identity needs the Machine pool editor role on the cluster.
2. An OpenShift Virtualization resource handler for the cluster must exist so its VMs can be stopped and started. Its account must read machines in `openshift-machine-api`, nodes, and virtual machine instances cluster-wide, and patch virtual machines.
3. Run discovery twice. The first run adds the cluster, the second its machine pools.
4. Move the cluster to the group whose users should manage it.
5. Set a power schedule on a machine pool from its Power Schedule tab.

## Notes
- ROSA Classic only for now; hosted control plane (HCP) clusters are not listed.
- Discovery never removes a cluster record by itself, and adopts a new cluster only when it is ready. Delete the record of a cluster that is gone; a machine pool that is gone is marked Historical.
- A machine pool with autoscaling is not scheduled; turn autoscaling off for the pool first.
- The default worker pool cannot go to zero and Red Hat refuses it.
- Containers on the node are rescheduled by Kubernetes and do not move back when the pool returns.
- A manual start stays up until the next scheduled off.
- Red Hat ended cluster hibernation and does not support stopping EC2 instances directly, which is why the pool is scaled. See https://access.redhat.com/articles/7012966.
