"""
server.py — Dhan Co-pilot FastAPI backend

Serves the web dashboard + REST API.
Run:  python server.py
Dashboard: http://127.0.0.1:8000
"""
import asyncio
import logging
import os
from contextlib import asynccontextmanager
from datetime import date, timedelta
from pathlib import Path

import uvicorn
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from config import settings
from dhan_client import dhan
from instruments import (
    NIFTY50_INSTRUMENTS,
    get_instrument_info,
    get_nifty50_security_ids,
    load_instruments,
)
from analysis import analyze, ohlcv_for_chart

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("server")

# ── Lifespan (replaces deprecated on_event) ────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    settings.validate()
    logger.info("Loading instrument list (may download on first run)...")
    await asyncio.to_thread(load_instruments)
    logger.info(f"Ready — {len(NIFTY50_INSTRUMENTS)} Nifty 50 instruments loaded")
    yield  # server runs here

app = FastAPI(title="Dhan Co-pilot", version="1.0.0", lifespan=lifespan)


# ── Static files ───────────────────────────────────────────────────────────────

STATIC_DIR = Path(__file__).parent / "static"

@app.get("/", include_in_schema=False)
async def serve_dashboard():
    return FileResponse(STATIC_DIR / "index.html")

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# ── Portfolio ──────────────────────────────────────────────────────────────────

@app.get("/api/portfolio")
async def get_portfolio():
    """
    Returns holdings enriched with live prices and P&L.
    """
    # Fetch holdings and positions independently — catch auth/API errors gracefully
    try:
        holdings = await dhan.get_holdings()
    except Exception as e:
        status = getattr(getattr(e, 'response', None), 'status_code', None)
        if status == 401:
            raise HTTPException(401, "Dhan API: Unauthorized — check your DHAN_ACCESS_TOKEN in .env (tokens expire daily)")
        logger.warning(f"Could not fetch holdings: {e}")
        holdings = []

    try:
        positions = await dhan.get_positions()
    except Exception as e:
        logger.warning(f"Could not fetch positions: {e}")
        positions = []

    try:
        funds = await dhan.get_funds()
    except Exception as e:
        logger.warning(f"Could not fetch funds: {e}")
        funds = {}

    # Fetch live OHLC for all holding security IDs
    # Holdings from Dhan: fields are securityId, avgCostPrice, totalQty (no lastTradedPrice)
    if holdings:
        ids = [int(h["securityId"]) for h in holdings if h.get("securityId")]
        live_data = {}
        if ids:
            try:
                live = await dhan.get_ohlc({"NSE_EQ": ids})
                live_data = live.get("NSE_EQ", {})
            except Exception as e:
                logger.warning(f"Could not fetch live prices: {e}")

        for h in holdings:
            sid = str(h.get("securityId", ""))
            lv  = live_data.get(sid, {})
            # Use live last_price; fallback to avgCostPrice when market is closed
            h["livePrice"] = lv.get("last_price") or h.get("avgCostPrice") or 0
            h["liveOHLC"]  = lv.get("ohlc", {})
            avg = float(h.get("avgCostPrice") or 0)
            qty = int(h.get("totalQty") or 0)
            lp  = float(h["livePrice"] or avg)
            h["unrealisedPnl"]    = round((lp - avg) * qty, 2)
            h["unrealisedPnlPct"] = round((lp - avg) / avg * 100, 2) if avg else 0

    return {"holdings": holdings, "positions": positions, "funds": funds}


# ── Funds ──────────────────────────────────────────────────────────────────────

@app.get("/api/funds")
async def get_funds():
    try:
        return await dhan.get_funds()
    except Exception as e:
        raise HTTPException(502, f"Dhan API error: {e}")


# ── Nifty 50 live snapshot ─────────────────────────────────────────────────────

@app.get("/api/nifty50")
async def get_nifty50():
    """
    Returns live OHLC + basic signal for all Nifty 50 stocks.
    """
    if not NIFTY50_INSTRUMENTS:
        # Instruments may not have loaded yet — trigger on demand
        logger.info("Instruments not loaded, loading now...")
        await asyncio.to_thread(load_instruments)
        if not NIFTY50_INSTRUMENTS:
            raise HTTPException(503, "Instrument list failed to load. Check network access.")

    instruments_payload = get_nifty50_security_ids()
    try:
        live = await dhan.get_ohlc(instruments_payload)
    except Exception as e:
        raise HTTPException(502, f"Dhan API error: {e}")

    nse = live.get("NSE_EQ", {})
    result = []
    for inst in NIFTY50_INSTRUMENTS:
        sid = inst["security_id"]
        lv  = nse.get(sid, {})
        lp  = lv.get("last_price")
        ohlc = lv.get("ohlc", {})
        prev_close = ohlc.get("close")
        chg  = round(lp - prev_close, 2) if lp and prev_close else None
        chgp = round((lp - prev_close) / prev_close * 100, 2) if lp and prev_close else None
        result.append({
            "symbol":      inst["symbol"],
            "security_id": sid,
            "ltp":         lp,
            "open":        ohlc.get("open"),
            "high":        ohlc.get("high"),
            "low":         ohlc.get("low"),
            "prev_close":  prev_close,
            "change":      chg,
            "change_pct":  chgp,
        })

    return result


