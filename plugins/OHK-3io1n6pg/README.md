# Retire Notebook Workspace

Teardown plugin. Removes the workspace and its disk, deletes hub users CloudBolt created that have no server and no shared access, and confirms the storage is gone when the hub environment sets `notebook_hub_namespace`. Part of the [Notebook Workspace](../../blueprints/BP-4zak747g/) blueprint; logic is in [SHM-sihzp1eu](../../shared_modules/SHM-sihzp1eu/).
