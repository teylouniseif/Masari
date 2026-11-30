import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np
from requests.exceptions import HTTPError

from .alpaca_data_fetcher import AlpacaDataFetcher
from .decision_log import now_iso
from .options_buy_strategy import OPTION_CONTRACT_MULTIPLIER, STOP_LOSS_REASON, OptionsBuyStrategy

# OCC-style option symbol: root ticker + YYMMDD + C/P + 8-digit strike, e.g. AAPL260819C00205000
_OPTION_SYMBOL_RE = re.compile(r"^([A-Z]{1,6})(\d{6})([CP])\d{8}$")

# client_order_id prefixes. An exit's reason is encoded in its order id, so a
# record lost from the state file can still recover why it was sold (MAS-6).
ENTRY_TAG = "masari-entry"
EXIT_TAG = "masari-exit"
_EXIT_REASON_CODES = {
    STOP_LOSS_REASON: "stop",
    "Time Decay Exit": "time",
    "Failed Breakout - back below resistance": "fbr",
    "Failed Breakout - back above support": "fbs",
    "RSI Reversal Signal": "rsi",
    "Momentum Divergence - Call Exit": "mdc",
    "Momentum Divergence - Put Exit": "mdp",
    "Delta Collapse - far out of the money": "dcol",
    "Deep In The Money - leverage spent": "ditm",
    "Theta Burn Exit": "theta",
    "IV Crush Exit": "ivc",
}
_EXIT_CODE_REASONS = {code: reason for reason, code in _EXIT_REASON_CODES.items()}

MARKET_OPEN_ET = (9, 30)
MARKET_CLOSE_ET = (16, 0)


def _underlying_symbol(option_symbol: str) -> Optional[str]:
    match = _OPTION_SYMBOL_RE.match(option_symbol)
    return match.group(1) if match else None


def _option_side(option_symbol: str) -> Optional[str]:
    match = _OPTION_SYMBOL_RE.match(option_symbol or "")
    if not match:
        return None
    return "call" if match.group(3) == "C" else "put"


def _same_underlying(option_root: Optional[str], symbol: str) -> bool:
    """OCC roots drop the class dot: BRK.B trades as BRKB... (MAS-8)."""
    if not option_root:
        return False
    return option_root.replace(".", "") == symbol.upper().replace(".", "").replace("-", "")


def round_to_tick(price: float) -> float:
    """Option ticks: $0.01 below $3, $0.05 from $3 (penny-pilot convention)."""
    tick = 0.01 if price < 3 else 0.05
    return round(round(price / tick) * tick, 2)


def exit_order_id(reason: str) -> str:
    code = _EXIT_REASON_CODES.get(reason, "other")
    return f"{EXIT_TAG}-{code}-{uuid.uuid4().hex[:10]}"


def reason_from_order_id(client_order_id: Optional[str]) -> Optional[str]:
    if not client_order_id or not client_order_id.startswith(EXIT_TAG + "-"):
        return None
    code = client_order_id[len(EXIT_TAG) + 1:].rsplit("-", 1)[0]
    return _EXIT_CODE_REASONS.get(code)


def trading_days_between(start: date, end: date) -> int:
    """Weekdays from start (exclusive) to end (inclusive). Holidays are not excluded."""
    if end <= start:
        return 0
    return int(np.busday_count(start + timedelta(days=1), end + timedelta(days=1)))


@dataclass
class AlpacaSandboxOrderResult:
    account_id: str
    payload: Dict[str, Any]
    option_symbol: Optional[str] = None
    impact: Optional[Dict[str, Any]] = None
    submitted: bool = False
    response: Optional[Dict[str, Any]] = None
    error: Optional[str] = None
    # Set when a guard (not a failure) passed the candidate over: duplicate
    # exposure, cooldown, exposure cap.
    skipped: bool = False
    events: List[str] = field(default_factory=list)


