"""Book patterns (Candlestick Trading Bible definitions) found on live MCX candles and drawn on the chart."""
import sys; sys.path.insert(0, "/home/nnavaneeth_j/mcxagent-research")
import matplotlib; matplotlib.use("Agg"); import matplotlib.pyplot as plt
from research import cmv_backtest as bt
from cmv.bars import resample
from rulebooks import signals as S
OUT = "/tmp/claude-1000/-home-nnavaneeth-j-mcxagent/bafcbece-3ac8-4d04-9bae-eeacc0e080d2/scratchpad/live_charts/"
rows = bt.load5("/home/nnavaneeth_j/hist/CRUDEOILM26DECFUT.parquet")
TF = int(sys.argv[1]) if len(sys.argv) > 1 else 15
m = [b for b in resample(rows, TF) if str(b.start.date()) >= "2026-11-12"]
A = S.atr_series(m)
DAYS = ["2026-11-17", "2026-11-18", "2026-11-19", "2026-11-20"]
top = lambda b: max(b.o, b.c); bot = lambda b: min(b.o, b.c); body = lambda b: abs(b.c - b.o); rg = lambda b: b.h - b.l

def patterns(i):
    b, p, pp, a = m[i], m[i-1], m[i-2], A[i-1]; out = []
    if rg(b) < 0.5 * a: return out                     # tiny candles in chop say nothing (p.68-69)
    up, dn = b.h - top(b), bot(b) - b.l
    if dn >= 2 * body(b) and dn >= 0.6 * rg(b) and up <= 0.25 * rg(b): out.append(("PIN", +1))       # hammer / bullish pin p.34, 81
    if up >= 2 * body(b) and up >= 0.6 * rg(b) and dn <= 0.25 * rg(b): out.append(("PIN", -1))       # shooting star p.37, 82
    if b.c > b.o and p.c < p.o and b.c > p.o and b.o <= p.c and body(b) > body(p): out.append(("ENG", +1))   # p.18, 109
    if b.c < b.o and p.c > p.o and b.c < p.c and b.o >= p.c and b.c < p.o and body(b) > body(p): out.append(("ENG", -1))
    if body(b) <= 0.1 * rg(b) and not out: out.append(("DOJI", 0))                                   # p.20
    # morning / evening star p.28-31
    if pp.c < pp.o and body(pp) >= 0.6 * a and body(p) <= 0.3 * body(pp) and b.c > b.o and b.c > (pp.o + pp.c) / 2: out.append(("STAR", +1))
    if pp.c > pp.o and body(pp) >= 0.6 * a and body(p) <= 0.3 * body(pp) and b.c < b.o and b.c < (pp.o + pp.c) / 2: out.append(("STAR", -1))
    # tweezers p.43-44
    if p.c < p.o and b.c > b.o and abs(b.l - p.l) <= 0.1 * a: out.append(("TWZ", +1))
    if p.c > p.o and b.c < b.o and abs(b.h - p.h) <= 0.1 * a: out.append(("TWZ", -1))
    # inside-bar false breakout p.148-153: p inside pp (mother); b pokes beyond p and closes back inside the mother
    if p.h <= pp.h and p.l >= pp.l:
        if b.l < p.l and pp.l <= b.c <= pp.h and b.c > p.l: out.append(("IBFB", +1))
        if b.h > p.h and pp.l <= b.c <= pp.h and b.c < p.h: out.append(("IBFB", -1))
    return out

def inside(i): return m[i].h <= m[i-1].h and m[i].l >= m[i-1].l and rg(m[i-1]) >= 0.5 * A[i-2]

res = []
for d in DAYS:
    idx = [i for i, b in enumerate(m) if str(b.start.date()) == d]
    for i in idx:
        for name, dr in patterns(i): res.append((i, name, dr))
        if inside(i): res.append((i, "IB", 0))        # inside bar p.137: wait for the mother bar break
H = 60 // TF * 2                                     # look 2 hours ahead
print(f"TF {TF}m  pattern -> next {H} candles (max with / against the signal, close after), ATR")
for i, name, dr in res:
    b = m[i]; nx = m[i+1:i+1+H]; nx = [x for x in nx if x.start.date() == b.start.date()] or [b]
    s = dr if dr else 0
    fav = (max(x.h for x in nx) - b.c) if s > 0 else (b.c - min(x.l for x in nx)) if s < 0 else 0
    adv = (b.c - min(x.l for x in nx)) if s > 0 else (max(x.h for x in nx) - b.c) if s < 0 else 0
    sym = {1: "BUY ", -1: "SELL", 0: "wait"}[dr]
    print(f"  {b.start:%d %H:%M} {name:4} {sym} O{b.o:.0f} H{b.h:.0f} L{b.l:.0f} C{b.c:.0f}  " +
          (f"with +{fav:3.0f} against -{adv:3.0f} close {s*(nx[-1].c-b.c):+4.0f}" if s else f"next {H}: H{max(x.h for x in nx):.0f} L{min(x.l for x in nx):.0f} C{nx[-1].c:.0f}") + f"  atr {A[i-1]:.0f}")

