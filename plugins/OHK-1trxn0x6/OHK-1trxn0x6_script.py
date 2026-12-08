"""
AI RAG Sandbox day-2 action: Add Documents.

Runs the sandbox's ingestion job. The guest downloads any URLs given into
the sandbox's S3 bucket, then syncs the bucket into the "Sandbox documents"
knowledge base: new and changed files are uploaded to Open WebUI, which
chunks them and embeds the chunks with the embedding model into Qdrant;
files deleted from the bucket leave the knowledge base. Records document
and chunk counts and the result on the resource for the Sandbox tab.

Files can also reach the bucket from the Sandbox tab's upload button (which
runs this action) or straight through S3.

Action input: rag_document_urls (TXT, optional; one http(s) URL per line,
fetched by the sandbox itself, never by CloudBolt).

Entry point: run(job, resource=None, **kwargs) -> (status, output, error)
"""
import html
import importlib
import re

from common.methods import set_progress


def _rag():
    """The shared module, re-read so a synced fix applies without a restart."""
    return importlib.reload(importlib.import_module("shared_modules.rag_sandbox"))


def _resolve_resource(job, resource, kwargs):
    if resource is not None:
        return resource
    for candidate in [kwargs.get("resource")] + list(kwargs.get("resources") or []):
        if candidate is not None:
            return candidate
    return job.resource_set.first() if job is not None else None


def run(job, resource=None, **kwargs):
    rag = _rag()
    resource = _resolve_resource(job, resource, kwargs)
    raw = html.unescape("""{{ rag_document_urls }}""")
    urls = [u.strip() for u in re.split(r"[\r\n]+", raw) if u.strip() and u.strip().lower() != "none"]
    bad = [u for u in urls if not re.match(r"^https?://\S+$", u)]
    if bad:
        return "FAILURE", "", "Only http and https URLs are allowed: %s" % ", ".join(bad)
    try:
        sb = rag.Sandbox(resource)
        set_progress(
            "Ingesting %sthe bucket %s into the knowledge base..."
            % (("%s URL(s) and " % len(urls)) if urls else "", rag.cfv(resource, "rag_bucket"))
        )
        result, gpus = rag.run_guest(sb.server, "ingest", {"urls": urls}, timeout=3600)
    except rag.SandboxError as exc:
        resource.set_value_for_custom_field("rag_ingest_status", ("Failed: %s" % exc)[:250])
        return "FAILURE", "", str(exc)
    text = rag.record_ingest(resource, result)
    lines = [text, "Documents: %s, chunks: %s." % (result.get("documents"), result.get("chunks"))]
    for key in (result.get("added") or []) + (result.get("updated") or []):
        lines.append("  + %s" % key)
    for key in result.get("removed") or []:
        lines.append("  - %s" % key)
    for item in result.get("failed") or []:
        lines.append("  ! %s: %s" % (item.get("key"), item.get("error")))
    status = "SUCCESS" if result.get("state") == "succeeded" else "WARNING"
    return status, "\n".join(lines), ""
