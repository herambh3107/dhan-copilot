"""
server.py — Dhan Co-pilot FastAPI backend

Dhan  → portfolio, orders (requires your credentials)
NSE   → all market data / historical candles (free, no subscription)

Run:  python server.py
Dashboard: http://127.0.0.1:8000
"""
import asyncio
import logging
import time
from contextlib import asynccontextmanager
from datetime import date, timedelta
from pathlib import Path

import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from config import settings
from dhan_client import dhan
# Market data / historical candles come from Yahoo Finance (free, no subscription).
from yf_client import yf as nse
from instruments import NIFTY50_INSTRUMENTS, load_instruments
from analysis import analyze, ohlcv_for_chart

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("server")


# ── Lifespan ───────────────────────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    settings.validate()
    logger.info("Loading instrument list...")
    await asyncio.to_thread(load_instruments)
    logger.info(f"Ready — {len(NIFTY50_INSTRUMENTS)} Nifty 50 instruments loaded")
    yield


app = FastAPI(title="Dhan Co-pilot", version="1.0.0", lifespan=lifespan)

STATIC_DIR = Path(__file__).parent / "static"

@app.get("/", include_in_schema=False)
async def serve_dashboard():
    return FileResponse(STATIC_DIR / "index.html")

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# ── Portfolio  (Dhan) ──────────────────────────────────────────────────────────

@app.get("/api/portfolio")
async def get_portfolio():
    """Holdings + positions from Dhan, enriched with live prices from NSE."""
    try:
        holdings = await dhan.get_holdings()
    except Exception as e:
        status = getattr(getattr(e, "response", None), "status_code", None)
        if status == 401:
            raise HTTPException(401, "Dhan API: Unauthorized — check DHAN_ACCESS_TOKEN in .env")
        logger.warning(f"Holdings error: {e}")
        holdings = []

    try:
        positions = await dhan.get_positions()
    except Exception as e:
        logger.warning(f"Positions error: {e}")
        positions = []

    try:
        funds = await dhan.get_funds()
    except Exception as e:
        logger.warning(f"Funds error: {e}")
        funds = {}

    # Enrich holdings: fetch live price from NSE for each symbol
    if holdings:
        today     = date.today()
        from_date = (today - timedelta(days=7)).strftime("%Y-%m-%d")
        to_date   = today.strftime("%Y-%m-%d")
        sem = asyncio.Semaphore(6)

        async def enrich(h):
            async with sem:
                sym = h.get("tradingSymbol", "")
                avg = float(h.get("avgCostPrice") or 0)
                qty = int(h.get("totalQty") or 0)
                lp  = avg  # fallback
                if sym:
                    try:
                        candles = await nse.get_historical_ohlcv(sym, from_date, to_date)
                        closes  = candles.get("close", [])
                        if closes:
                            lp = float(closes[-1])
                    except Exception as ex:
                        logger.warning(f"NSE price for {sym}: {ex}")
                h["livePrice"]        = lp
                h["unrealisedPnl"]    = round((lp - avg) * qty, 2)
                h["unrealisedPnlPct"] = round((lp - avg) / avg * 100, 2) if avg else 0

        await asyncio.gather(*[enrich(h) for h in holdings])

    return {"holdings": holdings, "positions": positions, "funds": funds}


@app.get("/api/funds")
async def get_funds():
    try:
        return await dhan.get_funds()
    except Exception as e:
        raise HTTPException(502, f"Dhan API error: {e}")


# ── Nifty 50 snapshot  (NSE — single call, free) ──────────────────────────────

_nifty50_cache: dict = {"ts": 0.0, "data": []}
NIFTY50_CACHE_TTL = 300  # 5 min


