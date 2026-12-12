import os
import sys
import time
import math
import logging
from datetime import datetime, timezone

import requests
import pandas as pd
import mplfinance as mpf

BOT_TOKEN = os.getenv("BOT_TOKEN")
CHAT_ID = os.getenv("CHAT_ID")

MIN_VOLUME_USDT = float(os.getenv("MIN_VOLUME_USDT", "2000000"))
MAX_SIGNALS_PER_RUN = int(os.getenv("MAX_SIGNALS_PER_RUN", "5"))
MIN_RR = float(os.getenv("MIN_RR", "2.0"))
MIN_SIGNAL_SCORE = int(os.getenv("MIN_SIGNAL_SCORE", "5"))
SIGNAL_MODE = os.getenv("SIGNAL_MODE", "both").strip().lower()  # strict, early, both
REQUEST_TIMEOUT = 10
HEADERS = {"User-Agent": "Mozilla/5.0 CryptoReversalScanner/2.0"}
SESSION = requests.Session()
SESSION.headers.update(HEADERS)

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s | %(levelname)s | %(message)s"
)
log = logging.getLogger("scanner")


# ----------------------------- HTTP / DATA -----------------------------

def get_json(url, params=None):
    response = SESSION.get(url, params=params, timeout=REQUEST_TIMEOUT)
    response.raise_for_status()
    return response.json()


