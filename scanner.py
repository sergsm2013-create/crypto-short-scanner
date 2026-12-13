import os
import time
import json
import logging
import math

import ccxt
import numpy as np
import pandas as pd
import requests

# AI EMA SCANNER 4X V2
# Detects abnormal impulses and projects candidate exhaustion zones.
# Public market data only. It never places orders.

EXCHANGES = ["mexc", "bitget", "bitunix", "bingx"]
SCAN_TF = "15m"
SCAN_LIMIT = 220
STATE_FILE = "scanner_state.json"

MAX_SYMBOLS = int(os.getenv("MAX_SYMBOLS_PER_EXCHANGE", "0"))  # 0 = all
COOLDOWN_MIN = int(os.getenv("COOLDOWN_MINUTES", "90"))
MIN_TURNOVER_24H = float(os.getenv("MIN_TURNOVER_24H", "100000"))
PUMP_4H = float(os.getenv("PUMP_4H_PCT", "12"))
DUMP_4H = float(os.getenv("DUMP_4H_PCT", "12"))
VOL_SPIKE = float(os.getenv("VOL_SPIKE", "2.5"))
MIN_ANOMALY_SCORE = int(os.getenv("MIN_ANOMALY_SCORE", "4"))
SLEEP = float(os.getenv("SLEEP_BETWEEN_SYMBOLS", "0.12"))

EMA_PERIODS = [7, 14, 28, 50, 100, 200]
logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
log = logging.getLogger("AI_EMA_4X_V2")


def send_telegram(text):
    token, chat_id = os.getenv("BOT_TOKEN"), os.getenv("CHAT_ID")
    if not token or not chat_id:
        log.warning("BOT_TOKEN/CHAT_ID отсутствуют")
        return
    r = requests.post(
        f"https://api.telegram.org/bot{token}/sendMessage",
        json={"chat_id": chat_id, "text": text, "parse_mode": "HTML",
              "disable_web_page_preview": True},
        timeout=20,
    )
    r.raise_for_status()


def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def make_exchange(exchange_id):
    cls = getattr(ccxt, exchange_id)
    return cls({
        "enableRateLimit": True,
        "timeout": 25000,
        "options": {"defaultType": "swap"},
    })


def list_symbols(ex):
    markets = ex.load_markets()
    out = []
    for symbol, m in markets.items():
        if m.get("active") is False or not m.get("swap"):
            continue
        if m.get("quote") == "USDT" and m.get("settle") in (None, "USDT"):
            out.append(symbol)
    return sorted(set(out))


def ohlcv_df(ex, symbol, tf, limit):
    rows = ex.fetch_ohlcv(symbol, timeframe=tf, limit=limit)
    if not rows or len(rows) < 30:
        return None
    df = pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume"])
    for c in ["open", "high", "low", "close", "volume"]:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    return df.dropna().reset_index(drop=True)


def ema_map(series):
    result = {}
    for p in EMA_PERIODS:
        if len(series) >= p + 2:
            # Previous completed higher-timeframe candle; avoids moving HTF EMA.
            result[p] = float(series.ewm(span=p, adjust=False).mean().iloc[-2])
    return result


def get_higher_timeframe_emas(ex, symbol, tf):
    # Request enough native bars for EMA200. Some exchanges do not expose 1M.
    try:
        bars = ex.fetch_ohlcv(symbol, timeframe=tf, limit=260)
        if bars and len(bars) >= 205:
            closes = pd.Series([float(x[4]) for x in bars])
            return ema_map(closes)
    except Exception as e:
        log.debug("%s %s native %s unavailable: %s", symbol, ex.id, tf, e)

    # Weekly fallback from daily candles. Monthly fallback is deliberately omitted:
    # 1D history usually does not cover the 200 months needed for EMA200(M).
    if tf == "1w":
        daily = ex.fetch_ohlcv(symbol, timeframe="1d", limit=1500)
        if daily and len(daily) >= 1000:
            d = pd.DataFrame(daily, columns=["ts", "open", "high", "low", "close", "volume"])
            d["date"] = pd.to_datetime(d["ts"], unit="ms", utc=True)
            weekly = d.set_index("date")["close"].resample("W-SUN").last().dropna()
            return ema_map(weekly)
    return {}


def atr_value(df, period=14):
    prev = df["close"].shift(1)
    tr = pd.concat([
        df["high"] - df["low"],
        (df["high"] - prev).abs(),
        (df["low"] - prev).abs()
    ], axis=1).max(axis=1)
    v = float(tr.rolling(period).mean().iloc[-2])
    return v if math.isfinite(v) and v > 0 else None


