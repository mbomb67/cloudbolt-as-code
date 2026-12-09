# Manage JupyterHub

Day-2 action on the AWS EKS cluster blueprint ([BP-r5apcf7e](../../blueprints/BP-r5apcf7e/)). Install or upgrade puts a JupyterHub (Zero to JupyterHub chart 4.4.5, JupyterHub 5.5.5) on the cluster behind an internal load balancer and registers it with CloudBolt so the Notebook Workspace blueprint can order workspaces from it. Uninstall removes it.

## Contents
| Role | ID | Name |
|---|---|---|
| Plugin | OHK-wo1bpehb | Manage JupyterHub |
| Shared modules | SHM-2fd3bhsz, SHM-sihzp1eu, SHM-ma9iytan, SHM-sa5yqm9j, SHM-uj1izdsm | Helm in a Job, hub client, EKS add-ons, EKS helpers |

Inputs: Operation (Install or upgrade, Uninstall) and TLS Secret Name (optional).

## What Install or upgrade does
1. Reads the cluster: Ready nodes and their zones, GPUs, the EBS CSI driver, StorageClasses, the AWS Load Balancer Controller.
2. Installs the `aws-ebs-csi-driver` EKS add-on with EKS Pod Identity when the driver is missing (it also ensures the `eks-pod-identity-agent` add-on and an IAM role named `CloudBoltEbsCsiDriverRole`).
3. Creates the `gp3` StorageClass when missing, and makes it the default only when the cluster has none.
4. Runs Helm in the cluster (release and namespace `jupyterhub`). Notebook pods stay in the zone with the most nodes, because EBS volumes belong to one zone. The GPU size is offered only when GPU nodes exist in that zone.
5. Waits for the internal load balancer, stores the hub's generated service token in a connection info named `JupyterHub <cluster name>` with the label `jupyterhub`, and sets `notebook_hub_connection`, `notebook_hub_sizes` and `notebook_hub_namespace` on the cluster's environment.
6. Checks that CloudBolt can reach the hub, then records `jupyterhub_url` and `jupyterhub_version` on the cluster.

With a TLS Secret Name the proxy serves HTTPS on 443 from that `kubernetes.io/tls` Secret, which must already exist in the `jupyterhub` namespace. CloudBolt and browsers reach the hub at the load balancer's hostname, so the certificate must cover that name (or point a DNS name at the load balancer and change the ConnectionInfo's IP/Hostname to it), and CloudBolt must trust its CA.

## Uninstall
Refuses while active Notebook Workspace resources use the hub. Otherwise it removes the Helm release, the volume claims and the namespace, confirms the load balancer service is gone, and removes the environment parameters and the connection info. It leaves the EBS CSI add-on and the `gp3` StorageClass.

Deleting the cluster without running Uninstall first leaves the load balancer behind in AWS.

## Prerequisites
- Cluster admin through the cluster's CloudBolt container orchestrator.
- The cluster's AWS handler can call `iam:GetRole`, `iam:CreateRole`, `iam:TagRole`, `iam:UpdateAssumeRolePolicy`, `iam:AttachRolePolicy`, `iam:PassRole`, `eks:DescribeCluster`, `eks:DescribeAddon`, `eks:DescribeAddonVersions`, `eks:CreateAddon` and `eks:CreatePodIdentityAssociation` (only needed when the EBS CSI driver is missing; clusters built by the AWS EKS blueprint already have it).
- The load balancer is internal: CloudBolt needs a network route to the cluster's subnets.
- Outbound access from the cluster to `hub.jupyter.org`, `quay.io` and `registry.k8s.io`, unless you mirror them. Helm uses the image already used by the StormForge content, or the `stormforge_helm_image` environment parameter.

## Images for an air-gapped cluster
- `quay.io/jupyterhub/k8s-hub:4.4.5`
- `quay.io/jupyterhub/configurable-http-proxy:5.4.0`
- `quay.io/jupyterhub/k8s-singleuser-sample:4.4.5`
- `quay.io/jupyterhub/k8s-network-tools:4.4.5`
- `quay.io/jupyterhub/k8s-image-awaiter:4.4.5`
- `registry.k8s.io/kube-scheduler:v1.30.14`
- `registry.k8s.io/pause:3.10.1`
- `docker.io/traefik:v3.6.12` and `quay.io/jupyterhub/k8s-secret-sync:4.4.5`, only for Let's Encrypt (not used here)
