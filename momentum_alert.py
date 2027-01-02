#!/usr/bin/env python3
"""
アメ株モメンタムスクリーナー（場中アラート）

TT@tradetool 型のRSセットアップを再現し、米国市場の場中30分ごとに
「前日の引けで買いゾーンにいた銘柄」が買いの合図を出したら Discord に通知する。

合図（作者のAIシグナルに合わせた日中版）
  R2G     : 前日終値より下で寄り付き、現在値が前日終値を回復
  高値抜け : 現在値が前日高値を上抜け
  21EMA奪還: 21EMAより下で寄り付き、現在値が21EMAを上抜け（作者のRBRK 12/8の買い方）
             当日の21EMA = EMA21[1] + 2/22×(価格−EMA21[1]) なので、
             「寄り < EMA21[1] かつ 現在値 > EMA21[1]」と同じ判定になる
  QQQが21EMAと10週MAの両方より下、または決算まで7営業日以内なら「⛔ 見送り」として表示（作者のフィルター）
  通知は1銘柄につき1日1回。価格が 買いレンジ上限＋0.5ATR を超えていたら通知しない（追いかけ買い防止）

買いゾーン（前日の引け時点）
  21EMA[1] − 0.5×ATR[1] 〜 21EMA[1] + 1.0×ATR[1] の中に前日終値がある
  21EMA[1] の傾き（1日・ATR単位）が −0.03 以上（横ばい以上）
損切り = 買いレンジ下限、目標 = 価格 + 2 ×（価格 − 損切り）

データ: TradingView の公開スキャナー（認証なし）
環境変数:
  DISCORD_US_WEBHOOK_URL  通知先（未設定ならコンソール出力のみ）
  MODE                    LIVE（既定）/ TEST（時間チェックなし・重複送信あり・ログ書かない）/ DRY（送信しない）
"""
from __future__ import annotations

import csv
import datetime as dt
import json
import math
import os
import sys
import time
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

ROOT = Path(__file__).resolve().parent
STATE_PATH = ROOT / "state" / "sent.json"
LOG_PATH = ROOT / "signal_log.csv"
WATCHLIST_PATH = ROOT / "watchlist.txt"
THEME_PATH = ROOT / "themes.txt"
BANDS_PATH = ROOT / "state" / "bands.json"
YF_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{t}?range=1y&interval=1d"
ET = ZoneInfo("America/New_York")
JST = ZoneInfo("Asia/Tokyo")

# ---------------- 設定（作者に合わせた初期値） ----------------
CFG = {
    "rs_min": 80,          # RS下限（オンデック銘柄には適用しない）
    "px_min": 10.0,        # 株価下限
    "dv_min_m": 80.0,      # 30日平均売買代金の下限（百万ドル）
    "atr_pct_min": 3.0,    # ATR% 下限
    "wk_max_pct": 30.0,    # 週足終値が10週線から何%以内
    "slope_min": -0.03,    # 21EMA傾き下限（1日・ATR単位）
    "zone_lo": -0.5,       # 買いゾーン下限（21EMAからATR倍）
    "zone_hi": 1.0,        # 買いゾーン上限
    "earn_days": 7,        # 決算までこの営業日数以内なら見送り表示
    "honmei_max": 3,       # 本命は1日あたり最大この件数
    "honmei_min": 4.0,     # 本命にする最低点
    "bo_days": 10,         # ベース上抜け：直近何日の高値を抵抗線とみるか
    "bo_ext_max": 2.0,     # ベース上抜け：21EMAから何ATRまでなら追いかけにならないとみるか
    "bo_last_min": 65,
    "bo_max_fetch": 80,    # ベース上抜け：日足を取りに行く最大銘柄数（RSの高い順）     # ベース上抜け：引けの何分前から判定するか（終値に近い値で確認する）
    "trim_x": 7.0,         # 50日ATR倍率がこの倍以上でトリミング目安（作者のNTSKの利確基準）
    "trim_days": 10,       # トリミング目安：過去何日の本命を見るか
    "risk_max": 5.0,       # 損切りまでの幅がこの%を超えたら⚠️（作者：5%超の損失は原則避ける）
    "rvol_min": 1.5,       # 同時刻比の出来高がこの倍率以上で加点
    "gap_pct": 1.0,        # QQQがこの%以上ギャップアップした日は注意の印
    "chase_atr": 0.5,      # 合図時の価格が 買いレンジ上限＋この×ATR を超えたら追いかけ買いとして通知しない
    "univ_px_min": 1.0,    # RS母集団：株価下限
    "univ_vol_min": 50_000,   # RS母集団：30日平均出来高下限
    "max_embeds": 10,      # Discord 1メッセージあたりの銘柄数
}

COLS = [
    "name", "close", "open", "high", "low", "close[1]", "high[1]", "low[1]",
    "EMA21[1]", "EMA21[2]", "ATR[1]", "EMA50", "EMA200",
    "Perf.3M", "Perf.6M", "Perf.Y", "SMA10|1W", "average_volume_30d_calc",
    "exchange", "type", "is_primary", "relative_volume_intraday|5",
]

