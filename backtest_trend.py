"""Trend strategiyasi backtesti (Donchian kanali, kunlik sham, faqat spot BUY) va jonli SMC bot bilan taqqoslash.

Qoidalar oldindan, ilmiy ishdan olingan (Zarattini, Pagani, Barbon — "Catching Crypto Trends", 2025), natijaga
qarab sozlanmagan:
  Kirish — kunlik yopilish oxirgi N kunning eng baland yopilishi bo'lsa; keyingi kun ochilishida BUY.
  Stop   — N kunlik kanal o'rtasi; faqat yuqoriga ko'tariladi.
  Chiqish — "qattiq": narx kun ichida stopga tegsa;  "yumshoq": kun stop ostida yopilsa, ertasi ochilishda.

Ishga tushirish:  python backtest_trend.py trend   |   python backtest_trend.py smc
"""
from __future__ import annotations

import json
import sys
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from backtest import COINBASE, _cb

FEE = 0.003              # har tomonga 0.3% (birja komissiyasi + sirpanish)
RISK = 0.01              # bitta savdoda depozitning 1% i xavf ostida
OUT = Path("hisobot")
PERIODS = [("2016–2019", "2016-01-01", "2020-01-01"), ("2020–2022", "2020-01-01", "2023-01-01"),
           ("2023–2024", "2023-01-01", "2025-01-01"), ("2025–2026", "2025-01-01", "2100-01-01")]
CONFIGS = [dict(n=n, hard=h, btc=b, cap=c)
           for n in (20, 30, 60, 90) for h in (True, False) for b in (False, True) for c in (None, 5.0)]


def name(c: dict) -> str:
    return (f"N={c['n']}, {'qattiq' if c['hard'] else 'yumshoq'} stop" + (", BTC>SMA200" if c["btc"] else "")
            + (f", stop ≤ {c['cap']:.0f}%" if c["cap"] else ""))


def segments(df: pd.DataFrame) -> list[pd.DataFrame]:
    """Birja savdoni to'xtatgan davr (masalan XRP 2021–2023) ustidan indikator hisoblanmasin."""
    cut = (df.index.to_series().diff() > pd.Timedelta(days=5)).cumsum()
    return [g for _, g in df.groupby(cut) if len(g) > 30]


def trades_for(sym: str, df: pd.DataFrame, cfg_: dict, btc_ok: pd.Series) -> list[dict]:
    out = []
    n = cfg_["n"]
    for d in segments(df):
        o, h, l, c = (d[k].to_numpy(float) for k in ("open", "high", "low", "close"))
        roll = d["close"].rolling(n)
        hh, ll = roll.max().to_numpy(), roll.min().to_numpy()
        mid = (hh + ll) / 2
        ok = btc_ok.reindex(d.index).fillna(False).to_numpy(bool)
        pos = None
        for i in range(n, len(d) - 1):
            if pos is None:
                if c[i] >= hh[i] and (ok[i] or not cfg_["btc"]):
                    e, s = o[i + 1], mid[i]
                    if cfg_["cap"]:
                        s = max(s, e * (1 - cfg_["cap"] / 100))
                    if s < e:
                        pos = dict(i=i + 1, entry=e, stop0=s, stop=s)
                else:
                    continue
            if pos is None:
                continue
            j = i + 1                                   # ertangi kun: stop bugungi yopilishgacha bo'lgan ma'lumotdan
            exit_ = None
            if cfg_["hard"] and l[j] <= pos["stop"]:
                exit_ = (j, min(o[j], pos["stop"]) if j > pos["i"] else pos["stop"])
            elif not cfg_["hard"] and c[j] < pos["stop"]:
                exit_ = (j + 1, o[j + 1]) if j + 1 < len(d) else (j, c[j])
            pos["stop"] = max(pos["stop"], mid[j])
            last = j == len(d) - 1
            if exit_ or last:
                k, x = exit_ or (j, c[j])
                r0 = pos["entry"] - pos["stop0"]
                net = x * (1 - FEE) - pos["entry"] * (1 + FEE)
                out.append(dict(sym=sym, t0=d.index[pos["i"]], t1=d.index[k], entry=pos["entry"], stop0=pos["stop0"],
                                exit=x, risk=r0 / pos["entry"] * 100, r=net / r0, pct=net / pos["entry"] * 100,
                                open=bool(last and not exit_)))
                pos = None
    return out


