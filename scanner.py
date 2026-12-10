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
MIN_VOLUME_USDT = 3_000_000  # Минимальный объем торгов (отсеиваем мусор)
MIN_24H_CHANGE = 10.0        # Ищем монеты с ростом от 10% за сутки
MAX_SIGNALS_PER_RUN = 5      # Максимум сигналов за один запуск

def send_telegram_photo(photo_path, caption):
    """Отправка графика в Telegram"""
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendPhoto"
    try:
        with open(photo_path, 'rb') as photo:
            requests.post(url, files={'photo': photo}, data={'chat_id': CHAT_ID, 'caption': caption, 'parse_mode': 'HTML'}, headers=HEADERS, timeout=15)
    except Exception as e: 
        print(f"TG photo error: {e}")

# ==========================================
# РАСЧЕТ ИНДИКАТОРОВ (RSI + STOCHASTIC)
# ==========================================
def calculate_oscillators(df):
    # 1. RSI (14 периодов)
    delta = df['close'].diff()
    gain = (delta.where(delta > 0, 0)).rolling(window=14).mean()
    loss = (-delta.where(delta < 0, 0)).rolling(window=14).mean()
    rs = gain / (loss + 1e-9)
    df['rsi'] = 100 - (100 / (1 + rs))
    
    # 2. Stochastic (14, 3, 3)
    low14 = df['low'].rolling(window=14).min()
    high14 = df['high'].rolling(window=14).max()
    df['stoch_k'] = 100 * (df['close'] - low14) / (high14 - low14 + 1e-9)
    df['stoch_d'] = df['stoch_k'].rolling(window=3).mean()
    
    return df

# ==========================================
# ПОИСК EMA НА 1H И 15M
# ==========================================
def get_intraday_emas(sym, exchange, current_price):
    emas = {}
    timeframes = {"MEXC": [("Min60", "1H"), ("Min15", "15m")], "Bitget": [("1H", "1H"), ("15m", "15m")]}
    
    for tf, tf_name in timeframes[exchange]:
        try:
            if exchange == 'MEXC':
                res = requests.get(f"https://contract.mexc.com/api/v1/contract/kline/{sym}?interval={tf}", headers=HEADERS, timeout=3).json()
                if res.get('success') and 'close' in res['data']: 
                    df = pd.DataFrame({'close': res['data']['close']})
                else: 
                    continue
            elif exchange == 'Bitget':
                res = requests.get(f"https://api.bitget.com/api/v2/mix/market/candles?symbol={sym}&productType=USDT-FUTURES&granularity={tf}&limit=200", headers=HEADERS, timeout=3).json()
                if res.get('code') == '00000' and res.get('data'):
                    df = pd.DataFrame(res['data'], columns=['time', 'open', 'high', 'low', 'close', 'volume', 'turnover'])
                    df['close'] = df['close'].astype(float)
                else: 
                    continue

            # Ищем EMA 7, 14, 28, 50
            for span in [7, 14, 28, 50]:
                if len(df) >= span:
                    val = df['close'].ewm(span=span, adjust=False).mean().iloc[-1]
                    # Нам нужны только EMA, которые ВЫШЕ текущей цены (цели для шорта)
                    if val > current_price:
                        diff_pct = ((val - current_price) / current_price) * 100
                        if diff_pct <= 3.0: # Ищем только близкие цели (до 3%)
                            emas[f"{tf_name} EMA {span}"] = {'val': val, 'diff': diff_pct}
            time.sleep(0.1)
        except: 
            pass
    return emas

# ==========================================
# СБОР ДАННЫХ 15M
# ==========================================
def get_15m_data(sym, exchange):
    try:
        if exchange == 'MEXC':
            res = requests.get(f"https://contract.mexc.com/api/v1/contract/kline/{sym}?interval=Min15", headers=HEADERS, timeout=3).json()
            if res.get('success'):
                data = res['data']
                return pd.DataFrame({
                    'time': pd.to_datetime(data['time'], unit='s'), 
                    'open': data['open'], 'high': data['high'], 'low': data['low'], 
                    'close': data['close'], 'volume': data['vol']
                })
        elif exchange == 'Bitget':
            res = requests.get(f"https://api.bitget.com/api/v2/mix/market/candles?symbol={sym}&productType=USDT-FUTURES&granularity=15m&limit=200", headers=HEADERS, timeout=3).json()
            if res.get('code') == '00000':
                data = res['data']
                df = pd.DataFrame(data, columns=['time', 'open', 'high', 'low', 'close', 'volume', 'turnover'])
                df = df.iloc[::-1]
                df['time'] = pd.to_datetime(df['time'].astype(float), unit='ms')
                for col in ['open', 'high', 'low', 'close', 'volume']: 
                    df[col] = df[col].astype(float)
                return df
    except: 
        pass
    return None

