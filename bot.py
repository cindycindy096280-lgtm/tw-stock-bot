# -*- coding: utf-8 -*-
"""
台股零股隔日沖：自動選股 + Telegram 手機通知機器人
=====================================================
放在 GitHub Actions 上自動執行，不需要開電腦。

它每天會做的事（台灣時間，GitHub 排程可能晚 5～20 分鐘）：
  08:47 起  早盤監控：盯你「前一天買的股票」，到停利 / 停損 / 衝高回落 / 11:15 時間到，就通知你賣
  11:48 左右 午休提醒：提醒你檢查早上的股票賣了沒、準備看選股
  12:22 左右 收盤前選股：掃描上市股票，挑出 0～3 檔，推播到手機
  13:52、20:33 同步：讀取你在 Telegram 傳給機器人的「買 / 賣」紀錄

你在 Telegram 對機器人輸入的指令（不用加斜線）：
  買 2330 1050 4     → 記錄：買進 2330，成本 1050 元，4 股（股數可省略）
  賣 2330 1078       → 記錄：賣出 2330，賣價 1078 元（會自動算損益）
  持股               → 看目前記錄的持股
  成績               → 看模擬訊號勝率 + 你真實交易的勝率
  清空               → 清除所有持股紀錄
  說明               → 顯示指令說明
※ 機器人不是 24 小時在線，指令會在「下一次程式執行時」處理並回覆你。

⚠️ 這是學習與輔助工具，不保證獲利，也不構成投資建議。
"""

import os
import sys
import csv
import json
import math
import re
import subprocess
import time
import traceback
from datetime import datetime, timedelta, timezone

import requests

# ════════════════════════════════════════════════
# 一、可以自己調整的參數（改數字就好）
# ════════════════════════════════════════════════
BUDGET = 5000                # 本金（元）
TAKE_PROFIT_PCT = 2.5        # 停利：漲 2.5% 通知賣
STOP_LOSS_PCT = 1.5          # 停損：跌 1.5% 通知賣
TRAIL_START_PCT = 1.5        # 衝高回落：曾經漲到 +1.5% 以上……
TRAIL_DROP_PCT = 1.0         # ……又從最高點回落 1% 以上，就通知你先賣保住獲利
TIME_EXIT = (11, 15)         # 11:15 還沒出場，提醒你 11:30 前了結

# 交易成本（請到國泰證券 App 確認你的手續費折數）
FEE_RATE = 0.001425          # 手續費率 0.1425%
FEE_DISCOUNT = 0.6           # 手續費折數：6 折填 0.6、2.8 折填 0.28（不確定就先用 0.6，比較保守）
MIN_FEE = 1                  # 零股最低手續費（元）
TAX_RATE = 0.003             # 證交稅 0.3%（隔日沖不是當沖，沒有減半）

# 選股條件
MARKET_MIN_PCT = -0.3        # 大盤今天跌超過 0.3% 就不選股
PCT_MIN, PCT_MAX = 2.0, 6.0  # 個股今日漲幅要落在 2%～6%
VOL_RATIO_MIN = 1.5          # 預估今日成交量 ≥ 5 日均量的 1.5 倍
MAX_UPPER_SHADOW = 0.25      # 上影線 ≤ 今日振幅的 25%
MAX_SHADOW_PCT = 1.2         # 且現價離今日最高價不超過 1.2%
MAX_PREV_DAY_PCT = 7.0       # 前一天已大漲超過 7% 的不追
MIN_AVG_VOL_LOTS = 1000      # 5 日平均成交量至少 1000 張（流動性）
MIN_PRICE, MAX_PRICE = 10, 500   # 股價範圍（500 元以下，5000 元至少能買 10 股）
UNIVERSE_SIZE = 200          # 只掃描前一天成交金額最大的 200 檔
MAX_PICKS = 3                # 最多推薦幾檔

# 進場許可：模擬成績達到以下標準，才通知你可以開始用真錢
READY_MIN_SIGNALS = 20       # 至少累積 20 筆模擬訊號
READY_MIN_WIN_RATE = 50.0    # 勝率至少 50%
READY_MIN_AVG = 0.0          # 平均每筆淨報酬要大於 0%

# ════════════════════════════════════════════════
# 二、系統設定（一般不用改）
# ════════════════════════════════════════════════
TZ = timezone(timedelta(hours=8))          # 台灣時區
DATA_DIR = "data"
STATE_FILE = os.path.join(DATA_DIR, "state.json")
SIGNALS_CSV = os.path.join(DATA_DIR, "signals.csv")   # 每個選股訊號的「模擬」隔日成績
TRADES_CSV = os.path.join(DATA_DIR, "trades.csv")     # 你「真實」買賣的成績
DASHBOARD_JSON = os.path.join(DATA_DIR, "dashboard.json")  # 給看盤畫面讀的最新狀況
PICKS_CSV = os.path.join(DATA_DIR, "picks_history.csv")    # 每天的選股紀錄（歷史選股）

TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
CHAT_ID = str(os.environ.get("TELEGRAM_CHAT_ID", "")).strip()

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/126.0 Mobile Safari/537.36",
    "Accept-Language": "zh-TW,zh;q=0.9",
}

SIGNAL_HEADER = ["訊號日期", "代號", "名稱", "訊號價", "隔日開盤", "早盤最高", "早盤最低",
                 "出場方式", "出場價", "模擬淨報酬%", "是否獲利"]
PICK_HEADER = ["日期", "時間", "代號", "名稱", "推薦價", "漲幅%", "量能倍數", "備註"]
TRADE_HEADER = ["買進日", "賣出日", "代號", "名稱", "股數", "成本價", "賣出價",
                "淨損益(元)", "淨報酬%"]


# ════════════════════════════════════════════════
# 三、小工具
# ════════════════════════════════════════════════
def tw_now():
    """現在的台灣時間"""
    return datetime.now(TZ)


def to_float(x):
    """把 '1,050.00'、'-'、None 這類字串安全轉成數字；轉不了就回傳 None"""
    try:
        if x is None:
            return None
        s = str(x).replace(",", "").strip()
        if s in ("", "-", "--", "---", "X"):
            return None
        return float(s)
    except (ValueError, TypeError):
        return None


def fmt(n, digits=2):
    """數字排版：1050.0 → 1,050；10.55 → 10.55"""
    if n is None:
        return "-"
    if abs(n - round(n)) < 1e-9:
        return f"{int(round(n)):,}"
    return f"{n:,.{digits}f}"


def calc_fee(amount):
    """手續費（無條件捨去，最低 MIN_FEE 元）"""
    return max(MIN_FEE, math.floor(amount * FEE_RATE * FEE_DISCOUNT))


