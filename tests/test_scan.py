"""MAS-8, MAS-9, MAS-13, MAS-14, MAS-28: the scan pipeline on synthetic data."""

from datetime import date, datetime, timedelta

import numpy as np

from backtests.decision_report import report
from investment_strategies.decision_log import read_jsonl
from investment_strategies.options_buy_strategy import OptionsBuyCriteria, OptionsBuyStrategy

TODAY = date.today()


def bars(closes):
    start = TODAY - timedelta(days=len(closes))
    out = []
    for i, c in enumerate(closes):
        d = start + timedelta(days=i)
        out.append({"start": f"{d.isoformat()}T05:00:00Z", "open": c, "high": c * 1.001,
                    "low": c * 0.999, "close": c, "volume": 1_000_000})
    return out


def trending(daily, n=260, seed=0):
    """Steady trend, an 8-day pullback, then the trend resumes for the last 12 bars."""
    r = np.full(n, daily)
    r[n - 20:n - 12] = -daily
    return list(100 * np.cumprod(1 + r))


class FakeFeed:
    """Stocks with given closes; every stock has a liquid ATM call and put."""

    def __init__(self, series):
        self.series = series
        self.chain_requests = []
        self.request_counts = {}

    def get_quote(self, symbol):
        return {"lastTradePrice": self.series[symbol][-1], "volume": 5_000_000}

    def get_historical_data(self, symbol, *a, **k):
        return bars(self.series[symbol])

    def get_option_chain(self, symbol, **kwargs):
        self.chain_requests.append(symbol)
        spot = self.series[symbol][-1]
        strike = round(spot)
        expiry = (TODAY + timedelta(days=30)).isoformat()
        leg = lambda t, d: {"symbol": f"{symbol}X{t}", "bid": 2.0, "ask": 2.1, "volume": 500,
                            "openInterest": 900, "impliedVolatility": 0.30, "delta": d,
                            "theta": -0.03, "gamma": 0.05, "vega": 0.1}
        return {"optionChain": [{"expiryDate": f"{expiry}T00:00:00Z", "chainPerRoot": [
            {"chainPerStrikePrice": [{"strikePrice": strike, "call": leg("C", 0.5), "put": leg("P", -0.5)}]}]}]}


def strategy(feed, tmp_path, **settings):
    c = OptionsBuyCriteria()
    c.max_iv_percentile = 101  # synthetic realized vol is tiny; not under test here
    for k, v in settings.items():
        setattr(c, k, v)
    return OptionsBuyStrategy(feed, criteria=c, decisions_log=str(tmp_path / "d.jsonl"), exits_log=None)


def series():
    return {"UP": trending(0.003), "DOWN": trending(-0.003, seed=1), "SPY": trending(0.001, seed=2),
            "CHEAP": [5.0] * 260}


def test_filter_on_rejects_before_fetching_the_chain(tmp_path, capsys):
    feed = FakeFeed(series())
    s = strategy(feed, tmp_path, entry_trend_filter="on", put_market_gate="on")
    picks = s.find_best_opportunities(["UP", "DOWN", "CHEAP"])
    # UP takes calls; DOWN would be a put, but SPY is in an uptrend: gate blocks it.
    assert [p["symbol"] for p in picks] == ["UP"] and picks[0]["option"]["type"] == "call"
    assert feed.chain_requests == ["UP"]
    assert s.last_scan["counts"] == {"scored": 1, "gate": 1, "price": 1}
    assert "[scan-coverage]" in capsys.readouterr().out


def test_filter_off_scores_both_and_logs_shadow_decisions(tmp_path):
    feed = FakeFeed(series())
    s = strategy(feed, tmp_path, entry_trend_filter="shadow", put_market_gate="shadow")
    picks = s.find_best_opportunities(["UP", "DOWN"])
    assert {p["symbol"] for p in picks} == {"UP", "DOWN"}
    s.write_decision_log({picks[0]["option"]["option_symbol"]: {"ordered": True, "reason": "ordered"}})
    lines = read_jsonl(str(tmp_path / "d.jsonl"))
    cands = [l for l in lines if l["kind"] == "candidate"]
    assert cands and all("trend_filter" in l and "put_gate_ok" in l for l in cands)
    down_put = next(l for l in cands if l["symbol"] == "DOWN" and l["type"] == "put")
    assert down_put["trend_filter"]["take"] is True and down_put["put_gate_ok"] is False
    up = next(c for c in s.last_scan["candidates"] if c["symbol"] == "UP")
    assert up["trend"]["put"]["reason"] == "against trend" and up["trend"]["call"]["take"]
    text = report(lines, s.scan_id)
    assert "ordered: " + picks[0]["option"]["option_symbol"] in text


def test_errors_are_counted_not_silent(tmp_path, capsys):
    feed = FakeFeed(series())
    s = strategy(feed, tmp_path)
    s.find_best_opportunities(["UP", "MISSING"])
    assert s.last_scan["counts"].get("error") == 1
    out = capsys.readouterr().out
    assert "[scan-error] MISSING: KeyError" in out
