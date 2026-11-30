"""
Append-only JSONL logs of what the bot decided and why (MAS-9, MAS-17).

logs/decisions.jsonl   one line per pooled scan candidate (the top contracts of
                       every symbol that reached scoring) plus one line per
                       symbol rejected before scoring, with the reason. Every
                       line carries the scan id, so a scan can be rebuilt from
                       the file alone (backtests/decision_report.py).
logs/exits.jsonl       one line per exit decision the monitor takes, defers, or
                       (in shadow) would have taken.

Lines are small and written with a single write() call in append mode, which
keeps concurrent writers (scan and monitor) from interleaving within a line.
"""

from __future__ import annotations

import json
import math
import os
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional

DEFAULT_DECISIONS_LOG = os.path.join("logs", "decisions.jsonl")
DEFAULT_EXITS_LOG = os.path.join("logs", "exits.jsonl")


def _clean(value: Any) -> Any:
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {k: _clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean(v) for v in value]
    if hasattr(value, "item"):  # numpy scalars
        return value.item()
    return value


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def new_scan_id() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:6]


class JsonlLog:
    def __init__(self, path: Optional[str]):
        self.path = path

    def write(self, record: Dict[str, Any]) -> None:
        if not self.path:
            return
        directory = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(directory, exist_ok=True)
        line = json.dumps(_clean(record), default=str, separators=(",", ":")) + "\n"
        with open(self.path, "a", encoding="utf-8") as handle:
            handle.write(line)

    def write_many(self, records: Iterable[Dict[str, Any]]) -> None:
        records = list(records)
        if not self.path or not records:
            return
        directory = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(directory, exist_ok=True)
        payload = "".join(
            json.dumps(_clean(r), default=str, separators=(",", ":")) + "\n" for r in records
        )
        with open(self.path, "a", encoding="utf-8") as handle:
            handle.write(payload)


def read_jsonl(path: str) -> List[Dict[str, Any]]:
    if not os.path.exists(path):
        return []
    out = []
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if line:
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    return out