def net_pnl(cost, sell, shares):
    """扣掉買賣手續費 + 證交稅後的淨損益（元）與淨報酬率（%）"""
    buy_amt = cost * shares
    sell_amt = sell * shares
    total_cost = buy_amt + calc_fee(buy_amt)
    proceeds = sell_amt - calc_fee(sell_amt) - math.floor(sell_amt * TAX_RATE)
    pnl = proceeds - total_cost
    return pnl, pnl / total_cost * 100


def shares_for_budget(price, budget=BUDGET):
    """這筆錢大約能買幾股（含手續費）"""
    if not price:
        return 0
    n = int(budget // (price * (1 + FEE_RATE * FEE_DISCOUNT)))
    while n > 0 and n * price + calc_fee(n * price) > budget:
        n -= 1
    return n


# ════════════════════════════════════════════════
# 四、Telegram
# ════════════════════════════════════════════════
def tg_send(text):
    """傳訊息到你的手機（沒設定 Token 時只印在畫面上，方便測試）"""
    print("────── 通知內容 ──────\n" + text + "\n──────────────────────")
    if not TOKEN or not CHAT_ID:
        print("（尚未設定 TELEGRAM_TOKEN / TELEGRAM_CHAT_ID，所以沒有真的送出）")
        return
    for i in range(0, len(text), 3900):      # Telegram 單則上限約 4096 字
        chunk = text[i:i + 3900]
        for attempt in range(3):
            try:
                r = requests.post(
                    f"https://api.telegram.org/bot{TOKEN}/sendMessage",
                    data={"chat_id": CHAT_ID, "text": chunk,
                          "disable_web_page_preview": True},
                    timeout=20)
                if r.ok:
                    break
                print("Telegram 回應錯誤：", r.status_code, r.text)
                if r.status_code in (400, 401, 403):   # Token 或 Chat ID 錯，重試也沒用
                    break
            except Exception as e:
                print("Telegram 連線失敗，重試中：", e)
            time.sleep(2)


# ════════════════════════════════════════════════
# 五、紀錄檔（存在 GitHub 的 data 資料夾）
# ════════════════════════════════════════════════
DEFAULT_STATE = {
    "tg_offset": 0,            # 已讀到第幾則 Telegram 訊息
    "holdings": {},            # 你的持股 {"2330": {"name":..., "cost":..., "shares":..., "buy_date":...}}
    "pending_signals": [],     # 等待隔天驗證的選股訊號
    "last_scan_date": "",
    "last_noon_date": "",
    "last_monitor_date": "",
    "readiness": "",           # "" = 還在觀察期；"ready" = 已通知可進場；"paused" = 成績轉差、已通知暫停
}


def load_state():
    state = json.loads(json.dumps(DEFAULT_STATE))
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, encoding="utf-8") as f:
                state.update(json.load(f))
        except Exception as e:
            print("讀取 state.json 失敗，改用預設值：", e)
    return state


def save_state(state):
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def append_csv(path, header, row):
    os.makedirs(DATA_DIR, exist_ok=True)
    if not os.path.exists(path):
        with open(path, "w", encoding="utf-8-sig", newline="") as f:
            csv.writer(f).writerow(header)
    with open(path, "a", encoding="utf-8", newline="") as f:
        csv.writer(f).writerow(row)


def read_csv(path):
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


# ════════════════════════════════════════════════
# 六、資料來源
#   即時報價：證交所「基本市況報導」MIS（免費、免註冊），失敗時改用 Yahoo
#   歷史資料：證交所「每日收盤行情」MI_INDEX
# ════════════════════════════════════════════════
MIS_URL = "https://mis.twse.com.tw/stock/api/getStockInfo.jsp"
_mis_session = None


def mis_session():
    global _mis_session
    if _mis_session is None:
        s = requests.Session()
        s.headers.update(HEADERS)
        s.headers["Referer"] = "https://mis.twse.com.tw/stock/index.jsp"
        try:
            s.get("https://mis.twse.com.tw/stock/index.jsp", timeout=10)
        except Exception:
            pass
        _mis_session = s
    return _mis_session


def parse_mis(m):
    """把 MIS 回傳的一檔資料整理成好用的格式"""
    code = str(m.get("c", "")).strip()
    if not code:
        return None
    price = to_float(m.get("z"))                       # 最近成交價
    if price is None:                                   # 這 5 秒剛好沒成交 → 用最佳買價代替
        price = to_float(str(m.get("b", "")).split("_")[0])
    if price is None:
        price = to_float(m.get("pz"))
    return {
        "code": code,
        "name": str(m.get("n", code)).strip(),
        "price": price,
        "open": to_float(m.get("o")),
        "high": to_float(m.get("h")),
        "low": to_float(m.get("l")),
        "prev": to_float(m.get("y")),                   # 昨收
        "vol_lots": to_float(m.get("v")) or 0.0,        # 今日累積成交量（張）
        "date": str(m.get("d", "")),                    # 例如 20261130
        "time": str(m.get("t", "")),
    }


def yahoo_quote(code):
    """備援：從 Yahoo Finance 抓報價"""
    symbol = "^TWII" if code == "t00" else f"{code}.TW"
    try:
        r = requests.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}",
                         params={"interval": "1d", "range": "5d"},
                         headers=HEADERS, timeout=15)
        res = r.json()["chart"]["result"][0]
        meta = res["meta"]
        q = res.get("indicators", {}).get("quote", [{}])[0]
        opens = [x for x in (q.get("open") or []) if x is not None]
        t = datetime.fromtimestamp(meta.get("regularMarketTime", 0), TZ)
        vol = meta.get("regularMarketVolume") or 0
        return {
            "code": code,
            "name": meta.get("shortName") or code,
            "price": meta.get("regularMarketPrice"),
            "open": opens[-1] if opens else None,
            "high": meta.get("regularMarketDayHigh"),
            "low": meta.get("regularMarketDayLow"),
            "prev": meta.get("previousClose") or meta.get("chartPreviousClose"),
            "vol_lots": vol / 1000.0,
            "date": t.strftime("%Y%m%d"),
            "time": t.strftime("%H:%M:%S"),
        }
    except Exception as e:
        print(f"Yahoo 備援報價失敗 {code}：{e}")
        return None


def get_quotes(codes):
    """抓一批股票的即時報價。codes 例如 ['2330', '2317']；大盤指數用 't00'"""
    result = {}
    codes = [str(c) for c in codes]
    for i in range(0, len(codes), 50):
        batch = codes[i:i + 50]
        ex_ch = "|".join(f"tse_{c}.tw" for c in batch)
        for attempt in range(3):
            try:
                r = mis_session().get(
                    MIS_URL,
                    params={"ex_ch": ex_ch, "json": "1", "delay": "0",
                            "_": int(time.time() * 1000)},
                    timeout=15)
                for m in r.json().get("msgArray", []):
                    q = parse_mis(m)
                    if q:
                        result[q["code"]] = q
                break
            except Exception as e:
                print(f"MIS 即時報價失敗（第 {attempt + 1} 次）：{e}")
                time.sleep(3)
        time.sleep(1)
    missing = [c for c in codes if c not in result or result[c]["price"] is None]
    for c in missing[:40]:
        q = yahoo_quote(c)
        if q and q.get("price"):
            result[c] = q
    return result


