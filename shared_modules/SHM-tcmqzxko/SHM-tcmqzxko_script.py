"""
Savings ledger for power schedules that turn cluster nodes off.

A power schedule engine (eks_nodegroups first) records every real off window
of every node group here, and a UI reads the ledger back as a cumulative
amount. Nothing in this module touches Django or a cloud API, so each engine
keeps its own price lookup and parameter and shares the arithmetic:

  ledger = load(text)                     the parameter's JSON text as a dict
  open_window(ledger, name, since, nodes, instance_type, rate, source)
      A node group went to zero: remember when, how many nodes, and the
      hourly price of one node at that moment.
  mark_closing(ledger, name, until)       its restore was requested at `until`
  close_window(ledger, name, tz_name)     the restore finished: add the window
      to the daily totals, split at local midnight in the schedule's zone.
  close_window(..., credit=False)         the window did not hold (someone
      scaled the group up by hand): forget it without counting anything.
  set_baseline(ledger, groups, at)        what was running at the last off,
      used to project ahead.
  prune(ledger)                           keep MAX_DAYS daily totals; older
      days move into one carried total, so the amount to date stays right.
  text = dump(ledger)

  view = accrued(ledger, now_utc, tz_name, running)
      A copy with every window still open counted up to now.
  summary(view, today)                    totals and the cumulative series
  off_hours_by_weekday(on_times, off_times), projection(...)
      The schedule's off hours per weekday and the amounts they predict.

A day's entry is [node_hours, amount, unpriced_node_hours]: node-hours with no
known price count toward the first and third figures and add nothing to the
amount. One window is never counted for longer than MAX_WINDOW, because no
weekly schedule keeps nodes off for longer than a week.

Import as::

    from shared_modules import power_schedule_savings
"""

import copy
import json
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

VERSION = 1
MAX_DAYS = 400
MAX_WINDOW = timedelta(days=7)
MINUTES_PER_DAY = 1440
MINUTES_PER_WEEK = 7 * MINUTES_PER_DAY
WEEKS_PER_MONTH = 52.0 / 12.0
_ISO = "%Y-%m-%dT%H:%M:%SZ"


# ---------------------------------------------------------------------------
# Reading and writing
# ---------------------------------------------------------------------------

def empty():
    return {"v": VERSION, "open": {}, "days": {}, "carried": [0.0, 0.0, 0.0], "baseline": {}}


def _number(value):
    try:
        return max(float(value), 0.0)
    except (TypeError, ValueError):
        return 0.0


def _triple(value):
    items = list(value) if isinstance(value, (list, tuple)) else []
    items = (items + [0.0, 0.0, 0.0])[:3]
    return [_number(item) for item in items]


def load(raw):
    """The ledger held in `raw` (JSON text, or a dict); an empty ledger when it cannot be read."""
    ledger = empty()
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return ledger
    if not isinstance(data, dict):
        return ledger
    if isinstance(data.get("open"), dict):
        ledger["open"] = {
            str(name): dict(entry)
            for name, entry in data["open"].items()
            if isinstance(entry, dict) and _parse(entry.get("since")) is not None
        }
    if isinstance(data.get("days"), dict):
        ledger["days"] = {
            str(day): _triple(value) for day, value in data["days"].items() if _day(day) is not None
        }
    ledger["carried"] = _triple(data.get("carried"))
    if isinstance(data.get("baseline"), dict):
        ledger["baseline"] = data["baseline"]
    return ledger


def dump(ledger):
    """The ledger as compact JSON text, amounts rounded to a hundredth of a cent."""
    out = dict(ledger)
    out["days"] = {day: [round(v, 4) for v in value] for day, value in ledger.get("days", {}).items()}
    out["carried"] = [round(v, 4) for v in ledger.get("carried", [0.0, 0.0, 0.0])]
    return json.dumps(out, separators=(",", ":"), sort_keys=True)


def _parse(text):
    try:
        return datetime.strptime(text, _ISO).replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def _fmt(when):
    return when.astimezone(timezone.utc).strftime(_ISO)


