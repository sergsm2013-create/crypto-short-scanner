import os
import requests
import pandas as pd
import mplfinance as mpf
import sys
import time

BOT_TOKEN = os.environ.get("BOT_TOKEN")
CHAT_ID = os.environ.get("CHAT_ID")

HEADERS = {'User-Agent': 'Mozilla/5.0'}

# ==========================================
# НАСТРОЙКИ БОТА
# ==========================================
MIN_VOLUME_USDT = 5_000_000  
MIN_24H_CHANGE = 15.0        
MAX_SIGNALS_PER_RUN = 3      

def send_telegram_text(text):
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    try:
        requests.post(url, data={'chat_id': CHAT_ID, 'text': text, 'parse_mode': 'HTML'}, headers=HEADERS, timeout=10)
    except Exception as e: 
        print(f"TG text error: {e}")

def send_telegram_photo(photo_path, caption):
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendPhoto"
    try:
        with open(photo_path, 'rb') as photo:
            requests.post(url, files={'photo': photo}, data={'chat_id': CHAT_ID, 'caption': caption, 'parse_mode': 'HTML'}, headers=HEADERS, timeout=15)
    except Exception as e: 
        print(f"TG photo error: {e}")

# ==========================================
# 🛑 ГЛОБАЛЬНЫЙ ФИЛЬТР: ТРЕНД БИТКОИНА
# ==========================================
def get_btc_trend():
    """Смотрит на дневной график BTC. Если цена выше EMA 50 - рынок бычий."""
    try:
        # Берем дневные свечи BTC с MEXC
        url = "https://contract.mexc.com/api/v1/contract/kline/BTC_USDT?interval=Day1"
        res = requests.get(url, headers=HEADERS, timeout=10).json()
        
        if not res.get('success'): return "UNKNOWN"
        
        closes = [float(c) for c in res['data']['close']]
        df = pd.DataFrame({'close': closes})
        
        # Считаем EMA 50 на дневке
        ema50 = df['close'].ewm(span=50, adjust=False).mean().iloc[-1]
        current_price = closes[-1]
        
        if current_price > ema50:
            return "BULLISH"
        else:
            return "BEARISH"
    except Exception as e:
        print(f"Ошибка BTC фильтра: {e}")
        return "UNKNOWN"

# ==========================================
# ИНДИКАТОРЫ (RSI + STOCHASTIC)
# ==========================================
def calculate_oscillators(df):
    delta = df['close'].diff()
    gain = (delta.where(delta > 0, 0)).rolling(window=14).mean()
    loss = (-delta.where(delta < 0, 0)).rolling(window=14).mean()
    rs = gain / (loss + 1e-9)
    df['rsi'] = 100 - (100 / (1 + rs))
    
    low14 = df['low'].rolling(window=14).min()
    high14 = df['high'].rolling(window=14).max()
    df['stoch_k'] = 100 * (df['close'] - low14) / (high14 - low14 + 1e-9)
    df['stoch_d'] = df['stoch_k'].rolling(window=3).mean()
    return df

# ==========================================
# ПОИСК ЦЕЛЕЙ (EMA СНИЗУ ДЛЯ ТЕЙКА)
# ==========================================
def get_target_emas(sym, exchange, current_price):
    emas = {}
    timeframes = {"MEXC": [("Min60", "1H"), ("Min15", "15m")], "Bitget": [("1H", "1H"), ("15m", "15m")]}
    
    for tf, tf_name in timeframes[exchange]:
        try:
            if exchange == 'MEXC':
                res = requests.get(f"https://contract.mexc.com/api/v1/contract/kline/{sym}?interval={tf}", headers=HEADERS, timeout=3).json()
                if res.get('success') and 'close' in res['data']: 
                    df = pd.DataFrame({'close': res['data']['close']})
                else: continue
            elif exchange == 'Bitget':
                res = requests.get(f"https://api.bitget.com/api/v2/mix/market/candles?symbol={sym}&productType=USDT-FUTURES&granularity={tf}&limit=200", headers=HEADERS, timeout=3).json()
                if res.get('code') == '00000' and res.get('data'):
                    df = pd.DataFrame(res['data'], columns=['time', 'open', 'high', 'low', 'close', 'volume', 'turnover'])
                    df['close'] = df['close'].astype(float)
                else: continue

            for span in [7, 14, 28, 50, 100]:
                if len(df) >= span:
                    val = df['close'].ewm(span=span, adjust=False).mean().iloc[-1]
                    if val < current_price:
                        diff_pct = ((current_price - val) / current_price) * 100
                        if diff_pct <= 4.0: 
                            emas[f"{tf_name} EMA {span}"] = {'val': val, 'diff': diff_pct}
            time.sleep(0.1)
        except: pass
    return emas

def get_15m_data(sym, exchange):
    try:
        if exchange == 'MEXC':
            res = requests.get(f"https://contract.mexc.com/api/v1/contract/kline/{sym}?interval=Min15", headers=HEADERS, timeout=3).json()
            if res.get('success'):
                data = res['data']
                return pd.DataFrame({'time': pd.to_datetime(data['time'], unit='s'), 'open': data['open'], 'high': data['high'], 'low': data['low'], 'close': data['close'], 'volume': data['vol']})
        elif exchange == 'Bitget':
            res = requests.get(f"https://api.bitget.com/api/v2/mix/market/candles?symbol={sym}&productType=USDT-FUTURES&granularity=15m&limit=200", headers=HEADERS, timeout=3).json()
            if res.get('code') == '00000':
                data = res['data']
                df = pd.DataFrame(data, columns=['time', 'open', 'high', 'low', 'close', 'volume', 'turnover'])
                df = df.iloc[::-1]
                df['time'] = pd.to_datetime(df['time'].astype(float), unit='ms')
                for col in ['open', 'high', 'low', 'close', 'volume']: df[col] = df[col].astype(float)
                return df
    except: pass
    return None

