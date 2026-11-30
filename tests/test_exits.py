"""MAS-7, MAS-10, MAS-11, MAS-17: how and when positions are sold."""

from datetime import datetime

from investment_strategies.alpaca_optionsplay_sandbox import reason_from_order_id, round_to_tick
from tests.fakes import make_position
from tests.helpers import build

OPT = "AAA261218C00100000"


def held(broker, strategy, entry=2.0, current=0.9, qty=2, bid=0.9, ask=1.1, **extra):
    broker.add_position(OPT, qty, entry, current)
    broker.quotes[OPT] = {"bp": bid, "ap": ask}
    pos = make_position("AAA", OPT, entry=entry, qty=qty, **extra)
    strategy.open_positions.append(pos)
    return pos


def sells(broker):
    return [o for o in broker.placed if o["side"] == "sell"]


# MAS-17 ------------------------------------------------------------------
def test_disabled_exits_only_log_shadow_and_stop_still_sells(monkeypatch):
    broker, strategy, executor, _ = build(technical_exits_enabled=False, greek_exits_enabled=False)
    pos = held(broker, strategy, current=1.5, bid=1.5, ask=1.6)
    monkeypatch.setattr(strategy, "_check_technical_exit_signals", lambda p: "Momentum Divergence - Call Exit")
    broker.greeks[OPT] = {"delta": 0.9, "theta": -0.01}  # would be "Deep In The Money"

    assert executor.monitor_and_close(submit_order=True) == []
    assert not sells(broker)
    assert [s["reason"] for s in pos["shadow_exits"]] == [
        "Momentum Divergence - Call Exit", "Deep In The Money - leverage spent"]
    # Recorded once per reason, not every 15 minutes.
    executor.monitor_and_close(submit_order=True)
    assert len(pos["shadow_exits"]) == 2

    broker.positions[OPT]["current_price"] = "0.9"  # below the 1.00 stop
    results = executor.monitor_and_close(submit_order=True)
    assert len(results) == 1 and strategy.closed_positions[0]["exit_reason"] == "Stop Loss Hit"


def test_enabled_exits_still_sell(monkeypatch):
    broker, strategy, executor, _ = build()
    held(broker, strategy, current=1.5, bid=1.5, ask=1.6)
    monkeypatch.setattr(strategy, "_check_technical_exit_signals", lambda p: "RSI Reversal Signal")
    executor.monitor_and_close(submit_order=True)
    assert strategy.closed_positions[0]["exit_reason"] == "RSI Reversal Signal"


# MAS-10 ------------------------------------------------------------------
def test_market_style_unchanged():
    broker, strategy, executor, _ = build()
    held(broker, strategy)
    executor.monitor_and_close(submit_order=True)
    (order,) = sells(broker)
    assert order["type"] == "market" and order["qty"] == "2"
    closed = strategy.closed_positions[0]
    # MAS-7: P&L from the fill (bid 0.9), not the price the monitor read.
    assert closed["exit_fill_price"] == 0.9 and closed["final_pnl"] == (0.9 - 2.0) * 200
    assert reason_from_order_id(order["client_order_id"]) == "Stop Loss Hit"


def test_limit_ladder_steps_from_mid_to_bid():
    broker, strategy, executor, _ = build(exit_order_style="limit", exit_limit_steps=3)
    held(broker, strategy, bid=1.0, ask=1.4, current=0.95, entry=2.0)
    executor.monitor_and_close(submit_order=True)
    prices = [float(o["limit_price"]) for o in sells(broker)]
    assert prices == [1.2, 1.13, 1.07, 1.0]
    assert all(o["type"] == "limit" for o in sells(broker))
    # Each unfilled step was cancelled before the next was placed.
    assert len(broker.canceled) == 3 and not broker.open_orders()
    assert strategy.closed_positions[0]["exit_fill_price"] == 1.0
    assert strategy.closed_positions[0]["exit_mid"] == 1.2


