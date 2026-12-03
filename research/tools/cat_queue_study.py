"""H13 (3 Dec): front and back of the queue markout of a rewarded passive quote, by category, 19-23 Nov.

    python research/tools/cat_queue_study.py SCAN_DIR CATQ_DIR [WXDATA_DIR]

CATQ_DIR: research/tools/cat_queue_collect.py files (taker tape and 1-minute mid of a sample of rewarded markets of
every category over the snapshot period); WXDATA_DIR: research/tools/wx_collect.py files (weather, same method).
SCAN_DIR: research/tools/lp_scan.py book snapshots every 10 minutes.

Same method as research/tools/wx_queue_study.py: every taker trade inside the market's reward zone (|price - mid| <=
max spread v of the market, mid in [0.10, 0.90]) within 10 minutes after a snapshot; D = displayed size at the touch
it hits in that snapshot. A 20-contract quote at the front of the touch gets min(z, 20) of the trade; one behind D
gets min(z - D, 20) when z > D. Markout in cents per contract, maker's side: the mid h minutes later minus the price
(bought) or the price minus the mid (sold). Contracts per day: what one 20-contract quote per side at the touch gets
per market-day (front / back), a measure of how much flow the rewards come with.
"""
import bisect
import glob
import gzip
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from cat_collect import category  # noqa: E402

N = 20.0
HS = (("m1", 60), ("m5", 300), ("m30", 1800), ("m60", 3600))


def fills(d):
    for t in d["trades"]:
        oi, side, px, z = int(t["outcome_index"]), t["side"], float(t["price"]), float(t["size"])
        buy_yes = (side == "BUY") if oi == 0 else (side != "BUY")
        yield int(t["timestamp"]), (-1 if buy_yes else 1), (px if oi == 0 else 1 - px), z


def main():
    scan, catq = sys.argv[1], sys.argv[2]
    wx = sys.argv[3] if len(sys.argv) > 3 else None
    snaps = []
    for f in sorted(glob.glob(os.path.join(scan, "snap_*.json.gz"))):
        d = json.load(gzip.open(f))
        snaps.append((d["ts"], d["books"], d["rw"]))
    sts = [s[0] for s in snaps]
    t_lo, t_hi = sts[0], sts[-1] + 600
    days = (t_hi - t_lo) / 86400
    files = [(f, None) for f in glob.glob(os.path.join(catq, "*.json"))]
    if wx:
        files += [(f, "weather") for f in glob.glob(os.path.join(wx, "*.json"))]
    agg = {}
    for f, cat0 in files:
        d = json.load(open(f))
        cond = d["meta"]["conditionId"]
        if not d["prices"] or not d["trades"] or cond not in snaps[0][2]:
            continue
        if cat0 is None and not d["meta"].get("tape_complete", True):
            continue
        cat = cat0 or d["meta"].get("category") or category(d["meta"].get("question"))
        pts = sorted((int(x["t"]), float(x["p"])) for x in d["prices"])
        pt, pp = [t for t, _ in pts], [p for _, p in pts]
        mid_at = lambda t: pp[bisect.bisect_right(pt, t) - 1] if bisect.bisect_right(pt, t) else None
        a = agg.setdefault(cat, {"mk": set(), "front": [], "back": [], "trades": 0})
        for ts, sg, y, z in fills(d):
            if not t_lo <= ts < t_hi:
                continue
            i = bisect.bisect_right(sts, ts) - 1
            if i < 0 or ts - sts[i] > 600:
                continue
            bk, rw = snaps[i][1].get(cond), snaps[i][2].get(cond)
            if not bk or not rw:
                continue
            side = bk[2] if sg < 0 else bk[1]
            if not side:
                continue
            best = min(side, key=lambda l: l[0]) if sg < 0 else max(side, key=lambda l: l[0])
            D, v = float(best[1]), float(rw[1]) / 100
            m0 = mid_at(ts - 60)
            if m0 is None or not 0.10 <= m0 <= 0.90 or abs(y - m0) > v:
                continue
            mk = {}
            for k, dt in HS:
                if pt[-1] >= ts + dt:
                    mk[k] = sg * (mid_at(ts + dt) - y)
            a["mk"].add(cond)
            a["trades"] += 1
            a["front"].append((min(z, N), mk))
            if z > D:
                a["back"].append((min(z - D, N), mk))
    print(f"snapshot period {days:.1f} days")
    print(f"{'category':>9s} {'mkts':>5s} {'trades':>7s} | {'front: c/day':>12s} " + " ".join(f"{k:>6s}" for k, _ in HS)
          + f" | {'back: c/day':>11s} " + " ".join(f"{k:>6s}" for k, _ in HS))
    for cat, a in sorted(agg.items(), key=lambda kv: -len(kv[1]["mk"])):
        nm = len(a["mk"])
        if not nm:
            continue
        row = f"{cat:>9s} {nm:5d} {a['trades']:7d} |"
        for g in ("front", "back"):
            rs = a[g]
            per_day = sum(w for w, _ in rs) / nm / days
            vals = []
            for k, _ in HS:
                w = sum(r[0] for r in rs if k in r[1])
                vals.append(100 * sum(r[0] * r[1][k] for r in rs if k in r[1]) / w if w else float("nan"))
            row += f" {per_day:12.0f} " + " ".join(f"{x:+6.2f}" for x in vals) + " |"
        print(row)


if __name__ == "__main__":
    main()
