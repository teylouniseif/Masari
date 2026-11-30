"""
Earnings dates (MAS-31).

Alpaca has no earnings calendar, so dates come from Nasdaq's public calendar
endpoint (api.nasdaq.com/api/calendar/earnings?date=YYYY-MM-DD), which lists
every company reporting on a given day. Only dates are requested; nothing about
the account is sent. Each day's list is cached on disk (past days never change,
future days are refreshed once a day), so a scan costs at most one request per
uncached day in its look-ahead window.

The live filter (skip_earnings_within_days) is OFF by default: whether holding
through a report hurts this strategy is tested first by
backtests/earnings_hypothesis.py.
"""

from __future__ import annotations

import json
import os
from datetime import date, datetime, timedelta
from typing import Dict, Iterable, List, Optional, Set

import requests

from .state_store import atomic_write_json

NASDAQ_URL = "https://api.nasdaq.com/api/calendar/earnings"
DEFAULT_CACHE = os.path.join("logs", "earnings_cache.json")
_HEADERS = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}


class EarningsCalendar:
    def __init__(self, cache_path: str = DEFAULT_CACHE, timeout: float = 15.0):
        self.cache_path = cache_path
        self.timeout = timeout
        self._cache: Dict[str, Dict] = {}
        if os.path.exists(cache_path):
            try:
                with open(cache_path, encoding="utf-8") as handle:
                    self._cache = json.load(handle)
            except (OSError, json.JSONDecodeError):
                self._cache = {}
        self._dirty = False

    def symbols_reporting_on(self, day: date) -> Optional[Set[str]]:
        """Symbols reporting on `day`; None if the source could not be reached."""
        key = day.isoformat()
        entry = self._cache.get(key)
        today = date.today().isoformat()
        fresh = entry is not None and (key < today or entry.get("fetched") == today)
        if not fresh:
            try:
                resp = requests.get(
                    NASDAQ_URL, params={"date": key}, headers=_HEADERS, timeout=self.timeout
                )
                resp.raise_for_status()
                rows = ((resp.json() or {}).get("data") or {}).get("rows") or []
                entry = {
                    "fetched": today,
                    "symbols": sorted({r["symbol"].upper() for r in rows if r.get("symbol")}),
                }
                self._cache[key] = entry
                self._dirty = True
            except (requests.RequestException, ValueError, KeyError) as exc:
                print(f"[earnings] could not fetch {key}: {type(exc).__name__}: {exc}")
                if entry is None:
                    return None
        return set(entry["symbols"])

    def next_report(self, symbol: str, start: date, days: int) -> Optional[date]:
        """First report date for `symbol` in [start, start + days], or None."""
        wanted = _normalize(symbol)
        for offset in range(days + 1):
            day = start + timedelta(days=offset)
            if day.weekday() >= 5:
                continue
            reporting = self.symbols_reporting_on(day)
            if reporting and wanted in {_normalize(s) for s in reporting}:
                return day
        return None

    def reports_between(self, symbols: Iterable[str], start: date, end: date) -> Dict[str, List[date]]:
        wanted = {_normalize(s): s for s in symbols}
        out: Dict[str, List[date]] = {}
        day = start
        while day <= end:
            if day.weekday() < 5:
                for s in self.symbols_reporting_on(day) or ():
                    original = wanted.get(_normalize(s))
                    if original:
                        out.setdefault(original, []).append(day)
            day += timedelta(days=1)
        return out

    def save(self) -> None:
        if self._dirty:
            atomic_write_json(self.cache_path, self._cache)
            self._dirty = False


def _normalize(symbol: str) -> str:
    return symbol.upper().replace(".", "").replace("-", "").replace("/", "")
