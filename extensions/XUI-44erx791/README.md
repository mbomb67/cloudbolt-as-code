# Notebook Workspace (XUI)

Adds a **Workspace** tab to Notebook Workspace resources of the Notebook Workspace blueprint ([BP-4zak747g](../../blueprints/BP-4zak747g/)). On CloudBolt 2026.1.73 and later it takes the built-in Overview tab's place; on older versions it follows the built-in tabs.

- Under the title, the hub's name and the resource's CloudBolt fields in one row, as on Overview: owner, group, status, installed, labels (with the edit pencil when the viewer may manage labels) and rate.
- The workspace's state (Ready, Starting, Stopping, Stopped, or not found on the hub), size, hub username, workspace name, start time and last activity, read live from JupyterHub, and an **Open workspace** button while it is ready.
- Buttons for the blueprint's Day 2 actions: Start Workspace (when stopped), Stop Workspace (when ready), Change Workspace Size, Add Collaborator, and Remove Collaborator (when there are collaborators). Each opens CloudBolt's own dialog, so approvals, permissions and job history apply, and a button appears only when the action exists, is enabled and the viewer may run it.
- A Collaborators table of the users the workspace is shared with.

## Prerequisites
- CloudBolt 8.6 or later.
- The Notebook Workspace blueprint ([BP-4zak747g](../../blueprints/BP-4zak747g/)) and the `jupyterhub_workspace` shared module ([SHM-sihzp1eu](../../shared_modules/SHM-sihzp1eu/)).

## Setup
Sync the extension and the blueprint, then restart the web server (`systemctl restart httpd` on the appliance) after the first sync of a new extension.

## Notes
- Viewing needs `resource.view` on the resource. The hub is read with the service token of the environment's ConnectionInfo, never the viewer's credentials.
- The tab loads in one request and refreshes the resource's stored state, size, URL and collaborators from the hub. If the hub cannot be reached the tab shows the error and the values last stored on the resource, without lifecycle buttons.
