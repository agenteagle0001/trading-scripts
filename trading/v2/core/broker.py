"""Single broker client. Wraps Alpaca REST API. Only place that talks to the broker."""
import os
import requests
from dataclasses import dataclass
from typing import Optional


def _load_headers():
    """Import secret_config from parent trading/ directory."""
    import sys
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))) + "/..")
    from secret_config import get_alpaca_headers
    return get_alpaca_headers()


@dataclass
class Order:
    """Order payload. Convertible to API JSON."""
    symbol: str
    qty: int
    side: str                        # "buy" | "sell"
    type: str = "market"
    limit_price: Optional[float] = None
    time_in_force: str = "day"
    extended_hours: bool = False

    def to_payload(self) -> dict:
        p = {
            "symbol": self.symbol,
            "qty": self.qty,
            "side": self.side,
            "type": self.type,
            "time_in_force": self.time_in_force,
        }
        if self.limit_price is not None:
            p["limit_price"] = str(self.limit_price)
        if self.extended_hours:
            p["extended_hours"] = True
        return p


class Broker:
    """Paper-or-live Alpaca client. One instance per trader process.

    Uses two hosts:
      - paper-api.alpaca.markets (or api.alpaca.markets) for trading: account, positions, orders
      - data.alpaca.markets (or data.sandbox.alpaca.markets) for market data: bars, snapshots, quotes
    """

    def __init__(self, paper: bool = True):
        if paper:
            self.trade_base = "https://paper-api.alpaca.markets"
        else:
            self.trade_base = "https://api.alpaca.markets"
        # Market data: always use the live data host. The sandbox data host
        # rejects paper keys; live data is read-only and safe for paper accounts.
        self.data_base = "https://data.alpaca.markets"
        self.headers = _load_headers()
        # Back-compat: keep .base for callers that used it
        self.base = self.trade_base

    def _req(self, method: str, path: str, base: Optional[str] = None, **kwargs) -> requests.Response:
        if base is None:
            base = self.trade_base
        return requests.request(method, f"{base}{path}", headers=self.headers, timeout=15, **kwargs)

    def _req(self, method: str, path: str, base: Optional[str] = None, **kwargs) -> requests.Response:
        if base is None:
            base = self.trade_base
        return requests.request(method, f"{base}{path}", headers=self.headers, timeout=15, **kwargs)

    def get_account(self) -> dict:
        r = self._req("GET", "/v2/account")
        r.raise_for_status()
        return r.json()

    def get_positions(self) -> list:
        r = self._req("GET", "/v2/positions")
        r.raise_for_status()
        return r.json() or []

    def get_orders(self, status: str = "open") -> list:
        r = self._req("GET", f"/v2/orders?status={status}")
        r.raise_for_status()
        return r.json() or []

    def get_orders_paged(self, status: str = "closed", limit: int = 500,
                         until: Optional[str] = None) -> list:
        """Every order of a status, walking backwards through time.

        Alpaca returns at most `limit` orders per page and orders newest
        first, so a full history needs the cursor walked back with `until`.
        """
        out = []
        params = {"status": status, "limit": limit}
        cursor = until
        while True:
            if cursor:
                params["until"] = cursor
            r = self._req("GET", "/v2/orders", params=params)
            r.raise_for_status()
            page = r.json() or []
            if not page:
                break
            out.extend(page)
            if len(page) < limit:
                break
            oldest = min((o.get("submitted_at") or "") for o in page)
            if not oldest or oldest == cursor:
                break
            cursor = oldest
        return out

    def get_order(self, order_id: str) -> dict:
        """One order by id — the filled_avg_price / filled_qty are the truth
        about what the broker actually paid."""
        r = self._req("GET", f"/v2/orders/{order_id}")
        r.raise_for_status()
        return r.json() or {}

    def get_session(self, date_str: str) -> Optional[dict]:
        """Regular-session hours for a date, in Eastern time.

        Returns {"open": "09:30", "close": "16:00"} for a trading day, or
        None when the date has no calendar row (holiday / market closed).
        Half days come back with an early "close" (e.g. "13:00").

        This is the authoritative source for session hours. Hardcoded clocks
        cannot know that Friday after Thanksgiving closes at 1pm ET.
        Raises on transport errors so callers can tell "closed" apart from
        "could not check".
        """
        r = self._req("GET", "/v2/calendar", params={"start": date_str, "end": date_str})
        r.raise_for_status()
        rows = r.json() or []
        if not rows:
            return None
        row = rows[0]
        return {"open": row.get("open"), "close": row.get("close")}

    def get_option_chain(self, symbol: str) -> dict:
        r = self._req("GET", f"/v2/options/{symbol}")
        r.raise_for_status()
        return r.json()

    def get_option_snapshot(self, option_symbol: str) -> dict:
        """Fetch latest quote + greeks + OI for a single option contract."""
        r = self._req("GET", f"/v2/options/snapshots?symbols={option_symbol}&feed=indicative")
        r.raise_for_status()
        data = r.json()
        # Alpaca returns {snapshots: {symbol: snapshot}} when querying by symbol
        if isinstance(data, dict) and "snapshots" in data:
            return data["snapshots"].get(option_symbol, {}) or {}
        return data if isinstance(data, dict) else {}

    def get_stock_bars(self, symbol: str, timeframe: str = "5Min", limit: int = 100,
                        start: Optional[str] = None, end: Optional[str] = None) -> list:
        """Fetch historical bars from Alpaca's market data host.

        Returns a list of bar dicts: [{c, h, l, o, t, v, n, vw}, ...]
        """
        params: dict = {"timeframe": timeframe, "limit": limit}
        if start:
            params["start"] = start
        if end:
            params["end"] = end
        r = self._req("GET", f"/v2/stocks/{symbol}/bars", base=self.data_base, params=params)
        r.raise_for_status()
        data = r.json()
        return data.get("bars", []) or []

    def get_stock_snapshot(self, symbol: str) -> dict:
        """Fetch latest snapshot (price + daily bar + minute bar) from data host."""
        r = self._req("GET", f"/v2/stocks/{symbol}/snapshot", base=self.data_base)
        r.raise_for_status()
        return r.json()

    def get_latest_trade(self, symbol: str) -> dict:
        """Get latest trade price from the trading host (works for paper)."""
        r = self._req("GET", f"/v2/stocks/{symbol}/trades/latest")
        r.raise_for_status()
        return r.json()

    def submit_order(self, order: Order) -> dict:
        r = self._req("POST", "/v2/orders", json=order.to_payload())
        body = r.json() if r.content else {}
        if r.status_code not in (200, 201):
            return {"error": True, "status": r.status_code, **body}
        return body

    def cancel_order(self, order_id: str) -> bool:
        r = self._req("DELETE", f"/v2/orders/{order_id}")
        return r.status_code == 204