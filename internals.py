"""作者の「米国市場の内部指標」の地合いスコア（4指標 × 3本の線 = 12点）。

指標（有利な向き）:
  クレジットスプレッド SHY/HYG（下）・VIX（下）・グロース主導 IWF/IWD（上）・流動性 UUP（下）
線: 日足21EMA・週足10SMA（週末終値の10本平均、今週分を含む）・日足200SMA
乖離 = (終値 / 線 − 1) × 100。有利な向きをプラスにそろえて表示（作者の表示と同じ）。
"""
from __future__ import annotations

import datetime as dt
import sys

import requests

YF = "https://query1.finance.yahoo.com/v8/finance/chart/{t}?range=2y&interval=1d"
HEADERS = {"User-Agent": "Mozilla/5.0"}
SPEC = [  # 名前, 分子, 分母, 有利な向き(+1=上が有利, -1=下が有利)
    ("信用", "SHY", "HYG", -1),
    ("VIX", "^VIX", None, -1),
    ("グロース", "IWF", "IWD", +1),
    ("ドル", "UUP", None, -1),
]


def closes(ticker: str) -> dict[dt.date, float]:
    r = requests.get(YF.format(t=ticker), headers=HEADERS, timeout=20)
    r.raise_for_status()
    res = r.json()["chart"]["result"][0]
    out = {}
    for t, c in zip(res["timestamp"], res["indicators"]["quote"][0]["close"]):
        if c is not None:
            out[dt.datetime.utcfromtimestamp(t).date()] = c
    return out


def lines(series: list[tuple[dt.date, float]]) -> dict:
    vals = [v for _, v in series]
    k = 2 / 22
    e = sum(vals[:21]) / 21
    for v in vals[21:]:
        e += k * (v - e)
    weeks: dict[tuple, float] = {}
    for d, v in series:
        weeks[d.isocalendar()[:2]] = v          # 各週の最後の終値
    wk = list(weeks.values())[-10:]
    return {"close": vals[-1], "ema21": e, "w10": sum(wk) / len(wk), "sma200": sum(vals[-200:]) / min(200, len(vals))}


def compute(today: dt.date | None = None) -> dict:
    data, cache = [], {}
    for name, a, b, sgn in SPEC:
        for t in (a, b):
            if t and t not in cache:
                cache[t] = closes(t)
        sa = cache[a]
        if b:
            sb = cache[b]
            ser = [(d, sa[d] / sb[d]) for d in sorted(sa) if d in sb]
        else:
            ser = sorted(sa.items())
        if today:
            ser = [x for x in ser if x[0] < today]   # 前日までの確定足
        L = lines(ser)
        dev = {k: round(sgn * (L["close"] / L[k] - 1) * 100, 2) for k in ("ema21", "w10", "sma200")}
        pts = sum(v > 0 for v in dev.values())
        data.append({"name": name, "close": L["close"], "dev": dev, "pts": pts,
                     "state": "リスクオン" if pts == 3 else ("リスクオフ" if pts == 0 else "強弱混在")})
    return {"score": sum(x["pts"] for x in data), "items": data}


def text(res: dict) -> str:
    icon = {"リスクオン": "🟢", "強弱混在": "🔵", "リスクオフ": "🔴"}
    parts = [f"{icon[x['state']]}{x['name']}{x['pts']}" for x in res["items"]]
    return f"🌡 地合いスコア **{res['score']}/12**　" + "　".join(parts)


if __name__ == "__main__":
    r = compute(dt.date.today())
    print(text(r))
    for x in r["items"]:
        print(x["name"], round(x["close"], 4), x["dev"], x["state"])