def fetch_daily(day):
    """抓某一天的全市場收盤資料；休市日回傳 None"""
    try:
        r = requests.get("https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX",
                         params={"date": day.strftime("%Y%m%d"),
                                 "type": "ALLBUT0999", "response": "json"},
                         headers=HEADERS, timeout=30)
        j = r.json()
    except Exception as e:
        print(f"收盤行情抓取失敗 {day:%Y-%m-%d}：{e}")
        return None
    stocks, taiex = {}, None
    for t in j.get("tables") or []:
        fields = t.get("fields") or []
        rows = t.get("data") or []
        if "證券代號" in fields and "收盤價" in fields:
            ix = {f: i for i, f in enumerate(fields)}
            for row in rows:
                try:
                    code = str(row[ix["證券代號"]]).strip()
                    close = to_float(row[ix["收盤價"]])
                    vol = to_float(row[ix["成交股數"]])
                    amt = to_float(row[ix["成交金額"]]) or 0
                    if close is None or vol is None:
                        continue
                    stocks[code] = {"name": str(row[ix["證券名稱"]]).strip(),
                                    "close": close, "vol": vol, "amt": amt}
                except (IndexError, KeyError):
                    continue
        elif fields and fields[0] == "指數" and taiex is None:
            for row in rows:
                if str(row[0]).strip() == "發行量加權股價指數":
                    taiex = to_float(row[1])
    if not stocks:
        return None
    return {"date": day.strftime("%Y-%m-%d"), "stocks": stocks, "taiex": taiex}


def get_history(n=5):
    """抓「今天以前」最近 n 個交易日的資料（第 0 筆 = 最近的交易日）"""
    hist = []
    day = tw_now().date() - timedelta(days=1)
    tries = 0
    while len(hist) < n and tries < 20:
        if day.weekday() < 5:                    # 週末跳過
            d = fetch_daily(day)
            if d:
                hist.append(d)
            time.sleep(3)                         # 證交所有頻率限制，慢慢抓
            tries += 1
        day -= timedelta(days=1)
    return hist


def market_is_open_today(idx_q):
    """用大盤報價的日期判斷今天有沒有開盤（可自動避開國定假日）"""
    return bool(idx_q) and idx_q.get("date") == tw_now().strftime("%Y%m%d")


# ════════════════════════════════════════════════
# 六之二、看盤畫面資料（index.html 會讀這個檔）
# ════════════════════════════════════════════════
def write_dashboard(state, quotes=None):
    """把最新報價、持股、今日選股存成 dashboard.json"""
    old = {}
    if os.path.exists(DASHBOARD_JSON):
        try:
            with open(DASHBOARD_JSON, encoding="utf-8") as f:
                old = json.load(f)
        except Exception:
            old = {}
    old_prices = {h["code"]: h for h in old.get("holdings", [])}
    if quotes is None:
        codes = list(state["holdings"]) + ["t00"]
        try:
            quotes = get_quotes(codes)
        except Exception as e:
            print("看盤資料報價失敗：", e)
            quotes = {}

    holdings = []
    for code, h in state["holdings"].items():
        q = quotes.get(code) or {}
        price = q.get("price") or old_prices.get(code, {}).get("price")
        item = dict(h, code=code, price=price,
                    tp=round(h["cost"] * (1 + TAKE_PROFIT_PCT / 100), 2),
                    sl=round(h["cost"] * (1 - STOP_LOSS_PCT / 100), 2))
        if price:
            money, pct = net_pnl(h["cost"], price, h["shares"])
            item.update(net=round(money), net_pct=round(pct, 2),
                        pct=round((price - h["cost"]) / h["cost"] * 100, 2))
        holdings.append(item)

    idx = quotes.get("t00")
    market = old.get("market")
    if idx and idx.get("price") and idx.get("prev"):
        market = {"price": idx["price"], "prev": idx["prev"],
                  "pct": round((idx["price"] - idx["prev"]) / idx["prev"] * 100, 2),
                  "time": idx.get("time", "")}

    data = {
        "updated_at": tw_now().strftime("%Y-%m-%d %H:%M"),
        "market": market,
        "holdings": holdings,
        "picks": state.get("last_picks", {}),
        "config": {"budget": BUDGET, "tp": TAKE_PROFIT_PCT, "sl": STOP_LOSS_PCT,
                   "ready_n": READY_MIN_SIGNALS, "ready_win": READY_MIN_WIN_RATE,
                   "ready_avg": READY_MIN_AVG},
        "readiness": state.get("readiness", ""),
    }
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(DASHBOARD_JSON, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)


def git_push(message="盤中更新看盤資料"):
    """盤中把最新資料推回 GitHub，讓看盤畫面更新（只在 GitHub Actions 上執行）"""
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return
    cmds = [["git", "config", "user.name", "github-actions[bot]"],
            ["git", "config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com"],
            ["git", "add", DATA_DIR],
            ["git", "commit", "-m", message],
            ["git", "pull", "--rebase"],
            ["git", "push"]]
    for c in cmds:
        r = subprocess.run(c, capture_output=True, text=True)
        if r.returncode != 0 and c[1] == "commit":
            return          # 沒有變更就不用推
        if r.returncode != 0:
            print("git 失敗：", " ".join(c), r.stderr[-300:])
            return


# ════════════════════════════════════════════════
# 七、處理你在 Telegram 輸入的指令
# ════════════════════════════════════════════════
HELP_TEXT = (
    "📖 指令說明（直接打字傳給我，不用加斜線）\n"
    "• 買 代號 成本價 股數\n   例：買 2330 1050 4（股數可省略）\n"
    "• 賣 代號 賣出價\n   例：賣 2330 1078\n"
    "• 持股：看目前記錄的持股\n"
    "• 成績：看勝率統計\n"
    "• 清空：清除全部持股紀錄\n"
    "⏳ 我會在下一次排程執行時回覆（最晚當天 20:33 左右）。"
)


def process_commands(state):
    if not TOKEN:
        return
    params = {"timeout": 0}
    if state.get("tg_offset"):
        params["offset"] = state["tg_offset"] + 1
    try:
        r = requests.get(f"https://api.telegram.org/bot{TOKEN}/getUpdates",
                         params=params, timeout=20)
        updates = r.json().get("result", [])
    except Exception as e:
        print("讀取 Telegram 指令失敗：", e)
        return
    for u in updates:
        state["tg_offset"] = max(state.get("tg_offset", 0), u.get("update_id", 0))
        msg = u.get("message") or u.get("edited_message")
        if not msg:
            continue
        if str(msg.get("chat", {}).get("id")) != CHAT_ID:   # 只聽你本人的指令
            continue
        text = (msg.get("text") or "").strip()
        if not text:
            continue
        msg_date = datetime.fromtimestamp(msg.get("date", time.time()), TZ).strftime("%Y-%m-%d")
        try:
            handle_command(state, text, msg_date)
        except Exception as e:
            print("指令處理錯誤：", e)
            tg_send(f"⚠️ 看不懂「{text}」\n\n{HELP_TEXT}")


