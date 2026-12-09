# Manage JupyterHub

Plugin behind the Manage JupyterHub action ([RSA-1ccrpg7a](../../resource_actions/RSA-1ccrpg7a/)) on EKS clusters. See that README for what it does, prerequisites and the air-gap image list.

## Contents
| Role | ID | Name |
|---|---|---|
| Plugin | OHK-wo1bpehb | Manage JupyterHub |
| Shared module | SHM-2fd3bhsz | Runs Helm in a Job (`run_helm`, also used for StormForge) |
| Shared module | SHM-sihzp1eu | Hub client, sizes and profile list |
| Shared module | SHM-ma9iytan | EKS add-ons: Pod Identity agent, EBS CSI driver, gp3 StorageClass |
| Shared modules | SHM-sa5yqm9j, SHM-uj1izdsm | AWS access and subnets of the cluster |

## Notes
- The chart version is the `CHART_VERSION` constant. JupyterHub 6 changes the start-server request body, so update SHM-sihzp1eu before raising it.
- The IAM role `CloudBoltEbsCsiDriverRole` has the managed policy `AmazonEBSCSIDriverPolicyV2` and trusts `pods.eks.amazonaws.com`.
- Shared-module code is cached by CloudBolt processes: restart them after syncing.
