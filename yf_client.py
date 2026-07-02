"""
yf_client.py — Yahoo Finance market-data client (free, no subscription, no auth)

Drop-in replacement for the Dhan Data API. Used by both server.py and
mcp_server.py:

    from yf_client import yf as nse

Yahoo serves NSE equities under the ".NS" suffix (e.g. RELIANCE.NS, M&M.NS).
Data is ~15 min delayed — fine for technical analysis and a dashboard, but it
is NOT a true real-time tick feed. If you later need real-time ticks you'll
need a paid Dhan / broker market-data subscription.

yfinance is synchronous, so every call is offloaded to a thread with
asyncio.to_thread to keep the FastAPI event loop responsive.
"""
import asyncio
import logging
from datetime import datetime, timedelta

import yfinance as yfin

from instruments import NIFTY50_SYMBOLS

logger = logging.getLogger(__name__)


def _to_yahoo(symbol: str) -> str:
    """NSE trading symbol -> Yahoo ticker."""
    return f"{symbol.upper().strip()}.NS"


class YahooClient:
    # ── Historical daily candles ────────────────────────────────────────────
    async def get_historical_ohlcv(
        self, symbol: str, from_date: str, to_date: str
    ) -> dict:
        """
        Daily OHLCV candles for an NSE equity symbol.
        from_date / to_date: "YYYY-MM-DD"
        Returns Dhan-compatible format: {open, high, low, close, volume, timestamp}
        """
        return await asyncio.to_thread(
            self._historical_sync, symbol, from_date, to_date
        )

    def _historical_sync(self, symbol: str, from_date: str, to_date: str) -> dict:
        # yfinance `end` is exclusive — add a day so to_date is included.
        end = (datetime.strptime(to_date, "%Y-%m-%d") + timedelta(days=1)).strftime(
            "%Y-%m-%d"
        )
        df = yfin.Ticker(_to_yahoo(symbol)).history(
            start=from_date, end=end, interval="1d", auto_adjust=False
        )
        return self._df_to_ohlcv(df)

    @staticmethod
    def _df_to_ohlcv(df) -> dict:
        if df is None or df.empty:
            return {"open": [], "high": [], "low": [], "close": [], "volume": [], "timestamp": []}
        df = df.dropna(subset=["Close"])
        return {
            "open":      [float(x) for x in df["Open"]],
            "high":      [float(x) for x in df["High"]],
            "low":       [float(x) for x in df["Low"]],
            "close":     [float(x) for x in df["Close"]],
            "volume":    [int(x)   for x in df["Volume"]],
            "timestamp": [d.strftime("%Y-%m-%d") for d in df.index],
        }

    # ── Nifty 50 snapshot ───────────────────────────────────────────────────
    async def get_nifty50_snapshot(self) -> list[dict]:
        """All Nifty 50 stocks with last price, change %, OHLC, volume, 52w range.
        One batched download for every symbol."""
        return await asyncio.to_thread(self._snapshot_sync)

    def _snapshot_sync(self) -> list[dict]:
        tickers = {s: _to_yahoo(s) for s in NIFTY50_SYMBOLS}
        # One batched request; 1y window gives us the 52-week high/low too.
        df = yfin.download(
            list(tickers.values()),
            period="1y",
            interval="1d",
            group_by="ticker",
            auto_adjust=False,
            progress=False,
            threads=True,
        )

        result: list[dict] = []
        for sym, yh in tickers.items():
            try:
                sub = df[yh].dropna(subset=["Close"])
                if sub.empty:
                    continue
                last = sub.iloc[-1]
                prev_close = float(sub.iloc[-2]["Close"]) if len(sub) >= 2 else float(last["Close"])
                ltp = float(last["Close"])
                result.append({
                    "symbol":     sym,
                    "ltp":        round(ltp, 2),
                    "open":       round(float(last["Open"]), 2),
                    "high":       round(float(last["High"]), 2),
                    "low":        round(float(last["Low"]), 2),
                    "prev_close": round(prev_close, 2),
                    "change":     round(ltp - prev_close, 2),
                    "change_pct": round((ltp - prev_close) / prev_close * 100, 2) if prev_close else 0,
                    "volume":     int(last["Volume"]),
                    "year_high":  round(float(sub["High"].max()), 2),
                    "year_low":   round(float(sub["Low"].min()), 2),
                })
            except Exception as e:
                logger.warning(f"Snapshot skip {sym}: {e}")
        return result

    # ── Single quote ────────────────────────────────────────────────────────
    async def get_quote(self, symbol: str) -> dict:
        """Latest quote for a single stock (Yahoo fast_info)."""
        return await asyncio.to_thread(self._quote_sync, symbol)

    def _quote_sync(self, symbol: str) -> dict:
        fi = yfin.Ticker(_to_yahoo(symbol)).fast_info
        return {
            "symbol":     symbol.upper(),
            "ltp":        fi.get("last_price"),
            "open":       fi.get("open"),
            "high":       fi.get("day_high"),
            "low":        fi.get("day_low"),
            "prev_close": fi.get("previous_close"),
            "year_high":  fi.get("year_high"),
            "year_low":   fi.get("year_low"),
            "volume":     fi.get("last_volume"),
        }


# Module-level singleton. Aliased `yf` for a clean `from yf_client import yf as nse`.
yf_client = YahooClient()
yf = yf_client
