# Stop and Start AKS Clusters on Power Schedule

Plugin of the recurring job [RJB-2h5qb0s0](../../recurring_jobs/RJB-2h5qb0s0/). It reads each AKS cluster's power schedule and stops or starts the cluster, or only its node pools that follow the schedule, through the engine in [SHM-ptvp0km4](../../shared_modules/SHM-ptvp0km4/) (`azure_aks`). It has no inputs.
