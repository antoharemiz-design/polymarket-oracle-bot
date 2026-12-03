"""Selection trap (3 Dec): fills and markout of an always-quote weather LP at the back of the queue, by the market's
M1 per $100 at the snapshot (what the bot ranks by). Does picking the best-paying (least competed) weather markets
pick the toxic flow?

    python research/tools/wx_selection_study.py WXDATA_DIR SCAN_DIR

Same fill model as research/tools/wx_h14_estimate.py ("always"): both sides at the touch, size max(min size, 20),
behind the displayed size D; every taker trade of the next 10 minutes with z > D fills min(z - D, size).
"""
import bisect, glob, gzip, json, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
import wx_adverse as A
from polybot.lp import m1_fraction
wx, scan = sys.argv[1], sys.argv[2]
tape = {}
for f in glob.glob(wx + "/*.json"):
    x = A.load(f)
    if x is None: continue
    d, res, pt, pp = x; fl = A.maker_fills(d)
    tape[d["meta"]["conditionId"]] = ([t[0] for t in fl], fl, pt, pp, d["meta"].get("createdAt") or d["meta"].get("startDate"))
rows = []
for f in sorted(glob.glob(scan + "/snap_*.json.gz")):
    s = json.load(gzip.open(f)); t0 = s["ts"]
    for cond, (rate, v, mn) in s["rw"].items():
        if cond not in tape or rate <= 0: continue
        bk = s["books"].get(cond)
        if not bk or not bk[1] or not bk[2]: continue
        bids = sorted(bk[1], key=lambda l: -l[0]); asks = sorted(bk[2], key=lambda l: l[0])
        bb, ba = bids[0][0], asks[0][0]; mid = (bb + ba) / 2
        if not 0.10 <= mid <= 0.90: continue
        size = max(float(mn or 0), 20.0); cap = size * (bb + 1 - ba)
        m1 = rate * m1_fraction(bids, asks, bb, ba, size, float(v), float(mn or 0))
        ts_list, fl, pt, pp, created = tape[cond]
        i, j = bisect.bisect_left(ts_list, t0), bisect.bisect_left(ts_list, t0 + 600)
        c = m30 = w30 = 0.0
        for ts, sg, y, z in fl[i:j]:
            D = float(bids[0][1]) if sg > 0 else float(asks[0][1])
            q = min(z - D, size) if z > D else 0.0
            if q <= 0 or abs(y - mid) > float(v) / 100: continue
            c += q
            if pt[-1] >= ts + 1800:
                m30 += q * sg * (A.mid_at(ts, pt, pp, ts + 1800) - y); w30 += q
        rows.append((100 * m1 / cap, m1, cap, c, m30, w30))
rows.sort()
n = len(rows)
print(f"{n} market-snapshots; terciles / top decile by M1 per $100 at the snapshot (what the bot ranks by)")
for name, sel in (("low third", rows[:n//3]), ("middle", rows[n//3:2*n//3]), ("top third", rows[2*n//3:]), ("top 10%", rows[int(.9*n):]), ("top 3%", rows[int(.97*n):])):
    cap = sum(r[2] for r in sel) * 600 / 86400
    rw = sum(r[1] for r in sel) * 600 / 86400
    c = sum(r[3] for r in sel); m30 = sum(r[4] for r in sel); w30 = sum(r[5] for r in sel)
    mk = 100 * m30 / w30 if w30 else float('nan')
    print(f"{name:>10s}: M1 ${100*rw/cap:6.2f} per $100, fills {100*c/cap:6.0f} contracts per $100, m30 {mk:+.2f} c, net ${100*(rw + c*mk/100)/cap:+7.2f}")
