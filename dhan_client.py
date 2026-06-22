"""
dhan_client.py — Async wrapper for Dhan API v2
Docs: https://dhanhq.co/docs/v2/

All methods raise httpx.HTTPStatusError on API errors.
Callers should catch and handle accordingly.
"""
import asyncio
import time
from typing import Optional
import httpx
from config import settings

BASE_URL = "https://api.dhan.co/v2"


class DhanClient:
    """
    Thin async client for Dhan API v2.
    Instantiate once and reuse — it manages its own httpx.AsyncClient.
    """

    def __init__(self) -> None:
        self._headers = {
            "access-token": settings.DHAN_ACCESS_TOKEN,
            "client-id": settings.DHAN_CLIENT_ID,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        # In-process cache: {cache_key: (timestamp, data)}
        self._cache: dict[str, tuple[float, object]] = {}

    # ──────────────────────────────────────────────────────────────────────
    # Internal helpers
    # ──────────────────────────────────────────────────────────────────────

    async def _get(self, path: str, ttl: int = 0) -> dict | list:
        key = f"GET:{path}"
        if ttl and key in self._cache:
            ts, data = self._cache[key]
            if time.monotonic() - ts < ttl:
                return data
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.get(f"{BASE_URL}{path}", headers=self._headers)
            r.raise_for_status()
            data = r.json()
        if ttl:
            self._cache[key] = (time.monotonic(), data)
        return data

    async def _post(self, path: str, body: dict, ttl: int = 0) -> dict | list:
        import json
        key = f"POST:{path}:{json.dumps(body, sort_keys=True)}"
        if ttl and key in self._cache:
            ts, data = self._cache[key]
            if time.monotonic() - ts < ttl:
                return data
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.post(f"{BASE_URL}{path}", headers=self._headers, json=body)
            r.raise_for_status()
            data = r.json()
        if ttl:
            self._cache[key] = (time.monotonic(), data)
        return data

    # ──────────────────────────────────────────────────────────────────────
    # Portfolio
    # ──────────────────────────────────────────────────────────────────────

    async def get_holdings(self) -> list[dict]:
        """Long-term holdings (CNC positions)."""
        data = await self._get("/holdings", ttl=30)
        return data if isinstance(data, list) else []

    async def get_positions(self) -> list[dict]:
        """Intraday / short-term open positions."""
        data = await self._get("/positions", ttl=10)
        return data if isinstance(data, list) else []

    async def get_funds(self) -> dict:
        """Available margin and fund limits."""
        return await self._get("/fundlimit", ttl=30)

    # ──────────────────────────────────────────────────────────────────────
    # Market Quotes  (live snapshots, max 1000 instruments per call)
    # ──────────────────────────────────────────────────────────────────────

    async def get_ltp(self, instruments: dict[str, list[int]]) -> dict:
        """
        Get last traded price.
        instruments = {"NSE_EQ": [security_id, ...], ...}
        Returns {"NSE_EQ": {security_id: {"last_price": ...}}}
        """
        data = await self._post(
            "/marketfeed/ltp", instruments, ttl=settings.MARKET_CACHE_TTL
        )
        return data.get("data", {}) if isinstance(data, dict) else {}

    async def get_ohlc(self, instruments: dict[str, list[int]]) -> dict:
        """OHLC + LTP snapshot."""
        data = await self._post(
            "/marketfeed/ohlc", instruments, ttl=settings.MARKET_CACHE_TTL
        )
        return data.get("data", {}) if isinstance(data, dict) else {}

    async def get_quote(self, instruments: dict[str, list[int]]) -> dict:
        """Full market depth (5-level order book) + OHLC + volume + OI."""
        data = await self._post(
            "/marketfeed/quote", instruments, ttl=settings.MARKET_CACHE_TTL
        )
        return data.get("data", {}) if isinstance(data, dict) else {}

    # ──────────────────────────────────────────────────────────────────────
    # Historical Data
    # ──────────────────────────────────────────────────────────────────────

    async def get_daily_candles(
        self,
        security_id: str,
        from_date: str,
        to_date: str,
        exchange: str = "NSE_EQ",
    ) -> dict:
        """
        Daily OHLCV candles from inception.
        from_date / to_date: "YYYY-MM-DD"
        Returns: {open, high, low, close, volume, timestamp}
        """
        return await self._post(
            "/charts/historical",
            {
                "securityId": security_id,
                "exchangeSegment": exchange,
                "instrument": "EQUITY",
                "expiryCode": 0,
                "oi": False,
                "fromDate": from_date,
                "toDate": to_date,
            },
            ttl=settings.CANDLE_CACHE_TTL,
        )

    async def get_intraday_candles(
        self,
        security_id: str,
        from_dt: str,
        to_dt: str,
        interval: str = "5",
        exchange: str = "NSE_EQ",
    ) -> dict:
        """
        Intraday OHLCV candles (last 5 years).
        interval: "1" | "5" | "15" | "25" | "60"
        from_dt / to_dt: "YYYY-MM-DD HH:MM:SS"
        Max range per call: 90 days.
        """
        return await self._post(
            "/charts/intraday",
            {
                "securityId": security_id,
                "exchangeSegment": exchange,
                "instrument": "EQUITY",
                "interval": interval,
                "oi": False,
                "fromDate": from_dt,
                "toDate": to_dt,
            },
            ttl=settings.CANDLE_CACHE_TTL,
        )

    # ──────────────────────────────────────────────────────────────────────
    # Option Chain
    # ──────────────────────────────────────────────────────────────────────

    async def get_option_chain(
        self, under_security_id: str, expiry_date: str, exchange: str = "NSE_FNO"
    ) -> dict:
        """Full option chain with Greeks for a given expiry."""
        return await self._post(
            "/optionchain",
            {
                "UnderlyingSecurityId": under_security_id,
                "UnderlyingExchangeSegment": exchange,
                "ExpiryDate": expiry_date,
            },
            ttl=30,
        )

    # ──────────────────────────────────────────────────────────────────────
    # Orders
    # ──────────────────────────────────────────────────────────────────────

    async def get_orders(self) -> list[dict]:
        """Today's order list."""
        data = await self._get("/orders", ttl=5)
        return data if isinstance(data, list) else []

    async def get_order_by_id(self, order_id: str) -> dict:
        return await self._get(f"/orders/{order_id}")

    async def place_order(self, order: dict) -> dict:
        """
        Place an order. Always requires human confirmation before calling.

        order = {
            "dhanClientId": "<client_id>",        # from settings
            "transactionType": "BUY" | "SELL",
            "exchangeSegment": "NSE_EQ",
            "productType": "CNC" | "INTRADAY",
            "orderType": "LIMIT" | "MARKET" | "SL" | "SLM",
            "validity": "DAY",
            "tradingSymbol": "RELIANCE",
            "securityId": "2885",
            "quantity": 1,
            "price": 2800.0,          # required for LIMIT orders
            "triggerPrice": 0,        # required for SL/SLM orders
            "afterMarketOrder": False,
        }
        """
        order.setdefault("dhanClientId", settings.DHAN_CLIENT_ID)
        order.setdefault("afterMarketOrder", False)
        order.setdefault("triggerPrice", 0)
        return await self._post("/orders", order)

    async def modify_order(self, order_id: str, updates: dict) -> dict:
        """Modify a pending order."""
        return await self._post(f"/orders/{order_id}", updates)

    async def cancel_order(self, order_id: str) -> dict:
        """Cancel a pending order."""
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.delete(
                f"{BASE_URL}/orders/{order_id}", headers=self._headers
            )
            r.raise_for_status()
            return r.json()

    # ──────────────────────────────────────────────────────────────────────
    # Trade History
    # ──────────────────────────────────────────────────────────────────────

    async def get_trade_history(self, from_date: str, to_date: str, page: int = 0) -> list[dict]:
        """
        Ledger / trade history.
        from_date / to_date: "YYYY-MM-DD"
        """
        data = await self._get(
            f"/tradeHistory/{from_date}/{to_date}/{page}", ttl=60
        )
        return data if isinstance(data, list) else []


# Module-level singleton
dhan = DhanClient()