def handle_command(state, text, msg_date):
    parts = text.replace("　", " ").split()
    cmd = parts[0].lstrip("/").lower()

    if cmd in ("買", "買進", "buy"):
        code = parts[1].upper()
        if not re.fullmatch(r"\d{4,6}[A-Z]?", code):
            raise ValueError("代號格式錯誤")
        cost = float(parts[2])
        shares = int(parts[3]) if len(parts) > 3 else shares_for_budget(cost)
        name = code
        q = get_quotes([code]).get(code)
        if q:
            name = q["name"]
        old = state["holdings"].get(code)
        if old:   # 同一檔加碼 → 算平均成本
            total = old["shares"] + shares
            cost = round((old["cost"] * old["shares"] + cost * shares) / total, 2)
            shares = total
        state["holdings"][code] = {"name": name, "cost": cost, "shares": shares,
                                   "buy_date": msg_date}
        tp = cost * (1 + TAKE_PROFIT_PCT / 100)
        sl = cost * (1 - STOP_LOSS_PCT / 100)
        tg_send(f"✅ 已記錄買進\n{code} {name}\n成本 {fmt(cost)} 元 × {shares} 股\n"
                f"🎯 停利價約 {fmt(tp)}　🛑 停損價約 {fmt(sl)}\n"
                f"隔天 09:05 起我會幫你盯盤。")

    elif cmd in ("賣", "賣出", "sell"):
        code = parts[1].upper()
        price = float(parts[2])
        h = state["holdings"].get(code)
        if not h:
            tg_send(f"🤔 持股紀錄裡沒有 {code}。輸入「持股」可查看目前紀錄。")
            return
        shares = int(parts[3]) if len(parts) > 3 else h["shares"]
        shares = min(shares, h["shares"])
        pnl, pct = net_pnl(h["cost"], price, shares)
        append_csv(TRADES_CSV, TRADE_HEADER,
                   [h["buy_date"], msg_date, code, h["name"], shares, h["cost"], price,
                    round(pnl), round(pct, 2)])
        if shares >= h["shares"]:
            del state["holdings"][code]
        else:
            h["shares"] -= shares
        icon = "🎉" if pnl > 0 else "💪"
        tg_send(f"{icon} 已記錄賣出 {code} {h['name']} {shares} 股\n"
                f"賣價 {fmt(price)}（成本 {fmt(h['cost'])}）\n"
                f"扣手續費和稅後：{'+' if pnl >= 0 else ''}{round(pnl)} 元"
                f"（{pct:+.2f}%）\n\n{stats_text(short=True)}")

    elif cmd in ("持股", "holdings"):
        tg_send(holdings_text(state))

    elif cmd in ("成績", "stats"):
        tg_send(stats_text())

    elif cmd in ("清空", "clear"):
        state["holdings"] = {}
        tg_send("🧹 已清空全部持股紀錄。")

    elif cmd in ("說明", "help", "start"):
        tg_send(HELP_TEXT)

    else:
        raise ValueError("unknown command")


def holdings_text(state):
    if not state["holdings"]:
        return "📭 目前沒有記錄中的持股。"
    lines = ["📒 目前記錄的持股："]
    for code, h in state["holdings"].items():
        lines.append(f"• {code} {h['name']}：{h['shares']} 股，成本 {fmt(h['cost'])}"
                     f"（{h['buy_date']} 買進）")
    return "\n".join(lines)


def _summary(pcts):
    n = len(pcts)
    if n == 0:
        return None
    wins = [x for x in pcts if x > 0]
    losses = [x for x in pcts if x <= 0]
    avg_w = sum(wins) / len(wins) if wins else 0
    avg_l = sum(losses) / len(losses) if losses else 0
    return {"n": n, "win_rate": len(wins) / n * 100, "avg": sum(pcts) / n,
            "avg_win": avg_w, "avg_loss": avg_l,
            "rr": (avg_w / abs(avg_l)) if avg_l else None}


def stats_text(short=False, last_n=30):
    sims = [to_float(r.get("模擬淨報酬%")) for r in read_csv(SIGNALS_CSV)]
    sims = [x for x in sims if x is not None][-last_n:]
    real = [to_float(r.get("淨報酬%")) for r in read_csv(TRADES_CSV)]
    real = [x for x in real if x is not None][-last_n:]
    s1, s2 = _summary(sims), _summary(real)

    def line(title, s):
        if not s:
            return f"{title}：還沒有資料"
        rr = f"{s['rr']:.2f}" if s["rr"] else "-"
        return (f"{title}（近 {s['n']} 筆）\n"
                f"   勝率 {s['win_rate']:.0f}%｜平均每筆 {s['avg']:+.2f}%\n"
                f"   平均賺 {s['avg_win']:+.2f}%／平均賠 "
                + (f"{s['avg_loss']:+.2f}%" if s['avg_loss'] else "-") + f"｜賺賠比 {rr}")

    if short:
        return line("📊 你的真實交易", s2)
    return "📊 成績統計（已扣手續費與證交稅）\n" + line("🤖 選股訊號模擬", s1) + "\n" + line("🙋 你的真實交易", s2)


def check_readiness(state):
    """檢查模擬成績，達標就通知你可以進場；之後若轉差就通知你暫停"""
    sims = [to_float(r.get("模擬淨報酬%")) for r in read_csv(SIGNALS_CSV)]
    sims = [x for x in sims if x is not None][-30:]       # 只看最近 30 筆
    s = _summary(sims)
    n = s["n"] if s else 0
    if n < READY_MIN_SIGNALS:
        return f"🕵️ 觀察期：已累積 {n}/{READY_MIN_SIGNALS} 筆模擬訊號，達標前請先只看不買。"
    good = s["win_rate"] >= READY_MIN_WIN_RATE and s["avg"] > READY_MIN_AVG
    status = state.get("readiness", "")
    if good and status != "ready":
        state["readiness"] = "ready"
        tg_send("🟢【進場許可】模擬成績達標了！\n"
                f"近 {n} 筆訊號：勝率 {s['win_rate']:.0f}%，平均每筆 {s['avg']:+.2f}%（已扣費用）\n\n"
                "👉 可以開始用「小額」真錢試試，例如先只買 1 檔、投入 2,000～3,000 元。\n"
                "👉 之後每天中午的選股清單就可以考慮下單了。\n"
                "⚠️ 過去成績不代表未來，若成績轉差我會再通知你暫停。")
    elif not good and status == "ready":
        state["readiness"] = "paused"
        tg_send("🟡【暫停進場】最近模擬成績轉差\n"
                f"近 {n} 筆訊號：勝率 {s['win_rate']:.0f}%，平均每筆 {s['avg']:+.2f}%\n\n"
                "👉 建議先停止用真錢買，回到只看不買，等成績回穩我會再通知你。\n"
                "（也可以截圖給 Claude 一起調整選股條件）")
    elif good and status == "ready":
        return "🟢 成績維持達標中，可依選股清單小額操作。"
    elif not good:
        return (f"🔴 尚未達標（勝率 {s['win_rate']:.0f}%、平均 {s['avg']:+.2f}%），"
                "請繼續只看不買。")
    return ""


