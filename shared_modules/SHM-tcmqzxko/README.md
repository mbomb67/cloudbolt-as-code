# power_schedule_savings

Shared module that keeps the ledger of what a power schedule saves by turning cluster nodes off, used by `eks_nodegroups` ([SHM-uj1izdsm](../SHM-uj1izdsm/)) for [RJB-fjj1ufiu](../../recurring_jobs/RJB-fjj1ufiu/) and the Power Schedule tab of [XUI-8a1jocmr](../../extensions/XUI-8a1jocmr/). Import it as `from shared_modules import power_schedule_savings`.

It holds arithmetic only: no Django, no cloud calls. Each engine keeps its own parameter and price lookup.

## Contents
| Function | What it does |
|---|---|
| `load(text)`, `dump(ledger)` | The parameter's JSON text as a ledger and back; unreadable text gives an empty ledger |
| `open_window(ledger, name, since, nodes, instance_type, rate, source)` | A node group went to zero: records when, how many nodes, and the hourly price of one |
| `mark_closing(ledger, name, until)` | Its restore was requested: the window ends there |
| `close_window(ledger, name, tz_name, credit=True, until=None)` | Adds the window to the daily totals, split at local midnight; `credit=False` drops it |
| `set_baseline(ledger, groups, at)` | What ran before the last off, for the projection |
| `prune(ledger, max_days=400)` | Folds the oldest days into one carried total |
| `accrued(ledger, now_utc, tz_name, running=())` | A copy with open windows counted up to now |
| `summary(ledger, today)` | Amount to date and this month, node-hours, and the cumulative amount per day |
| `off_hours_by_weekday(on_times, off_times)` | Hours the schedule is off on each weekday |
| `hourly_amount`, `monthly_projection`, `projection` | What an hour off avoids, an average month, and the cumulative amounts ahead |

## Notes
- A day's entry is `[node_hours, amount, unpriced_node_hours]`. Node-hours without a price are counted but add nothing to the amount.
- One window never counts for more than 7 days.
- Shared-module code is cached by CloudBolt processes: restart them after syncing.
