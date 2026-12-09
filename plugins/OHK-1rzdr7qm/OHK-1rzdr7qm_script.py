"""
Build item of the AWS EKS blueprint (BP-r5apcf7e): install the default EKS
managed add-ons (vpc-cni, coredns, kube-proxy, eks-pod-identity-agent,
aws-ebs-csi-driver, metrics-server, eks-node-monitoring-agent) on the new
cluster, then make sure the gp3 StorageClass exists.

Runs after Create Node Group with continue on failure. A problem is returned as
a warning so the order still completes; Install AWS EKS Cluster Add-ons
(RSA-cndywtma) retries it. All of the work is in shared_modules/SHM-ma9iytan
(eks_addons).

Entry point: run(job, resource, **kwargs) -> (status, output_msg, error_msg)
"""

from shared_modules import eks_addons


def run(job, resource=None, **kwargs):
    return eks_addons.run_install_step(job, resource, kwargs, adopt_networking=True)