# NYSE 休場日（2026〜2027）
HOLIDAYS = {
    "2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03", "2026-05-25", "2026-06-19",
    "2026-07-03", "2026-09-07", "2026-11-26", "2026-12-25",
    "2027-01-01", "2027-01-18", "2027-02-15", "2027-03-26", "2027-05-31", "2027-06-18",
    "2027-07-05", "2027-09-06", "2027-11-25", "2027-12-24",
}
EARLY_CLOSE = {"2026-11-27": (13, 0), "2026-12-24": (13, 0), "2027-11-26": (13, 0)}

SCAN_URL = "https://scanner.tradingview.com/america/scan"
HEADERS = {
    "Content-Type": "application/json",
    "Origin": "https://www.tradingview.com",
    "Referer": "https://www.tradingview.com/",
    "User-Agent": "Mozilla/5.0 (compatible; us-momentum-screener/1.0)",
}


# ---------------- 時間 ----------------
def mins_to_close(now_et: dt.datetime) -> float:
    close_h, close_m = EARLY_CLOSE.get(now_et.date().isoformat(), (16, 0))
    end = now_et.replace(hour=close_h, minute=close_m, second=0, microsecond=0)
    return (end - now_et).total_seconds() / 60


def market_window(now_et: dt.datetime) -> tuple[bool, str]:
    """寄り30分後〜引け（＋5分）の間だけ True。"""
    d = now_et.date().isoformat()
    if now_et.weekday() >= 5:
        return False, "週末"
    if d in HOLIDAYS:
        return False, "休場日"
    close_h, close_m = EARLY_CLOSE.get(d, (16, 0))
    start = now_et.replace(hour=9, minute=55, second=0, microsecond=0)
    end = now_et.replace(hour=close_h, minute=close_m, second=0, microsecond=0) + dt.timedelta(minutes=5)
    if not (start <= now_et <= end):
        return False, f"時間外（ET {now_et:%H:%M}）"
    return True, "場中"


# ---------------- データ取得 ----------------
EXTRA_COLS = ["earnings_release_next_date"]   # 取れなければ外して再取得する
_extra_ok = True


def scan(price_lo: float, price_hi: float | None) -> list[dict]:
    global _extra_ok
    flt = [
        {"left": "type", "operation": "in_range", "right": ["stock", "dr", "fund"]},  # RS母集団はETF・ADRも含める（作者のRSに合わせる）
        {"left": "exchange", "operation": "in_range", "right": ["NASDAQ", "NYSE", "AMEX"]},
        {"left": "average_volume_30d_calc", "operation": "egreater", "right": CFG["univ_vol_min"]},
        {"left": "close", "operation": "egreater", "right": price_lo},
    ]
    if price_hi is not None:
        flt.append({"left": "close", "operation": "less", "right": price_hi})
    body = {
        "filter": flt,
        "markets": ["america"],
        "symbols": {"query": {"types": []}, "tickers": []},
        "columns": COLS + (EXTRA_COLS if _extra_ok else []),
        "sort": {"sortBy": "name", "sortOrder": "asc"},
        "range": [0, 5000],
        "options": {"lang": "en"},
    }
    for i in range(3):
        try:
            r = requests.post(SCAN_URL, headers=HEADERS, data=json.dumps(body), timeout=60)
            if r.status_code == 400 and _extra_ok:
                print(f"追加列が使えないため外します: {r.text[:200]}", file=sys.stderr)
                _extra_ok = False
                body["columns"] = COLS
                r = requests.post(SCAN_URL, headers=HEADERS, data=json.dumps(body), timeout=60)
            r.raise_for_status()
            js = r.json()
            out = []
            for row in js.get("data", []):
                d = dict(zip(body["columns"], row["d"]))
                d["symbol"] = row["s"]
                out.append(d)
            return out
        except Exception as e:  # noqa: BLE001
            print(f"スキャン失敗（{price_lo}〜{price_hi}）{i + 1}回目: {e}", file=sys.stderr)
            time.sleep(5 * (i + 1))
    raise RuntimeError("TradingView スキャナーから取得できませんでした")


def fetch_universe() -> list[dict]:
    rows, seen = [], set()
    for lo, hi in [(CFG["univ_px_min"], 5), (5, 20), (20, 80), (80, None)]:
        for r in scan(lo, hi):
            if r["symbol"] not in seen and r.get("is_primary") is not False:
                seen.add(r["symbol"])
                rows.append(r)
    if len(rows) < 500:
        raise RuntimeError(f"取得できた銘柄が少なすぎます（{len(rows)}件）。スキャナーの仕様変更の可能性があります")
    return rows


MKT_COLS = ["close", "close[1]", "open", "EMA21", "EMA21[1]", "SMA10|1W"]


def fetch_market() -> dict | None:
    """QQQ の地合い。取れなければ None（フィルターなしで続行）。"""
    body = {"symbols": {"tickers": ["NASDAQ:QQQ"], "query": {"types": []}}, "columns": MKT_COLS}
    try:
        r = requests.post(SCAN_URL, headers=HEADERS, data=json.dumps(body), timeout=30)
        r.raise_for_status()
        return dict(zip(MKT_COLS, r.json()["data"][0]["d"]))
    except Exception as e:  # noqa: BLE001
        print(f"QQQ取得失敗: {e}", file=sys.stderr)
        return None


