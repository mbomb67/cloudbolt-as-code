# Apply AKS Cluster Baseline

Day-2 action on the Azure Kubernetes Service blueprint ([BP-20q58q9z](../../blueprints/BP-20q58q9z/)). Turns on the baseline settings the cluster lacks: the OIDC issuer, workload identity, and the Azure Disk, Azure Files and snapshot CSI drivers. New clusters are built with them; use this action on a cluster built earlier or adopted by discovery. It then reads the cluster's default StorageClass, records it, and lists every baseline row with its state.

## Contents
| Role | ID | Name |
|---|---|---|
| Plugin | [OHK-b1iilcrm](../../plugins/OHK-b1iilcrm/) | Apply AKS Cluster Baseline |
| Shared module | [SHM-ptvp0km4](../../shared_modules/SHM-ptvp0km4/) | azure_aks (`apply_baseline`, `baseline_rows`) |

The action has no inputs.

## Notes
- Turning on the OIDC issuer of an existing cluster restarts its API server briefly and cannot be undone (https://learn.microsoft.com/en-us/azure/aks/use-oidc-issuer). The other settings are not touched when they are already on, and the Blob CSI driver is left as it is.
- Nothing is created in the cluster. AKS creates its built-in StorageClasses and reconciles them, so the action only reads which one is marked default.
- The job ends with a warning when the default StorageClass could not be read (CloudBolt cannot reach the API server) or none is marked default. The settings are still applied; run the action again once the API server is reachable.
- AKS takes no change on a stopped cluster, so the action refuses one and points to Start or Stop AKS Cluster.
- The update is a read and write of the whole cluster, so the service principal needs `Microsoft.ContainerService/managedClusters/write`.