# ════════════════════════════════════════════════
# 八、收盤前選股
# ════════════════════════════════════════════════
def finalize_stale_signals(state, today):
    """如果有舊訊號因排程失敗沒被驗證，標記後移除，避免影響之後的統計"""
    keep = []
    for s in state["pending_signals"]:
        if s["date"] < today:
            append_csv(SIGNALS_CSV, SIGNAL_HEADER,
                       [s["date"], s["code"], s["name"], s["price"], "", "", "",
                        "未追蹤(排程失敗)", "", "", ""])
        else:
            keep.append(s)
    state["pending_signals"] = keep


def run_scan(state, force=False):
    now = tw_now()
    today = now.strftime("%Y-%m-%d")
    if state["last_scan_date"] == today and not force:
        print("今天已經選過股了，略過。")
        return

    # ① 大盤
    idx = get_quotes(["t00"]).get("t00")
    if not idx or idx.get("price") is None or not idx.get("prev"):
        tg_send("⚠️ 抓不到大盤即時資料，今天的選股暫停。")
        return
    if not force and not market_is_open_today(idx):
        print("今天休市。")
        return
    if not force:
        finalize_stale_signals(state, today)

    hist = get_history(5)
    if len(hist) < 5:
        tg_send("⚠️ 歷史資料抓取不完整，今天的選股暫停。")
        return

    idx_now, idx_prev = idx["price"], idx["prev"]
    idx_pct = (idx_now - idx_prev) / idx_prev * 100
    taiex_closes = [h["taiex"] for h in hist if h.get("taiex")]
    idx_ma5 = (sum(taiex_closes[:4]) + idx_now) / 5 if len(taiex_closes) >= 4 else None
    test_note = "（🧪 測試模式：非盤中即時資料，僅供確認程式能跑）\n" if force and not market_is_open_today(idx) else ""
    market_line = (f"大盤 {fmt(idx_now)}（{idx_pct:+.2f}%）"
                   + (f"，5 日均線 {fmt(idx_ma5)}" if idx_ma5 else ""))

    market_ok = idx_pct >= MARKET_MIN_PCT and (idx_ma5 is None or idx_now >= idx_ma5)
    if not market_ok:
        tg_send(f"🌧 今日選股（{now:%H:%M}）\n{test_note}{market_line}\n"
                f"大盤偏弱（下跌超過 {abs(MARKET_MIN_PCT)}% 或跌破 5 日均線）。\n\n"
                f"🙅 今日無符合高勝率標的，建議空手觀望。")
        state["last_scan_date"] = today
        state["last_picks"] = {"date": today, "time": now.strftime("%H:%M"), "items": [],
                               "note": "大盤偏弱，今日空手觀望"}
        if not force:
            append_csv(PICKS_CSV, PICK_HEADER, [today, now.strftime("%H:%M"), "", "", "", "", "",
                                                "大盤偏弱，空手觀望"])
        return

    # ② 建立掃描名單：前一天成交金額最大、流動性足夠的普通股
    latest = hist[0]["stocks"]
    universe = []
    for code, s in latest.items():
        if not re.fullmatch(r"[1-9]\d{3}", code):          # 只要 4 碼普通股，排除 ETF(00 開頭)
            continue
        if not (MIN_PRICE <= s["close"] <= MAX_PRICE):
            continue
        rows = [h["stocks"][code] for h in hist if code in h["stocks"]]
        if len(rows) < 5:
            continue
        avg_vol = sum(r["vol"] for r in rows) / 5
        if avg_vol < MIN_AVG_VOL_LOTS * 1000:
            continue
        universe.append({"code": code, "name": s["name"], "amt": s["amt"],
                         "closes": [r["close"] for r in rows], "avg_vol": avg_vol})
    universe.sort(key=lambda x: x["amt"], reverse=True)
    universe = universe[:UNIVERSE_SIZE]

    quotes = get_quotes([u["code"] for u in universe])
    minutes = (now.hour * 60 + now.minute) - 9 * 60          # 今天開盤過了幾分鐘
    frac = min(max(minutes, 30), 270) / 270                    # 一天交易 270 分鐘

    # ③ 逐檔過濾
    picks = []
    count = {"掃描": len(universe), "漲幅": 0, "均線": 0, "上影線": 0, "量能": 0}
    for u in universe:
        q = quotes.get(u["code"])
        if not q or None in (q["price"], q["prev"], q["open"], q["high"], q["low"]):
            continue
        if not force and q["date"] != now.strftime("%Y%m%d"):
            continue
        p, prev = q["price"], q["prev"]
        pct = (p - prev) / prev * 100
        if not (PCT_MIN <= pct <= PCT_MAX) or p <= q["open"]:       # 漲 2～6% 且收紅 K
            continue
        count["漲幅"] += 1
        ma5 = (sum(u["closes"][:4]) + p) / 5
        vwap = (q["open"] + q["high"] + q["low"] + p) / 4           # 盤中均價（估算）
        if p < ma5 or p < vwap:
            continue
        count["均線"] += 1
        rng = q["high"] - q["low"]
        shadow = q["high"] - p
        shadow_ratio = shadow / rng if rng > 0 else 0
        if shadow_ratio > MAX_UPPER_SHADOW or shadow / prev * 100 > MAX_SHADOW_PCT:
            continue
        prev_day_pct = (u["closes"][0] - u["closes"][1]) / u["closes"][1] * 100
        if prev_day_pct > MAX_PREV_DAY_PCT:
            continue
        count["上影線"] += 1
        vol_ratio = (q["vol_lots"] * 1000 / frac) / u["avg_vol"]
        if vol_ratio < VOL_RATIO_MIN:
            continue
        count["量能"] += 1
        score = min(vol_ratio, 4) + (1 - shadow_ratio) * 2 + (1 if 3 <= pct <= 5 else 0)
        picks.append({"code": u["code"], "name": q["name"] or u["name"], "price": p,
                      "pct": pct, "ma5": ma5, "vwap": vwap, "vol_ratio": vol_ratio,
                      "shadow_pct": shadow / prev * 100, "score": score})

    picks.sort(key=lambda x: x["score"], reverse=True)
    picks = picks[:MAX_PICKS]
    funnel = (f"篩選過程：掃描 {count['掃描']} 檔 → 漲幅符合 {count['漲幅']} → "
              f"站上均線 {count['均線']} → 上影線短 {count['上影線']} → 量能放大 {count['量能']}")

    if not picks:
        tg_send(f"🔍 今日選股（{now:%H:%M}）\n{test_note}{market_line} ✅\n\n"
                f"🙅 今日無符合高勝率標的，建議空手觀望（寧缺勿濫）。\n\n{funnel}")
        state["last_scan_date"] = today
        state["last_picks"] = {"date": today, "time": now.strftime("%H:%M"), "items": [],
                               "note": "今日無符合高勝率標的，空手觀望", "funnel": funnel}
        if not force:
            append_csv(PICKS_CSV, PICK_HEADER, [today, now.strftime("%H:%M"), "", "", "", "", "",
                                                "無符合標的，空手觀望"])
        return

    nums = ["1️⃣", "2️⃣", "3️⃣", "4️⃣"]
    lines = [f"📈 今日零股隔日沖選股（{now:%H:%M}）", test_note + market_line + " ✅", ""]
    for i, s in enumerate(picks):
        n = shares_for_budget(s["price"])
        lines += [
            f"{nums[i]} {s['code']} {s['name']}",
            f"現價 {fmt(s['price'])} 元（{s['pct']:+.2f}%）",
            f"💰 {BUDGET:,} 元約可買 {n} 股（約 {fmt(n * s['price'], 0)} 元）",
            f"✔ 漲幅 {s['pct']:.1f}%，收紅 K",
            f"✔ 量能放大：預估今日量是 5 日均量的 {s['vol_ratio']:.1f} 倍",
            f"✔ 站上 5 日均線 {fmt(s['ma5'])} 與盤中均價(估) {fmt(s['vwap'])}",
            f"✔ 上影線短：離今日最高只差 {s['shadow_pct']:.1f}%",
            f"🎯 停利約 {fmt(s['price'] * (1 + TAKE_PROFIT_PCT / 100))}"
            f"　🛑 停損約 {fmt(s['price'] * (1 - STOP_LOSS_PCT / 100))}",
            f"👉 買了請回覆：買 {s['code']} 成交價 股數",
            "",
        ]
    lines += [
        "📝 提醒：",
        "• 零股請用「限價」下單，價格掛現價或高 1～2 檔，13:30 收盤前完成",
        "• 若分散買 2 檔，每檔股數約減半",
        "• 這是程式篩選結果，不是保證獲利",
        "",
        funnel,
    ]
    tg_send("\n".join(lines))

    state["last_picks"] = {
        "date": today, "time": now.strftime("%H:%M"), "note": "", "funnel": funnel,
        "test": bool(test_note),
        "items": [{"code": s["code"], "name": s["name"], "price": round(s["price"], 2),
                   "pct": round(s["pct"], 2), "vol_ratio": round(s["vol_ratio"], 1),
                   "ma5": round(s["ma5"], 2), "shadow_pct": round(s["shadow_pct"], 2),
                   "shares": shares_for_budget(s["price"]),
                   "tp": round(s["price"] * (1 + TAKE_PROFIT_PCT / 100), 2),
                   "sl": round(s["price"] * (1 - STOP_LOSS_PCT / 100), 2)} for s in picks]}
    if not force:
        for s in picks:
            append_csv(PICKS_CSV, PICK_HEADER, [today, now.strftime("%H:%M"), s["code"], s["name"],
                                                round(s["price"], 2), round(s["pct"], 2),
                                                round(s["vol_ratio"], 1), ""])
        for s in picks:
            state["pending_signals"].append({"date": today, "code": s["code"],
                                             "name": s["name"], "price": round(s["price"], 2)})
        state["last_scan_date"] = today


