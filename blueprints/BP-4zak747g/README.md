# Notebook Workspace

Gives a user a named JupyterHub workspace: a notebook server with its own persistent disk at a chosen size (small, medium, large, or GPU). The owner can share it with other members of their CloudBolt group, resize it, stop and start it, and retire it, all from the resource page. The blueprint talks to the hub's REST API with a service token; nothing is installed on the hub.

## Contents
| Role | ID | Name |
|---|---|---|
| Build | OHK-4e9u85zs | Create Notebook Workspace |
| Teardown | OHK-3io1n6pg | Retire Notebook Workspace |
| Discovery | OHK-3s2vm6ot | Discover Notebook Workspaces |
| Shared module | SHM-sihzp1eu | jupyterhub_workspace |
| Day-2 | RSA-giabsvam / OHK-tc3rt3wb | Add Collaborator |
| Day-2 | RSA-xis76lrw / OHK-9h3bj2u3 | Remove Collaborator |
| Day-2 | RSA-fw0i0xk4 / OHK-zbvhicby | Change Workspace Size |
| Day-2 | RSA-zs56hs8m / OHK-8eaxvch3 | Start Workspace |
| Day-2 | RSA-e87e6021 / OHK-7f3062r6 | Stop Workspace |

Order form: JupyterHub, Workspace Name, Size.

## Prerequisites
- A JupyterHub that allows named servers (`allow_named_servers`), runs KubeSpawner with persistent per-server storage, and has JupyterHub 5.5 or later (the Zero to JupyterHub chart 4.4 ships it). Sizes are the hub's profiles, so its `singleuser.profileList` must have the slugs the blueprint offers; `profile_list()` in `SHM-sihzp1eu` renders the matching list.
- A Connection Info labeled `jupyterhub`: the hub URL (`https://hub.example.com`, no `/hub`) in IP and the hub service token in Password. Sync clears the password, so re-enter it after every sync.
- The hub service has the role scopes `admin:users`, `servers`, `shares`, which lets it create and delete users, start and stop their servers, and manage shares. Users need `self`, `shares!user`, `read:users:name`, `read:groups:name` so they can open the workspaces shared with them.
- An Environment per hub that your groups may use, with these environment parameters:

| Parameter | Value |
|---|---|
| `notebook_hub_connection` | Name or ID of the connection above. This is what makes the environment a hub. |
| `notebook_hub_sizes` | Optional. Sizes the hub offers, comma separated; default `small,medium,large`. |
| `notebook_hub_namespace` | Optional. Kubernetes namespace of the hub; with it, retiring a workspace confirms its disk is gone. The environment must also point at the cluster's container orchestrator. |

The hub dropdown lists the hub environments the ordering group can use, the same entitlement every other environment dropdown follows.

## Setup
1. Sync the repo, restart the CloudBolt web and job processes (shared-module code is cached), and re-enter the Connection Info password.
2. Create or edit the hub environment and set the parameters above, then entitle the groups that may order.
3. Run discovery on the blueprint to import the workspaces that already exist on the hub.

To get a working hub quickly, the Manage JupyterHub action on the AWS EKS cluster blueprint ([BP-r5apcf7e](../BP-r5apcf7e/), RSA-1ccrpg7a) installs one, creates the Connection Info and environment, and sets all of the above.

## Day-2 actions
- **Add Collaborator** shares the workspace with a member of the resource's group, creating their hub user if needed.
- **Remove Collaborator** stops sharing with one person and deletes their hub user only if CloudBolt created it and it has nothing else.
- **Change Workspace Size** stops the workspace and starts it again at another size.
- **Start Workspace** starts a stopped workspace with its current size.
- **Stop Workspace** stops it and keeps the disk.

## Notes
- Change Workspace Size changes CPU and memory only; the disk keeps its original size.
- The hub's idle culler stops a workspace after an hour. Use Start Workspace to bring it back; files on the disk are kept.
- Collaborators open the owner's URL after signing in to the hub. They get the workspace as shared access, not a copy.
- The owner is the ordering user's CloudBolt username, lower-cased, so the hub must authenticate the same usernames. With NativeAuthenticator, which Manage JupyterHub installs, a person signs up once at `/hub/signup`, and only users CloudBolt created are authorized. In production, authenticate the hub against the same identity provider as CloudBolt (OAuthenticator or LDAP) so the usernames match.
- A workspace name is 1 to 30 lowercase letters, digits, and single hyphens, starting with a letter. Names already used on the hub, in any state, are refused.
- Retiring removes the workspace, its shares, and its disk. CloudBolt deletes a hub user only if it created that user and the user has no server (a stopped or default one counts) and no shared access. Users it did not create are never deleted.
- Discovery imports every named workspace on each hub, including ones CloudBolt did not create, and leaves a user's default server alone. It retires a resource only when the hub is reachable and no longer has the workspace. New imports go to the Unassigned group; assign them in CloudBolt. `auto_historical_resources` stays false.
- The Workspace tab ([XUI-44erx791](../../extensions/XUI-44erx791/)) shows the workspace's state, URL, size, and collaborators.
- `any_group_can_deploy` is true; the hub dropdown is what limits where a group can order.