def to_float(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def normalize_df(rows, exchange):
    """Convert exchange candle rows into ascending OHLCV DataFrame."""
    if not rows:
        return None

    try:
        if exchange == "MEXC":
            # MEXC contract kline returns parallel arrays, handled elsewhere.
            return None

        if exchange == "Bitget":
            # [timestamp, open, high, low, close, baseVolume, quoteVolume]
            df = pd.DataFrame(
                rows,
                columns=["time", "open", "high", "low", "close", "volume", "turnover"]
            )
            df["time"] = pd.to_datetime(pd.to_numeric(df["time"]), unit="ms", utc=True)
        else:
            # Bitunix commonly returns dict rows.
            df = pd.DataFrame(rows)
            time_col = "time" if "time" in df.columns else "timestamp"
            df["time"] = pd.to_datetime(pd.to_numeric(df[time_col]), unit="ms", utc=True)
            if "baseVol" in df.columns:
                df["volume"] = df["baseVol"]
            elif "volume" not in df.columns:
                df["volume"] = 0

        for col in ["open", "high", "low", "close", "volume"]:
            df[col] = pd.to_numeric(df[col], errors="coerce")

        df = df[["time", "open", "high", "low", "close", "volume"]]
        df = df.dropna().sort_values("time").drop_duplicates("time").reset_index(drop=True)
        return df if len(df) else None
    except Exception as exc:
        log.debug("Candle normalization failed (%s): %s", exchange, exc)
        return None


def fetch_candles(symbol, exchange, timeframe="15m", limit=250):
    try:
        if exchange == "MEXC":
            intervals = {"15m": "Min15", "1h": "Min60", "4h": "Hour4"}
            interval = intervals[timeframe]
            data = get_json(
                f"https://contract.mexc.com/api/v1/contract/kline/{symbol}",
                {"interval": interval, "limit": limit}
            )
            if not data.get("success"):
                return None
            d = data["data"]
            df = pd.DataFrame({
                "time": pd.to_datetime(d["time"], unit="s", utc=True),
                "open": d["open"], "high": d["high"], "low": d["low"],
                "close": d["close"], "volume": d.get("vol", d.get("amount", 0))
            })
            for col in ["open", "high", "low", "close", "volume"]:
                df[col] = pd.to_numeric(df[col], errors="coerce")
            df = df.dropna().sort_values("time").drop_duplicates("time").reset_index(drop=True)
        elif exchange == "Bitget":
            granularity = {"15m": "15m", "1h": "1H", "4h": "4H"}[timeframe]
            data = get_json(
                "https://api.bitget.com/api/v2/mix/market/candles",
                {"symbol": symbol, "productType": "USDT-FUTURES",
                 "granularity": granularity, "limit": str(limit)}
            )
            if data.get("code") != "00000":
                return None
            df = normalize_df(data.get("data"), exchange)
        elif exchange == "Bitunix":
            interval = {"15m": "15m", "1h": "1h", "4h": "4h"}[timeframe]
            data = get_json(
                "https://fapi.bitunix.com/api/v1/futures/market/kline",
                {"symbol": symbol, "interval": interval, "limit": limit}
            )
            if data.get("code") not in (0, "0"):
                return None
            df = normalize_df(data.get("data"), exchange)
        else:
            return None

        if df is None or len(df) < 60:
            return None

        # Remove the currently forming candle. Only fully closed bars are analyzed.
        duration = pd.Timedelta(timeframe)
        now = pd.Timestamp.now(tz="UTC")
        df = df[df["time"] + duration <= now].copy().reset_index(drop=True)
        return df if len(df) >= 60 else None
    except Exception as exc:
        log.debug("%s %s %s candle error: %s", exchange, symbol, timeframe, exc)
        return None


def get_all_coins():
    coins = []
    # MEXC perpetual tickers
    try:
        data = get_json("https://contract.mexc.com/api/v1/contract/ticker")
        if data.get("success"):
            for item in data.get("data", []):
                symbol = item.get("symbol", "")
                quote_vol = to_float(item.get("amount24"))
                price = to_float(item.get("lastPrice"))
                if symbol.endswith("_USDT") and quote_vol >= MIN_VOLUME_USDT and price > 0:
                    coins.append({"exchange": "MEXC", "symbol": symbol, "price": price,
                                  "volume": quote_vol})
    except Exception as exc:
        log.warning("MEXC ticker error: %s", exc)

    # Bitget USDT futures
    try:
        data = get_json(
            "https://api.bitget.com/api/v2/mix/market/tickers",
            {"productType": "USDT-FUTURES"}
        )
        if data.get("code") == "00000":
            for item in data.get("data", []):
                symbol = item.get("symbol", "")
                quote_vol = to_float(item.get("usdtVolume"))
                price = to_float(item.get("lastPr"))
                if symbol.endswith("USDT") and quote_vol >= MIN_VOLUME_USDT and price > 0:
                    coins.append({"exchange": "Bitget", "symbol": symbol, "price": price,
                                  "volume": quote_vol})
    except Exception as exc:
        log.warning("Bitget ticker error: %s", exc)

    # Bitunix USDT futures
    try:
        data = get_json("https://fapi.bitunix.com/api/v1/futures/market/tickers")
        if data.get("code") in (0, "0"):
            for item in data.get("data", []):
                symbol = item.get("symbol", "")
                quote_vol = to_float(item.get("quoteVol"))
                price = to_float(item.get("lastPrice"))
                if symbol.endswith("USDT") and quote_vol >= MIN_VOLUME_USDT and price > 0:
                    coins.append({"exchange": "Bitunix", "symbol": symbol, "price": price,
                                  "volume": quote_vol})
    except Exception as exc:
        log.warning("Bitunix ticker error: %s", exc)

    # Avoid duplicate exchange/symbol pairs; rank later by liquidity.
    unique = {}
    for coin in coins:
        unique[(coin["exchange"], coin["symbol"])] = coin
    return sorted(unique.values(), key=lambda x: x["volume"], reverse=True)


# ----------------------------- INDICATORS -----------------------------

def add_indicators(df):
    df = df.copy()
    close = df["close"]
    delta = close.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)

    # Wilder RSI (standard smoothing)
    avg_gain = gain.ewm(alpha=1/14, min_periods=14, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1/14, min_periods=14, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, float("nan"))
    df["rsi"] = 100 - (100 / (1 + rs))
    df["rsi"] = df["rsi"].fillna(100)

    lowest = df["low"].rolling(14).min()
    highest = df["high"].rolling(14).max()
    denom = (highest - lowest).replace(0, float("nan"))
    df["stoch_k"] = (100 * (close - lowest) / denom).fillna(50)
    df["stoch_d"] = df["stoch_k"].rolling(3).mean()

    prev_close = close.shift(1)
    tr = pd.concat([
        df["high"] - df["low"],
        (df["high"] - prev_close).abs(),
        (df["low"] - prev_close).abs()
    ], axis=1).max(axis=1)
    df["atr"] = tr.ewm(alpha=1/14, min_periods=14, adjust=False).mean()

    for span in [20, 50, 100, 200]:
        df[f"ema{span}"] = close.ewm(span=span, adjust=False).mean()

    return df


