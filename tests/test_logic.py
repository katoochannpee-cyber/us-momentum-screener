"""12/3（米国）の実データで、作者のAIシグナルと同じ判定になるかを確かめる。
python -m pytest -q tests/  または  python tests/test_logic.py"""
import datetime as dt, json, sys, tempfile
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import momentum_alert as m

ROWS = [  # TradingView スキャナーの値（12/3 引け時点。close[1] 等は 12/2）
 {"symbol":"NYSE:ACN","name":"ACN","close":249.7,"open":231.81,"high":249.87,"low":230.45,"close[1]":235.43,"high[1]":236.22,"low[1]":230,"EMA21[1]":237.09953154758952,"EMA21[2]":237.26648470234846,"ATR[1]":9.672117285093167,"EMA50":228.47,"EMA200":209.90,"Perf.3M":30.05,"Perf.6M":38.02,"Perf.Y":-4.69,"SMA10|1W":236.9,"average_volume_30d_calc":5180883},
 {"symbol":"NASDAQ:CDW","name":"CDW","close":181.21,"open":173.28,"high":185.73,"low":170.3031,"close[1]":173.3,"high[1]":174.8,"low[1]":171.75,"EMA21[1]":167.39432061615477,"EMA21[2]":166.80375267777026,"ATR[1]":7.849207169437362,"EMA50":160.46,"EMA200":146.66,"Perf.3M":18.43,"Perf.6M":31.71,"Perf.Y":26.73,"SMA10|1W":159.56,"average_volume_30d_calc":1554195},
 {"symbol":"NYSE:U","name":"U","close":50.52,"open":52.285,"high":52.285,"low":49.0503,"close[1]":53.06,"high[1]":53.9647,"low[1]":51.9,"EMA21[1]":48.67640476520845,"EMA21[2]":48.238045241729296,"ATR[1]":2.8103776430118463,"EMA50":46.01,"EMA200":38.33,"Perf.3M":21.85,"Perf.6M":63.23,"Perf.Y":11.35,"SMA10|1W":45.93,"average_volume_30d_calc":12225095},
 {"symbol":"NASDAQ:ABNB","name":"ABNB","close":182.18,"open":181.49,"high":183.05,"low":179.2,"close[1]":184.32,"high[1]":185.76,"low[1]":183.0241,"EMA21[1]":177.74020313946917,"EMA21[2]":177.0822234534161,"ATR[1]":6.348091464134674,"EMA50":174.33,"EMA200":157.51,"Perf.3M":-0.53,"Perf.6M":35.93,"Perf.Y":54.05,"SMA10|1W":174.69,"average_volume_30d_calc":4913495},
]

# 場中10時ごろを想定：CDWは引け（181.21）だと 上限＋0.5ATR（≈179.17）を超えるため、寄り直後の水準に置き換える
ROWS[1] = dict(ROWS[1], close=176.0)


def setup(tmp):
    m.STATE_PATH = Path(tmp) / "sent.json"; m.LOG_PATH = Path(tmp) / "log.csv"
    m.WATCHLIST_PATH = Path(tmp) / "wl.txt"; m.WATCHLIST_PATH.write_text("ACN CDW U ABNB")
    m.post_discord = lambda p, mode: None

def test_zone_and_signals():
    with tempfile.TemporaryDirectory() as tmp:
        setup(tmp)
        now = dt.datetime(2026, 12, 3, 10, 0, tzinfo=m.ET)
        logs = m.run("LIVE", rows=ROWS, now_et=now)
        got = {l["symbol"]: l for l in logs}
        assert set(got) == {"NYSE:ACN", "NASDAQ:CDW"}, got.keys()      # U・ABNB は前日の引けで買いゾーンの上
        assert got["NYSE:ACN"]["signal"] == "R2G+高値抜け+21EMA奪還"   # 寄り231.81 < 21EMA 237.10 → 引け249.70
        assert abs(got["NYSE:ACN"]["dist_atr"] - (-0.17)) < 0.01      # 作者のAI：構造距離 −0.17×ATR
        assert got["NASDAQ:CDW"]["signal"] == "R2G+高値抜け"
        # 同じ日の2回目は重複通知しない
        assert m.run("LIVE", rows=ROWS, now_et=now.replace(hour=10, minute=30)) == []
        # 翌日は新しく数える
        assert len(m.run("LIVE", rows=ROWS, now_et=dt.datetime(2026, 12, 4, 10, 0, tzinfo=m.ET))) == 2

