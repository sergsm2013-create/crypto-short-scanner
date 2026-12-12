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
# НАСТРОЙКИ
# ==========================================
MIN_VOLUME_USDT = 2_000_000  # Объем от 2 млн
MAX_SIGNALS_PER_RUN = 5      # Максимум 5 сигналов за раз

def send_telegram_photo(photo_path, caption):
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendPhoto"
    try:
        with open(photo_path, 'rb') as photo:
            requests.post(url, files={'photo': photo}, data={'chat_id': CHAT_ID, 'caption': caption, 'parse_mode': 'HTML'}, headers=HEADERS, timeout=15)
    except Exception as e: print(f"TG photo error: {e}")

# ==========================================
# ИНДИКАТОРЫ (RSI + STOCHASTIC)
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
    
    return df

# ==========================================
# ПОИСК ЦЕЛЕЙ (Куда пойдет цена)
# ==========================================
def get_target_emas(sym, exchange, current_price, direction):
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

            df = pd.DataFrame({'close': closes})
            if len(df) < 50: continue

            for span in [7, 14, 28, 50]:
                if len(df) >= span:
                    val = df['close'].ewm(span=span, adjust=False).mean().iloc[-1]
                    
                    # Для ЛОНГА ищем цели СВЕРХУ (сопротивления)
                    if direction == 'LONG' and val > current_price:
                        diff_pct = ((val - current_price) / current_price) * 100
                        if 0.5 <= diff_pct <= 5.0: 
                            emas[f"{tf_name} EMA {span}"] = {'val': val, 'diff': diff_pct}
                            
                    # Для ШОРТА ищем цели СНИЗУ (поддержки)
                    elif direction == 'SHORT' and val < current_price:
                        diff_pct = ((current_price - val) / current_price) * 100
                        if 0.5 <= diff_pct <= 5.0: 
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

def get_all_coins():
    coins = []
    # MEXC
    try:
        res = requests.get("https://contract.mexc.com/api/v1/contract/ticker", headers=HEADERS, timeout=10).json()
        if res.get('success'):
            for c in res['data']:
                if c['symbol'].endswith('_USDT') and float(c.get('amount24', 0)) > MIN_VOLUME_USDT:
                    coins.append({'ex': 'MEXC', 'sym': c['symbol'], 'price': float(c['lastPrice'])})
    except: pass
    # Bitget
    try:
        res = requests.get("https://api.bitget.com/api/v2/mix/market/tickers?productType=USDT-FUTURES", headers=HEADERS, timeout=10).json()
        if res.get('code') == '00000':
            for c in res['data']:
                if c['symbol'].endswith("USDT") and float(c.get('usdtVolume', 0)) > MIN_VOLUME_USDT:
                    coins.append({'ex': 'Bitget', 'sym': c['symbol'], 'price': float(c['lastPr'])})
    except: pass
    # Bitunix
    try:
        res = requests.get("https://fapi.bitunix.com/api/v1/futures/market/tickers", headers=HEADERS, timeout=10).json()
        if res.get('code') == 0:
            for c in res['data']:
                if c.get('symbol', '').endswith("USDT") and float(c.get('quoteVol', 0)) > MIN_VOLUME_USDT:
                    coins.append({'ex': 'Bitunix', 'sym': c['symbol'], 'price': float(c.get('lastPrice', 0))})
    except: pass
    return coins

def main():
    if not BOT_TOKEN or not CHAT_ID: sys.exit(1)
    
    all_coins = get_all_coins()
    print(f"Всего монет для проверки: {len(all_coins)}")
    
    found = 0
    for coin in all_coins:
        if found >= MAX_SIGNALS_PER_RUN: break
            
        sym, ex, current_price = coin['sym'], coin['ex'], coin['price']
        df = get_15m_data(sym, ex)
        if df is None or len(df) < 30: continue
        
        df = calculate_indicators(df)
        last = df.iloc[-1]
        prev = df.iloc[-2]
        
        # Рассчитываем объем
        vol_ratio = last['volume'] / (df['volume'].iloc[-20:-1].mean() + 1e-9)
        
        direction = None

        # 🟢 ЛОГИКА ЛОНГА (Перепроданность + Отскок)
        # RSI < 35, Stoch < 30, Зеленая свеча (цена начала расти)
        if last['rsi'] < 35 and last['stoch_k'] < 30:
            if last['close'] > last['open'] and vol_ratio > 1.0: # Есть отскок и объем
                direction = 'LONG'

        # 🔴 ЛОГИКА ШОРТА (Перекупленность + Слив)
        # RSI > 65, Stoch > 70, Красная свеча (цена начала падать)
        elif last['rsi'] > 65 and last['stoch_k'] > 70:
            if last['close'] < last['open'] and vol_ratio > 1.0:
                direction = 'SHORT'

        if direction:
            targets = get_target_emas(sym, ex, current_price, direction)
            if not targets: continue

            target_text = ""
            for i, (name, data) in enumerate(targets.items()):
                if i >= 3: break
                sign = "+" if direction == 'LONG' else "-"
                target_text += f"├ <b>{name}:</b> <code>{data['val']:.4f}</code> ({sign}{data['diff']:.1f}%)\n"

            chart_file = f"{sym}_reversal.png"
            df_plot = df.tail(100).copy()
            df_plot.set_index('time', inplace=True)
            
            apds = [
                mpf.make_addplot(df_plot['rsi'], panel=2, color='purple', ylabel='RSI'),
                mpf.make_addplot(df_plot['stoch_k'], panel=3, color='blue', ylabel='Stoch')
            ]
            
            mpf.plot(
                df_plot, type='candle', style='yahoo', volume=True, addplot=apds, 
                savefig=chart_file, title=f"{sym} 15m | {direction} REVERSAL ({ex})", tight_layout=True
            )

            emoji = "🟢" if direction == "LONG" else "🔴"
            action = "ЛОНГ (Отскок)" if direction == "LONG" else "ШОРТ (Слив)"
            
            text = f"{emoji} <b>СИГНАЛ: {action}</b>\n"
            text += f"🏦 <b>{ex}</b> | 🪙 <b>{sym}</b>\n\n"
            text += f"🌡 <b>Индикаторы:</b>\n"
            text += f"├ RSI: <b>{last['rsi']:.1f}</b>\n"
            text += f"└ Stoch: <b>{last['stoch_k']:.1f}</b>\n"
            text += f"📊 Объем: x{vol_ratio:.1f}\n\n"
            text += f"💰 Цена: <code>{current_price:.4f}</code>\n\n"
            text += f"🎯 <b>Цели:</b>\n{target_text}\n"
            
            if direction == "LONG":
                text += f"<i>👆 Цена перепродана. Ждем отскока вверх!</i>"
            else:
                text += f"<i>👆 Цена перекуплена. Ждем слива вниз!</i>"

            send_telegram_photo(chart_file, text)
            if os.path.exists(chart_file): os.remove(chart_file)
            found += 1
            time.sleep(1)

if __name__ == "__main__":
    main()
