"""
dhan_client.py — Async wrapper for Dhan API v2 
Docs: https://docs.dhanhq.co/api/v2

Wraps the free Trading APIs: holdings, positions, funds, orders, and trade history.
Quotes and candles use Dhan's paid Data API and go through market_data.py, which
adds rate limits, caching and readable errors on top of post_data().

All methods raise httpx.HTTPStatusError on API errors.
Callers should catch and handle accordingly.
"""
import time
import httpx
from config import settings

BASE_URL = "https://api.dhan.co/v2"


class DhanClient:
    """
    Thin async client for Dhan's APIs.
    Instantiate once and reuse — it manages its own httpx.AsyncClient per call.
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

    async def _post(self, path: str, body: dict) -> dict | list:
        # Dhan requires dhanClientId in every POST body (per official SDK behaviour)
        payload = {**body, "dhanClientId": settings.DHAN_CLIENT_ID}
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.post(f"{BASE_URL}{path}", headers=self._headers, json=payload)
            r.raise_for_status()
            return r.json()

    async def post_data(self, path: str, body: dict) -> dict:
        """POST to a read-only Data API endpoint. Use market_data.py instead of calling this."""
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.post(f"{BASE_URL}{path}", headers=self._headers, json=body)
            r.raise_for_status()
            return r.json()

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
    # Orders
    # ──────────────────────────────────────────────────────────────────────

    async def get_orders(self) -> list[dict]:
        """Today's order list."""
        data = await self._get("/orders", ttl=5)
        return data if isinstance(data, list) else []

    async def place_order(self, order: dict) -> dict:
        """Place an order. Always requires human confirmation before calling."""
        order.setdefault("dhanClientId", settings.DHAN_CLIENT_ID)
        order.setdefault("afterMarketOrder", False)
        order.setdefault("triggerPrice", 0)
        return await self._post("/orders", order)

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
        """Ledger / trade history. from_date / to_date: 'YYYY-MM-DD'."""
        data = await self._get(f"/tradeHistory/{from_date}/{to_date}/{page}", ttl=60)
        return data if isinstance(data, list) else []


# Module-level singleton
dhan = DhanClient()
