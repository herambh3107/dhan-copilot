# Dhan Co-pilot — Setup Guide

## What you're setting up

```
┌─────────────────────────────────────────────────────────┐
│  Browser (http://localhost:8000)                        │
│  ┌──────────┐ ┌───────────────┐ ┌───────────────────┐  │
│  │Holdings  │ │ Candlestick   │ │ AI Signals        │  │
│  │& P&L     │ │ Chart         │ │ (BUY/SELL/HOLD)   │  │
│  │          │ │               │ │ + Trade Confirm   │  │
│  └──────────┘ └───────────────┘ └───────────────────┘  │
│  [──── Nifty 50 live watchlist strip ────]             │
└─────────────────────────────────────────────────────────┘
         │                          │
    FastAPI server             MCP server
    (server.py)             (mcp_server.py)
         │                          │
         └──────── Dhan API ────────┘
                   + Instrument CSV
```

---v

## Step 1 — Enable Dhan API access

1. Log in to [dhanhq.co](https://dhanhq.co)
2. Go to **My Profile → API Management**
3. Click **Generate Access Token**
4. Copy your **Client ID** and **Access Token**

5. Subscribe to the **Data API** at [web.dhan.co](https://web.dhan.co) under
   **Profile → Get Trading & Data APIs → Data APIs**. Quotes and charts need it.
   Generate the access token after you subscribe.

> The access token expires every 24 hours — regenerate and update `.env` each day.

---

## Step 2 — Install Python dependencies

You need Python 3.11+.

```bash
cd dhan-copilot
pip install -r requirements.txt
```

---

## Step 3 — Configure credentials

```bash
cp .env.example .env
```

Open `.env` and fill in:

```
DHAN_CLIENT_ID=1000XXXXXX
DHAN_ACCESS_TOKEN=eyJhbGciOi...
```

---

## Step 4 — Start the dashboard

```bash
python server.py
```

Then open **http://127.0.0.1:8000** in your browser.

On first launch it downloads Dhan's instrument master CSV (~8 MB) and caches it.
This takes ~10 seconds; subsequent starts use the cache.

---

## Step 5 — Connect MCP to Cowork (optional but powerful)

This lets you ask Claude questions like:
- *"Analyse HDFC Bank and tell me if I should add more"*
- *"Which Nifty 50 stocks are oversold right now?"*
- *"What's my total P&L today?"*

### Register the MCP server in Cowork:

1. Open Cowork → **Settings → Plugins → Add Plugin → Add MCP**
2. Fill in:
   - **Name:** `dhan-copilot`
   - **Command:** `python`
   - **Args:** `/full/path/to/dhan-copilot/mcp_server.py`
3. Save and restart Cowork

Now Claude in your Cowork chat can call your live portfolio data directly.

---

## Daily workflow

1. **Start of day:** Update access token in `.env` → `python server.py`
2. **Open dashboard:** http://127.0.0.1:8000
3. **Browse holdings:** Click any stock → chart loads automatically
4. **Get analysis:** Click "Analyse" in the right panel → signals appear
5. **Trade decision:** You decide. Click "Review Trade" → fill qty/price → Confirm
6. **Ask Claude:** Use Cowork chat for deeper analysis: *"Scan Nifty 50 for oversold stocks"*

---

## File overview

| File | Purpose |
|------|---------|
| `server.py` | FastAPI server — run this to start everything |
| `mcp_server.py` | MCP tools for Claude in Cowork |
| `dhan_client.py` | Dhan API client: portfolio and orders |
| `market_data.py` | Quotes and candles from Dhan's Data API |
| `instruments.py` | Nifty 50 symbol registry + scrip master |
| `analysis.py` | Technical indicators + signal engine |
| `config.py` | Reads from `.env` |
| `static/index.html` | Web dashboard |
| `.env` | Your credentials (never commit this) |

---

## Troubleshooting

**"DHAN_CLIENT_ID and DHAN_ACCESS_TOKEN must be set"**
→ Make sure you copied `.env.example` to `.env` and filled both values.

**"No candle data returned"**
→ The stock may be suspended or the security ID is wrong. Try a different symbol.

**"Dhan's Data API is not active on this account"**
→ Subscribe to the Data API (Step 1), then generate a new access token.

**Prices do not move**
→ Market is closed. The last traded price is shown. Prices refresh every 5 seconds during 9:15 AM – 3:30 PM IST.

**MCP not showing in Cowork**
→ Make sure you used the full absolute path to `mcp_server.py` in the plugin settings.

**Access token expired**
→ Dhan tokens last 24 hours. Regenerate at dhanhq.co and update `.env`.

---

## Human-in-the-loop design

This system is a **co-pilot, not an autopilot**:

- The analysis engine flags signals based on RSI, MACD, moving averages, and volume
- Claude (via MCP) gives you narrative context and reasoning
- **No order is ever placed automatically** — every trade goes through a confirmation modal
- You set the quantity, you set the price, you click confirm
- A disclaimer appears on every order screen

Trade responsibly.