def analyze_impulse(df, weekly, monthly):
    # Use completed 15m candles for stable measurements.
    d = df.iloc[:-1].copy()
    if len(d) < 100:
        return None

    c, o, h, l, v = d["close"], d["open"], d["high"], d["low"], d["volume"]
    price = float(c.iloc[-1])
    if price <= 0:
        return None

    change_1h = (price / float(c.iloc[-5]) - 1) * 100
    change_4h = (price / float(c.iloc[-17]) - 1) * 100
    change_24h = (price / float(c.iloc[-97]) - 1) * 100

    vol_base = float(v.iloc[-21:-1].median())
    vol_ratio = float(v.iloc[-1] / vol_base) if vol_base > 0 else 0.0

    # Detect a prior quiet range followed by a breakout impulse.
    range_high = float(h.iloc[-33:-5].max())
    range_low = float(l.iloc[-33:-5].min())
    range_pct = (range_high / max(range_low, 1e-12) - 1) * 100
    breakout_up = price > range_high
    breakout_down = price < range_low

    atr = atr_value(d)
    if not atr:
        return None
    atr_pct = atr / price * 100
    candle_body = abs(float(c.iloc[-1] - o.iloc[-1]))
    body_atr = candle_body / atr

    # EMA clusters ahead of price: only levels in the direction of the impulse.
    higher = []
    for tf_name, mapping in (("W", weekly), ("M", monthly)):
        for period, level in mapping.items():
            if level > 0:
                higher.append((tf_name, period, level))
    above = sorted([x for x in higher if x[2] > price], key=lambda x: x[2])
    below = sorted([x for x in higher if x[2] < price], key=lambda x: x[2], reverse=True)

    # A pump warning is generated during the impulse, not after RSI oversold.
    pump_score = 0
    pump_reasons = []
    if change_4h >= PUMP_4H:
        pump_score += 2; pump_reasons.append(f"рост 4ч {change_4h:.1f}%")
    if vol_ratio >= VOL_SPIKE:
        pump_score += 1; pump_reasons.append(f"объём x{vol_ratio:.1f}")
    if range_pct <= 12 and breakout_up:
        pump_score += 1; pump_reasons.append("выход вверх из сжатого диапазона")
    if body_atr >= 1.5:
        pump_score += 1; pump_reasons.append(f"тело свечи {body_atr:.1f} ATR")
    if change_1h >= 4:
        pump_score += 1; pump_reasons.append(f"ускорение 1ч {change_1h:.1f}%")

    dump_score = 0
    dump_reasons = []
    if change_4h <= -DUMP_4H:
        dump_score += 2; dump_reasons.append(f"падение 4ч {change_4h:.1f}%")
    if vol_ratio >= VOL_SPIKE:
        dump_score += 1; dump_reasons.append(f"объём x{vol_ratio:.1f}")
    if range_pct <= 12 and breakout_down:
        dump_score += 1; dump_reasons.append("выход вниз из сжатого диапазона")
    if body_atr >= 1.5:
        dump_score += 1; dump_reasons.append(f"тело свечи {body_atr:.1f} ATR")
    if change_1h <= -4:
        dump_score += 1; dump_reasons.append(f"ускорение 1ч {change_1h:.1f}%")

    direction, score, reasons = None, 0, []
    if pump_score >= MIN_ANOMALY_SCORE and pump_score > dump_score:
        direction, score, reasons = "SHORT", pump_score, pump_reasons
    elif dump_score >= MIN_ANOMALY_SCORE and dump_score > pump_score:
        direction, score, reasons = "LONG", dump_score, dump_reasons
    else:
        return None

    # Projection: estimate a WATCH ZONE from recent impulse extension + nearby HTF EMA.
    # It is a planning band, not a claim that price must reverse there.
    if direction == "SHORT":
        impulse_extreme = float(h.iloc[-17:].max())
        projected = impulse_extreme + 0.5 * atr
        nearby = [x for x in above if x[2] >= price and x[2] <= impulse_extreme + 3 * atr]
        candidates = [projected] + [x[2] for x in nearby]
        zone_center = min(candidates, key=lambda x: abs(x - projected))
        zone_low, zone_high = zone_center - 0.35 * atr, zone_center + 0.35 * atr
    else:
        impulse_extreme = float(l.iloc[-17:].min())
        projected = impulse_extreme - 0.5 * atr
        nearby = [x for x in below if x[2] <= price and x[2] >= impulse_extreme - 3 * atr]
        candidates = [projected] + [x[2] for x in nearby]
        zone_center = min(candidates, key=lambda x: abs(x - projected))
        zone_low, zone_high = zone_center - 0.35 * atr, zone_center + 0.35 * atr

    # List nearby weekly/monthly EMA levels for context.
    levels = []
    for tf_name, period, level in sorted(higher, key=lambda x: abs(x[2] - price)):
        if abs(level / price - 1) <= 0.35:
            levels.append(f"EMA{period}({tf_name})={level:.8g}")

    return {
        "direction": direction, "score": score, "price": price,
        "change_1h": change_1h, "change_4h": change_4h,
        "change_24h": change_24h, "vol_ratio": vol_ratio,
        "atr": atr, "atr_pct": atr_pct, "zone_low": zone_low,
        "zone_high": zone_high, "levels": levels[:8],
        "reasons": reasons, "timestamp": int(d["ts"].iloc[-1])
    }


