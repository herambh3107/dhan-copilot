"""
mcp_server.py — Dhan Co-pilot MCP server for Claude in Cowork

Exposes your portfolio and market analysis as Claude-callable tools so you
can ask questions like:
  "What's my current P&L?"
  "Analyse RELIANCE and tell me if it's a good entry"
  "Which Nifty 50 stocks are oversold right now?"
  "Prepare a buy order for 5 shares of TCS at ₹3800"

Run this as a separate process and register it in Cowork:
  python mcp_server.py

Then in Cowork Settings → Plugins → Add MCP:
  Command: python
  Args: /path/to/dhan-copilot/mcp_server.py
"""
import asyncio
import json
import sys
import os
from datetime import date, timedelta

# Make sure local modules are importable
sys.path.insert(0, os.path.dirname(__file__))

from fastmcp import FastMCP
from config import settings
from dhan_client import dhan
from instruments import (
    NIFTY50_INSTRUMENTS,
    get_instrument_info,
    get_nifty50_security_ids,
    load_instruments,
)
from analysis import analyze

# ── Initialise ─────────────────────────────────────────────────────────────────

mcp = FastMCP(
    name="dhan-copilot",
    instructions="""
You are a trading co-pilot connected to the user's live Dhan account.
You have access to their real portfolio, live market prices, and technical
analysis for any NSE stock.

IMPORTANT RULES — you must follow these without exception:
1. NEVER place or modify orders autonomously. The prepare_trade tool only
   stages a trade for human review. Always tell the user to confirm it in
   their dashboard before it executes.
2. All analysis is informational. Explicitly state: "This is not financial
   advice — always apply your own judgment before trading."
3. Never reveal the user's access token or client ID.
4. When suggesting a trade, always include the stop-loss and risk:reward.
""",
)


# ── Startup: load instruments ──────────────────────────────────────────────────

@mcp.tool()
async def load_market_data() -> str:
    """
    Download and cache Dhan's instrument master (run once at startup or
    when you want a fresh list).
    """
    await asyncio.to_thread(load_instruments)
    return f"Loaded {len(NIFTY50_INSTRUMENTS)} Nifty 50 instruments."


# ── Portfolio tools ────────────────────────────────────────────────────────────

@mcp.tool()
async def get_portfolio() -> str:
    """
    Get the user's current holdings and open positions with live P&L.
    Use this to understand what the user owns before making suggestions.
    """
    settings.validate()
    holdings  = await dhan.get_holdings()
    positions = await dhan.get_positions()
    funds     = await dhan.get_funds()

    # Enrich holdings with live price
    if holdings:
        ids  = [int(h["securityId"]) for h in holdings if h.get("securityId")]
        live = await dhan.get_ohlc({"NSE_EQ": ids}) if ids else {}
        nse  = live.get("NSE_EQ", {})
        for h in holdings:
            sid = str(h.get("securityId", ""))
            lv  = nse.get(sid, {})
            h["livePrice"] = lv.get("last_price") or h.get("lastTradedPrice")
            avg = h.get("avgCostPrice") or h.get("averageBuyPrice") or 0
            qty = h.get("totalQty") or h.get("quantity") or 0
            lp  = h["livePrice"] or avg
            h["unrealisedPnl"]    = round((lp - avg) * qty, 2)
            h["unrealisedPnlPct"] = round((lp - avg) / avg * 100, 2) if avg else 0

    total_invested = sum(
        (h.get("avgCostPrice", 0) or 0) * (h.get("totalQty", 0) or 0)
        for h in holdings
    )
    total_current = sum(
        (h.get("livePrice", 0) or 0) * (h.get("totalQty", 0) or 0)
        for h in holdings
    )
    total_pnl = round(total_current - total_invested, 2)
    total_pnl_pct = round(total_pnl / total_invested * 100, 2) if total_invested else 0

    return json.dumps({
        "summary": {
            "total_invested":   round(total_invested, 2),
            "total_current":    round(total_current, 2),
            "total_pnl":        total_pnl,
            "total_pnl_pct":    total_pnl_pct,
            "available_margin": funds,
        },
        "holdings":  holdings,
        "positions": positions,
    }, indent=2)