# ════════════════════════════════════════════════
# 九、隔日早盤監控（停利 / 停損 / 衝高回落 / 時間出場）
# ════════════════════════════════════════════════
def run_monitor(state, force=False):
    now = tw_now()
    today = now.strftime("%Y-%m-%d")
    if state["last_monitor_date"] == today and not force:
        print("今天已經監控過了。")
        return
    start = now.replace(hour=9, minute=5, second=0, microsecond=0)
    end = now.replace(hour=11, minute=30, second=0, microsecond=0)
    if now >= end:
        run_status(state)
        return
    if now < start:
        wait = (start - now).total_seconds()
        print(f"等待到 09:05 開始監控（{int(wait)} 秒）")
        time.sleep(wait)

    process_commands(state)
    idx = get_quotes(["t00"]).get("t00")
    if not market_is_open_today(idx):
        print("今天休市，不監控。")
        return

    holdings = {c: h for c, h in state["holdings"].items() if h.get("buy_date", "") < today}
    sims = [s for s in state["pending_signals"] if s["date"] < today]
    if not holdings and not sims:
        print("沒有需要監控的股票。")
        state["last_monitor_date"] = today
        return

    if holdings:
        names = "、".join(f"{c} {h['name']}" for c, h in holdings.items())
        tg_send(f"🔔 早盤監控開始（{tw_now():%H:%M}）\n盯盤中：{names}\n"
                f"🎯 +{TAKE_PROFIT_PCT}% 停利／🛑 -{STOP_LOSS_PCT}% 停損／衝高回落都會通知你。")

    alerts, peak, sim_state = {}, {}, {}
    last_cmd = time.time()
    last_push = 0
    t_exit = now.replace(hour=TIME_EXIT[0], minute=TIME_EXIT[1], second=0, microsecond=0)

    while True:
        now = tw_now()
        codes = sorted(set(holdings) | {s["code"] for s in sims})
        quotes = get_quotes(codes) if codes else {}

        # ── 你的真實持股 ──
        for code, h in list(holdings.items()):
            q = quotes.get(code)
            if not q or q["price"] is None:
                continue
            p, cost = q["price"], h["cost"]
            pnl_pct = (p - cost) / cost * 100
            peak[code] = max(peak.get(code, p), p, q["high"] or p)
            peak_pct = (peak[code] - cost) / cost * 100
            money, net_pct = net_pnl(cost, p, h["shares"])
            a = alerts.setdefault(code, set())
            head = f"{code} {h['name']}｜現價 {fmt(p)}（成本 {fmt(cost)}，{pnl_pct:+.2f}%）"
            tail = f"\n若現在賣出，扣費用後約 {round(money):+} 元（{net_pct:+.2f}%）\n賣完請回覆：賣 {code} 成交價"

            if pnl_pct <= -STOP_LOSS_PCT and "sl" not in a:
                tg_send(f"🛑【停損】請立刻賣出！\n{head}\n已跌破 -{STOP_LOSS_PCT}%，小賠出場，避免變大賠。{tail}")
                a.add("sl")
            elif pnl_pct >= TAKE_PROFIT_PCT and "tp" not in a:
                tg_send(f"🎯【停利】達標，建議賣出！\n{head}\n已達 +{TAKE_PROFIT_PCT}% 目標。{tail}")
                a.add("tp")
            elif (peak_pct >= TRAIL_START_PCT and peak_pct - pnl_pct >= TRAIL_DROP_PCT
                  and pnl_pct > 0 and "trail" not in a):
                tg_send(f"📉【衝高回落】建議賣出保住獲利\n{head}\n"
                        f"今天最高曾到 +{peak_pct:.2f}%，已回落 {peak_pct - pnl_pct:.2f}%。{tail}")
                a.add("trail")
            if now >= t_exit and "time" not in a and not (a & {"sl", "tp", "trail"}):
                tg_send(f"⏰【時間到】{TIME_EXIT[0]}:{TIME_EXIT[1]:02d} 了\n{head}\n"
                        f"隔日沖不留戀，建議 11:30 前出場。{tail}")
                a.add("time")

        # ── 昨天選股訊號的模擬成績（不管你有沒有買都會記錄）──
        for s in sims:
            q = quotes.get(s["code"])
            if not q or q["price"] is None:
                continue
            st = sim_state.setdefault(s["code"], {"open": q["open"], "high": q["high"],
                                                  "low": q["low"], "result": None, "exit": None})
            st["high"] = max(x for x in (st["high"], q["high"], q["price"]) if x is not None)
            st["low"] = min(x for x in (st["low"], q["low"], q["price"]) if x is not None)
            if st["open"] is None:
                st["open"] = q["open"]
            st["last"] = q["price"]
            if st["result"] is None:
                entry = s["price"]
                tp = entry * (1 + TAKE_PROFIT_PCT / 100)
                sl = entry * (1 - STOP_LOSS_PCT / 100)
                op = st["open"] or entry
                if st["low"] <= sl:          # 保守算法：同時碰到停利和停損時，當作先停損
                    st["result"], st["exit"] = "停損", min(sl, op)
                elif st["high"] >= tp:
                    st["result"], st["exit"] = "停利", max(tp, op)
                elif (st["high"] - entry) / entry * 100 >= TRAIL_START_PCT and \
                        (st["high"] - q["price"]) / entry * 100 >= TRAIL_DROP_PCT and q["price"] > entry:
                    st["result"], st["exit"] = "衝高回落", q["price"]

        sims_done = all(sim_state.get(s["code"], {}).get("result") for s in sims)
        if now >= end or (not holdings and sims_done):
            break

        if time.time() - last_push > 600:           # 每 10 分鐘更新一次看盤畫面
            try:
                write_dashboard(state, quotes=dict(quotes, t00=get_quotes(["t00"]).get("t00")))
                save_state(state)
                git_push()
            except Exception as e:
                print("看盤資料更新失敗：", e)
            last_push = time.time()

        if time.time() - last_cmd > 300:            # 每 5 分鐘讀一次你的 Telegram 指令
            process_commands(state)
            holdings = {c: state["holdings"][c] for c in holdings if c in state["holdings"]}
            last_cmd = time.time()
        time.sleep(60)

    # ── 收工：寫入模擬成績 ──
    if sims:
        lines = ["📊 昨日選股訊號・早盤模擬結果（已扣費用）"]
        for s in sims:
            st = sim_state.get(s["code"])
            if not st or st.get("last") is None:
                continue
            if not st["result"]:
                st["result"], st["exit"] = "11:30出場", st["last"]
            n = max(1, shares_for_budget(s["price"]))
            _, pct = net_pnl(s["price"], st["exit"], n)
            win = "是" if pct > 0 else "否"
            append_csv(SIGNALS_CSV, SIGNAL_HEADER,
                       [s["date"], s["code"], s["name"], s["price"], st["open"], round(st["high"], 2),
                        round(st["low"], 2), st["result"], round(st["exit"], 2), round(pct, 2), win])
            lines.append(f"{'✅' if pct > 0 else '❌'} {s['code']} {s['name']}："
                         f"{st['result']} {fmt(s['price'])}→{fmt(st['exit'])}（{pct:+.2f}%）")
        state["pending_signals"] = [s for s in state["pending_signals"] if s["date"] >= today]
        lines += ["", stats_text()]
        tg_send("\n".join(lines))
        note = check_readiness(state)
        if note:
            tg_send(note)

    state["last_monitor_date"] = today


