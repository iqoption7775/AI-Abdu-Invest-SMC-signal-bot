"""Trend strategiyasi (Donchian kanali) — kunlik sham, faqat spot BUY, faqat BTC va ETH.

  Kirish  — kunlik yopilish oxirgi N kunning eng baland yopilishi bo'lsa.
  Stop    — N kunlik kanal o'rtasi, lekin kirishdan ko'pi bilan TREND_MAX_STOP_PCT pastda. Har kuni faqat yuqoriga ko'tariladi.
  Chiqish — narx stopga tegsa. TP yo'q: katta trend oxirigacha ushlanadi.

Asos: Zarattini, Pagani, Barbon — "Catching Crypto Trends" (2025). Sinov: backtest_trend.py → hisobot/trend_backtest.md
("Faqat BTC va ETH", N=20, qattiq stop, stop ≤ 5%). Altkoinlar olinmagan: 2025–2026 da ularda natija manfiy.

Holat state.json da "_trend" kalitida: {"kun": {koin: oxirgi tekshirilgan kun}, "ochiq": {koin: savdo}}.
"""
from __future__ import annotations

import io
import time
import traceback

import pandas as pd

import config as cfg
from data import _kraken
from strategy import fmt
from telegram import send

KEY = "_trend"
DAY = pd.Timedelta(days=1)


def channel(d1: pd.DataFrame) -> tuple[pd.Series, pd.Series]:
    """Kunlik yopilishlar bo'yicha kanal: (tepasi, o'rtasi)."""
    r = d1["close"].rolling(cfg.TREND_N)
    top = r.max()
    return top, (top + r.min()) / 2


def check_open(p: dict, d1: pd.DataFrame, ltf: pd.DataFrame) -> dict:
    """Ochiq savdoni oxirgi tekshiruvdan hozirgacha shamma-sham yuradi. ltf — kichik shamlar (vaqt bo'yicha tartiblangan).

    Kun davomida amal qiladigan stop — kechagi yopilishgacha bo'lgan kanal o'rtasi (backtest bilan bir xil).
    p["stop"] yangilanadi; stopga tegilgan bo'lsa p["exit"], p["exit_t"] qo'shiladi."""
    _, mid = channel(d1)
    t0 = pd.Timestamp(p["t"], unit="s", tz="UTC")
    levels = mid[mid.index >= t0.floor("D")].cummax()          # kirish kunidan boshlab
    since = pd.Timestamp(p["chk"], unit="s", tz="UTC")
    for ts, o, lo in zip(ltf.index, ltf["open"], ltf["low"]):
        if ts < since:
            continue
        done = levels[levels.index < ts.floor("D")]            # shu kundan oldin yopilgan kunlar
        if len(done):
            p["stop"] = max(p["stop"], float(done.iloc[-1]))
        if lo <= p["stop"]:
            p["exit"], p["exit_t"] = min(float(o), p["stop"]), ts.timestamp()
            return p
    if len(levels):                                            # bugungi amaldagi stop
        p["stop"] = max(p["stop"], float(levels.iloc[-1]))
    return p


def entry_signal(d1: pd.DataFrame, price: float) -> dict | None:
    """Oxirgi YOPILGAN kun yangi N kunlik cho'qqi bo'lsa — kirish rejasi."""
    if len(d1) < cfg.TREND_N + 5:
        return None
    top, mid = channel(d1)
    if d1["close"].iloc[-1] < top.iloc[-1]:
        return None
    stop = max(float(mid.iloc[-1]), price * (1 - cfg.TREND_MAX_STOP_PCT / 100))
    if stop >= price:
        return None                                            # narx allaqachon stop ostida
    return {"entry": price, "stop0": stop, "stop": stop}


# ------------------------------------------------------------------ xabarlar
def _share(risk_pct: float) -> float:
    """1% xavf uchun pozitsiya: depozitning necha foizi (spot — 100% dan oshmaydi)."""
    return min(100.0, 100.0 / risk_pct)


def text_buy(sym: str, p: dict) -> str:
    risk = (p["entry"] - p["stop"]) / p["entry"] * 100
    return "\n".join([
        f"🟢 <b>BUY — {sym}</b>  ·  <i>{cfg.BRAND}</i>",
        "📈 <b>Trend strategiyasi</b> (kunlik)",
        "",
        f"📍 Kirish: <b>{fmt(p['entry'])}</b>  (bozor narxi)",
        f"🛑 Stop: <b>{fmt(p['stop'])}</b>  (−{risk:.2f}%)",
        "🎯 TP yo'q: stop narx ortidan ko'tariladi, bot yangi stopni yozib turadi",
        "",
        f"💼 1% xavf uchun: depozitning {_share(risk):.0f}% iga olinadi",
        "🔎 <i>Spot. O'zingiz ham tahlil qiling. Moliyaviy maslahat emas.</i>"])


