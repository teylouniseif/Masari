"""
Rebuild what a scan ordered and why, from logs/decisions.jsonl alone (MAS-9).

Usage:
  python -m backtests.decision_report                 # the latest scan
  python -m backtests.decision_report --scan <id>
  python -m backtests.decision_report --list          # recent scans
"""

from __future__ import annotations

import argparse
from collections import Counter
from typing import Dict, List

from investment_strategies.decision_log import DEFAULT_DECISIONS_LOG, read_jsonl


def scans(lines: List[Dict]) -> List[str]:
    seen: List[str] = []
    for line in lines:
        if line.get("scan_id") and line["scan_id"] not in seen:
            seen.append(line["scan_id"])
    return seen


def report(lines: List[Dict], scan_id: str) -> str:
    rows = [l for l in lines if l.get("scan_id") == scan_id]
    if not rows:
        return f"No lines for scan {scan_id}."
    out = []
    summary = next((l for l in rows if l["kind"] == "scan_summary"), {})
    first = rows[0]
    out.append(f"Scan {scan_id} at {first.get('time')} (config {first.get('config_hash')}, "
               f"scoring {first.get('scoring_mode')}, SPY below SMA: {first.get('spy_below_sma')})")
    if summary:
        out.append(f"  {summary.get('symbols')} symbols in {summary.get('elapsed_seconds', 0):.0f}s; "
                   f"outcomes: {summary.get('counts')}")
    rejected = Counter(l.get("reject") for l in rows if l["kind"] == "rejected")
    out.append(f"  rejected before scoring: {dict(rejected)}")
    candidates = sorted((l for l in rows if l["kind"] == "candidate"), key=lambda l: l["rank"])
    ordered = [c for c in candidates if c.get("ordered")]
    out.append(f"  ordered: {', '.join(c['option_symbol'] for c in ordered) or 'nothing'}")
    considered = [c for c in candidates if c.get("outcome") not in ("not reached",)]
    out.append("  considered, best first:")
    for c in considered[:15]:
        tf = c.get("trend_filter") or {}
        out.append(
            f"    #{c['rank']:<3} {c['option_symbol']:<22} score {c['score']:>5.1f} "
            f"(legacy {c.get('legacy_score') and round(c['legacy_score'])}, split {c.get('split_score') and round(c['split_score'])}) "
            f"{c.get('regime')}, trend {tf.get('score')}/5 {tf.get('reason')} -> {c.get('outcome')}"
        )
    return "\n".join(out)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--log", default=DEFAULT_DECISIONS_LOG)
    p.add_argument("--scan", default=None)
    p.add_argument("--list", action="store_true")
    a = p.parse_args()
    lines = read_jsonl(a.log)
    ids = scans(lines)
    if a.list:
        print("\n".join(ids[-30:]))
        return
    if not ids:
        print(f"No scans in {a.log}.")
        return
    print(report(lines, a.scan or ids[-1]))


if __name__ == "__main__":
    main()
