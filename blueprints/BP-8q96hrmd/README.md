# AI RAG Sandbox (AWS)

Self-service GPU sandbox for retrieval-augmented generation. One order builds an EC2 GPU server (a CloudBolt server under an "AI RAG Sandbox" resource) and installs an open-source stack with Docker Compose:

| Component | Image (pinned) | Role |
|---|---|---|
| Ollama | `ollama/ollama:0.40.19` | OpenAI-compatible model endpoint on the GPU, chat and embedding models |
| Qdrant | `qdrant/qdrant:v1.20.3` | Vector store |
| Open WebUI | `ghcr.io/open-webui/open-webui:v0.13.5` | Chat UI with cited answers, chunking and embedding; runs the ingestion job |

Ollama was chosen over vLLM: one container serves both the chat and the embedding model, swaps models on demand and runs quantized models well on a 16 GB T4; vLLM serves one model per process and its throughput advantage needs concurrent users a sandbox does not have.

Documents go into a per-sandbox S3 bucket. **Add Documents** syncs the bucket into the "Sandbox documents" knowledge base (Open WebUI chunks the files and embeds the chunks into Qdrant). Users chat with **Sandbox Assistant**, which retrieves from that knowledge base on every turn (Open WebUI's legacy function-calling mode; the default leaves retrieval to the model, which small models skip) and cites its sources. Retrieval query generation is off, so each search uses the user's own words; the 3B model sometimes rewrote a question into an empty query that found nothing. The Sandbox tab (`extensions/XUI-xiz7q9j3`) shows the chat link, endpoint, counts, GPU and lease.

## Order
Server tier: an AWS environment, the GPU OS build, and an instance type (`g4dn.xlarge` 1x T4, `g6.xlarge` 1x L4, `g6.12xlarge` 4x L4). Blueprint parameters: Chat Model (`llama3.2:3b` default), Allowed Network (CIDR for the chat UI, default `10.0.0.0/8`), Expiration Date.

Build items after the server: **Configure Sandbox Access** (bucket whose policy admits only the sandbox's IAM role; that role's instance profile with the AWS-managed SSM core policy replaces the environment's; security group for TCP 80; tags) and **Install RAG Stack** (runs over SSM, about 5 minutes; creates the owner's admin account, whose initial password is on the Sandbox tab, and loads the chat model onto the GPU so the first question answers at once). An order takes about 10 minutes.

## Day 2
- **Add User**: Open WebUI account (user or admin); the temporary password is in the job output.
- **Change GPU Size**: checks the zone offers the type and the G-instance vCPU quota fits, stops, changes the type, starts (restores the old type if the start fails), confirms with `nvidia-smi`, updates the server's CPU, memory and rate.
- **Extend Lease**: moves `expiration_date` out by 1 to 90 days.
- **Add Documents**: optional URLs, fetched by the sandbox; then ingests every new or changed object in the bucket. The Sandbox tab's upload button puts files in the bucket and runs this action.
- **Ask a Question**: one question to the Sandbox Assistant through Open WebUI's OpenAI-compatible API; the job output has the answer and the documents it cited.
- **Delete**: the teardown terminates the instance and deletes volumes, security group, bucket and IAM role and profile, then queries the tag `cloudbolt-rag-sandbox=<resource id>` (EC2 tag filters, S3 and IAM by name, and the Resource Groups Tagging API when the handler may call `tag:GetResources`) and fails unless it finds zero orphans.

All actions are standard resource actions, so the existing ServiceNow integration records them like any other.

## Setup
1. Import the AWS **Deep Learning Base OSS Nvidia Driver GPU AMI (Ubuntu 24.04)** (`/aws/service/deeplearning/ami/x86_64/base-oss-nvidia-driver-gpu-ubuntu-24.04/latest/ami-id`) into an OS build, on the AWS environment(s) that may host sandboxes.
   - Create the OS build with the **Add** button on the OS Builds page, not the v3 API. An API-created OS build does not use the resource handler's image, so the order builds without the AMI and fails at once (`ValueError: too many values to unpack`).
   - If the AMI is not offered for import, run **Sync AMIs** on the AWS resource handler's Images tab for the region with **Public** AMIs and **Sync Whitelist AMIs** cleared. A whole region takes about 10 minutes.
2. Add `g4dn.xlarge`, `g6.xlarge` and `g6.12xlarge` to those environments' **Instance type** parameter options.
3. Check the account's **Running On-Demand G and VT instances** quota (`L-DB2E81BA`, in vCPUs: 4, 4 and 48).
4. The handler's AWS credentials need: EC2 (`CreateSecurityGroup`, `AuthorizeSecurityGroupIngress`, `DeleteSecurityGroup`, `ModifyInstanceAttribute`, `Stop/Start/TerminateInstances`, `AssociateIamInstanceProfile`, `ReplaceIamInstanceProfileAssociation`, `CreateTags`, `DeleteVolume`, describe calls), IAM (`CreateRole`, `GetRole`, `AttachRolePolicy`, `DetachRolePolicy`, `DeleteRole`, `CreateInstanceProfile`, `GetInstanceProfile`, `AddRoleToInstanceProfile`, `RemoveRoleFromInstanceProfile`, `DeleteInstanceProfile`, `PassRole`), S3 (create, configure, policy, empty and delete buckets), `ssm:DescribeInstanceInformation`, `ssm:SendCommand`, `sts:GetCallerIdentity`. Optional: `servicequotas:GetServiceQuota` lets Change GPU Size refuse a size over quota before it stops the instance (without it EC2 refuses at start and the old size is restored); `tag:GetResources` adds an account-wide tag query to the orphan check.
5. The subnet needs a route to Systems Manager and the image registries (or the mirrors below).
6. To act on expired leases, enable CloudBolt's **Expire Resources** rule.
7. Sync the extension `extensions/XUI-xiz7q9j3` too (or the package `packages/PKG-poak2gkz`).

## Air gap and other clouds
Mirror the three images and point `IMAGES` in `shared_modules/SHM-mo5w8ehg` at the mirror; pre-load the Ollama models (`llama3.2:3b`, `nomic-embed-text`) into the mirror or the image. The guest script needs only the NVIDIA driver, Docker with Compose v2 and the NVIDIA Container Toolkit, and reads documents from any S3-compatible store (`S3_ENDPOINT_URL`), so the same stack runs on another cloud or on premises. Only Configure Sandbox Access and the teardown are AWS-specific.

## Caveats
- The chat UI is plain HTTP on port 80 inside the allowed network; put the site's TLS proxy in front for production, and connect Open WebUI to the site's identity provider instead of passwords.
- Ollama is pinned to its CUDA 12 build (`OLLAMA_LLM_LIBRARY: cuda_v12`). Its default CUDA 13 build has no prebuilt T4 kernels and compiles them on first use, which made the first question take about a minute.
- GPU capacity is per availability zone and the sandbox's subnet fixes its zone. When AWS has no capacity for the new size, Change GPU Size puts the old size back and starts the sandbox again; retry later or pick another size. Stopping a GPU instance can take several minutes.
- Generated passwords cross SSM inside the script, which SSM deletes after sending; nothing secret is written to SSM output.
