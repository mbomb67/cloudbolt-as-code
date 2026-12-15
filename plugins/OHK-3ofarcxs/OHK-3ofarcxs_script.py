"""
Rate hook for the Deploy EKS Cluster build item of the AWS EKS blueprint
(BP-r5apcf7e): estimates the cluster's control-plane cost for the order form.

CloudBolt calls compute_rate each time a value of this item changes, with only
this item's own inputs. The estimate is the EKS control-plane fee, plus the
extended-support fee when the chosen Kubernetes version is past standard
support. The result is in CloudBolt's global rate time unit. It never raises,
because an error here shows on the order form.
"""

import re
from decimal import Decimal

from costs.utils import hourly_rate
from infrastructure.models import Environment
from utilities.logger import ThreadLogger

logger = ThreadLogger(__name__)

# EKS control-plane prices in USD per cluster-hour, from
# https://aws.amazon.com/eks/pricing/ (read 2026-12-14). The prices are the
# same in the us-east-1, eu-central-1 and ap-south-1 price lists.
STANDARD_SUPPORT_HOURLY = Decimal("0.10")
EXTENDED_SUPPORT_EXTRA_HOURLY = Decimal("0.50")
STATUS_CACHE_SECONDS = 86400

FALLBACK_HOURS = Decimal("730")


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


def _hours_per_rate_unit():
    """Hours in one unit of CloudBolt's global rate time unit (730 for a month)."""
    return (Decimal(1) / hourly_rate(Decimal(1))).quantize(Decimal("1"))


def _version_statuses(env):
    """
    {Kubernetes version: support status} for every version EKS lists in the
    environment's region, the same paged call as the Kubernetes Version list
    on the order form (Deploy EKS Cluster's list_available_cluster_versions).
    https://docs.aws.amazon.com/eks/latest/APIReference/API_DescribeClusterVersions.html
    """
    client = env.resource_handler.cast().get_boto3_client(env.aws_region, "eks")
    statuses = {}
    token = None
    while True:
        params = {"clusterType": "eks", "includeAll": True}
        if token:
            params["nextToken"] = token
        page = client.describe_cluster_versions(**params)
        for item in page.get("clusterVersions", []):
            raw = item.get("versionStatus") or item.get("status") or ""
            if item.get("clusterVersion") and raw:
                statuses[str(item["clusterVersion"])] = str(raw).upper().replace("-", "_")
        token = page.get("nextToken")
        if not token:
            break
    return statuses


def _version_status(env_id, version):
    """
    EKS's support status for a Kubernetes version in the environment's region
    (STANDARD_SUPPORT, EXTENDED_SUPPORT or UNSUPPORTED), or None when it cannot
    be read. The region's statuses are kept in CloudBolt's cache for a day.
    """
    from django.core.cache import cache

    env = Environment.objects.get(id=int(env_id))
    key = f"eks_version_statuses:{env.aws_region}"
    try:
        statuses = cache.get(key)
    except Exception:  # noqa: BLE001 - a cache outage must not stop the estimate
        statuses = None
    if not statuses:
        statuses = _version_statuses(env)
        if statuses:
            try:
                cache.set(key, statuses, STATUS_CACHE_SECONDS)
            except Exception:  # noqa: BLE001
                pass
    return statuses.get(str(version))


def compute_rate(group, cfvs, pcvss, static_rate=None, **kwargs):
    """
    {"Control plane": amount, "Extended support": amount} for the cluster in
    the global rate time unit; the second line only for a version past
    standard support. Never raises.
    """
    try:
        hours = _hours_per_rate_unit()
    except Exception as err:  # noqa: BLE001
        logger.warning(f"EKS cluster rate: no rate time unit: {err}")
        hours = FALLBACK_HOURS
    breakdown = {"Control plane": (STANDARD_SUPPORT_HOURLY * hours).quantize(Decimal("0.01"))}
    try:
        env_id = _input_value(cfvs, "env_id")
        version = _input_value(cfvs, "k8s_version")
        if env_id and version:
            status = None
            try:
                status = _version_status(env_id, version)
            except Exception as err:  # noqa: BLE001 - the fee is an estimate
                logger.warning(f"EKS cluster rate: no support status for {version}: {err}")
            if status == "EXTENDED_SUPPORT":
                breakdown["Extended support"] = (
                    EXTENDED_SUPPORT_EXTRA_HOURLY * hours
                ).quantize(Decimal("0.01"))
    except Exception as err:  # noqa: BLE001
        logger.warning(f"EKS cluster rate: {err}")
    return breakdown
