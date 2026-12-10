"""
Turns the Power Schedule chosen on a cluster order form into the new cluster
resource's own power schedule.

The order form's stock Power Schedule grid submits the value as a parameter
named power_schedule: JSON of the form
{"on": {"0": [[hour, slot], ...], ...}, "off": {...}, "tz": "<IANA zone>"}.
For servers the provisioning job converts it and removes the value
(jobengine/jobmodules/provisionjob.py, set_server_power_schedule); nothing does
that for a resource, so a build plugin calls this once the cluster exists:

  apply_ordered_power_schedule(resource, progress=None) -> str
      Saves the ordered schedule on the resource, removes the value, records a
      history event, and returns a one-line summary ("" when none was
      ordered). Never raises.

Import from plugins as::

    from shared_modules import cluster_power_schedule

Shared-module code is cached by the running CloudBolt process: after changing
this file and syncing, restart CloudBolt for the change to take effect.
"""

from infrastructure.models import HasPowerScheduleMixin
from utilities import events

FIELD_NAME = "power_schedule"
WEEK_MINUTES = 7 * 24 * 60


def weekly_hours_on(on_times, off_times):
    """
    Hours per week the schedule keeps the cluster on. Each time is a
    (day, hour, slot) tuple, day 0 = Monday; the week repeats. A time that is
    on stays on until the next off, an off stays off until the next on, so
    times that share an hour are counted correctly. Only on times mean always
    on; only off times mean always off. When an on and an off share a minute,
    on wins.
    """
    events_ = sorted(
        [(d * 1440 + h * 60 + s, 1, "off") for d, h, s in off_times]
        + [(d * 1440 + h * 60 + s, 2, "on") for d, h, s in on_times]
    )
    if not events_:
        return 0.0
    if all(kind == events_[0][2] for _, _, kind in events_):
        return float(WEEK_MINUTES // 60) if events_[0][2] == "on" else 0.0
    minutes = 0
    previous_time, previous_kind = events_[-1][0] - WEEK_MINUTES, events_[-1][2]
    for when, _, kind in events_:
        if previous_kind == "on":
            minutes += when - previous_time
        previous_time, previous_kind = when, kind
    return minutes / 60.0


POOL_POLICY_FIELD = "k8s_pool_schedule_policy"
POLICY_FOLLOW = "follow"
POLICY_ALWAYS_ON = "always_on"
POOL_POLICY_LABELS = {
    POLICY_FOLLOW: "Follow cluster schedule",
    POLICY_ALWAYS_ON: "Always on",
}
POOL_POLICY_OPTIONS = [(value, label) for value, label in POOL_POLICY_LABELS.items()]


def ensure_pool_policy_field():
    """Create the node pool policy parameter on first use; visible, not an order input."""
    from infrastructure.models import CustomField

    field, _ = CustomField.objects.get_or_create(
        name=POOL_POLICY_FIELD,
        defaults={
            "label": "Power schedule policy",
            "type": "STR",
            "description": (
                "Whether the cluster's power schedule scales this node group or node "
                "pool down in off hours (follow) or leaves it running (always_on)."
            ),
            "required": False,
            "show_as_attribute": True,
            "show_on_servers": False,
        },
    )
    return field


def normalize_pool_policy(value):
    """A stored or submitted policy as one of the POLICY_ values; anything unknown follows."""
    text = str(value or "").strip().lower().replace(" ", "_").replace("-", "_")
    return POLICY_ALWAYS_ON if text == POLICY_ALWAYS_ON else POLICY_FOLLOW


def pool_policy(pool_resource):
    """
    The power schedule policy of a node group or node pool sub-resource. A
    missing sub-resource or value follows the cluster schedule, so a new pool
    is scheduled until someone opts it out.
    """
    if pool_resource is None:
        return POLICY_FOLLOW
    try:
        cfv = pool_resource.attributes.filter(field__name=POOL_POLICY_FIELD).first()
    except Exception:  # noqa: BLE001 - an unreadable value follows the cluster
        return POLICY_FOLLOW
    return normalize_pool_policy(getattr(cfv, "value", None) if cfv else None)


def set_pool_policy(pool_resource, policy):
    """Store the policy on the sub-resource and return the normalized value."""
    policy = normalize_pool_policy(policy)
    ensure_pool_policy_field()
    pool_resource.set_value_for_custom_field(POOL_POLICY_FIELD, policy)
    return policy


def pool_policy_label(policy):
    return POOL_POLICY_LABELS[normalize_pool_policy(policy)]


def _flatten(by_day):
    """{day: [(hour, slot), ...]} as [(day, hour, slot), ...] ordered by day, hour, slot."""
    return sorted((int(d), h, s) for d, pairs in by_day.items() for h, s in pairs)


def _format_hours(hours):
    return f"{hours:.2f}".rstrip("0").rstrip(".")


def _remove_value(resource):
    """Detach the ordered value from the resource, the way the server path does."""
    for cfv in resource.attributes.filter(field__name=FIELD_NAME):
        resource.attributes.remove(cfv)


def apply_ordered_power_schedule(resource, progress=None):
    """
    Save the power schedule ordered with the cluster as the resource's own
    power schedule and return a one-line summary for the job log.

    Returns "" when no schedule was ordered. When there is one, it is saved
    with save_power_schedule_from_times, the power_schedule value is removed
    from the resource, and a history event is written. Never raises: on any
    error it returns "The ordered power schedule was not applied: <reason>.
    Set it on the Power Schedule tab."
    """
    try:
        cfv = resource.attributes.filter(field__name=FIELD_NAME).first()
        raw = getattr(cfv, "value", None) if cfv else None
        if not raw:
            if cfv:
                _remove_value(resource)
            return ""

        on_by_day, off_by_day, tz = HasPowerScheduleMixin.parse_power_schedule_envelope(raw)
        on_times, off_times = _flatten(on_by_day), _flatten(off_by_day)
        if not on_times and not off_times:
            _remove_value(resource)
            return ""

        resource.save_power_schedule_from_times(on_by_day, off_by_day, tz)
        _remove_value(resource)

        summary = (
            f"{_format_hours(weekly_hours_on(on_times, off_times))} hours on per week, "
            f"{tz} time"
        )
        try:
            events.add_resource_event(
                "MODIFICATION", resource, f"The Power Schedule was set from the order: {summary}."
            )
        except Exception as err:  # noqa: BLE001 - the schedule is saved; the history entry is a courtesy
            if progress:
                progress(f"Power schedule saved, but its history entry was not written: {err}")
        return f"Power schedule set from the order: {summary}."
    except Exception as err:  # noqa: BLE001 - never fail the caller
        return f"The ordered power schedule was not applied: {err}. Set it on the Power Schedule tab."