def _day(text):
    try:
        return date.fromisoformat(str(text))
    except ValueError:
        return None


def _zone(tz_name):
    try:
        return ZoneInfo(tz_name) if tz_name else timezone.utc
    except Exception:  # noqa: BLE001 - an unknown zone name falls back to UTC
        return timezone.utc


# ---------------------------------------------------------------------------
# Recording windows
# ---------------------------------------------------------------------------

def open_window(ledger, name, since, nodes, instance_type=None, rate=None, source=None):
    """
    Start counting node group `name` as off from `since` (aware datetime):
    `nodes` nodes, each priced at `rate` an hour (None when no price is
    known). A window already open keeps its start and its price; one that was
    closing is reopened. Returns True when the ledger changed.
    """
    entry = ledger["open"].get(name)
    if entry is not None:
        return entry.pop("until", None) is not None
    ledger["open"][name] = {
        "since": _fmt(since),
        "nodes": int(nodes),
        "type": instance_type,
        "rate": None if rate is None else float(rate),
        "source": source,
    }
    return True


def mark_closing(ledger, name, until):
    """Record that the node group's restore was requested at `until`. True when a window is open."""
    entry = ledger["open"].get(name)
    if entry is None:
        return False
    entry["until"] = _fmt(until)
    return True


def is_closing(ledger, name):
    return "until" in (ledger["open"].get(name) or {})


def close_window(ledger, name, tz_name, credit=True, until=None):
    """
    End node group `name`'s window. With credit, the time from its start to
    `until` (or to the time mark_closing recorded) is added to the daily
    totals; without, or when no end is known, nothing is counted. Returns the
    amount added.
    """
    entry = ledger["open"].pop(name, None)
    if entry is None or not credit:
        return 0.0
    end = until or _parse(entry.get("until"))
    start = _parse(entry.get("since"))
    if start is None or end is None:
        return 0.0
    return _fold(ledger["days"], start, end, entry, tz_name)


def _fold(days, start, end, entry, tz_name):
    """Add [start, end) of one window to `days`, split at local midnight. Returns the amount."""
    end = min(end, start + MAX_WINDOW)
    nodes = _number(entry.get("nodes"))
    rate = entry.get("rate")
    rate = None if rate is None else _number(rate)
    zone = _zone(tz_name)
    total = 0.0
    cursor = start
    while cursor < end and nodes > 0:
        local = cursor.astimezone(zone)
        midnight = datetime(local.year, local.month, local.day, tzinfo=zone) + timedelta(days=1)
        piece_end = min(end, midnight.astimezone(timezone.utc))
        if piece_end <= cursor:  # a zone whose midnight does not exist that day
            piece_end = min(end, cursor + timedelta(hours=1))
        node_hours = (piece_end - cursor).total_seconds() / 3600.0 * nodes
        bucket = days.setdefault(local.date().isoformat(), [0.0, 0.0, 0.0])
        bucket[0] += node_hours
        if rate is None:
            bucket[2] += node_hours
        else:
            bucket[1] += node_hours * rate
            total += node_hours * rate
        cursor = piece_end
    return total


def set_baseline(ledger, groups, at):
    """
    Remember what ran before the schedule turned it off: `groups` is
    {node group: {"nodes", "type", "rate", "source"}}.
    """
    ledger["baseline"] = {"at": _fmt(at), "groups": groups}


def prune(ledger, max_days=MAX_DAYS):
    """Fold the oldest daily totals into ledger["carried"] so at most `max_days` remain."""
    days = ledger["days"]
    extra = len(days) - max_days
    if extra <= 0:
        return
    for day in sorted(days)[:extra]:
        value = days.pop(day)
        ledger["carried"] = [a + b for a, b in zip(ledger["carried"], value)]


# ---------------------------------------------------------------------------
# Reading the ledger back
# ---------------------------------------------------------------------------