def candle_confirmation(df, direction):
    last = df.iloc[-1]
    prev = df.iloc[-2]
    recent = df.iloc[-5:-1]

    if direction == "LONG":
        bullish_engulf = (
            last["close"] > last["open"] and
            prev["close"] < prev["open"] and
            last["close"] >= prev["open"] and
            last["open"] <= prev["close"]
        )
        break_short_high = last["close"] > recent["high"].max()
        return bool(bullish_engulf or break_short_high)

    bearish_engulf = (
        last["close"] < last["open"] and
        prev["close"] > prev["open"] and
        last["close"] <= prev["open"] and
        last["open"] >= prev["close"]
    )
    break_short_low = last["close"] < recent["low"].min()
    return bool(bearish_engulf or break_short_low)


def trend_state(df):
    """Return simple 1H/4H trend context."""
    if df is None or len(df) < 55:
        return "UNKNOWN"
    last = df.iloc[-1]
    if last["ema20"] > last["ema50"] and last["close"] > last["ema20"]:
        return "BULL"
    if last["ema20"] < last["ema50"] and last["close"] < last["ema20"]:
        return "BEAR"
    return "NEUTRAL"


# ----------------------------- TARGET ENGINE -----------------------------

def swing_levels(df, direction, lookback=120):
    """Confirmed local pivots, excluding the newest bars to reduce repainting."""
    levels = []
    data = df.tail(lookback).reset_index(drop=True)
    if len(data) < 10:
        return levels

    for i in range(2, len(data) - 2):
        hi = data.loc[i, "high"]
        lo = data.loc[i, "low"]
        if hi >= data.loc[i-2:i+2, "high"].max():
            levels.append(("Swing high", float(hi)))
        if lo <= data.loc[i-2:i+2, "low"].min():
            levels.append(("Swing low", float(lo)))
    return levels


def volume_profile_levels(df, bins=40):
    """
    Approximate Volume Profile: distributes each candle's volume to its typical price.
    It is not exchange trade-by-price data and does not reproduce a true VP/footprint.
    """
    data = df.tail(150).copy()
    if len(data) < 20:
        return []
    typical = (data["high"] + data["low"] + data["close"]) / 3
    low, high = float(data["low"].min()), float(data["high"].max())
    if high <= low:
        return []
    edges = [low + (high - low) * i / bins for i in range(bins + 1)]
    idx = pd.cut(typical, bins=edges, labels=False, include_lowest=True)
    profile = data.assign(bin=idx).groupby("bin")["volume"].sum()
    if profile.empty:
        return []
    top_bins = profile.nlargest(5).index.tolist()
    centers = [(edges[int(i)] + edges[int(i)+1]) / 2 for i in top_bins]
    return [("Volume node", float(x)) for x in centers]


def build_candidates(df15, df1h, df4h, direction):
    candidates = []
    current = float(df15.iloc[-1]["close"])

    for tf_name, frame in [("15m", df15), ("1H", df1h), ("4H", df4h)]:
        if frame is None or len(frame) < 30:
            continue
        for name, value in swing_levels(frame, direction):
            candidates.append((f"{tf_name} {name}", value))
        for span in [20, 50, 100, 200]:
            col = f"ema{span}"
            if col in frame.columns:
                candidates.append((f"{tf_name} EMA{span}", float(frame.iloc[-1][col])))

    for name, value in volume_profile_levels(df1h if df1h is not None else df15):
        candidates.append((f"1H {name}", value))

    # Keep only targets in the trade direction and remove near-duplicates.
    filtered = []
    for name, value in candidates:
        if not math.isfinite(value) or value <= 0:
            continue
        distance = (value - current) / current * 100
        if direction == "LONG" and 0.15 <= distance <= 15:
            filtered.append((name, value, distance))
        elif direction == "SHORT" and -15 <= distance <= -0.15:
            filtered.append((name, value, abs(distance)))

    filtered.sort(key=lambda x: x[2])
    deduped = []
    for item in filtered:
        if all(abs(item[1] - old[1]) / current > 0.0015 for old in deduped):
            deduped.append(item)
    return deduped


