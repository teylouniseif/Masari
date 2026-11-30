"""
MAS-31: did holding through an earnings report hurt?

Tags every real trade whose holding period (entry date through exit date, or
today if still open) contained the underlying's earnings report, and compares
those trades with the rest: count, P&L, win rate, and the share that lost half
their premium or more (the stop-loss level). Dates from the Nasdaq calendar
(investment_strategies/earnings.py), cached in logs/earnings_cache.json.

Read-only: GET requests to Alpaca and to the Nasdaq calendar.

Usage:
  python -m backtests.earnings_hypothesis
"""

from __future__ import annotations

from datetime import date, datetime, timezone

import numpy as np

from backtests.backtest_combined import load_all_orders, pair_trades
from investment_strategies.alpaca_data_fetcher import AlpacaDataFetcher
from investment_strategies.earnings import EarningsCalendar


def main() -> None:
    fetcher = AlpacaDataFetcher()
    trades, _, _ = pair_trades(fetcher, load_all_orders(fetcher))
    trades = [t for t in trades if t.pnl is not None]
    if not trades:
        print("No trades.")
        return
    cal = EarningsCalendar()
    today = datetime.now(timezone.utc).date()
    start = min(t.entry_time.date() for t in trades)
    reports = cal.reports_between({t.underlying for t in trades}, start, today)
    cal.save()

    def spans(t) -> bool:
        end = t.exit_time.date() if t.exit_time else today
        return any(t.entry_time.date() <= d <= end for d in reports.get(t.underlying, []))

    def line(label, group):
        if not group:
            print(f"  {label:<30} {0:>4}")
            return
        pnls = [t.pnl for t in group]
        halved = [t for t in group if t.exit_price is not None and t.exit_price <= 0.5 * t.entry_price]
        print(f"  {label:<30} {len(group):>4} {sum(pnls):>+9,.0f} {np.mean([p > 0 for p in pnls]):>6.0%} "
              f"{np.mean(pnls):>+9.0f} {len(halved) / len(group):>8.0%}")

    through = [t for t in trades if spans(t)]
    clear = [t for t in trades if not spans(t)]
    print(f"{len(trades)} trades {start} to {today}; earnings dates found for "
          f"{len(reports)} of {len({t.underlying for t in trades})} underlyings")
    print(f"  {'Group':<30} {'N':>4} {'P&L':>9} {'Win %':>6} {'Avg':>9} {'Lost>=50%':>8}")
    line("held through earnings", through)
    line("no earnings in hold", clear)
    for t in through:
        days = [d for d in reports[t.underlying] if t.entry_time.date() <= d]
        print(f"    {t.option_symbol:<22} bought {t.entry_time:%Y-%m-%d} report {days[0]} "
              f"P&L {t.pnl:+.0f}")


if __name__ == "__main__":
    main()