col = {"PIN": "purple", "ENG": "blue", "DOJI": "gray", "STAR": "darkorange", "TWZ": "brown", "IBFB": "red", "IB": "black"}
for d in DAYS:
    idx = [i for i, b in enumerate(m) if str(b.start.date()) == d]; i0 = idx[0]
    fig, ax = plt.subplots(figsize=(22, 9))
    for k, i in enumerate(idx):
        b = m[i]; c = "#1a9850" if b.c >= b.o else "#d73027"
        ax.vlines(k, b.l, b.h, color="black", lw=1)
        ax.add_patch(plt.Rectangle((k-.35, bot(b)), .7, max(body(b), .8), color=c, ec="black", lw=.5))
    for i, name, dr in res:
        if i not in idx: continue
        k = i - i0; b = m[i]
        y = b.l - 6 if dr >= 0 else b.h + 6
        ax.annotate(name + ("" if dr == 0 else (" ▲" if dr > 0 else " ▼")), (k, b.l if dr >= 0 else b.h), (k, y - (14 if dr >= 0 else -10)),
                    color=col[name], fontsize=9, ha="center", fontweight="bold", arrowprops=dict(arrowstyle="-", color=col[name]))
    step = 2 if TF == 15 else 1
    ax.set_xticks(range(0, len(idx), step)); ax.set_xticklabels([m[i].start.strftime("%H:%M") for i in idx[::step]], rotation=90, fontsize=8)
    ax.yaxis.set_major_locator(plt.MultipleLocator(20)); ax.grid(axis="y", alpha=.3)
    lo = min(m[i].l for i in idx); hi = max(m[i].h for i in idx); ax.set_ylim(lo - 40, hi + 30)
    ax.set_title(f"MCX CRUDEOILM {d} {TF}m  book patterns: PIN pin bar, ENG engulfing, IB inside bar, IBFB inside-bar false breakout, STAR, TWZ tweezers, DOJI", fontsize=11)
    fig.tight_layout(); fig.savefig(OUT + f"pat{TF}_{d}.png", dpi=75); plt.close(fig)

# ---- location map: is the signal's wick ON a level known before it? (book: 2 touches make a level, p.103; prior day p.72)
def known_levels(i):
    a = A[i-1]; pts = []
    for j in range(max(0, i - 60), i):
        b = m[j]
        if b.h - top(b) >= 0.2 * a: pts.append(("R", b.h))
        if bot(b) - b.l >= 0.2 * a: pts.append(("S", b.l))
    lv = []
    for kind in "RS":
        ps = sorted(p for k, p in pts if k == kind)
        for p in ps:
            c = [q for q in ps if abs(q - p) <= 0.25 * a]
            if len(c) >= 2: lv.append((kind, p))
    d = m[i].start.date(); prev = [b for b in m[:i] if b.start.date() < d]
    pdate = prev[-1].start.date(); pd = [b for b in prev if b.start.date() == pdate]
    for v in (max(b.h for b in pd), min(b.l for b in pd), pd[-1].c): lv += [("R", v), ("S", v)]
    return lv
stats = {}
print("\nDirectional patterns ON a level (wick within 0.3 ATR of a known level, close back on the signal side):")
for i, name, dr in res:
    if not dr: continue
    b = m[i]; a = A[i-1]; lv = known_levels(i)
    ext = b.l if dr > 0 else b.h
    hit = [p for k, p in lv if (k == "S" if dr > 0 else k == "R") and abs(ext - p) <= 0.3 * a and dr * (b.c - p) > 0]
    nx = [x for x in m[i+1:i+1+H] if x.start.date() == b.start.date()] or [b]
    res2 = dr * (nx[-1].c - b.c)
    key = ("AT LEVEL" if hit else "no level")
    s = stats.setdefault(key, [0, 0, 0.0]); s[0] += 1; s[1] += res2 > 0; s[2] += res2
    if hit: print(f"  {b.start:%d %H:%M} {name:4} {'BUY ' if dr>0 else 'SELL'} wick {ext:.0f} on level {min(hit, key=lambda p: abs(p-ext)):.0f}  -> 2h later {res2:+4.0f}")
for k, (c, w, t) in stats.items(): print(f"{k:9}: {c:3} signals, {w} went the right way after 2h ({100*w/c:.0f}%), total {t:+.0f} pts")
