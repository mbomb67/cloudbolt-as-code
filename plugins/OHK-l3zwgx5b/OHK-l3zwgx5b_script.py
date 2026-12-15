"""
CloudBolt day-2 resource action: Register in ServiceNow CMDB.

Registers one resource as a configuration item (CI) in the ServiceNow CMDB,
using the CI definition its blueprint carries in the blueprint parameter
servicenow_ci_definition. All of the work is in the servicenow_cmdb shared
module (shared_modules/SHM-j21gbzxu); this plugin only reads the two inputs,
calls ensure_resource_ci and reports the result.

With Dry Run on (the default) nothing is written: ServiceNow's Identification
and Reconciliation Engine is asked what it would do, and the payload and the
outcome are printed in the job log. Turn Dry Run off to create or match the CI
and store its sys_id, class, origin and link on the resource.

The action is shown only on resources whose blueprint has a definition
(plugins/OHK-et14crsx).

Action Inputs:
  - servicenow_connection_name (STR, optional): ConnectionInfo name or the
    ServiceNow ITSM integration to use; empty means ServiceNow.
  - dry_run (BOOL): preview only; anything but an explicit false previews.

Status: a dry run is always SUCCESS. With Dry Run off, WARNING when a
registration was skipped, had no definition or returned warnings; FAILURE on
an error.

Entry point: run(job, resource=None, resources=None, **kwargs)
  -> (status, output_msg, error_msg)
"""

import json

from common.methods import set_progress
from utilities.logger import ThreadLogger

from shared_modules import servicenow_cmdb as cmdb
from shared_modules import servicenow_requests as snr

logger = ThreadLogger(__name__)

CONNECTION_NAME = "{{ servicenow_connection_name }}".strip() or snr.DEFAULT_CONNECTION_NAME
# The input renders as the text True or False. Preview unless it says false,
# so an empty or unexpected value never writes to the CMDB.
DRY_RUN = "{{ dry_run }}".strip().lower() not in ("false", "0", "no", "off")


def _report(resource, result, dry_run):
    set_progress(
        "{name}: {status} (class {cls}, sys_id {sys_id}). {message}".format(
            name=resource.name,
            status=result.get("status"),
            cls=result.get("class") or "-",
            sys_id=result.get("sys_id") or "-",
            message=result.get("message") or "",
        )
    )
    for warning in result.get("warnings") or []:
        set_progress("Warning: {}".format(warning))
    for line in result.get("relationships") or []:
        set_progress("Relationship: {}".format(line))
    if dry_run and result.get("payload"):
        set_progress("Payload sent to ServiceNow:\n" + json.dumps(result["payload"], indent=2, default=str))


def run(job, resource=None, resources=None, **kwargs):
    targets = [resource] if resource is not None else list(resources or [])
    if not targets:
        return "FAILURE", "", "No resource in context."

    summaries = []
    needs_attention = False
    try:
        with snr.ServiceNowRequestClient(CONNECTION_NAME) as snow:
            for target in targets:
                result = cmdb.ensure_resource_ci(snow, target, dry_run=DRY_RUN, job=job)
                _report(target, result, DRY_RUN)
                if result.get("status") in ("skipped", "no_definition") or result.get("warnings"):
                    needs_attention = True
                summaries.append("{}: {}".format(target.name, result.get("message") or result.get("status")))
    except (snr.ServiceNowError, cmdb.CIDefinitionError) as exc:
        logger.exception("Register in ServiceNow CMDB failed")
        return "FAILURE", "", str(exc)

    prefix = "Dry run, nothing written. " if DRY_RUN else ""
    msg = prefix + " | ".join(summaries)
    if needs_attention and not DRY_RUN:
        return "WARNING", msg, ""
    return "SUCCESS", msg, ""