def market_block(q: dict | None) -> str | None:
    """作者のQQQフィルター：終値（前日）または現在値が 21EMA と 10週MA の両方を下回れば新規禁止。"""
    if not q:
        return None
    w = num(q.get("SMA10|1W"))
    c1, e1 = num(q.get("close[1]")), num(q.get("EMA21[1]"))
    px, e = num(q.get("close")), num(q.get("EMA21"))
    if w is None:
        return None
    if None not in (c1, e1) and c1 < e1 and c1 < w:
        return f"QQQ終値 {c1:.2f} < 21EMA {e1:.2f} かつ < 10週MA {w:.2f}"
    if None not in (px, e) and px < e and px < w:
        return f"QQQ場中 {px:.2f} < 21EMA {e:.2f} かつ < 10週MA {w:.2f}"
    return None


def gap_note(q: dict | None) -> str | None:
    """作者の注意：QQQ が前日終値より1%以上高く寄り付いた日は失速しやすい（見送りではなく注意）。"""
    if not q:
        return None
    o, c1 = num(q.get("open")), num(q.get("close[1]"))
    if None in (o, c1) or c1 <= 0:
        return None
    g = (o / c1 - 1) * 100
    if g >= CFG["gap_pct"]:
        return f"QQQギャップアップ +{g:.1f}%（失速注意・押し目の安値切り上げ待ち）"
    return None


def earnings_days(r: dict, today: dt.date) -> int | None:
    """次の決算までの営業日数（土日を除く）。データがなければ None。"""
    ts = num(r.get("earnings_release_next_date"))
    if ts is None:
        return None
    d = dt.datetime.fromtimestamp(ts, ET).date()
    if d < today:
        return None
    return sum(1 for i in range((d - today).days) if (today + dt.timedelta(days=i)).weekday() < 5)


# ---------------- 21EMA帯（参考表示） ----------------
def ema(vals: list[float], n: int = 21) -> float | None:
    vals = [v for v in vals if v is not None]
    if len(vals) < n:
        return None
    e = sum(vals[:n]) / n
    k = 2 / (n + 1)
    for v in vals[n:]:
        e += k * (v - e)
    return e


def bands_from_bars(ts: list[int], highs: list, lows: list, today: dt.date,
                    closes: list | None = None) -> dict | None:
    """前日までの日足で、高値の21EMA（Highバンド）と安値の21EMA（Lowバンド）を計算。
    終値があれば、ステージ分析の30週線（週末終値の30本平均）と、その1週間前の値も出す。"""
    hs, ls, wk = [], [], {}
    closes = closes or [None] * len(ts)
    for t, h, l, c in zip(ts, highs, lows, closes):
        d = dt.datetime.fromtimestamp(t, ET).date()
        if d >= today or h is None or l is None:
            continue
        hs.append(h); ls.append(l)
        if c is not None:
            wk[d.isocalendar()[:2]] = c                     # 各週の最後の終値
    hi, lo = ema(hs), ema(ls)
    if not (hi and lo):
        return None
    out = {"hi": round(hi, 4), "lo": round(lo, 4)}
    n = CFG["bo_days"]
    if len(hs) >= n:
        out["hh"] = round(max(hs[-n:]), 4)                  # 前日までの直近n日の高値（抵抗線）
    w = list(wk.values())
    if len(w) >= 31:
        out["w30"] = round(sum(w[-30:]) / 30, 4)
        out["w30_prev"] = round(sum(w[-31:-1]) / 30, 4)
    return out


def fetch_bands(tickers: list[str], today: dt.date) -> dict:
    """作者の21EMA構造（High/Lowバンド）を参考値として取得。1日1回だけ取り、state/bands.json に保存。
    取れなかった銘柄は表示しないだけで、判定には使わない。"""
    try:
        cache = json.loads(BANDS_PATH.read_text())
    except Exception:  # noqa: BLE001
        cache = {}
    if cache.get("date") != today.isoformat():
        cache = {"date": today.isoformat(), "b": {}}
    got = cache["b"]
    for t in tickers:
        if t in got:
            continue
        try:
            r = requests.get(YF_URL.format(t=t.replace(".", "-")), headers=HEADERS, timeout=15)
            r.raise_for_status()
            res = r.json()["chart"]["result"][0]
            q = res["indicators"]["quote"][0]
            got[t] = bands_from_bars(res["timestamp"], q["high"], q["low"], today, q.get("close"))
        except Exception as e:  # noqa: BLE001
            print(f"帯の取得失敗 {t}: {e}", file=sys.stderr)
            got[t] = None
        time.sleep(0.2)
    try:
        BANDS_PATH.parent.mkdir(parents=True, exist_ok=True)
        BANDS_PATH.write_text(json.dumps(cache, ensure_ascii=False))
    except Exception:  # noqa: BLE001
        pass
    return got


