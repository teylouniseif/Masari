"""MAS-12, MAS-18, MAS-19, MAS-27: what gets bought, at what price."""

from datetime import datetime, timedelta

from investment_strategies.alpaca_optionsplay_sandbox import trading_days_between
from tests.fakes import make_position
from tests.helpers import build


def opp(symbol, option_symbol, option_type="call", strike=100.0, score=80.0, ask=2.0, bid=1.9):
    return {
        "symbol": symbol, "current_price": 100.0, "rsi": 50.0, "momentum": 0.5,
        "structure": {"regime": "range"}, "score": score,
        "option": {"type": option_type, "strike": strike, "dte": 30, "bid": bid, "ask": ask,
                   "option_symbol": option_symbol},
        "metrics": {"mid_price": (ask + bid) / 2, "delta": 0.5, "theta": -0.03},
    }


def setup_two(broker):
    broker.add_contract("AAA", "AAA261218C00100000", "call", 100.0, 1.9, 2.0)
    broker.add_contract("BBB", "BBB261218C00050000", "call", 50.0, 0.9, 1.0)
    return [opp("AAA", "AAA261218C00100000", score=90), opp("BBB", "BBB261218C00050000", score=80, ask=1.0, bid=0.9)]


def bought(broker):
    return [o["symbol"] for o in broker.placed if o["side"] == "buy"]


# MAS-27 ------------------------------------------------------------------
def test_without_fallback_blocked_top_pick_buys_nothing():
    broker, strategy, executor, _ = build()
    opps = setup_two(broker)
    broker.add_position("AAA261218C00105000", 1, 1.0)  # already exposed to AAA
    executor.execute_ranked(opps, max_orders=1, submit_order=True)
    assert bought(broker) == []


def test_fallback_orders_second_best_stock():
    broker, strategy, executor, _ = build(fallback_to_next_candidate=True)
    opps = setup_two(broker)
    broker.add_position("AAA261218C00105000", 1, 1.0)
    outcomes = executor.execute_ranked(opps, max_orders=1, submit_order=True)
    assert bought(broker) == ["BBB261218C00050000"]
    assert outcomes["AAA261218C00100000"]["ordered"] is False
    assert outcomes["BBB261218C00050000"]["ordered"] is True


def test_two_orders_are_on_different_stocks():
    broker, strategy, executor, _ = build(fallback_to_next_candidate=True)
    opps = setup_two(broker)
    # A second contract of AAA ranked between them must not be bought too.
    broker.add_contract("AAA", "AAA261218C00110000", "call", 110.0, 0.9, 1.0)
    opps.insert(1, opp("AAA", "AAA261218C00110000", strike=110.0, score=85, ask=1.0, bid=0.9))
    executor.execute_ranked(opps, max_orders=2, submit_order=True)
    assert bought(broker) == ["AAA261218C00100000", "BBB261218C00050000"]


def test_attempts_are_bounded():
    broker, strategy, executor, _ = build(fallback_to_next_candidate=True, max_order_attempts=3)
    opps = [opp(f"S{i}", f"S{i}261218C00100000") for i in range(10)]  # no chains: all fail
    outcomes = executor.execute_ranked(opps, max_orders=1, submit_order=True)
    assert len(outcomes) == 3


# MAS-18 ------------------------------------------------------------------
def test_cooldown_blocks_then_allows():
    broker, strategy, executor, clock = build(cooldown_days=3, cooldown_days_after_stop=5,
                                              now=datetime(2026, 12, 2, 11, 0))  # Wednesday
    exit_ = make_position("AAA", "AAA261218C00100000", status="closed",
                          exit_date=datetime(2026, 12, 1, 10, 0), exit_reason="RSI Reversal Signal")
    strategy.closed_positions.append(exit_)
    assert "cooldown" in executor.cooldown_block("AAA")
    assert executor.cooldown_block("BBB") is None
    clock.now = datetime(2026, 12, 4, 11, 0)  # Friday: 3 trading days later
    assert executor.cooldown_block("AAA") is None

    exit_["exit_reason"] = "Stop Loss Hit"  # longer after a stop
    assert "cooldown" in executor.cooldown_block("AAA")
    clock.now = datetime(2026, 12, 8, 11, 0)  # next Tuesday: 5 trading days
    assert executor.cooldown_block("AAA") is None