@mcp.tool()
async def get_order_history(days: int = 30) -> str:
    """
    Fetch recent trade history.
    days: how many days back to look (default 30, max 90)
    """
    settings.validate()
    days = min(days, 90)
    today     = date.today()
    from_date = (today - timedelta(days=days)).strftime("%Y-%m-%d")
    to_date   = today.strftime("%Y-%m-%d")
    history   = await dhan.get_trade_history(from_date, to_date)
    return json.dumps(history, indent=2)


# ── Market analysis tools ──────────────────────────────────────────────────────

@mcp.tool()
async def analyze_stock(symbol: str) -> str:
    """
    Full technical analysis for any NSE-listed stock.
    Returns: price, SMA/EMA, RSI, MACD, Bollinger Bands, ATR, volume,
             52-week range, and a BUY/SELL/HOLD/WATCH signal with reasons.

    symbol: NSE trading symbol, e.g. "RELIANCE", "TCS", "HDFCBANK"

    Always tell the user this is for informational purposes only and that
    they should confirm any trade in their dashboard.
    """
    settings.validate()
    info = get_instrument_info(symbol.upper())
    if not info:
        return (
            f"Could not find '{symbol}' in the instrument list. "
            "Try refreshing with load_market_data() or check the symbol spelling."
        )

    security_id = info["security_id"]
    today       = date.today()
    from_date   = (today - timedelta(days=400)).strftime("%Y-%m-%d")
    to_date     = today.strftime("%Y-%m-%d")

    candles = await dhan.get_daily_candles(security_id, from_date, to_date)
    if not candles or "close" not in candles:
        return f"No historical data available for {symbol}."

    report = analyze(symbol.upper(), security_id, candles)
    if report is None:
        return f"Insufficient data to analyse {symbol} (need ≥ 30 daily candles)."

    return json.dumps(report, indent=2)


@mcp.tool()
async def get_nifty50_snapshot() -> str:
    """
    Live OHLC snapshot for all 50 Nifty 50 stocks with day change %.
    Useful for a quick market overview or to find movers/laggards.
    """
    settings.validate()
    if not NIFTY50_INSTRUMENTS:
        await asyncio.to_thread(load_instruments)

    live = await dhan.get_ohlc(get_nifty50_security_ids())
    nse  = live.get("NSE_EQ", {})

    result = []
    for inst in NIFTY50_INSTRUMENTS:
        sid  = inst["security_id"]
        lv   = nse.get(sid, {})
        lp   = lv.get("last_price")
        ohlc = lv.get("ohlc", {})
        pc   = ohlc.get("close")
        chgp = round((lp - pc) / pc * 100, 2) if lp and pc else None
        result.append({
            "symbol":     inst["symbol"],
            "ltp":        lp,
            "change_pct": chgp,
            "open":       ohlc.get("open"),
            "high":       ohlc.get("high"),
            "low":        ohlc.get("low"),
        })

    result.sort(key=lambda x: x["change_pct"] or 0, reverse=True)
    return json.dumps(result, indent=2)


