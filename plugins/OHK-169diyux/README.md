# Start or Stop OpenShift Machine Pool

Plugin of the resource action [RSA-tjvzdwz6](../../resource_actions/RSA-tjvzdwz6/). Calls `rosa_machine_pools.run_transition()` from [SHM-rqbeibxt](../../shared_modules/SHM-rqbeibxt/) with a 40-minute wait.

Inputs: `rosa_pool_operation` (start or stop) and `rosa_pool_nodes` (nodes to run when starting, 1 or more, ignored on stop; an entered value wins over the saved size, empty uses the saved size, or 1 when nothing was saved).

Returns SUCCESS when done, WARNING when the wait ran out and the recurring job finishes the change, FAILURE with the error otherwise.