def test_limit_fills_at_mid_when_market_meets_it():
    broker, strategy, executor, clock = build(exit_order_style="limit")
    held(broker, strategy, bid=1.0, ask=1.4, current=0.95)
    broker.fill_rule = lambda order, q: float(order["limit_price"]) if order["type"] == "limit" else None
    executor.monitor_and_close(submit_order=True)
    assert [float(o["limit_price"]) for o in sells(broker)] == [1.2]
    assert strategy.closed_positions[0]["exit_slippage"] == 0.0


def test_stop_waits_less_per_step_than_other_exits():
    broker, strategy, executor, clock = build(exit_order_style="limit", stop_limit_wait_seconds=10,
                                              exit_limit_wait_seconds=30)
    held(broker, strategy, bid=1.0, ask=1.4, current=0.95)
    executor.monitor_and_close(submit_order=True)
    assert clock.t < 60  # 3 steps x ~10s, plus settling


def test_unfilled_bid_order_left_working_then_settled_next_run():
    broker, strategy, executor, _ = build(exit_order_style="limit")
    pos = held(broker, strategy, bid=1.0, ask=1.4, current=0.95)
    broker.fill_rule = lambda order, q: None  # nothing fills this run
    executor.monitor_and_close(submit_order=True)
    assert pos in strategy.open_positions and pos["pending_exit_order_id"]
    assert len(broker.open_orders()) == 1  # only the bid order, never two
    working = broker.orders[pos["pending_exit_order_id"]]
    # It fills between runs.
    working.update(status="filled", filled_qty="2", filled_avg_price="0.98")
    del broker.positions[OPT]
    executor.monitor_and_close(submit_order=True)
    closed = strategy.closed_positions[0]
    assert closed["exit_reason"] == "Stop Loss Hit" and closed["exit_fill_price"] == 0.98


def test_never_two_sell_orders_for_one_contract():
    broker, strategy, executor, _ = build(exit_order_style="limit")
    held(broker, strategy, bid=1.0, ask=1.4, current=0.95)
    stray = broker.place_order("x", {"symbol": OPT, "qty": "2", "side": "sell", "type": "limit",
                                     "limit_price": "9.99"})
    executor.monitor_and_close(submit_order=True)
    assert broker.orders[stray["id"]]["status"] == "canceled"


def test_crosses_at_once_near_expiry_or_without_bid():
    broker, strategy, executor, _ = build(exit_order_style="limit")
    held(broker, strategy, bid=0.0, ask=0.2, current=0.1)
    executor.monitor_and_close(submit_order=True)
    assert [o["type"] for o in sells(broker)] == ["market"]

    broker, strategy, executor, _ = build(exit_order_style="limit")
    held(broker, strategy, bid=1.0, ask=1.4, current=0.95, dte=8, days_ago=6)
    executor.monitor_and_close(submit_order=True)
    assert [o["type"] for o in sells(broker)] == ["market"]


def test_rejected_tick_goes_to_the_bid():
    broker, strategy, executor, _ = build(exit_order_style="limit")
    held(broker, strategy, bid=1.0, ask=1.4, current=0.95)
    broker.reject_prices = {1.2, 1.13, 1.07}
    executor.monitor_and_close(submit_order=True)
    assert strategy.closed_positions[0]["exit_fill_price"] == 1.0


def test_round_to_tick():
    assert round_to_tick(1.234) == 1.23
    assert round_to_tick(3.12) == 3.10
    assert round_to_tick(4.98) == 5.0


# MAS-11 ------------------------------------------------------------------
def test_open_guard_defers_non_stop_exits(monkeypatch):
    broker, strategy, executor, clock = build(open_guard_minutes=30, now=datetime(2026, 12, 1, 9, 35))
    pos = held(broker, strategy, current=1.5, bid=1.5, ask=1.6)
    monkeypatch.setattr(strategy, "_check_technical_exit_signals", lambda p: "RSI Reversal Signal")
    executor.monitor_and_close(submit_order=True)
    assert not sells(broker) and pos in strategy.open_positions

    clock.now = datetime(2026, 12, 1, 10, 0)
    executor.monitor_and_close(submit_order=True)
    assert strategy.closed_positions[0]["exit_reason"] == "RSI Reversal Signal"