def text_stop(sym: str, p: dict, old: float) -> str:
    locked = (p["stop"] - p["entry"]) / p["entry"] * 100
    note = f"endi stop kirishdan {locked:+.1f}% da" if locked >= 0 else f"qolgan xavf {-locked:.1f}%"
    return (f"🔼 <b>{sym}</b> · Trend: stopni ko'taring\n\n"
            f"🛑 {fmt(old)} → <b>{fmt(p['stop'])}</b>\n<i>Kirish {fmt(p['entry'])} — {note}.</i>")


def text_exit(sym: str, p: dict) -> str:
    pct = (p["exit"] - p["entry"]) / p["entry"] * 100
    r = (p["exit"] - p["entry"]) / (p["entry"] - p["stop0"])
    return (f"⏹ <b>{sym}</b> · Trend: savdo yopildi (stop)\n\n"
            f"Kirish {fmt(p['entry'])} → chiqish <b>{fmt(p['exit'])}</b>\n"
            f"Natija: <b>{r:+.2f}R</b>  ({pct:+.2f}%), komissiyasiz")


def render(sym: str, d1: pd.DataFrame, p: dict) -> bytes:
    """Kunlik grafik: shamlar, kanal, kirish va stop."""
    import chart as c
    plt, np = c.plt, c.np
    top, mid = channel(d1)
    d, top, mid = d1.iloc[-90:], top.iloc[-90:], mid.iloc[-90:]
    n, right = len(d), len(d) + 22
    o, h, l, cl = (d[k].to_numpy(float) for k in ("open", "high", "low", "close"))
    lo, hi = min(l.min(), p["stop"]), max(h.max(), p["entry"])
    pad = (hi - lo) * 0.07
    fig = plt.figure(figsize=(12.8, 7.2), dpi=100, facecolor=c.BG)
    ax = fig.add_axes([0.03, 0.07, 0.90, 0.83], facecolor=c.PANEL)
    for s in ax.spines.values():
        s.set_color(c.GRID)
    ax.grid(color=c.GRID, linewidth=0.6)
    ax.set_xlim(-1, right)
    ax.set_ylim(lo - pad, hi + pad)
    ax.yaxis.tick_right()
    ax.tick_params(colors=c.MUTED, labelsize=9, length=0)
    ax.yaxis.set_major_formatter(plt.FuncFormatter(lambda v, _: fmt(v)))
    ticks = list(range(0, n, 14))
    ax.set_xticks(ticks)
    ax.set_xticklabels([d.index[i].strftime("%d.%m") for i in ticks])
    xs = np.arange(n)
    up = cl >= o
    ax.vlines(xs, l, h, color=np.where(up, c.UP, c.DOWN), linewidth=1.0, zorder=3)
    ax.bar(xs, np.maximum(np.abs(cl - o), (hi - lo) * 0.0012), 0.66, bottom=np.minimum(o, cl),
           color=np.where(up, c.UP, c.DOWN), zorder=4)
    ax.plot(xs, top.to_numpy(), color=c.ENTRY, lw=1.6, zorder=5, label=f"{cfg.TREND_N} kunlik cho'qqi")
    ax.plot(xs, mid.to_numpy(), color=c.LIQ_C, lw=1.6, ls=(0, (4, 3)), zorder=5, label="Kanal o'rtasi (stop yo'li)")
    risk = (p["entry"] - p["stop"]) / p["entry"] * 100
    ax.add_patch(c.Rectangle((n, p["stop"]), right - n, p["entry"] - p["stop"], color=c.STOP, alpha=0.18, lw=0))
    ys = c._spread([p["stop"], p["entry"]], (hi - lo) * 0.055)
    for y, yl, txt, col in ((p["stop"], ys[0], f"Stop  {fmt(p['stop'])}  −{risk:.1f}%", c.STOP),
                            (p["entry"], ys[1], f"Kirish  {fmt(p['entry'])}", c.ENTRY)):
        ax.hlines(y, n - 1, right, color=col, linewidth=1.5, zorder=6)
        ax.text(right - 0.6, yl, txt, color="white", fontsize=11, ha="right", va="center", fontweight="bold", zorder=7,
                bbox=dict(boxstyle="round,pad=0.35", facecolor=col, edgecolor="none"))
    ax.legend(loc="upper left", facecolor=c.PANEL, edgecolor=c.GRID, labelcolor=c.TEXT, fontsize=10)
    fig.text(0.03, 0.945, f"{sym}  ·  1D  ·  TREND BUY", color=c.TEXT, fontsize=17, fontweight="bold", va="center")
    fig.text(0.93, 0.945, cfg.BRAND, color=c.ENTRY, fontsize=13, fontweight="bold", va="center", ha="right")
    buf = io.BytesIO()
    fig.savefig(buf, format="png", facecolor=c.BG)
    plt.close(fig)
    return buf.getvalue()


