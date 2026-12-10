# Azure Kubernetes Service

Creates an AKS cluster in an Azure environment the ordering group can use. The cluster follows Microsoft's baseline for a shared cluster: system-assigned managed identity, AKS-managed Microsoft Entra ID with Azure RBAC for Kubernetes authorization, Azure CNI Overlay with the Cilium dataplane and network policy engine, automatic Kubernetes upgrades on the chosen channel, and weekly node image updates, with the OIDC issuer, workload identity and the disk, file and snapshot CSI drivers turned on. The build registers the cluster in CloudBolt as a Kubernetes container orchestrator with its own environment and records each node pool as an AKS Node Pool sub-resource. Day-2 actions manage node pools, the cluster's Kubernetes version, whether the cluster runs, the default baseline, namespace landing zones, and the CloudBolt groups that may order namespaces on the cluster. A recurring job stops and starts clusters on their CloudBolt power schedule.

## Contents
| Role | ID | Name |
|---|---|---|
| Build | OHK-x13tmam0 | AKS Cluster Build |
| Build | OHK-8mtfn5x1 | Install StormForge Agent (shared by the EKS, AKS and GKE blueprints) |
| Teardown | OHK-27oemiwb | AKS Cluster Teardown |
| Teardown | OHK-vdr6oo2z | Remove from StormForge (shared by the EKS, AKS and GKE blueprints) |
| Discovery | OHK-uof2rcaa | AKS Cluster Discovery |
| Shared module | SHM-ptvp0km4 | azure_aks |
| Recurring job | [RJB-2h5qb0s0](../../recurring_jobs/RJB-2h5qb0s0/) | Stop and Start AKS Clusters on Power Schedule (plugin OHK-yxx17o6h) |
| Shared module | SHM-2fd3bhsz | stormforge |
| Day-2 action | RSA-wxd1o7s8 | Add AKS Node Pool (hook OHK-b7poza8x) |
| Day-2 action | RSA-v9717mtc | List AKS Node Pools (hook OHK-0fp008gh) |
| Day-2 action | RSA-ehxck39g | Scale AKS Node Pool (hook OHK-80c4ibdb) |
| Day-2 action | RSA-zt8khwrw | Set AKS Node Pool Power Schedule Policy (hook OHK-tz1cb4ix) |
| Day-2 action | RSA-wsre115s | Upgrade AKS Node Pool (hook OHK-t0j1w09c) |
| Day-2 action | RSA-j4f98ti1 | Delete AKS Node Pool (hook OHK-czexzrl1) |
| Day-2 action | RSA-gp2aywcz | Upgrade AKS Version (hook OHK-ojf2vvq1) |
| Day-2 action | RSA-rvo0g9lq | Start or Stop AKS Cluster (hook OHK-wyzawt23) |
| Day-2 action | RSA-nekzwaoz | Apply AKS Cluster Baseline (hook OHK-b1iilcrm) |
| Day-2 action | RSA-jttbwkm5 | Create AKS Namespace (hook OHK-kb4pv2yq, shared module SHM-cozv547n) |
| Day-2 action | RSA-my8fifei | Manage AKS Cluster Groups (hook OHK-yzmq0kzu) |
| Day-2 action | RSA-76jmctg6 | Install or Upgrade StormForge Agent (hook OHK-kxxla7cn) |
| Day-2 action | RSA-d3y9kiq0 | Set StormForge Cluster Defaults (hook OHK-nq6rrjxm) |
| Options hook | HPA-qb0w86mi | Generate options for 'Expiration Date' (hook OHK-cfciy0fo) |
| UI extension | [XUI-nr5iiu60](../../extensions/XUI-nr5iiu60/) | Azure AKS Cluster tabs (Cluster, Node pools, Workloads, Groups) |

Order form: Cluster Name, Environment, Resource Group, Kubernetes Version, System Node Size, System Node Count, Pricing Tier, Automatic Upgrade (required), and Autoscale Maximum, Private Cluster, Cluster Admin Entra Groups, Entitled CloudBolt Groups, Expiration Date (optional).

## Prerequisites
- An Azure resource handler with at least one environment. Resource Group lists the environment's resource groups and System Node Size its Node Size options (B-series sizes are left out; Microsoft requires at least 4 vCPUs for system pools). The order form lists environments, not handlers.
- The handler's service principal needs Contributor (or Azure Kubernetes Service Contributor) on the resource groups it deploys into, and Microsoft.ContainerService read on the subscription for discovery. Start or Stop AKS Cluster and the power schedule job also need `Microsoft.ContainerService/managedClusters/stop/action` and `Microsoft.ContainerService/managedClusters/start/action`, and Apply AKS Cluster Baseline needs `Microsoft.ContainerService/managedClusters/write`, which the Contributor and Azure Kubernetes Service Contributor roles include. Namespace access grants additionally need permission to create role assignments (User Access Administrator or Role Based Access Control Administrator) on the clusters; see the AKS Namespace blueprint ([BP-dogqi827](../BP-dogqi827/)).
- The appliance reaches the cluster's API server over HTTPS. A private cluster is created as asked, but CloudBolt can only manage its Kubernetes objects when the appliance can resolve and route to the private endpoint.

