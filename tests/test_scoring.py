"""MAS-13/14 golden tests, MAS-26 guards, MAS-29/30 scoring, config loading."""

import json
import os
import warnings
from datetime import date

import pytest

from investment_strategies.options_buy_strategy import (
    OptionsBuyStrategy,
    breakeven_vs_expected_move,
    completed_closes,
    criteria_from_config,
    criteria_hash,
)
from investment_strategies.trend_filter import TechnicalEntryFilter, below_sma
from tests.fakes import FakeBroker

GOLDEN = os.path.join(os.path.dirname(__file__), "fixtures", "golden_entries.json")


@pytest.fixture(scope="module")
def golden():
    with open(GOLDEN) as handle:
        return json.load(handle)


def test_golden_trend_filter_matches_backtest(golden):
    """The live filter takes/skips exactly the historical entries the backtest did."""
    flt = TechnicalEntryFilter()
    cases = golden["trades"]
    assert len(cases) >= 110
    mismatches = [c["option_symbol"] for c in cases
                  if flt.evaluate(c["closes"], c["option_type"]).take != c["taken"]]
    assert mismatches == []
    assert sum(c["taken"] for c in cases) == 34


def test_golden_spy_gate_matches_backtest(golden):
    puts = [c for c in golden["trades"] if c["option_type"] == "put"]
    blocked = [c for c in puts if not below_sma(c["spy_closes_tail"], golden["spy_sma"])]
    assert len(puts) == 42 and len(blocked) == 24
    for c in puts:
        assert below_sma(c["spy_closes_tail"], golden["spy_sma"]) == c["spy_down"]


def test_completed_closes_drop_the_session_in_progress():
    bars = [{"start": "2026-11-27T05:00:00Z", "close": 1.0},
            {"start": "2026-11-30T05:00:00Z", "close": 2.0}]
    assert completed_closes(bars, today=date(2026, 11, 30)) == [1.0]
    assert completed_closes(bars, today=date(2026, 12, 1)) == [1.0, 2.0]


# MAS-30 ------------------------------------------------------------------
def test_breakeven_ratio_atm():
    # $100 stock, IV 30%, 30 DTE (hold 25 days), ATM call $3.00 at delta 0.5:
    # breakeven move 3.00 / 0.5 = $6.00; expected move 100*0.30*sqrt(25/365) = $7.85.
    r = breakeven_vs_expected_move(premium=3.0, delta=0.5, spot=100, iv=0.30, dte=30)
    assert r["breakeven_move"] == pytest.approx(6.0)
    assert r["expected_move"] == pytest.approx(7.851, abs=1e-3)
    assert r["breakeven_ratio"] == pytest.approx(1.3085, abs=1e-3)


def test_breakeven_ratio_itm_and_otm():
    # ITM call $11.00 at delta 0.8: needs 13.75; OTM call $0.80 at delta 0.25: needs 3.20.
    itm = breakeven_vs_expected_move(premium=11.0, delta=0.8, spot=100, iv=0.30, dte=30)
    otm = breakeven_vs_expected_move(premium=0.8, delta=-0.25, spot=100, iv=0.30, dte=30)
    assert itm["breakeven_move"] == pytest.approx(13.75)
    assert otm["breakeven_move"] == pytest.approx(3.2)
    assert itm["breakeven_ratio"] < 1 < otm["breakeven_ratio"]


def test_breakeven_ratio_degenerate():
    assert breakeven_vs_expected_move(0, 0.5, 100, 0.3, 30)["breakeven_ratio"] is None
    assert breakeven_vs_expected_move(3, None, 100, 0.3, 30)["breakeven_ratio"] is None


# MAS-26 ------------------------------------------------------------------
def test_black_scholes_helpers_do_not_warn_on_degenerate_inputs():
    s = OptionsBuyStrategy(FakeBroker(), decisions_log=None, exits_log=None)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert s._calculate_call_delta(110, 100, 0.3, 0) == 1.0
        assert s._calculate_call_delta(90, 100, 0.0, 10) == 0.0
        assert s._calculate_put_delta(90, 100, 0.3, 0) == -1.0
        assert s._calculate_probability_of_profit(100, 100, 0.0, 0, "call") == 0.1
        assert 0 < s._calculate_call_delta(100, 100, 0.3, 30) < 1


def test_min_market_cap_removed():
    from investment_strategies.options_buy_strategy import OptionsBuyCriteria
    assert not hasattr(OptionsBuyCriteria(), "min_market_cap")


# MAS-29 ------------------------------------------------------------------
def scored(option_type, delta, dte, bid, ask, sym):
    return {"option": {"type": option_type, "dte": dte, "bid": bid, "ask": ask, "option_symbol": sym},
            "metrics": {"delta": delta}}


def context(regime="range", call_score=5, put_score=1, momentum=0.6, rs=0.02):
    return {"structure": {"regime": regime}, "momentum": momentum, "relative_strength": rs,
            "trend": {"call": {"score": call_score}, "put": {"score": put_score}}}


def test_split_pick_side_and_contract_by_rule():
    s = OptionsBuyStrategy(FakeBroker(), decisions_log=None, exits_log=None)
    pool = [
        scored("call", 0.65, 30, 1.0, 1.2, "deep"),
        scored("call", 0.52, 10, 1.0, 1.1, "short_dte"),
        scored("call", 0.48, 30, 1.0, 1.2, "wide"),
        scored("call", 0.51, 30, 1.0, 1.05, "best"),
        scored("put", -0.50, 30, 1.0, 1.05, "put"),
    ]
    pick = s._split_pick(pool, context())
    assert pick["contract"]["option"]["option_symbol"] == "best"
    assert pick["signal_score"]["call"] > pick["signal_score"]["put"]


def test_signal_score_has_no_contract_terms():
    s = OptionsBuyStrategy(FakeBroker(), decisions_log=None, exits_log=None)
    up = s._signal_score("call", context(regime="breakout_up"))
    flat = s._signal_score("call", context())
    assert up - flat == pytest.approx(30)


# Config ------------------------------------------------------------------
def test_config_loads_and_rejects_typos(tmp_path):
    good = tmp_path / "c.json"
    good.write_text(json.dumps({"_comment": "x", "entry_trend_filter": "on"}))
    c = criteria_from_config(str(good))
    assert c.entry_trend_filter == "on"
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"entry_trend_fliter": "on"}))
    with pytest.raises(ValueError, match="entry_trend_fliter"):
        criteria_from_config(str(bad))


def test_v6_config_is_valid_and_hash_is_stable():
    path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "config", "v6.json")
    c = criteria_from_config(path)
    assert c.entry_trend_filter == "on" and not c.technical_exits_enabled
    assert criteria_hash(c) == criteria_hash(criteria_from_config(path))
    assert criteria_hash(c) != criteria_hash(criteria_from_config(None))
