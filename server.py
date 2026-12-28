"""
server.py — Dhan Co-pilot FastAPI backend

Everything comes from Dhan: portfolio and orders from the free Trading APIs,
quotes and candles from the paid Data API (see market_data.py).

Run:  python server.py
Dashboard: http://127.0.0.1:8000
"""
import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from config import settings
from dhan_client import dhan
from market_data import INTRADAY_INTERVALS, MarketDataError, market
from instruments import NIFTY50_INSTRUMENTS, load_instruments
from analysis import analyze, ohlcv_for_chart, to_weekly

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
    """Holdings + positions from Dhan, enriched with live prices."""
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

    if holdings:
        try:
            quotes = await market.get_quotes(
                [h["securityId"] for h in holdings if str(h.get("securityId", "")).isdigit()]
            )
        except MarketDataError as e:
            logger.warning(f"Holdings shown at average cost: {e}")
            quotes = {}
        for h in holdings:
            avg = float(h.get("avgCostPrice") or 0)
            qty = int(h.get("totalQty") or 0)
            lp  = quotes.get(str(h.get("securityId")), {}).get("ltp", avg)
            h["livePrice"]        = lp
            h["unrealisedPnl"]    = round((lp - avg) * qty, 2)
            h["unrealisedPnlPct"] = round((lp - avg) / avg * 100, 2) if avg else 0

    return {"holdings": holdings, "positions": positions, "funds": funds}


@app.get("/api/funds")
async def get_funds():
    try:
        return await dhan.get_funds()
    except Exception as e:
        raise HTTPException(502, f"Dhan API error: {e}")


# ── Quotes  (Dhan Data API) ───────────────────────────────────────────────────

@app.get("/api/nifty50")
async def get_nifty50():
    """Live watchlist prices, cached for MARKET_CACHE_TTL seconds."""
    try:
        result = await market.get_nifty50_snapshot()
    except MarketDataError as e:
        raise HTTPException(502, str(e))
    if not result:
        raise HTTPException(502, "Dhan returned no prices")
    return result


@app.get("/api/quote/{security_id}")
async def get_quote(security_id: str):
    """Live price of one stock, cached for MARKET_CACHE_TTL seconds."""
    if not security_id.isdigit():
        raise HTTPException(400, "security_id must be a number")
    try:
        quote = (await market.get_quotes([security_id])).get(security_id)
    except MarketDataError as e:
        raise HTTPException(502, str(e))
    if not quote:
        raise HTTPException(404, "Dhan has no price for this stock")
    return quote


# ── Stock analysis  (daily candles + pandas indicators) ───────────────────────

async def _security_id(security_id: str, symbol: str) -> str:
    return security_id if security_id.isdigit() else await market.resolve_id(symbol)


@app.get("/api/analyze/{security_id}")
async def analyze_stock(security_id: str, symbol: str = "", timeframe: str = "daily"):
    """
    Full technical analysis, e.g. /api/analyze/2885?symbol=RELIANCE
    timeframe ("daily" or "weekly") only changes the chart; indicators are always daily.
    """
    if not symbol:
        raise HTTPException(400, "symbol query param required, e.g. /api/analyze/2885?symbol=RELIANCE")
    if timeframe not in ("daily", "weekly"):
        raise HTTPException(400, "timeframe must be daily or weekly")

    try:
        candles = await market.get_daily_candles(await _security_id(security_id, symbol))
    except MarketDataError as e:
        raise HTTPException(502, str(e))

    if not candles.get("close"):
        raise HTTPException(404, f"Dhan has no candles for '{symbol}'")

    report = analyze(symbol, security_id, candles)
    if report is None:
        raise HTTPException(422, "Insufficient data (need ≥ 30 candles)")

    chart = ohlcv_for_chart(to_weekly(candles) if timeframe == "weekly" else candles, limit=180)
    return {"report": report, "chart": chart}


# ── Intraday chart  (latest trading day) ──────────────────────────────────────

@app.get("/api/intraday/{security_id}")
async def intraday_chart(security_id: str, symbol: str = "", interval: str = "5"):
    """Candles of the latest trading day, e.g. /api/intraday/2885?interval=5"""
    if interval not in INTRADAY_INTERVALS:
        raise HTTPException(400, f"interval must be one of {', '.join(INTRADAY_INTERVALS)}")
    try:
        candles = await market.get_intraday_candles(
            await _security_id(security_id, symbol), interval
        )
    except MarketDataError as e:
        raise HTTPException(502, str(e))
    if not candles["close"]:
        raise HTTPException(404, "Dhan has no intraday candles for this stock")
    return ohlcv_for_chart(candles, limit=400)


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
    if not order.securityId.isdigit():
        raise HTTPException(400, "Order not sent: this stock has no Dhan security ID.")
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