def honmei_score(c: dict, sigs: list[str]) -> float:
    """本命の点数（初期版。結果を見ながら育てる）。"""
    r, z = c["r"], c["z"]
    sc = 0.0
    sc += 3 if c.get("deck") else (2 if c.get("theme") else 0)            # 作者のリスト・テーマ
    sc += max(0, ((c.get("rs") or 0) - 80) / 5)                          # RS 80→0点, 99→3.8点
    sc += 2 if ("R2G" in sigs or "21EMA奪還" in sigs) else 0              # 押し目からの切り返し
    sc += 1 if "高値抜け" in sigs else 0
    sc += 2 if "ベース上抜け" in sigs else 0                                # もみ合いの上値（直近10日高値）を引け前に上抜け
    sc += 1 if (z.get("slope") or 0) > 0 else 0                           # 21EMAが上向き
    b = c.get("band")
    if b and r["close"] > b["hi"]:
        sc += 1                                                          # Highバンドの上
    st = stage(c)
    sc += 1 if st == 2 else (-1 if st == 4 else 0)                       # ステージ2で加点、30週線が下向きなら減点
    rv = num(r.get("relative_volume_intraday|5"))
    sc += 1 if rv is not None and rv >= CFG["rvol_min"] else 0           # 出来高の急増（同時刻比）
    px = r["close"]
    risk_pct = (px - z["lo"]) / px * 100 if px else 99
    sc -= max(0, (risk_pct - 4) / 2)                                     # リスク%が大きいほど減点
    sc -= 2 if risk_pct > CFG["risk_max"] else 0                         # 作者の基準（損失5%超は原則避ける）を超えたら大きく減点
    return round(sc, 2)


def stage(c: dict) -> int | None:
    """ステージ分析（簡易）：30週線が上向きで株価がその上＝2、30週線が下向き＝4、それ以外＝1/3（None）。"""
    b = c.get("band") or {}
    w, wp = b.get("w30"), b.get("w30_prev")
    if not (w and wp):
        return None
    if w > wp and c["r"]["close"] > w:
        return 2
    if w < wp:
        return 4
    return None


def stage_text(c: dict) -> str:
    st = stage(c)
    w = (c.get("band") or {}).get("w30")
    rv = num(c["r"].get("relative_volume_intraday|5"))
    s1 = {2: "ステージ2", 4: "30週線↓"}.get(st, "—") + (f"（30週 {w:.2f}）" if w else "")
    return s1 + (f"／出来高 {rv:.1f}倍" if rv is not None else "")


def band_text(c: dict) -> str | None:
    b = c.get("band")
    return f"{b['hi']:.2f} / {b['lo']:.2f}" if b else None


# ---------------- 計算 ----------------
def num(x):
    return x if isinstance(x, (int, float)) and math.isfinite(x) else None


def rs_scores(rows: list[dict]) -> dict[str, int]:
    """0.4×3M + 0.2×6M + 0.4×12M を母集団（株・ADR・ETF）で1〜99の順位に。
    作者の12/10プラン27銘柄のRSで当てはめ、平均誤差1.3・偏り0になった組み合わせ。"""
    sc = []
    for r in rows:
        p3, p6, py = num(r.get("Perf.3M")), num(r.get("Perf.6M")), num(r.get("Perf.Y"))
        if p3 is None or p6 is None:
            continue
        py = py if py is not None else p6
        s = 0.4 * p3 + 0.2 * p6 + 0.4 * py
        sc.append((s, r["symbol"]))
    sc.sort()
    n = len(sc)
    return {sym: max(1, min(99, round((i / (n - 1)) * 98 + 1))) for i, (_, sym) in enumerate(sc)} if n > 1 else {}


def zone_info(r: dict) -> dict | None:
    """前日の引け時点で買いゾーンにいるか。"""
    c1, e1, e2, a1 = num(r.get("close[1]")), num(r.get("EMA21[1]")), num(r.get("EMA21[2]")), num(r.get("ATR[1]"))
    if None in (c1, e1, a1) or a1 <= 0:
        return None
    lo, hi = e1 + CFG["zone_lo"] * a1, e1 + CFG["zone_hi"] * a1
    dist = (c1 - e1) / a1
    slope = (e1 - e2) / a1 if e2 is not None else None
    return {"lo": lo, "hi": hi, "atr": a1, "dist": dist, "slope": slope, "in_zone": lo <= c1 <= hi,
            "flat_ok": slope is None or slope >= CFG["slope_min"]}


def passes_screen(r: dict, rs: int | None) -> tuple[bool, str]:
    c = num(r.get("close[1]")) or num(r.get("close"))
    a1, e50, e200 = num(r.get("ATR[1]")), num(r.get("EMA50")), num(r.get("EMA200"))
    vol, wk = num(r.get("average_volume_30d_calc")), num(r.get("SMA10|1W"))
    if rs is None or rs < CFG["rs_min"]:
        return False, "RS不足"
    if c is None or c < CFG["px_min"]:
        return False, "株価"
    if a1 is None or a1 / c * 100 < CFG["atr_pct_min"]:
        return False, "ATR%"
    if vol is None or c * vol / 1e6 < CFG["dv_min_m"]:
        return False, "売買代金"
    if e50 is None or e200 is None or not (c > e50 and c > e200):
        return False, "50/200EMAの下"
    if wk is not None and wk > 0 and (c / wk - 1) * 100 > CFG["wk_max_pct"]:
        return False, "週足伸びすぎ"
    return True, "OK"


def detect(r: dict, z: dict) -> list[str]:
    """場中の合図。"""
    px, op, c1, h1 = num(r.get("close")), num(r.get("open")), num(r.get("close[1]")), num(r.get("high[1]"))
    e1 = num(r.get("EMA21[1]"))
    if None in (px, op, c1, h1):
        return []
    sig = []
    if op < c1 and px > c1:
        sig.append("R2G")
    if px > h1:
        sig.append("高値抜け")
    if e1 is not None and op < e1 and px > e1:
        sig.append("21EMA奪還")
    return sig


