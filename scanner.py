import os
import time
import json
import math
import logging
from datetime import datetime, timezone

import ccxt
import numpy as np
import pandas as pd
import requests

# AI EMA SCANNER 4X
# Public market data only. No order placement and no API keys required.

EXCHANGES = ["mexc", "bitget", "bitunix", "bingx"]
TIMEFRAME = "15m"
OHLCV_LIMIT = 160
MAX_SYMBOLS_PER_EXCHANGE = int(os.getenv("MAX_SYMBOLS_PER_EXCHANGE", "0"))  # 0 = all
SLEEP_BETWEEN_SYMBOLS = float(os.getenv("SLEEP_BETWEEN_SYMBOLS", "0.15"))
COOLDOWN_MINUTES = int(os.getenv("COOLDOWN_MINUTES", "60"))
MIN_QUOTE_VOLUME_USDT = float(os.getenv("MIN_QUOTE_VOLUME_USDT", "100000"))
MIN_PUMP_4H_PCT = float(os.getenv("MIN_PUMP_4H_PCT", "8"))
MIN_DUMP_4H_PCT = float(os.getenv("MIN_DUMP_4H_PCT", "8"))
MIN_VOLUME_RATIO = float(os.getenv("MIN_VOLUME_RATIO", "2.0"))
MIN_WEEKLY_DEVIATION_PCT = float(os.getenv("MIN_WEEKLY_DEVIATION_PCT", "12"))
MIN_SCORE = int(os.getenv("MIN_SCORE", "5"))
STATE_FILE = "scanner_state.json"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)
log = logging.getLogger("AI_EMA_4X")


def telegram_send(message: str) -> None:
    token = os.getenv("BOT_TOKEN")
    chat_id = os.getenv("CHAT_ID")
    if not token or not chat_id:
        log.warning("BOT_TOKEN или CHAT_ID не заданы. Сообщение не отправлено.")
        return
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    response = requests.post(
        url,
        json={"chat_id": chat_id, "text": message, "parse_mode": "HTML",
              "disable_web_page_preview": True},
        timeout=20
    )
    response.raise_for_status()


def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def ema(series, period):
    return series.ewm(span=period, adjust=False).mean()


def rsi(series, period=14):
    delta = series.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / period, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / period, adjust=False).mean()
    rs = gain / loss.replace(0, np.nan)
    return 100 - (100 / (1 + rs))


def timeframe_ms(tf):
    return {"15m": 15 * 60 * 1000, "1w": 7 * 24 * 60 * 60 * 1000}[tf]


def make_exchange(exchange_id):
    cls = getattr(ccxt, exchange_id)
    return cls({
        "enableRateLimit": True,
        "timeout": 25000,
        "options": {"defaultType": "swap"},
    })


def get_usdt_perpetuals(exchange):
    markets = exchange.load_markets()
    symbols = []
    for symbol, market in markets.items():
        if not market.get("active", True):
            continue
        if not market.get("swap"):
            continue
        if market.get("quote") != "USDT":
            continue
        if market.get("settle") not in (None, "USDT"):
            continue
        symbols.append(symbol)
    return sorted(set(symbols))


def fetch_frame(exchange, symbol, timeframe=TIMEFRAME, limit=OHLCV_LIMIT):
    rows = exchange.fetch_ohlcv(symbol, timeframe=timeframe, limit=limit)
    if not rows or len(rows) < 50:
        return None
    df = pd.DataFrame(rows, columns=["timestamp", "open", "high", "low", "close", "volume"])
    for col in ["open", "high", "low", "close", "volume"]:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df.dropna()
    return df if len(df) >= 50 else None


def fetch_weekly_ema(exchange, symbol):
    # Prefer native weekly candles. Fallback: aggregate daily candles into weeks.
    try:
        weekly = exchange.fetch_ohlcv(symbol, timeframe="1w", limit=45)
        if weekly and len(weekly) >= 29:
            closes = pd.Series([float(x[4]) for x in weekly])
            return float(ema(closes, 28).iloc[-2])
    except Exception as exc:
        log.debug("%s weekly candles unavailable: %s", symbol, exc)

    daily = exchange.fetch_ohlcv(symbol, timeframe="1d", limit=240)
    if not daily or len(daily) < 200:
        return None
    d = pd.DataFrame(daily, columns=["timestamp", "open", "high", "low", "close", "volume"])
    d["date"] = pd.to_datetime(d["timestamp"], unit="ms", utc=True)
    d = d.set_index("date")
    weekly = d["close"].resample("W-SUN").last().dropna()
    if len(weekly) < 29:
        return None
    # Use the last fully completed weekly bar to avoid a moving EMA.
    return float(ema(weekly, 28).iloc[-2])


