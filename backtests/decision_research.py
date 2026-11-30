"""
Research on the decision log (logs/decisions.jsonl). Read-only.

Every scan logs its pooled candidates: each stock's top contracts by score,
plus the split-scoring pick and the best 21+ DTE contract. Each candidate can
be priced after the fact from Alpaca's hourly option bars, as if it had been
bought at its ask when it was logged and managed by the frozen live exits
(50% stop, exit at 5 DTE; see backtests/backtest_exits.py). Trades too recent
to have finished are marked to the last bar.

Subcommands (each prints sample sizes; none changes anything live):

  range     MAS-16  how often the top-ranked candidate was a range-mode trade
                    the trend filter rejected, and what range trades returned
  dte       MAS-20  the best 7-45 DTE pick of each scan vs the best 21-45 DTE
                    pick of the same stock, under the same exits
  weights   MAS-33  each score component against the candidate's outcome
  split     MAS-29  legacy pick vs split pick per scan

Usage:
  python -m backtests.decision_research range
  python -m backtests.decision_research dte --slippage 0.10
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Dict, List, Optional

import numpy as np

from backtests.backtest_exits import RULE_SETS, load_option_bars, simulate, with_retries
from backtests.backtest_technical_entry import Trade, _ts, parse_option_symbol
from investment_strategies.alpaca_data_fetcher import AlpacaDataFetcher
from investment_strategies.decision_log import DEFAULT_DECISIONS_LOG, read_jsonl

LIVE_RULES = next(r for r in RULE_SETS if r.name == "live_now")


class Pricer:
    """Outcome of buying a logged candidate at its ask, under the live exits."""

    def __init__(self, slippage: float):
        self.fetcher = AlpacaDataFetcher()
        self.slippage = slippage
        self._cache: Dict[tuple, Optional[float]] = {}

    def pnl_per_contract(self, line: Dict) -> Optional[float]:
        key = (line["option_symbol"], line["time"][:13])
        if key in self._cache:
            return self._cache[key]
        parsed = parse_option_symbol(line["option_symbol"] or "")
        if not parsed or not line.get("ask"):
            self._cache[key] = None
            return None
        und, expiry, typ, strike = parsed
        start = _ts(line["time"])
        end = min(datetime.now(timezone.utc) - timedelta(minutes=20),
                  datetime.combine(expiry, datetime.min.time(), timezone.utc) + timedelta(hours=21))
        if end <= start:
            self._cache[key] = None
            return None
        bars = [b for b in with_retries(lambda: load_option_bars(self.fetcher, line["option_symbol"], start, end))
                if b[0] > start]
        trade = Trade(line["option_symbol"], und, typ, strike, expiry, 1, start, float(line["ask"]))
        result = simulate(trade, bars, [], LIVE_RULES, self.slippage)
        self._cache[key] = None if result.reason == "no data" else result.pnl
        return self._cache[key]


def by_scan(lines: List[Dict]) -> Dict[str, List[Dict]]:
    out: Dict[str, List[Dict]] = defaultdict(list)
    for line in lines:
        if line.get("kind") == "candidate":
            out[line["scan_id"]].append(line)
    return out


def summary(label: str, pnls: List[Optional[float]]) -> str:
    pnls = [p for p in pnls if p is not None]
    if not pnls:
        return f"  {label:<44} n=0"
    return (f"  {label:<44} n={len(pnls):<4} total {sum(pnls):>+8,.0f}  "
            f"avg {np.mean(pnls):>+6.0f}  win {np.mean([p > 0 for p in pnls]):.0%}")


def cmd_range(lines: List[Dict], pricer: Pricer) -> None:
    scans = by_scan(lines)
    tops = [min(c, key=lambda l: l["rank"]) for c in scans.values()]
    rejected_range = [t for t in tops if t.get("regime") == "range"
                      and not (t.get("trend_filter") or {}).get("take", True)]
    print(f"{len(scans)} scans. Top-ranked candidate was range mode in "
          f"{sum(t.get('regime') == 'range' for t in tops)}, and a range trade the trend "
          f"filter rejected in {len(rejected_range)}.")
    best = [min(c, key=lambda l: l["rank"]) for c in scans.values()]
    for regime in ("range", "breakout_up", "breakout_down"):
        group = [b for b in best if b.get("regime") == regime]
        print(summary(f"top pick, regime {regime}", [pricer.pnl_per_contract(b) for b in group]))


def cmd_dte(lines: List[Dict], pricer: Pricer) -> None:
    pairs = []
    for cands in by_scan(lines).values():
        top = min(cands, key=lambda l: l["rank"])
        same = [c for c in cands if c["symbol"] == top["symbol"] and c["dte"] >= 21]
        if not same:
            continue
        alt = min(same, key=lambda l: l["rank"])
        pairs.append((top, alt))
    print(f"{len(pairs)} scans where the top stock also had a 21-45 DTE candidate.")
    print(summary("chosen (7-45 DTE)", [pricer.pnl_per_contract(t) for t, _ in pairs]))
    print(summary("best 21-45 DTE, same stock", [pricer.pnl_per_contract(a) for _, a in pairs]))
    short = [(t, a) for t, a in pairs if t["dte"] < 21]
    print(f"  of which the chosen contract was under 21 DTE: {len(short)}")


def cmd_split(lines: List[Dict], pricer: Pricer) -> None:
    legacy, split = [], []
    for cands in by_scan(lines).values():
        top = min(cands, key=lambda l: l["rank"])
        legacy.append(top)
        picks = [c for c in cands if c.get("split_pick")]
        if picks:
            split.append(max(picks, key=lambda l: l.get("split_score") or 0))
    print(summary("legacy top pick per scan", [pricer.pnl_per_contract(l) for l in legacy]))
    print(summary("split top pick per scan", [pricer.pnl_per_contract(l) for l in split]))


def cmd_weights(lines: List[Dict], pricer: Pricer) -> None:
    cands = [l for l in lines if l.get("kind") == "candidate"]
    rows = []
    for c in cands:
        pnl = pricer.pnl_per_contract(c)
        if pnl is None or not c.get("ask"):
            continue
        tf = c.get("trend_filter") or {}
        rows.append({
            "return": pnl / (100 * float(c["ask"])),
            "legacy_score": c.get("legacy_score"), "split_score": c.get("split_score"),
            "rsi": c.get("rsi"), "momentum": c.get("momentum"),
            "breakout": 1.0 if c.get("regime") != "range" else 0.0,
            "trend_score": tf.get("score"), "abs_delta": abs(c.get("delta") or 0),
            "breakeven_ratio": c.get("breakeven_ratio"), "dte": c.get("dte"),
            "iv_percentile": c.get("iv_percentile"),
        })
    print(f"{len(rows)} priced candidates from {len(cands)} logged.")
    if len(rows) < 10:
        print("Too few to say anything yet.")
        return
    y = np.array([r["return"] for r in rows])
    print(f"  {'component':<18} {'n':>5} {'corr with return':>17}")
    for key in [k for k in rows[0] if k != "return"]:
        pairs = [(r[key], yy) for r, yy in zip(rows, y) if r[key] is not None]
        if len(pairs) < 10:
            continue
        xs, ys = np.array(pairs, dtype=float).T
        corr = float(np.corrcoef(xs, ys)[0, 1]) if xs.std() > 0 else float("nan")
        print(f"  {key:<18} {len(pairs):>5} {corr:>+17.2f}")
    print("Candidates of one scan are correlated with each other; treat these as leads, not weights.")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("command", choices=["range", "dte", "weights", "split"])
    p.add_argument("--log", default=DEFAULT_DECISIONS_LOG)
    p.add_argument("--slippage", type=float, default=0.10,
                   help="Exit fill below the hourly close (default 10%%, from measured fills; "
                        "see backtests/calibrate_slippage.py).")
    a = p.parse_args()
    lines = read_jsonl(a.log)
    if not lines:
        print(f"No decisions in {a.log} yet.")
        return
    pricer = Pricer(a.slippage)
    {"range": cmd_range, "dte": cmd_dte, "weights": cmd_weights, "split": cmd_split}[a.command](lines, pricer)


if __name__ == "__main__":
    main()
