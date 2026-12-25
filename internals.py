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


def history(today: dt.date, n: int = 3) -> list[int]:
    """直近 n 本の確定足それぞれの地合いスコア（古い順）。"""
    cache = {t: closes(t) for _, a, b, _ in SPEC for t in (a, b) if t}
    days = sorted(d for d in cache["IWF"] if d < today)[-n:]
    return [compute(d + dt.timedelta(days=1), cache)["score"] for d in days]


def compute(today: dt.date | None = None, cache: dict | None = None) -> dict:
    data, cache = [], (cache if cache is not None else {})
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


LINE_NAME = {"ema21": "21EMA", "w10": "10週線", "sma200": "200日線"}
SGN = {name: sgn for name, _, _, sgn in SPEC}


def flips(res: dict, n: int = 3) -> list[str]:
    """作者の「次に反転しそうな条件」：線との距離が近い順に n 件。"""
    cand = []
    for x in res["items"]:
        sgn = SGN[x["name"]]
        for k, v in x["dev"].items():
            good = v > 0
            up = (sgn < 0) == good          # 価格がどちらに動くと切り替わるか
            cand.append((abs(v), f"{x['name']} {LINE_NAME[k]}：あと{abs(v):.2f}%"
                                 f"{'上が' if up else '下が'}れば{'不利' if good else '有利'}へ"))
    return [t for _, t in sorted(cand)[:n]]


def text(res: dict) -> str:
    icon = {"リスクオン": "🟢", "強弱混在": "🔵", "リスクオフ": "🔴"}
    parts = [f"{icon[x['state']]}{x['name']}{x['pts']}" for x in res["items"]]
    head = f"🌡 地合いスコア **{res['score']}/12**　" + "　".join(parts)
    return head + "\n🔄 次に反転しそうな条件：" + "／".join(flips(res))


if __name__ == "__main__":
    r = compute(dt.date.today())
    print(text(r))
    for x in r["items"]:
        print(x["name"], round(x["close"], 4), x["dev"], x["state"])
