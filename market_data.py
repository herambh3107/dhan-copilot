"""
market_data.py — Quotes and candles from Dhan's Data API (paid subscription)
Docs: https://docs.dhanhq.co/api/v2/data-apis

Used by both server.py and mcp_server.py:

    from market_data import market, MarketDataError

Dhan limits, enforced here:
  - quotes:  1 request/second, up to 1,000 instruments per request
  - candles: 5 requests/second

Every failure is raised as MarketDataError with a message fit to show the user.
"""
import asyncio
import logging
import time
from datetime import date, datetime, timedelta, timezone

import httpx

import instruments
from config import settings
from dhan_client import dhan

logger = logging.getLogger(__name__)

IST = timezone(timedelta(hours=5, minutes=30))
INTRADAY_INTERVALS = ("1", "5", "15", "25", "60")
INTRADAY_CACHE_TTL = 30
CANDLE_FIELDS = ("open", "high", "low", "close", "volume", "timestamp")

_NOT_SUBSCRIBED = (
    "Dhan's Data API is not active on this account. Subscribe at web.dhan.co "
    "under Profile → Get Trading & Data APIs, then generate a new access token."
)
_BAD_TOKEN = (
    "Dhan rejected the login. Access tokens last 24 hours: generate a new one, "
    "update DHAN_ACCESS_TOKEN in .env and restart."
)
_RATE_LIMITED = "Dhan's rate limit was reached. Try again in a few seconds."
_ERRORS = {
    "806": _NOT_SUBSCRIBED,
    "DH-902": _NOT_SUBSCRIBED,
    "807": _BAD_TOKEN,
    "808": _BAD_TOKEN,
    "809": _BAD_TOKEN,
    "810": _BAD_TOKEN,
    "DH-901": _BAD_TOKEN,
    "805": _RATE_LIMITED,
    "DH-904": _RATE_LIMITED,
    "RL001": _RATE_LIMITED,
}


class MarketDataError(Exception):
    """Market data could not be loaded. str(e) is safe to show the user."""


def today_ist() -> date:
    return datetime.now(IST).date()


class _RateLimiter:
    """Spaces out calls so that at most one starts every `interval` seconds."""

    def __init__(self, interval: float) -> None:
        self._interval = interval
        self._lock = asyncio.Lock()
        self._next = 0.0

    async def wait(self) -> None:
        async with self._lock:
            delay = self._next - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            self._next = time.monotonic() + self._interval


def _error_code(body) -> str:
    """Dhan reports errors as {"errorCode": "DH-901"} or {"data": {"806": "..."}}."""
    if not isinstance(body, dict):
        return ""
    if body.get("errorCode"):
        return str(body["errorCode"])
    data = body.get("data")
    if isinstance(data, dict):
        return next((str(k) for k in data if str(k) in _ERRORS), "")
    return ""