def test_ema_reclaim_rbrk():
    """12/8 RBRK：前日終値より上で寄ったのでR2Gではなく、前日高値も抜けていない。
    作者は「安く始まってから21EMAを超えたタイミングで買った」→ 21EMA奪還だけが出ること。"""
    r = {"close": 119.79, "open": 111.38, "close[1]": 110.47, "high[1]": 121.81, "EMA21[1]": 112.6}
    assert m.detect(r, {}) == ["21EMA奪還"]
    r2 = dict(r, close=112.0)          # まだ21EMAの下
    assert m.detect(r2, {}) == []
    r3 = dict(r, open=113.5)           # 21EMAの上で寄った日は奪還ではない
    assert m.detect(r3, {}) == []


def test_once_per_day_and_chase():
    with tempfile.TemporaryDirectory() as tmp:
        setup(tmp)
        now = dt.datetime(2026, 12, 3, 10, 0, tzinfo=m.ET)
        assert len(m.run("LIVE", rows=ROWS, now_et=now)) == 2
        # 同じ日にさらに高値を更新しても、通知済みの銘柄は2回目を送らない
        rows2 = [dict(r, close=r["close"] + 1, high=r["high"] + 1) for r in ROWS]
        assert m.run("LIVE", rows=rows2, now_et=now.replace(minute=30)) == []
    with tempfile.TemporaryDirectory() as tmp:
        setup(tmp)
        # NAVN型：前日は買いゾーン、当日急騰で 上限＋0.5ATR を超えた → 通知しない
        r = dict(ROWS[1])            # CDW 上限 ≈ 167.39+7.85 = 175.24、＋0.5ATR ≈ 179.17
        r["close"] = 185.0
        logs = m.run("LIVE", rows=[r, ROWS[0]], now_et=dt.datetime(2026, 12, 3, 10, 0, tzinfo=m.ET))
        assert {l["symbol"] for l in logs} == {"NYSE:ACN"}


def test_market_and_earnings_skip():
    q_bad = {"close": 635.52, "close[1]": 653.69, "EMA21": 658.74, "EMA21[1]": 661.06, "SMA10|1W": 674.13}
    q_ok = {"close": 690, "close[1]": 690, "EMA21": 660, "EMA21[1]": 660, "SMA10|1W": 670}
    assert m.market_block(q_bad).startswith("QQQ終値 653.69")   # 作者の12/10の見送り理由と同じ数値
    assert m.market_block(q_ok) is None and m.market_block(None) is None
    today = dt.date(2026, 12, 10)
    ts = dt.datetime(2026, 12, 18, 7, 0, tzinfo=m.ET).timestamp()
    assert m.earnings_days({"earnings_release_next_date": ts}, today) == 6
    with tempfile.TemporaryDirectory() as tmp:
        setup(tmp)
        rows = [dict(ROWS[0], earnings_release_next_date=ts), ROWS[1]]
        logs = m.run("LIVE", rows=rows, now_et=dt.datetime(2026, 12, 3, 10, 0, tzinfo=m.ET), market=q_bad)
        got = {l["symbol"]: l["skip"] for l in logs}
        assert "QQQ終値" in got["NASDAQ:CDW"] and "QQQ終値" in got["NYSE:ACN"]


def test_bands():
    import datetime as d
    base = d.datetime(2026, 11, 1, 16, 0, tzinfo=m.ET)
    ts = [int((base + d.timedelta(days=i)).timestamp()) for i in range(40)]
    hi = [100 + i for i in range(40)]; lo = [90 + i for i in range(40)]
    b = m.bands_from_bars(ts, hi, lo, (base + d.timedelta(days=39)).date())   # 当日分は除外
    assert b and b["hi"] - b["lo"] == 10 and b["hi"] < 139
    assert m.band_text({"band": b}).count("/") == 1 and m.band_text({}) is None


