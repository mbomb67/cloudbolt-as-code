# Apply GKE Cluster Baseline (Build)

Build item of the Google Kubernetes Engine blueprint, after the node pool is built. Verifies the cluster baseline and closes any gap through [SHM-h95djet7](../../shared_modules/SHM-h95djet7/). It has no order-form inputs and runs with continue on failure: any problem ends the order "Completed with warnings", and the Apply GKE Cluster Baseline action ([RSA-laab6zzf](../../resource_actions/RSA-laab6zzf/)) retries it.
