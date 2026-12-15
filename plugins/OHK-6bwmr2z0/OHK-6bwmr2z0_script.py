"""
Rate hook for the Create Node Group build item of the AWS EKS blueprint
(BP-r5apcf7e): estimates the first node group's cost for the order form from
the instance type's on-demand Linux list price, the desired node count and the
root volume size.

CloudBolt calls compute_rate each time a value of this item changes, with only
this item's own inputs and the ordering group, not the environment. Prices
therefore come from the region of the group's AWS environments, or us-east-1
when they span several regions (the line says so). The result is in
CloudBolt's global rate time unit. It never raises, because an error here
shows on the order form.
"""

import re
from decimal import Decimal

from accounts.models import Group
from costs.utils import hourly_rate
from shared_modules import eks_nodegroups
from utilities.logger import ThreadLogger

logger = ThreadLogger(__name__)

DEFAULT_REGION = "us-east-1"
# CreateNodegroup's default root volume size when diskSize is not given.
# https://docs.aws.amazon.com/eks/latest/APIReference/API_CreateNodegroup.html
DEFAULT_DISK_GIB = 20
# CreateNodegroup documents only the root volume's size, not its type, for a
# node group without a launch template. gp2 is the dearer of gp2 and gp3, so
# the estimate errs high.
ROOT_VOLUME_TYPE = "gp2"
HOURS_PER_MONTH = Decimal("730")


def _input_value(cfvs, name):
    """
    The stripped string value of the input `name` (CloudBolt appends a suffix
    such as _a123 to a build item's input names), or None when absent or blank.
    """
    pattern = re.compile(re.escape(name) + r"(_a\d+)?")
    for cfv in cfvs or []:
        try:
            field_name = cfv.field.name
        except Exception:  # noqa: BLE001
            continue
        if pattern.fullmatch(str(field_name)):
            value = str(cfv.value if cfv.value is not None else "").strip()
            return None if value in ("", "None") else value
    return None


def _int_input(cfvs, name, default, minimum):
    """An integer input, `default` when absent or unreadable, at least `minimum`."""
    raw = _input_value(cfvs, name)
    try:
        value = int(float(raw)) if raw is not None else default
    except (TypeError, ValueError):
        value = default
    return max(value, minimum)


def _hours_per_rate_unit():
    """Hours in one unit of CloudBolt's global rate time unit (730 for a month)."""
    return (Decimal(1) / hourly_rate(Decimal(1))).quantize(Decimal("1"))


def _resolve_group(group):
    """The group kwarg arrives as a Group or as its name depending on caller."""
    if group is None or isinstance(group, Group):
        return group
    return Group.objects.filter(name=str(group)).first()


def _aws_environments(group):
    """The AWS environments the ordering group is entitled to."""
    if group is None:
        return []
    return [
        env
        for env in group.get_available_environments()
        if env.resource_handler is not None
        and env.resource_handler.resource_technology.slug.startswith("aws")
    ]


def _pricing_context(group):
    """
    (resource handler, region, exact) to price from. The region is the only
    one the group's AWS environments use, else DEFAULT_REGION with exact False.
    The handler is None when the group has no AWS environment.
    """
    envs = _aws_environments(group)
    regions = sorted({env.aws_region for env in envs if env.aws_region})
    region = regions[0] if len(regions) == 1 else DEFAULT_REGION
    rh = envs[0].resource_handler.cast() if envs else None
    return rh, region, len(regions) == 1


def compute_rate(group, cfvs, pcvss, static_rate=None, **kwargs):
    """
    {"Nodes (...)": amount, "Root volumes (...)": amount} for the first node
    group in the global rate time unit. Never raises.
    """
    try:
        instance_type = _input_value(cfvs, "instance_type")
        if not instance_type:
            return Decimal(0)
        desired = _int_input(cfvs, "desired_nodes", 0, 0)
        disk = _int_input(cfvs, "disk_size", DEFAULT_DISK_GIB, 1)

        rh, region, exact = _pricing_context(_resolve_group(group))
        if rh is None:
            return {"Nodes (no AWS environment to price from)": Decimal(0)}

        hours = _hours_per_rate_unit()
        hourly, _ = eks_nodegroups.node_hourly_price(rh, region, instance_type)
        gb_month = eks_nodegroups.ebs_gb_month_price(rh, region, ROOT_VOLUME_TYPE)
        price_note = "" if exact else f", {DEFAULT_REGION} price"

        breakdown = {}
        if hourly is None:
            breakdown[f"Nodes ({instance_type}: no AWS price)"] = Decimal(0)
        else:
            nodes = Decimal(desired) * Decimal(str(hourly)) * hours
            breakdown[f"Nodes ({desired} × {instance_type}{price_note})"] = nodes.quantize(
                Decimal("0.01")
            )
        if gb_month is None:
            breakdown["Root volumes (no AWS price)"] = Decimal(0)
        else:
            # gb_month is a price per month; 730 is CloudBolt's hours per month.
            volumes = Decimal(str(gb_month)) * desired * disk * hours / HOURS_PER_MONTH
            breakdown[f"Root volumes ({desired} × {disk} GiB {ROOT_VOLUME_TYPE})"] = (
                volumes.quantize(Decimal("0.01"))
            )
        return breakdown
    except Exception as err:  # noqa: BLE001 - an error here shows on the order form
        logger.warning(f"EKS node group rate: {err}")
        return {"Estimate unavailable": Decimal(0)}