def get_top_gainers():
    coins = []
    try:
        res = requests.get("https://contract.mexc.com/api/v1/contract/ticker", headers=HEADERS, timeout=10).json()
        if res.get('success'):
            for c in res['data']:
                if c['symbol'].endswith('_USDT'):
                    vol = float(c.get('amount24', 0))
                    change24h = float(c.get('riseFallRate', 0)) * 100
                    if vol > MIN_VOLUME_USDT and change24h >= MIN_24H_CHANGE:
                        coins.append({'ex': 'MEXC', 'sym': c['symbol'], 'price': float(c['lastPrice']), 'change24h': change24h})
    except: pass
    try:
        res = requests.get("https://api.bitget.com/api/v2/mix/market/tickers?productType=USDT-FUTURES", headers=HEADERS, timeout=10).json()
        if res.get('code') == '00000':
            for c in res['data']:
                if c['symbol'].endswith("USDT"):
                    vol = float(c.get('usdtVolume', 0))
                    change24h = float(c.get('change24h', 0)) * 100
                    if vol > MIN_VOLUME_USDT and change24h >= MIN_24H_CHANGE:
                        coins.append({'ex': 'Bitget', 'sym': c['symbol'], 'price': float(c['lastPr']), 'change24h': change24h})
    except: pass
    return sorted(coins, key=lambda x: x['change24h'], reverse=True)

def main():
    if not BOT_TOKEN or not CHAT_ID: sys.exit(1)
    
    # 🛑 1. ПРОВЕРКА ТРЕНДА BTC
    btc_trend = get_btc_trend()
    print(f"Глобальный тренд BTC: {btc_trend}")
    
    # Если BTC растет, мы не шортим альты
    if btc_trend == "BULLISH":
        print("Бот остановлен: Рынок бычий (BTC выше EMA 50 на дневке). Шорты запрещены!")
        # Раскомментируйте, если хотите получать уведомление
        # send_telegram_text("🛑 <b>Сканер остановлен</b>\nBTC растет. Шортить альткоины сейчас опасно.")
        return

    top_coins = get_top_gainers()
    found = 0
    
    for coin in top_coins:
        if found >= MAX_SIGNALS_PER_RUN: break
            
        sym, ex, current_price, change24h = coin['sym'], coin['ex'], coin['price'], coin['change24h']
        df = get_15m_data(sym, ex)
        if df is None or len(df) < 30: continue
        
        df = calculate_oscillators(df)
        last = df.iloc[-1]
        prev = df.iloc[-2]
        
        rsi = last['rsi']
        stoch_k = last['stoch_k']
        
        # Ловим истощение (перекупленность + первая красная свеча)
        is_overbought = rsi > 75 and stoch_k > 85
        is_red_candle = last['close'] < last['open']
        prev_was_green = prev['close'] > prev['open']

        if is_overbought and is_red_candle and prev_was_green:
            
            targets = get_target_emas(sym, ex, current_price)
            target_text = ""
            if targets:
                sorted_targets = sorted(targets.items(), key=lambda x: x[1]['diff'])
                for name, data in sorted_targets[:2]:
                    target_text += f"├ <b>{name}:</b> <code>{data['val']:.4f}</code> (-{data['diff']:.1f}%)\n"
            else:
                target_text = "⚠️ <i>Ближайших EMA снизу нет.</i>"

            chart_file = f"{sym}_top.png"
            df_plot = df.tail(100).copy()
            df_plot.set_index('time', inplace=True)
            
            apds = [
                mpf.make_addplot(df_plot['rsi'], panel=2, color='purple', ylabel='RSI'),
                mpf.make_addplot(df_plot['stoch_k'], panel=3, color='blue', ylabel='Stoch')
            ]
            
            mpf.plot(
                df_plot, type='candle', style='yahoo', volume=True, addplot=apds, 
                savefig=chart_file, title=f"{sym} 15m | TOP EXHAUSTION (BTC: {btc_trend})", tight_layout=True
            )

            text = f"🏆 <b>ЛИДЕР РОСТА: ИСТОЩЕНИЕ!</b>\n"
            text += f"🏦 <b>{ex}</b> | 🪙 <b>{sym.split('_')[0]}</b>\n\n"
            text += f"🔥 <b>Рост 24ч: {change24h:+.1f}%</b>\n"
            text += f"💰 Текущая цена: <code>{current_price:.4f}</code>\n\n"
            text += f"🌡 <b>Индикаторы:</b>\n"
            text += f"├ RSI: <b>{rsi:.1f}</b> 🔥\n"
            text += f"└ Stoch: <b>{stoch_k:.1f}</b> 🔥\n\n"
            text += f"🎯 <b>Цели (Куда упадет):</b>\n{target_text}\n"
            text += f"<i>👆 BTC в медвежьем тренде, значит шорт безопасен.</i>"

            send_telegram_photo(chart_file, text)
            if os.path.exists(chart_file): os.remove(chart_file)
            found += 1
            time.sleep(1)

if __name__ == "__main__":
    main()