@app.get("/api/nifty50")
async def get_nifty50():
    """
    Live Nifty 50 snapshot from NSE. One API call, free, no subscription.
    Cached 5 minutes server-side.
    """
    global _nifty50_cache
    if time.monotonic() - _nifty50_cache["ts"] < NIFTY50_CACHE_TTL and _nifty50_cache["data"]:
        return _nifty50_cache["data"]

    try:
        result = await nse.get_nifty50_snapshot()
    except Exception as e:
        raise HTTPException(502, f"NSE API error: {e}")

    if not result:
        raise HTTPException(502, "NSE returned empty data")

    _nifty50_cache["data"] = result
    _nifty50_cache["ts"]   = time.monotonic()
    return result


# ── Stock analysis  (NSE historical + pandas indicators) ──────────────────────

@app.get("/api/analyze/{security_id}")
async def analyze_stock(security_id: str, symbol: str = ""):
    """
    Full technical analysis.
    Pass ?symbol=RELIANCE — security_id kept for dashboard compatibility.
    """
    if not symbol:
        raise HTTPException(400, "symbol query param required, e.g. /api/analyze/123?symbol=RELIANCE")

    today     = date.today()
    from_date = (today - timedelta(days=400)).strftime("%Y-%m-%d")
    to_date   = today.strftime("%Y-%m-%d")

    try:
        candles = await nse.get_historical_ohlcv(symbol, from_date, to_date)
    except Exception as e:
        raise HTTPException(502, f"NSE API error: {e}")

    if not candles.get("close"):
        raise HTTPException(404, f"No data from NSE for symbol '{symbol}'")

    report = analyze(symbol, security_id, candles)
    if report is None:
        raise HTTPException(422, "Insufficient data (need ≥ 30 candles)")

    chart = ohlcv_for_chart(candles, limit=180)
    return {"report": report, "chart": chart}


# ── Intraday chart  (NSE last trading day) ────────────────────────────────────

@app.get("/api/intraday/{security_id}")
async def intraday_chart(security_id: str, symbol: str = "", interval: str = "15"):
    """Intraday candles via NSE. Pass ?symbol=RELIANCE"""
    if not symbol:
        raise HTTPException(400, "symbol query param required")

    today     = date.today()
    from_date = (today - timedelta(days=5)).strftime("%Y-%m-%d")
    to_date   = today.strftime("%Y-%m-%d")

    try:
        # NSE historical/cm/equity gives daily candles; for intraday we use the
        # daily endpoint limited to last 5 days and return the most recent candles
        candles = await nse.get_historical_ohlcv(symbol, from_date, to_date)
    except Exception as e:
        raise HTTPException(502, f"NSE API error: {e}")

    return ohlcv_for_chart(candles, limit=10)


# ── Orders  (Dhan) ────────────────────────────────────────────────────────────

@app.get("/api/orders")
async def get_orders():
    try:
        return await dhan.get_orders()
    except Exception as e:
        raise HTTPException(502, f"Dhan API error: {e}")


class OrderRequest(BaseModel):
    transactionType: str
    tradingSymbol: str
    securityId: str
    exchangeSegment: str = "NSE_EQ"
    productType: str = "CNC"
    orderType: str = "LIMIT"
    validity: str = "DAY"
    quantity: int
    price: float = 0.0
    triggerPrice: float = 0.0


@app.post("/api/orders")
async def place_order(order: OrderRequest):
    """⚠️  Only called after user confirms in the dashboard modal."""
    payload = order.model_dump()
    payload["dhanClientId"] = settings.DHAN_CLIENT_ID
    try:
        return await dhan.place_order(payload)
    except Exception as e:
        raise HTTPException(502, f"Order placement failed: {e}")


@app.delete("/api/orders/{order_id}")
async def cancel_order(order_id: str):
    try:
        return await dhan.cancel_order(order_id)
    except Exception as e:
        raise HTTPException(502, f"Cancel failed: {e}")


# ── Entry point ────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    uvicorn.run(
        "server:app",
        host=settings.HOST,
        port=settings.PORT,
        reload=True,
        log_level="info",
    )
