# Start or Stop AKS Cluster

Day-2 action on the Azure Kubernetes Service blueprint ([BP-20q58q9z](../../blueprints/BP-20q58q9z/)). Stops a running cluster or starts a stopped one and waits for AKS. Use it to switch a cluster off when nobody needs it, or to start one early that its power schedule stopped.

## Contents
| Role | ID | Name |
|---|---|---|
| Plugin | [OHK-wyzawt23](../../plugins/OHK-wyzawt23/) | Start or Stop AKS Cluster |
| Shared module | [SHM-ptvp0km4](../../shared_modules/SHM-ptvp0km4/) | azure_aks (`set_cluster_power`) |

Input: Operation, Start or Stop. It opens on Start when CloudBolt last recorded the cluster as Stopped, otherwise on Stop.

## Notes
- A stopped cluster keeps its state for up to 12 months; after that it cannot be recovered. It returns with its objects except standalone pods, and its API server address may change, so a start registers the cluster with CloudBolt again.
- Wait 15 to 30 minutes between a stop and a start. AKS takes only start and delete on a stopped cluster, and a cluster with node auto-provisioning cannot be stopped. See https://learn.microsoft.com/en-us/azure/aks/start-stop-cluster.
- Before a stop the action saves each node pool's size; the cluster's page shows them as what it returns with.
- With a power schedule on the cluster, a start by hand stays until the next scheduled off, and a stop by hand is undone at the next scheduled on.
- The service principal needs `Microsoft.ContainerService/managedClusters/stop/action` and `Microsoft.ContainerService/managedClusters/start/action`.
