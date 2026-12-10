# ROSA Cluster Discovery

Discovery plugin of the Red Hat OpenShift on AWS Cluster blueprint ([BP-cxdjsgis](../../blueprints/BP-cxdjsgis/)). Returns one dictionary per ROSA Classic cluster that Red Hat OpenShift Cluster Manager lists, and one per machine pool of the clusters CloudBolt already tracks.

- Run it twice on a new cluster: the first run adds the cluster, the second its machine pools.
- It never sets the power schedule parameters of a machine pool.
- A failed connection or cluster listing raises and changes nothing. A cluster whose machine pool listing fails keeps its pool records as they are.
- A cluster is never retired: Red Hat answers 404 for a cluster the credential can no longer see. A tracked cluster the listing does not return is left as it is; delete its record by hand if the cluster is gone (this removes only the record).
- A machine pool is marked Historical only when its cluster's pool listing succeeded in this run, the pool is missing from it, and OpenShift Cluster Manager answers 404 for its own href.
- A new cluster is adopted only when its state is ready; a tracked one is updated in any state.
- Uses [SHM-rqbeibxt](../../shared_modules/SHM-rqbeibxt/) (`rosa_machine_pools`).