class AlpacaOptionsPlaySandboxExecutor:
    """
    Executes option decisions from OptionsBuyStrategy in Alpaca paper trading.
    """

    def __init__(
        self,
        data_fetcher: AlpacaDataFetcher,
        strategy: Optional[OptionsBuyStrategy] = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], datetime] = datetime.now,
        monotonic: Callable[[], float] = time.monotonic,
    ):
        self.data_fetcher = data_fetcher
        self.strategy = strategy
        # Injectable so tests can run order ladders without real waiting.
        self._sleep = sleep
        self._now = clock
        self._monotonic = monotonic
        account = self.data_fetcher.ensure_paper_account()
        self.account_id = account.get("account_number", "paper")

    @property
    def criteria(self):
        return self.strategy.criteria

    # ------------------------------------------------------------------ #
    # Entry guards
    # ------------------------------------------------------------------ #
    def _has_open_exposure(self, underlying_symbol: str) -> bool:
        """
        True if we already hold a position, or have a working (unfilled) order,
        on any option contract for this underlying. Prevents piling into the
        same name repeatedly across scans/scheduled runs before a prior order
        has even filled or been reconciled.
        """
        for position in self.data_fetcher.get_positions():
            if _same_underlying(_underlying_symbol(position.get("symbol", "")), underlying_symbol):
                return True

        open_orders = self.data_fetcher._request(
            "GET", "v2/orders", params={"status": "open", "limit": 500}
        )
        for order in open_orders:
            if _same_underlying(_underlying_symbol(order.get("symbol", "")), underlying_symbol):
                return True

        return False

    def cooldown_block(self, symbol: str) -> Optional[str]:
        """
        MAS-18: the scan kept re-buying what the monitor had just sold (a NFLX
        put stopped out and bought back 40 minutes later). Block re-entry on an
        underlying for cooldown_days trading days after an exit, longer after
        a stop.
        """
        if self.strategy is None:
            return None
        c = self.criteria
        if c.cooldown_days <= 0 and c.cooldown_days_after_stop <= 0:
            return None
        today = self._now().date()
        last = None
        for record in self.strategy.closed_positions:
            if record.get("symbol") != symbol or not isinstance(record.get("exit_date"), datetime):
                continue
            if last is None or record["exit_date"] > last["exit_date"]:
                last = record
        if last is None:
            return None
        stopped = last.get("exit_reason") == STOP_LOSS_REASON
        # A stop never gets a shorter cooldown than any other exit.
        window = max(c.cooldown_days, c.cooldown_days_after_stop) if stopped else c.cooldown_days
        elapsed = trading_days_between(last["exit_date"].date(), today)
        if window > 0 and elapsed < window:
            return (
                f"cooldown: {symbol} exited {last['exit_date']:%Y-%m-%d %H:%M} "
                f"({last.get('exit_reason')}), {elapsed} of {window} trading days elapsed"
            )
        return None

    def exposure_snapshot(self) -> Dict[str, Any]:
        """Broker option positions plus working entry orders (MAS-19)."""
        positions = [
            p for p in self.data_fetcher.get_positions() if _option_side(p.get("symbol", ""))
        ]
        orders = [
            o for o in self.data_fetcher.list_open_orders()
            if o.get("side") == "buy" and _option_side(o.get("symbol", ""))
        ]
        premium = sum(abs(float(p.get("cost_basis") or 0)) for p in positions)
        for o in orders:
            remaining = float(o.get("qty") or 0) - float(o.get("filled_qty") or 0)
            premium += remaining * float(o.get("limit_price") or 0) * OPTION_CONTRACT_MULTIPLIER
        sides = [_option_side(p["symbol"]) for p in positions] + [_option_side(o["symbol"]) for o in orders]
        return {
            "count": len(positions) + len(orders),
            "premium": premium,
            "calls": sides.count("call"),
            "puts": sides.count("put"),
        }

    def exposure_cap_block(self, option_type: str, order_cost: float) -> Optional[str]:
        """MAS-19: portfolio-level limits, none of which existed before."""
        c = self.criteria
        if c.max_open_positions <= 0 and c.max_total_premium_pct <= 0 and c.max_same_direction <= 0:
            return None
        snap = self.exposure_snapshot()
        if c.max_open_positions > 0 and snap["count"] + 1 > c.max_open_positions:
            return f"exposure cap: {snap['count']} open of max {c.max_open_positions} positions"
        if c.max_same_direction > 0:
            same = snap["calls"] if option_type == "call" else snap["puts"]
            if same + 1 > c.max_same_direction:
                return f"exposure cap: {same} open {option_type}s of max {c.max_same_direction}"
        if c.max_total_premium_pct > 0:
            equity = float(self.data_fetcher.get_account().get("equity", 0.0))
            limit = equity * c.max_total_premium_pct / 100.0
            if snap["premium"] + order_cost > limit:
                return (
                    f"exposure cap: premium ${snap['premium']:,.0f} + ${order_cost:,.0f} would exceed "
                    f"{c.max_total_premium_pct:g}% of equity (${limit:,.0f})"
                )
        return None

    # ------------------------------------------------------------------ #
    # Sizing and contract resolution
    # ------------------------------------------------------------------ #
    def _calculate_quantity(self, limit_price: float) -> int:
        """
        Size the order so max risk (premium paid is the full risk on a long
        option) stays within criteria.max_risk_per_trade percent of account
        equity, and never exceeds available buying power.
        """
        if self.strategy is None or limit_price <= 0:
            return 1

        per_contract_cost = limit_price * OPTION_CONTRACT_MULTIPLIER
        if per_contract_cost <= 0:
            return 0

        account = self.data_fetcher.get_account()
        equity = float(account.get("equity", 0.0))
        buying_power = float(account.get("buying_power", 0.0))

        risk_budget = equity * (self.strategy.criteria.max_risk_per_trade / 100.0)
        by_risk = int(risk_budget // per_contract_cost)
        by_buying_power = int(buying_power // per_contract_cost)

        return max(min(by_risk, by_buying_power), 0)

    def max_affordable_premium(self) -> float:
        """
        Highest per-share premium at which _calculate_quantity still buys one
        contract. Lets the caller pass over contracts it could never size
        instead of spending its order slot on one.
        """
        account = self.data_fetcher.get_account()
        equity = float(account.get("equity", 0.0))
        buying_power = float(account.get("buying_power", 0.0))
        risk_budget = equity * (self.strategy.criteria.max_risk_per_trade / 100.0)
        return min(risk_budget, buying_power) / OPTION_CONTRACT_MULTIPLIER

    def _collect_option_candidates(self, symbol: str, option_type: Optional[str] = None) -> List[Dict[str, Any]]:
        try:
            chain = self.data_fetcher.get_option_chain(symbol, option_type=option_type)
        except TypeError:
            chain = self.data_fetcher.get_option_chain(symbol)
        candidates: List[Dict[str, Any]] = []

        for expiry_block in chain.get("optionChain", []):
            expiry_date = expiry_block.get("expiryDate")
            for root in expiry_block.get("chainPerRoot", []):
                for strike_block in root.get("chainPerStrikePrice", []):
                    strike_price = strike_block.get("strikePrice")
                    if strike_price is None:
                        continue

                    for leg_type in ("call", "put"):
                        leg = strike_block.get(leg_type, {})
                        if not leg:
                            continue

                        bid = leg.get("bid", 0.0) or 0.0
                        ask = leg.get("ask", 0.0) or 0.0
                        candidates.append(
                            {
                                "option_symbol": leg.get("symbol"),
                                "type": leg_type,
                                "strike": float(strike_price),
                                "expiry_date": expiry_date,
                                "bid": float(bid),
                                "ask": float(ask),
                                "mid": (bid + ask) / 2 if bid > 0 and ask > 0 else 0.0,
                                "delta": leg.get("delta"),
                                "theta": leg.get("theta"),
                            }
                        )
        return candidates

    def _resolve_option_contract(
        self,
        symbol: str,
        option_type: str,
        strike: float,
        target_dte: int,
        option_symbol: Optional[str] = None,
    ) -> Dict[str, Any]:
        candidates = self._collect_option_candidates(symbol, option_type.lower())
        typed = [c for c in candidates if c["type"] == option_type.lower() and c.get("option_symbol")]
        if not typed:
            raise ValueError(f"No {option_type} options found for {symbol}.")

        # The scan now records the exact contract; prefer it when still quoted.
        if option_symbol:
            exact = [c for c in typed if c["option_symbol"] == option_symbol]
            if exact:
                typed = exact

        for candidate in typed:
            expiry_raw = candidate.get("expiry_date")
            if not expiry_raw:
                candidate["dte"] = 10_000
                continue
            expiry = datetime.fromisoformat(expiry_raw.replace("Z", "+00:00"))
            candidate["dte"] = (expiry - datetime.now(expiry.tzinfo)).days

        typed.sort(
            key=lambda c: (
                abs(c["strike"] - float(strike)),
                abs(c.get("dte", 10_000) - int(target_dte)),
            )
        )
        return typed[0]

    def _build_order_payload(
        self,
        option_symbol: str,
        quantity: int,
        side: str = "buy",
        order_type: str = "limit",
        limit_price: Optional[float] = None,
        time_in_force: str = "day",
        position_intent: str = "buy_to_open",
        client_order_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        payload = {
            "symbol": option_symbol,
            "qty": str(int(quantity)),
            "side": side,
            "type": order_type,
            "time_in_force": time_in_force.lower(),
            "order_class": "simple",
            "position_intent": position_intent,
        }
        if limit_price is not None:
            payload["limit_price"] = str(round(float(limit_price), 2))
        if client_order_id:
            payload["client_order_id"] = client_order_id
        return payload

    def entry_limit_price(self, resolved: Dict[str, Any], fallback_mid: float) -> float:
        """MAS-12: the full ask (v5), or the mid plus a fraction of the spread."""
        ask, bid = resolved.get("ask") or 0.0, resolved.get("bid") or 0.0
        if self.criteria.entry_price_style == "mid_plus" and ask > 0 and bid > 0:
            mid = (ask + bid) / 2
            price = round_to_tick(mid + self.criteria.entry_mid_plus_fraction * (ask - bid))
            return min(max(price, bid), ask)
        return ask if ask > 0 else fallback_mid

    # ------------------------------------------------------------------ #
    # Order polling
    # ------------------------------------------------------------------ #
    def _wait_for_fill(self, order_id: str, seconds: float, poll: float = 2.0) -> Dict[str, Any]:
        """The order once filled, or as it stands after `seconds`."""
        deadline = self._monotonic() + seconds
        order = self.data_fetcher.get_order(order_id) or {}
        while order.get("status") != "filled" and self._monotonic() < deadline:
            if order.get("status") in AlpacaOptionsPlaySandboxExecutor._TERMINAL_UNFILLED_STATUSES:
                break
            self._sleep(min(poll, max(deadline - self._monotonic(), 0)))
            order = self.data_fetcher.get_order(order_id) or order
        return order

    def _cancel_and_settle(self, order_id: str) -> Dict[str, Any]:
        """Cancel and return the final state of the order (with any partial fill)."""
        self.data_fetcher.cancel_order(order_id)
        order = self.data_fetcher.get_order(order_id) or {}
        for _ in range(5):
            if order.get("status") not in self._OPEN_ORDER_STATUSES:
                break
            self._sleep(1.0)
            order = self.data_fetcher.get_order(order_id) or order
        return order

    # ------------------------------------------------------------------ #
    # Entries
    # ------------------------------------------------------------------ #
    def execute_opportunity(
        self,
        opportunity: Dict[str, Any],
        quantity: Optional[int] = None,
        submit_order: bool = False,
        preview_impact: bool = True,
        time_in_force: str = "day",
    ) -> AlpacaSandboxOrderResult:
        symbol = opportunity["symbol"]
        option = opportunity["option"]
        metrics = opportunity.get("metrics", {})

        def skip(reason: str) -> AlpacaSandboxOrderResult:
            return AlpacaSandboxOrderResult(
                account_id=self.account_id, payload={}, error=reason, skipped=True
            )

        if submit_order and self._has_open_exposure(symbol):
            return skip(
                f"Skipping {symbol}: already have an open position or working order "
                "on this underlying. Close/cancel it first, or let it resolve, before "
                "opening another."
            )
        cooldown = self.cooldown_block(symbol)
        if cooldown:
            return skip(f"Skipping {symbol}: {cooldown}")

        try:
            resolved = self._resolve_option_contract(
                symbol=symbol,
                option_type=option["type"],
                strike=option["strike"],
                target_dte=option["dte"],
                option_symbol=option.get("option_symbol"),
            )

            # Re-checked here because the contract is re-resolved from a fresh
            # chain and may not be the one the scan qualified.
            if resolved.get("delta") is None or resolved.get("theta") is None:
                raise ValueError(
                    f"{resolved['option_symbol']} has no Greeks in the feed; not buying a "
                    "contract the Greek exits can't monitor."
                )

            limit = self.entry_limit_price(resolved, metrics.get("mid_price", 0))
            if limit <= 0:
                raise ValueError("Could not determine a valid limit price for the option order.")

            if quantity is None:
                quantity = self._calculate_quantity(limit)
                if quantity < 1:
                    raise ValueError(
                        f"Sizing to {self.strategy.criteria.max_risk_per_trade}% max risk per "
                        f"trade yields 0 contracts at ${limit:.2f}/contract given current "
                        "account equity/buying power."
                    )

            if self.strategy is not None:
                cap = self.exposure_cap_block(option["type"], limit * quantity * OPTION_CONTRACT_MULTIPLIER)
                if cap:
                    return skip(f"Skipping {symbol}: {cap}")

            payload = self._build_order_payload(
                option_symbol=resolved["option_symbol"],
                quantity=quantity,
                limit_price=limit,
                time_in_force=time_in_force,
                client_order_id=f"{ENTRY_TAG}-{uuid.uuid4().hex[:12]}",
            )

            result = AlpacaSandboxOrderResult(
                account_id=self.account_id,
                option_symbol=resolved["option_symbol"],
                payload=payload,
            )

            if preview_impact:
                result.impact = self.data_fetcher.get_order_impact(self.account_id, payload)

            if submit_order:
                result.response = self.data_fetcher.place_order(self.account_id, payload)
                result.submitted = True
                order_id = (result.response or {}).get("id")
                limit, quantity, order_id = self._reprice_entry_if_unfilled(
                    result, resolved, order_id, limit, quantity, time_in_force
                )

                if self.strategy is not None:
                    position = self.strategy.create_position(opportunity, position_size=quantity)
                    # Track against the actual resolved contract and submitted limit price,
                    # not the (possibly stale) values captured during the earlier scan.
                    position["option_symbol"] = resolved["option_symbol"]
                    position["entry_limit_price"] = limit
                    position["entry_price"] = limit
                    position["entry_price_style"] = self.criteria.entry_price_style
                    if resolved.get("bid") and resolved.get("ask"):
                        position["entry_mid"] = (resolved["bid"] + resolved["ask"]) / 2
                    # Needed by monitor_and_close to tell "order hasn't filled yet" apart
                    # from "position filled and is now gone" when get_position() is empty.
                    position["order_id"] = order_id
                    position["max_risk"] = limit * quantity * 100
                    position["stop_loss"] = limit * self.strategy.criteria.stop_loss_multiplier
                    # MAS-7: most entries fill within seconds; record the fill now
                    # rather than waiting for the next monitor run.
                    if order_id:
                        self.sync_entry_fill(position, self._wait_for_fill(order_id, 5.0))
                    result.impact = result.impact or {}
                    result.impact["tracked_position_id"] = position["id"]

            return result

        except Exception as exc:
            return AlpacaSandboxOrderResult(
                account_id=self.account_id,
                payload={},
                error=f"{type(exc).__name__}: {exc}",
            )

    def _reprice_entry_if_unfilled(
        self,
        result: AlpacaSandboxOrderResult,
        resolved: Dict[str, Any],
        order_id: Optional[str],
        limit: float,
        quantity: int,
        time_in_force: str,
    ) -> Tuple[float, int, Optional[str]]:
        """
        MAS-12: a mid_plus entry that has not filled after entry_reprice_seconds
        is repriced once to the ask. A partial fill is kept as the position.
        """
        ask = resolved.get("ask") or 0
        if (
            self.criteria.entry_price_style != "mid_plus"
            or not order_id
            or ask <= limit
        ):
            return limit, quantity, order_id
        order = self._wait_for_fill(order_id, self.criteria.entry_reprice_seconds)
        if order.get("status") == "filled":
            return limit, quantity, order_id
        order = self._cancel_and_settle(order_id)
        filled = int(float(order.get("filled_qty") or 0))
        if order.get("status") == "filled" or filled >= quantity:
            return limit, quantity, order_id
        if filled > 0:
            result.events.append(f"mid_plus partially filled {filled}/{quantity}; kept, not repriced")
            return limit, filled, order_id
        payload = self._build_order_payload(
            option_symbol=resolved["option_symbol"],
            quantity=quantity,
            limit_price=ask,
            time_in_force=time_in_force,
            client_order_id=f"{ENTRY_TAG}-{uuid.uuid4().hex[:12]}",
        )
        result.response = self.data_fetcher.place_order(self.account_id, payload)
        result.payload = payload
        result.events.append(f"mid_plus {limit} unfilled after {self.criteria.entry_reprice_seconds:.0f}s; repriced to ask {ask}")
        if self.strategy is not None:
            self.strategy.unfilled_entries.append({
                "time": now_iso(), "option_symbol": resolved["option_symbol"],
                "limit_price": limit, "style": "mid_plus", "repriced_to": ask,
            })
        return ask, quantity, (result.response or {}).get("id")

    def execute_ranked(
        self,
        opportunities: List[Dict[str, Any]],
        max_orders: int,
        submit_order: bool,
        preview_impact: bool = True,
        on_result: Optional[Callable[[int, Dict[str, Any], AlpacaSandboxOrderResult], None]] = None,
    ) -> Dict[str, Dict[str, Any]]:
        """
        Place up to max_orders entries from the ranked list.

        v5 tried only opportunities[:max_orders]: when the top pick was blocked
        by the duplicate guard the hour bought nothing (~47 times since Oct 16).
        With fallback_to_next_candidate it walks down the list past candidates
        that are blocked or fail, bounded by max_order_attempts (MAS-27).

        Returns option_symbol -> {'ordered', 'reason'} for the decision log.
        """
        outcomes: Dict[str, Dict[str, Any]] = {}
        fallback = self.criteria.fallback_to_next_candidate if self.strategy else False
        pool = opportunities if fallback else opportunities[:max_orders]
        placed = attempts = 0
        for idx, opp in enumerate(pool, start=1):
            if placed >= max_orders or (fallback and attempts >= self.criteria.max_order_attempts):
                break
            attempts += 1
            result = self.execute_opportunity(opp, submit_order=submit_order, preview_impact=preview_impact)
            key = opp["option"].get("option_symbol") or f"{opp['symbol']}:{opp['option']['strike']}"
            if result.error:
                outcomes[key] = {"ordered": False, "reason": result.error}
                if fallback:
                    print(f"  skipped {opp['symbol']}: {result.error}")
            else:
                placed += 1
                outcomes[key] = {
                    "ordered": bool(result.submitted),
                    "reason": "ordered" if result.submitted else "preview only",
                }
            if on_result:
                on_result(idx, opp, result)
        return outcomes

    def sync_entry_fill(self, position: Dict[str, Any], order: Optional[Dict[str, Any]] = None) -> bool:
        """
        MAS-7: replace the limit price with the actual fill once the entry
        order has filled, and size the stop and max risk off the fill.
        """
        if position.get("entry_fill_price") is not None or not position.get("order_id"):
            return False
        order = order or self.data_fetcher.get_order(position["order_id"]) or {}
        filled_qty = float(order.get("filled_qty") or 0)
        if not order.get("filled_avg_price") or filled_qty <= 0:
            return False
        if order.get("status") not in ("filled",) and order.get("status") in self._OPEN_ORDER_STATUSES:
            return False  # partially filled and still working: wait for the rest
        fill = float(order["filled_avg_price"])
        position.setdefault("entry_limit_price", position.get("entry_price"))
        position["entry_fill_price"] = fill
        position["entry_price"] = fill
        position["entry_filled_at"] = order.get("filled_at")
        position["position_size"] = int(filled_qty)
        position["max_risk"] = fill * int(filled_qty) * OPTION_CONTRACT_MULTIPLIER
        position["stop_loss"] = fill * self.criteria.stop_loss_multiplier
        if position.get("entry_mid"):
            # Positive = cost: paid above the mid.
            position["entry_slippage"] = round(fill - position["entry_mid"], 4)
        return True

    # ------------------------------------------------------------------ #
    # Exits
    # ------------------------------------------------------------------ #
    def in_open_guard(self) -> bool:
        """MAS-11: inside the first open_guard_minutes of the regular session."""
        minutes = self.criteria.open_guard_minutes if self.strategy else 0
        if minutes <= 0:
            return False
        now = self._now()
        open_at = now.replace(hour=MARKET_OPEN_ET[0], minute=MARKET_OPEN_ET[1], second=0, microsecond=0)
        return open_at <= now < open_at + timedelta(minutes=minutes)

    def _days_left(self, position: Dict[str, Any]) -> int:
        entry_date = position.get("entry_date")
        held = (self._now() - entry_date).days if isinstance(entry_date, datetime) else 0
        return int(position.get("dte", 0)) - held

    def _quote(self, snapshot: Optional[Dict[str, Any]]) -> Tuple[float, float]:
        quote = (snapshot or {}).get("latestQuote") or {}
        return float(quote.get("bp") or 0.0), float(quote.get("ap") or 0.0)

    def _cancel_working_sells(self, option_symbol: str) -> None:
        """Never two open sell orders for the same contract (MAS-10)."""
        for order in self.data_fetcher.list_open_orders(option_symbol):
            if order.get("side") == "sell" and order.get("symbol") == option_symbol:
                self._cancel_and_settle(order["id"])

    def _sell(
        self,
        position: Dict[str, Any],
        qty: int,
        reason: str,
        snapshot: Optional[Dict[str, Any]],
        result: AlpacaSandboxOrderResult,
    ) -> Dict[str, Any]:
        """
        Sell qty contracts. Returns {'fills': [(qty, price)], 'working_order': order or None}.

        market style (v5): one market order.
        limit style (MAS-10): limit orders from the mid toward the bid over
        exit_limit_steps steps, waiting exit_limit_wait_seconds per step
        (stop_limit_wait_seconds for a stop); the last step sits at the bid
        and is left working if it does not fill, to be picked up next run.
        The spread is crossed at once when DTE <= exit_cross_dte or there is
        no bid to anchor a limit to.
        """
        c = self.criteria
        option_symbol = position["option_symbol"]
        fills: List[Tuple[int, float]] = []
        is_stop = reason == STOP_LOSS_REASON
        use_limit = c.exit_order_style == "limit" or (is_stop and self.in_open_guard())
        bid, ask = self._quote(snapshot)
        cross_now = bid <= 0 or ask <= 0 or self._days_left(position) <= c.exit_cross_dte

        def place(payload: Dict[str, Any]) -> Dict[str, Any]:
            response = self.data_fetcher.place_order(self.account_id, payload)
            result.response = response
            result.payload = payload
            result.submitted = True
            return response

        if not use_limit or cross_now:
            if use_limit and cross_now:
                result.events.append(
                    f"crossing at market: bid {bid}, ask {ask}, {self._days_left(position)} DTE"
                )
            payload = self._build_order_payload(
                option_symbol, qty, side="sell", order_type="market",
                position_intent="sell_to_close", client_order_id=exit_order_id(reason),
            )
            order = self._wait_for_fill(place(payload)["id"], 10.0)
            if order.get("status") == "filled":
                fills.append((int(float(order["filled_qty"])), float(order["filled_avg_price"])))
                return {"fills": fills, "working_order": None, "mid": (bid + ask) / 2 if bid and ask else None}
            return {"fills": fills, "working_order": order, "mid": (bid + ask) / 2 if bid and ask else None}

        mid = (bid + ask) / 2
        steps = max(int(c.exit_limit_steps), 1)
        wait = c.stop_limit_wait_seconds if is_stop else c.exit_limit_wait_seconds
        remaining = qty
        for step in range(steps + 1):
            if step > 0:
                fresh = self.strategy and self._snapshot(option_symbol)
                b, a = self._quote(fresh)
                if b > 0 and a > 0:
                    bid, ask = b, a
            last = step == steps
            price = bid if last else round_to_tick(mid - (mid - bid) * step / steps)
            price = max(price, bid)
            payload = self._build_order_payload(
                option_symbol, remaining, side="sell", order_type="limit", limit_price=price,
                position_intent="sell_to_close", client_order_id=exit_order_id(reason),
            )
            try:
                response = place(payload)
            except HTTPError as exc:
                # A price off the tick grid is rejected outright; the bid is
                # always a valid price, so go straight to it.
                result.events.append(f"limit {price} rejected ({exc}); going to the bid")
                if last:
                    raise
                continue
            order = self._wait_for_fill(response["id"], wait)
            if order.get("status") == "filled":
                fills.append((int(float(order["filled_qty"])), float(order["filled_avg_price"])))
                result.events.append(f"filled {remaining} at {order['filled_avg_price']} (step {step}, limit {price})")
                return {"fills": fills, "working_order": None, "mid": mid}
            if last:
                result.events.append(f"limit at bid {price} not filled in {wait:.0f}s; left working")
                return {"fills": fills, "working_order": order, "mid": mid}
            order = self._cancel_and_settle(response["id"])
            partial = int(float(order.get("filled_qty") or 0))
            if partial > 0:
                fills.append((partial, float(order["filled_avg_price"])))
                remaining -= partial
                if order.get("status") == "filled" or remaining <= 0:
                    return {"fills": fills, "working_order": None, "mid": mid}
        return {"fills": fills, "working_order": None, "mid": mid}

    def close_opportunity(
        self,
        position: Dict[str, Any],
        current_price: Optional[float] = None,
        exit_reason: str = "Manual sell-to-close",
        submit_order: bool = True,
        snapshot: Optional[Dict[str, Any]] = None,
    ) -> AlpacaSandboxOrderResult:
        """Sell-to-close a tracked position at Alpaca and record realized P&L on the strategy."""
        option_symbol = position.get("option_symbol")
        if not option_symbol:
            return AlpacaSandboxOrderResult(
                account_id=self.account_id,
                payload={},
                error="Position has no option_symbol; cannot close it via Alpaca.",
            )

        broker_position = self.data_fetcher.get_position(option_symbol)
        if broker_position is None:
            return AlpacaSandboxOrderResult(
                account_id=self.account_id,
                payload={},
                error=f"No open Alpaca position found for {option_symbol}.",
            )

        qty = abs(int(float(broker_position.get("qty", position.get("position_size", 1)))))
        if current_price is None:
            current_price = float(broker_position.get("current_price", 0.0))

        result = AlpacaSandboxOrderResult(
            account_id=self.account_id,
            option_symbol=option_symbol,
            payload=self._build_order_payload(
                option_symbol=option_symbol, quantity=qty, side="sell",
                order_type="market" if self.strategy is None or self.criteria.exit_order_style == "market" else "limit",
                position_intent="sell_to_close",
            ),
        )
        if not submit_order:
            return result

        try:
            self._cancel_working_sells(option_symbol)
            if snapshot is None:
                snapshot = self._snapshot(option_symbol)
            outcome = self._sell(position, qty, exit_reason, snapshot, result)
            fills = outcome["fills"] + [tuple(f) for f in position.pop("exit_partial_fills", [])]
            working = outcome["working_order"]
            if self.strategy is None:
                return result
            if working is not None:
                # Not (fully) filled yet: keep the position open with the order
                # attached; the next monitor run settles it (MAS-10).
                position["pending_exit_order_id"] = working.get("id")
                position["pending_exit_reason"] = exit_reason
                position["pending_exit_mid"] = outcome.get("mid")
                position["exit_partial_fills"] = [list(f) for f in fills]
                result.events.append(f"exit order {working.get('id')} pending ({working.get('status')})")
                return result
            filled_qty = sum(q for q, _ in fills)
            fill_price = sum(q * p for q, p in fills) / filled_qty if filled_qty else None
            self.strategy.close_position(
                {
                    "position": position,
                    "current_price": fill_price if fill_price is not None else current_price,
                    "exit_reason": exit_reason,
                    "exit_order_id": (result.response or {}).get("id"),
                    "exit_fill_price": fill_price,
                    "exit_mid": outcome.get("mid"),
                    "exit_decision_price": current_price,
                    "exit_order_style": self.criteria.exit_order_style,
                }
            )
        except Exception as exc:
            result.error = f"{type(exc).__name__}: {exc}"

        return result

    # Order still working its way to a fill; not a position yet, not gone either.
    _OPEN_ORDER_STATUSES = {
        "new", "accepted", "pending_new", "accepted_for_bidding",
        "partially_filled", "pending_cancel", "pending_replace",
        "calculated", "held", "pending_review",
    }
    # Order died before ever filling: there was never a real position to close.
    _TERMINAL_UNFILLED_STATUSES = {
        "canceled", "expired", "rejected", "done_for_day", "replaced", "suspended", "stopped",
    }

    def _settle_pending_exit(self, position: Dict[str, Any]) -> bool:
        """
        A limit exit left working by the previous run. True if it closed the
        position. Otherwise it is cancelled (any partial fill kept) and the
        position is evaluated afresh this run.
        """
        order_id = position.get("pending_exit_order_id")
        if not order_id:
            return False
        order = self.data_fetcher.get_order(order_id) or {}
        reason = position.get("pending_exit_reason") or reason_from_order_id(order.get("client_order_id"))
        fills = [tuple(f) for f in position.get("exit_partial_fills", [])]
        if order.get("status") in self._OPEN_ORDER_STATUSES:
            order = self._cancel_and_settle(order_id)
        filled = int(float(order.get("filled_qty") or 0))
        if filled > 0 and order.get("filled_avg_price"):
            fills.append((filled, float(order["filled_avg_price"])))
        position.pop("pending_exit_order_id", None)
        if order.get("status") == "filled" or (
            self.data_fetcher.get_position(position["option_symbol"]) is None and fills
        ):
            qty = sum(q for q, _ in fills)
            price = sum(q * p for q, p in fills) / qty
            position.pop("exit_partial_fills", None)
            self.strategy.close_position({
                "position": position, "current_price": price,
                "exit_reason": reason or "Closed at broker (reconciled from fill history)",
                "exit_order_id": order_id, "exit_fill_price": price,
                "exit_mid": position.pop("pending_exit_mid", None),
                "exit_order_style": self.criteria.exit_order_style,
            })
            return True
        position["exit_partial_fills"] = [list(f) for f in fills]
        return False

    def sync_exit_fills(self) -> int:
        """MAS-7: replace monitor-read exit prices with the fills, once they exist."""
        updated = 0
        for record in self.strategy.closed_positions:
            if not record.get("exit_fill_pending") or not record.get("exit_order_id"):
                continue
            order = self.data_fetcher.get_order(record["exit_order_id"]) or {}
            if order.get("status") == "filled" and order.get("filled_avg_price"):
                record["exit_fill_price"] = float(order["filled_avg_price"])
                record["exit_fill_pending"] = False
                self.strategy._recompute_final_pnl(record)
                updated += 1
            elif order.get("status") in self._TERMINAL_UNFILLED_STATUSES:
                record["exit_fill_pending"] = False
        return updated

    def monitor_and_close(self, submit_order: bool = True) -> List[AlpacaSandboxOrderResult]:
        """
        Check tracked open positions against live Alpaca data. Closes any that hit an
        exit condition (stop loss, time decay, technical or Greek signal), and
        reconciles positions no longer held at the broker (expired or exercised).
        """
        if self.strategy is None:
            return []

        results: List[AlpacaSandboxOrderResult] = []
        if submit_order:
            self.sync_exit_fills()
        guard = self.in_open_guard()

        for position in list(self.strategy.open_positions):
            option_symbol = position.get("option_symbol")
            if not option_symbol:
                continue

            if submit_order and position.get("pending_exit_order_id"):
                if self._settle_pending_exit(position):
                    continue

            broker_position = self.data_fetcher.get_position(option_symbol)

            if broker_position is None:
                self._reconcile_missing_position(position)
                continue

            if submit_order:
                self.sync_entry_fill(position)

            current_price = float(broker_position.get("current_price", 0.0))
            snapshot = self._snapshot(option_symbol)
            exit_reason = self.strategy.evaluate_exit(position, current_price, snapshot=snapshot)
            if not exit_reason:
                continue
            if guard and exit_reason != STOP_LOSS_REASON:
                print(f"  [open-guard] {position['id']}: deferring '{exit_reason}' until "
                      f"{self.criteria.open_guard_minutes} min after the open")
                self.strategy.exits_log.write({
                    "time": now_iso(), "kind": "deferred_exit", "position_id": position["id"],
                    "option_symbol": option_symbol, "reason": exit_reason, "price": current_price,
                    "config_hash": self.strategy.config_hash,
                })
                continue
            result = self.close_opportunity(
                position,
                current_price=current_price,
                exit_reason=exit_reason,
                submit_order=submit_order,
                snapshot=snapshot,
            )
            self.strategy.exits_log.write({
                "time": now_iso(), "kind": "exit", "position_id": position["id"],
                "option_symbol": option_symbol, "reason": exit_reason, "price": current_price,
                "submitted": result.submitted, "error": result.error, "events": result.events,
                "fill_price": position.get("exit_fill_price"),
                "pending_order": position.get("pending_exit_order_id"),
                "config_hash": self.strategy.config_hash,
            })
            results.append(result)

        return results

    def _snapshot(self, option_symbol: str) -> Optional[Dict[str, Any]]:
        """Live Greeks, IV and quote for one contract, or None so the Greek exits are skipped."""
        try:
            return self.data_fetcher.get_option_snapshots([option_symbol]).get(option_symbol)
        except Exception as exc:
            print(f"Could not fetch snapshot for {option_symbol}: {exc}")
            return None

    # Kept for callers of the old name.
    _option_snapshot = _snapshot

    def _reconcile_missing_position(self, position: Dict[str, Any]) -> None:
        """
        get_position() found nothing, which is ambiguous on its own: it means either
        the entry order hasn't filled yet (still working, or died without filling -
        completely normal right after entry, since these are day-limit orders) or a
        real position existed and is now gone. Only the entry order's own status
        tells those apart, so check it before concluding anything.
        """
        order_id = position.get("order_id")
        order = self.data_fetcher.get_order(order_id) if order_id else None

        if order is None:
            # No order to check against (e.g. an older record from before this field
            # existed). Fall back to the previous best-effort behavior rather than
            # silently losing the position.
            self._close_with_unknown_pnl(
                position, "No longer held at Alpaca (expired, exercised, or closed elsewhere)"
            )
            return

        status = order.get("status")
        filled_qty = float(order.get("filled_qty") or 0)

        if filled_qty == 0 and status in self._OPEN_ORDER_STATUSES:
            # Never filled yet. Leave it tracked and check again next tick.
            return

        if filled_qty == 0 and status in self._TERMINAL_UNFILLED_STATUSES:
            # Entry order died before ever filling - this was never a real position,
            # so it doesn't belong in closed_positions distorting P&L stats either.
            # Kept aside for the fill rate (MAS-12/24).
            self.strategy.unfilled_entries.append({
                "time": now_iso(), "position_id": position.get("id"),
                "option_symbol": position.get("option_symbol"),
                "limit_price": position.get("entry_limit_price", position.get("entry_price")),
                "style": position.get("entry_price_style", "ask"), "status": status,
            })
            self.strategy.open_positions.remove(position)
            return

        # The fill can land between the position lookup and the order lookup -
        # queued orders fill in the first seconds after the open - so the order
        # reads as filled while the position read was empty. Look again before
        # calling it closed.
        if self.data_fetcher.get_position(position["option_symbol"]) is not None:
            return

        self.sync_entry_fill(position, order)

        # The entry order did fill at some point and the position is gone now: a
        # genuine close. Look for the actual closing fill before giving up on price.
        closing = self._find_closing_fill(position["option_symbol"], after=order.get("filled_at"))
        if closing is not None:
            # An exit this bot placed carries its reason in the order id, so a
            # record lost to a save collision still keeps its exit reason.
            reason = reason_from_order_id(closing.get("client_order_id"))
            self.strategy.close_position(
                {
                    "position": position,
                    "current_price": float(closing["filled_avg_price"]),
                    "exit_reason": reason or "Closed at broker (reconciled from fill history)",
                    "exit_order_id": closing.get("id"),
                    "exit_fill_price": float(closing["filled_avg_price"]),
                }
            )
        else:
            self._close_with_unknown_pnl(
                position,
                "Closed at broker with no recoverable exit price (likely expired ITM/OTM)",
            )

    def _close_with_unknown_pnl(self, position: Dict[str, Any], reason: str) -> None:
        position["status"] = "closed"
        position["exit_date"] = datetime.now()
        position["exit_reason"] = reason
        position["final_pnl"] = None
        self.strategy.open_positions.remove(position)
        self.strategy.closed_positions.append(position)

    def _find_closing_fill(self, option_symbol: str, after: Optional[str]) -> Optional[Dict[str, Any]]:
        try:
            orders = self.data_fetcher.list_orders(
                symbol=option_symbol, status="closed", side="sell", after=after, limit=10
            )
        except Exception:
            return None
        for order in orders:
            if order.get("status") == "filled" and order.get("filled_avg_price"):
                return order
        return None

    def _find_closing_fill_price(self, option_symbol: str, after: Optional[str]) -> Optional[float]:
        order = self._find_closing_fill(option_symbol, after)
        return float(order["filled_avg_price"]) if order else None