def build_candidates(rows: list[dict], deck: set[str], theme: set[str] | None = None) -> list[dict]:
    theme = theme or set()
    rs = rs_scores(rows)
    out = []
    for r in rows:
        if r.get("type") == "fund":   # ETFはRSの比較用。合図の対象にはしない
            continue
        tk = r["name"]
        is_deck = tk in deck
        is_theme = tk in theme and not is_deck
        z = zone_info(r)
        if not z or not z["in_zone"] or not z["flat_ok"]:
            continue
        ok, why = passes_screen(r, rs.get(r["symbol"]))
        if not ok and not is_deck and not is_theme:
            continue
        out.append({"r": r, "z": z, "rs": rs.get(r["symbol"]), "deck": is_deck, "theme": is_theme, "screen": why})
    out.sort(key=lambda x: (not x["deck"], not x["theme"], -(x["rs"] or 0)))
    return out


def breakout_pre(rows: list[dict], deck: set[str], theme: set[str], skip: set[str]) -> list[dict]:
    """ベース上抜けの下調べ（日足を取る前の絞り込み）：
    21EMAが上向き・前日終値が21EMAの上・今の値が前日高値を超え・21EMAから2ATR以内。"""
    rs = rs_scores(rows)
    out = []
    for r in rows:
        if r.get("type") == "fund" or r["symbol"] in skip:
            continue
        z = zone_info(r)
        px, h1 = num(r.get("close")), num(r.get("high[1]"))
        if not z or px is None or h1 is None or not z["flat_ok"] or (z["slope"] or 0) <= 0:
            continue
        e1, a1 = num(r.get("EMA21[1]")), z["atr"]
        if not (num(r.get("close[1]")) > e1 and px > h1 and (px - e1) / a1 <= CFG["bo_ext_max"]):
            continue
        tk = r["name"]
        ok, why = passes_screen(r, rs.get(r["symbol"]))
        if not ok and tk not in deck and tk not in theme:
            continue
        out.append({"r": r, "z": z, "rs": rs.get(r["symbol"]), "deck": tk in deck,
                    "theme": tk in theme and tk not in deck, "screen": why, "bo": True})
    out.sort(key=lambda x: (not x["deck"], not x["theme"], -(x["rs"] or 0)))
    return out[:CFG["bo_max_fetch"]]


# ---------------- 状態・ログ ----------------
def load_state(today: str) -> dict:
    try:
        st = json.loads(STATE_PATH.read_text())
    except Exception:  # noqa: BLE001
        st = {}
    if st.get("date") != today:
        st = {"date": today, "sent": {}, "summary_sent": False, "honmei": []}
    st.setdefault("honmei", [])
    return st


def save_state(st: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(st, ensure_ascii=False, indent=1))