# ==========================================
# СБОР ВСЕХ МОНЕТ С БИРЖ
# ==========================================
def get_all_coins():
    coins = []
    # MEXC
    try:
        res = requests.get("https://contract.mexc.com/api/v1/contract/ticker", headers=HEADERS, timeout=10).json()
        if res.get('success'):
            for c in res['data']:
                if c['symbol'].endswith('_USDT'):
                    vol = float(c.get('amount24', 0))
                    change24h = float(c.get('riseFallRate', 0)) * 100
                    if vol > MIN_VOLUME_USDT and change24h >= MIN_24H_CHANGE:
                        coins.append({'ex': 'MEXC', 'sym': c['symbol'], 'price': float(c['lastPrice']), 'change24h': change24h})
    except: 
        pass
    
    # BITGET
    try:
        res = requests.get("https://api.bitget.com/api/v2/mix/market/tickers?productType=USDT-FUTURES", headers=HEADERS, timeout=10).json()
        if res.get('code') == '00000':
            for c in res['data']:
                if c['symbol'].endswith("USDT"):
                    vol = float(c.get('usdtVolume', 0))
                    change24h = float(c.get('change24h', 0)) * 100
                    if vol > MIN_VOLUME_USDT and change24h >= MIN_24H_CHANGE:
                        coins.append({'ex': 'Bitget', 'sym': c['symbol'], 'price': float(c['lastPr']), 'change24h': change24h})
    except: 
        pass
    
    # Сортируем по росту (сначала самые бешеные)
    return sorted(coins, key=lambda x: x['change24h'], reverse=True)

# ==========================================
# ГЛАВНАЯ ФУНКЦИЯ
# ==========================================
def main():
    if not BOT_TOKEN or not CHAT_ID: 
        sys.exit(1)
    
    all_coins = get_all_coins()
    found = 0
    
    for coin in all_coins:
        if found >= MAX_SIGNALS_PER_RUN: 
            break
            
        sym, ex, current_price, change24h = coin['sym'], coin['ex'], coin['price'], coin['change24h']
        df = get_15m_data(sym, ex)
        if df is None or len(df) < 30: 
            continue
        
        # 1. Считаем RSI и Stoch
        df = calculate_oscillators(df)
        last = df.iloc[-1]
        
        rsi = last['rsi']
        stoch_k = last['stoch_k']
        
        # 2. Проверяем импульс (памп прямо сейчас)
        open_p = last['open']
        current_pump = ((current_price - open_p) / open_p) * 100
        
        current_vol = last['volume']
        avg_vol = df['volume'].iloc[-20:-1].mean()
        vol_ratio = current_vol / avg_vol if avg_vol > 0 else 0
        
        # Если свеча вялая (нет пампа и нет объема) - пропускаем
        if current_pump < 1.0 and vol_ratio < 2.0: 
            continue

        # 🚨 ФИЛЬТР ОСЦИЛЛЯТОРОВ (Ищем только перекупленность) 🚨
        is_overbought = rsi > 70 and stoch_k > 80
        
        if not is_overbought:
            continue # Если нет перегрева, идем к следующей монете

        # 3. Ищем цели (EMA)
        emas = get_intraday_emas(sym, ex, current_price)
        
        ema_text = ""
        if emas:
            sorted_emas = sorted(emas.items(), key=lambda x: x[1]['diff'])
            for name, data in sorted_emas[:3]:
                ema_text += f"├ <b>{name}:</b> <code>{data['val']:.4f}</code> (+{data['diff']:.1f}%)\n"
        else:
            ema_text = "⚠️ <i>Ближайших EMA (1H/15m) над ценой нет.</i>"

        # 4. Рисуем график с RSI и Stoch (100 СВЕЧЕЙ)
        chart_file = f"{sym}_scalp.png"
        
        # ИСПРАВЛЕНИЕ: Берем 100 свечей для графика
        df_plot = df.tail(100).copy() 
        df_plot.set_index('time', inplace=True)
        
        apds = [
            mpf.make_addplot(df_plot['rsi'], panel=2, color='purple', ylabel='RSI'),
            mpf.make_addplot(df_plot['stoch_k'], panel=3, color='blue', ylabel='Stoch')
        ]
        
        mpf.plot(
            df_plot, 
            type='candle', style='yahoo', volume=True, addplot=apds, 
            savefig=chart_file, title=f"{sym} 15m | RSI: {rsi:.0f} Stoch: {stoch_k:.0f}", 
            tight_layout=True
        )

        # 5. Отправляем сигнал
        text = f"🔥 <b>ПЕРЕГРЕВ + ЦЕЛЬ!</b>\n"
        text += f"🏦 <b>{ex}</b> | 🪙 <b>{sym.split('_')[0]}</b>\n\n"
        text += f"📈 <b>Рост 24ч: {change24h:+.1f}%</b>\n"
        text += f"⚡️ <b>Импульс 15м: {current_pump:+.2f}% (Vol x{vol_ratio:.1f})</b>\n\n"
        text += f"🌡 <b>Индикаторы:</b>\n"
        text += f"├ RSI: <b>{rsi:.1f}</b> (Перекупленность 🔥)\n"
        text += f"└ Stochastic: <b>{stoch_k:.1f}</b> (Выше 80 🔥)\n\n"
        text += f"🎯 <b>Цели (1H / 15m):</b>\n{ema_text}\n"
        text += f"<i>👆 Ставь лимитку на EMA. Индикаторы подтверждают шорт!</i>"

        send_telegram_photo(chart_file, text)
        
        if os.path.exists(chart_file): 
            os.remove(chart_file)
            
        found += 1
        time.sleep(1)

if __name__ == "__main__":
    main()
