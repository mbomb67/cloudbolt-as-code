# Scale OpenShift Machine Pools on Power Schedule

Plugin of the recurring job [RJB-8faytshv](../../recurring_jobs/RJB-8faytshv/). Calls `rosa_machine_pools.scheduled_pools()` and `apply_schedules()` from [SHM-rqbeibxt](../../shared_modules/SHM-rqbeibxt/) with one 8-minute deadline for the run.

Returns SUCCESS with "No machine pools are due for a schedule change." when nothing acted. Pools still changing at the deadline are listed in the summary and continue on the next run; any error makes the result WARNING.
