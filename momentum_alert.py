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
    "chase_atr": 0.5,      # 合図時の価格が 買いレンジ上限＋この×ATR を超えたら追いかけ買いとして通知しない
    "univ_px_min": 2.0,    # RS母集団：株価下限
    "univ_vol_min": 100_000,  # RS母集団：30日平均出来高下限
    "max_embeds": 10,      # Discord 1メッセージあたりの銘柄数
}

COLS = [
    "name", "close", "open", "high", "low", "close[1]", "high[1]", "low[1]",
    "EMA21[1]", "EMA21[2]", "ATR[1]", "EMA50", "EMA200",
    "Perf.3M", "Perf.6M", "Perf.Y", "SMA10|1W", "average_volume_30d_calc",
    "exchange", "type", "is_primary",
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
def scan(price_lo: float, price_hi: float | None) -> list[dict]:
    flt = [
        {"left": "type", "operation": "equal", "right": "stock"},
        {"left": "is_primary", "operation": "equal", "right": True},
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
        "columns": COLS,
        "sort": {"sortBy": "name", "sortOrder": "asc"},
        "range": [0, 5000],
        "options": {"lang": "en"},
    }
    for i in range(3):
        try:
            r = requests.post(SCAN_URL, headers=HEADERS, data=json.dumps(body), timeout=60)
            r.raise_for_status()
            js = r.json()
            out = []
            for row in js.get("data", []):
                d = dict(zip(COLS, row["d"]))
                d["symbol"] = row["s"]
                out.append(d)
            return out
        except Exception as e:  # noqa: BLE001
            print(f"スキャン失敗（{price_lo}〜{price_hi}）{i + 1}回目: {e}", file=sys.stderr)
            time.sleep(5 * (i + 1))
    raise RuntimeError("TradingView スキャナーから取得できませんでした")


def fetch_universe() -> list[dict]:
    rows, seen = [], set()
    for lo, hi in [(CFG["univ_px_min"], 20), (20, 80), (80, None)]:
        for r in scan(lo, hi):
            if r["symbol"] not in seen:
                seen.add(r["symbol"])
                rows.append(r)
    if len(rows) < 500:
        raise RuntimeError(f"取得できた銘柄が少なすぎます（{len(rows)}件）。スキャナーの仕様変更の可能性があります")
    return rows


# ---------------- 計算 ----------------
def num(x):
    return x if isinstance(x, (int, float)) and math.isfinite(x) else None


def rs_scores(rows: list[dict]) -> dict[str, int]:
    """IBD式: 2×3M + 6M + 9M(≈6Mと12Mの平均) + 12M を母集団で1〜99の順位に。"""
    sc = []
    for r in rows:
        p3, p6, py = num(r.get("Perf.3M")), num(r.get("Perf.6M")), num(r.get("Perf.Y"))
        if p3 is None or p6 is None:
            continue
        py = py if py is not None else p6
        p9 = (p6 + py) / 2
        s = 2 * (1 + p3 / 100) + (1 + p6 / 100) + (1 + p9 / 100) + (1 + py / 100)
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


def build_candidates(rows: list[dict], deck: set[str]) -> list[dict]:
    rs = rs_scores(rows)
    out = []
    for r in rows:
        tk = r["name"]
        is_deck = tk in deck
        z = zone_info(r)
        if not z or not z["in_zone"] or not z["flat_ok"]:
            continue
        ok, why = passes_screen(r, rs.get(r["symbol"]))
        if not ok and not is_deck:
            continue
        out.append({"r": r, "z": z, "rs": rs.get(r["symbol"]), "deck": is_deck, "screen": why})
    out.sort(key=lambda x: (not x["deck"], -(x["rs"] or 0)))
    return out


# ---------------- 状態・ログ ----------------
def load_state(today: str) -> dict:
    try:
        st = json.loads(STATE_PATH.read_text())
    except Exception:  # noqa: BLE001
        st = {}
    if st.get("date") != today:
        st = {"date": today, "sent": {}, "summary_sent": False}
    return st


def save_state(st: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(st, ensure_ascii=False, indent=1))


def append_log(rows: list[dict]) -> None:
    new = not LOG_PATH.exists()
    with LOG_PATH.open("a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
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
    px, c1, h1 = r["close"], r["close[1]"], r["high[1]"]
    stop = z["lo"]
    risk = px - stop
    tgt = px + 2 * risk
    deck = "（オンデック）" if c["deck"] else ""
    return {
        "title": f"🟢 {r['name']} 買いの合図：{'・'.join(sigs)}{deck}",
        "url": tv_url(r["symbol"]),
        "color": 0x22C55E,
        "fields": [
            {"name": "現在値", "value": f"{px:.2f}", "inline": True},
            {"name": "R2Gライン（前日終値）", "value": f"{c1:.2f}", "inline": True},
            {"name": "前日高値", "value": f"{h1:.2f}", "inline": True},
            {"name": "損切り", "value": f"{stop:.2f}", "inline": True},
            {"name": "目標（2R）", "value": f"{tgt:.2f}", "inline": True},
            {"name": "リスク", "value": f"{risk / px * 100:.1f}%", "inline": True},
            {"name": "RS", "value": str(c["rs"] or "—"), "inline": True},
            {"name": "21EMA（前日）", "value": f"{r['EMA21[1]']:.2f}", "inline": True},
            {"name": "21EMA距離／傾き", "value": f"{z['dist']:+.2f}ATR／{(z['slope'] or 0):+.2f}", "inline": True},
            {"name": "買いレンジ", "value": f"{z['lo']:.2f}〜{z['hi']:.2f}", "inline": True},
        ],
    }


def summary_payload(cands: list[dict], now_et: dt.datetime) -> dict:
    lines = []
    for c in cands[:25]:
        r, z = c["r"], c["z"]
        mark = "★" if c["deck"] else "・"
        lines.append(f"{mark}**{r['name']}** RS{c['rs'] or '—'}  R2G {r['close[1]']:.2f} / 高値 {r['high[1]']:.2f} / 21EMA {r['EMA21[1]']:.2f} / 損切り {z['lo']:.2f}")
    more = f"\n…ほか {len(cands) - 25} 銘柄" if len(cands) > 25 else ""
    jst = now_et.astimezone(JST)
    return {"embeds": [{
        "title": f"📋 今日の監視：買いゾーン {len(cands)} 銘柄（{jst:%m/%d %H:%M} JST）",
        "description": ("\n".join(lines) + more) if lines else "買いゾーンの銘柄はありません",
        "color": 0x3B82F6,
        "footer": {"text": "★＝オンデック。R2G＝前日終値を下で寄って回復、高値＝前日高値の上抜け、21EMA奪還＝21EMAの下で寄って上抜けで通知します"},
    }]}


# ---------------- メイン ----------------
def run(mode: str = "LIVE", rows: list[dict] | None = None, now_et: dt.datetime | None = None) -> list[dict]:
    now_et = now_et or dt.datetime.now(ET)
    if mode == "LIVE":
        ok, why = market_window(now_et)
        if not ok:
            print(f"実行しません：{why}")
            return []
    deck = set()
    if WATCHLIST_PATH.exists():
        for line in WATCHLIST_PATH.read_text().splitlines():
            line = line.split("#")[0]
            deck.update(t.strip().upper() for t in line.replace(",", " ").split() if t.strip())

    rows = rows if rows is not None else fetch_universe()
    print(f"母集団 {len(rows)} 銘柄")
    cands = build_candidates(rows, deck)
    print(f"買いゾーン {len(cands)} 銘柄（オンデック {sum(c['deck'] for c in cands)}）")

    today = now_et.date().isoformat()
    st = load_state(today)
    payloads, hits, logs = [], [], []
    if not st["summary_sent"] or mode == "TEST":
        payloads.append(summary_payload(cands, now_et))
        st["summary_sent"] = True

    for c in cands:
        sigs = detect(c["r"], c["z"])
        sym = c["r"]["symbol"]
        if not sigs:
            continue
        # 1銘柄につき1日1回だけ通知（2回目以降の合図は送らない）
        if mode != "TEST" and st["sent"].get(sym):
            continue
        # 急騰で買いレンジを大きく抜けた銘柄は追いかけ買いになるので通知しない
        if c["r"]["close"] > c["z"]["hi"] + CFG["chase_atr"] * c["z"]["atr"]:
            continue
        new = sigs
        st["sent"].setdefault(sym, []).extend(new)
        hits.append((c, new))
        r, z = c["r"], c["z"]
        logs.append({
            "date_et": today, "time_et": now_et.strftime("%H:%M"), "symbol": sym, "signal": "+".join(new),
            "price": round(r["close"], 4), "close_1": r["close[1]"], "high_1": r["high[1]"], "open": r["open"],
            "stop": round(z["lo"], 4), "target": round(r["close"] + 2 * (r["close"] - z["lo"]), 4),
            "rs": c["rs"], "dist_atr": round(z["dist"], 3), "slope_atr": round(z["slope"] or 0, 3),
            "deck": int(c["deck"]), "screen": c["screen"],
        })

    for i in range(0, len(hits), CFG["max_embeds"]):
        chunk = hits[i:i + CFG["max_embeds"]]
        p = {"embeds": [signal_embed(c, s) for c, s in chunk]}
        if i == 0:
            p["content"] = f"⏰ {now_et.astimezone(JST):%H:%M} JST（ET {now_et:%H:%M}）の合図 {len(hits)} 件"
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