## Setup
1. Sync the repo, then restart CloudBolt: every plugin here imports the `azure_aks` shared module, which running processes cache.
2. Entitle the ordering groups to the Azure environments. `any_group_can_deploy` is true, so every group may order the blueprint itself.
3. Choose who may order namespaces on a cluster with Entitled CloudBolt Groups on the order form, or later on the cluster's Groups tab (Manage AKS Cluster Groups); no environment administrator is needed. Both change the groups of the cluster's `Resource-<cluster> Environment#<region>` environment. On an appliance that restricts new environments, that environment starts in the Unassigned group, and no group sees the cluster until groups are entitled or all groups are allowed.
4. For StormForge, add the `StormForge` connection info as [docs/stormforge-agent-setup.md](../../docs/stormforge-agent-setup.md) describes. Without it, StormForge is not enabled: the build skips the agent install and says where to find these steps.

## Notes
- Kubernetes Version lists the generally available minor versions AKS offers in the environment's region (`kubernetesVersions`), newest first, with AKS's default preselected; AKS installs the latest patch of the chosen minor version.
- The system node pool is named `systempool`. When Autoscale Maximum is greater than System Node Count, the cluster autoscaler runs between the two. Add User node pools for workloads with Add AKS Node Pool.
- Local accounts stay enabled: CloudBolt reaches the API server with the cluster's admin credential (`listClusterAdminCredential`), using its client certificate and verifying the server against the cluster CA. Disabling local accounts on the cluster breaks the orchestrator. Cluster Admin Entra Groups become `aadProfile.adminGroupObjectIDs`.
- Creation takes 5 to 10 minutes; the job follows the operation Azure returns.
- Node pools are AKS Node Pool sub-resources of the cluster. Every node pool action reads the pools from Azure, so stale sub-resources never block an action; List AKS Node Pools refreshes the sub-resources and the cluster's details.
- Upgrade AKS Version offers the versions in the cluster's upgrade profile. "Control plane and all node pools" upgrades the control plane, then each pool; "Control plane only" is refused while an automatic upgrade channel is set, as AKS requires. Upgrade AKS Node Pool then moves a pool to the control plane's version or to the latest node image.
- AKS manages add-on versions itself, so there is no counterpart to the EKS Update Add-on action; the Cluster tab lists the add-ons and cluster extensions with their state.
- Manage AKS Cluster Groups adds or removes groups on the cluster's environment, or removes them all (Allow all groups). An environment with no groups is unconstrained: every group may order namespaces on the cluster. Removing the last group has the same effect; CloudBolt's Unassigned placeholder is never put back. Subgroups inherit the environment, the environment's history records each change, and namespaces already ordered keep their own environments.
- Create AKS Namespace is the platform-admin path to a namespace landing zone: it builds the namespace exactly as the AKS Namespace blueprint ([BP-dogqi827](../BP-dogqi827/)) does and files it as a resource of that blueprint owned by the chosen group.
- Teardown refuses while namespace landing zones remain on the cluster, naming them and their groups. It then deletes the cluster (AKS removes its node pools and node resource group), the CloudBolt orchestrator and its environments, and the node pool sub-resources.
- Discovery returns every AKS cluster in each Azure handler's subscription, matched by Azure resource ID, and CloudBolt's sync adopts new ones into the `Unassigned` group, refreshes the ones it tracks, reactivates Historical ones, and recovers a cluster whose build failed after Azure created it. It also refreshes the node pools of tracked clusters (a new cluster's pools follow on the next discovery or with List AKS Node Pools) and registers or refreshes each running cluster's orchestrator; stopped clusters keep their existing orchestrator credentials. A cluster whose build is still running is skipped.
- Discovery decides what to retire, so leave the blueprint's `auto_historical_resources` off. A tracked cluster or node pool is marked Historical only when its handler was read, it is missing from the listing, and Azure answers a GET of its resource ID with not found (`ResourceNotFound`, `NotFound`, `ParentResourceNotFound`, or `ResourceGroupNotFound`); a retired cluster's node pools go with it. A handler, cluster, or call that fails retires nothing, and a resource found again is set back to Active. Retiring a cluster leaves its orchestrator and environments in place.
- Expiration Date defaults to 7 days out. Nothing in this blueprint acts on it.
- After the cluster build, Install StormForge Agent installs the StormForge agent with Helm in a short-lived Job and registers the cluster with StormForge; a problem is only a warning. Install or Upgrade StormForge Agent retries, upgrades or reinstalls it, and teardown removes the cluster from StormForge after deleting it. See [docs/stormforge-agent-setup.md](../../docs/stormforge-agent-setup.md).

## Default baseline
The EKS blueprint installs default add-ons. AKS needs no installs: most of the same set is a property of the cluster or runs on every cluster. The build sends the settings in the create request, and Apply AKS Cluster Baseline turns on whichever are missing on a cluster built earlier or adopted by discovery, then lists each row with its state.

| EKS default | AKS | How the blueprint sets it |
|---|---|---|
| vpc-cni, kube-proxy | Azure CNI Overlay; Cilium replaces kube-proxy | Network profile in the create request (`networkDataplane` Cilium) |
| coredns | CoreDNS, managed by AKS | Nothing to set |
| metrics-server | Metrics Server, managed by AKS | Nothing to set |
| eks-pod-identity-agent | OIDC issuer and workload identity | `oidcIssuerProfile` and `securityProfile.workloadIdentity` in the create request; the action turns them on later |
| aws-ebs-csi-driver | Azure Disk, Azure Files and snapshot CSI drivers | `storageProfile` disk, file and snapshot controller set to enabled; the action turns them on later |
| gp3 default StorageClass | The built-in `default` StorageClass (Standard SSD) that AKS creates and reconciles | Not created: the build and the action read which class is marked default through the cluster's API and record it as Default StorageClass |
| eks-node-monitoring-agent | Node problem detector (AKS Linux extension) and node auto-repair | Built in on Linux nodes; nothing to set |

Turning on the OIDC issuer of an existing cluster restarts its API server briefly and cannot be undone (https://learn.microsoft.com/en-us/azure/aks/use-oidc-issuer). A default StorageClass that cannot be read, for example because CloudBolt cannot reach the API server, is a note in the build and a warning in the action, never a failure.

Not installed, because they are paid or opt-in: Container Insights and managed Prometheus, Key Vault Secrets Provider, application routing, KEDA, Vertical Pod Autoscaler, Image Cleaner, Azure Policy, Defender for Containers, cost analysis, Azure Backup, Istio and the Blob CSI driver.

## Power schedule
Set the schedule on the order form's optional Power Schedule, or afterwards on the cluster's Power Schedule tab (CloudBolt's power schedule: on and off times in one time zone). An ordered schedule is saved on the new cluster as its own power schedule; if the order finishes within 60 minutes after a scheduled off time, the cluster stops on the next run. The recurring job Stop and Start AKS Clusters on Power Schedule runs every 15 minutes: at a scheduled off it stops the cluster, at the next scheduled on it starts it. A change is applied only when its scheduled time passed within the last 60 minutes, so a schedule saved after the off time waits for the next one. A cluster started by hand during off hours stays up until the next scheduled off; one stopped by hand is started at the next scheduled on. Start or Stop AKS Cluster does it on demand.

A node pool can be set to Always on with Set AKS Node Pool Power Schedule Policy, or when it is added. When at least one User pool is always on, a scheduled off keeps the cluster running and stops only the User pools that follow the schedule; the next on starts them. System pools cannot be stopped and stay up in that mode, and an always-on System pool does not switch to it by itself, so on AKS keeping something up needs an always-on User pool (and the System pool then stays up with it). A pool made always on while the schedule has it stopped starts at once when the cluster runs; while the whole cluster is stopped the change applies at the next scheduled off. A cluster with node auto-provisioning cannot stop node pools.

While a cluster is stopped, AKS takes only start and delete on it: the day-2 actions that change the cluster refuse and say so, the Kubernetes API (the Workloads tab, namespace workloads, StormForge) cannot be reached, and nothing in it runs. Node pool counts keep their last known values, and the sizes saved before the stop show what the cluster returns with.

Limits from Microsoft (https://learn.microsoft.com/en-us/azure/aks/start-stop-cluster):
- A cluster with node auto-provisioning cannot be stopped; the job reports it by name.
- A stopped cluster's state is kept for 12 months; after that it cannot be recovered.
- Wait 15 to 30 minutes between a stop and a start.
- The API server address may change on start; CloudBolt registers it again. Standalone pods are not restored.
- Stopping drains every node, so pod disruption budgets slow it, and a webhook that rejects the stop makes it fail.

## Deleting a cluster
Teardown deletes the cluster, and AKS deletes its node resource group with everything in it: disks behind volume claims, load balancers and public IPs that Services created, and the nodes' own resources (https://learn.microsoft.com/en-us/azure/aks/faq). No extra cleanup is run. What survives is anything outside the node resource group: a disk created in another resource group (a StorageClass with a `resourceGroup` parameter, or a statically created disk), a public IP brought from another resource group, and anything moved out of the node resource group beforehand. A stopped cluster can be deleted as it is, unless it still hosts namespace landing zones: those are deleted first, which needs the cluster running, so start it before deleting them.
