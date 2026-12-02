"""
AI RAG Sandbox day-2 action: Ask a Question.

Sends one question to the sandbox's Sandbox Assistant through Open WebUI's
OpenAI-compatible API (on the sandbox, as its automation account) and
returns the answer with the documents it cited. Proves retrieval end to end
from CloudBolt, an API client or ServiceNow without opening the chat UI.

Action input: rag_question (STR, required).

Entry point: run(job, resource=None, **kwargs) -> (status, output, error)
"""
import html
import importlib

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
    question = html.unescape("{{ rag_question }}").strip()
    if not question:
        return "FAILURE", "", "Enter a question."
    try:
        sb = rag.Sandbox(resource)
        set_progress("Asking the Sandbox Assistant: %s" % question[:200])
        result, _gpus = rag.run_guest(sb.server, "ask", {"question": question[:4000]}, timeout=900)
    except rag.SandboxError as exc:
        return "FAILURE", "", str(exc)
    sources = result.get("sources") or []
    lines = ["Q: %s" % question, "", result.get("answer") or "(no answer)", ""]
    lines.append("Sources: %s" % ("; ".join(sources) if sources else "none cited"))
    return "SUCCESS", "\n".join(lines), ""
