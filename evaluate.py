"""本命（👑）と合図の答え合わせ。

signal_log.csv の各合図について、合図の価格・損切り・目標（2R）から、その後の日足で結果を判定する。
  win   : 損切りより先に 目標（2R）に到達      → +2R（窓を開けて目標より上で始まった日は始値で利確）
  loss  : 目標より先に 損切り に到達（同じ日なら保守的に損切り扱い） → −1R（窓を開けて損切りより下で始まった日は始値で決済）
  open  : 10営業日たっても決着なし → 10日目の終値でのR
合図当日は場中の順番が分からないため、当日は「終値が損切り以下なら loss（終値で決済）」だけを見る。
r は実際の決済値（exit）から計算する：(exit − 合図の価格) ÷ (合図の価格 − 損切り)。
結果は results.csv に保存し、決着済みの行は再計算しない。
"""
from __future__ import annotations

import csv
import datetime as dt
import sys
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent
LOG_PATH = ROOT / "signal_log.csv"
RESULT_PATH = ROOT / "results.csv"
YF_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{t}?range=1y&interval=1d"
HEADERS = {"User-Agent": "Mozilla/5.0"}
MAX_DAYS = 10
FIELDS = ["date_et", "time_et", "symbol", "signal", "honmei", "score", "deck", "rs", "skip",
          "price", "stop", "target", "outcome", "exit", "r", "days", "a_outcome", "a_r", "a_days", "ret5", "ret10", "evaluated"]


def judge(price: float, stop: float, target: float, bars: list[tuple[dt.date, float, float, float]],
          sig_date: dt.date) -> dict | None:
    """bars = [(日付, 高値, 安値, 終値)]（古い順）。合図日以降の日足で判定。"""
    risk = price - stop
    if risk <= 0:
        return None
    after = [b for b in bars if b[0] >= sig_date]
    if not after or after[0][0] != sig_date:
        return None
    d0 = after[0]
    out = {"outcome": "open", "exit": "", "r": "", "days": "", "ret5": "", "ret10": ""}
    closes = [b[3] for b in after]
    R = lambda x: round((x - price) / risk, 2)
    if len(closes) > 5:
        out["ret5"] = round((closes[5] / price - 1) * 100, 2)
    if len(closes) > 10:
        out["ret10"] = round((closes[10] / price - 1) * 100, 2)
    if d0[3] <= stop:                                           # 合図の日に終値で損切りを割った → 終値で決済
        out.update(outcome="loss", exit=round(d0[3], 4), r=R(d0[3]), days=0)
        return out
    for i, b in enumerate(after[1:MAX_DAYS + 1], start=1):
        d, h, l, c = b[:4]
        o = b[4] if len(b) > 4 and b[4] is not None else None
        if o is not None and o <= stop:                         # 窓を開けて損切りより下で始まった → 始値で決済
            out.update(outcome="loss", exit=round(o, 4), r=R(o), days=i)
            return out
        if o is not None and o >= target:                       # 窓を開けて目標より上で始まった → 始値で利確
            out.update(outcome="win", exit=round(o, 4), r=R(o), days=i)
            return out
        if l <= stop:                                           # 同じ日に両方なら保守的に損切り
            out.update(outcome="loss", exit=round(stop, 4), r=-1.0, days=i)
            return out
        if h >= target:
            out.update(outcome="win", exit=round(target, 4), r=2.0, days=i)
            return out
    if len(after) > MAX_DAYS:
        c10 = after[MAX_DAYS][3]
        out.update(outcome="open", exit=round(c10, 4), r=R(c10), days=MAX_DAYS)
        return out
    out.update(outcome="pending", r=R(after[-1][3]), days=len(after) - 1)
    return out


A_MAX_DAYS = 60


def _ema(xs: list[float], n: int = 21) -> list[float | None]:
    k, out, e = 2 / (n + 1), [], None
    for i, x in enumerate(xs):
        if i < n - 1:
            out.append(None); continue
        e = sum(xs[:n]) / n if e is None else e + k * (x - e)
        out.append(e)
    return out


