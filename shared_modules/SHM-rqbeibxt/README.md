# rosa_machine_pools

Shared module for Red Hat OpenShift on AWS (ROSA Classic): an OpenShift Cluster Manager (OCM) client, the parameter values discovery stores, and the power schedule engine that scales a machine pool to zero nodes and back. Import it as `from shared_modules import rosa_machine_pools`.

## Contents
| Function | What it does |
|---|---|
| `OCMClient.from_connection()` | OCM client from the Connection Info `Red Hat OpenShift Cluster Manager`: service account client ID and secret, or an offline token with an empty Username |
| `cluster_values`, `pool_values`, `find_handler` | Parameter dicts for discovery; the matching OpenShift Virtualization handler by API host |
| `converge(pool, kind, progress=None, ocm=None, default_replicas=None, replicas=None)` | One non-blocking step toward `on` or `off`, decided from live state, safe to repeat; `replicas` is an explicit node count for an on |
| `run_transition(pool, kind, timeout, ..., replicas=None)` | `converge` in a loop, for the manual action |
| `scheduled_pools`, `apply_schedules(pools, now_utc, ...)` | Used by the recurring job: due boundary, or continue an unfinished change |
| `power_schedule_status(pool)` | Schedule, state, transition start, next change, saved node count and VMs, whether the job is enabled; never raises |

## Notes
- Off: running VMs on the pool's nodes are saved (`rosa_schedule_saved_vms`) and halted, then the pool is scaled to 0 and its node count saved. On: the node count is restored, and once a node is ready the saved VMs get their run strategy back.
- `stopping`/`starting` is written only after the first `converge` returned without raising, with the start time in `rosa_schedule_transition_started`. The job continues an unfinished change for 3 hours, then sets the state to `stop failed` or `start failed` and reports one error; use Start or Stop OpenShift Machine Pool to run it again. A refusal leaves the state as it was.
- Off reads the pool's Machines first: an unreadable Machine API, or no machines for a pool with nodes, is an error and nothing is scaled. Every instance must have a readable VirtualMachine owner, checked before anything is stopped. The default `worker` pool is refused; schedule an additional machine pool.
- On restores VMs only on a Ready, schedulable node with `devices.kubevirt.io/kvm` allocatable (a quantity such as `1k`) and ignores machines being deleted. The saved list is re-read before each write, so a concurrent stop is never overwritten.
- A manual start or stop stamps the schedule's latest boundary as applied, so the job does not undo it. A first call that failed after changing something still writes the `stopping`/`starting` state (`RosaError.partial`).
- Pools with autoscaling, and VM instances with no VirtualMachine owner, are refused.
- The cluster needs an OpenShift Virtualization resource handler for its API address, or VMs cannot be checked.
- The schedule maths is a copy of [SHM-afng2znd](../SHM-afng2znd/), kept separate on purpose.
- Shared-module code is cached by CloudBolt processes: restart them after syncing.
