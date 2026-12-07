import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
import pandas as pd
import requests
import urllib3
import yfinance as yf

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
}

DATA_DIR = "data"
STOCKS_JSON = os.path.join(DATA_DIR, "stocks.json")
INST_HISTORY_JSON = os.path.join(DATA_DIR, "inst_history.json")


def safe_float(val):
    if val is None:
        return None
    s = str(val).replace(",", "").replace("+", "").strip()
    if s in ("", "-", "--", "---", "N/A", "nan", "None"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def safe_int(val):
    f = safe_float(val)
    return int(round(f)) if f is not None else 0


def is_pure_stock_code(code):
    """僅保留 4 碼純個股代號，徹底排除 00 開頭 ETF、權證與可轉債"""
    return len(code) == 4 and code.isdigit() and not code.startswith("00")


def fetch_json(url, retries=3, sleep_sec=1.5):
    for i in range(retries):
        try:
            resp = requests.get(url, headers=HEADERS, timeout=25, verify=False)
            if resp.status_code == 200:
                return resp.json()
        except Exception as e:
            print(f"[警告] 請求失敗 ({i+1}/{retries}): {url} -> {e}")
        time.sleep(sleep_sec * (i + 1))
    return None


def get_twse_daily_quotes():
    """取得上市最新交易日純個股收盤行情與成交量"""
    url = "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?response=json&type=ALLBUT0999"
    data = fetch_json(url)
    if not data or data.get("stat") != "OK":
        return None, {}

    latest_date = data.get("date", "")
    quotes = {}
    target_table = None
    for tbl in data.get("tables", []):
        fields = tbl.get("fields", [])
        if "證券代號" in fields and "收盤價" in fields:
            target_table = tbl
            break

    if not target_table:
        return latest_date, {}

    fields = target_table["fields"]
    idx_code = fields.index("證券代號")
    idx_name = fields.index("證券名稱")
    idx_vol = fields.index("成交股數")
    idx_close = fields.index("收盤價")
    idx_dir = fields.index("漲跌(+/-)") if "漲跌(+/-)" in fields else -1
    idx_diff = fields.index("漲跌價差") if "漲跌價差" in fields else -1

    for row in target_table.get("data", []):
        code = row[idx_code].strip()
        if not is_pure_stock_code(code):
            continue
        close = safe_float(row[idx_close])
        if close is None or close <= 0:
            continue

        vol_shares = safe_int(row[idx_vol])
        vol_lots = round(vol_shares / 1000.0, 1)

        diff = safe_float(row[idx_diff]) if idx_diff != -1 else 0.0
        if diff is None:
            diff = 0.0
        if idx_dir != -1 and "-" in str(row[idx_dir]):
            diff = -abs(diff)

        prev_close = close - diff
        chg_pct = round((diff / prev_close) * 100, 2) if prev_close > 0 else 0.0

        quotes[code] = {
            "c": code,
            "n": row[idx_name].strip(),
            "m": "上市",
            "p": close,
            "chg": chg_pct,
            "v": vol_lots,
        }

    return latest_date, quotes


def get_tpex_daily_quotes():
    """取得上櫃最新交易日純個股收盤行情與成交量"""
    quotes = {}
    url = "https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes?response=json"
    data = fetch_json(url)
    if data and data.get("tables"):
        tbl = data["tables"][0]
        fields = tbl.get("fields", [])
        if "代號" in fields and "收盤" in fields:
            idx_code = fields.index("代號")
            idx_name = fields.index("名稱")
            idx_close = fields.index("收盤")
            idx_diff = fields.index("漲跌")
            idx_vol = fields.index("成交股數")

            for row in tbl.get("data", []):
                code = row[idx_code].strip()
                if not is_pure_stock_code(code):
                    continue
                close = safe_float(row[idx_close])
                if close is None or close <= 0:
                    continue
                diff = safe_float(row[idx_diff]) or 0.0
                prev_close = close - diff
                chg_pct = round((diff / prev_close) * 100, 2) if prev_close > 0 else 0.0
                vol_lots = round(safe_int(row[idx_vol]) / 1000.0, 1)

                quotes[code] = {
                    "c": code,
                    "n": row[idx_name].strip(),
                    "m": "上櫃",
                    "p": close,
                    "chg": chg_pct,
                    "v": vol_lots,
                }
            return quotes

    # 備援：TPEx OpenAPI
    openapi_data = fetch_json("https://www.tpex.org.tw/openapi/v1/tpex_mainboard_quotes")
    if isinstance(openapi_data, list):
        for item in openapi_data:
            code = str(item.get("SecuritiesCompanyCode", "")).strip()
            if not is_pure_stock_code(code):
                continue
            close = safe_float(item.get("Close"))
            if close is None or close <= 0:
                continue
            diff = safe_float(item.get("Change")) or 0.0
            prev_close = close - diff
            chg_pct = round((diff / prev_close) * 100, 2) if prev_close > 0 else 0.0
            vol_lots = round(safe_int(item.get("TradingShares")) / 1000.0, 1)
            quotes[code] = {
                "c": code,
                "n": str(item.get("CompanyName", "")).strip(),
                "m": "上櫃",
                "p": close,
                "chg": chg_pct,
                "v": vol_lots,
            }
    return quotes


def get_pe_ratios(latest_date):
    """取得上市與上櫃純個股本益比 (PE)"""
    pe_map = {}

    # 1. 上市 BWIBBU_d
    twse_url = f"https://www.twse.com.tw/rwd/zh/afterTrading/BWIBBU_d?response=json&date={latest_date}"
    twse_data = fetch_json(twse_url)
    if twse_data and twse_data.get("stat") == "OK":
        fields = twse_data.get("fields", [])
        if "證券代號" in fields and "本益比" in fields:
            idx_code = fields.index("證券代號")
            idx_pe = fields.index("本益比")
            for row in twse_data.get("data", []):
                code = row[idx_code].strip()
                if is_pure_stock_code(code):
                    pe_map[code] = safe_float(row[idx_pe])

    time.sleep(1.0)

    # 2. 上櫃 peratio
    tpex_url = "https://www.tpex.org.tw/www/zh-tw/afterTrading/peratio?response=json"
    tpex_data = fetch_json(tpex_url)
    if tpex_data and tpex_data.get("tables"):
        tbl = tpex_data["tables"][0]
        fields = tbl.get("fields", [])
        if "代號" in fields and "本益比" in fields:
            idx_code = fields.index("代號")
            idx_pe = fields.index("本益比")
            for row in tbl.get("data", []):
                code = row[idx_code].strip()
                if is_pure_stock_code(code):
                    pe_map[code] = safe_float(row[idx_pe])
    else:
        openapi_pe = fetch_json("https://www.tpex.org.tw/openapi/v1/tpex_mainboard_peratio_analysis")
        if isinstance(openapi_pe, list):
            for item in openapi_pe:
                code = str(item.get("SecuritiesCompanyCode", "")).strip()
                if is_pure_stock_code(code):
                    pe_map[code] = safe_float(item.get("PriceEarningRatio"))

    return pe_map


def get_institutional_by_date(date_yyyymmdd):
    """取得指定交易日 (YYYYMMDD) 的上市＋上櫃純個股三大法人買賣超股數"""
    inst_map = {}

    # 1. 上市 T86
    twse_url = f"https://www.twse.com.tw/rwd/zh/fund/T86?response=json&date={date_yyyymmdd}&selectType=ALLBUT0999"
    twse_data = fetch_json(twse_url)
    if twse_data and twse_data.get("stat") == "OK":
        fields = twse_data.get("fields", [])
        if "證券代號" in fields:
            idx_code = fields.index("證券代號")
            idx_f1 = fields.index("外陸資買賣超股數(不含外資自營商)") if "外陸資買賣超股數(不含外資自營商)" in fields else -1
            idx_f2 = fields.index("外資自營商買賣超股數") if "外資自營商買賣超股數" in fields else -1
            idx_trust = next((i for i, f in enumerate(fields) if "投信" in f and "買賣超" in f), -1)
            idx_dealer = fields.index("自營商買賣超股數") if "自營商買賣超股數" in fields else -1
            idx_d1 = fields.index("自營商買賣超股數(自行買賣)") if "自營商買賣超股數(自行買賣)" in fields else -1
            idx_d2 = fields.index("自營商買賣超股數(避險)") if "自營商買賣超股數(避險)" in fields else -1

            for row in twse_data.get("data", []):
                code = row[idx_code].strip()
                if not is_pure_stock_code(code):
                    continue
                f_val = (safe_int(row[idx_f1]) if idx_f1 != -1 else 0) + (safe_int(row[idx_f2]) if idx_f2 != -1 else 0)
                t_val = safe_int(row[idx_trust]) if idx_trust != -1 else 0
                if idx_dealer != -1:
                    d_val = safe_int(row[idx_dealer])
                else:
                    d_val = (safe_int(row[idx_d1]) if idx_d1 != -1 else 0) + (safe_int(row[idx_d2]) if idx_d2 != -1 else 0)
                inst_map[code] = [f_val, t_val, d_val]

    time.sleep(1.2)

    # 2. 上櫃三大法人
    y, m, d = date_yyyymmdd[:4], date_yyyymmdd[4:6], date_yyyymmdd[6:8]
    date_slash = f"{y}/{m}/{d}"
    tpex_url = f"https://www.tpex.org.tw/www/zh-tw/fund/institutional?type=Daily&date={date_slash}&response=json"
    tpex_data = fetch_json(tpex_url)
    if tpex_data and tpex_data.get("tables"):
        tbl = tpex_data["tables"][0]
        fields = tbl.get("fields", [])
        if "代號" in fields:
            idx_code = fields.index("代號")
            idx_f_total = fields.index("外資及陸資-買賣超股數") if "外資及陸資-買賣超股數" in fields else -1
            idx_f1 = fields.index("外資及陸資(不含外資自營商)-買賣超股數") if "外資及陸資(不含外資自營商)-買賣超股數" in fields else -1
            idx_f2 = fields.index("外資自營商-買賣超股數") if "外資自營商-買賣超股數" in fields else -1
            idx_trust = next((i for i, f in enumerate(fields) if "投信" in f and "買賣超" in f), -1)
            idx_d_total = fields.index("自營商-買賣超股數") if "自營商-買賣超股數" in fields else -1
            idx_d1 = fields.index("自營商(自行買賣)-買賣超股數") if "自營商(自行買賣)-買賣超股數" in fields else -1
            idx_d2 = fields.index("自營商(避險)-買賣超股數") if "自營商(避險)-買賣超股數" in fields else -1

            for row in tbl.get("data", []):
                code = row[idx_code].strip()
                if not is_pure_stock_code(code):
                    continue
                if idx_f_total != -1:
                    f_val = safe_int(row[idx_f_total])
                else:
                    f_val = (safe_int(row[idx_f1]) if idx_f1 != -1 else 0) + (safe_int(row[idx_f2]) if idx_f2 != -1 else 0)

                t_val = safe_int(row[idx_trust]) if idx_trust != -1 else 0

                if idx_d_total != -1:
                    d_val = safe_int(row[idx_d_total])
                else:
                    d_val = (safe_int(row[idx_d1]) if idx_d1 != -1 else 0) + (safe_int(row[idx_d2]) if idx_d2 != -1 else 0)

                inst_map[code] = [f_val, t_val, d_val]

    return inst_map


def update_institutional_history(latest_date):
    """維護最近 10 個交易日三大法人歷史，並自動回補滿 5 個交易日"""
    history = {"dates": [], "records": {}}
    if os.path.exists(INST_HISTORY_JSON):
        try:
            with open(INST_HISTORY_JSON, "r", encoding="utf-8") as f:
                history = json.load(f)
        except Exception:
            pass

    dates_set = set(history.get("dates", []))
    records = history.get("records", {})

    if latest_date not in dates_set:
        print(f"抓取最新交易日 ({latest_date}) 三大法人買賣超...")
        today_inst = get_institutional_by_date(latest_date)
        if today_inst:
            dates_set.add(latest_date)
            for code, vals in today_inst.items():
                records.setdefault(code, {})[latest_date] = vals

    # 若歷史交易日不足 5 天，自動往前追溯回補（最多回溯 14 個日曆天）
    cursor_dt = datetime.strptime(latest_date, "%Y%m%d")
    lookback = 0
    while len(dates_set) < 5 and lookback < 14:
        lookback += 1
        prev_dt = cursor_dt - timedelta(days=lookback)
        if prev_dt.weekday() >= 5:
            continue
        prev_str = prev_dt.strftime("%Y%m%d")
        if prev_str in dates_set:
            continue
        print(f"回補歷史交易日 ({prev_str}) 三大法人紀錄...")
        past_inst = get_institutional_by_date(prev_str)
        if past_inst:
            dates_set.add(prev_str)
            for code, vals in past_inst.items():
                records.setdefault(code, {})[prev_str] = vals
        time.sleep(1.5)

    sorted_dates = sorted(dates_set)[-10:]
    keep_set = set(sorted_dates)

    cleaned_records = {}
    for code, day_map in records.items():
        if not is_pure_stock_code(code):
            continue
        filtered = {d: v for d, v in day_map.items() if d in keep_set}
        if filtered:
            cleaned_records[code] = filtered

    updated_history = {"dates": sorted_dates, "records": cleaned_records}
    with open(INST_HISTORY_JSON, "w", encoding="utf-8") as f:
        json.dump(updated_history, f, ensure_ascii=False, separators=(",", ":"))

    return sorted_dates, cleaned_records


def extract_series(df, field, ticker, is_single):
    try:
        if is_single:
            s = df[field] if field in df else pd.Series(dtype=float)
        else:
            s = df[field][ticker] if (field in df and ticker in df[field].columns) else pd.Series(dtype=float)
        return s.dropna()
    except Exception:
        return pd.Series(dtype=float)


def compute_technical_indicators(stocks_dict, latest_date):
    """計算 EMA 50/120/240、MACD (12,26,9)、KD (9,3,3)、布林通道 (20,2) 與 5日量比"""
    print("開始下載歷史 K 線計算技術指標 (EMA / MACD / KD / 布林通道 / 量比)...")
    ticker_map = {}
    for code, info in stocks_dict.items():
        suffix = ".TW" if info["m"] == "上市" else ".TWO"
        ticker_map[f"{code}{suffix}"] = code

    tickers = list(ticker_map.keys())
    latest_dt = pd.Timestamp(datetime.strptime(latest_date, "%Y%m%d"))
    chunk_size = 350

    for i in range(0, len(tickers), chunk_size):
        chunk = tickers[i : i + chunk_size]
        print(f"處理技術指標進度：{i + len(chunk)} / {len(tickers)}")
        try:
            df = yf.download(
                chunk,
                period="18mo",
                auto_adjust=False,
                progress=False,
                threads=True,
            )
            if df.empty:
                continue

            is_single = len(chunk) == 1

            for ticker in chunk:
                code = ticker_map[ticker]
                today_close = stocks_dict[code]["p"]
                today_vol_lots = stocks_dict[code]["v"]

                close_s = extract_series(df, "Close", ticker, is_single)
                if close_s.empty:
                    continue

                high_s = extract_series(df, "High", ticker, is_single)
                low_s = extract_series(df, "Low", ticker, is_single)
                vol_s = extract_series(df, "Volume", ticker, is_single)

                # 確保最後一根 K 線與今日官方收盤價同步
                last_idx = pd.Timestamp(close_s.index[-1]).tz_localize(None).normalize()
                if last_idx == latest_dt:
                    close_s.iloc[-1] = today_close
                    if not vol_s.empty:
                        vol_s.iloc[-1] = today_vol_lots * 1000.0
                elif last_idx < latest_dt:
                    close_s = pd.concat([close_s, pd.Series([today_close], index=[latest_dt])])
                    if not high_s.empty:
                        high_s = pd.concat([high_s, pd.Series([today_close], index=[latest_dt])])
                    if not low_s.empty:
                        low_s = pd.concat([low_s, pd.Series([today_close], index=[latest_dt])])
                    if not vol_s.empty:
                        vol_s = pd.concat([vol_s, pd.Series([today_vol_lots * 1000.0], index=[latest_dt])])

                n_bars = len(close_s)

                # 1. 量比 (今日成交量 / 5日均量)
                if len(vol_s) >= 5:
                    avg5_lots = float(vol_s.iloc[-5:].mean()) / 1000.0
                    if avg5_lots > 0:
                        stocks_dict[code]["vr"] = round(today_vol_lots / avg5_lots, 2)

                # 2. MACD (12, 26, 9)
                if n_bars >= 35:
                    ema12 = close_s.ewm(span=12, adjust=False).mean()
                    ema26 = close_s.ewm(span=26, adjust=False).mean()
                    dif = ema12 - ema26
                    macd_sig = dif.ewm(span=9, adjust=False).mean()
                    osc = dif - macd_sig
                    stocks_dict[code]["dif"] = round(float(dif.iloc[-1]), 2)
                    stocks_dict[code]["macd"] = round(float(macd_sig.iloc[-1]), 2)
                    stocks_dict[code]["osc"] = round(float(osc.iloc[-1]), 2)
                    stocks_dict[code]["posc"] = round(float(osc.iloc[-2]), 2)

                # 3. EMA 50 / 120 / 240
                if n_bars >= 50:
                    stocks_dict[code]["e50"] = round(float(close_s.ewm(span=50, adjust=False).mean().iloc[-1]), 2)
                if n_bars >= 120:
                    stocks_dict[code]["e120"] = round(float(close_s.ewm(span=120, adjust=False).mean().iloc[-1]), 2)
                if n_bars >= 240:
                    stocks_dict[code]["e240"] = round(float(close_s.ewm(span=240, adjust=False).mean().iloc[-1]), 2)

                # 4. 布林通道 (20, 2)
                if n_bars >= 20:
                    sma20 = close_s.rolling(20).mean().iloc[-1]
                    std20 = close_s.rolling(20).std(ddof=0).iloc[-1]
                    if pd.notna(sma20) and pd.notna(std20):
                        stocks_dict[code]["bbm"] = round(float(sma20), 2)
                        stocks_dict[code]["bbu"] = round(float(sma20 + 2 * std20), 2)
                        stocks_dict[code]["bbl"] = round(float(sma20 - 2 * std20), 2)

                # 5. KD 指標 (9, 3, 3)
                if len(high_s) >= 15 and len(low_s) >= 15 and len(close_s) >= 15:
                    aligned = pd.DataFrame({"c": close_s, "h": high_s, "l": low_s}).dropna()
                    if len(aligned) >= 15:
                        low9 = aligned["l"].rolling(9).min()
                        high9 = aligned["h"].rolling(9).max()
                        denom = (high9 - low9).replace(0, pd.NA)
                        rsv = ((aligned["c"] - low9) / denom * 100.0).fillna(50.0)
                        k_val = 50.0
                        d_val = 50.0
                        for r in rsv.iloc[8:]:
                            k_val = (2.0 / 3.0) * k_val + (1.0 / 3.0) * float(r)
                            d_val = (2.0 / 3.0) * d_val + (1.0 / 3.0) * k_val
                        stocks_dict[code]["k"] = round(k_val, 1)
                        stocks_dict[code]["d_kd"] = round(d_val, 1)

        except Exception as e:
            print(f"[警告] 批次下載 K 線異常：{e}")


def main():
    os.makedirs(DATA_DIR, exist_ok=True)
    tz_tw = timezone(timedelta(hours=8))
    today_tw = datetime.now(tz_tw).strftime("%Y%m%d")

    latest_date, twse_quotes = get_twse_daily_quotes()
    if not latest_date or not twse_quotes:
        print("[錯誤] 無法取得證交所行情，結束執行以保護現有資料。")
        sys.exit(0)

    # 假日與非交易日防呆：若已有 stocks.json 且今日非交易日，不覆蓋週五資料
    force_update = os.environ.get("FORCE_UPDATE") == "1"
    if os.path.exists(STOCKS_JSON) and not force_update:
        if latest_date != today_tw:
            print(f"[防呆觸發] 今日 ({today_tw}) 無交易，維持最新交易日 ({latest_date}) 資料不覆蓋。")
            sys.exit(0)
        try:
            with open(STOCKS_JSON, "r", encoding="utf-8") as f:
                existing = json.load(f)
            if existing.get("updated_date") == latest_date:
                print(f"[防呆觸發] {latest_date} 資料已是最新，無需重複更新。")
                sys.exit(0)
        except Exception:
            pass

    print(f"開始建置純個股選股資料庫，資料基準日：{latest_date}")
    time.sleep(1.0)
    tpex_quotes = get_tpex_daily_quotes()

    all_stocks = {}
    all_stocks.update(twse_quotes)
    all_stocks.update(tpex_quotes)
    print(f"取得純個股：上市 {len(twse_quotes)} 檔、上櫃 {len(tpex_quotes)} 檔，合計 {len(all_stocks)} 檔（已排除 ETF）。")

    pe_map = get_pe_ratios(latest_date)
    sorted_dates, inst_records = update_institutional_history(latest_date)
    last_5_dates = sorted_dates[-5:]
    print(f"近 5 個交易日統計區間：{last_5_dates}")

    for code, item in all_stocks.items():
        item["pe"] = pe_map.get(code, None)
        item["vr"] = None
        item["e50"] = None
        item["e120"] = None
        item["e240"] = None
        item["dif"] = None
        item["macd"] = None
        item["osc"] = None
        item["posc"] = None
        item["k"] = None
        item["d_kd"] = None
        item["bbm"] = None
        item["bbu"] = None
        item["bbl"] = None

        code_hist = inst_records.get(code, {})
        today_vals = code_hist.get(latest_date, [0, 0, 0])
        f_sh, t_sh, d_sh = today_vals[0], today_vals[1], today_vals[2]

        item["f"] = round(f_sh / 1000.0, 1)
        item["t"] = round(t_sh / 1000.0, 1)
        item["d"] = round(d_sh / 1000.0, 1)
        item["inst"] = round((f_sh + t_sh + d_sh) / 1000.0, 1)

        # 今日三大法人同買 / 同賣
        item["ab"] = bool(f_sh > 0 and t_sh > 0 and d_sh > 0)
        item["as"] = bool(f_sh < 0 and t_sh < 0 and d_sh < 0)

        # 近 5 個交易日內（含今日）累計同買 / 同賣天數
        b5_cnt = 0
        s5_cnt = 0
        for dt_str in last_5_dates:
            vals = code_hist.get(dt_str)
            if vals:
                if vals[0] > 0 and vals[1] > 0 and vals[2] > 0:
                    b5_cnt += 1
                if vals[0] < 0 and vals[1] < 0 and vals[2] < 0:
                    s5_cnt += 1
        item["b5"] = b5_cnt
        item["s5"] = s5_cnt

    compute_technical_indicators(all_stocks, latest_date)

    formatted_date = f"{latest_date[:4]}-{latest_date[4:6]}-{latest_date[6:8]}"
    output_payload = {
        "updated_date": latest_date,
        "display_date": formatted_date,
        "last_5_dates": [f"{d[:4]}-{d[4:6]}-{d[6:8]}" for d in last_5_dates],
        "total_count": len(all_stocks),
        "stocks": sorted(all_stocks.values(), key=lambda x: x["c"]),
    }

    with open(STOCKS_JSON, "w", encoding="utf-8") as f:
        json.dump(output_payload, f, ensure_ascii=False, separators=(",", ":"))

    print(f"完成！已儲存 {len(all_stocks)} 檔純個股資料至 {STOCKS_JSON}")


if __name__ == "__main__":
    main()