def equity(trades: list[dict], data: dict, start: str) -> pd.Series:
    """Portfel: har savdoda 1% xavf, spot — jami pozitsiya depozitdan oshmaydi, qarz yo'q. Kunlik baholash."""
    days = pd.date_range(pd.Timestamp(start, tz="UTC"), max(d.index[-1] for d in data.values()), freq="D")
    close = {s: d["close"].reindex(days).ffill() for s, d in data.items()}
    opens, closes = {}, {}
    for t in sorted(trades, key=lambda t: (t["t0"], t["sym"])):
        opens.setdefault(t["t0"], []).append(t)
    cash, live, eq = 1.0, [], []
    prev = 1.0
    for day in days:
        for t in [t for t in live if t["t1"] == day and t["t1"] > t["t0"]]:
            cash += t["q"] * t["exit"] * (1 - FEE)
            live.remove(t)
        for t in opens.get(day, []):
            size = min(prev * RISK / (t["risk"] / 100), cash / (1 + FEE))
            if size <= 0:
                continue
            q = size / t["entry"]
            cash -= size * (1 + FEE)
            if t["t1"] == day:
                cash += q * t["exit"] * (1 - FEE)
            else:
                live.append({**t, "q": q})
        prev = cash + sum(t["q"] * float(close[t["sym"]].loc[day]) for t in live)
        eq.append(prev)
    return pd.Series(eq, index=days)


def dd(s: pd.Series) -> float:
    return float((s / s.cummax() - 1).min() * 100)


def cagr(s: pd.Series) -> float:
    y = (s.index[-1] - s.index[0]).days / 365.25
    return float(((s.iloc[-1] / s.iloc[0]) ** (1 / y) - 1) * 100) if y > 0 else 0.0


def sharpe(s: pd.Series) -> float:
    r = s.pct_change().dropna()
    return float(r.mean() / r.std() * np.sqrt(365)) if r.std() > 0 else 0.0


def boot(tr: list[dict], reps: int = 4000) -> tuple[float, float]:
    """O'rtacha R uchun 95% oraliq: savdolar oylar bo'yicha bloklab qayta tanlanadi (koinlar birga harakatlanadi)."""
    if not tr:
        return 0.0, 0.0
    g = {}
    for t in tr:
        g.setdefault(t["t0"].strftime("%Y-%m"), []).append(t["r"])
    b = list(g.values())
    sums, cnt = np.array([sum(x) for x in b]), np.array([len(x) for x in b])
    rng = np.random.default_rng(7)
    ix = rng.integers(0, len(b), (reps, len(b)))
    m = sums[ix].sum(1) / cnt[ix].sum(1)
    return float(np.quantile(m, .025)), float(np.quantile(m, .975))


def stats(tr: list[dict]) -> dict:
    r = np.array([t["r"] for t in tr]) if tr else np.zeros(0)
    if not len(r):
        return dict(n=0, win=0, avg=0, tot=0, pf=0, w=0, l=0, lo=0, hi=0, risk=0, streak=0)
    seq = [t["r"] for t in sorted(tr, key=lambda t: t["t1"])]
    st = best = 0
    for x in seq:
        st = st + 1 if x <= 0 else 0
        best = max(best, st)
    lo, hi = boot(tr)
    return dict(n=len(r), win=100 * (r > 0).mean(), avg=r.mean(), tot=r.sum(),
                pf=r[r > 0].sum() / max(1e-9, -r[r <= 0].sum()), w=r[r > 0].mean() if (r > 0).any() else 0,
                l=r[r <= 0].mean() if (r <= 0).any() else 0, lo=lo, hi=hi,
                risk=float(np.mean([t["risk"] for t in tr])), streak=best)


