"""
analysis.py — Technical analysis engine (pure pandas, no external TA library)

Computes indicators from Dhan historical candle data and produces a
structured signal report for human review.

Indicators:
  - SMA  20 / 50 / 200
  - EMA  12 / 26
  - RSI  14
  - MACD (12, 26, 9)
  - Bollinger Bands (20, 2σ)
  - Volume (20-period average + ratio)
  - ATR  14  (volatility / stop sizing)
  - 52-week high / low
"""
from __future__ import annotations

import pandas as pd
import numpy as np
from datetime import datetime
from typing import TypedDict


# ─── Types ────────────────────────────────────────────────────────────────────

class Indicators(TypedDict):
    # Price
    close: float
    open: float
    high: float
    low: float
    # Moving averages
    sma20: float | None
    sma50: float | None
    sma200: float | None
    ema12: float | None
    ema26: float | None
    # Momentum
    rsi14: float | None
    macd: float | None
    macd_signal: float | None
    macd_hist: float | None
    # Volatility
    bb_upper: float | None
    bb_middle: float | None
    bb_lower: float | None
    bb_pct: float | None       # %B = (price - lower) / (upper - lower)
    atr14: float | None
    # Volume
    volume: int
    vol_sma20: float | None
    vol_ratio: float | None    # today's vol vs 20-day avg
    # Range
    week52_high: float | None
    week52_low: float | None
    pct_from_52h: float | None
    pct_from_52l: float | None


class Signal(TypedDict):
    action: str          # "BUY" | "SELL" | "HOLD" | "WATCH"
    strength: str        # "STRONG" | "MODERATE" | "WEAK"
    reasons: list[str]
    cautions: list[str]
    suggested_entry: float | None
    suggested_sl: float | None   # stop-loss
    suggested_target: float | None
    risk_reward: float | None


class AnalysisReport(TypedDict):
    symbol: str
    security_id: str
    as_of: str
    candle_count: int
    indicators: Indicators
    signal: Signal
    summary: str          # one-line human-readable summary


# ─── Core indicator functions ─────────────────────────────────────────────────

def _ema(series: pd.Series, period: int) -> pd.Series:
    return series.ewm(span=period, adjust=False).mean()


