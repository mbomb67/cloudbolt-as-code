# Install Cluster Add-ons

Build item of the AWS EKS blueprint ([BP-r5apcf7e](../../blueprints/BP-r5apcf7e/)), after Create Node Group. Installs the default EKS managed add-ons and the `gp3` StorageClass through [SHM-ma9iytan](../../shared_modules/SHM-ma9iytan/). It has no order-form inputs and runs with continue on failure: any problem ends the order "Completed with warnings", and the Install AWS EKS Cluster Add-ons action ([RSA-cndywtma](../../resource_actions/RSA-cndywtma/)) retries it.