def analyze(df, weekly_ema):
    # The latest 15m candle is intentionally included for early detection.
    close = df["close"]
    high = df["high"]
    low = df["low"]
    volume = df["volume"]

    price = float(close.iloc[-1])
    if price <= 0:
        return None

    # 4h change = 16 x 15m candles; compare with close 16 bars ago.
    change_4h = (price / float(close.iloc[-17]) - 1) * 100
    change_1h = (price / float(close.iloc[-5]) - 1) * 100
    avg_vol = float(volume.iloc[-21:-1].mean())
    vol_ratio = float(volume.iloc[-1] / avg_vol) if avg_vol > 0 else 0
    atr_series = pd.concat([
        high - low,
        (high - close.shift()).abs(),
        (low - close.shift()).abs()
    ], axis=1).max(axis=1)
    atr = float(atr_series.rolling(14).mean().iloc[-1])
    if not math.isfinite(atr) or atr <= 0:
        return None

    deviation = (price / weekly_ema - 1) * 100 if weekly_ema else 0
    rsi_now = float(rsi(close).iloc[-1])
    candle_range = max(float(high.iloc[-1] - low.iloc[-1]), 1e-12)
    upper_wick = float(high.iloc[-1] - max(df["open"].iloc[-1], close.iloc[-1]))
    lower_wick = float(min(df["open"].iloc[-1], close.iloc[-1]) - low.iloc[-1])
    upper_wick_ratio = upper_wick / candle_range
    lower_wick_ratio = lower_wick / candle_range

    # Score is a setup-quality filter, not a probability.
    short_score = 0
    short_reasons = []
    if change_4h >= MIN_PUMP_4H_PCT:
        short_score += 2; short_reasons.append(f"рост за 4ч {change_4h:.1f}%")
    if vol_ratio >= MIN_VOLUME_RATIO:
        short_score += 1; short_reasons.append(f"объём x{vol_ratio:.1f}")
    if deviation >= MIN_WEEKLY_DEVIATION_PCT:
        short_score += 2; short_reasons.append(f"выше EMA28(W) на {deviation:.1f}%")
    if rsi_now >= 75:
        short_score += 1; short_reasons.append(f"RSI {rsi_now:.0f}")
    if upper_wick_ratio >= 0.35:
        short_score += 1; short_reasons.append("верхняя тень свечи")

    long_score = 0
    long_reasons = []
    if change_4h <= -MIN_DUMP_4H_PCT:
        long_score += 2; long_reasons.append(f"падение за 4ч {change_4h:.1f}%")
    if vol_ratio >= MIN_VOLUME_RATIO:
        long_score += 1; long_reasons.append(f"объём x{vol_ratio:.1f}")
    if deviation <= -MIN_WEEKLY_DEVIATION_PCT:
        long_score += 2; long_reasons.append(f"ниже EMA28(W) на {abs(deviation):.1f}%")
    if rsi_now <= 25:
        long_score += 1; long_reasons.append(f"RSI {rsi_now:.0f}")
    if lower_wick_ratio >= 0.35:
        long_score += 1; long_reasons.append("нижняя тень свечи")

    direction = None
    score = 0
    reasons = []
    if short_score >= MIN_SCORE and short_score > long_score:
        direction, score, reasons = "SHORT", short_score, short_reasons
    elif long_score >= MIN_SCORE and long_score > short_score:
        direction, score, reasons = "LONG", long_score, long_reasons

    # Early warning threshold is deliberately lower than trade-signal threshold.
    warning = None
    if direction is None:
        if change_4h >= MIN_PUMP_4H_PCT * 0.65 and (vol_ratio >= 1.5 or deviation >= MIN_WEEKLY_DEVIATION_PCT * 0.7):
            warning = ("SHORT", short_reasons or ["формируется аномальный памп"])
        elif change_4h <= -MIN_DUMP_4H_PCT * 0.65 and (vol_ratio >= 1.5 or deviation <= -MIN_WEEKLY_DEVIATION_PCT * 0.7):
            warning = ("LONG", long_reasons or ["формируется аномальный пролив"])

    if direction:
        # Projected limit zone: 0.5 ATR beyond current price.
        # This is a candidate level, not a prediction that the exact top/bottom is known.
        entry = price + 0.5 * atr if direction == "SHORT" else price - 0.5 * atr
        stop = entry + 1.2 * atr if direction == "SHORT" else entry - 1.2 * atr
        risk = abs(stop - entry)
        # First target uses 2R; weekly EMA is a farther context target.
        tp1 = entry - 2 * risk if direction == "SHORT" else entry + 2 * risk
        tp2 = weekly_ema if weekly_ema and ((direction == "SHORT" and weekly_ema < entry) or
                                           (direction == "LONG" and weekly_ema > entry)) else tp1
        return {
            "type": "SIGNAL", "direction": direction, "score": score,
            "price": price, "entry": entry, "stop": stop, "tp1": tp1, "tp2": tp2,
            "weekly_ema": weekly_ema, "deviation": deviation,
            "change_4h": change_4h, "change_1h": change_1h,
            "vol_ratio": vol_ratio, "rsi": rsi_now, "atr": atr, "reasons": reasons,
            "candle_ts": int(df["timestamp"].iloc[-1])
        }

    if warning:
        return {
            "type": "WARNING", "direction": warning[0], "score": max(short_score, long_score),
            "price": price, "weekly_ema": weekly_ema, "deviation": deviation,
            "change_4h": change_4h, "change_1h": change_1h,
            "vol_ratio": vol_ratio, "rsi": rsi_now, "atr": atr,
            "reasons": warning[1], "candle_ts": int(df["timestamp"].iloc[-1])
        }
    return None