def test_cooldown_stops_same_morning_rebuy():
    broker, strategy, executor, clock = build(cooldown_days=3)
    broker.add_contract("AAA", "AAA261218C00100000", "call", 100.0, 1.9, 2.0)
    strategy.closed_positions.append(make_position(
        "AAA", "AAA261218C00100000", status="closed",
        exit_date=clock.now - timedelta(minutes=40), exit_reason="Stop Loss Hit"))
    result = executor.execute_opportunity(opp("AAA", "AAA261218C00100000"), submit_order=True)
    assert result.skipped and "cooldown" in result.error and bought(broker) == []


def test_trading_days_skip_weekends():
    assert trading_days_between(datetime(2026, 11, 27).date(), datetime(2026, 11, 30).date()) == 1


# MAS-19 ------------------------------------------------------------------
def test_position_count_cap_counts_pending_orders():
    broker, strategy, executor, _ = build(max_open_positions=2)
    broker.add_position("XXX261218C00010000", 1, 1.0)
    broker.fill_rule = lambda order, q: None
    broker.place_order("x", {"symbol": "YYY261218P00010000", "qty": "1", "side": "buy",
                             "type": "limit", "limit_price": "1.0"})
    assert "2 open of max 2" in executor.exposure_cap_block("call", 100)


def test_same_direction_cap():
    broker, strategy, executor, _ = build(max_same_direction=1)
    broker.add_position("XXX261218C00010000", 1, 1.0)
    assert "calls" in executor.exposure_cap_block("call", 100)
    assert executor.exposure_cap_block("put", 100) is None


def test_total_premium_cap():
    broker, strategy, executor, _ = build(max_total_premium_pct=10.0)  # $5,000 of $50,000
    broker.add_position("XXX261218C00010000", 10, 4.5)  # $4,500 at risk
    assert "premium" in executor.exposure_cap_block("call", 600)
    assert executor.exposure_cap_block("call", 400) is None


def test_caps_off_by_default():
    broker, strategy, executor, _ = build()
    for i in range(9):
        broker.add_position(f"X{i}261218C00010000", 10, 9.0)
    assert executor.exposure_cap_block("call", 1e6) is None


# MAS-12 / MAS-7 ----------------------------------------------------------
def test_mid_plus_price_and_reprice_to_ask():
    broker, strategy, executor, clock = build(entry_price_style="mid_plus", entry_reprice_seconds=60)
    broker.add_contract("AAA", "AAA261218C00100000", "call", 100.0, 1.80, 2.20)
    assert executor.entry_limit_price({"bid": 1.80, "ask": 2.20}, 2.0) == 2.10

    result = executor.execute_opportunity(opp("AAA", "AAA261218C00100000", ask=2.2, bid=1.8), submit_order=True)
    prices = [float(o["limit_price"]) for o in broker.placed if o["side"] == "buy"]
    assert prices == [2.10, 2.20]  # 2.10 never filled (below the ask), repriced once
    pos = strategy.open_positions[0]
    assert pos["entry_fill_price"] == 2.20 and pos["entry_price_style"] == "mid_plus"
    assert pos["entry_slippage"] == 0.2  # fill vs the 2.00 mid
    assert strategy.unfilled_entries and strategy.unfilled_entries[0]["repriced_to"] == 2.2


def test_ask_style_records_the_fill_immediately():
    broker, strategy, executor, _ = build()
    broker.add_contract("AAA", "AAA261218C00100000", "call", 100.0, 1.9, 2.0)
    broker.fill_rule = lambda order, q: 1.97
    executor.execute_opportunity(opp("AAA", "AAA261218C00100000"), submit_order=True)
    pos = strategy.open_positions[0]
    assert pos["entry_limit_price"] == 2.0 and pos["entry_price"] == 1.97
    assert pos["stop_loss"] == 0.985


def test_dead_entry_counts_toward_fill_rate():
    broker, strategy, executor, _ = build()
    broker.add_contract("AAA", "AAA261218C00100000", "call", 100.0, 1.9, 2.0)
    broker.fill_rule = lambda order, q: None
    executor.execute_opportunity(opp("AAA", "AAA261218C00100000"), submit_order=True)
    pos = strategy.open_positions[0]
    broker.orders[pos["order_id"]]["status"] = "expired"
    executor.monitor_and_close(submit_order=True)
    assert strategy.open_positions == [] and strategy.unfilled_entries[0]["status"] == "expired"


def test_dotted_ticker_exposure_guard():
    broker, strategy, executor, _ = build()
    broker.add_position("BRKB261218C00500000", 1, 5.0)
    assert executor._has_open_exposure("BRK.B")
