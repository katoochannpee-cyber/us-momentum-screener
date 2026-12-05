"""一回限りの分析：作者の 12/4 オンデック（12/3 引けベース）と自作スクリーナーの比較"""
import momentum_alert as m
AUTH_DECK = "CROX ANF BBY ZETA TXN VSAT MPWR DBX EPAM RBRK PAYC".split()
AUTH_PLAN = "U ABNB FROG RCL ANET ACN".split()
rows = m.fetch_universe(); rs = m.rs_scores(rows)
print("母集団", len(rows))
out = []
for r in rows:
    z = m.zone_info(r)
    if not z: continue
    c1, a1 = r["close[1]"], r["ATR[1]"]
    zone = "買い" if z["in_zone"] else ("下げ" if z["hi"] < c1 <= z["hi"] + 0.5 * a1 else None)
    ok, why = m.passes_screen(r, rs.get(r["symbol"]))
    out.append(dict(t=r["name"], rs=rs.get(r["symbol"]), zone=zone, ok=ok, why=why, dist=z["dist"], slope=z["slope"] or 0,
                    atrp=a1 / c1 * 100, dv=c1 * (r["average_volume_30d_calc"] or 0) / 1e6))
by = {o["t"]: o for o in out}
print("\n== 作者のオンデック・プラン ==")
for t in AUTH_DECK + AUTH_PLAN:
    o = by.get(t)
    print(t, "見つからず" if not o else f"RS{o['rs']} ゾーン={o['zone']} 条件={o['why']} 距離{o['dist']:+.2f} 傾き{o['slope']:+.2f} ATR%{o['atrp']:.1f} 代金{o['dv']:.0f}M")
mine = [o for o in out if o["ok"] and o["zone"]]
print(f"\n== 自作スクリーナー（条件OK＋ゾーン内） {len(mine)}件 ==")
for o in sorted(mine, key=lambda o: -o["rs"]):
    mark = "★" if o["t"] in AUTH_DECK else ("◎" if o["t"] in AUTH_PLAN else "・")
    print(f"{mark}{o['t']} RS{o['rs']} {o['zone']} 距離{o['dist']:+.2f} 傾き{o['slope']:+.2f} ATR%{o['atrp']:.1f} 代金{o['dv']:.0f}M")