class MarketData:
    def __init__(self) -> None:
        self._quote_limit = _RateLimiter(1.05)
        self._candle_limit = _RateLimiter(0.21)
        self._quote_lock = asyncio.Lock()
        self._quotes: dict[str, tuple[float, dict]] = {}
        self._candles: dict[tuple, tuple[float, dict]] = {}

    # ── Transport ───────────────────────────────────────────────────────────

    async def _post(self, path: str, body: dict, limiter: _RateLimiter) -> dict:
        for attempt in (1, 2):
            await limiter.wait()
            try:
                return await dhan.post_data(path, body)
            except httpx.HTTPStatusError as e:
                status = e.response.status_code
                try:
                    code = _error_code(e.response.json())
                except ValueError:
                    code = ""
                message = _ERRORS.get(code)
                if message is None and status == 401:
                    message = _BAD_TOKEN
                if message is None and status == 429:
                    message = _RATE_LIMITED
                if message == _RATE_LIMITED and attempt == 1:
                    await asyncio.sleep(1)
                    continue
                raise MarketDataError(
                    message or f"Dhan market data error (HTTP {status} {code})".strip()
                ) from e
            except (httpx.HTTPError, ValueError) as e:
                raise MarketDataError(f"Could not reach Dhan's market data: {e}") from e

    # ── Instruments ─────────────────────────────────────────────────────────

    async def resolve_id(self, symbol: str) -> str:
        """NSE trading symbol -> Dhan security ID."""
        if not instruments.NIFTY50_INSTRUMENTS:
            await asyncio.to_thread(instruments.load_instruments)
        info = instruments.get_instrument_info(symbol)
        if not info:
            raise MarketDataError(f"'{symbol}' is not in Dhan's NSE equity list.")
        return info["security_id"]

    # ── Quotes ──────────────────────────────────────────────────────────────

    async def get_quotes(self, security_ids: list[str]) -> dict[str, dict]:
        """
        Live quotes keyed by security ID, in as few requests as possible.
        IDs that Dhan returns no price for are left out.
        """
        ids = list(dict.fromkeys(str(i) for i in security_ids))
        # One caller at a time, so parallel requests share a single fetch.
        async with self._quote_lock:
            now = time.monotonic()
            stale = [
                i for i in ids
                if i not in self._quotes
                or now - self._quotes[i][0] >= settings.MARKET_CACHE_TTL
            ]
            for start in range(0, len(stale), 1000):
                chunk = stale[start:start + 1000]
                body = await self._post(
                    "/marketfeed/quote",
                    {"NSE_EQ": [int(i) for i in chunk]},
                    self._quote_limit,
                )
                rows = (body.get("data") or {}).get("NSE_EQ") or {}
                fetched = time.monotonic()
                for i in chunk:
                    self._quotes.pop(i, None)
                    if rows.get(i, {}).get("last_price"):
                        self._quotes[i] = (fetched, self._parse_quote(rows[i]))
            return {i: self._quotes[i][1] for i in ids if i in self._quotes}

    @staticmethod
    def _parse_quote(row: dict) -> dict:
        ltp = float(row["last_price"])
        ohlc = row.get("ohlc") or {}
        # net_change is measured from the previous day's close.
        if row.get("net_change") is not None:
            prev_close = ltp - float(row["net_change"])
        else:
            prev_close = float(ohlc.get("close") or ltp)
        change = ltp - prev_close
        return {
            "ltp":             round(ltp, 2),
            "open":            ohlc.get("open"),
            "high":            ohlc.get("high"),
            "low":             ohlc.get("low"),
            "prev_close":      round(prev_close, 2),
            "change":          round(change, 2),
            "change_pct":      round(change / prev_close * 100, 2) if prev_close else 0,
            "volume":          int(row.get("volume") or 0),
            "last_trade_time": row.get("last_trade_time"),
        }

    async def get_nifty50_snapshot(self) -> list[dict]:
        """Watchlist stocks with live price, change and OHLC, from one request."""
        if not instruments.NIFTY50_INSTRUMENTS:
            await asyncio.to_thread(instruments.load_instruments)
        listed = list(instruments.NIFTY50_INSTRUMENTS)
        quotes = await self.get_quotes([i["security_id"] for i in listed])
        return [
            {"symbol": i["symbol"], "security_id": i["security_id"], **quotes[i["security_id"]]}
            for i in listed
            if i["security_id"] in quotes
        ]

    # ── Candles ─────────────────────────────────────────────────────────────

    async def _get_candles(self, path: str, body: dict, ttl: int) -> dict:
        key = (path, *sorted(body.items()))
        hit = self._candles.get(key)
        if hit and time.monotonic() - hit[0] < ttl:
            return hit[1]
        raw = await self._post(path, body, self._candle_limit)
        candles = {f: list(raw.get(f) or []) for f in CANDLE_FIELDS}
        self._candles[key] = (time.monotonic(), candles)
        return candles

    async def get_daily_candles(
        self, security_id: str, days: int = 400, quote: dict | None = None
    ) -> dict:
        """
        Daily candles for the last `days` calendar days, up to the latest trade.
        Returns {open, high, low, close, volume, timestamp}, timestamps in epoch seconds.
        Pass `quote` when it is already loaded, to save a request per stock in scans.
        """
        today = today_ist()
        candles = await self._get_candles(
            "/charts/historical",
            {
                "securityId": str(security_id),
                "exchangeSegment": "NSE_EQ",
                "instrument": "EQUITY",
                "expiryCode": 0,
                "oi": "false",
                "fromDate": (today - timedelta(days=days)).isoformat(),
                "toDate": (today + timedelta(days=1)).isoformat(),  # non-inclusive
            },
            settings.CANDLE_CACHE_TTL,
        )
        if not candles["close"]:
            return candles
        if quote is None:
            try:
                quote = (await self.get_quotes([security_id])).get(str(security_id))
            except MarketDataError as e:
                logger.warning(f"Daily candles for {security_id} without today's price: {e}")
        return self._with_latest_session(candles, quote)

    @staticmethod
    def _with_latest_session(candles: dict, quote: dict | None) -> dict:
        """Add or refresh the candle of the session that the quote belongs to."""
        try:
            traded = datetime.strptime(quote["last_trade_time"], "%d/%m/%Y %H:%M:%S")
            bar = {
                "open":      float(quote["open"]),
                "high":      float(quote["high"]),
                "low":       float(quote["low"]),
                "close":     quote["ltp"],
                "volume":    quote["volume"],
                "timestamp": int(datetime(traded.year, traded.month, traded.day, tzinfo=IST).timestamp()),
            }
        except (TypeError, ValueError, KeyError):
            return candles
        if not (bar["open"] and bar["high"] and bar["low"]):
            return candles
        last = datetime.fromtimestamp(candles["timestamp"][-1], IST).date()
        if traded.date() < last:
            return candles
        keep = -1 if traded.date() == last else None
        return {f: candles[f][:keep] + [bar[f]] for f in CANDLE_FIELDS}

    async def get_intraday_candles(self, security_id: str, interval: str = "5") -> dict:
        """Candles of the most recent trading day, `interval` minutes each."""
        if interval not in INTRADAY_INTERVALS:
            raise ValueError(f"interval must be one of {', '.join(INTRADAY_INTERVALS)}")
        today = today_ist()
        candles = await self._get_candles(
            "/charts/intraday",
            {
                "securityId": str(security_id),
                "exchangeSegment": "NSE_EQ",
                "instrument": "EQUITY",
                "interval": interval,
                "oi": "false",
                # Far enough back to clear a long weekend.
                "fromDate": (today - timedelta(days=7)).isoformat(),
                "toDate": (today + timedelta(days=1)).isoformat(),
            },
            INTRADAY_CACHE_TTL,
        )
        if not candles["timestamp"]:
            return candles
        days = [datetime.fromtimestamp(t, IST).date() for t in candles["timestamp"]]
        first = days.index(days[-1])
        return {f: candles[f][first:] for f in CANDLE_FIELDS}


# Module-level singleton
market = MarketData()
