# Install AWS EKS Cluster Add-ons

Day-2 action on the AWS EKS cluster blueprint ([BP-r5apcf7e](../../blueprints/BP-r5apcf7e/)). Installs the default EKS managed add-ons the cluster does not have yet: `vpc-cni`, `coredns`, `kube-proxy`, `eks-pod-identity-agent`, `aws-ebs-csi-driver`, `metrics-server` and `eks-node-monitoring-agent`. Each is installed at the newest version AWS lists for the cluster's Kubernetes version. Add-ons that are already managed are left alone, never upgraded (use Update AWS EKS Add-on for that).

## Contents
| Role | ID | Name |
|---|---|---|
| Plugin | [OHK-e1h0n9va](../../plugins/OHK-e1h0n9va/) | Install AWS EKS Cluster Add-ons |
| Shared module | [SHM-ma9iytan](../../shared_modules/SHM-ma9iytan/) | eks_addons |

Input: Convert networking add-ons to managed (default off). `vpc-cni`, `coredns` and `kube-proxy` run on every cluster as self-managed copies. Checked, the action replaces them with EKS managed add-ons, which resets their settings to the EKS defaults and loses hand-made changes. Left off, they stay as they are.

## Notes
- The EBS CSI driver gets its permissions from EKS Pod Identity through the role `CloudBoltEbsCsiDriverRole`, and the action creates the `gp3` StorageClass afterwards (the default only when the cluster has none).
- One add-on failing does not stop the others, and all waits share a 20 minute limit; an add-on still not ACTIVE then is reported with its status and health issues. The job ends with a warning that names each failed add-on; run the action again to retry.
- The AWS handler needs `iam:GetRole`, `iam:CreateRole`, `iam:TagRole`, `iam:AttachRolePolicy`, `iam:PassRole` (and `iam:UpdateAssumeRolePolicy` when the role's trust policy differs), `eks:DescribeCluster`, `eks:DescribeAddonVersions`, `eks:ListAddons`, `eks:DescribeAddon`, `eks:CreateAddon` and `eks:CreatePodIdentityAssociation`. Without `eks:DescribeCluster` or `eks:DescribeAddonVersions` the add-ons are installed at AWS's default version.
- The same code runs as the Install Cluster Add-ons build item (OHK-1rzdr7qm) on new clusters, always converting the networking add-ons.
