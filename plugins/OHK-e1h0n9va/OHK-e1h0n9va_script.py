"""
CloudBolt day-2 resource action: Install AWS EKS Cluster Add-ons.

Runs on an AWS EKS cluster resource (BP-r5apcf7e). Installs every default EKS
managed add-on the cluster does not have yet, at the newest version AWS lists
for the cluster's Kubernetes version; add-ons that are already managed are left
alone. All of the work is in shared_modules/SHM-ma9iytan (eks_addons), the same
code the Install Cluster Add-ons build item runs.

Action Inputs:
  - adopt_networking (BOOL, optional): also convert the self-managed vpc-cni,
    coredns and kube-proxy to managed add-ons, which resets their settings to
    the EKS defaults.

Entry point: run(job, resource, **kwargs) -> (status, output_msg, error_msg)
"""

from shared_modules import eks_addons


def run(job, resource=None, **kwargs):
    adopt = "{{ adopt_networking }}".strip().lower() in ("true", "1", "yes", "on")
    return eks_addons.run_install_step(job, resource, kwargs, adopt_networking=adopt)
