# Red Hat OpenShift on AWS Cluster (XUI)

Adds two tabs for Red Hat OpenShift Service on AWS (ROSA Classic) clusters discovered by the Red Hat OpenShift on AWS Cluster blueprint ([BP-cxdjsgis](../../blueprints/BP-cxdjsgis/)). It is the OpenShift counterpart of the power schedule tab in the Google GKE Cluster extension ([XUI-8egdz3e9](../XUI-8egdz3e9/)).

- **Machine Pools** (cluster resources, type `openshift_cluster`): one summary card with the cluster state, OpenShift version, region, API URL, a link to the web console, and whether an OpenShift Virtualization resource handler is linked to the cluster. A warning appears when none is: virtual machines cannot be stopped before a machine pool is scaled down until a handler for the cluster is added and discovery runs. Below it, the **Machine pools** table lists every active machine pool with its instance type, node count, autoscaling, zones, status (running, scaled to zero, or a change in progress), whether a schedule is set, and next scheduled change; each pool name links to the pool's resource page, and a pencil on each row edits the pool's power schedule and returns to this tab (not shown for the default worker pool or an autoscaled pool).
- **Power Schedule** (machine pool resources, type `openshift_machine_pool`): the pool's weekly schedule in the same summary CloudBolt's own Power Schedule tab draws (that tab is hidden on a resource without servers, so this one replaces it), with a pencil that opens CloudBolt's edit dialog. A status card shows the state (running, scaled to zero, stopping, or starting), when the last change was applied, the next change in the schedule's time zone, the node count saved for the next start, and the hours on and off per week. **Virtual machines to start again** lists the namespace, name, and run strategy of each machine stopped by the last scale-down. A warning appears when a schedule is set but the recurring job **Scale OpenShift Machine Pools on Power Schedule** ([RJB-8faytshv](../../recurring_jobs/RJB-8faytshv/)) is missing or disabled. **Start or stop** opens the **Start or Stop OpenShift Machine Pool** action ([RSA-tjvzdwz6](../../resource_actions/RSA-tjvzdwz6/)) for the pool.

Both tabs read CloudBolt's own records only; nothing is requested from Red Hat when a page loads, so the figures are as fresh as the last discovery or schedule run.

## Prerequisites
- CloudBolt 8.6 or later.
- The `rosa_machine_pools` shared module ([SHM-rqbeibxt](../../shared_modules/SHM-rqbeibxt/)) synced to the same CloudBolt. Without it the Machine Pools panel shows an alert and the Power Schedule panel shows the schedule only.
- Cluster resources of type `openshift_cluster` and machine pool resources of type `openshift_machine_pool`, created by the blueprint's discovery.

## Setup
1. Sync the repository, then restart the web server (`systemctl restart httpd` on the appliance): the extension adds URL paths, which CloudBolt loads only at startup, and Admin > Extensions flags it with the same reminder. Confirm the extension is enabled there. The restart also loads a changed shared module, which web processes cache.
2. Sync the blueprint as well, so its management action exists: the **Start or stop** button is hidden when the action is missing from the blueprint or the viewer may not run it.

## Notes
- The Power Schedule tab needs the recurring job enabled under Admin > Recurring Jobs, or the schedule is shown but never applied. It reuses CloudBolt's permissions: the tab shows with `resource.view_power_schedule` on the pool and the pencil with `resource.manage_power_schedule`. It is not shown on a resource that has servers, where CloudBolt's own tab takes its place.
- Viewing needs `resource.view` on the resource. The button appears only when `resource_action_permitted` allows the action for the viewer, and the job runs as the viewer; an action that requires approval creates an order instead.
- On CloudBolt 2026.1.73 or later, Machine Pools takes the place of Sub-Resources on a cluster; on older versions it follows the built-in tabs.
- Panels load asynchronously. Styling follows CloudBolt's own order and resource pages (theme tokens, Bootstrap 5, Bootstrap Icons) so Branded Themes and dark mode apply.