def run_status(state):
    """立刻回報持股目前損益（手動測試用）"""
    if not state["holdings"]:
        tg_send("📭 目前沒有記錄中的持股。")
        return
    quotes = get_quotes(list(state["holdings"]))
    lines = [f"📋 持股即時狀況（{tw_now():%m/%d %H:%M}）"]
    for code, h in state["holdings"].items():
        q = quotes.get(code)
        if not q or q["price"] is None:
            lines.append(f"• {code} {h['name']}：抓不到報價")
            continue
        money, pct = net_pnl(h["cost"], q["price"], h["shares"])
        lines.append(f"• {code} {h['name']}：現價 {fmt(q['price'])}，成本 {fmt(h['cost'])}，"
                     f"扣費用後 {round(money):+} 元（{pct:+.2f}%）")
    tg_send("\n".join(lines))


# ════════════════════════════════════════════════
# 十、12:00 午休提醒
# ════════════════════════════════════════════════
def run_noon(state, force=False):
    today = tw_now().strftime("%Y-%m-%d")
    if state["last_noon_date"] == today and not force:
        return
    if not force:
        idx = get_quotes(["t00"]).get("t00")
        if not market_is_open_today(idx):
            print("今天休市，不提醒。")
            return
    lines = ["⏰ 午休提醒"]
    if state["holdings"]:
        lines += ["你還有記錄中「沒賣出」的持股：", holdings_text(state).split("\n", 1)[1],
                  "👉 如果已經賣了，請回覆：賣 代號 賣出價", "👉 還沒賣的話，打開國泰 App 確認一下！"]
    else:
        lines.append("目前沒有未賣出的持股 👍")
    lines += ["", "📋 12:20～12:45 會推播今日選股清單，13:30 收盤前決定要不要買。",
              "", stats_text()]
    note = check_readiness(state)
    if note:
        lines += ["", note]
    tg_send("\n".join(lines))
    state["last_noon_date"] = today



