"""Check: running EC2 instances with low CPU every day and low network over the lookback."""

from datetime import UTC, datetime

import boto3

from cost_waste_finder.config import Thresholds
from cost_waste_finder.log import warn
from cost_waste_finder.metrics import average, daily_values
from cost_waste_finder.models import Finding

CHECK_ID = "idle-ec2"
BYTES_PER_MB = 1024**2
# Days of data that may be missing at the window edges and still count as "enough history".
MISSING_DAYS_ALLOWED = 1

# EC2 PlatformDetails -> Pricing API (operatingSystem, preInstalledSw). Anything else (e.g. BYOL)
# isn't priced: a Linux price for a RHEL or SQL Server instance would under-state the saving.
PLATFORMS = {
    "Linux/UNIX": ("Linux", "NA"),
    "Red Hat Enterprise Linux": ("RHEL", "NA"),
    "Red Hat Enterprise Linux with HA": ("Red Hat Enterprise Linux with HA", "NA"),
    "SUSE Linux": ("SUSE", "NA"),
    "Ubuntu Pro": ("Ubuntu Pro", "NA"),
    "Windows": ("Windows", "NA"),
    "Windows with SQL Server Web": ("Windows", "SQL Web"),
    "Windows with SQL Server Standard": ("Windows", "SQL Std"),
    "Windows with SQL Server Enterprise": ("Windows", "SQL Ent"),
    "Linux/UNIX with SQL Server Web": ("Linux", "SQL Web"),
    "Linux/UNIX with SQL Server Standard": ("Linux", "SQL Std"),
    "Linux/UNIX with SQL Server Enterprise": ("Linux", "SQL Ent"),
}


def check(
    session: boto3.Session, region: str, thresholds: Thresholds, now: datetime | None = None
) -> list[Finding]:
    ec2 = session.client("ec2", region_name=region)
    cloudwatch = session.client("cloudwatch", region_name=region)
    now = now or datetime.now(UTC)

    findings = []
    skipped: list[str] = []  # instance IDs without enough CloudWatch history
    pages = ec2.get_paginator("describe_instances").paginate(
        Filters=[{"Name": "instance-state-name", "Values": ["running"]}]
    )
    for page in pages:
        for reservation in page["Reservations"]:
            for instance in reservation["Instances"]:
                finding = _idle_finding(cloudwatch, instance, region, thresholds, now, skipped)
                if finding:
                    findings.append(finding)
    if skipped:
        warn(
            f"idle-ec2: {len(skipped)} running server(s) not checked in {region}, not enough "
            f"CloudWatch history for {thresholds.lookback_days} days: {', '.join(skipped)}"
        )
    return findings


def _idle_finding(
    cloudwatch,
    instance: dict,
    region: str,
    thresholds: Thresholds,
    now: datetime,
    skipped: list[str],
) -> Finding | None:
    days = thresholds.lookback_days
    dims = {"InstanceId": instance["InstanceId"]}

    # History comes from CloudWatch, not LaunchTime: LaunchTime resets on every stop/start.
    cpu_days = daily_values(cloudwatch, "AWS/EC2", "CPUUtilization", dims, "Average", days, now)
    if not cpu_days or len(cpu_days) < days - MISSING_DAYS_ALLOWED:
        skipped.append(instance["InstanceId"])  # no data, or not enough history yet
        return None
    # Judge the busiest day, not the period average: one busy day in 100 (e.g. a quarterly job)
    # disappears in the average, but that instance is in use.
    busiest_day = max(cpu_days)
    if busiest_day >= thresholds.cpu_percent:
        return None

    network_bytes = sum(
        daily_values(cloudwatch, "AWS/EC2", "NetworkIn", dims, "Sum", days, now)
        + daily_values(cloudwatch, "AWS/EC2", "NetworkOut", dims, "Sum", days, now)
    )
    mb_per_day = network_bytes / BYTES_PER_MB / days
    if mb_per_day >= thresholds.network_mb_per_day:
        return None

    instance_type = instance["InstanceType"]
    operating_system, software = platform(instance)
    return Finding(
        check=CHECK_ID,
        resource_id=instance["InstanceId"],
        region=region,
        reason=(
            f"{instance_type} running, avg CPU {average(cpu_days):.1f}%, "
            f"busiest day {busiest_day:.1f}%, "
            f"network {mb_per_day:.1f} MB/day ({days} days)"
        ),
        details={
            "instance_type": instance_type,
            "operating_system": operating_system,
            "software": software,
        },
    )


def platform(instance: dict) -> tuple[str | None, str]:
    """(Pricing API operatingSystem or None if unknown, preInstalledSw)."""
    details = instance.get("PlatformDetails")
    if details is None:  # older API responses: only Windows is marked
        return ("Windows" if instance.get("Platform") == "windows" else "Linux"), "NA"
    return PLATFORMS.get(details, (None, "NA"))
