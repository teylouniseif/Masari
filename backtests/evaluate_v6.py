"""
MAS-24: score the v6 window against the plan pre-registered in HISTORY.md
(phase v6, MAS-21). Run it any time to see progress; the verdict only counts
once 40 v6 trades have closed.

Trades belong to v6 when their tracking record carries the v6 config hash.
P&L comes from fills (entry_fill_price / exit_fill_price, MAS-7); records
without a fill are listed, not guessed. Max drawdown comes from Alpaca's
portfolio history since go-live.

Read-only.

Usage:
  python -m backtests.evaluate_v6
  python -m backtests.evaluate_v6 --config config/v6.json --state alpaca_sandbox_positions.json
"""

from __future__ import annotations

import argparse
import json
from typing import Dict, List

import numpy as np

from investment_strategies.alpaca_data_fetcher import AlpacaDataFetcher
from investment_strategies.options_buy_strategy import criteria_from_config, criteria_hash

WINDOW = 40


def fill_pnl(t: Dict) -> float | None:
    entry, exit_ = t.get("entry_fill_price"), t.get("exit_fill_price")
    if entry is None or exit_ is None:
        return None
    return (exit_ - entry) * t["position_size"] * 100 + (t.get("realized_pnl") or 0.0)


def max_drawdown(equity: List[float]) -> float:
    peak, worst = -np.inf, 0.0
    for e in equity:
        peak = max(peak, e)
        worst = min(worst, e / peak - 1)
    return worst


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--config", default="config/v6.json")
    p.add_argument("--state", default="alpaca_sandbox_positions.json")
    a = p.parse_args()
    h = criteria_hash(criteria_from_config(a.config))
    state = json.load(open(a.state))
    closed = [t for t in state.get("closed_positions", []) if t.get("config_hash") == h]
    still_open = [t for t in state.get("open_positions", []) if t.get("config_hash") == h]
    unfilled = state.get("unfilled_entries", [])

    print(f"v6 (config {h}): {len(closed)} closed of the {WINDOW}-trade window, {len(still_open)} open")
    priced = [(t, fill_pnl(t)) for t in closed]
    missing = [t["id"] for t, pnl in priced if pnl is None]
    pnls = [pnl for _, pnl in priced if pnl is not None]
    if missing:
        print(f"  {len(missing)} closed without both fills (excluded): {', '.join(missing[:10])}")
    if not pnls:
        print("  Nothing to score yet.")
        return

    wins, losses = [x for x in pnls if x > 0], [x for x in pnls if x <= 0]
    avg_win = float(np.mean(wins)) if wins else 0.0
    avg_loss = float(-np.mean(losses)) if losses else 0.0
    win_rate = len(wins) / len(pnls)
    breakeven = avg_loss / (avg_win + avg_loss) if avg_win + avg_loss > 0 else float("nan")
    slips = [t["exit_slippage"] for t in closed if t.get("exit_slippage") is not None]
    entry_slips = [t["entry_slippage"] for t in closed + still_open if t.get("entry_slippage") is not None]
    v6_entries = len(closed) + len(still_open)
    v6_unfilled = [u for u in unfilled if u.get("time", "") >= min(
        (str(t.get("entry_date")) for t in closed + still_open), default="9")]
    fill_rate = v6_entries / (v6_entries + len(v6_unfilled)) if v6_entries else float("nan")

    print(f"  P&L from fills:        {sum(pnls):+,.0f} over {len(pnls)} trades")
    print(f"  win rate:              {win_rate:.0%} (break-even at this win/loss ratio: {breakeven:.0%})")
    print(f"  average win / loss:    +{avg_win:,.0f} / -{avg_loss:,.0f}")
    print(f"  exit slippage vs mid:  {np.mean(slips):+.3f}/share over {len(slips)} exits" if slips
          else "  exit slippage vs mid:  no data")
    print(f"  entry slippage vs mid: {np.mean(entry_slips):+.3f}/share over {len(entry_slips)} entries"
          if entry_slips else "  entry slippage vs mid: no data")
    print(f"  entry fill rate:       {fill_rate:.0%} ({len(v6_unfilled)} unfilled)")
    reasons: Dict[str, int] = {}
    for t in closed:
        reasons[t.get("exit_reason")] = reasons.get(t.get("exit_reason"), 0) + 1
    print(f"  exits by reason:       {reasons}")
    shadow = sum(len(t.get("shadow_exits") or []) for t in closed + still_open)
    print(f"  shadow exits logged:   {shadow}")

    first = min(str(t.get("entry_date"))[:10] for t in closed + still_open)
    try:
        hist = AlpacaDataFetcher()._request("GET", "v2/account/portfolio/history",
                                            params={"start": f"{first}T00:00:00Z", "timeframe": "1D"})
        equity = [e for e in hist.get("equity") or [] if e]
        if equity:
            print(f"  equity since {first}:  {equity[0]:,.0f} -> {equity[-1]:,.0f}, "
                  f"max drawdown {max_drawdown(equity):.1%}")
    except Exception as exc:
        print(f"  equity history unavailable: {type(exc).__name__}")

    if len(pnls) < WINDOW:
        print(f"\nNo verdict: {WINDOW - len(pnls)} more trades to the pre-registered {WINDOW}.")
        return
    passed = sum(pnls) >= 0 and win_rate > breakeven
    print(f"\nVERDICT ({len(pnls)} trades): {'PASS' if passed else 'FAIL'} "
          "(pass bar: P&L from fills >= 0 and win rate above break-even)")


if __name__ == "__main__":
    main()