# ── Stock analysis ─────────────────────────────────────────────────────────────

@app.get("/api/analyze/{security_id}")
async def analyze_stock(security_id: str, symbol: str = ""):
    """
    Full technical analysis for a single stock.
    Returns indicators + signal + chart-ready OHLCV.
    """
    today = date.today()
    from_date = (today - timedelta(days=400)).strftime("%Y-%m-%d")   # ~16 months for 200 SMA
    to_date   = today.strftime("%Y-%m-%d")

    try:
        candles = await dhan.get_daily_candles(security_id, from_date, to_date)
    except Exception as e:
        raise HTTPException(502, f"Dhan API error: {e}")

    if not candles or "close" not in candles:
        raise HTTPException(404, "No candle data returned for this security")

    report = analyze(symbol or security_id, security_id, candles)
    if report is None:
        raise HTTPException(422, "Insufficient data for analysis (need ≥ 30 candles)")

    chart = ohlcv_for_chart(candles, limit=180)
    return {"report": report, "chart": chart}


# ── Intraday chart ─────────────────────────────────────────────────────────────

@app.get("/api/intraday/{security_id}")
async def intraday_chart(security_id: str, interval: str = "15"):
    """
    Intraday candles for today (or last trading day).
    interval: "1" | "5" | "15" | "25" | "60"
    """
    today = date.today()
    # Go back 5 days in case of weekend/holiday
    from_dt = (today - timedelta(days=5)).strftime("%Y-%m-%d 09:00:00")
    to_dt   = today.strftime("%Y-%m-%d 16:00:00")

    try:
        candles = await dhan.get_intraday_candles(security_id, from_dt, to_dt, interval)
    except Exception as e:
        raise HTTPException(502, f"Dhan API error: {e}")

    return ohlcv_for_chart(candles, limit=500)


# ── Orders ─────────────────────────────────────────────────────────────────────

@app.get("/api/orders")
async def get_orders():
    try:
        return await dhan.get_orders()
    except Exception as e:
        raise HTTPException(502, f"Dhan API error: {e}")


class OrderRequest(BaseModel):
    transactionType: str         # "BUY" | "SELL"
    tradingSymbol: str
    securityId: str
    exchangeSegment: str = "NSE_EQ"
    productType: str = "CNC"     # "CNC" (delivery) | "INTRADAY"
    orderType: str = "LIMIT"     # "LIMIT" | "MARKET"
    validity: str = "DAY"
    quantity: int
    price: float = 0.0
    triggerPrice: float = 0.0


@app.post("/api/orders")
async def place_order(order: OrderRequest):
    """
    Place a trade order.
    ⚠️  This endpoint should only be called AFTER the user has confirmed
    the trade in the confirmation modal in the dashboard.
    """
    payload = order.model_dump()
    payload["dhanClientId"] = settings.DHAN_CLIENT_ID
    try:
        result = await dhan.place_order(payload)
        return result
    except Exception as e:
        raise HTTPException(502, f"Order placement failed: {e}")


@app.delete("/api/orders/{order_id}")
async def cancel_order(order_id: str):
    try:
        return await dhan.cancel_order(order_id)
    except Exception as e:
        raise HTTPException(502, f"Cancel failed: {e}")


# ── WebSocket live feed ────────────────────────────────────────────────────────

class ConnectionManager:
    def __init__(self):
        self.active: list[WebSocket] = []

    async def connect(self, ws: WebSocket):
        await ws.accept()
        self.active.append(ws)

    def disconnect(self, ws: WebSocket):
        self.active.remove(ws)

    async def broadcast(self, data: dict):
        dead = []
        for ws in self.active:
            try:
                await ws.send_json(data)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.active.remove(ws)


manager = ConnectionManager()


@app.websocket("/ws/live")
async def live_feed(ws: WebSocket):
    """
    Pushes Nifty 50 LTP updates every 3 seconds to connected clients.
    The dashboard subscribes to this for the live watchlist strip.
    """
    await manager.connect(ws)
    try:
        while True:
            await asyncio.sleep(3)
            instruments_payload = get_nifty50_security_ids()
            if not instruments_payload:
                continue
            try:
                live = await dhan.get_ltp(instruments_payload)
                nse  = live.get("NSE_EQ", {})
                payload = {
                    sym["symbol"]: nse.get(sym["security_id"], {}).get("last_price")
                    for sym in NIFTY50_INSTRUMENTS
                }
                await ws.send_json({"type": "ltp", "data": payload})
            except Exception as e:
                logger.warning(f"Live feed error: {e}")
    except WebSocketDisconnect:
        manager.disconnect(ws)


# ── Entry point ────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    uvicorn.run(
        "server:app",
        host=settings.HOST,
        port=settings.PORT,
        reload=True,
        log_level="info",
    )