def judge_author(price: float, stop: float, bars: list, sig_date: dt.date) -> dict | None:
    """作者型の出口：2Rで1/3を利確 → 残りは損切りを建値へ → Lowバンド（安値の21EMA）を終値で割ったら決済。最長60営業日。
    窓開けは始値で決済。合図の日は終値が損切り以下なら全部を終値で決済。"""
    risk = price - stop
    if risk <= 0:
        return None
    idx = [i for i, b in enumerate(bars) if b[0] >= sig_date]
    if not idx or bars[idx[0]][0] != sig_date:
        return None
    i0 = idx[0]
    lowband = _ema([b[2] for b in bars])
    R = lambda x: (x - price) / risk
    d0 = bars[i0]
    if d0[3] <= stop:
        return {"a_outcome": "done", "a_r": round(R(d0[3]), 2), "a_days": 0}
    target, left, got, cur_stop, partial = price + 2 * risk, 1.0, 0.0, stop, False
    for k, b in enumerate(bars[i0 + 1:i0 + 1 + A_MAX_DAYS], start=1):
        d, h, l, c = b[:4]
        o = b[4] if len(b) > 4 and b[4] is not None else None
        if o is not None and o <= cur_stop:                       # 窓を開けて損切り（建値）より下 → 始値で残りを決済
            return {"a_outcome": "done", "a_r": round(got + left * R(o), 2), "a_days": k}
        if not partial:
            if l <= cur_stop:
                return {"a_outcome": "done", "a_r": round(got + left * R(cur_stop), 2), "a_days": k}
            hit = o if (o is not None and o >= target) else (target if h >= target else None)
            if hit is not None:
                got, left, partial, cur_stop = got + R(hit) / 3, 2 / 3, True, price   # 1/3利確、残りの損切りは建値へ
                continue
        else:
            if l <= cur_stop:
                return {"a_outcome": "done", "a_r": round(got + left * R(cur_stop), 2), "a_days": k}
            lb = lowband[i0 + k]
            if lb is not None and c < lb:                          # Lowバンドを終値で割った → 終値で残りを決済
                return {"a_outcome": "done", "a_r": round(got + left * R(c), 2), "a_days": k}
    held = bars[i0 + 1:i0 + 1 + A_MAX_DAYS]
    last = held[-1][3] if held else d0[3]
    state = "done" if len(held) >= A_MAX_DAYS else "pending"
    return {"a_outcome": state, "a_r": round(got + left * R(last), 2), "a_days": len(held)}


def fetch_bars(ticker: str) -> list[tuple[dt.date, float, float, float]]:
    r = requests.get(YF_URL.format(t=ticker.replace(".", "-")), headers=HEADERS, timeout=15)
    r.raise_for_status()
    res = r.json()["chart"]["result"][0]
    q = res["indicators"]["quote"][0]
    ET = dt.timezone(dt.timedelta(hours=-5))
    bars = []
    for t, h, l, c, o in zip(res["timestamp"], q["high"], q["low"], q["close"], q["open"]):
        if None in (h, l, c):
            continue
        bars.append((dt.datetime.fromtimestamp(t, ET).date(), h, l, c, o))
    return bars


def evaluate(today: dt.date) -> list[dict]:
    if not LOG_PATH.exists():
        return []
    sigs = list(csv.DictReader(LOG_PATH.open(newline="")))
    old = {}
    if RESULT_PATH.exists():
        for row in csv.DictReader(RESULT_PATH.open(newline="")):
            old[(row["date_et"], row["time_et"], row["symbol"])] = row
    cache: dict[str, list] = {}
    out = []
    for s in sigs:
        key = (s["date_et"], s["time_et"], s["symbol"])
        prev = old.get(key)
        if (prev and prev.get("outcome") in ("win", "loss", "open") and prev.get("exit")   # 決済値のない古い行は計算し直す
                and prev.get("a_outcome") == "done"):
            out.append(prev)
            continue
        sig_date = dt.date.fromisoformat(s["date_et"])
        row = {k: s.get(k, "") for k in FIELDS}
        row.update(outcome="pending", r="", days="", ret5="", ret10="", evaluated=today.isoformat())
        if sig_date < today:
            tk = s["symbol"].split(":")[-1]
            try:
                if tk not in cache:
                    cache[tk] = fetch_bars(tk)
                    time.sleep(0.2)
                j = judge(float(s["price"]), float(s["stop"]), float(s["target"]),
                          [b for b in cache[tk] if b[0] < today], sig_date)
                if j:
                    row.update(j)
                ja = judge_author(float(s["price"]), float(s["stop"]),
                                  [b for b in cache[tk] if b[0] < today], sig_date)
                if ja:
                    row.update(ja)
            except Exception as e:  # noqa: BLE001
                print(f"答え合わせ失敗 {tk}: {e}", file=sys.stderr)
        out.append(row)
    with RESULT_PATH.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS, extrasaction="ignore")
        w.writeheader()
        w.writerows(out)
    return out


