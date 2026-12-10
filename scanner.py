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
# НАСТРОЙКИ (Более частые сигналы)
# ==========================================
MIN_VOLUME_USDT = 5_000_000  
MIN_24H_CHANGE = 10.0        # Снизили до 10%, чтобы ловить больше лидеров
MAX_SIGNALS_PER_RUN = 5      # Увеличили до 5 сигналов за раз

def send_telegram_photo(photo_path, caption):
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendPhoto"
    try:
        with open(photo_path, 'rb') as photo:
            requests.post(url, files={'photo': photo}, data={'chat_id': CHAT_ID, 'caption': caption, 'parse_mode': 'HTML'}, headers=HEADERS, timeout=15)
    except Exception as e: print(f"TG photo error: {e}")

# ==========================================
# ИНДИКАТОРЫ
# ==========================================
def calculate_oscillators(df):
    # RSI
    delta = df['close'].diff()
    gain = (delta.where(delta > 0, 0)).rolling(window=14).mean()
    loss = (-delta.where(delta < 0, 0)).rolling(window=14).mean()
    rs = gain / (loss + 1e-9)
    df['rsi'] = 100 - (100 / (1 + rs))
    
    # Stochastic
    low14 = df['low'].rolling(window=14).min()
    high14 = df['high'].rolling(window=14).max()
    df['stoch_k'] = 100 * (df['close'] - low14) / (high14 - low14 + 1e-9)
    return df

# ==========================================
# ПОИСК ЦЕЛЕЙ (Куда упадет)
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
                        # Ищем цели не дальше 8% (чтобы можно было забрать быстро)
                        if 1.0 <= diff_pct <= 8.0: 
                            emas[f"{tf_name} EMA {span}"] = {'val': val, 'diff': diff_pct}
            time.sleep(0.1)
        except: pass
    return dict(sorted(emas.items(), key=lambda item: item[1]['diff']))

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
        
        # 🚨 ЛОВИМ РАННЕЕ ЗАМЕДЛЕНИЕ (Слабость покупателей)
        # 1. RSI и Stoch в зоне перегрева (но не на самом пике)
        is_overbought = rsi > 70 and stoch_k > 80
        
        # 2. Длинный верхний фитиль (цена росла, но ее продавили вниз)
        candle_body = abs(last['close'] - last['open'])
        upper_wick = last['high'] - max(last['close'], last['open'])
        has_long_wick = upper_wick > (candle_body * 1.5) and upper_wick > (current_price * 0.005)
        
        # 3. Текущая свеча закрылась ниже открытия (красная) ИЛИ имеет длинный фитиль
        is_weak = (last['close'] < last['open']) or has_long_wick

        if is_overbought and is_weak:
            
            targets = get_target_emas(sym, ex, current_price)
            if not targets: continue

            target_text = ""
            for i, (name, data) in enumerate(targets.items()):
                if i >= 3: break
                target_text += f"├ <b>{name}:</b> <code>{data['val']:.4f}</code> (-{data['diff']:.1f}%)\n"

            chart_file = f"{sym}_early_dump.png"
            df_plot = df.tail(100).copy()
            df_plot.set_index('time', inplace=True)
            
            apds = [
                mpf.make_addplot(df_plot['rsi'], panel=2, color='purple', ylabel='RSI'),
                mpf.make_addplot(df_plot['stoch_k'], panel=3, color='blue', ylabel='Stoch')
            ]
            
            mpf.plot(
                df_plot, type='candle', style='yahoo', volume=True, addplot=apds, 
                savefig=chart_file, title=f"{sym} 15m | EARLY DUMP WARNING", tight_layout=True
            )

            text = f"⚠️ <b>РАННЕЕ ПАДЕНИЕ (Лидер выдыхается)</b>\n"
            text += f"🏦 <b>{ex}</b> | 🪙 <b>{sym.split('_')[0]}</b>\n\n"
            text += f"🔥 <b>Рост 24ч: {change24h:+.1f}%</b>\n"
            text += f"💰 Текущая цена: <code>{current_price:.4f}</code>\n\n"
            text += f"🌡 <b>Индикаторы:</b>\n"
            text += f"├ RSI: <b>{rsi:.1f}</b> (Перегрев)\n"
            text += f"└ Stoch: <b>{stoch_k:.1f}</b> (Перегрев)\n\n"
            text += f"🕯 <b>Паттерн:</b> {'Длинный фитиль (Сопротивление)' if has_long_wick else 'Красная свеча (Слабость)'}\n\n"
            text += f"🎯 <b>Ближайшие цели:</b>\n{target_text}\n"
            text += f"<i>👆 Цена перестала расти. Жди слива к EMA!</i>"

            send_telegram_photo(chart_file, text)
            if os.path.exists(chart_file): os.remove(chart_file)
            found += 1
            time.sleep(1)

if __name__ == "__main__":
    main()