@mcp.tool()
async def scan_nifty50(filter: str = "oversold") -> str:
    """
    Scan all Nifty 50 stocks for a specific condition.

    filter options:
      "oversold"   — RSI < 35 (potential buy candidates)
      "overbought" — RSI > 65 (potential sell/avoid)
      "uptrend"    — price above 200 SMA
      "downtrend"  — price below 200 SMA
      "volume_surge" — volume > 1.5× 20-day average
      "near_52w_low"  — within 10% of 52-week low
      "near_52w_high" — within 5% of 52-week high

    This may take 30–60 seconds as it fetches analysis for each stock.
    """
    settings.validate()
    if not NIFTY50_INSTRUMENTS:
        await asyncio.to_thread(load_instruments)

    today     = date.today()
    from_date = (today - timedelta(days=400)).strftime("%Y-%m-%d")
    to_date   = today.strftime("%Y-%m-%d")

    matches = []

    async def check_one(inst: dict):
        try:
            candles = await dhan.get_daily_candles(inst["security_id"], from_date, to_date)
            report  = analyze(inst["symbol"], inst["security_id"], candles)
            if report is None:
                return
            ind = report["indicators"]
            sig = report["signal"]

            matched = False
            if filter == "oversold"     and (ind.get("rsi14") or 100) < 35:
                matched = True
            elif filter == "overbought" and (ind.get("rsi14") or 0) > 65:
                matched = True
            elif filter == "uptrend"    and ind.get("sma200") and ind["close"] > ind["sma200"]:
                matched = True
            elif filter == "downtrend"  and ind.get("sma200") and ind["close"] < ind["sma200"]:
                matched = True
            elif filter == "volume_surge" and (ind.get("vol_ratio") or 0) > 1.5:
                matched = True
            elif filter == "near_52w_low" and ind.get("pct_from_52l") is not None and ind["pct_from_52l"] < 10:
                matched = True
            elif filter == "near_52w_high" and ind.get("pct_from_52h") is not None and abs(ind["pct_from_52h"]) < 5:
                matched = True

            if matched:
                matches.append({
                    "symbol":    inst["symbol"],
                    "summary":   report["summary"],
                    "signal":    sig["action"],
                    "strength":  sig["strength"],
                    "rsi":       ind.get("rsi14"),
                    "vol_ratio": ind.get("vol_ratio"),
                })
        except Exception:
            pass  # Skip stocks where data is unavailable

    # Run concurrently but throttle to avoid rate limits
    sem = asyncio.Semaphore(5)

    async def throttled(inst):
        async with sem:
            await check_one(inst)
            await asyncio.sleep(0.3)  # ~3 calls/sec across 5 workers

    await asyncio.gather(*[throttled(i) for i in NIFTY50_INSTRUMENTS])

    return json.dumps({
        "filter": filter,
        "count":  len(matches),
        "stocks": matches,
    }, indent=2)


# ── Trade staging (human-in-the-loop) ─────────────────────────────────────────

@mcp.tool()
async def prepare_trade(
    symbol: str,
    action: str,
    quantity: int,
    price: float,
    product_type: str = "CNC",
    order_type: str = "LIMIT",
    stop_loss: float = 0.0,
) -> str:
    """
    Stage a potential trade for human review. Does NOT place the order.

    Returns a trade ticket the user must CONFIRM in their dashboard
    before anything executes on their Dhan account.

    Parameters:
      symbol:       NSE symbol, e.g. "RELIANCE"
      action:       "BUY" or "SELL"
      quantity:     number of shares
      price:        limit price (set 0 for MARKET order)
      product_type: "CNC" (delivery) or "INTRADAY"
      order_type:   "LIMIT" or "MARKET"
      stop_loss:    suggested stop-loss price (for your reference only — place
                    a separate SL order after the main order fills)

    ⚠️  After returning this ticket, ALWAYS tell the user:
    "Please review this trade in your dashboard and click Confirm only if
    you are satisfied. This is a suggestion — the decision is entirely yours."
    """
    info = get_instrument_info(symbol.upper())
    if not info:
        return f"Symbol '{symbol}' not found. Check spelling or refresh instruments."

    trade_value = round(price * quantity, 2) if price else "MARKET"
    risk        = round(abs(price - stop_loss) * quantity, 2) if stop_loss and price else "not set"

    ticket = {
        "status":       "PENDING_CONFIRMATION",
        "symbol":       symbol.upper(),
        "security_id":  info["security_id"],
        "exchange":     info["exchange"],
        "action":       action.upper(),
        "quantity":     quantity,
        "order_type":   order_type.upper(),
        "price":        price,
        "product_type": product_type.upper(),
        "trade_value":  trade_value,
        "stop_loss":    stop_loss or "not set",
        "risk_if_sl_hit": risk,
        "disclaimer":   (
            "⚠️ This is a staged trade ticket. NO ORDER HAS BEEN PLACED. "
            "Confirm in your dashboard to execute, or discard if unsure. "
            "This is not financial advice."
        ),
    }

    return json.dumps(ticket, indent=2)


# ── Entry point ────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    mcp.run(transport="stdio")