def make_trade_plan(df15, df1h, df4h, direction):
    last = df15.iloc[-1]
    entry = float(last["close"])
    atr = float(last["atr"])
    if not math.isfinite(atr) or atr <= 0:
        return None

    # Stop beyond recent local structure with an ATR safety buffer.
    recent = df15.tail(8)
    buffer = max(atr * 0.25, entry * 0.001)
    if direction == "LONG":
        structural_stop = float(recent["low"].min()) - buffer
        atr_stop = entry - 1.5 * atr
        stop = min(structural_stop, atr_stop)
        risk = entry - stop
    else:
        structural_stop = float(recent["high"].max()) + buffer
        atr_stop = entry + 1.5 * atr
        stop = max(structural_stop, atr_stop)
        risk = stop - entry

    if risk <= 0 or risk / entry > 0.08:
        return None

    candidates = build_candidates(df15, df1h, df4h, direction)
    # A valid target must offer at least the requested RR.
    minimum_target = entry + MIN_RR * risk if direction == "LONG" else entry - MIN_RR * risk
    valid = []
    for name, price, _ in candidates:
        if direction == "LONG" and price >= minimum_target:
            valid.append((name, price))
        elif direction == "SHORT" and price <= minimum_target:
            valid.append((name, price))

    # Add ATR extensions as fallback targets, clearly labelled as projections.
    if direction == "LONG":
        fallbacks = [("ATR projection 2R", entry + 2*risk),
                     ("ATR projection 3R", entry + 3*risk),
                     ("ATR projection 4R", entry + 4*risk)]
    else:
        fallbacks = [("ATR projection 2R", entry - 2*risk),
                     ("ATR projection 3R", entry - 3*risk),
                     ("ATR projection 4R", entry - 4*risk)]

    for name, price in fallbacks:
        if all(abs(price - p) / entry > 0.002 for _, p in valid):
            valid.append((name, price))

    valid.sort(key=lambda x: x[1], reverse=(direction == "SHORT"))
    targets = []
    for name, price in valid:
        if all(abs(price - old[1]) / entry > 0.002 for old in targets):
            targets.append((name, price))
        if len(targets) == 3:
            break

    if len(targets) < 1:
        return None

    rr = [abs(price - entry) / risk for _, price in targets]
    return {"entry": entry, "stop": stop, "risk_pct": risk / entry * 100,
            "targets": targets, "rr": rr, "atr": atr}


# ----------------------------- SIGNAL SCORING -----------------------------

def analyze_coin(coin):
    """Analyze once and evaluate both strict and early setups from the same candles.

    Returns (signals, diagnostics). A coin can qualify in both modes; main() keeps
    the strict signal when both qualify to avoid duplicate Telegram alerts.
    """
    symbol, exchange = coin["symbol"], coin["exchange"]
    stats = {"data_error": 0, "strict_setup": 0, "early_setup": 0,
             "strict_score": 0, "early_score": 0,
             "strict_plan": 0, "early_plan": 0,
             "strict_signal": 0, "early_signal": 0,
             "rsi_stoch": 0, "cross_or_candle": 0, "price_action": 0,
             "volume": 0}

    df15 = fetch_candles(symbol, exchange, "15m")
    if df15 is None:
        stats["data_error"] = 1
        return [], stats
    df15 = add_indicators(df15)
    df1h = fetch_candles(symbol, exchange, "1h")
    df4h = fetch_candles(symbol, exchange, "4h")
    if df1h is not None:
        df1h = add_indicators(df1h)
    if df4h is not None:
        df4h = add_indicators(df4h)

    last = df15.iloc[-1]
    recent = df15.tail(4)
    avg_vol = df15["volume"].iloc[-21:-1].mean()
    vol_ratio = float(last["volume"] / (avg_vol + 1e-12))
    long_pa = candle_confirmation(df15, "LONG")
    short_pa = candle_confirmation(df15, "SHORT")
    green = float(last["close"]) > float(last["open"])
    red = float(last["close"]) < float(last["open"])
    trend1h, trend4h = trend_state(df1h), trend_state(df4h)
    outputs = []

    # Strict mode preserves the original, higher-selectivity thresholds.
    # Early mode widens the reversal zone and relaxes volume/price-action filters.
    modes = [
        ("STRICT", 35, 65, 25, 75, 1.0, True, MIN_SIGNAL_SCORE),
        ("EARLY", 40, 60, 35, 65, 0.8, False, 4),
    ]
    selected_mode = SIGNAL_MODE if SIGNAL_MODE in ("strict", "early", "both") else "both"
    if selected_mode == "strict":
        modes = modes[:1]
    elif selected_mode == "early":
        modes = modes[1:]

    for mode, rsi_low, rsi_high, stoch_low, stoch_high, min_vol, require_pa, min_score in modes:
        long_zone = float(recent["rsi"].min()) < rsi_low and float(recent["stoch_k"].min()) < stoch_low
        short_zone = float(recent["rsi"].max()) > rsi_high and float(recent["stoch_k"].max()) > stoch_high
        if not long_zone and not short_zone:
            stats["rsi_stoch"] += 1
            continue

        long_setup = long_zone and float(last["stoch_k"]) > float(last["stoch_d"]) and green
        short_setup = short_zone and float(last["stoch_k"]) < float(last["stoch_d"]) and red
        if not long_setup and not short_setup:
            stats["cross_or_candle"] += 1
            continue

        direction = "LONG" if long_setup else "SHORT"
        pa_ok = long_pa if direction == "LONG" else short_pa
        if require_pa and not pa_ok:
            stats["price_action"] += 1
            continue
        if vol_ratio < min_vol:
            stats["volume"] += 1
            continue

        score = 3
        if pa_ok:
            score += 1
        if vol_ratio >= 1.5:
            score += 1
        if direction == "LONG":
            if trend1h == "BULL": score += 1
            if trend4h == "BULL": score += 1
            if trend1h == "BEAR" and trend4h == "BEAR": score -= 1
        else:
            if trend1h == "BEAR": score += 1
            if trend4h == "BEAR": score += 1
            if trend1h == "BULL" and trend4h == "BULL": score -= 1

        key = mode.lower()
        stats[f"{key}_setup"] += 1
        if score < min_score:
            stats[f"{key}_score"] += 1
            continue

        plan = make_trade_plan(df15, df1h, df4h, direction)
        if not plan:
            stats[f"{key}_plan"] += 1
            continue

        stats[f"{key}_signal"] += 1
        outputs.append({
            "exchange": exchange, "symbol": symbol, "direction": direction,
            "mode": mode, "score": score, "volume24": coin["volume"],
            "vol_ratio": vol_ratio, "rsi": float(last["rsi"]),
            "stoch_k": float(last["stoch_k"]), "stoch_d": float(last["stoch_d"]),
            "trend1h": trend1h, "trend4h": trend4h, "plan": plan, "df": df15
        })
    return outputs, stats