def fmt(x):
    return f"{float(x):.8g}"


def make_message(exchange_id, symbol, r):
    side = r["direction"]
    title = "АНОМАЛЬНЫЙ ПАМП — ИЩЕМ ВЕРШИНУ" if side == "SHORT" else "АНОМАЛЬНЫЙ ПРОЛИВ — ИЩЕМ ДНО"
    lines = [
        f"⚠️ <b>{title}</b>",
        f"<b>{exchange_id.upper()} | {symbol} | потенциальный {side}</b>",
        f"Цена: <code>{fmt(r['price'])}</code>",
        f"Изменение 1ч / 4ч / 24ч: {r['change_1h']:.1f}% / {r['change_4h']:.1f}% / {r['change_24h']:.1f}%",
        f"Объём к медиане: x{r['vol_ratio']:.2f}",
        f"ATR(15m): {r['atr_pct']:.2f}% цены",
        f"Оценка аномалии: {r['score']}/6",
        "Причины: " + ", ".join(r["reasons"]),
        "",
        f"<b>Предварительная зона наблюдения:</b>",
        f"<code>{fmt(r['zone_low'])} — {fmt(r['zone_high'])}</code>",
        "",
        "EMA старших ТФ рядом: " + (", ".join(r["levels"]) if r["levels"] else "рядом не обнаружены"),
        "",
        "Это раннее предупреждение, НЕ подтверждённый разворот и НЕ команда немедленно входить. Зона рассчитана ориентировочно; цена может пройти её без разворота."
    ]
    return "\n".join(lines)


def main():
    state = load_state()
    now = time.time()
    sent = 0

    for exchange_id in EXCHANGES:
        ex = None
        try:
            ex = make_exchange(exchange_id)
            symbols = list_symbols(ex)
            log.info("%s: %d USDT perpetual", exchange_id, len(symbols))
            if MAX_SYMBOLS > 0:
                symbols = symbols[:MAX_SYMBOLS]

            for i, symbol in enumerate(symbols, 1):
                try:
                    df = ohlcv_df(ex, symbol, SCAN_TF, SCAN_LIMIT)
                    if df is None:
                        continue
                    turnover = float((df["close"] * df["volume"]).iloc[-96:].sum())
                    if turnover < MIN_TURNOVER_24H:
                        continue

                    weekly = get_higher_timeframe_emas(ex, symbol, "1w")
                    monthly = get_higher_timeframe_emas(ex, symbol, "1M")
                    result = analyze_impulse(df, weekly, monthly)
                    if not result:
                        continue

                    key = f"{exchange_id}:{symbol}:{result['direction']}"
                    if now - float(state.get(key, 0)) < COOLDOWN_MIN * 60:
                        continue

                    send_telegram(make_message(exchange_id, symbol, result))
                    state[key] = now
                    sent += 1
                    log.info("Alert: %s %s %s", exchange_id, symbol, result["direction"])
                except (ccxt.NetworkError, ccxt.ExchangeError, requests.RequestException) as e:
                    log.warning("%s %s: %s", symbol, e)
                except Exception:
                    log.exception("Ошибка %s %s", exchange_id, symbol)

                if i % 30 == 0:
                    save_state(state)
                time.sleep(SLEEP)
        except Exception:
            log.exception("Биржа %s недоступна", exchange_id)
        finally:
            if ex:
                try:
                    ex.close()
                except Exception:
                    pass

    save_state(state)
    log.info("Сканирование завершено. Уведомлений: %d", sent)


if __name__ == "__main__":
    main()