def trend() -> None:
    end = datetime.now(timezone.utc)
    data = {}
    for sym, prod in COINBASE.items():
        d = _cb(prod, 86400, datetime(2015, 7, 20, tzinfo=timezone.utc), end)
        data[sym] = d[d.index < pd.Timestamp(end.date(), tz="UTC")]     # faqat yopilgan kunlar
        print(sym, len(data[sym]), data[sym].index[0].date(), data[sym].index[-1].date(), flush=True)
    btc = data["⭐ BTC/USD"]
    ok = btc["close"] > btc["close"].rolling(200).mean()
    start = "2016-03-01"
    L = [f"# Trend strategiyasi — backtest, {end:%Y-%m-%d %H:%M} UTC", "",
         f"{len(data)} koin, Coinbase kunlik shamlari, {start} dan. Har tomonga {FEE*100:.1f}% xarajat hisobga olingan. "
         "Spot, faqat BUY, qarzsiz.", "",
         "**Diqqat:** koinlar ro'yxati bugungi ro'yxat (yo'q bo'lib ketgan koinlar yo'q) — altkoin natijalari haqiqatdan "
         "yaxshiroq ko'rinadi. BTC/ETH natijasi ishonchliroq.", ""]
    res, js = {}, {"generated": end.isoformat(), "configs": {}}
    for label, syms in (("13 koin", list(data)), ("Faqat BTC va ETH", [s for s in data if "⭐" in s])):
        sub = {s: data[s] for s in syms}
        L += [f"## {label}", "",
              "| Variant | Savdo | Foydali | O'rt. R | 95% oraliq | Jami R | PF | O'rt. foyda/zarar R | Stop % | Ketma-ket stop | Yillik % | Maks. pasayish | Sharpe |",
              "|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
        for c in CONFIGS:
            tr = [t for s in syms for t in trades_for(s, data[s], c, ok) if t["t0"] >= pd.Timestamp(start, tz="UTC")]
            eq = equity(tr, sub, start)
            s = stats(tr)
            res[label, name(c)] = (tr, eq)
            L.append(f"| {name(c)} | {s['n']} | {s['win']:.0f}% | {s['avg']:+.2f} | {s['lo']:+.2f}…{s['hi']:+.2f} | {s['tot']:+.0f} "
                     f"| {s['pf']:.2f} | {s['w']:+.1f}/{s['l']:+.1f} | {s['risk']:.1f} | {s['streak']} | {cagr(eq):+.1f}% | {dd(eq):.0f}% | {sharpe(eq):.2f} |")
        L += ["", f"### {label} — davrlar bo'yicha (savdo soni / foydali % / jami R / portfel %)", "",
              "| Variant | " + " | ".join(p[0] for p in PERIODS) + " |", "|---|" + "---|" * len(PERIODS)]
        for c in CONFIGS:
            tr, eq = res[label, name(c)]
            cells = []
            for _, a, b in PERIODS:
                a, b = pd.Timestamp(a, tz="UTC"), pd.Timestamp(b, tz="UTC")
                p = stats([t for t in tr if a <= t["t0"] < b])
                e = eq[(eq.index >= a) & (eq.index < b)]
                cells.append(f"{p['n']} / {p['win']:.0f}% / {p['tot']:+.0f}R / {(e.iloc[-1]/e.iloc[0]-1)*100:+.0f}%")
            L.append(f"| {name(c)} | " + " | ".join(cells) + " |")
        L.append("")
    b = btc["close"][btc.index >= start]
    L += [f"**Taqqoslash — BTC olib ushlab turish:** yillik {cagr(b):+.1f}%, maks. pasayish {dd(b):.0f}%, Sharpe {sharpe(b):.2f}", ""]
    for _, a, z in PERIODS:
        e = b[(b.index >= a) & (b.index < z)]
        L.append(f"- {a[:4]}: BTC {(e.iloc[-1]/e.iloc[0]-1)*100:+.0f}%, pasayish {dd(e):.0f}%")
    OUT.mkdir(exist_ok=True)
    (OUT / "trend_backtest.md").write_text("\n".join(L) + "\n")
    for (label, nm), (tr, eq) in res.items():
        js["configs"][f"{label}|{nm}"] = {
            "eq": [round(float(x), 4) for x in eq.iloc[::7]], "eq_start": str(eq.index[0].date()),
            "trades": [[t["sym"], str(t["t0"].date()), str(t["t1"].date()), float(f"{t['entry']:.6g}"), float(f"{t['stop0']:.6g}"),
                        float(f"{t['exit']:.6g}"), round(t["r"], 3), t["open"]] for t in tr]}
    js["btc"] = [[str(i.date()), *[round(float(v), 1) for v in (r.open, r.high, r.low, r.close)]] for i, r in btc.iterrows()]
    (OUT / "trend_backtest.json").write_text(json.dumps(js, ensure_ascii=False, separators=(",", ":")))
    print("\n".join(L))


# ------------------------------------------------------------------ jonli SMC bot — uzoq davr
def _smc_load(a):
    import backtest_v2 as v2
    try:
        return a[0], v2.load(a[1], a[2])
    except Exception as e:
        print(a[0], "XATO", e, flush=True)
        return a[0], None


def smc(days: int = 730) -> None:
    import backtest_v2 as v2
    import strategy
    v2.DAYS = days
    live = next(k for k in v2.VARIANTS if "JONLI" in k)
    v2.VARIANTS = {live: v2.VARIANTS[live]}
    end = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    with ProcessPoolExecutor(3) as ex:
        data = {s: d for s, d in ex.map(_smc_load, [(s, p, end) for s, p in COINBASE.items()]) if d is not None}
    print({s: len(d["15m"]) for s, d in data.items()}, flush=True)
    btc = data["⭐ BTC/USD"]
    with ProcessPoolExecutor() as ex:
        tr = [x for part in ex.map(v2.run_symbol, [(s, d, btc) for s, d in data.items()]) for x in part]
    done = lambda T: [x for x in T if x["res"] in ("TP", "stop", "TP1 + zararsiz", "vaqt tugadi")]
    capped = v2.cap_open(tr, 3, "jonli")

    def gate(x):
        if "BTC" not in x["symbol"]:
            return True
        f, p = v2.snapshot(btc, x["t"])
        return strategy._trend_4h(f, p) is not None

    L = [f"# Jonli SMC bot — {days} kunlik backtest, {end:%Y-%m-%d %H:%M} UTC", "",
         f"{len(data)} koin. Boshqaruv: TP1 da 50%, stop kirishga. Xarajat: har tomonga {FEE*100:.1f}%.", "",
         "| Variant | Savdo | Foydali | Jami R (xarajatsiz) | Jami R (xarajat bilan) | O'rt. R | 95% oraliq |", "|---|---|---|---|---|---|---|"]
    rows = {"Jonli bot (≤3 ochiq xavf)": capped, "Jonli bot + BTC ga ham trend filtri": v2.cap_open([x for x in tr if gate(x)], 3, "f"),
            "Cheklovsiz (barcha signallar)": tr}
    for k, T in rows.items():
        d = [dict(t0=x["t"], t1=x["until"], r=x["b"] - 2 * FEE * 100 / x["risk"], raw=x["b"], risk=x["risk"]) for x in done(T)]
        s = stats(d)
        L.append(f"| {k} | {s['n']} | {s['win']:.0f}% | {sum(x['raw'] for x in d):+.1f} | {s['tot']:+.1f} | {s['avg']:+.2f} | {s['lo']:+.2f}…{s['hi']:+.2f} |")
    L += ["", "## Jonli bot — choraklar bo'yicha", "", "| Chorak | Savdo | Xarajatsiz R | Xarajat bilan R |", "|---|---|---|---|"]
    q = {}
    for x in done(capped):
        q.setdefault(f"{x['t'].year}-Q{(x['t'].month - 1) // 3 + 1}", []).append(x)
    for k in sorted(q):
        L.append(f"| {k} | {len(q[k])} | {sum(x['b'] for x in q[k]):+.1f} | {sum(x['b'] - 2 * FEE * 100 / x['risk'] for x in q[k]):+.1f} |")
    (OUT / "smc_uzoq_backtest.md").write_text("\n".join(L) + "\n")
    print("\n".join(L))


if __name__ == "__main__":
    {"trend": trend, "smc": smc}[sys.argv[1] if len(sys.argv) > 1 else "trend"]()
