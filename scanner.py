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
MIN_VOLUME_USDT = 3_000_000  # Снизили до 3 млн, чтобы охватить больше монет
MIN_24H_GROWTH = 10.0        # Для лидеров роста (от 10%)
MAX_24H_DROP = -5.0          # Для падающих монет (упали от -5%)
MAX_SIGNALS_PER_RUN = 5

def send_telegram_text(text):
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    try:
        requests.post(url, data={'chat_id': CHAT_ID, 'text': text, 'parse_mode': 'HTML'}, headers=HEADERS, timeout=10)
    except Exception as e: print(f"TG text error: {e}")

def send_telegram_photo(photo_path, caption):
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendPhoto"
    try:
        with open(photo_path, 'rb') as photo:
            requests.post(url, files={'photo': photo}, data={'chat_id': CHAT_ID, 'caption': caption, 'parse_mode': 'HTML'}, headers=HEADERS, timeout=15)
    except Exception as e: print(f"TG photo error: {e}")

# ==========================================
# ИНДИКАТОРЫ (RSI + STOCHASTIC + EMA20)
# ==========================================
def calculate_indicators(df):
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
    
    # EMA 20
    df['ema20'] = df['close'].ewm(span=20, adjust=False).mean()
    
    return df

# ==========================================
# ПОИСК ЦЕЛЕЙ СНИЗУ (1H и 15m) ДЛЯ ВСЕХ БИРЖ
# ==========================================
def get_target_emas(sym, exchange, current_price):
    emas = {}
    
    if exchange == 'MEXC':
        timeframes = [("Min60", "1H"), ("Min15", "15m")]
    elif exchange == 'Bitget':
        timeframes = [("1H", "1H"), ("15m", "15m")]
    elif exchange == 'Bitunix':
        timeframes = [("1h", "1H"), ("15m", "15m")]
    else:
        return emas

    for tf, tf_name in timeframes:
        try:
            if exchange == 'MEXC':
                res = requests.get(f"https://contract.mexc.com/api/v1/contract/kline/{sym}?interval={tf}", headers=HEADERS, timeout=3).json()
                if not res.get('success'): continue
                closes = [float(c) for c in res['data']['close']]
            elif exchange == 'Bitget':
                res = requests.get(f"https://api.bitget.com/api/v2/mix/market/candles?symbol={sym}&productType=USDT-FUTURES&granularity={tf}&limit=200", headers=HEADERS, timeout=3).json()
                if res.get('code') != '00000': continue
                closes = [float(c[4]) for c in res['data']]
            elif exchange == 'Bitunix':
                res = requests.get(f"https://fapi.bitunix.com/api/v1/futures/market/kline?symbol={sym}&interval={tf}&limit=200", headers=HEADERS, timeout=3).json()
                if res.get('code') != 0: continue
                closes = [float(item['close']) for item in res['data']]
            else:
                continue

            df = pd.DataFrame({'close': closes})
            if len(df) < 50: continue

            for span in [7, 14, 28, 50, 100]:
                if len(df) >= span:
                    val = df['close'].ewm(span=span, adjust=False).mean().iloc[-1]
                    if val < current_price:
                        diff_pct = ((current_price - val) / current_price) * 100
                        if 1.0 <= diff_pct <= 8.0: 
                            emas[f"{tf_name} EMA {span}"] = {'val': val, 'diff': diff_pct}
            time.sleep(0.1)
        except Exception as e:
            print(f"Error getting targets for {exchange} {sym}: {e}")
            pass
    return dict(sorted(emas.items(), key=lambda item: item[1]['diff']))