def stats(rows: list[dict], honmei_only: bool, green_only: bool = True) -> dict:
    sel = [r for r in rows if r.get("outcome") in ("win", "loss", "open")
           and (not honmei_only or r.get("honmei") == "1")
           and (not green_only or not r.get("skip"))]
    if not sel:
        return {"n": 0}
    rs = [float(r["r"]) for r in sel if r.get("r") not in ("", None)]
    wins = sum(r["outcome"] == "win" for r in sel)
    return {"n": len(sel), "win": wins, "rate": round(wins / len(sel) * 100), "avg_r": round(sum(rs) / len(rs), 2) if rs else 0}


def summary_text(rows: list[dict]) -> str:
    h, g, a = stats(rows, True), stats(rows, False), stats(rows, False, green_only=False)
    def fmt(name, s):
        if not s["n"]:
            return f"{name}：決着データなし"
        return f"{name}：{s['n']}件　勝ち {s['win']}（{s['rate']}%）　平均 {s['avg_r']:+.2f}R"
    return "\n".join([fmt("👑 本命", h), fmt("🟢 緑の合図すべて", g), fmt("（参考）見送り含む全合図", a)])


def honmei_text(rows: list[dict], shares: int = 100) -> str:
    """👑本命をルールどおり（損切り−1R／目標+2R／最長10営業日）に決済した場合の損益。100株あたり。
    未決着は直近の終値で評価した含み損益。"""
    hs = [r for r in rows if r.get("honmei") == "1"]
    if not hs:
        return "本命の記録はまだありません"
    done_pl = open_pl = 0.0
    lines, nw, nl, nt = [], 0, 0, 0
    for r in hs:
        try:
            p, st = float(r["price"]), float(r["stop"])
            rr = float(r["r"]) if r.get("r") not in ("", None) else None
        except (KeyError, ValueError):
            continue
        risk = (p - st) * shares
        pl = rr * risk if rr is not None else 0.0
        oc = r.get("outcome")
        if oc in ("win", "loss", "open"):
            done_pl += pl
            nw += oc == "win"; nl += oc == "loss"; nt += oc == "open"
            mark = {"win": "✅目標", "loss": "❌損切り", "open": "⏱10日"}[oc]
        else:
            open_pl += pl
            mark = "…保有中"
        lines.append(f"{r['date_et'][5:]} {r['symbol'].split(':')[-1]} {mark} {pl:+,.0f}$")
    a_pl = a_done = 0.0
    for r in hs:
        try:
            if r.get("a_r") not in ("", None):
                v = float(r["a_r"]) * (float(r["price"]) - float(r["stop"])) * shares
                a_pl += v
                a_done += r.get("a_outcome") == "done"
        except (KeyError, ValueError):
            pass
    head_a = f"\n作者型の出口（2Rで1/3利確→Lowバンド割れまで保有・最長60日）：**{a_pl:+,.0f}$**（決着 {int(a_done)}件、残りは含み）"
    head = (f"決着 {nw + nl + nt}件（目標 {nw}・損切り {nl}・10日経過 {nt}）：**{done_pl:+,.0f}$**　"
            f"保有中 {len(hs) - nw - nl - nt}件の含み：{open_pl:+,.0f}$　合計：**{done_pl + open_pl:+,.0f}$**")
    tail = lines[-12:]
    return head + head_a + "\n" + "\n".join(tail) + (f"\n…ほか {len(lines) - 12} 件" if len(lines) > 12 else "")


if __name__ == "__main__":
    rs = evaluate(dt.date.today())
    print(summary_text(rs))