def append_log(rows: list[dict]) -> None:
    fields = list(rows[0].keys())
    if LOG_PATH.exists():
        with LOG_PATH.open(newline="") as f:
            old = list(csv.DictReader(f))
            head = list(old[0].keys()) if old else []
        if head and head != fields:   # 列が増えたときは、古い行を空欄で埋めて書き直す
            with LOG_PATH.open("w", newline="") as f:
                w = csv.DictWriter(f, fieldnames=fields, restval="")
                w.writeheader()
                w.writerows({k: o.get(k, "") for k in fields} for o in old)
    new = not LOG_PATH.exists()
    with LOG_PATH.open("a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        if new:
            w.writeheader()
        w.writerows(rows)


# ---------------- Discord ----------------
def tv_url(sym: str) -> str:
    return f"https://www.tradingview.com/chart/?symbol={sym}&interval=D"


def post_discord(payloads: list[dict], mode: str) -> None:
    url = os.getenv("DISCORD_US_WEBHOOK_URL", "").strip()
    for p in payloads:
        if mode == "DRY" or not url:
            print(json.dumps(p, ensure_ascii=False, indent=1))
            continue
        for i in range(3):
            r = requests.post(url, json=p, timeout=30)
            if r.status_code == 429:
                time.sleep(float(r.json().get("retry_after", 2)) + 0.5)
                continue
            r.raise_for_status()
            break
        time.sleep(1)


def signal_embed(c: dict, sigs: list[str]) -> dict:
    r, z = c["r"], c["z"]
    skip = c.get("skip") or []
    px, c1, h1 = r["close"], r["close[1]"], r["high[1]"]
    stop = z["lo"]
    risk = px - stop
    tgt = px + 2 * risk
    deck = "（オンデック）" if c["deck"] else ("（テーマ）" if c.get("theme") else "")
    return {
        "title": (f"⛔ {r['name']} 合図あり・見送り：{'・'.join(sigs)}{deck}" if skip
                  else f"⚠️ {r['name']} 底打ちの兆し：{'・'.join(sigs)}{deck}" if c.get("turn")
                  else (f"👑 {r['name']} 本命：{'・'.join(sigs)}{deck}" if c.get("honmei")
                        else f"🟢 {r['name']} 買いの合図：{'・'.join(sigs)}{deck}")),
        "url": tv_url(r["symbol"]),
        "color": 0x9CA3AF if skip else 0xEAB308 if c.get("turn") else (0xF59E0B if c.get("honmei") else 0x22C55E),
        "fields": ([{"name": "⛔ 見送り理由", "value": " / ".join(skip), "inline": False}] if skip else [])
                  + ([{"name": "⚠️ 注意", "value": c["gap"], "inline": False}] if c.get("gap") else [])
                  + ([{"name": "⚠️ 地合いフィルター中", "value": c["turn"], "inline": False}] if c.get("turn") else [])
                  + ([{"name": "⚠️ 損切り幅が大きい", "inline": False,
                       "value": f"損切りまで {risk / px * 100:.1f}%（作者の基準 {CFG['risk_max']:.0f}%超）→ 株数を減らすか、押しを待つ"}]
                     if px and risk / px * 100 > CFG["risk_max"] else []) + [
            {"name": "現在値", "value": f"{px:.2f}", "inline": True},
            {"name": "R2Gライン（前日終値）", "value": f"{c1:.2f}", "inline": True},
            {"name": "前日高値", "value": f"{h1:.2f}", "inline": True},
            {"name": "損切り", "value": f"{stop:.2f}", "inline": True},
            {"name": "目標（2R）", "value": f"{tgt:.2f}", "inline": True},
            {"name": "リスク", "value": f"{risk / px * 100:.1f}%", "inline": True},
            {"name": "RS", "value": str(c["rs"] or "—"), "inline": True},
            {"name": "本命スコア", "value": f"{c.get('score', 0):.1f}", "inline": True},
            {"name": "21EMA（前日）", "value": f"{r['EMA21[1]']:.2f}", "inline": True},
            {"name": "参考：High / Lowバンド", "value": band_text(c) or "—", "inline": True},
            {"name": "ステージ／出来高", "value": stage_text(c), "inline": True},
            {"name": "21EMA距離／傾き", "value": f"{z['dist']:+.2f}ATR／{(z['slope'] or 0):+.2f}", "inline": True},
            {"name": "買いレンジ", "value": f"{z['lo']:.2f}〜{z['hi']:.2f}", "inline": True},
        ],
    }


def summary_payload(cands: list[dict], now_et: dt.datetime) -> dict:
    lines = []
    for c in cands[:25]:
        r, z = c["r"], c["z"]
        mark = "★" if c["deck"] else ("◆" if c.get("theme") else "・")
        lines.append(f"{mark}**{r['name']}** RS{c['rs'] or '—'}  R2G {r['close[1]']:.2f} / 高値 {r['high[1]']:.2f} / 21EMA {r['EMA21[1]']:.2f} / 損切り {z['lo']:.2f}"
                     + (f" / 帯H/L {band_text(c)}" if band_text(c) else ""))
    more = f"\n…ほか {len(cands) - 25} 銘柄" if len(cands) > 25 else ""
    jst = now_et.astimezone(JST)
    return {"embeds": [{
        "title": f"📋 今日の監視：買いゾーン {len(cands)} 銘柄（{jst:%m/%d %H:%M} JST）",
        "description": ("\n".join(lines) + more) if lines else "買いゾーンの銘柄はありません",
        "color": 0x3B82F6,
        "footer": {"text": "★＝オンデック、◆＝テーマ枠。R2G＝前日終値を下で寄って回復、高値＝前日高値の上抜け、21EMA奪還＝21EMAの下で寄って上抜けで通知します"},
    }]}


def atr50_multiple(c: float, sma50: float, atr: float) -> float | None:
    """50日ATR倍率 ＝（終値÷50日SMA − 1）÷（ATR÷終値）。作者は7倍超で一部利確。"""
    if not (c and sma50 and atr) or c <= 0 or atr <= 0:
        return None
    return (c / sma50 - 1) / (atr / c)


def trim_watch(rows: list[dict], deck: set[str], today: dt.date) -> list[str]:
    """過去の本命と★監視リストのうち、前日終値で50日ATR倍率が基準を超えた銘柄。"""
    syms = set()
    if LOG_PATH.exists():
        since = (today - dt.timedelta(days=CFG["trim_days"] * 7 // 5 + 2)).isoformat()
        with LOG_PATH.open(newline="") as f:
            for r in csv.DictReader(f):
                if r.get("honmei") == "1" and r.get("date_et", "") >= since:
                    syms.add(r["symbol"])
    by_name = {r["name"]: r["symbol"] for r in rows}
    syms |= {by_name[t] for t in deck if t in by_name}
    if not syms:
        return []
    cols = ["close[1]", "SMA50[1]", "ATR[1]", "High.All", "name"]
    body = {"symbols": {"tickers": sorted(syms), "query": {"types": []}}, "columns": cols}
    r = requests.post(SCAN_URL, headers=HEADERS, data=json.dumps(body), timeout=30)
    r.raise_for_status()
    out = []
    for d in r.json().get("data", []):
        c, sma, atr, ath, name = d["d"]
        x = atr50_multiple(num(c), num(sma), num(atr))
        if x is not None and x >= CFG["trim_x"]:
            near = num(ath) and c >= num(ath) * 0.98
            out.append((x, f"**{name}** {x:.1f}倍" + ("（最高値圏・引っ張る余地あり）" if near else "")))
    return [t for _, t in sorted(out, reverse=True)]


# ---------------- メイン ----------------
def run(mode: str = "LIVE", rows: list[dict] | None = None, now_et: dt.datetime | None = None,
        market: dict | None = None) -> list[dict]:
    now_et = now_et or dt.datetime.now(ET)
    if mode == "LIVE":
        ok, why = market_window(now_et)
        if not ok:
            print(f"実行しません：{why}")
            return []
    def read_list(path):
        out = set()
        if path.exists():
            for line in path.read_text().splitlines():
                line = line.split("#")[0]
                out.update(t.strip().upper() for t in line.replace(",", " ").split() if t.strip())
        return out
    theme = read_list(THEME_PATH)
    deck = set()
    if WATCHLIST_PATH.exists():
        for line in WATCHLIST_PATH.read_text().splitlines():
            line = line.split("#")[0]
            deck.update(t.strip().upper() for t in line.replace(",", " ").split() if t.strip())

    rows_live = rows is None
    if rows is None:
        rows = fetch_universe()
        market = market if market is not None else fetch_market()
    mkt_block = market_block(market)
    gap = gap_note(market)
    turn = None   # QQQフィルター中でも、地合いスコアが前日より上がった日は「底打ちの兆し」
    print(f"母集団 {len(rows)} 銘柄" + (f" ／ 地合い：{mkt_block}" if mkt_block else ""))
    cands = build_candidates(rows, deck, theme)
    print(f"買いゾーン {len(cands)} 銘柄（オンデック {sum(c['deck'] for c in cands)}）")

    today = now_et.date().isoformat()
    bands = {}
    if rows_live:
        try:
            bands = fetch_bands([c["r"]["name"] for c in cands], now_et.date())
        except Exception as e:  # noqa: BLE001
            print(f"帯の取得をスキップ: {e}", file=sys.stderr)
    for c in cands:
        c["band"] = bands.get(c["r"]["name"])
    # ベース上抜け：引け前だけ判定（作者の「終値で超えなければ意味がない」に合わせる）
    if rows_live and mins_to_close(now_et) <= CFG["bo_last_min"]:
        try:
            pre = breakout_pre(rows, deck, theme, {c["r"]["symbol"] for c in cands})
            bb = fetch_bands([c["r"]["name"] for c in pre], now_et.date()) if pre else {}
            for c in pre:
                c["band"] = bb.get(c["r"]["name"])
                hh = (c["band"] or {}).get("hh")
                if hh and c["r"]["close"] > hh >= num(c["r"].get("close[1]")):
                    cands.append(c)
            print(f"ベース上抜け候補 {sum(1 for c in cands if c.get('bo'))} 銘柄（下調べ {len(pre)}）")
        except Exception as e:  # noqa: BLE001
            print(f"ベース上抜けをスキップ: {e}", file=sys.stderr)
    for c in cands:                                   # 買いゾーン内の銘柄も、引け前に抵抗線を上抜けたら印を付ける
        hh = (c.get("band") or {}).get("hh")
        if (not c.get("bo") and hh and mins_to_close(now_et) <= CFG["bo_last_min"]
                and c["r"]["close"] > hh >= num(c["r"].get("close[1]"))):
            c["bo_in"] = True
    st = load_state(today)
    if mkt_block and rows_live:
        if "int_hist" not in st:
            try:
                import internals
                st["int_hist"] = internals.history(now_et.date(), 3)
            except Exception as e:  # noqa: BLE001
                print(f"地合いスコア履歴をスキップ: {e}", file=sys.stderr)
                st["int_hist"] = []
        h = st.get("int_hist") or []
        if len(h) >= 2 and h[-1] > h[-2]:
            turn = f"地合いスコア {h[-2]}→{h[-1]}/12 に上昇（底打ちの兆し）"
    print("地合いスコア推移:", st.get("int_hist"), "／", turn or "—")
    payloads, hits, logs = [], [], []
    if not st["summary_sent"] or mode in ("TEST", "DRY"):
        sp = summary_payload(cands, now_et)
        if mkt_block:
            sp["content"] = f"⛔ **地合いフィルター：新規買い見送り**（{mkt_block}）"
            if turn:
                sp["content"] = (f"⚠️ **地合いフィルター中・底打ちの兆し**（{mkt_block}）\n"
                                 f"{turn} → 本命スコア{CFG['honmei_min']}以上の合図だけ⚠️で通知（👑なし）")
        if gap:
            sp["content"] = (sp.get("content", "") + f"\n⚠️ **{gap}**").strip()
        if rows_live:
            try:
                tw = trim_watch(rows, deck, now_et.date())
                sp["embeds"].append({"title": f"🔔 トリミング目安（50日ATR倍率 {CFG['trim_x']:.0f}倍以上）",
                                     "description": "\n".join(tw) if tw else "該当なし",
                                     "color": 0xA855F7,
                                     "footer": {"text": "対象：過去の本命と★監視リスト。前日終値で計算。7倍超は一部利確の目安（売り切りの合図ではありません）"}})
                print("トリミング目安:", tw)
            except Exception as e:  # noqa: BLE001
                print(f"トリミング目安をスキップ: {e}", file=sys.stderr)
            try:
                import internals
                asof = os.getenv("INTERNALS_ASOF")   # 確認用：この日付の前日までで計算
                res_i = internals.compute(dt.date.fromisoformat(asof) if asof else now_et.date())
                line = internals.text(res_i)
                for x in res_i["items"]:
                    print("内部指標", x["name"], round(x["close"], 4), x["dev"], x["state"])
                sp["content"] = (sp.get("content", "") + "\n" + line).strip()
                print(line)
            except Exception as e:  # noqa: BLE001
                print(f"地合いスコアをスキップ: {e}", file=sys.stderr)
            try:
                import evaluate as ev
                res = ev.evaluate(now_et.date())
                sp["embeds"].append({"title": "📊 答え合わせ（決着済み・2R目標／損切り・最大10営業日）",
                                     "description": ev.summary_text(res), "color": 0xF59E0B})
                sp["embeds"].append({"title": "👑 本命の損益（ルールどおり決済・100株あたり）",
                                     "description": ev.honmei_text(res), "color": 0xF59E0B,
                                     "footer": {"text": "損切りの線に触れたら−1R、2Rの目標で利確、最長10営業日。保有中は直近の終値で評価"}})
            except Exception as e:  # noqa: BLE001
                print(f"答え合わせをスキップ: {e}", file=sys.stderr)
        payloads.append(sp)
        st["summary_sent"] = True

    for c in cands:
        sigs = ["ベース上抜け"] if c.get("bo") else detect(c["r"], c["z"])
        if c.get("bo_in") and "ベース上抜け" not in sigs:
            sigs = sigs + ["ベース上抜け"]
        sym = c["r"]["symbol"]
        if not sigs:
            continue
        # 1銘柄につき1日1回だけ通知（2回目以降の合図は送らない）
        if mode != "TEST" and st["sent"].get(sym):
            continue
        # 急騰で買いレンジを大きく抜けた銘柄は追いかけ買いになるので通知しない
        if not c.get("bo") and c["r"]["close"] > c["z"]["hi"] + CFG["chase_atr"] * c["z"]["atr"]:
            continue
        new = sigs
        skip = []
        if mkt_block:
            if turn and honmei_score(c, new) >= CFG["honmei_min"]:
                c["turn"] = turn          # 見送りにせず⚠️で通知
            else:
                skip.append(mkt_block)
        ed = earnings_days(c["r"], now_et.date())
        if ed is not None and ed <= CFG["earn_days"]:
            skip.append(f"決算まで{ed}営業日（{CFG['earn_days']}日以内）")
        c["skip"] = skip
        c["gap"] = gap
        c["score"] = honmei_score(c, new)
        st["sent"].setdefault(sym, []).extend(new)
        hits.append((c, new))
        r, z = c["r"], c["z"]
        logs.append({
            "date_et": today, "time_et": now_et.strftime("%H:%M"), "symbol": sym, "signal": "+".join(new),
            "price": round(r["close"], 4), "close_1": r["close[1]"], "high_1": r["high[1]"], "open": r["open"],
            "stop": round(z["lo"], 4), "target": round(r["close"] + 2 * (r["close"] - z["lo"]), 4),
            "rs": c["rs"], "dist_atr": round(z["dist"], 3), "slope_atr": round(z["slope"] or 0, 3),
            "deck": 2 if c.get("theme") else int(c["deck"]), "screen": c["screen"],
            "skip": " / ".join(skip), "gap": 1 if gap else 0, "turn": 1 if c.get("turn") else 0,
            "stage": stage(c) or "", "rvol": round(num(r.get("relative_volume_intraday|5")) or 0, 2),
            "score": c["score"], "honmei": 0,
        })

    # 👑 本命：緑の合図の中から点数の高い順に（1日最大 honmei_max 件）
    room = CFG["honmei_max"] - len(st["honmei"])
    greens = sorted([(c, s) for c, s in hits if not c["skip"] and not c.get("turn") and c["score"] >= CFG["honmei_min"]],
                    key=lambda x: -x[0]["score"])
    for c, _ in greens[:max(0, room)]:
        c["honmei"] = True
        st["honmei"].append(c["r"]["symbol"])
        for lg in logs:
            if lg["symbol"] == c["r"]["symbol"]:
                lg["honmei"] = 1
    hits.sort(key=lambda x: (not x[0].get("honmei"), bool(x[0]["skip"]), -x[0]["score"]))

    for i in range(0, len(hits), CFG["max_embeds"]):
        chunk = hits[i:i + CFG["max_embeds"]]
        p = {"embeds": [signal_embed(c, s) for c, s in chunk]}
        if i == 0:
            hm = [c["r"]["name"] for c, _ in hits if c.get("honmei")]
            p["content"] = (f"⏰ {now_et.astimezone(JST):%H:%M} JST（ET {now_et:%H:%M}）の合図 {len(hits)} 件"
                            + (f"　👑 本命：{'・'.join(hm)}" if hm else ""))
        payloads.append(p)

    post_discord(payloads, mode)
    if mode == "LIVE":
        save_state(st)
        if logs:
            append_log(logs)
    print(f"合図 {len(hits)} 件を通知")
    return logs


if __name__ == "__main__":
    run(os.getenv("MODE", "LIVE").strip().upper())