# ==========================================
# СБОР 15M ДАННЫХ ДЛЯ ВСЕХ БИРЖ
# ==========================================
def get_15m_data(sym, exchange):
    try:
        if exchange == 'MEXC':
            res = requests.get(f"https://contract.mexc.com/api/v1/contract/kline/{sym}?interval=Min15", headers=HEADERS, timeout=3).json()
            if not res.get('success'): return None
            data = res['data']
            return pd.DataFrame({'time': pd.to_datetime(data['time'], unit='s'), 'open': data['open'], 'high': data['high'], 'low': data['low'], 'close': data['close'], 'volume': data['vol']})
        
        elif exchange == 'Bitget':
            res = requests.get(f"https://api.bitget.com/api/v2/mix/market/candles?symbol={sym}&productType=USDT-FUTURES&granularity=15m&limit=200", headers=HEADERS, timeout=3).json()
            if res.get('code') != '00000': return None
            data = res['data']
            df = pd.DataFrame(data, columns=['time', 'open', 'high', 'low', 'close', 'volume', 'turnover'])
            df = df.iloc[::-1]
            df['time'] = pd.to_datetime(df['time'].astype(float), unit='ms')
            for col in ['open', 'high', 'low', 'close', 'volume']: df[col] = df[col].astype(float)
            return df
        
        elif exchange == 'Bitunix':
            res = requests.get(f"https://fapi.bitunix.com/api/v1/futures/market/kline?symbol={sym}&interval=15m&limit=200", headers=HEADERS, timeout=3).json()
            if res.get('code') != 0: return None
            data = res['data']
            df = pd.DataFrame(data)
            df['time'] = pd.to_datetime(df['time'].astype(int), unit='ms')
            for col in ['open', 'high', 'low', 'close']: df[col] = df[col].astype(float)
            df['volume'] = df['baseVol'].astype(float) # Берем объем в базовой валюте
            return df[['time', 'open', 'high', 'low', 'close', 'volume']]
            
    except Exception as e:
        print(f"Error fetching 15m data for {exchange} {sym}: {e}")
        pass
    return None

# ==========================================
# СБОР ВСЕХ МОНЕТ (ЛИДЕРЫ + ПАДАЮЩИЕ) С 3 БИРЖ
# ==========================================
def get_all_volatile_coins():
    coins = []
    
    # --- MEXC ---
    try:
        res = requests.get("https://contract.mexc.com/api/v1/contract/ticker", headers=HEADERS, timeout=10).json()
        if res.get('success'):
            for c in res['data']:
                if c['symbol'].endswith('_USDT'):
                    vol = float(c.get('amount24', 0))
                    change = float(c.get('riseFallRate', 0)) * 100
                    if vol > MIN_VOLUME_USDT and (change >= MIN_24H_GROWTH or change <= MAX_24H_DROP):
                        coins.append({'ex': 'MEXC', 'sym': c['symbol'], 'price': float(c['lastPrice']), 'change24h': change})
    except: pass
    
    # --- BITGET ---
    try:
        res = requests.get("https://api.bitget.com/api/v2/mix/market/tickers?productType=USDT-FUTURES", headers=HEADERS, timeout=10).json()
        if res.get('code') == '00000':
            for c in res['data']:
                if c['symbol'].endswith("USDT"):
                    vol = float(c.get('usdtVolume', 0))
                    change = float(c.get('change24h', 0)) * 100
                    if vol > MIN_VOLUME_USDT and (change >= MIN_24H_GROWTH or change <= MAX_24H_DROP):
                        coins.append({'ex': 'Bitget', 'sym': c['symbol'], 'price': float(c['lastPr']), 'change24h': change})
    except: pass

    # --- BITUNIX ---
    try:
        res = requests.get("https://fapi.bitunix.com/api/v1/futures/market/tickers", headers=HEADERS, timeout=10).json()
        if res.get('code') == 0:
            for c in res['data']:
                sym = c.get('symbol', '')
                if sym.endswith("USDT"):
                    vol = float(c.get('quoteVol', 0))
                    last_price = float(c.get('lastPrice', 0))
                    open_price = float(c.get('open', 0))
                    if open_price > 0:
                        change = ((last_price - open_price) / open_price) * 100
                        if vol > MIN_VOLUME_USDT and (change >= MIN_24H_GROWTH or change <= MAX_24H_DROP):
                            coins.append({'ex': 'Bitunix', 'sym': sym, 'price': last_price, 'change24h': change})
    except Exception as e:
        print(f"Error fetching Bitunix tickers: {e}")

    return sorted(coins, key=lambda x: abs(x['change24h']), reverse=True)