def fmt(value):
    if value is None or not math.isfinite(float(value)):
        return "н/д"
    return f"{value:.8g}"


def build_message(exchange_id, symbol, result):
    title = "РАННЕЕ ПРЕДУПРЕЖДЕНИЕ" if result["type"] == "WARNING" else "ТОРГОВЫЙ СИГНАЛ"
    emoji = "⚠️" if result["type"] == "WARNING" else "🎯"
    lines = [
        f"{emoji} <b>{title}</b>",
        f"<b>{exchange_id.upper()} | {symbol} | {result['direction']}</b>",
        f"Цена сейчас: <code>{fmt(result['price'])}</code>",
        f"Изменение за 4ч: {result['change_4h']:.2f}%",
        f"Объём к среднему: x{result['vol_ratio']:.2f}",
        f"Отклонение от EMA28(W): {result['deviation']:.2f}%",
        f"RSI(14): {result['rsi']:.1f}",
        f"Оценка условий: {result['score']}/7",
        "Причины: " + ", ".join(result["reasons"])
    ]
    if result["type"] == "SIGNAL":
        lines += [
            "",
            f"Лимитный вход (кандидат): <code>{fmt(result['entry'])}</code>",
            f"Stop Loss: <code>{fmt(result['stop'])}</code>",
            f"TP1 (2R): <code>{fmt(result['tp1'])}</code>",
            f"TP2 (EMA28 W, если по направлению): <code>{fmt(result['tp2'])}</code>",
            "",
            "⚠️ Уровни расчётные. Лимитка не гарантирует исполнение; проверь спред, ликвидность и риск."
        ]
    else:
        lines += ["", "Зона входа ещё не подтверждена. Следи за продолжением импульса и реакцией цены."]
    return "\n".join(lines)


def main():
    state = load_state()
    now = time.time()
    cooldown = COOLDOWN_MINUTES * 60
    sent = 0

    for exchange_id in EXCHANGES:
        exchange = None
        try:
            exchange = make_exchange(exchange_id)
            symbols = get_usdt_perpetuals(exchange)
            log.info("%s: найдено %d USDT perpetual рынков", exchange_id, len(symbols))
            if MAX_SYMBOLS_PER_EXCHANGE > 0:
                symbols = symbols[:MAX_SYMBOLS_PER_EXCHANGE]

            for index, symbol in enumerate(symbols, 1):
                try:
                    df = fetch_frame(exchange, symbol)
                    if df is None:
                        continue

                    # Cheap liquidity check from recent candle turnover.
                    quote_turnover = float((df["close"] * df["volume"]).iloc[-4:].sum())
                    if quote_turnover < MIN_QUOTE_VOLUME_USDT / 4:
                        continue

                    weekly_ema = fetch_weekly_ema(exchange, symbol)
                    if not weekly_ema or weekly_ema <= 0:
                        continue

                    result = analyze(df, weekly_ema)
                    if not result:
                        continue

                    key = f"{exchange_id}:{symbol}:{result['type']}:{result['direction']}"
                    last_sent = float(state.get(key, 0))
                    if now - last_sent < cooldown:
                        continue

                    telegram_send(build_message(exchange_id, symbol, result))
                    state[key] = now
                    sent += 1
                    log.info("Отправлен %s %s %s", exchange_id, symbol, result["type"])
                except (ccxt.NetworkError, ccxt.ExchangeError, requests.RequestException) as exc:
                    log.warning("%s %s: %s", exchange_id, symbol, exc)
                except Exception:
                    log.exception("Ошибка анализа %s %s", exchange_id, symbol)

                if index % 25 == 0:
                    save_state(state)
                time.sleep(SLEEP_BETWEEN_SYMBOLS)

        except Exception:
            log.exception("Не удалось обработать биржу %s", exchange_id)
        finally:
            if exchange:
                try:
                    exchange.close()
                except Exception:
                    pass

    save_state(state)
    log.info("Готово. Отправлено сообщений: %d", sent)


if __name__ == "__main__":
    main()
