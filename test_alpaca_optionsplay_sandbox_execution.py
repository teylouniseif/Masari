"""
Run OptionsBuyStrategy and route decisions to Alpaca paper-trading options orders.

Usage:
  python3 test_alpaca_optionsplay_sandbox_execution.py             # scan and preview
  python3 test_alpaca_optionsplay_sandbox_execution.py --submit    # scan and buy
  python3 test_alpaca_optionsplay_sandbox_execution.py --monitor --submit
      # check previously-bought positions against live prices and sell-to-close any
      # that hit an exit condition (stop loss, time decay, technical or Greek signal)
  python3 test_alpaca_optionsplay_sandbox_execution.py --config config/v6.json ...
      # run with the settings in a config file (cron uses config/v6.json)

With --submit, both modes do nothing while the market is closed.

State-file discipline (MAS-6): the monitor holds the state lock for its whole
run; the scan scans WITHOUT the lock (it takes ~minutes), then takes the lock,
reloads the file and only then places orders and saves. Neither can overwrite
the other's changes.
"""

import argparse
from datetime import datetime

from investment_strategies import heartbeat
from investment_strategies.alpaca_data_fetcher import AlpacaDataFetcher
from investment_strategies.alpaca_optionsplay_sandbox import (
    AlpacaOptionsPlaySandboxExecutor,
)
from investment_strategies.earnings import EarningsCalendar
from investment_strategies.options_buy_strategy import (
    DEFAULT_POSITIONS_STORE,
    OptionsBuyStrategy,
    criteria_from_config,
)
from investment_strategies.state_store import state_lock
from investment_strategies.stock_screener import StockScreener


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Scan and execute options strategy decisions with Alpaca paper trading."
    )
    parser.add_argument(
        "--submit",
        default=False,
        action="store_true",
        help="Actually submit paper orders (default: preview impact only).",
    )
    parser.add_argument(
        "--symbols",
        nargs="+",
        default=None,
        help="Symbols to scan. Defaults to the full S&P 500 (fetched from Wikipedia).",
    )
    parser.add_argument(
        "--max-orders",
        type=int,
        default=1,
        help="Max number of top opportunities to execute.",
    )
    parser.add_argument(
        "--monitor",
        action="store_true",
        help="Instead of scanning for new entries, check tracked open positions against "
        "live Alpaca prices and sell-to-close any that hit an exit condition.",
    )
    parser.add_argument(
        "--positions-file",
        default=DEFAULT_POSITIONS_STORE,
        help="Where open/closed position tracking is persisted between runs.",
    )
    parser.add_argument(
        "--config",
        default=None,
        help="JSON file of OptionsBuyCriteria overrides (e.g. config/v6.json).",
    )
    parser.add_argument(
        "--decisions-log",
        default="logs/decisions.jsonl",
        help="Where scan decisions are appended (MAS-9). Empty string disables.",
    )
    parser.add_argument(
        "--exits-log",
        default="logs/exits.jsonl",
        help="Where exit decisions are appended (MAS-17). Empty string disables.",
    )
    args = parser.parse_args()

    criteria = criteria_from_config(args.config)
    alpaca_fetcher = AlpacaDataFetcher()
    account = alpaca_fetcher.ensure_paper_account()
    print(
        f"Connected to Alpaca paper account {account.get('account_number')} "
        f"(status={account.get('status')})."
    )

    # Outside market hours quotes, IV and Greeks are stale, and any order only
    # queues for the open at a price picked from them. Previews still run.
    if args.submit and not alpaca_fetcher.is_market_open():
        print("Market is closed; not trading on stale quotes.")
        return

    strategy = OptionsBuyStrategy(
        alpaca_fetcher,
        criteria=criteria,
        decisions_log=args.decisions_log or None,
        exits_log=args.exits_log or None,
        earnings_calendar=EarningsCalendar() if criteria.skip_earnings_within_days > 0 else None,
    )
    print(f"Config: {args.config or 'defaults'} (hash {strategy.config_hash})")
    executor = AlpacaOptionsPlaySandboxExecutor(alpaca_fetcher, strategy=strategy)

    if args.monitor:
        with state_lock(args.positions_file):
            strategy.load_positions(args.positions_file)
            run_monitor(args, strategy, executor)
            strategy.save_positions(args.positions_file)
        # The cron wrapper pings the dead-man's switch with this run's exit code.
        return

    run_scan(args, strategy, executor, alpaca_fetcher)


