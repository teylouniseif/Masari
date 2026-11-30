"""
Options Buying Strategy - Buy and Sell Options for Profit
This strategy identifies optimal entry points for buying options and determines when to sell them.
"""

import hashlib
import json
import math
import os
import time
import pandas as pd
import numpy as np
from collections import Counter
from typing import Any, Dict, List, Optional, Protocol, Tuple
from datetime import date, datetime, timedelta
from dataclasses import asdict, dataclass, fields

from .decision_log import DEFAULT_DECISIONS_LOG, DEFAULT_EXITS_LOG, JsonlLog, new_scan_id, now_iso
from .state_store import atomic_write_json
from .trend_filter import TechnicalEntryConfig, TechnicalEntryFilter, below_sma

OPTION_CONTRACT_MULTIPLIER = 100  # shares represented per option contract
DEFAULT_POSITIONS_STORE = "alpaca_sandbox_positions.json"

STOP_LOSS_REASON = "Stop Loss Hit"

# Why a symbol never reached scoring. "error" is a failure (network, data);
# everything else is a filter doing its job. Summarised after every scan (MAS-8).
REJECT_ERROR = "error"


def _today_et() -> date:
    """The exchange's calendar date. The bot's host runs on Eastern time."""
    return datetime.now().date()


def completed_closes(bars: List[Dict[str, Any]], today: Optional[date] = None) -> List[float]:
    """
    Closes of finished sessions only. Alpaca stamps a daily bar at midnight
    Eastern (05:00Z / 04:00Z), so the date prefix of 'start' is the session date.
    """
    today_str = (today or _today_et()).isoformat()
    return [
        float(bar["close"])
        for bar in bars
        if bar.get("close") and str(bar.get("start") or "")[:10] < today_str
    ]


def breakeven_vs_expected_move(
    premium: float, delta: Optional[float], spot: float, iv: float, dte: int, exit_dte: int = 5
) -> Dict[str, Optional[float]]:
    """
    MAS-30: how far the stock must move to earn back the premium, against how
    far it can be expected to move while the position is held.

    breakeven_move  premium / |delta|, the first-order move that adds the
                    premium to the option's value (dollars of underlying).
    expected_move   spot * IV * sqrt(hold / 365), one standard deviation over
                    the hold, which ends at the time-decay exit (exit_dte).
    breakeven_ratio expected_move / breakeven_move. Above 1, a one-sigma move
                    pays for the premium; below 1 it does not.
    """
    out: Dict[str, Optional[float]] = {
        'breakeven_move': None, 'expected_move': None, 'breakeven_ratio': None,
    }
    if not premium or premium <= 0 or not delta or not spot or spot <= 0 or not iv or iv <= 0:
        return out
    hold_days = max(int(dte) - exit_dte, 1)
    breakeven_move = premium / abs(float(delta))
    expected_move = spot * iv * math.sqrt(hold_days / 365)
    out.update(
        breakeven_move=breakeven_move,
        expected_move=expected_move,
        breakeven_ratio=expected_move / breakeven_move if breakeven_move > 0 else None,
    )
    return out


class OptionsDataFetcher(Protocol):
    def get_quote(self, symbol: str) -> Dict[str, Any]:
        ...

    def get_historical_data(
        self,
        symbol: str,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        period: Optional[str] = None,
        interval: str = "1d",
    ) -> List[Dict[str, Any]]:
        ...

    def get_option_chain(self, symbol: str) -> Dict[str, Any]:
        ...

@dataclass
class OptionsBuyCriteria:
    """
    Criteria for identifying optimal options buying opportunities
    """
    # Stock Criteria
    min_price: float = 20.0
    max_price: float = 500.0
    min_volume: int = 10000
    # min_market_cap ($1B) was defined here and never checked (AGENTS.md bug #8).
    # Removed rather than wired up (MAS-26): Alpaca has no market-cap field, and
    # every S&P 500 constituent clears $1B by a wide margin anyway.

    # Options Criteria
    min_days_to_expiry: int = 7  # TESTING value — raise to 21 (3 weeks) before going live.
    # Must stay > 5: the time-decay exit fires at (dte_at_entry - days_held) <= 5,
    # so anything at/below 5 forces an exit almost immediately after entry.
    max_days_to_expiry: int = 45  # Maximum 6.5 weeks
    min_option_volume: int = 100
    min_open_interest: int = 200
    max_bid_ask_spread: float = 0.20  # Max 20% spread
    
    # Volatility Criteria
    min_implied_volatility: float = 0.15  # 15% minimum
    max_implied_volatility: float = 0.80  # 80% maximum
    # Reject a symbol when its option premium is expensive relative to how much
    # that stock has actually been moving. Ranked against the name's own trailing
    # realized volatility, so it adapts per ticker rather than using a flat IV cut.
    # Long options lose value when implied volatility falls regardless of
    # direction, so buying into rich premium is a structural drag.
    # Calibrated against a 30-name sample where the rank distribution ran
    # median 56 / p75 68: this keeps ~70% of candidates and excludes the tail
    # (83+) where premium is genuinely rich for the name.
    max_iv_percentile: float = 65.0

    # Moneyness / Delta Criteria
    # Constrains contracts to a directional-leverage sweet spot. Without this,
    # nothing stops the scanner from picking deep-ITM contracts that are almost
    # pure intrinsic value (little leverage, and often too expensive to size
    # under max_risk_per_trade at all).
    min_delta: float = 0.30
    max_delta: float = 0.70
    
    # Technical Criteria
    momentum_period: int = 20
    rsi_period: int = 14
    min_rsi: float = 30
    max_rsi: float = 70

    # Breakout handling.
    # The RSI signal is mean reversion: it buys puts on overbought names. A stock
    # clearing resistance is overbought by construction, so without this the
    # scanner fades every breakout (three NVDA puts in a week at RSI 66-84).
    # Resistance/support are the highest high / lowest low of the breakout_lookback
    # bars before a given day. A break stays in force for breakout_memory bars as
    # long as price holds beyond the broken level, since the day after a breakout
    # the stock is usually consolidating under its new high, not printing another.
    breakout_lookback: int = 20
    breakout_memory: int = 5
    # A breakout trade is abandoned once the underlying falls back through the
    # level it broke by more than this fraction (a plain retest is tolerated).
    breakout_failure_buffer: float = 0.01

    # Bollinger Bands on daily closes.
    bollinger_period: int = 20
    bollinger_std: float = 2.0

    # Theta burn: daily decay as a fraction of the premium paid. An at-the-money
    # option loses roughly 1/(2*DTE) of its value per day, so 5% is about 10 DTE
    # and 2.5% about 20 DTE.
    max_theta_burn: float = 0.05
    low_theta_burn: float = 0.025
    
    # Position Sizing
    max_risk_per_trade: float = 2.0  # 2% of account
    # 50% loss stop. Tighter is tempting but backfires: these contracts swing
    # far enough that a 30% stop gets tripped by noise, and replaying closed
    # trades against their hourly bars put -30% about $3k behind -50% because
    # it forced exits on positions that dipped and went on to be the biggest
    # winners. Both tighter and looser measured worse, including no stop at all.
    stop_loss_multiplier: float = 0.5

    # No price-based profit exit. Expectancy here rests on rare outsized
    # winners, so a fixed gain target caps the trades that pay for everything
    # else; winners are closed by the technical and Greek signals instead.

    # Greek exits, read off the live option snapshot.
    exit_theta_burn: float = 0.05  # daily theta above 5% of the current price
    exit_min_delta: float = 0.20  # |delta| below this: too far out of the money
    exit_max_delta: float = 0.85  # |delta| above this: behaves like stock, leverage spent
    exit_iv_crush: float = 0.25  # IV down 25% or more from entry

    # ------------------------------------------------------------------ #
    # v6 roadmap settings (ROADMAP.md). Every default reproduces the v5
    # behaviour; config/v6.json switches them on together (MAS-23) so the
    # frozen evaluation window measures one configuration.
    # ------------------------------------------------------------------ #

    # MAS-13: trend entry filter. off | shadow (decide and log only) | on (reject).
    entry_trend_filter: str = "off"
    trend_min_score: int = 4  # of 5 signals with the trend; trend itself mandatory
    # MAS-14: puts only while SPY's last completed close is below its N-day SMA.
    put_market_gate: str = "off"  # off | shadow | on
    put_market_gate_sma: int = 50

    # MAS-10: exits as a limit ladder from the mid toward the bid instead of a
    # market order. Stops get a shorter wait per step: in a falling market a
    # slow ladder can do worse than the market order it replaces.
    exit_order_style: str = "market"  # market | limit
    exit_limit_steps: int = 3
    exit_limit_wait_seconds: float = 30.0
    stop_limit_wait_seconds: float = 10.0
    exit_cross_dte: int = 2  # at or below this DTE, cross the spread at once
    # MAS-11: for this many minutes after the open only the stop loss may sell,
    # and only through the limit ladder. 0 disables.
    open_guard_minutes: int = 0

    # MAS-12: entry price. ask = pay the full ask (v5). mid_plus = mid plus a
    # fraction of the spread, repriced once to the ask if it does not fill.
    entry_price_style: str = "ask"
    entry_mid_plus_fraction: float = 0.25
    entry_reprice_seconds: float = 120.0

    # MAS-17: the October technical and Greek exits. When disabled they are
    # still evaluated and logged as shadow exits ("would have exited").
    technical_exits_enabled: bool = True
    greek_exits_enabled: bool = True

    # MAS-18: cooldown after an exit, in trading days, per underlying. 0 = off.
    cooldown_days: int = 0
    cooldown_days_after_stop: int = 0

    # MAS-19: portfolio caps, counting broker positions plus working entry
    # orders. 0 disables each.
    max_open_positions: int = 0
    max_total_premium_pct: float = 0.0  # % of equity across all open premium
    max_same_direction: int = 0

    # MAS-27: walk down the ranked list past blocked candidates.
    fallback_to_next_candidate: bool = False
    max_order_attempts: int = 10

    # MAS-29 / MAS-30: scoring. legacy = _calculate_opportunity_score (v5).
    # split = rank stocks on the directional signal, then pick the contract by
    # rule. Both picks are always computed and logged; this picks which trades.
    scoring_mode: str = "legacy"
    split_target_delta: float = 0.50
    split_min_dte: int = 21

    # MAS-31: skip a stock reporting earnings within this many calendar days. 0 = off.
    skip_earnings_within_days: int = 0