# ----------------------------- TELEGRAM / CHART -----------------------------

def fmt_price(value):
    if value >= 1000:
        return f"{value:,.2f}"
    if value >= 1:
        return f"{value:.5f}".rstrip("0").rstrip(".")
    return f"{value:.8f}".rstrip("0").rstrip(".")


def create_chart(signal):
    df = signal["df"].tail(100).copy()
    df["time"] = pd.to_datetime(df["time"], utc=True).dt.tz_convert(None)
    df = df.set_index("time")

    entry = signal["plan"]["entry"]
    stop = signal["plan"]["stop"]
    levels = [entry, stop] + [p for _, p in signal["plan"]["targets"]]
    line_colors = ["blue", "red"] + ["green"] * max(0, len(levels) - 2)
    line_widths = [0.8, 1.2] + [0.8] * max(0, len(levels) - 2)
    hlines = dict(hlines=levels, linewidths=line_widths,
                  colors=line_colors, linestyle="dashed")
    apds = [
        mpf.make_addplot(df["rsi"], panel=2, ylabel="RSI", color="purple"),
        mpf.make_addplot(df["stoch_k"], panel=3, ylabel="Stoch %K", color="blue"),
        mpf.make_addplot(df["stoch_d"], panel=3, color="orange")
    ]
    path = f"/tmp/{signal['exchange']}_{signal['symbol']}_{signal['direction']}.png"
    mpf.plot(
        df, type="candle", style="yahoo", volume=True, addplot=apds,
        hlines=hlines, panel_ratios=(6, 2, 2, 2),
        title=f"{signal['symbol']} 15m | {signal['direction']} | {signal['exchange']}",
        savefig=dict(fname=path, dpi=120, bbox_inches="tight"),
        tight_layout=True
    )
    return path


def send_telegram_photo(path, caption):
    if not BOT_TOKEN or not CHAT_ID:
        raise RuntimeError("BOT_TOKEN or CHAT_ID is missing")
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendPhoto"
    with open(path, "rb") as photo:
        response = SESSION.post(
            url,
            files={"photo": photo},
            data={"chat_id": CHAT_ID, "caption": caption, "parse_mode": "HTML"},
            timeout=30
        )
    response.raise_for_status()
    result = response.json()
    if not result.get("ok"):
        raise RuntimeError(f"Telegram API error: {result}")


