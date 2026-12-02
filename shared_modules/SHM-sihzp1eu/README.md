# JupyterHub Workspace (jupyterhub_workspace)

Shared module behind the Notebook Workspace blueprint ([BP-4zak747g](../../blueprints/BP-4zak747g/)): a JupyterHub REST client (`HubClient`), the size catalog (`SIZES`), hub lookup through environments and the `jupyterhub`-labeled connection, resource-state refresh, and a read-only check that a removed workspace's storage is gone.

Edit `SIZES` to change what a size means; the hub's profile list is rendered from it with `profile_list()`. Shared-module code is cached by CloudBolt: restart the web and job processes after a sync.
