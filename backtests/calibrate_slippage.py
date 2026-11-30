"""
Measure real exit slippage against the backtests' fill reference.

The exit backtests fill at the hourly option bar's close minus --slippage
(default 2%). This compares every real sell fill with the close of the hourly
bar it filled in. Measured on Nov 30, 2026 over 99 exits: median -6.5%,
mean -11.8%, -14.6% for the 68 fills before 10:30 ET. At 2% the model was $8,741
kinder than reality on those exits, nearly all of the "same trades, clean
fills" improvement. Use --slippage at or near the mean when quoting dollar
figures from the backtests.

Read-only (GET only).

Usage:
  python -m backtests.calibrate_slippage
"""

from __future__ import annotations

import statistics
from datetime import date, timedelta
from zoneinfo import ZoneInfo

from backtests.backtest_exits import load_option_bars, with_retries
from backtests.backtest_technical_entry import load_trades
from investment_strategies.alpaca_data_fetcher import AlpacaDataFetcher

ET = ZoneInfo("America/New_York")


def main() -> None:
    f = AlpacaDataFetcher()
    trades = [t for t in load_trades(f, date(2026, 8, 1)) if t.exit_time]
    rows = []
    for t in trades:
        bars = with_retries(lambda t=t: load_option_bars(
            f, t.option_symbol, t.exit_time - timedelta(hours=3), t.exit_time + timedelta(hours=2)))
        same = [c for ts, c in bars if ts <= t.exit_time < ts + timedelta(hours=1)]
        if same:
            rows.append((t.exit_price / same[0] - 1, t, same[0]))
    if not rows:
        print("No exits matched to bars.")
        return
    gaps = sorted(r[0] for r in rows)
    print(f"exits matched to an hourly bar: {len(rows)} of {len(trades)}")
    print(f"fill vs that bar's close: median {statistics.median(gaps):+.1%}, mean {statistics.mean(gaps):+.1%}")
    print("p10/p25/p75/p90: " + ", ".join(f"{gaps[int(len(gaps) * q)]:+.1%}" for q in (.1, .25, .75, .9)))
    for label, test in (("before 10:30 ET", lambda m: m < 630), ("from 10:30 ET", lambda m: m >= 630)):
        sub = [r[0] for r in rows
               if test(r[1].exit_time.astimezone(ET).hour * 60 + r[1].exit_time.astimezone(ET).minute)]
        if sub:
            print(f"  {label}: n={len(sub)} median {statistics.median(sub):+.1%} mean {statistics.mean(sub):+.1%}")
    kinder = sum((close * 0.98 - t.exit_price) * t.qty * 100 for _, t, close in rows)
    print(f"the default 2% model is ${kinder:+,.0f} kinder than the real fills on these exits")


if __name__ == "__main__":
    main()