def criteria_from_config(path: Optional[str]) -> "OptionsBuyCriteria":
    """
    Defaults overridden by a JSON config file. An unknown key is an error, so a
    typo cannot silently leave a switch at its default. Keys starting with "_"
    are comments.
    """
    criteria = OptionsBuyCriteria()
    if not path:
        return criteria
    with open(path, encoding="utf-8") as handle:
        overrides = json.load(handle)
    overrides = {k: v for k, v in overrides.items() if not k.startswith("_")}
    known = {f.name for f in fields(OptionsBuyCriteria)}
    unknown = sorted(set(overrides) - known)
    if unknown:
        raise ValueError(f"Unknown settings in {path}: {', '.join(unknown)}")
    for key, value in overrides.items():
        setattr(criteria, key, value)
    return criteria


def criteria_hash(criteria: "OptionsBuyCriteria") -> str:
    """Short hash of every setting, logged on each run (MAS-23)."""
    blob = json.dumps(asdict(criteria), sort_keys=True, default=str)
    return hashlib.sha256(blob.encode()).hexdigest()[:12]


class OptionsBuyStrategy:
    """
    Strategy for buying options and finding optimal exit points
    """
    
    def __init__(
        self,
        data_fetcher: OptionsDataFetcher,
        criteria: Optional[OptionsBuyCriteria] = None,
        decisions_log: Optional[str] = DEFAULT_DECISIONS_LOG,
        exits_log: Optional[str] = DEFAULT_EXITS_LOG,
        earnings_calendar: Any = None,
    ):
        self.data_fetcher = data_fetcher
        self.criteria = criteria or OptionsBuyCriteria()
        self._realized_vol_cache: Dict[str, List[float]] = {}
        # Filled in bulk at the start of a scan (MAS-32); per-symbol fetches
        # are only the fallback when a symbol is missing from the batch.
        self._quote_cache: Dict[str, Dict[str, Any]] = {}
        self._bars_cache: Dict[str, List[Dict[str, Any]]] = {}
        self.trend_filter = TechnicalEntryFilter(
            TechnicalEntryConfig(min_score=self.criteria.trend_min_score)
        )
        self.decisions_log = JsonlLog(decisions_log)
        self.exits_log = JsonlLog(exits_log)
        self.earnings_calendar = earnings_calendar
        self.config_hash = criteria_hash(self.criteria)
        # SPY regime for the scan in progress (MAS-14); None = unknown.
        self.spy_below_sma: Optional[bool] = None
        self.spy_closes: List[float] = []
        self.scan_id: Optional[str] = None
        self.last_scan: Dict[str, Any] = {}

        # Track open positions
        self.open_positions = []
        self.closed_positions = []
        # Entry orders that died without filling, kept for the fill rate (MAS-12/24).
        self.unfilled_entries: List[Dict[str, Any]] = []
        # Run bookkeeping kept in the state file (last monitor run, for outage detection).
        self.state_meta: Dict[str, Any] = {}
    
    def _calculate_rsi(self, prices: List[float], period: int = 14) -> float:
        """Calculate RSI indicator"""
        if len(prices) < period + 1:
            return 50.0
        
        deltas = np.diff(prices)
        gains = np.where(deltas > 0, deltas, 0)
        losses = np.where(deltas < 0, -deltas, 0)
        
        avg_gain = np.mean(gains[-period:])
        avg_loss = np.mean(losses[-period:])
        
        if avg_loss == 0:
            return 100.0
        
        rs = avg_gain / avg_loss
        rsi = 100 - (100 / (1 + rs))
        return rsi
    
    def _calculate_momentum(self, prices: List[float], period: int = 20) -> float:
        """Calculate momentum score"""
        if len(prices) < period:
            return 0.5
        
        current_price = prices[-1]
        past_price = prices[-period]
        
        momentum = (current_price - past_price) / past_price
        # Normalize to 0-1 scale
        normalized_momentum = 1 / (1 + np.exp(-momentum * 10))
        return normalized_momentum
    
    def _fetch_option_chain(self, symbol: str, sides: Optional[set] = None) -> Dict:
        """
        The chain scoped to the DTE window, and to one side when only one can
        trade. Unscoped, AAPL's chain is several 1000-contract pages; scoped to
        7-45 DTE it is one (MAS-32).
        """
        today = _today_et()
        kwargs: Dict[str, Any] = {
            'expiration_date_gte': (today + timedelta(days=self.criteria.min_days_to_expiry)).isoformat(),
            'expiration_date_lte': (today + timedelta(days=self.criteria.max_days_to_expiry + 1)).isoformat(),
        }
        if sides is not None and len(sides) == 1:
            kwargs['option_type'] = next(iter(sides))
        try:
            return self.data_fetcher.get_option_chain(symbol, **kwargs)
        except TypeError:
            # A fetcher without the filter parameters (tests, older fetchers).
            return self.data_fetcher.get_option_chain(symbol)

    def _get_option_chain_analysis(
        self, symbol: str, current_price: float, sides: Optional[set] = None
    ) -> Dict:
        """Get and analyze option chain for a symbol"""
        try:
            option_chain = self._fetch_option_chain(symbol, sides)

            if not option_chain or 'optionChain' not in option_chain:
                return {'error': 'No option chain data', 'reject': REJECT_ERROR}
            
            # Find options within our DTE range
            suitable_options = []
            option_quote_lookup = self._build_option_quote_lookup(option_chain)
            
            for chain in option_chain['optionChain']:
                expiry_date = pd.to_datetime(chain['expiryDate'])
                now = datetime.now(expiry_date.tz) if expiry_date.tzinfo else datetime.now()
                dte = (expiry_date - now).days
                
                if self.criteria.min_days_to_expiry <= dte <= self.criteria.max_days_to_expiry:
                    for root in chain.get('chainPerRoot', []):
                        for strike_data in root.get('chainPerStrikePrice', []):
                            strike_price = strike_data['strikePrice']
                            
                            # Analyze calls
                            call_data = self._resolve_option_leg_data(strike_data, "call", option_quote_lookup)
                            if (sides is None or 'call' in sides) and call_data and self._is_option_suitable(
                                call_data, strike_price, "call", current_price, dte
                            ):
                                suitable_options.append({
                                    'type': 'call',
                                    'option_symbol': call_data.get('symbol'),
                                    'expiry': str(chain['expiryDate'])[:10],
                                    'strike': strike_price,
                                    'dte': dte,
                                    'bid': call_data.get('bid', 0),
                                    'ask': call_data.get('ask', 0),
                                    'volume': call_data.get('volume', 0),
                                    'open_interest': call_data.get('openInterest', call_data.get('open_interest', 0)),
                                    'iv': call_data.get('volatility', call_data.get('impliedVolatility', 0)),
                                    **self._leg_greeks(call_data),
                                })

                            # Analyze puts
                            put_data = self._resolve_option_leg_data(strike_data, "put", option_quote_lookup)
                            if (sides is None or 'put' in sides) and put_data and self._is_option_suitable(
                                put_data, strike_price, "put", current_price, dte
                            ):
                                suitable_options.append({
                                    'type': 'put',
                                    'option_symbol': put_data.get('symbol'),
                                    'expiry': str(chain['expiryDate'])[:10],
                                    'strike': strike_price,
                                    'dte': dte,
                                    'bid': put_data.get('bid', 0),
                                    'ask': put_data.get('ask', 0),
                                    'volume': put_data.get('volume', 0),
                                    'open_interest': put_data.get('openInterest', put_data.get('open_interest', 0)),
                                    'iv': put_data.get('volatility', put_data.get('impliedVolatility', 0)),
                                    **self._leg_greeks(put_data),
                                })
            
            return {'options': suitable_options}
            
        except Exception as e:
            print(f"[scan-error] {symbol}: option chain: {type(e).__name__}: {e}")
            return {
                'error': f'Error analyzing option chain: {type(e).__name__}: {e}',
                'reject': REJECT_ERROR,
            }

    @staticmethod
    def _leg_greeks(leg: Dict) -> Dict[str, Optional[float]]:
        """Broker-supplied Greeks for a leg; None where the feed has none."""
        return {greek: leg.get(greek) for greek in ('delta', 'gamma', 'theta', 'vega')}

    def _build_option_quote_lookup(self, option_chain: Dict) -> Dict[int, Dict]:
        """
        Build option quote lookup by symbolId.
        Supports chains that already include quote blocks and falls back to
        fetching by callSymbolId/putSymbolId when available.
        """
        lookup: Dict[int, Dict] = {}

        for key in ("quotes", "optionQuotes"):
            for quote in option_chain.get(key, []):
                symbol_id = quote.get("symbolId")
                if symbol_id is not None:
                    lookup[int(symbol_id)] = quote

        symbol_ids = []
        for chain in option_chain.get("optionChain", []):
            for root in chain.get("chainPerRoot", []):
                for strike_data in root.get("chainPerStrikePrice", []):
                    call_id = strike_data.get("callSymbolId") or strike_data.get("callsymbolId")
                    put_id = strike_data.get("putSymbolId") or strike_data.get("putsymbolId")
                    if call_id is not None:
                        symbol_ids.append(int(call_id))
                    if put_id is not None:
                        symbol_ids.append(int(put_id))

        if symbol_ids and hasattr(self.data_fetcher, "get_quotes_by_ids"):
            try:
                fetched = self.data_fetcher.get_quotes_by_ids(symbol_ids)
                lookup.update(fetched)
            except Exception:
                pass

        return lookup

    def _resolve_option_leg_data(
        self, strike_data: Dict, option_type: str, quote_lookup: Dict[int, Dict]
    ) -> Dict:
        """Resolve leg data from nested leg block or callSymbolId/putSymbolId lookup."""
        leg = strike_data.get(option_type, {})
        if leg:
            return leg

        symbol_key = f"{option_type}SymbolId"
        symbol_key_alt = f"{option_type}symbolId"
        symbol_id = strike_data.get(symbol_key) or strike_data.get(symbol_key_alt)
        if symbol_id is None:
            return {}

        return quote_lookup.get(int(symbol_id), {})
    
    def _is_option_suitable(
        self,
        option_data: Dict,
        strike_price: float,
        option_type: str,
        current_price: float,
        dte: int,
    ) -> bool:
        """Check if an individual option meets our criteria"""
        bid = option_data.get('bid', 0)
        ask = option_data.get('ask', 0)
        volume = option_data.get('volume', 0)
        open_interest = option_data.get('openInterest', 0)
        iv = option_data.get('impliedVolatility', option_data.get('volatility', 0))

        if bid <= 0 or ask <= 0:
            return False

        # Check bid-ask spread
        spread = (ask - bid) / ask
        if spread > self.criteria.max_bid_ask_spread:
            return False

        # Check volume and open interest
        if volume < self.criteria.min_option_volume:
            return False

        if open_interest < self.criteria.min_open_interest:
            return False

        # Check implied volatility
        if iv < self.criteria.min_implied_volatility or iv > self.criteria.max_implied_volatility:
            return False

        # The Greek exits read delta and theta off the live snapshot, so a
        # contract the feed can't price would be held with those exits blind.
        if option_data.get('delta') is None or option_data.get('theta') is None:
            return False

        # Check moneyness via delta: excludes deep-ITM contracts (almost pure
        # intrinsic value, little leverage, often too expensive to size under
        # max_risk_per_trade) and deep-OTM contracts (low probability of profit).
        delta = abs(self._option_delta(option_data, option_type, current_price, strike_price, iv, dte))
        if delta < self.criteria.min_delta or delta > self.criteria.max_delta:
            return False

        return True
    
    def _option_delta(
        self, leg: Dict, option_type: str, spot: float, strike: float, iv: float, dte: int
    ) -> float:
        """
        Signed delta. Uses the broker's figure, which comes from a real pricing
        model; the closed-form approximation below is only a fallback for the
        legs the feed returns without Greeks.
        """
        delta = leg.get('delta')
        if delta is not None:
            return float(delta)
        if option_type == 'call':
            return self._calculate_call_delta(spot, strike, iv, dte)
        return self._calculate_put_delta(spot, strike, iv, dte)

    def _price_structure(self, bars: List[Dict], current_price: float) -> Dict[str, Any]:
        """
        Where price sits relative to its recent range: whether it has broken
        resistance or support, and its position inside the Bollinger Bands.

        regime is 'breakout_up', 'breakout_down' or 'range'. percent_b is 0 at
        the lower band and 1 at the upper, and runs outside 0-1 beyond them.
        """
        structure: Dict[str, Any] = {
            'regime': 'range', 'breakout_level': None,
            'bollinger_upper': None, 'bollinger_lower': None, 'percent_b': None,
        }
        closes = [float(bar['close']) for bar in bars]
        if not closes:
            return structure
        # The last bar is the session in progress, so the live price stands in
        # for its close.
        closes[-1] = current_price

        period = self.criteria.bollinger_period
        if len(closes) >= period:
            window = closes[-period:]
            middle = float(np.mean(window))
            width = float(np.std(window)) * self.criteria.bollinger_std
            structure['bollinger_upper'] = middle + width
            structure['bollinger_lower'] = middle - width
            if width > 0:
                structure['percent_b'] = (current_price - (middle - width)) / (2 * width)

        lookback, memory = self.criteria.breakout_lookback, self.criteria.breakout_memory
        if len(bars) < lookback + memory:
            return structure
        highs = [float(bar['high']) for bar in bars]
        lows = [float(bar['low']) for bar in bars]

        # Oldest day first: the first break in a direction fixes the level (that
        # is the resistance that actually gave way), and a later break the other
        # way replaces it.
        regime, level = 'range', None
        for i in range(len(bars) - memory, len(bars)):
            if closes[i] > max(highs[i - lookback:i]):
                if regime != 'breakout_up':
                    regime, level = 'breakout_up', max(highs[i - lookback:i])
            elif closes[i] < min(lows[i - lookback:i]):
                if regime != 'breakout_down':
                    regime, level = 'breakout_down', min(lows[i - lookback:i])

        still_beyond = (
            (regime == 'breakout_up' and current_price > level)
            or (regime == 'breakout_down' and current_price < level)
        )
        if still_beyond:
            structure['regime'], structure['breakout_level'] = regime, level
        return structure

    def _realized_volatility_distribution(
        self, symbol: str, window: int = 20, bars: Optional[List[Dict]] = None
    ) -> List[float]:
        """
        Rolling annualized realized volatility over the past year, used as the
        reference distribution for ranking today's implied volatility.

        True IV percentile would rank IV against a year of past IV readings, but
        that history is not available from the data feed, so the stock's own
        realized volatility stands in for it. The two are correlated but not
        equal: implied normally sits a few points above realized, which biases
        the resulting rank upward. max_iv_percentile is calibrated for that bias.
        """
        if symbol in self._realized_vol_cache:
            return self._realized_vol_cache[symbol]

        if bars is None:
            bars = self.data_fetcher.get_historical_data(symbol, period='1y', interval='1d') or []
        closes = [bar['close'] for bar in bars if bar.get('close')]

        distribution: List[float] = []
        if len(closes) > window + 1:
            returns = np.diff(np.log(closes))
            distribution = [
                float(np.std(returns[i - window:i]) * np.sqrt(252))
                for i in range(window, len(returns) + 1)
            ]

        self._realized_vol_cache[symbol] = distribution
        return distribution

    def _current_implied_volatility(
        self, options: List[Dict], current_price: float, sample_size: int = 6
    ) -> Optional[float]:
        """
        Median IV of the contracts nearest the money. Median rather than the
        single closest strike so one stale or crossed quote cannot swing the
        reading for the whole symbol.
        """
        nearest = sorted(options, key=lambda o: abs(o['strike'] - current_price))[:sample_size]
        ivs = [o['iv'] for o in nearest if o.get('iv')]
        return float(np.median(ivs)) if ivs else None

    def _implied_volatility_percentile(
        self, implied_volatility: float, distribution: List[float]
    ) -> Optional[float]:
        """Where implied volatility ranks within the reference distribution, 0-100."""
        if not distribution:
            return None
        below = sum(1 for value in distribution if value < implied_volatility)
        return 100.0 * below / len(distribution)

    def _calculate_option_metrics(self, symbol: str, option: Dict, current_price: float) -> Dict:
        """Calculate key metrics for an option"""
        try:
            # Calculate Greeks approximation
            strike = option['strike']
            iv = option['iv']
            dte = option['dte']
            mid_price = (option['bid'] + option['ask']) / 2
            
            delta = self._option_delta(option, option['type'], current_price, strike, iv, dte)
            if option['type'] == 'call':
                intrinsic_value = max(0, current_price - strike)
            else:  # put
                intrinsic_value = max(0, strike - current_price)
            
            time_value = mid_price - intrinsic_value
            
            # |delta| is the standard proxy for the chance of finishing in the
            # money. The home-made estimate is kept only for legs without Greeks:
            # it reads ~0.8 for an at-the-money contract, so it flatters everything.
            if option.get('delta') is not None:
                prob_profit = abs(delta)
            else:
                prob_profit = self._calculate_probability_of_profit(
                    current_price, strike, iv, dte, option['type']
                )

            theta = option.get('theta')
            theta_burn = abs(theta) / mid_price if theta is not None and mid_price > 0 else None
            
            # Calculate risk/reward. Kept as-is for the legacy scorer, but note
            # it is not a measurement (MAS-30): out of the money it is always
            # exactly 2.0, in the money always below 1.
            max_risk = mid_price
            potential_profit = intrinsic_value if intrinsic_value > 0 else mid_price * 2
            risk_reward = potential_profit / max_risk if max_risk > 0 else 0
            breakeven = breakeven_vs_expected_move(
                premium=mid_price, delta=delta, spot=current_price, iv=iv, dte=dte
            )
            
            return {
                'mid_price': mid_price,
                'delta': delta,
                'intrinsic_value': intrinsic_value,
                'time_value': time_value,
                'prob_profit': prob_profit,
                'risk_reward': risk_reward,
                'gamma': option.get('gamma'),
                'theta': theta,
                'vega': option.get('vega'),
                'theta_burn': theta_burn,
                **breakeven,
                'time_decay_daily': abs(theta) if theta is not None else (time_value / dte if dte > 0 else 0)
            }
            
        except Exception as e:
            return {'error': f'Error calculating metrics: {str(e)}'}
    
    def _calculate_call_delta(self, spot: float, strike: float, iv: float, dte: int) -> float:
        """Black-Scholes call delta, N(d1), ignoring rates and dividends."""
        # Degenerate inputs used to divide by zero and spam RuntimeWarnings
        # (AGENTS.md bug #10). At expiry, or with no volatility, the option is
        # worth its intrinsic value and delta is a step function.
        if not spot or not strike or spot <= 0 or strike <= 0:
            return 0.5
        if dte <= 0 or not iv or iv <= 0:
            if spot == strike:
                return 0.5
            return 1.0 if spot > strike else 0.0
        try:
            d1 = (math.log(spot / strike) + (iv**2 / 2) * (dte / 365)) / (iv * math.sqrt(dte / 365))
            return 0.5 * (1 + math.erf(d1 / math.sqrt(2)))
        except (ValueError, ZeroDivisionError, OverflowError):
            return 0.5
    
    def _calculate_put_delta(self, spot: float, strike: float, iv: float, dte: int) -> float:
        """Simplified put delta calculation"""
        call_delta = self._calculate_call_delta(spot, strike, iv, dte)
        return call_delta - 1
    
    def _calculate_probability_of_profit(self, spot: float, strike: float, iv: float, dte: int, option_type: str) -> float:
        """Calculate probability of profit"""
        if dte <= 0 or not iv or iv <= 0 or not spot or spot <= 0:
            if option_type == 'call':
                return 0.9 if spot > strike else 0.1
            return 0.9 if spot < strike else 0.1
        try:
            # Simplified probability calculation
            expected_move = spot * iv * math.sqrt(dte / 365)
            
            if option_type == 'call':
                # Probability spot moves above strike
                prob = 1 / (1 + np.exp(-(spot - strike + expected_move/2) / (expected_move/3)))
            else:  # put
                # Probability spot moves below strike
                prob = 1 / (1 + np.exp((spot - strike - expected_move/2) / (expected_move/3)))
            
            return max(0.1, min(0.9, float(prob)))
        except (ValueError, ZeroDivisionError, OverflowError, FloatingPointError):
            return 0.5
    
    def _get_quote_cached(self, symbol: str) -> Optional[Dict[str, Any]]:
        quote = self._quote_cache.get(symbol)
        if quote is None:
            quote = self.data_fetcher.get_quote(symbol)
        return quote

    def _get_daily_bars(self, symbol: str) -> List[Dict[str, Any]]:
        """
        One year of daily bars, fetched once per stock per scan (MAS-32). The
        indicators read the tail of this, the IV-richness gate the whole year,
        and the trend filter its completed sessions.
        """
        bars = self._bars_cache.get(symbol)
        if bars is None:
            bars = self.data_fetcher.get_historical_data(symbol, period='1y', interval='1d') or []
            self._bars_cache[symbol] = bars
        return bars

    def _allowed_sides(
        self, structure: Dict[str, Any], trend: Dict[str, Dict[str, Any]]
    ) -> Tuple[set, Dict[str, str]]:
        """
        Sides still tradeable from the stock's daily bars alone, before any
        option data is fetched (MAS-28), and why each excluded side was excluded.
        Shadow-mode filters annotate but never exclude.
        """
        sides = {'call', 'put'}
        why: Dict[str, str] = {}
        with_breakout = {'breakout_up': 'call', 'breakout_down': 'put'}.get(structure['regime'])
        if with_breakout:
            for side in sides - {with_breakout}:
                why[side] = f"against {structure['regime']}"
            sides = {with_breakout}
        if self.criteria.entry_trend_filter == 'on':
            for side in list(sides):
                if not trend[side]['take']:
                    why[side] = f"trend filter: {trend[side]['reason']}"
                    sides.discard(side)
        if self.criteria.put_market_gate == 'on' and 'put' in sides and not self.spy_below_sma:
            why['put'] = 'SPY put gate: SPY not below its SMA'
            sides.discard('put')
        return sides, why

    def analyze_stock_for_options(self, symbol: str) -> Dict:
        """
        Analyze a stock for options buying opportunities.

        Order of checks (MAS-28): price/volume -> daily bars -> regime, trend
        filter, SPY gate, earnings -> option chain. Rejecting on the stock's own
        bars first means most names never cost an option-chain request. Every
        rejection carries a 'reject' code for the scan coverage summary (MAS-8).
        """
        try:
            quote = self._get_quote_cached(symbol)
            if not quote:
                return {'symbol': symbol, 'error': 'Could not fetch quote', 'reject': REJECT_ERROR}

            current_price = quote['lastTradePrice']
            volume = quote.get('volume', 0)

            if current_price < self.criteria.min_price or current_price > self.criteria.max_price:
                return {'symbol': symbol, 'error': f'Price ${current_price:.2f} outside range',
                        'reject': 'price'}

            if volume < self.criteria.min_volume:
                return {'symbol': symbol, 'error': f'Volume {volume:,} too low', 'reject': 'volume'}

            year_bars = self._get_daily_bars(symbol)
            if not year_bars:
                return {'symbol': symbol, 'error': 'Could not fetch historical data',
                        'reject': REJECT_ERROR}
            # The v5 indicators were computed on 100 calendar days of bars; they
            # only read the tail, so the same slice of the year gives the same values.
            cutoff = (_today_et() - timedelta(days=100)).isoformat()
            historical_data = [b for b in year_bars if str(b.get('start') or '')[:10] >= cutoff]

            prices = [bar['close'] for bar in historical_data]
            rsi = self._calculate_rsi(prices, self.criteria.rsi_period)
            momentum = self._calculate_momentum(prices, self.criteria.momentum_period)
            structure = self._price_structure(historical_data, current_price)

            closes = completed_closes(year_bars)
            trend = {
                side: self.trend_filter.evaluate(closes, side).to_dict() for side in ('call', 'put')
            }
            context = {
                'symbol': symbol, 'current_price': current_price, 'rsi': rsi,
                'momentum': momentum, 'structure': structure, 'trend': trend,
                'relative_strength': self._relative_strength(closes),
            }

            sides, excluded = self._allowed_sides(structure, trend)
            if not sides:
                code = 'trend_filter' if any('trend filter' in v for v in excluded.values()) else 'gate'
                if all('against' in v for v in excluded.values()):
                    code = 'breakout_side'
                return {**context, 'error': '; '.join(f'{k}: {v}' for k, v in sorted(excluded.items())),
                        'reject': code}

            if self.criteria.skip_earnings_within_days > 0 and self.earnings_calendar is not None:
                report = self.earnings_calendar.next_report(
                    symbol, _today_et(), self.criteria.skip_earnings_within_days
                )
                if report is not None:
                    return {**context, 'error': f'Earnings on {report}', 'reject': 'earnings'}

            # Both sides are fetched even when one is excluded: the IV-richness
            # gate below reads the contracts nearest the money on both sides,
            # as it always has. Scoped to the DTE window this is one page.
            option_analysis = self._get_option_chain_analysis(symbol, current_price)
            if 'error' in option_analysis:
                return {**context, 'error': option_analysis['error'],
                        'reject': option_analysis.get('reject', REJECT_ERROR)}

            suitable_options = option_analysis['options']
            if not suitable_options:
                return {**context, 'error': 'No suitable options found', 'reject': 'no_contracts'}

            implied_volatility = self._current_implied_volatility(suitable_options, current_price)
            iv_percentile = None
            if implied_volatility is not None:
                iv_percentile = self._implied_volatility_percentile(
                    implied_volatility, self._realized_volatility_distribution(symbol, bars=year_bars)
                )
            if iv_percentile is not None and iv_percentile > self.criteria.max_iv_percentile:
                return {
                    **context,
                    'error': (
                        f'Premium too rich: IV {implied_volatility:.1%} ranks at the '
                        f'{iv_percentile:.0f}th percentile of this name\'s realized '
                        f'volatility (max {self.criteria.max_iv_percentile:.0f})'
                    ),
                    'reject': 'iv_rich',
                }

            # On a breakout only trade with it: calls above broken resistance,
            # puts below broken support. The opposing side is not scored at all;
            # nor is a side the trend filter or SPY gate excluded.
            suitable_options = [o for o in suitable_options if o['type'] in sides]
            if not suitable_options:
                return {**context, 'error': f"no suitable {'/'.join(sorted(sides))}s",
                        'reject': 'no_contracts'}

            scored = []
            for option in suitable_options:
                metrics = self._calculate_option_metrics(symbol, option, current_price)
                if 'error' in metrics:
                    continue
                legacy = self._calculate_opportunity_score(option, metrics, rsi, momentum, structure)
                scored.append({
                    'option': option,
                    'metrics': metrics,
                    'legacy_score': legacy,
                    'score': legacy,
                })

            split_pick = self._split_pick(scored, context)
            for opp in scored:
                opp['split_score'] = split_pick['signal_score'].get(opp['option']['type'])
            if self.criteria.scoring_mode == 'split':
                for opp in scored:
                    chosen = split_pick['contract'] is not None and opp is split_pick['contract']
                    # Only the rule-picked contract of each stock competes, on
                    # the stock's signal score.
                    opp['score'] = opp['split_score'] if chosen else -1
                scored = [o for o in scored if o['score'] >= 0]

            scored.sort(key=lambda x: x['score'], reverse=True)
            top = scored[:5]
            # Log both picks (MAS-29): keep the rule-picked contract in the
            # list even when the legacy scorer ranks it below its top 5. It
            # cannot change the stock's best candidate, which is the top score.
            if split_pick['contract'] is not None and split_pick['contract'] not in top:
                top.append(split_pick['contract'])
            # And the best contract at 21+ DTE, so the 7 vs 21 DTE question
            # (MAS-20) can be answered from the log.
            long_dated = [o for o in scored if o['option']['dte'] >= 21]
            if long_dated and long_dated[0] not in top:
                top.append(long_dated[0])

            return {
                **context,
                'implied_volatility': implied_volatility,
                'iv_percentile': iv_percentile,
                'opportunities': top,  # Top 5 (+ the split pick)
                'split_pick': (split_pick['contract'] or {}).get('option', {}).get('option_symbol'),
                'total_options': len(suitable_options)
            }

        except Exception as e:
            print(f"[scan-error] {symbol}: {type(e).__name__}: {e}")
            return {'symbol': symbol, 'error': f'Analysis error: {type(e).__name__}: {e}',
                    'reject': REJECT_ERROR}

    def _relative_strength(self, closes: List[float], period: int = 20) -> Optional[float]:
        """Stock's 20-day return minus SPY's over the same sessions (MAS-29)."""
        spy = self.spy_closes
        if len(closes) <= period or len(spy) <= period:
            return None
        return (closes[-1] / closes[-period - 1] - 1) - (spy[-1] / spy[-period - 1] - 1)

    def _signal_score(self, side: str, context: Dict[str, Any]) -> float:
        """
        MAS-29: how strongly the STOCK says `side`, with no contract features.
        Regime 0/30, trend-filter signals 0-30, momentum 0-20, relative strength
        vs SPY -10..+10.
        """
        structure = context['structure']
        with_breakout = {'breakout_up': 'call', 'breakout_down': 'put'}.get(structure.get('regime'))
        score = 30.0 if with_breakout == side else 0.0
        score += 6.0 * context['trend'][side]['score']
        momentum = context['momentum']
        score += 20.0 * (momentum if side == 'call' else 1 - momentum)
        rs = context.get('relative_strength')
        if rs is not None:
            rs = max(-0.10, min(0.10, rs if side == 'call' else -rs))
            score += 100.0 * rs
        return score

    def _split_pick(self, scored: List[Dict], context: Dict[str, Any]) -> Dict[str, Any]:
        """
        MAS-29: choose the side by signal score, then the contract by rule:
        |delta| nearest split_target_delta, DTE at or above split_min_dte when
        any qualify, then the tightest spread. Liquidity is already a pass/fail
        filter in _is_option_suitable and earns no points here.
        """
        sides = sorted({o['option']['type'] for o in scored})
        signal = {side: self._signal_score(side, context) for side in sides}
        if not sides:
            return {'signal_score': signal, 'contract': None}
        side = max(sides, key=lambda s: signal[s])
        pool = [o for o in scored if o['option']['type'] == side]
        long_dated = [o for o in pool if o['option']['dte'] >= self.criteria.split_min_dte]
        pool = long_dated or pool

        def spread(o: Dict) -> float:
            ask = o['option'].get('ask') or 0
            return (ask - (o['option'].get('bid') or 0)) / ask if ask > 0 else 1.0

        target = self.criteria.split_target_delta
        best = min(pool, key=lambda o: (round(abs(abs(o['metrics']['delta']) - target), 2), spread(o)))
        return {'signal_score': signal, 'contract': best}

    def _calculate_opportunity_score(
        self,
        option: Dict,
        metrics: Dict,
        rsi: float,
        momentum: float,
        structure: Optional[Dict[str, Any]] = None,
    ) -> float:
        """Calculate a score for the option opportunity"""
        score = 0.0
        structure = structure or {}
        regime = structure.get('regime', 'range')
        percent_b = structure.get('percent_b')
        is_call = option['type'] == 'call'

        if regime != 'range':
            # Trading with a breakout (the opposing side was already dropped).
            # It scores like a full RSI signal, and RSI itself is ignored: an
            # overbought reading is what a breakout looks like, not a reason to
            # mark the call down.
            score += 30
            # Price outside the band on the breakout side confirms the range is
            # expanding rather than just being poked.
            if percent_b is not None and (percent_b > 1 if is_call else percent_b < 0):
                score += 15
        # RSI scoring (prefer oversold for calls, overbought for puts)
        elif option['type'] == 'call':
            if rsi < 40:  # Oversold - good for calls
                score += 30
            elif rsi > 60:  # Overbought - bad for calls
                score -= 20
        else:  # put
            if rsi > 60:  # Overbought - good for puts
                score += 30
            elif rsi < 40:  # Oversold - bad for puts
                score -= 20

        # Inside a range a call near the lower band backs up the mean-reversion
        # read. Calls only: the mirror case, a put near the upper band, lost on
        # all eight entries since late September, so it earns nothing.
        if regime == 'range' and is_call and percent_b is not None and percent_b < 0.2:
            score += 15

        # Theta: how much of the premium is lost per day just by holding.
        theta_burn = metrics.get('theta_burn')
        if theta_burn is not None:
            if theta_burn > self.criteria.max_theta_burn:
                score -= 15
            elif theta_burn < self.criteria.low_theta_burn:
                score += 10
        
        # Momentum scoring
        if option['type'] == 'call':
            score += momentum * 20  # Higher momentum = better for calls
        else:  # put
            score += (1 - momentum) * 20  # Lower momentum = better for puts
        
        # Risk/reward scoring
        if metrics['risk_reward'] > 2.0:
            score += 25
        elif metrics['risk_reward'] > 1.5:
            score += 15
        elif metrics['risk_reward'] < 1.0:
            score -= 15
        
        # Probability of profit
        if metrics['prob_profit'] > 0.6:
            score += 20
        elif metrics['prob_profit'] < 0.4:
            score -= 15
        
        # Time value (prefer less time value for buying)
        time_value_ratio = metrics['time_value'] / metrics['mid_price']
        if time_value_ratio < 0.5:  # Less than 50% time value
            score += 15
        
        # Volume and open interest
        if option['volume'] > 1000:
            score += 10
        if option['open_interest'] > 1000:
            score += 10

        return max(0, score)  # Don't allow negative scores
    
    def prefetch(self, symbols: List[str]) -> None:
        """
        Load every symbol's quote and year of daily bars in a handful of
        multi-symbol requests instead of two-to-three per symbol (MAS-32).
        Anything the batch misses is fetched per symbol later.
        """
        if hasattr(self.data_fetcher, 'get_quotes'):
            try:
                self._quote_cache.update(self.data_fetcher.get_quotes(symbols))
            except Exception as exc:
                print(f"[scan] batch quotes failed, falling back per symbol: {type(exc).__name__}: {exc}")
        if hasattr(self.data_fetcher, 'get_daily_bars_multi'):
            try:
                start = (datetime.utcnow() - timedelta(days=365)).strftime('%Y-%m-%d')
                self._bars_cache.update(self.data_fetcher.get_daily_bars_multi(symbols, start))
            except Exception as exc:
                print(f"[scan] batch bars failed, falling back per symbol: {type(exc).__name__}: {exc}")

    def refresh_market_regime(self) -> Optional[bool]:
        """SPY vs its put_market_gate_sma, from completed sessions (MAS-14)."""
        try:
            bars = self._get_daily_bars('SPY')
            self.spy_closes = completed_closes(bars)
            self.spy_below_sma = below_sma(self.spy_closes, self.criteria.put_market_gate_sma)
        except Exception as exc:
            print(f"[scan-error] SPY: {type(exc).__name__}: {exc}")
            self.spy_closes, self.spy_below_sma = [], None
        return self.spy_below_sma

    def find_best_opportunities(self, symbols: List[str]) -> List[Dict]:
        """
        Find the best options buying opportunities from a list of symbols.

        Returns one candidate per stock, its best contract, ranked by score
        (MAS-27: the pooled list used to hold five contracts of the same stock,
        so falling back to "the next one" bought the same name). The full scan
        result, rejections included, is kept on self.last_scan for the decision
        log and the coverage summary.
        """
        started = time.monotonic()
        self.scan_id = new_scan_id()
        requests_before = dict(getattr(self.data_fetcher, 'request_counts', {}) or {})
        self.prefetch(list(symbols) + ['SPY'])
        self.refresh_market_regime()

        opportunities: List[Dict] = []
        rejected: List[Dict] = []
        counts: Counter = Counter()
        for symbol in symbols:
            analysis = self.analyze_stock_for_options(symbol)

            if 'error' in analysis:
                counts[analysis.get('reject', REJECT_ERROR)] += 1
                rejected.append(analysis)
                continue
            if not analysis.get('opportunities'):
                counts['no_contracts'] += 1
                rejected.append({**analysis, 'error': 'nothing scored', 'reject': 'no_contracts'})
                continue
            counts['scored'] += 1
            for rank, opp in enumerate(analysis['opportunities']):
                opportunities.append({
                    'symbol': symbol,
                    'current_price': analysis['current_price'],
                    'rsi': analysis['rsi'],
                    'momentum': analysis['momentum'],
                    'structure': analysis['structure'],
                    'trend': analysis['trend'],
                    'relative_strength': analysis.get('relative_strength'),
                    'iv_percentile': analysis.get('iv_percentile'),
                    'split_pick': analysis.get('split_pick'),
                    'option': opp['option'],
                    'metrics': opp['metrics'],
                    'score': opp['score'],
                    'legacy_score': opp.get('legacy_score'),
                    'split_score': opp.get('split_score'),
                    'symbol_rank': rank,
                })

        opportunities.sort(key=lambda x: x['score'], reverse=True)
        best_per_stock: List[Dict] = []
        seen = set()
        for opp in opportunities:
            if opp['symbol'] not in seen:
                seen.add(opp['symbol'])
                best_per_stock.append(opp)

        elapsed = time.monotonic() - started
        requests_after = dict(getattr(self.data_fetcher, 'request_counts', {}) or {})
        used = {h: requests_after.get(h, 0) - requests_before.get(h, 0) for h in requests_after}
        self.last_scan = {
            'scan_id': self.scan_id,
            'candidates': opportunities,
            'rejected': rejected,
            'counts': dict(counts),
            'symbols': len(symbols),
            'elapsed_seconds': elapsed,
            'requests': used,
        }
        self.print_coverage()
        return best_per_stock

    def print_coverage(self) -> None:
        """One summary line per scan (MAS-8): a scan that covered 300 of 503 symbols must look different."""
        scan = self.last_scan
        counts = scan.get('counts', {})
        parts = ", ".join(f"{k} {v}" for k, v in sorted(counts.items()) if k not in ('scored', REJECT_ERROR))
        requests_used = ", ".join(f"{h} {n}" for h, n in sorted(scan.get('requests', {}).items()))
        print(
            f"[scan-coverage] {scan.get('scan_id')}: {scan.get('symbols', 0)} symbols | "
            f"scored {counts.get('scored', 0)} | errors {counts.get(REJECT_ERROR, 0)} | "
            f"rejected: {parts or 'none'} | SPY below {self.criteria.put_market_gate_sma}d SMA: "
            f"{self.spy_below_sma} | {scan.get('elapsed_seconds', 0):.0f}s"
            + (f" | requests: {requests_used}" if requests_used else "")
        )
        errors = [r for r in scan.get('rejected', []) if r.get('reject') == REJECT_ERROR]
        for r in errors[:20]:
            print(f"[scan-error] {r['symbol']}: {r.get('error')}")
        if len(errors) > 20:
            print(f"[scan-error] ... and {len(errors) - 20} more")

    def write_decision_log(self, outcomes: Optional[Dict[str, Dict[str, Any]]] = None) -> None:
        """
        MAS-9: one line per pooled candidate and one per rejected symbol.
        outcomes maps option_symbol -> {'ordered': bool, 'reason': str} for the
        candidates the executor considered; the rest were simply ranked lower.
        """
        scan = self.last_scan
        if not scan:
            return
        outcomes = outcomes or {}
        base = {
            'time': now_iso(), 'scan_id': scan['scan_id'], 'config_hash': self.config_hash,
            'scoring_mode': self.criteria.scoring_mode,
            'spy_below_sma': self.spy_below_sma,
        }
        lines = []
        ranked = sorted(scan['candidates'], key=lambda x: x['score'], reverse=True)
        for overall_rank, opp in enumerate(ranked):
            option, metrics = opp['option'], opp['metrics']
            structure = opp.get('structure') or {}
            bid, ask = option.get('bid') or 0, option.get('ask') or 0
            outcome = outcomes.get(option.get('option_symbol') or '', {})
            trend = (opp.get('trend') or {}).get(option['type'], {})
            gate_ok = option['type'] == 'call' or bool(self.spy_below_sma)
            lines.append({
                **base, 'kind': 'candidate', 'rank': overall_rank,
                'symbol_rank': opp.get('symbol_rank'),
                'symbol': opp['symbol'], 'option_symbol': option.get('option_symbol'),
                'type': option['type'], 'strike': option['strike'], 'expiry': option.get('expiry'),
                'dte': option['dte'], 'bid': bid, 'ask': ask, 'mid': (bid + ask) / 2,
                'iv': option.get('iv'), 'delta': metrics.get('delta'), 'theta': metrics.get('theta'),
                'stock_price': opp['current_price'], 'score': opp['score'],
                'legacy_score': opp.get('legacy_score'), 'split_score': opp.get('split_score'),
                'split_pick': opp.get('split_pick') == option.get('option_symbol'),
                'breakeven_ratio': metrics.get('breakeven_ratio'),
                'regime': structure.get('regime'), 'breakout_level': structure.get('breakout_level'),
                'percent_b': structure.get('percent_b'), 'rsi': opp['rsi'],
                'momentum': opp['momentum'], 'relative_strength': opp.get('relative_strength'),
                'iv_percentile': opp.get('iv_percentile'),
                'trend_filter': trend, 'trend_filter_mode': self.criteria.entry_trend_filter,
                'put_gate_ok': gate_ok, 'put_gate_mode': self.criteria.put_market_gate,
                'ordered': bool(outcome.get('ordered')),
                'outcome': outcome.get('reason') or ('not reached' if overall_rank else 'top pick'),
            })
        for r in scan['rejected']:
            lines.append({
                **base, 'kind': 'rejected', 'symbol': r['symbol'],
                'reject': r.get('reject'), 'reason': r.get('error'),
                'regime': (r.get('structure') or {}).get('regime'),
                'trend_filter': r.get('trend'),
            })
        lines.append({**base, 'kind': 'scan_summary', 'counts': scan['counts'],
                      'symbols': scan['symbols'], 'elapsed_seconds': scan['elapsed_seconds'],
                      'requests': scan.get('requests')})
        self.decisions_log.write_many(lines)
    
    def create_position(self, opportunity: Dict, position_size: float = 1.0) -> Dict:
        """Create a new options position"""
        position = {
            'id': f"{opportunity['symbol']}_{opportunity['option']['type']}_{opportunity['option']['strike']}_{datetime.now().strftime('%Y%m%d_%H%M%S')}",
            'symbol': opportunity['symbol'],
            'option_type': opportunity['option']['type'],
            'strike': opportunity['option']['strike'],
            'dte': opportunity['option']['dte'],
            'entry_price': opportunity['metrics']['mid_price'],
            'entry_date': datetime.now(),
            'position_size': position_size,
            'max_risk': opportunity['metrics']['mid_price'] * position_size * OPTION_CONTRACT_MULTIPLIER,
            'stop_loss': opportunity['metrics']['mid_price'] * self.criteria.stop_loss_multiplier,
            'status': 'open',
            'current_pnl': 0.0,
            'exit_price': None,
            'exit_date': None,
            'exit_reason': None,
            'realized_pnl': 0.0,
            'entry_momentum': opportunity['momentum'],
            'entry_rsi': opportunity['rsi'],
            # Why this contract was picked, kept so a trade can be explained later.
            'entry_score': opportunity.get('score'),
            'entry_regime': (opportunity.get('structure') or {}).get('regime', 'range'),
            'breakout_level': (opportunity.get('structure') or {}).get('breakout_level'),
            'entry_percent_b': (opportunity.get('structure') or {}).get('percent_b'),
            'entry_delta': opportunity['metrics'].get('delta'),
            'entry_theta': opportunity['metrics'].get('theta'),
            'entry_gamma': opportunity['metrics'].get('gamma'),
            'entry_vega': opportunity['metrics'].get('vega'),
            # MAS-7/9: the decision-time quote and the scan it came from, so
            # slippage can be measured against the mid and the trade traced
            # back to its decision-log line.
            'entry_mid': opportunity['metrics'].get('mid_price'),
            'scan_id': self.scan_id,
            'config_hash': self.config_hash,
            'entry_trend': (opportunity.get('trend') or {}).get(opportunity['option']['type']),
            'entry_spy_below_sma': self.spy_below_sma,
            'entry_legacy_score': opportunity.get('legacy_score'),
            'entry_split_score': opportunity.get('split_score'),
            'entry_breakeven_ratio': opportunity['metrics'].get('breakeven_ratio'),
            # Set from the first live snapshot after the fill, not from the scan:
            # a limit order can fill hours after the quote the scan priced it on.
            'entry_iv': None,
        }
        
        self.open_positions.append(position)
        return position
    
    def monitor_positions(self) -> List[Dict]:
        """Monitor open positions and identify exit opportunities"""
        positions_to_close = []
        
        for position in self.open_positions:
            try:
                # Get current option price
                current_price = self._get_current_option_price(position)
                if current_price is None:
                    continue
                
                # Calculate current P&L
                current_pnl = (
                    (current_price - position['entry_price'])
                    * position['position_size']
                    * OPTION_CONTRACT_MULTIPLIER
                )
                position['current_pnl'] = current_pnl
                
                # Check exit conditions
                exit_reason = self._should_exit_position(position, current_price)
                if exit_reason:
                    positions_to_close.append({
                        'position': position,
                        'current_price': current_price,
                        'exit_reason': exit_reason
                    })
                
            except Exception as e:
                print(f"Error monitoring position {position['id']}: {e}")
        
        return positions_to_close
    
    def _get_current_option_price(self, position: Dict) -> Optional[float]:
        """Get current option price from market data"""
        try:
            option_chain = self.data_fetcher.get_option_chain(position['symbol'])
            if not option_chain:
                return None
            option_quote_lookup = self._build_option_quote_lookup(option_chain)
            
            # Find the matching option
            for chain in option_chain.get('optionChain', []):
                for root in chain.get('chainPerRoot', []):
                    for strike_data in root.get('chainPerStrikePrice', []):
                        if strike_data['strikePrice'] == position['strike']:
                            option_data = self._resolve_option_leg_data(
                                strike_data, position['option_type'], option_quote_lookup
                            )
                            if option_data:
                                return (option_data.get('bid', 0) + option_data.get('ask', 0)) / 2
            
            return None
        except Exception as e:
            print(f"Error getting current option price: {e}")
            return None
    
    def evaluate_exit(
        self, position: Dict, current_price: float, snapshot: Optional[Dict] = None
    ) -> Optional[str]:
        """
        Public entry point for exit-condition checks against an externally-sourced
        current price. snapshot is the live option snapshot (greeks and
        impliedVolatility); without it delta falls back to Black-Scholes and the
        other Greek exits are skipped.
        """
        current_iv = (snapshot or {}).get('impliedVolatility')
        if current_iv and not position.get('entry_iv'):
            # Exits are only evaluated on a filled position, so this is the
            # first IV reading of the contract actually held.
            position['entry_iv'] = current_iv
        if current_iv:
            # Kept so the delta fallback still has a volatility once the feed
            # stops quoting one, which tends to happen in the same deep ITM/OTM
            # territory where it drops the Greeks.
            position['last_iv'] = current_iv
        return self._should_exit_position(position, current_price, snapshot)

    def _should_exit_position(
        self, position: Dict, current_price: float, snapshot: Optional[Dict] = None
    ) -> Optional[str]:
        """
        Determine if position should be exited.

        There is deliberately no price-based profit exit: winners run until a
        technical or Greek signal says the move is over. The stop loss and the
        time decay exit only guard the downside.

        MAS-17: with technical_exits_enabled / greek_exits_enabled off, those
        signals are still evaluated but only recorded as shadow exits, once per
        position and reason, so the decision can be revisited with data.
        """
        stop_loss = position.get('stop_loss')
        if stop_loss is not None and current_price <= stop_loss:
            return STOP_LOSS_REASON

        # Time decay exit (close within 5 days of expiry)
        days_held = (datetime.now() - position['entry_date']).days
        if position['dte'] - days_held <= 5:
            return "Time Decay Exit"

        technical_exit = self._check_technical_exit_signals(position)
        if technical_exit:
            if self.criteria.technical_exits_enabled:
                return technical_exit
            self._record_shadow_exit(position, technical_exit, current_price, snapshot)

        greek_exit = self._check_greek_exit_signals(position, current_price, snapshot or {})
        if greek_exit:
            if self.criteria.greek_exits_enabled:
                return greek_exit
            self._record_shadow_exit(position, greek_exit, current_price, snapshot)

        return None

    def _record_shadow_exit(
        self, position: Dict, reason: str, current_price: float, snapshot: Optional[Dict]
    ) -> None:
        shadows = position.setdefault('shadow_exits', [])
        if any(s.get('reason') == reason for s in shadows):
            return
        record = {'time': now_iso(), 'reason': reason, 'price': current_price}
        shadows.append(record)
        print(f"  [shadow-exit] {position['id']}: would have exited: {reason} at {current_price}")
        self.exits_log.write({
            **record, 'kind': 'shadow_exit', 'position_id': position['id'],
            'option_symbol': position.get('option_symbol'), 'entry_price': position.get('entry_price'),
            'config_hash': self.config_hash,
            'iv': (snapshot or {}).get('impliedVolatility'),
        })

    def _check_greek_exit_signals(
        self, position: Dict, current_price: float, snapshot: Dict
    ) -> Optional[str]:
        """Exit signals read off the option's live Greeks and implied volatility."""
        greeks = snapshot.get('greeks') or {}

        delta = greeks.get('delta')
        if delta is None:
            delta = self._fallback_delta(position, snapshot)
        if delta is not None:
            if abs(delta) < self.criteria.exit_min_delta:
                return "Delta Collapse - far out of the money"
            if abs(delta) > self.criteria.exit_max_delta:
                return "Deep In The Money - leverage spent"

        # Theta is quoted per share per day and is negative for a long option.
        theta = greeks.get('theta')
        if theta is not None and current_price > 0:
            if -theta / current_price > self.criteria.exit_theta_burn:
                return "Theta Burn Exit"

        entry_iv = position.get('entry_iv')
        current_iv = snapshot.get('impliedVolatility')
        if entry_iv and current_iv:
            if current_iv <= entry_iv * (1 - self.criteria.exit_iv_crush):
                return "IV Crush Exit"

        return None

    def _fallback_delta(self, position: Dict, snapshot: Dict) -> Optional[float]:
        """
        Black-Scholes delta for when the feed returns no Greeks, which it does
        for contracts deep in or far out of the money - exactly where the delta
        exits matter. None when there is no volatility to price with.
        """
        iv = snapshot.get('impliedVolatility') or position.get('last_iv') or position.get('entry_iv')
        if not iv:
            return None
        try:
            spot = float(self.data_fetcher.get_quote(position['symbol'])['lastTradePrice'])
        except Exception as e:
            print(f"Error getting underlying price for {position['symbol']}: {e}")
            return None
        days_left = position['dte'] - (datetime.now() - position['entry_date']).days
        if position['option_type'] == 'call':
            return self._calculate_call_delta(spot, position['strike'], iv, days_left)
        return self._calculate_put_delta(spot, position['strike'], iv, days_left)
    
    def _check_technical_exit_signals(self, position: Dict) -> Optional[str]:
        """Check for technical exit signals"""
        try:
            # Get recent price data for technical analysis
            historical_data = self.data_fetcher.get_historical_data(
                position['symbol'], 
                period='1M', 
                interval='1d'
            )
            
            if not historical_data or len(historical_data) < 20:
                return None
            
            prices = [float(candle['close']) for candle in historical_data]
            current_price = prices[-1]
            
            # Calculate current RSI
            rsi = self._calculate_rsi(prices)

            # A breakout trade is held on a different thesis. RSI being stretched
            # is expected there, so the RSI exit below would close it the moment
            # it opened; what ends it is price falling back through the level.
            breakout_level = position.get('breakout_level')
            on_breakout = position.get('entry_regime', 'range') != 'range' and breakout_level
            if on_breakout:
                buffer = self.criteria.breakout_failure_buffer
                if position['option_type'] == 'call' and current_price < breakout_level * (1 - buffer):
                    return "Failed Breakout - back below resistance"
                if position['option_type'] == 'put' and current_price > breakout_level * (1 + buffer):
                    return "Failed Breakout - back above support"

            # RSI reversal signals: the reading from two sessions back was at an
            # extreme and today's has turned back from it.
            prior_rsi = self._calculate_rsi(prices[:-2])
            if on_breakout:
                pass
            elif position['option_type'] == 'call':
                if prior_rsi > 70 and rsi < prior_rsi:
                    return "RSI Reversal Signal"

            elif position['option_type'] == 'put':
                if prior_rsi < 30 and rsi > prior_rsi:
                    return "RSI Reversal Signal"
            
            # Momentum divergence (simplified)
            momentum = self._calculate_momentum(prices)
            entry_momentum = position.get('entry_momentum', 0.5)
            
            if position['option_type'] == 'call' and momentum < entry_momentum * 0.7:
                return "Momentum Divergence - Call Exit"
            elif position['option_type'] == 'put' and momentum > entry_momentum * 1.3:
                return "Momentum Divergence - Put Exit"
            
            return None
            
        except Exception as e:
            print(f"Error checking technical exit signals: {e}")
            return None
    
    def close_position(self, position_data: Dict) -> bool:
        """
        Close a position.

        current_price is the best exit price known when this is called: the
        actual fill when the caller has it (MAS-7), otherwise the price the
        monitor read, flagged with exit_fill_pending so the next monitor run
        replaces it with the fill.
        """
        try:
            position = position_data['position']
            current_price = position_data['current_price']
            exit_reason = position_data['exit_reason']

            position['exit_price'] = current_price
            position['exit_date'] = datetime.now()
            position['exit_reason'] = exit_reason
            position['status'] = 'closed'
            for key in ('exit_order_id', 'exit_fill_price', 'exit_mid', 'exit_decision_price',
                        'exit_order_style'):
                if key in position_data:
                    position[key] = position_data[key]
            position['exit_fill_pending'] = (
                position.get('exit_order_id') is not None and position.get('exit_fill_price') is None
            )
            self._recompute_final_pnl(position)

            # Move to closed positions
            self.open_positions.remove(position)
            self.closed_positions.append(position)

            print(f"Position closed: {position['id']} - {exit_reason}")
            if position.get('max_risk'):
                print(f"P&L: ${position['final_pnl']:.2f} ({position['final_pnl']/position['max_risk']*100:.1f}%)")

            return True

        except Exception as e:
            print(f"Error closing position: {e}")
            return False

    @staticmethod
    def _recompute_final_pnl(position: Dict) -> None:
        exit_price = position.get('exit_fill_price', position.get('exit_price'))
        if exit_price is None:
            return
        position['exit_price'] = exit_price
        position['final_pnl'] = (
            (exit_price - position['entry_price'])
            * position['position_size']
            * OPTION_CONTRACT_MULTIPLIER
        ) + position.get('realized_pnl', 0.0)
        mid = position.get('exit_mid')
        if position.get('exit_fill_price') is not None and mid:
            # Positive = cost: sold below the mid.
            position['exit_slippage'] = round(mid - position['exit_fill_price'], 4)

    def save_positions(self, path: str = DEFAULT_POSITIONS_STORE) -> None:
        """
        Persist open/closed positions to disk so they survive across separate
        CLI runs. Written atomically (MAS-6); callers that read-modify-write
        hold state_lock(path) around the load and the save.
        """
        def _default(value: Any) -> str:
            if isinstance(value, datetime):
                return value.isoformat()
            return str(value)

        atomic_write_json(
            path,
            {
                "open_positions": self.open_positions,
                "closed_positions": self.closed_positions,
                "unfilled_entries": self.unfilled_entries,
                "meta": {**self.state_meta, "saved_at": now_iso()},
            },
            default=_default,
        )

    def load_positions(self, path: str = DEFAULT_POSITIONS_STORE) -> None:
        """Load previously persisted open/closed positions, if present."""
        if not os.path.exists(path):
            return

        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)

        def _parse_dates(position: Dict) -> Dict:
            for key in ("entry_date", "exit_date"):
                value = position.get(key)
                if isinstance(value, str):
                    position[key] = datetime.fromisoformat(value)
            return position

        self.open_positions = [_parse_dates(p) for p in data.get("open_positions", [])]
        self.closed_positions = [_parse_dates(p) for p in data.get("closed_positions", [])]
        self.unfilled_entries = data.get("unfilled_entries", [])
        self.state_meta = data.get("meta", {}) or {}

