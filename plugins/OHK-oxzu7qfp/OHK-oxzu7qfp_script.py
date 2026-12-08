"""
AI RAG Sandbox day-2 action: Extend Lease.

Moves the sandbox's expiration date out by a number of days, counted from
the current expiration, or from today when it has passed or was never set.
The date is CloudBolt's standard expiration_date parameter on the resource,
which CloudBolt's Expire Resources rule acts on when it is enabled.

Action input: rag_extend_days (INT, 1 to 90).

Entry point: run(job, resource=None, **kwargs) -> (status, output, error)
"""
import datetime
import importlib

from common.methods import set_progress

MAX_DAYS = 90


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
    raw = "{{ rag_extend_days }}".strip()
    try:
        days = int(raw)
    except ValueError:
        return "FAILURE", "", "Extend By must be a whole number of days, got '%s'." % raw
    if not 1 <= days <= MAX_DAYS:
        return "FAILURE", "", "Extend By must be between 1 and %s days." % MAX_DAYS

    today = datetime.date.today()
    current = rag.lease_expiry(resource)
    base = current if (current and current > today) else today
    new_expiry = base + datetime.timedelta(days=days)
    set_progress("Lease: %s -> %s (+%s days)" % (current.isoformat() if current else "none", new_expiry.isoformat(), days))
    rag.set_lease_expiry(resource, new_expiry)
    return "SUCCESS", "The sandbox now expires on %s (was %s)." % (
        new_expiry.isoformat(), current.isoformat() if current else "not set"), ""
