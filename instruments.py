"""
instruments.py — Dhan instrument list loader + Nifty 50 registry

On first run, downloads Dhan's scrip master CSV (~8 MB) and caches it locally
as instruments_cache.csv. Subsequent runs use the cache (refreshed daily).

Usage:
    from instruments import get_security_id, NIFTY50_INSTRUMENTS
"""
import csv
import io
import os
import time
import httpx
import logging

logger = logging.getLogger(__name__)

SCRIP_MASTER_URL = "https://images.dhan.co/api-data/api-scrip-master.csv"
CACHE_FILE = os.path.join(os.path.dirname(__file__), "instruments_cache.csv")
CACHE_TTL_SECONDS = 86400  # refresh once a day

# ── Nifty 50 constituent symbols (NSE trading symbols) ────────────────────────
# Keep this list updated when index constitution changes (rebalanced semi-annually).
NIFTY50_SYMBOLS = [
    "ADANIENT", "ADANIPORTS", "APOLLOHOSP", "ASIANPAINT", "AXISBANK",
    "BAJAJ-AUTO", "BAJFINANCE", "BAJAJFINSV", "BEL", "BPCL",
    "BHARTIARTL", "BRITANNIA", "CIPLA", "COALINDIA", "DIVISLAB",
    "DRREDDY", "EICHERMOT", "GRASIM", "HCLTECH", "HDFCBANK",
    "HDFCLIFE", "HEROMOTOCO", "HINDALCO", "HINDUNILVR", "ICICIBANK",
    "INDUSINDBK", "INFY", "ITC", "JSWSTEEL", "KOTAKBANK",
    "LT", "MARUTI", "M&M", "NESTLEIND", "NTPC",
    "ONGC", "POWERGRID", "RELIANCE", "SBILIFE", "SBIN",
    "SHRIRAMFIN", "SUNPHARMA", "TATACONSUM", "TATAMOTORS", "TATASTEEL",
    "TCS", "TECHM", "TITAN", "TRENT", "ULTRACEMCO", "WIPRO",
]

# Will be populated by _load_instruments()
# Maps trading_symbol → {"security_id": str, "exchange": str, "isin": str}
_instrument_map: dict[str, dict] = {}

# Resolved Nifty 50 instruments: list of dicts with symbol + security_id
NIFTY50_INSTRUMENTS: list[dict] = []


def _is_cache_fresh() -> bool:
    if not os.path.exists(CACHE_FILE):
        return False
    age = time.time() - os.path.getmtime(CACHE_FILE)
    return age < CACHE_TTL_SECONDS


def _download_scrip_master() -> str:
    logger.info("Downloading Dhan scrip master CSV...")
    with httpx.Client(timeout=60, follow_redirects=True) as client:
        r = client.get(SCRIP_MASTER_URL)
        r.raise_for_status()
    content = r.text
    with open(CACHE_FILE, "w", encoding="utf-8") as f:
        f.write(content)
    logger.info(f"Scrip master cached → {CACHE_FILE}")
    return content


def _parse_csv(content: str) -> None:
    """
    Parse Dhan's scrip master and build _instrument_map.
    The CSV has a fixed structure; we only need NSE_EQ equity rows.
    """
    global _instrument_map, NIFTY50_INSTRUMENTS

    reader = csv.DictReader(io.StringIO(content))
    for row in reader:
        # Column names may vary; handle both known variants
        symbol = (
            row.get("SEM_TRADING_SYMBOL")
            or row.get("SM_SYMBOL_NAME")
            or row.get("TRADING_SYMBOL", "")
        ).strip()
        seg = (
            row.get("SEM_EXM_EXCH_ID")
            or row.get("SEM_SEGMENT")
            or row.get("EXCHANGE_SEGMENT", "")
        ).strip()
        sec_id = (
            row.get("SEM_SMST_SECURITY_ID")
            or row.get("SECURITY_ID", "")
        ).strip()
        series = (row.get("SEM_SERIES") or row.get("SERIES", "")).strip()
        isin = (row.get("SEM_ISIN_NUMBER") or row.get("ISIN", "")).strip()

        # Only map NSE equities in EQ series
        if seg not in ("NSE_EQ", "NSE") or series not in ("EQ", ""):
            continue
        if not symbol or not sec_id:
            continue

        _instrument_map[symbol] = {
            "security_id": sec_id,
            "exchange": "NSE_EQ",
            "isin": isin,
        }

    # Resolve Nifty 50 — mutate in-place so importers see the update
    NIFTY50_INSTRUMENTS.clear()
    for sym in NIFTY50_SYMBOLS:
        info = _instrument_map.get(sym)
        if info:
            NIFTY50_INSTRUMENTS.append({"symbol": sym, **info})
        else:
            logger.warning(f"Could not resolve Nifty 50 symbol: {sym}")


def load_instruments(force_refresh: bool = False) -> None:
    """
    Load instrument map from cache or download fresh.
    Call once at startup.
    """
    if force_refresh or not _is_cache_fresh():
        content = _download_scrip_master()
    else:
        with open(CACHE_FILE, encoding="utf-8") as f:
            content = f.read()
        logger.info("Using cached scrip master.")

    _parse_csv(content)
    logger.info(
        f"Instruments loaded: {len(_instrument_map)} NSE equities | "
        f"{len(NIFTY50_INSTRUMENTS)} Nifty 50 resolved"
    )


def get_security_id(symbol: str) -> str | None:
    """Return Dhan security_id for an NSE equity symbol, or None."""
    info = _instrument_map.get(symbol.upper())
    return info["security_id"] if info else None


def get_instrument_info(symbol: str) -> dict | None:
    """Return full instrument info dict for a symbol, or None."""
    return _instrument_map.get(symbol.upper())


def get_nifty50_security_ids() -> dict[str, list[int]]:
    """
    Return instruments dict ready for Dhan's market feed API.
    {"NSE_EQ": [sec_id1, sec_id2, ...]}
    """
    ids = [int(i["security_id"]) for i in NIFTY50_INSTRUMENTS if i.get("security_id")]
    return {"NSE_EQ": ids} if ids else {}
