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

def run(job, resource=None, **kwargs):
    # The cluster is already built here, and a FAILURE from a build item fails the whole order, so
    # nothing may escape as an exception: a missing or broken shared module is a warning too.
    try:
        from shared_modules import eks_addons

        return eks_addons.run_install_step(job, resource, kwargs, adopt_networking=True)
    except Exception as exc:  # noqa: BLE001
        return (
            "WARNING",
            "",
            f"The cluster add-ons were not installed: {exc}. Run Install AWS EKS Cluster Add-ons on the cluster to try again.",
        )
