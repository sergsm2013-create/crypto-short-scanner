import requests
from collections import defaultdict

def get_btc_options_magnets():
    # 1. Запрос к публичному API Deribit
    url = "https://www.deribit.com/api/v2/public/get_book_summary_by_currency"
    params = {"currency": "BTC", "kind": "option"}
    
    try:
        response = requests.get(url, params=params, timeout=10)
        response.raise_for_status()
        data = response.json()
    except Exception as e:
        print(f"Ошибка получения опционов: {e}")
        return None

    if 'result' not in data:
        return None

    # 2. Группируем открытый интерес по страйкам
    strike_oi = defaultdict(float)
    for item in data['result']:
        instrument_name = item.get('instrument_name', '')
        # Формат имени: BTC-27DEC24-50000-C (или -P)
        parts = instrument_name.split('-')
        if len(parts) == 4:
            strike = float(parts[2])
            oi = float(item.get('open_interest', 0))
            strike_oi[strike] += oi

    if not strike_oi:
        return None

    # 3. Сортируем страйки по убыванию OI, чтобы найти главные магниты
    sorted_strikes = sorted(strike_oi.items(), key=lambda x: x[1], reverse=True)
    top_magnets = sorted_strikes[:3] # Берем 3 самых крупных

    # 4. Простой расчет Max Pain
    # Для каждой цены-кандидата считаем сумму "боли"
    total_pain = {}
    all_strikes = sorted(strike_oi.keys())
    for candidate in all_strikes:
        pain = 0
        for strike, oi in strike_oi.items():
            if candidate > strike: # Для коллов
                pain += (candidate - strike) * oi
            else: # Для путов
                pain += (strike - candidate) * oi
        total_pain[candidate] = pain
    
    max_pain_strike = min(total_pain, key=total_pain.get)

    return {
        "max_pain": max_pain_strike,
        "top_oi_strikes": [{"strike": s, "oi": round(oi, 2)} for s, oi in top_magnets]
    }

# Пример использования
if __name__ == "__main__":
    magnets = get_btc_options_magnets()
    if magnets:
        print(f"Max Pain уровень: {magnets['max_pain']}")
        print("Главные магниты (по OI):")
        for m in magnets['top_oi_strikes']:
            print(f"  Страйк: {m['strike']}, OI: {m['oi']} BTC")