def test_open_guard_stop_uses_limit_even_in_market_style():
    broker, strategy, executor, _ = build(open_guard_minutes=30, exit_order_style="market",
                                          now=datetime(2026, 12, 1, 9, 35))
    held(broker, strategy, bid=1.0, ask=1.4, current=0.95)
    executor.monitor_and_close(submit_order=True)
    assert sells(broker) and all(o["type"] == "limit" for o in sells(broker))


# MAS-7 -------------------------------------------------------------------
def test_entry_fill_replaces_limit_and_resizes_stop():
    broker, strategy, executor, _ = build()
    pos = held(broker, strategy, entry=2.06, current=2.0, bid=1.95, ask=2.05)
    order = broker.place_order("x", {"symbol": "ZZZ", "qty": "2", "side": "buy", "type": "limit",
                                     "limit_price": "2.06"})
    broker.orders[order["id"]].update(status="filled", filled_qty="2", filled_avg_price="1.95")
    pos.update(order_id=order["id"], entry_mid=2.0)
    executor.monitor_and_close(submit_order=True)
    assert pos["entry_price"] == 1.95 and pos["entry_limit_price"] == 2.06
    assert pos["stop_loss"] == 0.975 and pos["entry_slippage"] == -0.05


def test_unfilled_market_exit_stays_open_until_it_fills():
    broker, strategy, executor, _ = build()
    pos = held(broker, strategy)
    broker.fill_rule = lambda order, q: None
    executor.monitor_and_close(submit_order=True)
    assert pos in strategy.open_positions and pos["pending_exit_reason"] == "Stop Loss Hit"
    broker.orders[pos["pending_exit_order_id"]].update(status="filled", filled_qty="2", filled_avg_price="0.85")
    del broker.positions[OPT]
    executor.monitor_and_close(submit_order=True)
    closed = strategy.closed_positions[0]
    assert closed["exit_price"] == 0.85 and closed["final_pnl"] == (0.85 - 2.0) * 200


def test_closed_record_without_fill_is_synced_later():
    broker, strategy, executor, _ = build()
    order = broker.place_order("x", {"symbol": OPT, "qty": "2", "side": "sell", "type": "market"})
    broker.orders[order["id"]].update(status="filled", filled_qty="2", filled_avg_price="0.85")
    rec = make_position("AAA", OPT, status="closed", exit_price=0.9, exit_order_id=order["id"],
                        exit_fill_pending=True)
    strategy.closed_positions.append(rec)
    executor.monitor_and_close(submit_order=True)
    assert rec["exit_price"] == 0.85 and not rec["exit_fill_pending"]


def test_reconcile_recovers_reason_from_order_tag():
    broker, strategy, executor, _ = build()
    buy = broker.place_order("x", {"symbol": OPT, "qty": "2", "side": "buy", "type": "market"})
    broker.orders[buy["id"]].update(status="filled", filled_qty="2", filled_avg_price="2.0",
                                    filled_at="2026-11-30T15:00:00Z")
    sell = broker.place_order("x", {"symbol": OPT, "qty": "2", "side": "sell", "type": "market",
                                    "client_order_id": "masari-exit-mdc-abc123"})
    broker.orders[sell["id"]].update(status="filled", filled_qty="2", filled_avg_price="1.5")
    broker.positions.clear()
    strategy.open_positions.append(make_position("AAA", OPT, order_id=buy["id"]))
    executor.monitor_and_close(submit_order=True)
    assert strategy.closed_positions[0]["exit_reason"] == "Momentum Divergence - Call Exit"
