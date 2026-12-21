"""Early warning when the deployment VM's memory use is high.

The gateway's memory guard only acts at the last moment (about 8% of memory
left) by stopping research. Between the 2026-12-19 and 12-21 boots memory
reached 88% of the 8 GiB VM four times with no kill and nothing told the
operator. This check reads the same /proc/meminfo figures the gateway uses and
raises one warning at 70%.

It never pauses trading: the check carries no action scope and the alert is a
warning, which the order admission gate ignores. One alert stays open and is
updated with the latest and highest readings instead of a new alert for every
spike; resolving it re-arms the warning.
"""
from __future__ import annotations

from datetime import datetime
import re

from sqlalchemy.orm import Session

from app.models import Notification
from app.services.notifications import create_notification

WARN_USED_FRACTION = 0.70
CATEGORY = "resources"
SOURCE = "vm_memory"
MEMINFO_PATH = "/proc/meminfo"


def parse_meminfo(text: str) -> dict | None:
    def kib(field: str) -> int | None:
        match = re.search(rf"^{field}:\s+(\d+)\s+kB", text, re.M)
        return int(match.group(1)) * 1024 if match else None

    total, available = kib("MemTotal"), kib("MemAvailable")
    if not total or available is None:
        return None
    used = max(0, total - available)
    return {"total_bytes": total, "available_bytes": available, "used_bytes": used,
            "used_fraction": round(used / total, 4)}


def read_memory(path: str | None = None) -> dict | None:
    """None where the host has no /proc/meminfo (macOS, tests): no check then."""
    try:
        with open(path or MEMINFO_PATH, encoding="utf-8") as handle:
            return parse_meminfo(handle.read())
    except OSError:
        return None


def _gib(value: int) -> str:
    return f"{value / 1024 ** 3:.1f} GiB"


def memory_check(reading: dict | None) -> dict | None:
    if reading is None:
        return None
    high = reading["used_fraction"] >= WARN_USED_FRACTION
    share = f"{reading['used_fraction']:.0%}"
    return {
        "key": "resources.memory", "category": "resources", "metric": "vm_memory_used_fraction",
        "status": "warning" if high else "clear",
        "message": (f"VM memory use is {share} ({_gib(reading['used_bytes'])} of {_gib(reading['total_bytes'])})."
                    if high else f"VM memory use is {share}."),
        "value": dict(reading), "threshold": {"warn_used_fraction": WARN_USED_FRACTION},
        "details": {}, "action_scope": "none",
    }


def record_memory_warning(db: Session, reading: dict | None, now: datetime) -> Notification | None:
    """Open, or update, the single memory warning. The caller commits."""
    if reading is None or reading["used_fraction"] < WARN_USED_FRACTION:
        return None
    seen = {"at": now.isoformat(), "used_bytes": reading["used_bytes"], "used_fraction": reading["used_fraction"]}
    open_alert = (
        db.query(Notification)
        .filter(Notification.category == CATEGORY, Notification.source == SOURCE, Notification.status != "resolved")
        .order_by(Notification.id.desc()).first()
    )
    if open_alert is not None:
        payload = dict(open_alert.payload or {})
        peak = payload.get("peak") or seen
        payload.update({
            "latest": seen,
            "peak": seen if seen["used_fraction"] >= peak.get("used_fraction", 0) else peak,
            "observations": int(payload.get("observations") or 1) + 1,
        })
        open_alert.payload = payload
        return open_alert
    return create_notification(
        db, category=CATEGORY, severity="warning", source=SOURCE,
        title=f"VM memory use reached {reading['used_fraction']:.0%}",
        message=(f"{_gib(reading['used_bytes'])} of {_gib(reading['total_bytes'])} in use, above the "
                 f"{WARN_USED_FRACTION:.0%} warning level. Trading is not paused. The hourly record in "
                 "/api/startup (resources.hourly_peaks) names the processes holding the memory. "
                 "Resolve this alert to be warned again."),
        payload={"first": seen, "latest": seen, "peak": seen, "observations": 1,
                 "total_bytes": reading["total_bytes"], "warn_used_fraction": WARN_USED_FRACTION},
    )