if __name__ == '__main__':
    try:
        try:
            from .questrade_data_fetcher import QuestradeDataFetcher
        except ImportError:
            from questrade_data_fetcher import QuestradeDataFetcher

        fetcher = QuestradeDataFetcher()
        strategy = OptionsBuyStrategy(fetcher)
        
        # Test symbols
        test_symbols = ['AAPL', 'MSFT', 'GOOGL', 'TSLA', 'NVDA']
        
        print("=" * 60)
        print("OPTIONS BUYING STRATEGY - FINDING OPPORTUNITIES")
        print("=" * 60)
        
        opportunities = strategy.find_best_opportunities(test_symbols)
        
        if opportunities:
            print(f"\nFound {len(opportunities)} opportunities:")
            print("-" * 80)
            
            for i, opp in enumerate(opportunities[:10], 1):  # Show top 10
                option = opp['option']
                metrics = opp['metrics']
                
                print(f"\n{i}. {opp['symbol']} - {option['type'].upper()} ${option['strike']} ({option['dte']} DTE)")
                print(f"   Current Price: ${opp['current_price']:.2f}")
                print(f"   Option Price: ${metrics['mid_price']:.2f}")
                print(f"   Delta: {metrics['delta']:.3f}")
                print(f"   Prob Profit: {metrics['prob_profit']:.1%}")
                print(f"   Risk/Reward: {metrics['risk_reward']:.2f}")
                print(f"   RSI: {opp['rsi']:.1f}, Momentum: {opp['momentum']:.3f}")
                print(f"   Score: {opp['score']:.1f}")
        else:
            print("No suitable opportunities found.")
        
        print(f"\nStrategy ready for live trading!")
        
    except Exception as e:
        print(f"Error running strategy: {e}")
