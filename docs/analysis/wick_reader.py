"""Chart reader (wick clusters, break, retest) replayed on 15m MCX. Rules fixed before the run:
touch = wick >= 0.2 ATR; level = >=3 touches within 0.25 ATR in the last 60 bars; break = first close beyond the level by
0.1 ATR with body >= 50% of range and break-side wick <= 30%; retest within 24 bars: wick back to within 0.25 ATR of the
broken level, close on the break side, rejection wick >= 25% of range -> entry at the close, stop beyond the wick (0.1 ATR),
target = next level if >= 2R away (skip if closer), else 2R. Exit on 5m bars (stop first), flat 23:25. 2 lots x Rs10/pt,
cost 8 pts/lot. Filter for engine trades: block when an opposing level sits within 1 ATR ahead of the entry."""
import sys, json; sys.path.insert(0, "/home/nnavaneeth_j/mcxagent-research")
from research import cmv_backtest as bt
from cmv.bars import resample
from rulebooks import signals as S
SP = "/tmp/claude-1000/-home-nnavaneeth-j-mcxagent/bafcbece-3ac8-4d04-9bae-eeacc0e080d2/scratchpad/"
rows = bt.load5("/home/nnavaneeth_j/hist/CRUDEOILM26DECFUT.parquet")
m = [b for b in resample(rows, 15) if str(b.start.date()) >= "2026-11-12"]
A = S.atr_series(m)
m5 = [b for b in resample(rows, 5) if str(b.start.date()) >= "2026-11-17"]
n = lambda t: t.replace(tzinfo=None)
DAYS = ("2026-11-17", "2026-11-18", "2026-11-19", "2026-11-20")

def levels(i):
    a = A[i - 1]; pts = []
    for j in range(max(0, i - 60), i):
        b = m[j]; rg = b.h - b.l
        if b.h - max(b.o, b.c) >= 0.2 * a: pts.append(("R", b.h))
        if min(b.o, b.c) - b.l >= 0.2 * a: pts.append(("S", b.l))
    out = []
    for kind in "RS":
        ps = sorted(p for k, p in pts if k == kind); grp = []
        for p in ps + [None]:
            if p is not None and (not grp or p - grp[0] <= 0.25 * a): grp.append(p); continue
            if len(grp) >= 3: out.append((kind, max(grp) if kind == "R" else min(grp), len(grp)))
            grp = [p] if p is not None else []
    return out

def lv_at(t):  # levels known before time t
    i = max(k for k, b in enumerate(m) if n(b.end) <= t); return i, levels(i + 1), A[i]

broken, trades, pos = [], [], None
for i in range(61, len(m)):
    b = m[i]; d = str(b.start.date()); a = A[i - 1]; rg = max(b.h - b.l, 1e-9)
    if d not in DAYS: continue
    lv = levels(i)
    for kind, p, cnt in lv:  # breaks
        if kind == "R" and b.c > p + 0.1 * a and m[i-1].c <= p and b.c - b.o >= 0.5 * rg and b.h - b.c <= 0.3 * rg:
            broken.append([+1, p, i, cnt])
        if kind == "S" and b.c < p - 0.1 * a and m[i-1].c >= p and b.o - b.c >= 0.5 * rg and b.c - b.l <= 0.3 * rg:
            broken.append([-1, p, i, cnt])
    if pos and n(b.end) <= pos["exit_t"]: continue
    for br in list(broken):
        dr, p, j, cnt = br
        if i <= j: continue
        if i - j > 24 or dr * (b.c - p) < -0.1 * a: broken.remove(br); continue
        near = (b.l <= p + 0.25 * a) if dr > 0 else (b.h >= p - 0.25 * a)
        wick = (min(b.o, b.c) - b.l) if dr > 0 else (b.h - max(b.o, b.c))
        if not (near and dr * (b.c - p) > 0 and wick >= 0.25 * rg) or b.start.hour >= 23: continue
        e = b.c; st = (b.l - 0.1 * a) if dr > 0 else (b.h + 0.1 * a); R = abs(e - st)
        opp = [q for k, q, c in lv if (k == "R" and dr > 0 and q > e) or (k == "S" and dr < 0 and q < e)]
        tg = min(opp, key=lambda q: abs(q - e)) if opp else e + dr * 2 * R
        if abs(tg - e) < 2 * R: tg = None
        broken.remove(br)
        if tg is None: trades.append(dict(t=n(b.end), side="LONG" if dr > 0 else "SHORT", e=e, note=f"skip: next level {opp} < 2R")); break
        x, why, xt = None, "EOD", None
        for r in m5:
            if n(r.start) < n(b.end) or str(r.start.date()) != d: continue
            if ((dr > 0 and r.l <= st) or (dr < 0 and r.h >= st)): x, why, xt = st, "STOP", n(r.end); break
            if (dr > 0 and r.h >= tg) or (dr < 0 and r.l <= tg): x, why, xt = tg, "TARGET", n(r.end); break
            if r.start.hour == 23 and r.start.minute >= 25: x, why, xt = r.c, "EOD", n(r.end); break
        pts = dr * (x - e); pos = dict(exit_t=xt)
        trades.append(dict(t=n(b.end), side="LONG" if dr > 0 else "SHORT", e=e, st=round(st), tg=round(tg), x=round(x), why=why,
                           xt=xt, level=p, touches=cnt, pts=pts, rs=(pts - 8) * 20)); break

print("CHART READER trades (2 lots CRUDEOILM):")
for t in trades:
    if "note" in t: print(f'  {t["t"]:%d %H:%M} {t["side"]:5} @{t["e"]:.0f}  {t["note"]}'); continue
    print(f'  {t["t"]:%d %H:%M} {t["side"]:5} retest of {t["level"]:.0f} ({t["touches"]} wicks) @{t["e"]:.0f} stop {t["st"]} tgt {t["tg"]} -> {t["x"]} {t["why"]} {t["xt"]:%H:%M}  {t["pts"]:+.0f} pts  Rs {t["rs"]:+.0f}')
print("  TOTAL Rs", round(sum(t.get("rs", 0) for t in trades)))

from datetime import datetime
eng = [t for t in json.load(open(SP + "trades.json")) if not t["setup"].startswith("gem") and "2026-11-17" <= t["o"][:10] <= "2026-11-20"]
print("\nENGINE trades through the chart-reader filter (opposing level within 1 ATR ahead = block):")
kept = blk = 0
for t in sorted(eng, key=lambda x: x["o"]):
    i, lv, a = lv_at(datetime.fromisoformat(t["o"])); e = t["entry_price"]; dr = 1 if t["side"] == "LONG" else -1
    opp = [(k, q, c) for k, q, c in lv if (k == "R" and dr > 0 and 0 <= q - e <= a) or (k == "S" and dr < 0 and 0 <= e - q <= a)]
    v = "BLOCK" if opp else "take"
    if opp: blk += t["realized_pnl_inr"]
    else: kept += t["realized_pnl_inr"]
    print(f'  {t["o"][8:16]} {t["setup"].split("|")[0]:4} {t["side"]:5} @{e:.0f} Rs{t["realized_pnl_inr"]:+7.0f}  {v} ' + (f'{opp[0][0]} level {opp[0][1]:.0f} ({opp[0][2]} wicks), ATR {a:.0f}' if opp else ""))
print(f"  engines all Rs {kept+blk:+.0f}   taken Rs {kept:+.0f}   blocked Rs {blk:+.0f}")