def accrued(ledger, now_utc, tz_name, running=()):
    """
    A copy of the ledger with every open window counted: to its recorded end
    when it is closing, else to now_utc. Node groups named in `running` are
    known to have nodes again and are left out, as close_window will leave
    them out.
    """
    view = copy.deepcopy(ledger)
    for name, entry in view["open"].items():
        start = _parse(entry.get("since"))
        end = _parse(entry.get("until"))
        if end is None:
            if name in running:
                continue
            end = now_utc
        if start is not None and end > start:
            _fold(view["days"], start, end, entry, tz_name)
    return view


def summary(ledger, today):
    """
    Totals of a ledger (pass accrued() to include open windows) as of the
    local date `today`: amount and node_hours to date, the node-hours that
    had no price, the amount in today's calendar month, the first day
    recorded, and the cumulative amount per day from that day to today.
    """
    carried = ledger["carried"]
    days = {d: v for d, v in ledger["days"].items() if _day(d) is not None}
    node_hours = carried[0] + sum(v[0] for v in days.values())
    amount = carried[1] + sum(v[1] for v in days.values())
    unpriced = carried[2] + sum(v[2] for v in days.values())
    month_prefix = today.strftime("%Y-%m")
    month = sum(v[1] for d, v in days.items() if d.startswith(month_prefix))

    series = []
    first = min(days) if days else None
    if first is not None:
        running_total = carried[1]
        cursor = _day(first)
        last = max(today, _day(max(days)))
        while cursor <= last:
            running_total += days.get(cursor.isoformat(), [0.0, 0.0, 0.0])[1]
            series.append((cursor.isoformat(), round(running_total, 2)))
            cursor += timedelta(days=1)
    return {
        "amount": amount,
        "month_amount": month,
        "node_hours": node_hours,
        "unpriced_node_hours": unpriced,
        "first_day": first,
        "series": series,
    }


# ---------------------------------------------------------------------------
# Projection from the schedule
# ---------------------------------------------------------------------------

def off_hours_by_weekday(on_times, off_times):
    """
    Hours the schedule is off on each weekday, Monday first, from its (day,
    hour, minute) on and off times; seven zeros unless it has both kinds. The
    week wraps, and an on and an off at the same minute leave it on.
    """
    hours = [0.0] * 7
    if not on_times or not off_times:
        return hours
    events = sorted(
        [(int(d) * MINUTES_PER_DAY + int(h) * 60 + int(m), 0) for d, h, m in off_times]
        + [(int(d) * MINUTES_PER_DAY + int(h) * 60 + int(m), 1) for d, h, m in on_times]
    )
    for index, (minute, kind) in enumerate(events):
        if kind != 0:
            continue
        length = (events[(index + 1) % len(events)][0] - minute) % MINUTES_PER_WEEK
        cursor = minute
        while length > 0:
            step = min(length, MINUTES_PER_DAY - cursor % MINUTES_PER_DAY)
            hours[(cursor // MINUTES_PER_DAY) % 7] += step / 60.0
            cursor += step
            length -= step
    return hours


def hourly_amount(groups):
    """
    (amount an hour, nodes without a price) of everything in `groups`,
    {node group: {"nodes", "rate"}}: what an hour of the schedule being off
    avoids.
    """
    amount = 0.0
    unpriced = 0
    for entry in (groups or {}).values():
        nodes = int(_number((entry or {}).get("nodes")))
        rate = (entry or {}).get("rate")
        if rate is None:
            unpriced += nodes
        else:
            amount += nodes * _number(rate)
    return amount, unpriced


def monthly_projection(off_hours, hourly):
    """The amount an average month of this schedule avoids."""
    return sum(off_hours) * hourly * WEEKS_PER_MONTH


def projection(off_hours, hourly, start_amount, today, days=30):
    """
    The cumulative amount for today and each of the next `days` days:
    [(ISO date, amount)], starting at start_amount today and adding each
    following day's scheduled off hours at `hourly`.
    """
    points = [(today.isoformat(), round(start_amount, 2))]
    total = start_amount
    for offset in range(1, days + 1):
        day = today + timedelta(days=offset)
        total += off_hours[day.weekday()] * hourly
        points.append((day.isoformat(), round(total, 2)))
    return points