def run_monitor(args, strategy, executor) -> None:
    now = datetime.now()
    last = strategy.state_meta.get("last_monitor_at")
    if args.submit:
        missed = heartbeat.missed_monitor_runs(
            datetime.fromisoformat(last) if last else None, now
        )
        if missed > 1:
            message = (
                f"[outage] {missed} market-hours monitor runs missed since {last}; "
                f"open positions had no exit checks in that time"
            )
            print(message)
            strategy.exits_log.write({"time": now.isoformat(), "kind": "outage",
                                      "missed_runs": missed, "last_run": last})
            heartbeat.ping("/log", message)
        strategy.state_meta["last_monitor_at"] = now.isoformat()

    print(f"Monitoring {len(strategy.open_positions)} open position(s)...")
    results = executor.monitor_and_close(submit_order=args.submit)
    if not results:
        print("No open positions met an exit condition.")
    for result in results:
        print(f"\nClosing {result.option_symbol}")
        for event in result.events:
            print(f"  {event}")
        if result.error:
            print(f"  Error: {result.error}")
            continue
        print(f"  Payload: {result.payload}")
        if result.submitted:
            print(f"  Order response: {result.response}")
        else:
            print("  Not submitted (--submit not set).")

    if strategy.closed_positions:
        print("\nClosed positions:")
        for position in strategy.closed_positions[-20:]:
            pnl = position.get("final_pnl")
            pnl_str = f"${pnl:.2f}" if isinstance(pnl, (int, float)) else "unknown"
            fill = " (exit fill pending)" if position.get("exit_fill_pending") else ""
            print(
                f"  {position['id']}: {position.get('exit_reason')} -> P&L {pnl_str}{fill}"
            )


def run_scan(args, strategy, executor, alpaca_fetcher) -> None:
    # Read-only view of the state for the scan itself (cooldowns read the
    # closed positions); it is reloaded under the lock before anything is placed.
    strategy.load_positions(args.positions_file)

    symbols = args.symbols
    if symbols is None:
        sp500 = StockScreener(alpaca_fetcher).get_sp500_stocks()
        if sp500.empty:
            print("Could not fetch S&P 500 list; falling back to a small default set.")
            symbols = ["AAPL", "MSFT", "NVDA", "TSLA"]
        else:
            symbols = sp500["Symbol"].tolist()
    print(f"Scanning {len(symbols)} symbol(s).")

    opportunities = strategy.find_best_opportunities(symbols)
    outcomes = {}
    try:
        if not opportunities:
            print("No opportunities found.")
            return

        # Drop contracts too expensive to buy even one of under the risk limit, so
        # the top slot is not wasted on an order that can only fail sizing.
        max_premium = executor.max_affordable_premium()
        for opp in opportunities:
            if opp["option"]["ask"] > max_premium:
                outcomes[opp["option"].get("option_symbol") or opp["symbol"]] = {
                    "ordered": False, "reason": f"ask above affordable ${max_premium:.2f}",
                }
        opportunities = [opp for opp in opportunities if opp["option"]["ask"] <= max_premium]
        if not opportunities:
            print(f"No opportunities at or under ${max_premium:.2f} premium.")
            return

        # A full S&P 500 scan takes minutes, so the 15:00 run can finish
        # after the close.
        if args.submit and not alpaca_fetcher.is_market_open():
            print("Market closed during the scan; not placing orders.")
            return

        print(f"Found {len(opportunities)} opportunities. Executing top {args.max_orders}"
              f"{' (with fallback)' if strategy.criteria.fallback_to_next_candidate else ''}.")
        with state_lock(args.positions_file):
            # Pick up whatever the monitor saved while the scan ran.
            strategy.load_positions(args.positions_file)
            outcomes.update(executor.execute_ranked(
                opportunities,
                max_orders=args.max_orders,
                submit_order=args.submit,
                preview_impact=True,
                on_result=print_entry_result,
            ))
            strategy.save_positions(args.positions_file)
    finally:
        strategy.write_decision_log(outcomes)


def print_entry_result(idx, opp, result) -> None:
    print(
        f"\n[{idx}] {opp['symbol']} {opp['option']['type'].upper()} "
        f"{opp['option']['strike']}"
    )
    structure, metrics = opp.get("structure") or {}, opp["metrics"]
    trend = (opp.get("trend") or {}).get(opp["option"]["type"], {})
    print(
        f"  Score: {opp['score']:.0f} (legacy {opp.get('legacy_score')}, split "
        f"{opp.get('split_score') and round(opp['split_score'])}) | regime: {structure.get('regime')} "
        f"(level {structure.get('breakout_level')}) | %B: {structure.get('percent_b')} | "
        f"RSI: {opp['rsi']:.1f} | trend: {trend.get('score')}/5 {trend.get('reason')} | "
        f"delta: {metrics.get('delta')} | theta: {metrics.get('theta')} | "
        f"gamma: {metrics.get('gamma')} | vega: {metrics.get('vega')}"
    )
    for event in result.events:
        print(f"  {event}")
    if result.error:
        print(f"  {'Skipped' if result.skipped else 'Error'}: {result.error}")
        return

    print(f"  Account: {result.account_id}")
    print(f"  Option symbol: {result.option_symbol}")
    print(f"  Payload: {result.payload}")
    if result.impact:
        print(f"  Impact: {result.impact}")
    if result.submitted:
        print(f"  Order response: {result.response}")
    else:
        print("  Not submitted (--submit not set).")


if __name__ == "__main__":
    main()
