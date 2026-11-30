"""A fake Alpaca broker and data feed for unit tests. No network."""

from __future__ import annotations

import itertools
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from requests import Response
from requests.exceptions import HTTPError


def http_error(status: int) -> HTTPError:
    response = Response()
    response.status_code = status
    return HTTPError(f"{status} error", response=response)


class FakeBroker:
    """
    Orders fill according to fill_rule(order, quote) -> fill price or None.
    The default fills a sell limit when it is at or below the bid, a buy limit
    at or above the ask, and market orders at the bid/ask.
    """

    def __init__(self, equity: float = 50_000.0):
        self.equity = equity
        self.buying_power = equity
        self.positions: Dict[str, Dict[str, Any]] = {}
        self.orders: Dict[str, Dict[str, Any]] = {}
        self.quotes: Dict[str, Dict[str, float]] = {}
        self.greeks: Dict[str, Dict[str, float]] = {}
        self.iv: Dict[str, float] = {}
        self.placed: List[Dict[str, Any]] = []
        self.canceled: List[str] = []
        self._ids = itertools.count(1)
        self.fill_rule = self.default_fill_rule
        self.reject_prices: set = set()
        self.request_counts: Dict[str, int] = {}
        self.chains: Dict[str, List[Dict[str, Any]]] = {}

    # account ---------------------------------------------------------------
    def get_account(self) -> Dict[str, Any]:
        return {"equity": str(self.equity), "buying_power": str(self.buying_power),
                "account_number": "PATEST"}

    def ensure_paper_account(self) -> Dict[str, Any]:
        return self.get_account()

    # positions -------------------------------------------------------------
    def add_position(self, symbol: str, qty: int, entry: float, current: Optional[float] = None) -> None:
        self.positions[symbol] = {
            "symbol": symbol, "qty": str(qty), "avg_entry_price": str(entry),
            "current_price": str(current if current is not None else entry),
            "cost_basis": str(entry * qty * 100),
        }

    def get_positions(self) -> List[Dict[str, Any]]:
        return list(self.positions.values())

    def get_position(self, symbol: str) -> Optional[Dict[str, Any]]:
        return self.positions.get(symbol)

    # orders ----------------------------------------------------------------
    def default_fill_rule(self, order: Dict[str, Any], quote: Dict[str, float]) -> Optional[float]:
        bid, ask = quote.get("bp", 0), quote.get("ap", 0)
        if order["type"] == "market":
            return bid if order["side"] == "sell" else ask
        limit = float(order["limit_price"])
        if order["side"] == "sell" and bid and limit <= bid:
            return limit
        if order["side"] == "buy" and ask and limit >= ask:
            return limit
        return None

    def place_order(self, account_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        if payload.get("limit_price") and float(payload["limit_price"]) in self.reject_prices:
            raise http_error(422)
        order_id = f"o{next(self._ids)}"
        order = {**payload, "id": order_id, "status": "new", "filled_qty": "0",
                 "filled_avg_price": None, "filled_at": None,
                 "submitted_at": datetime.utcnow().isoformat() + "Z"}
        self.orders[order_id] = order
        self.placed.append(dict(order))
        self._try_fill(order)
        return dict(order)

    def _try_fill(self, order: Dict[str, Any]) -> None:
        if order["status"] not in ("new", "accepted", "partially_filled"):
            return
        price = self.fill_rule(order, self.quotes.get(order["symbol"], {}))
        if price is None:
            return
        qty = int(order["qty"])
        order.update(status="filled", filled_qty=str(qty), filled_avg_price=str(price),
                     filled_at=datetime.utcnow().isoformat() + "Z")
        symbol = order["symbol"]
        if order["side"] == "buy":
            self.add_position(symbol, qty, price)
        else:
            held = self.positions.get(symbol)
            if held:
                left = int(held["qty"]) - qty
                if left <= 0:
                    del self.positions[symbol]
                else:
                    held["qty"] = str(left)

    def get_order(self, order_id: str) -> Optional[Dict[str, Any]]:
        order = self.orders.get(order_id)
        return dict(order) if order else None

    def cancel_order(self, order_id: str) -> bool:
        order = self.orders.get(order_id)
        if not order or order["status"] not in ("new", "accepted", "partially_filled"):
            return False
        order["status"] = "canceled"
        self.canceled.append(order_id)
        return True

    def open_orders(self) -> List[Dict[str, Any]]:
        return [dict(o) for o in self.orders.values()
                if o["status"] in ("new", "accepted", "partially_filled")]

    def list_open_orders(self, symbol: Optional[str] = None) -> List[Dict[str, Any]]:
        return [o for o in self.open_orders() if symbol is None or o["symbol"] == symbol]

    def list_orders(self, symbol=None, status="all", side=None, after=None, direction="asc", limit=50):
        out = [dict(o) for o in self.orders.values()
               if (symbol is None or o["symbol"] == symbol) and (side is None or o["side"] == side)]
        if status == "closed":
            out = [o for o in out if o["status"] not in ("new", "accepted", "partially_filled")]
        return out

    def _request(self, method: str, path: str, params=None, payload=None, **_):
        if method == "GET" and path == "v2/orders":
            return self.open_orders()
        raise NotImplementedError(path)

    # market data -----------------------------------------------------------
    def get_option_snapshots(self, symbols: List[str], feed: str = "indicative"):
        out = {}
        for s in symbols:
            q = self.quotes.get(s, {})
            out[s] = {"latestQuote": dict(q), "greeks": dict(self.greeks.get(s, {})),
                      "impliedVolatility": self.iv.get(s)}
        return out

    def add_contract(self, underlying: str, option_symbol: str, option_type: str, strike: float,
                     bid: float, ask: float, expiry: str = "2026-12-18", delta=0.5, theta=-0.03):
        self.quotes[option_symbol] = {"bp": bid, "ap": ask}
        self.chains.setdefault(underlying, []).append({
            "expiryDate": f"{expiry}T00:00:00Z",
            "chainPerRoot": [{"chainPerStrikePrice": [{"strikePrice": strike, option_type: {
                "symbol": option_symbol, "bid": bid, "ask": ask, "delta": delta, "theta": theta}}]}],
        })

    def get_option_chain(self, symbol, **kwargs):
        return {"optionChain": self.chains.get(symbol, [])}

    def get_order_impact(self, account_id, payload):
        return {}

    def get_historical_data(self, *a, **k):
        return []

    def get_quote(self, symbol):
        return {"lastTradePrice": 100.0, "volume": 1_000_000}


def make_position(symbol: str, option_symbol: str, option_type: str = "call", entry: float = 2.0,
                  qty: int = 2, dte: int = 30, days_ago: int = 1, **extra) -> Dict[str, Any]:
    entry_date = datetime.now() - timedelta(days=days_ago)
    position = {
        "id": f"{symbol}_{option_type}_{entry_date:%Y%m%d}", "symbol": symbol,
        "option_type": option_type, "strike": 100.0, "dte": dte, "entry_price": entry,
        "entry_date": entry_date, "position_size": qty, "max_risk": entry * qty * 100,
        "stop_loss": entry * 0.5, "status": "open", "realized_pnl": 0.0,
        "entry_momentum": 0.5, "entry_rsi": 50, "entry_regime": "range",
        "breakout_level": None, "option_symbol": option_symbol, "order_id": None,
        "entry_iv": None,
    }
    position.update(extra)
    return position