# ════════════════════════════════════════════════
# 十之二、演習模式：用假資料示範一整天會收到的通知（不會動到真實紀錄）
# ════════════════════════════════════════════════
def run_demo():
    import tempfile
    g = globals()
    saved = {k: g[k] for k in ("DATA_DIR", "STATE_FILE", "SIGNALS_CSV", "TRADES_CSV",
                               "DASHBOARD_JSON", "tw_now", "get_quotes", "get_history", "tg_send")}
    real_send = saved["tg_send"]
    tmp = tempfile.mkdtemp()
    g["DATA_DIR"] = tmp
    g["STATE_FILE"] = os.path.join(tmp, "state.json")
    g["SIGNALS_CSV"] = os.path.join(tmp, "signals.csv")
    g["TRADES_CSV"] = os.path.join(tmp, "trades.csv")
    g["DASHBOARD_JSON"] = os.path.join(tmp, "dashboard.json")

    clock = [datetime(2026, 12, 1, 12, 35, tzinfo=TZ)]
    g["tw_now"] = lambda: clock[0]
    real_sleep = time.sleep
    names = {"9901": "範例甲", "9902": "範例乙", "9903": "範例丙"}
    bases = {"9901": 100.0, "9902": 50.0, "9903": 80.0}
    phase = {"day": 0}

    def fake_hist(n=5):
        out = []
        for k in range(5):
            st = {c: {"name": names[c], "close": bases[c] * (1 - 0.004 * k),
                      "vol": 3_000_000, "amt": bases[c] * 3e6} for c in names}
            out.append({"date": "", "stocks": st, "taiex": 27000 - 40 * k})
        return out

    def fake_quotes(codes):
        d = clock[0].strftime("%Y%m%d")
        r = {}
        mins = clock[0].hour * 60 + clock[0].minute - 545
        for c in codes:
            if c == "t00":
                r[c] = {"code": c, "name": "加權", "price": 27180, "open": 27050, "high": 27200,
                        "low": 27020, "prev": 27050, "vol_lots": 0, "date": d, "time": ""}
                continue
            b = bases.get(c, 100.0)
            if phase["day"] == 0:
                p = b * 1.038
                r[c] = {"code": c, "name": names.get(c, c), "price": p, "open": b * 1.01,
                        "high": p * 1.002, "low": b * 1.005, "prev": b, "vol_lots": 4200,
                        "date": d, "time": ""}
            else:
                e = b * 1.038
                if c == "9901":   # 上漲達標 → 停利
                    p = e * (1 + 0.0009 * mins)
                elif c == "9902":  # 下跌 → 停損
                    p = e * (1 - 0.0006 * mins)
                else:              # 衝高回落
                    p = e * (1 + 0.0008 * min(mins, 25) - 0.0009 * max(0, mins - 25))
                r[c] = {"code": c, "name": names.get(c, c), "price": p, "open": e,
                        "high": max(e, p), "low": min(e, p), "prev": e, "vol_lots": 3000,
                        "date": d, "time": ""}
        return r

    def demo_send(text):
        real_send("🧪【演習・假資料】\n" + text)
        real_sleep(1.5)

    def fast_sleep(sec):
        clock[0] += timedelta(seconds=max(sec, 1))

    g["get_history"] = fake_hist
    g["get_quotes"] = fake_quotes
    g["tg_send"] = demo_send
    time.sleep = fast_sleep
    try:
        real_send("🎬 演習開始！以下用「假股票、假價格」示範一個完整交易日會收到的通知，"
                  "不會影響你的真實紀錄。")
        real_sleep(1.5)
        st = json.loads(json.dumps(DEFAULT_STATE))
        clock[0] = datetime(2026, 12, 1, 11, 50, tzinfo=TZ)
        run_noon(st, force=True)
        clock[0] = datetime(2026, 12, 1, 12, 35, tzinfo=TZ)
        run_scan(st)
        demo_send("（為了示範各種賣出通知，假設你三檔都買了一點，並傳了：\n"
                  "買 9901 103.8 16\n買 9902 51.9 32\n買 9903 83.04 20）")
        handle_command(st, "買 9901 103.8 16", "2026-12-01")
        handle_command(st, "買 9902 51.9 32", "2026-12-01")
        handle_command(st, "買 9903 83.04 20", "2026-12-01")
        phase["day"] = 1
        clock[0] = datetime(2026, 12, 2, 8, 50, tzinfo=TZ)
        run_monitor(st)
        demo_send("（假設你收到通知後都賣掉了，並傳了：\n賣 9901 106.5\n賣 9902 51.1\n賣 9903 83.8）")
        handle_command(st, "賣 9901 106.5", "2026-12-02")
        handle_command(st, "賣 9902 51.1", "2026-12-02")
        handle_command(st, "賣 9903 83.8", "2026-12-02")
        real_send("🎬 演習結束！真正的通知從下一個交易日開始，不會有「演習」字樣。\n"
                  "實際上不一定每天都有選股，也不一定每檔都會觸發停利或停損。")
    finally:
        time.sleep = real_sleep
        for k, v in saved.items():
            g[k] = v

# ════════════════════════════════════════════════
# 十一、主程式：依照現在時間決定要做什麼
# ════════════════════════════════════════════════
def auto_dispatch(state):
    now = tw_now()
    if now.weekday() >= 5:            # 週末只同步指令
        return
    hm = now.hour * 60 + now.minute
    today = now.strftime("%Y-%m-%d")
    if 8 * 60 + 30 <= hm < 11 * 60 + 30:
        run_monitor(state)
    elif 11 * 60 + 30 <= hm < 12 * 60 + 15:
        run_noon(state)
    elif 12 * 60 + 15 <= hm < 13 * 60 + 22:
        run_noon(state)               # 如果午休提醒被延遲沒發，先補發
        run_scan(state)
    elif 13 * 60 + 22 <= hm < 13 * 60 + 30 and state["last_scan_date"] != today:
        idx = get_quotes(["t00"]).get("t00")
        if market_is_open_today(idx):
            tg_send("⚠️ 今天的選股排程被 GitHub 延遲，已來不及在收盤前下單，今日跳過。")
            state["last_scan_date"] = today


def main():
    mode = (sys.argv[1] if len(sys.argv) > 1 else "auto").strip().lower()
    print(f"執行模式：{mode}，台灣時間 {tw_now():%Y-%m-%d %H:%M:%S}")
    state = load_state()
    try:
        process_commands(state)
        if mode == "test":
            tg_send("✅ 測試成功！你的手機可以收到通知了。\n\n" + HELP_TEXT)
        elif mode == "scan":
            run_scan(state, force=True)
        elif mode == "monitor":
            run_monitor(state, force=True)
        elif mode == "noon":
            run_noon(state, force=True)
        elif mode == "status":
            run_status(state)
        elif mode == "sync":
            pass
        elif mode == "demo":
            run_demo()
        else:
            auto_dispatch(state)
    except Exception as e:
        traceback.print_exc()
        tg_send(f"⚠️ 程式發生錯誤：{e}\n（到 GitHub 的 Actions 頁面可以看詳細紀錄）")
    finally:
        try:
            write_dashboard(state)
        except Exception as e:
            print("看盤資料寫入失敗：", e)
        save_state(state)


if __name__ == "__main__":
    main()
