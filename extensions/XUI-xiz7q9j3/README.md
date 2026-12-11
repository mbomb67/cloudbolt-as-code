# AI RAG Sandbox (XUI)

Adds a **Sandbox** tab to resources of type `rag_sandbox` ("AI RAG Sandbox"), built by [BP-8q96hrmd](../../blueprints/BP-8q96hrmd/). On CloudBolt 2026.1.73 and later it takes the built-in Overview tab's place; on older versions it follows the built-in tabs.

## What the tab shows
- A header with the resource name, a **Ready** or **Installing** pill, and an **Open chat** button.
- Under the title, the resource's CloudBolt fields in one row, as on Overview: owner, group, status, installed, labels (with the edit pencil when the viewer may manage labels) and rate.
- Compact cards for the GPU size, document count, chunk count and lease (expiry date and days left).
- Endpoints: chat URL, the OpenAI-compatible endpoint with a copy button, chat and embedding models, stack versions.
- Ingestion: last status and time (in your local time), the document bucket and region.
- Access: sign-in email, initial password (masked, with Show and Copy), sandbox users and the allowed network.

The tab makes no live call to the sandbox. It renders values the blueprint's actions record on the resource, so figures refresh after install, Add Documents and the lease actions run.

## Adding documents
The **Add documents** card takes up to 10 files (PDF, TXT, MD, DOCX, HTML, CSV; 50 MB each). It writes them to the sandbox's S3 bucket under `uploads/` through the sandbox server's AWS resource handler, then runs the Add AI RAG Sandbox Documents action ([OHK-1trxn0x6](../../plugins/OHK-1trxn0x6/)) as a job and links to it. The card appears only for users allowed to run that action on the resource. Uploads pass through CloudBolt's normal upload scanning and file type checks.

## Setup
1. Sync the repository (blueprint, plug-ins, the `rag_sandbox` shared module, then this extension).
2. Restart the web service (or recycle the web workers) after the first sync so the upload route loads. Until then the tab works and the upload card is hidden.

## Notes
- The initial password is shown only to the resource's owner and CloudBolt admins.
- Viewing follows CloudBolt's resource permissions; the upload route re-checks the viewer's right to run Add Documents on each request.
