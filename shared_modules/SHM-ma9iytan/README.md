# eks_addons

Shared module for EKS clusters built or discovered by [BP-r5apcf7e](../../blueprints/BP-r5apcf7e/). Import it as `from shared_modules import eks_addons`.

## Contents
| Function | What it does |
|---|---|
| `install_default_addons(resource, adopt_networking=True, progress=None)` | Installs `DEFAULT_ADDONS`; returns `(installed, failed)` |
| `run_install_step(job, resource, kwargs, adopt_networking=True)` | Plug-in body for the build item and the action; SUCCESS or WARNING, never FAILURE |
| `ensure_ebs_csi(resource, progress=None)`, `ensure_storage_class(kube, progress=None)` | Pod Identity agent, EBS CSI driver and role, `gp3` StorageClass (used by Manage JupyterHub) |
| `addon_overview(resource)` | `name`, `state` (managed, self-managed, missing), `version`, `status` per add-on; never raises |
| `cluster_ebs_volumes(resource)` | `(deletable, kept)` EBS volumes behind the cluster's PersistentVolumes |
| `delete_ebs_volumes(resource, volumes, progress=None)` | Deletes volumes through EC2; returns `(deleted, failed)` |

## Notes
- Versions come from `DescribeAddonVersions` for the cluster's Kubernetes version; the newest is chosen by comparing the numbers in the version string. If AWS lists none, the add-on is created without a version.
- With `adopt_networking` off, `vpc-cni`, `coredns` and `kube-proxy` that are still self-managed are skipped. On, they are created with `resolveConflicts=OVERWRITE`, which resets their settings to the EKS defaults.
- `cluster_ebs_volumes` returns as deletable only volumes Kubernetes itself would delete: provisioned dynamically by `ebs.csi.aws.com` or in-tree `aws-ebs`, reclaim policy Delete.
- Shared-module code is cached by CloudBolt processes: restart them after syncing.