def build_caption(s):
    p = s["plan"]
    emoji = "🟢" if s["direction"] == "LONG" else "🔴"
    lines = [
        f"{emoji} <b>{s['direction']} | REVERSAL SCANNER</b>",
        f"🏦 <b>{s['exchange']}</b> | 🪙 <b>{s['symbol']}</b>",
        f"⭐ Качество: <b>{s['score']}/7</b> | Режим: <b>{s.get('mode', 'STRICT')}</b>",
        "",
        f"💰 Вход: <code>{fmt_price(p['entry'])}</code>",
        f"🛑 Стоп: <code>{fmt_price(p['stop'])}</code>  ({p['risk_pct']:.2f}%)",
        f"📊 RSI: <b>{s['rsi']:.1f}</b> | Stoch K/D: <b>{s['stoch_k']:.1f}/{s['stoch_d']:.1f}</b>",
        f"📈 Объём: <b>x{s['vol_ratio']:.2f}</b>",
        f"🧭 Тренд 1H/4H: <b>{s['trend1h']}/{s['trend4h']}</b>",
        "",
        "🎯 <b>Цели:</b>"
    ]
    for i, ((name, price), rr) in enumerate(zip(p["targets"], p["rr"]), 1):
        lines.append(f"TP{i}: <code>{fmt_price(price)}</code> | RR 1:{rr:.2f} | {name}")
    lines += ["", "<i>Сигнал по закрытым свечам. Цели — расчётные уровни, не гарантия достижения.</i>"]
    caption = "\n".join(lines)
    # Telegram photo caption limit is 1024 characters.
    return caption[:1020]


def main():
    if not BOT_TOKEN or not CHAT_ID:
        log.error("Set BOT_TOKEN and CHAT_ID in environment variables.")
        sys.exit(1)

    mode = SIGNAL_MODE if SIGNAL_MODE in ("strict", "early", "both") else "both"
    log.info("Signal mode: %s", mode.upper())
    coins = get_all_coins()
    log.info("Coins passing 24h volume filter: %s", len(coins))

    signals = []
    checked = 0
    totals = {"data_error": 0, "strict_setup": 0, "early_setup": 0,
              "strict_score": 0, "early_score": 0,
              "strict_plan": 0, "early_plan": 0,
              "strict_signal": 0, "early_signal": 0,
              "rsi_stoch": 0, "cross_or_candle": 0, "price_action": 0,
              "volume": 0}
    for coin in coins:
        checked += 1
        try:
            found, stats = analyze_coin(coin)
            for key, value in stats.items():
                totals[key] += value
            if found:
                # In BOTH mode, prefer STRICT over EARLY for the same pair/direction.
                found.sort(key=lambda x: 0 if x["mode"] == "STRICT" else 1)
                chosen = found[0]
                signals.append(chosen)
                log.info("Candidate: %s %s %s mode=%s score=%s",
                         chosen["exchange"], chosen["symbol"], chosen["direction"],
                         chosen["mode"], chosen["score"])
        except Exception as exc:
            log.warning("Analysis error %s %s: %s", coin["exchange"], coin["symbol"], exc)
        time.sleep(0.08)

    signals.sort(key=lambda x: (x["score"], x["volume24"]), reverse=True)
    selected = signals[:MAX_SIGNALS_PER_RUN]
    log.info("Checked %s coins; candidates=%s; sending=%s", checked, len(signals), len(selected))
    log.info("DIAGNOSTICS | data_errors=%s | no_RSI_Stoch_zone=%s | no_cross_or_candle=%s | no_price_action=%s | low_volume=%s",
             totals["data_error"], totals["rsi_stoch"], totals["cross_or_candle"],
             totals["price_action"], totals["volume"])
    log.info("DIAGNOSTICS | strict_setup=%s | strict_score_reject=%s | strict_plan_reject=%s | strict_signals=%s",
             totals["strict_setup"], totals["strict_score"], totals["strict_plan"], totals["strict_signal"])
    log.info("DIAGNOSTICS | early_setup=%s | early_score_reject=%s | early_plan_reject=%s | early_signals=%s",
             totals["early_setup"], totals["early_score"], totals["early_plan"], totals["early_signal"])

    for signal in selected:
        chart_path = None
        try:
            chart_path = create_chart(signal)
            send_telegram_photo(chart_path, build_caption(signal))
            log.info("Sent %s %s mode=%s", signal["exchange"], signal["symbol"], signal["mode"])
            time.sleep(1)
        except Exception as exc:
            log.error("Send/chart error for %s: %s", signal["symbol"], exc)
        finally:
            if chart_path and os.path.exists(chart_path):
                os.remove(chart_path)


if __name__ == "__main__":
    main()
