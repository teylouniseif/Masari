"""
Outage alerting (MAS-35, follow-up to the MAS-34 outage).

From Nov 18 23:30 to Nov 27 09:54 the host was off: no scan, no monitor, four
open positions with no stop protection for six sessions, and nothing noticed.
A process on that host cannot report that the host is down, so alerting has
two halves:

1. Dead-man's switch (external). Every monitor run pings a check URL, e.g. a
   free healthchecks.io check with a 15-minute period and a grace time, set to
   alert by email/SMS/Slack when pings stop. The URL is read from the
   MASARI_HEARTBEAT_URL environment variable or from alerting.json
   ({"heartbeat_url": "..."}), which is gitignored. Unset = no pings.
   Successful runs ping the URL; failed runs ping URL + "/fail", so a crash
   loop alerts too. The cron wrappers ping with the process exit code.

2. Missed-run detection (local). Each monitor run records its time in the
   state file. If market-hours monitor runs were missed since the last one,
   the run logs an [outage] line with the count and the gap, so the cron log
   and the exits log show every outage after the fact.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta
from typing import Optional

import requests

ALERTING_FILE = "alerting.json"
MONITOR_INTERVAL_MINUTES = 15


def heartbeat_url() -> Optional[str]:
    url = os.environ.get("MASARI_HEARTBEAT_URL")
    if url:
        return url.strip()
    if os.path.exists(ALERTING_FILE):
        try:
            with open(ALERTING_FILE, encoding="utf-8") as handle:
                return (json.load(handle).get("heartbeat_url") or "").strip() or None
        except (OSError, json.JSONDecodeError):
            return None
    return None


def ping(suffix: str = "", body: str = "") -> bool:
    """Ping the dead-man's switch. Never raises: alerting must not break trading."""
    url = heartbeat_url()
    if not url:
        return False
    try:
        requests.post(url.rstrip("/") + suffix, data=body.encode()[:10000], timeout=10)
        return True
    except requests.RequestException as exc:
        print(f"[heartbeat] ping failed: {type(exc).__name__}")
        return False


def missed_monitor_runs(last_run: Optional[datetime], now: datetime) -> int:
    """
    Market-hours monitor slots (every 15 minutes, 09:30-16:00 ET, weekdays)
    strictly between the last run and now. Holidays count as missed, which
    errs toward alerting.
    """
    if last_run is None or now <= last_run:
        return 0
    slot = last_run.replace(second=0, microsecond=0)
    slot += timedelta(minutes=MONITOR_INTERVAL_MINUTES - slot.minute % MONITOR_INTERVAL_MINUTES)
    missed = 0
    stop = now - timedelta(minutes=1)
    while slot < stop and missed < 10_000:
        if slot.weekday() < 5 and (9, 30) <= (slot.hour, slot.minute) < (16, 0):
            missed += 1
        slot += timedelta(minutes=MONITOR_INTERVAL_MINUTES)
    return missed
