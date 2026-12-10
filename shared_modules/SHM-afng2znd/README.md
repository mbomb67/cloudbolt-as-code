# gke_power_schedule

Shared module that makes a GKE cluster follow CloudBolt's power schedule, used by [RJB-e2hzhbyx](../../recurring_jobs/RJB-e2hzhbyx/). Import it as `from shared_modules import gke_power_schedule`.

## Contents
| Function | What it does |
|---|---|
| `start_power_schedule(cluster_resource, now_utc, progress=None, max_age=...)` | Phase one: decides whether the latest on or off is due and issues the first change of every node pool; returns a plan |
| `finish_power_schedules(plans, timeout=480, progress=None, ...)` | Phase two: one loop over every plan until the pools are where the boundary wants them or the deadline passes; stamps clusters that finished; returns result dicts |
| `apply_power_schedule(cluster_resource, now_utc, ...)` | Both phases for one cluster |
| `restore_always_on_pools(cluster_resource, now_utc, progress=None, only=None, timeout=600)` | Restores, now, the Always on pools the schedule still holds at zero; used by Set GKE Node Pool Power Schedule Policy; returns a result dict |
| `next_step(kind, pool_json, total_nodes, entry, zones)` | What a pool still needs: `None`, `("autoscaling", dict)` or `("size", nodes per zone)` |
| `power_schedule_status(cluster_resource, now_utc=None)` | Schedule, state, next change, saved sizes (`held_pools`, `held`) and whether the job is enabled; never raises |
| `schedule_boundary`, `next_boundary` | Latest and next scheduled on or off of a resource |

## Notes
- The saved entry per pool is `{"node_count": per zone, "total": all zones, "autoscaling": settings or null}` in `gke_schedule_saved_sizes`; `gcp_gke.schedule_holds` reads it.
- A pool's policy (`always_on` or `follow`) is a parameter of its GKE Node Pool sub-resource, read with `cluster_power_schedule.pool_policy` ([SHM-uvuwh2u4](../SHM-uvuwh2u4/)). An off skips Always on pools (result key `kept_on`); every call restores an Always on pool that still has a saved entry and is at zero, as a plan with action `restore`, without stamping the schedule state. `power_schedule_status` adds `always_on_pools`.
- The schedule maths is a copy of [SHM-uj1izdsm](../SHM-uj1izdsm/) (`eks_nodegroups`), kept separate on purpose.
- Shared-module code is cached by CloudBolt processes: restart them after syncing.
