"""trend.py jonli mantiqi backtest bilan bir xil savdo berishini tekshiradi (hisobot/trend_backtest.json dagi BTC narxlari)."""
import json

import numpy as np
import pandas as pd

import backtest_trend as bt
import trend

js = json.load(open("hisobot/trend_backtest.json"))
d = pd.DataFrame(js["btc"], columns=["t", "open", "high", "low", "close"])
d["t"] = pd.to_datetime(d["t"], utc=True)
d = d.set_index("t").astype(float)
ref = [t for t in bt.trades_for("BTC/USD", d, dict(n=20, hard=True, btc=False, cap=5.0), pd.Series(True, d.index)) if not t["open"]]

for every in (1, 3):                      # har kuni yoki uch kunda bir ishga tushgan bot (ochiq savdo baribir to'g'ri yuritilsin)
    st, got, cur = {"kun": {}, "ochiq": {}}, [], None
    for i in range(400 if every == 3 else 25, len(d), every):
        now = d.index[i].timestamp()
        d1, price = d.iloc[max(0, i - 700):i], float(d["open"].iloc[i])
        p = st["ochiq"].get("BTC/USD")
        ltf = d[(d.index >= pd.Timestamp(p["chk"], unit="s", tz="UTC")) & (d.index < d.index[i])] if p else None
        for kind, t, _ in trend.step("BTC/USD", st, d1, ltf, price, now):
            if kind == "exit":
                got.append((pd.Timestamp(t["t"], unit="s", tz="UTC"), t["entry"], t["stop0"], t["exit"]))
            elif kind == "buy":
                st["ochiq"]["BTC/USD"] = t
                st["kun"]["BTC/USD"] = str(d1.index[-1].date())
            else:
                t["told"] = t["stop"]
    a = {str(x["t0"].date()): (x["entry"], x["stop0"], x["exit"]) for x in ref}
    b = {str(t.date()): (e, s, x) for t, e, s, x in got}
    same = [k for k in b if k in a and np.allclose(a[k], b[k], rtol=1e-6)]
    print(f"har {every} kun: backtest {len(a)}, jonli {len(b)}, bir xil {len(same)}")
    for k in sorted(set(a) ^ set(b))[:6]:
        print("  farq:", k, a.get(k), b.get(k))
    for k in [k for k in b if k in a and k not in same][:6]:
        print("  qiymat farqi:", k, a[k], b[k])