def _rsi(close: pd.Series, period: int = 14) -> pd.Series:
    delta = close.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    avg_gain = gain.ewm(com=period - 1, adjust=False).mean()
    avg_loss = loss.ewm(com=period - 1, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    return 100 - (100 / (1 + rs))


def _atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    hi, lo, pc = df["high"], df["low"], df["close"].shift(1)
    tr = pd.concat([hi - lo, (hi - pc).abs(), (lo - pc).abs()], axis=1).max(axis=1)
    return tr.ewm(com=period - 1, adjust=False).mean()


# ─── Main compute function ────────────────────────────────────────────────────

def compute_indicators(candle_data: dict) -> pd.DataFrame | None:
    """
    Convert Dhan's historical candle response dict to a DataFrame with
    all indicators attached.

    candle_data: {"open": [...], "high": [...], "low": [...],
                  "close": [...], "volume": [...], "timestamp": [...]}
    Returns DataFrame indexed by datetime, or None if insufficient data.
    """
    required = ("open", "high", "low", "close", "volume", "timestamp")
    if not all(k in candle_data for k in required):
        return None

    df = pd.DataFrame({
        "open":      candle_data["open"],
        "high":      candle_data["high"],
        "low":       candle_data["low"],
        "close":     candle_data["close"],
        "volume":    candle_data["volume"],
        "timestamp": candle_data["timestamp"],
    })

    if len(df) < 30:
        return None  # not enough data for meaningful indicators

    df["dt"] = pd.to_datetime(df["timestamp"], unit="s", utc=True).dt.tz_convert("Asia/Kolkata")
    df = df.set_index("dt").sort_index()

    # Moving averages
    df["sma20"]  = df["close"].rolling(20).mean()
    df["sma50"]  = df["close"].rolling(50).mean()
    df["sma200"] = df["close"].rolling(200).mean()
    df["ema12"]  = _ema(df["close"], 12)
    df["ema26"]  = _ema(df["close"], 26)

    # RSI
    df["rsi14"] = _rsi(df["close"], 14)

    # MACD
    df["macd"]        = df["ema12"] - df["ema26"]
    df["macd_signal"] = _ema(df["macd"], 9)
    df["macd_hist"]   = df["macd"] - df["macd_signal"]

    # Bollinger Bands
    df["bb_middle"] = df["close"].rolling(20).mean()
    bb_std          = df["close"].rolling(20).std()
    df["bb_upper"]  = df["bb_middle"] + 2 * bb_std
    df["bb_lower"]  = df["bb_middle"] - 2 * bb_std
    df["bb_pct"]    = (df["close"] - df["bb_lower"]) / (df["bb_upper"] - df["bb_lower"])

    # ATR
    df["atr14"] = _atr(df, 14)

    # Volume
    df["vol_sma20"] = df["volume"].rolling(20).mean()
    df["vol_ratio"] = df["volume"] / df["vol_sma20"]

    # 52-week high/low (rolling 252 trading days ≈ 1 year)
    window = min(252, len(df))
    df["week52_high"] = df["high"].rolling(window).max()
    df["week52_low"]  = df["low"].rolling(window).min()

    return df


def _safe(val) -> float | None:
    """Return float or None for NaN/inf values."""
    if val is None:
        return None
    try:
        f = float(val)
        return None if (np.isnan(f) or np.isinf(f)) else round(f, 4)
    except (TypeError, ValueError):
        return None


def _latest(df: pd.DataFrame, col: str) -> float | None:
    if col not in df.columns:
        return None
    return _safe(df[col].iloc[-1])


# ─── Signal generation ────────────────────────────────────────────────────────

def generate_signal(df: pd.DataFrame, close: float, atr: float | None) -> Signal:
    """
    Rule-based signal engine. Returns a structured Signal dict.
    Designed to surface reasoning for human review — NOT to auto-trade.
    """
    reasons: list[str]   = []
    cautions: list[str]  = []
    bullish_count = 0
    bearish_count = 0

    rsi   = _safe(df["rsi14"].iloc[-1])
    macd  = _safe(df["macd"].iloc[-1])
    mhist = _safe(df["macd_hist"].iloc[-1])
    mhist_prev = _safe(df["macd_hist"].iloc[-2]) if len(df) > 1 else None
    sma20  = _safe(df["sma20"].iloc[-1])
    sma50  = _safe(df["sma50"].iloc[-1])
    sma200 = _safe(df["sma200"].iloc[-1])
    bb_pct = _safe(df["bb_pct"].iloc[-1])
    vol_ratio = _safe(df["vol_ratio"].iloc[-1])

    # ── RSI ─────────────────────────────────────────────────────────────
    if rsi is not None:
        if rsi < 30:
            reasons.append(f"RSI oversold at {rsi:.1f} (< 30) — potential reversal zone")
            bullish_count += 2
        elif rsi < 45:
            reasons.append(f"RSI at {rsi:.1f} — approaching oversold, accumulation possible")
            bullish_count += 1
        elif rsi > 70:
            cautions.append(f"RSI overbought at {rsi:.1f} (> 70) — momentum may stall")
            bearish_count += 2
        elif rsi > 55:
            reasons.append(f"RSI at {rsi:.1f} — healthy bullish momentum")
            bullish_count += 1

    # ── MACD ────────────────────────────────────────────────────────────
    if macd is not None and mhist is not None:
        if macd > 0 and mhist > 0:
            reasons.append("MACD positive and histogram expanding — upward momentum")
            bullish_count += 1
        elif macd < 0 and mhist < 0:
            cautions.append("MACD negative and histogram contracting — bearish momentum")
            bearish_count += 1

    if mhist is not None and mhist_prev is not None:
        if mhist > 0 and mhist_prev < 0:
            reasons.append("MACD histogram just turned positive — bullish crossover")
            bullish_count += 2
        elif mhist < 0 and mhist_prev > 0:
            cautions.append("MACD histogram turned negative — bearish crossover")
            bearish_count += 2

    # ── Moving Average Trend ─────────────────────────────────────────────
    if sma200 is not None:
        if close > sma200:
            reasons.append(f"Price above 200 SMA (₹{sma200:.2f}) — long-term uptrend")
            bullish_count += 1
        else:
            cautions.append(f"Price below 200 SMA (₹{sma200:.2f}) — long-term downtrend")
            bearish_count += 1

    if sma50 is not None and sma200 is not None:
        if sma50 > sma200:
            reasons.append("Golden cross active (50 SMA > 200 SMA)")
            bullish_count += 1
        else:
            cautions.append("Death cross active (50 SMA < 200 SMA)")
            bearish_count += 1

    if sma20 is not None and sma50 is not None:
        if close > sma20 > sma50:
            reasons.append("Price stacked above SMA 20 > SMA 50 — strong short-term trend")
            bullish_count += 1
        elif close < sma20 < sma50:
            cautions.append("Price stacked below SMA 20 < SMA 50 — weakness confirmed")
            bearish_count += 1

    # ── Bollinger Bands ──────────────────────────────────────────────────
    if bb_pct is not None:
        if bb_pct < 0.1:
            reasons.append(f"Price near lower Bollinger Band (%B={bb_pct:.2f}) — oversold squeeze")
            bullish_count += 1
        elif bb_pct > 0.9:
            cautions.append(f"Price near upper Bollinger Band (%B={bb_pct:.2f}) — overbought stretch")
            bearish_count += 1

    # ── Volume ──────────────────────────────────────────────────────────
    if vol_ratio is not None:
        if vol_ratio > 1.5:
            reasons.append(f"Volume surge: {vol_ratio:.1f}× 20-day average — institutional activity")
            bullish_count += 1
        elif vol_ratio < 0.5:
            cautions.append("Very low volume — move may lack conviction")

    # ── Determine action ─────────────────────────────────────────────────
    net = bullish_count - bearish_count
    if net >= 4:
        action, strength = "BUY", "STRONG"
    elif net >= 2:
        action, strength = "BUY", "MODERATE"
    elif net >= 1:
        action, strength = "WATCH", "WEAK"
    elif net <= -4:
        action, strength = "SELL", "STRONG"
    elif net <= -2:
        action, strength = "SELL", "MODERATE"
    elif net <= -1:
        action, strength = "WATCH", "WEAK"
    else:
        action, strength = "HOLD", "MODERATE"

    # ── Entry / Stop-Loss / Target ───────────────────────────────────────
    suggested_entry = None
    suggested_sl    = None
    suggested_target = None
    risk_reward      = None

    if atr and atr > 0:
        if action in ("BUY", "WATCH"):
            suggested_entry  = round(close, 2)
            suggested_sl     = round(close - 1.5 * atr, 2)
            suggested_target = round(close + 3.0 * atr, 2)
            risk = close - suggested_sl
            reward = suggested_target - close
            risk_reward = round(reward / risk, 2) if risk > 0 else None
        elif action == "SELL":
            suggested_entry  = round(close, 2)
            suggested_sl     = round(close + 1.5 * atr, 2)
            suggested_target = round(close - 3.0 * atr, 2)

    return Signal(
        action=action,
        strength=strength,
        reasons=reasons,
        cautions=cautions,
        suggested_entry=suggested_entry,
        suggested_sl=suggested_sl,
        suggested_target=suggested_target,
        risk_reward=risk_reward,
    )


# ─── Public API ───────────────────────────────────────────────────────────────

def analyze(symbol: str, security_id: str, candle_data: dict) -> AnalysisReport | None:
    """
    Full analysis pipeline: candles → indicators → signal → report.

    Args:
        symbol:      NSE trading symbol, e.g. "RELIANCE"
        security_id: Dhan security ID, e.g. "2885"
        candle_data: OHLCV dict {open, high, low, close, volume, timestamp}

    Returns:
        AnalysisReport dict, or None if data is insufficient.
    """
    df = compute_indicators(candle_data)
    if df is None:
        return None

    last = df.iloc[-1]
    close = float(last["close"])
    atr   = _safe(last.get("atr14"))

    ind = Indicators(
        close=close,
        open=float(last["open"]),
        high=float(last["high"]),
        low=float(last["low"]),
        sma20=_latest(df, "sma20"),
        sma50=_latest(df, "sma50"),
        sma200=_latest(df, "sma200"),
        ema12=_latest(df, "ema12"),
        ema26=_latest(df, "ema26"),
        rsi14=_latest(df, "rsi14"),
        macd=_latest(df, "macd"),
        macd_signal=_latest(df, "macd_signal"),
        macd_hist=_latest(df, "macd_hist"),
        bb_upper=_latest(df, "bb_upper"),
        bb_middle=_latest(df, "bb_middle"),
        bb_lower=_latest(df, "bb_lower"),
        bb_pct=_latest(df, "bb_pct"),
        atr14=atr,
        volume=int(last["volume"]),
        vol_sma20=_latest(df, "vol_sma20"),
        vol_ratio=_latest(df, "vol_ratio"),
        week52_high=_latest(df, "week52_high"),
        week52_low=_latest(df, "week52_low"),
        pct_from_52h=round((close / float(last["week52_high"]) - 1) * 100, 2)
            if _safe(last.get("week52_high")) else None,
        pct_from_52l=round((close / float(last["week52_low"]) - 1) * 100, 2)
            if _safe(last.get("week52_low")) else None,
    )

    sig = generate_signal(df, close, atr)

    # One-line summary
    rsi_str = f"RSI {ind['rsi14']:.1f}" if ind["rsi14"] else ""
    trend = (
        "uptrend" if ind["sma200"] and close > ind["sma200"] else
        "downtrend" if ind["sma200"] and close < ind["sma200"] else "neutral"
    )
    summary = (
        f"{symbol} @ ₹{close:.2f} | {sig['action']} ({sig['strength']}) | "
        f"{trend} | {rsi_str}"
    )

    return AnalysisReport(
        symbol=symbol,
        security_id=security_id,
        as_of=df.index[-1].strftime("%Y-%m-%d"),
        candle_count=len(df),
        indicators=ind,
        signal=sig,
        summary=summary,
    )


def to_weekly(candle_data: dict) -> dict:
    """Combine daily candles (epoch-second timestamps) into Monday-based weekly candles."""
    df = pd.DataFrame({
        k: candle_data[k] for k in ("open", "high", "low", "close", "volume", "timestamp")
    })
    dates = pd.to_datetime(df["timestamp"], unit="s", utc=True).dt.tz_convert("Asia/Kolkata")
    weeks = df.groupby(dates.dt.tz_localize(None).dt.to_period("W-SUN")).agg(
        open=("open", "first"), high=("high", "max"), low=("low", "min"),
        close=("close", "last"), volume=("volume", "sum"), timestamp=("timestamp", "first"),
    )
    return {k: weeks[k].tolist() for k in weeks.columns}


def ohlcv_for_chart(candle_data: dict, limit: int = 180) -> list[dict]:
    """
    Convert Dhan candle response to a list of OHLCV dicts suitable
    for ApexCharts candlestick series.

    Returns last `limit` candles as:
      [{"x": epoch_ms, "o": open, "h": high, "l": low, "c": close, "v": vol}, ...]
    """
    ts  = candle_data.get("timestamp", [])
    o   = candle_data.get("open", [])
    h   = candle_data.get("high", [])
    lo  = candle_data.get("low", [])
    c   = candle_data.get("close", [])
    v   = candle_data.get("volume", [])

    rows = [
        {"x": _to_epoch_ms(t), "o": op, "h": hi, "l": lo_, "c": cl, "v": vo}
        for t, op, hi, lo_, cl, vo in zip(ts, o, h, lo, c, v)
    ]
    return rows[-limit:]


def _to_epoch_ms(t) -> int:
    """
    Normalise a candle timestamp to epoch milliseconds.
    Accepts: epoch seconds (int/float/numeric-string) or a date string
    ("YYYY-MM-DD" or "YYYY-MM-DD HH:MM:SS").
    """
    from datetime import datetime, timezone

    if isinstance(t, (int, float)):
        return int(t) * 1000
    s = str(t).strip()
    if s.isdigit():
        return int(s) * 1000
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return int(datetime.strptime(s, fmt).replace(tzinfo=timezone.utc).timestamp()) * 1000
        except ValueError:
            continue
    return 0
