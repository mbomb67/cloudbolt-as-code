"""
Display condition for Register in ServiceNow CMDB (RSA-53qpip0r).

Shows the action only on a resource the servicenow_cmdb module says a CI
definition applies to (its blueprint has the parameter servicenow_ci_definition
and the definition's optional resource_type matches). Any problem
hides the action rather than breaking the resource page.
"""

from shared_modules import servicenow_cmdb as cmdb


def should_display(resource, request=None):
    try:
        return bool(cmdb.applies_to(resource))
    except Exception:  # noqa: BLE001
        return False
