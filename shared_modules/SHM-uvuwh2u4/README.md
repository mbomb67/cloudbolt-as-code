# cluster_power_schedule

Cloud-neutral shared module for the Kubernetes cluster blueprints (AWS EKS today). Import it as `from shared_modules import cluster_power_schedule`.

## Contents
| Function | What it does |
|---|---|
| `apply_ordered_power_schedule(resource, progress=None)` | Turns the `power_schedule` value ordered with a cluster into the resource's own power schedule; returns a one-line summary for the job log, or `""` when none was ordered. Never raises. |

## Notes
- Servers convert the order form's `power_schedule` value during provisioning; nothing does that for a resource, so a build plugin calls this once the cluster exists.
- The value is read from the resource, saved with the platform's `save_power_schedule_from_times`, then removed from the resource, as the server path does. A history event records it.
- The recurring job for the cluster type (for example RJB-fjj1ufiu for EKS) applies the schedule.
- On any error it returns "The ordered power schedule was not applied: ..." and the schedule can be set on the Power Schedule tab.
- Shared-module code is cached by CloudBolt processes: restart them after syncing.