def main():
    if not BOT_TOKEN or not CHAT_ID: sys.exit(1)
    
    all_coins = get_all_volatile_coins()
    print(f"Найдено волатильных монет: {len(all_coins)}")
    
    found = 0
    
    for coin in all_coins:
        if found >= MAX_SIGNALS_PER_RUN: break
            
        sym, ex, current_price, change24h = coin['sym'], coin['ex'], coin['price'], coin['change24h']
        df = get_15m_data(sym, ex)
        if df is None or len(df) < 30: continue
        
        df = calculate_indicators(df)
        last = df.iloc[-1]
        
        rsi = last['rsi']
        stoch_k = last['stoch_k']
        ema20 = last['ema20']
        
        current_impulse = ((current_price - last['open']) / last['open']) * 100
        
        is_signal = False
        signal_type = ""
        
        # 1. ЛИДЕР РОСТА (ПЕРЕГРЕВ)
        if change24h >= MIN_24H_GROWTH:
            if (rsi > 70 and stoch_k > 80) and (last['close'] < last['open']):
                is_signal = True
                signal_type = "ЛИДЕР РОСТА (Разворот)"
                
        # 2. ПАДАЮЩАЯ МОНЕТА (ИМПУЛЬСНЫЙ СЛИВ)
        elif change24h <= MAX_24H_DROP:
            if current_impulse <= -1.5 and current_price < ema20:
                is_signal = True
                signal_type = "ИМПУЛЬСНЫЙ СЛИВ (Продолжение)"

        if is_signal:
            targets = get_target_emas(sym, ex, current_price)
            if not targets: continue

            target_text = ""
            for i, (name, data) in enumerate(targets.items()):
                if i >= 3: break
                target_text += f"├ <b>{name}:</b> <code>{data['val']:.4f}</code> (-{data['diff']:.1f}%)\n"

            chart_file = f"{sym}_dump.png"
            df_plot = df.tail(100).copy()
            df_plot.set_index('time', inplace=True)
            
            apds = [
                mpf.make_addplot(df_plot['rsi'], panel=2, color='purple', ylabel='RSI'),
                mpf.make_addplot(df_plot['stoch_k'], panel=3, color='blue', ylabel='Stoch'),
                mpf.make_addplot(df_plot['ema20'], panel=0, color='orange', width=1)
            ]
            
            mpf.plot(
                df_plot, type='candle', style='yahoo', volume=True, addplot=apds, 
                savefig=chart_file, title=f"{sym} 15m | {signal_type} ({ex})", tight_layout=True
            )

            text = f"🩸 <b>СИГНАЛ: {signal_type}</b>\n"
            text += f"🏦 <b>{ex}</b> | 🪙 <b>{sym}</b>\n\n"
            text += f"📊 <b>Изм. 24ч: {change24h:+.1f}%</b>\n"
            text += f"⚡️ <b>Импульс 15м: {current_impulse:+.2f}%</b>\n"
            text += f"💰 Цена: <code>{current_price:.4f}</code>\n\n"
            text += f"🌡 <b>Индикаторы:</b>\n"
            text += f"├ RSI: <b>{rsi:.1f}</b>\n"
            text += f"└ Stoch: <b>{stoch_k:.1f}</b>\n\n"
            text += f"🎯 <b>Цели (Куда упадет):</b>\n{target_text}\n"
            
            if signal_type == "ЛИДЕР РОСТА (Разворот)":
                text += f"<i>👆 Толпа скупила всё. Ждем слива от хая!</i>"
            else:
                text += f"<i>👆 Монета уже в сливе. Шортим по тренду вниз!</i>"

            send_telegram_photo(chart_file, text)
            if os.path.exists(chart_file): os.remove(chart_file)
            found += 1
            time.sleep(1)

if __name__ == "__main__":
    main()
