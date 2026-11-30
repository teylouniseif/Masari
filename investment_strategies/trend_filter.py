"""
Trend entry filter and SPY market gate (MAS-13, MAS-14).

Ported from backtest_technical_entry.py so the live scanner and the backtests
make identical decisions: the backtests import these classes from here.

The filter only buys in the direction of the stock's trend. For a call it wants
five things bullish (a put wants the mirror):

  trend         20-day SMA above the 50-day SMA (mandatory)
  price_vs_sma  close above the 20-day SMA
  momentum      20-day return positive
  macd          MACD histogram positive
  rsi_zone      Wilder RSI(14) in 45-70 (puts: 30-55): strong but not stretched

and takes the trade when the trend holds and at least 4 of the 5 agree.

It is fed COMPLETED daily closes only (no in-progress session), the same
information the backtest gave it: the evidence for it was measured that way.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, Optional, Sequence, Tuple

import numpy as np


def sma(values: Sequence[float], period: int) -> float:
    return float(np.mean(values[-period:]))


def ema_series(values: Sequence[float], period: int) -> np.ndarray:
    alpha = 2 / (period + 1)
    out = np.empty(len(values))
    out[0] = values[0]
    for i in range(1, len(values)):
        out[i] = alpha * values[i] + (1 - alpha) * out[i - 1]
    return out


def rsi(values: Sequence[float], period: int = 14) -> float:
    """Wilder's RSI (smoothed), the standard definition."""
    if len(values) < period + 1:
        return 50.0
    deltas = np.diff(values)
    gains = np.where(deltas > 0, deltas, 0.0)
    losses = np.where(deltas < 0, -deltas, 0.0)
    avg_gain = gains[:period].mean()
    avg_loss = losses[:period].mean()
    for g, l in zip(gains[period:], losses[period:]):
        avg_gain = (avg_gain * (period - 1) + g) / period
        avg_loss = (avg_loss * (period - 1) + l) / period
    if avg_loss == 0:
        return 100.0
    return float(100 - 100 / (1 + avg_gain / avg_loss))


def macd_histogram(values: Sequence[float]) -> float:
    macd = ema_series(values, 12) - ema_series(values, 26)
    signal = ema_series(macd, 9)
    return float(macd[-1] - signal[-1])


def pct_change(values: Sequence[float], period: int) -> float:
    return float(values[-1] / values[-period - 1] - 1)


@dataclass
class TechnicalEntryConfig:
    min_bars: int = 60
    fast_sma: int = 20
    slow_sma: int = 50
    momentum_period: int = 20
    rsi_period: int = 14
    # Calls: want strength that isn't already stretched. Puts: the mirror.
    call_rsi_range: Tuple[float, float] = (45.0, 70.0)
    put_rsi_range: Tuple[float, float] = (30.0, 55.0)
    min_score: int = 4  # out of 5 signals
    require_trend: bool = True  # trend signal is mandatory, not just one vote


@dataclass
class TechnicalDecision:
    option_type: str
    take: bool
    score: int
    signals: Dict[str, bool] = field(default_factory=dict)
    reason: str = ""

    def to_dict(self) -> Dict:
        return {
            "take": self.take,
            "score": self.score,
            "signals": dict(self.signals),
            "reason": self.reason,
        }


class TechnicalEntryFilter:
    """Scores a call or put against the underlying's daily closes."""

    def __init__(self, config: Optional[TechnicalEntryConfig] = None):
        self.config = config or TechnicalEntryConfig()

    def indicators(self, closes: Sequence[float]) -> Dict[str, float]:
        c = self.config
        return {
            "close": float(closes[-1]),
            "sma_fast": sma(closes, c.fast_sma),
            "sma_slow": sma(closes, c.slow_sma),
            "rsi": rsi(closes, c.rsi_period),
            "momentum": pct_change(closes, c.momentum_period),
            "macd_hist": macd_histogram(closes),
        }

    def evaluate(self, closes: Sequence[float], option_type: str) -> TechnicalDecision:
        c = self.config
        option_type = option_type.lower()
        if len(closes) < c.min_bars:
            return TechnicalDecision(option_type, False, 0, reason=f"only {len(closes)} bars")

        ind = self.indicators(closes)
        bullish = option_type == "call"
        sign = 1 if bullish else -1
        lo, hi = c.call_rsi_range if bullish else c.put_rsi_range

        signals = {
            "trend": sign * (ind["sma_fast"] - ind["sma_slow"]) > 0,
            "price_vs_sma": sign * (ind["close"] - ind["sma_fast"]) > 0,
            "momentum": sign * ind["momentum"] > 0,
            "macd": sign * ind["macd_hist"] > 0,
            "rsi_zone": lo <= ind["rsi"] <= hi,
        }
        score = sum(signals.values())
        failed = [k for k, ok in signals.items() if not ok]

        if c.require_trend and not signals["trend"]:
            return TechnicalDecision(option_type, False, score, signals, "against trend")
        if score < c.min_score:
            return TechnicalDecision(
                option_type, False, score, signals, "weak: " + ",".join(failed)
            )
        return TechnicalDecision(option_type, True, score, signals, "ok")

    def best_direction(self, closes: Sequence[float]) -> Optional[str]:
        """Which side, if any, the filter would have bought."""
        call, put = self.evaluate(closes, "call"), self.evaluate(closes, "put")
        if call.take and (not put.take or call.score >= put.score):
            return "call"
        if put.take:
            return "put"
        return None


def below_sma(closes: Sequence[float], period: int) -> Optional[bool]:
    """
    True if the last close is below its `period`-day average; None without
    enough history. The SPY put gate (MAS-14) allows puts only when this is
    True for SPY's last COMPLETED close, exactly as backtest_combined.py tested.
    """
    if period <= 0 or len(closes) < period:
        return None
    return float(closes[-1]) < float(np.mean(closes[-period:]))
