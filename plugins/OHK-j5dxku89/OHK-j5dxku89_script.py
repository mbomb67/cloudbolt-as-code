"""
Display condition for the Start or Stop OpenShift Machine Pool action: the
action is shown only on a resource of the OpenShift Machine Pool type, so it
stays off the cluster resource.
"""


def should_display(resource, request=None):
    try:
        return resource.resource_type.name == "openshift_machine_pool"
    except Exception:  # noqa: BLE001 - hide the action rather than break the page
        return False