# ------------------------------------------------------------------ jonli ish
def fetch_frames(ticker: str, need_ltf: bool, since: float) -> tuple[pd.DataFrame, pd.DataFrame | None, float]:
    """(yopilgan kunlik shamlar, kichik shamlar, joriy narx). Savdo ochiq bo'lsa 1H; birinchi to'liqsiz soat uchun 5m."""
    raw = _kraken(ticker, 1440)
    today = pd.Timestamp.now(tz="UTC").floor("D")
    d1, price = raw[raw.index < today], float(raw["close"].iloc[-1])
    if not need_ltf:
        return d1, None, price
    h1 = _kraken(ticker, 60)
    t = pd.Timestamp(since, unit="s", tz="UTC")
    hour = t.ceil("h")
    m5 = _kraken(ticker, 5)
    part = m5[(m5.index >= t) & (m5.index < hour)]
    return d1, pd.concat([part, h1[h1.index >= hour]]), price


def step(sym: str, st: dict, d1: pd.DataFrame, ltf: pd.DataFrame | None, price: float, now: float) -> list[tuple]:
    """Bitta koin uchun bitta tekshiruv. Qaytaradi: hodisalar [("exit"|"stop"|"buy", savdo, eski_stop)]. st o'zgaradi."""
    events = []
    p = st["ochiq"].get(sym)
    if p and ltf is not None:
        before = p["stop"]
        check_open(p, d1, ltf)
        if "exit" not in p and price <= p["stop"]:
            p["exit"], p["exit_t"] = price, now
        if "exit" in p:
            events.append(("exit", p, before))
            del st["ochiq"][sym]
        else:
            p["chk"] = max(p["t"], now - now % 3600)       # joriy soat keyingi safar qayta ko'riladi
            if (p["stop"] - p["told"]) / p["told"] * 100 >= cfg.TREND_STOP_STEP_PCT:
                events.append(("stop", p, p["told"]))
    last = str(d1.index[-1].date())
    if st["kun"].get(sym) != last:
        if sym not in st["ochiq"]:
            s = entry_signal(d1, price)
            if s:
                s.update(t=now, chk=now, told=s["stop"])
                events.append(("buy", s, None))
            else:
                st["kun"][sym] = last
        else:
            st["kun"][sym] = last
    return events


def run(state: dict) -> int:
    """main.py chaqiradi. Xabar yetib bormasa holat o'zgarmaydi — keyingi tekshiruvda qayta uriniladi."""
    st = state.setdefault(KEY, {})
    st.setdefault("kun", {})
    st.setdefault("ochiq", {})
    sent = 0
    for coin in cfg.TREND_SYMBOLS:
        sym = coin["name"]
        try:
            p = st["ochiq"].get(sym)
            d1, ltf, price = fetch_frames(coin["ticker"], bool(p), p["chk"] if p else 0)
            backup = dict(p) if p else None
            events = step(sym, st, d1, ltf, price, time.time())
            for kind, t, old in events:
                if kind == "exit":
                    if send(text_exit(sym, t)):
                        sent += 1
                    else:
                        st["ochiq"][sym] = backup
                        break
                elif kind == "stop":
                    if send(text_stop(sym, t, old)):
                        t["told"] = t["stop"]
                        sent += 1
                else:
                    photo = None
                    try:
                        photo = render(sym, d1, t)
                    except Exception:
                        print(f"Trend grafigi chizilmadi ({sym}):\n{traceback.format_exc()}")
                    if send(text_buy(sym, t), photo):
                        st["ochiq"][sym] = t
                        st["kun"][sym] = str(d1.index[-1].date())
                        sent += 1
            now_open = st["ochiq"].get(sym)
            print(f"· Trend {sym}: " + (f"ochiq, stop {fmt(now_open['stop'])} (narx {price})" if now_open
                                        else f"signal yo'q (narx {price})"))
        except Exception:
            print(f"❌ Trend {sym}: xato\n{traceback.format_exc()}")
    return sent
