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
# НАСТРОЙКИ (ТОЛЬКО ПАДЕНИЕ)
# ==========================================
MIN_VOLUME_USDT = 1_000_000  # Объем от 1 млн (чтобы не ловить мертвые монеты)
MAX_24H_DROP = -3.0          # Монета должна быть в минусе за сутки от 3%
MAX_SIGNALS_PER_RUN = 5      

def send_telegram_photo(photo_path, caption):
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendPhoto"
    try:
        with open(photo_path, 'rb') as photo:
            requests.post(url, files={'photo': photo}, data={'chat_id': CHAT_ID, 'caption': caption, 'parse_mode': 'HTML'}, headers=HEADERS, timeout=15)
    except Exception as e: print(f"TG photo error: {e}")

# ==========================================
# ПОИСК ЦЕЛЕЙ СНИЗУ (Куда упадет)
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

            for span in [7, 14, 28, 50]:
                if len(df) >= span:
                    val = df['close'].ewm(span=span, adjust=False).mean().iloc[-1]
                    if val < current_price:
                        diff_pct = ((current_price - val) / current_price) * 100
                        if 0.5 <= diff_pct <= 10.0: # Цели до 10%
                            emas[f"{tf_name} EMA {span}"] = {'val': val, 'diff': diff_pct}
            time.sleep(0.1)
        except: pass
    return dict(sorted(emas.items(), key=lambda item: item[1]['diff']))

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
            df['volume'] = df['baseVol'].astype(float)
            return df[['time', 'open', 'high', 'low', 'close', 'volume']]
    except: pass
    return None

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
                    if vol > MIN_VOLUME_USDT and change <= MAX_24H_DROP:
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
                    if vol > MIN_VOLUME_USDT and change <= MAX_24H_DROP:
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
                        if vol > MIN_VOLUME_USDT and change <= MAX_24H_DROP:
                            coins.append({'ex': 'Bitunix', 'sym': sym, 'price': last_price, 'change24h': change})
    except: pass

    print(f"--- НАЙДЕНО ПАДАЮЩИХ МОНЕТ (24ч < {MAX_24H_DROP}%): {len(coins)} ---")
    return sorted(coins, key=lambda x: x['change24h'])

def main():
    if not BOT_TOKEN or not CHAT_ID: sys.exit(1)
    
    all_coins = get_all_volatile_coins()
    found = 0
    
    for coin in all_coins:
        if found >= MAX_SIGNALS_PER_RUN: break
            
        sym, ex, current_price, change24h = coin['sym'], coin['ex'], coin['price'], coin['change24h']
        df = get_15m_data(sym, ex)
        if df is None or len(df) < 30: continue
        
        # Считаем импульс за последние 15 минут
        last = df.iloc[-1]
        current_impulse = ((current_price - last['open']) / last['open']) * 100
        
        # 🚨 ТРИГГЕР: Монета падает прямо сейчас (от -1.5% за 15 мин) 
        # И цена ниже открытия текущей свечи
        if current_impulse <= -1.5 and current_price < last['open']:
            
            targets = get_target_emas(sym, ex, current_price)
            if not targets: continue

            target_text = ""
            for i, (name, data) in enumerate(targets.items()):
                if i >= 3: break
                target_text += f"├ <b>{name}:</b> <code>{data['val']:.4f}</code> (-{data['diff']:.1f}%)\n"

            chart_file = f"{sym}_dump.png"
            df_plot = df.tail(100).copy()
            df_plot.set_index('time', inplace=True)
            
            mpf.plot(
                df_plot, type='candle', style='yahoo', volume=True, 
                savefig=chart_file, title=f"{sym} 15m | DUMP IN PROGRESS", tight_layout=True
            )

            text = f"🩸 <b>ПАДЕНИЕ В РЕАЛЬНОМ ВРЕМЕНИ!</b>\n"
            text += f"🏦 <b>{ex}</b> | 🪙 <b>{sym}</b>\n\n"
            text += f"📉 <b>Изм. 24ч: {change24h:+.1f}%</b> (В минусе)\n"
            text += f"⚡️ <b>Импульс 15м: {current_impulse:+.2f}%</b> (Летит вниз)\n"
            text += f"💰 Цена: <code>{current_price:.4f}</code>\n\n"
            text += f"🎯 <b>Цели:</b>\n{target_text}\n"
            text += f"<i>👆 Монета уже падает. Шортим по тренду!</i>"

            send_telegram_photo(chart_file, text)
            if os.path.exists(chart_file): os.remove(chart_file)
            found += 1
            time.sleep(1)

if __name__ == "__main__":
    main()