def test_honmei_and_judge():
    import evaluate as ev
    D = dt.date
    bars = [(D(2026,12,1),105,99,104),(D(2026,12,2),108,103,107),(D(2026,12,3),113,106,112)]
    assert ev.judge(104, 100, 112, bars, D(2026,12,1))["outcome"] == "win"          # 3日目に2R到達
    assert ev.judge(104, 100, 112, [(D(2026,12,1),105,99,99.5)], D(2026,12,1))["outcome"] == "loss"  # 当日終値で割れ
    bars2 = [(D(2026,12,1),105,101,104),(D(2026,12,2),113,99,110)]
    assert ev.judge(104, 100, 112, bars2, D(2026,12,1))["outcome"] == "loss"        # 同日なら損切り優先
    with tempfile.TemporaryDirectory() as tmp:
        setup(tmp)
        logs = m.run("LIVE", rows=ROWS, now_et=dt.datetime(2026, 12, 3, 10, 0, tzinfo=m.ET), market=None)
        assert all("score" in l for l in logs)
        assert sum(l["honmei"] for l in logs) <= m.CFG["honmei_max"]


def test_market_window():
    f = lambda *a: m.market_window(dt.datetime(*a, tzinfo=m.ET))[0]
    assert f(2026, 12, 3, 10, 0) and f(2026, 12, 3, 16, 4)
    assert not f(2026, 12, 3, 9, 40) and not f(2026, 12, 3, 16, 10)
    assert not f(2026, 12, 5, 11, 0)          # 土曜
    assert not f(2026, 12, 25, 11, 0)         # クリスマス
    assert not f(2026, 12, 24, 13, 30)        # 短縮取引の引け後

if __name__ == "__main__":
    test_zone_and_signals(); test_market_window(); print("すべて合格")


def test_judge_gaps():
    import evaluate as ev
    D = dt.date
    # 窓を開けて損切り(100)より下で始まる → 始値97で決済（−1.75R）
    bars = [(D(2026,12,1),105,103,104,103.5), (D(2026,12,2),99,95,96,97)]
    j = ev.judge(104, 100, 112, bars, D(2026,12,1))
    assert j["outcome"] == "loss" and j["exit"] == 97 and j["r"] == -1.75
    # 窓を開けて目標(112)より上で始まる → 始値115で利確（+2.75R）
    bars = [(D(2026,12,1),105,103,104,103.5), (D(2026,12,2),118,114,116,115)]
    j = ev.judge(104, 100, 112, bars, D(2026,12,1))
    assert j["outcome"] == "win" and j["exit"] == 115 and j["r"] == 2.75
    # 合図の日に終値で割れたら終値で決済
    j = ev.judge(104, 100, 112, [(D(2026,12,1),105,98,99,103)], D(2026,12,1))
    assert j["outcome"] == "loss" and j["r"] == -1.25


def test_judge_author():
    import evaluate as ev
    D = dt.date
    base = [(D(2026,11,1)+dt.timedelta(days=i), 101, 99, 100, 100) for i in range(30)]
    sig = D(2026,12,1)
    # 合図100・損切り96（R=4）・目標108。2日目に108到達→1/3利確、その後 上昇して Lowバンド割れで決済
    bars = base + [(sig,101,99,100,100),(D(2026,12,2),109,104,108,105),(D(2026,12,3),115,110,114,110),
                   (D(2026,12,4),114,90,91,113)]
    j = ev.judge_author(100, 96, bars, sig)
    assert j["a_outcome"] == "done" and j["a_days"] == 3
    # 1/3×(+2R) ＋ 2/3×建値ストップ(0R) … 4日目は安値90で建値100を割る → 0R
    assert abs(j["a_r"] - 0.67) < 0.01
    # 窓を開けて損切り割れ
    bars2 = base + [(sig,101,99,100,100),(D(2026,12,2),95,90,92,94)]
    assert ev.judge_author(100, 96, bars2, sig)["a_r"] == -1.5
