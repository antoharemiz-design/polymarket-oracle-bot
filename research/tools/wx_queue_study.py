"""H14 data study (3 Dec, after the phase 8 live): is the loss of our live fills the loss of the BACK of the queue?

    python research/tools/wx_queue_study.py WXDATA_DIR SCAN_DIR

WXDATA_DIR: research/tools/wx_collect.py files (taker tape, 1-minute mid, outcome) of daily-temperature markets.
SCAN_DIR: research/tools/lp_scan.py book snapshots (every 10 minutes, 19-21 Nov), YES book levels near the mid.

For every taker trade of a weather market inside a snapshot's 10 minutes (price inside the reward zone, mid in
[0.10, 0.90], as wx_adverse2.py): the displayed size D at the touch the trade hits (best ask for a taker buy of YES,
best bid for a taker sell; a NO trade is the opposite YES trade) in the snapshot just before it. A new 20-contract
quote joins that level behind D. The trade fills it only if its size z > D (the queue ahead is gone): those are the
fills of a quote at the back of the queue. Markout in cents per contract on the maker's side, weighted by the part of
the 20 contracts filled: back of the queue min(z - D, 20); front of the queue (the first 20 at the level) min(z, 20).
"""
import bisect
import glob
import gzip
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import wx_adverse as A  # noqa: E402

N, ZONE = 20.0, 0.045
HS = (("m1", 60), ("m5", 300), ("m30", 1800), ("m60", 3600))


def snapshots(scan):
    out = []
    for f in sorted(glob.glob(os.path.join(scan, "snap_*.json.gz"))):
        d = json.load(gzip.open(f))
        out.append((d["ts"], d["books"]))
    return out


def pct(xs, q):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(q * len(xs)))] if xs else float("nan")


def main():
    wx, scan = sys.argv[1], sys.argv[2]
    snaps = snapshots(scan)
    sts = [s[0] for s in snaps]
    t_lo, t_hi = sts[0], sts[-1] + 600
    print(f"{len(snaps)} snapshots {sts[0]:.0f}..{sts[-1]:.0f}")
    groups = {"front (first 20 at the touch)": [], "back (behind the displayed size)": []}
    depth, n_mk = [], 0
    for f in glob.glob(os.path.join(wx, "*.json")):
        x = A.load(f)
        if x is None:
            continue
        d, res, pt, pp = x
        cond = d["meta"]["conditionId"]
        used = False
        for ts, sg, y, z in A.maker_fills(d):
            if not t_lo <= ts < t_hi:
                continue
            i = bisect.bisect_right(sts, ts) - 1
            if i < 0 or ts - sts[i] > 600:
                continue
            bk = snaps[i][1].get(cond)
            if not bk:
                continue
            _, bids, asks = bk
            side = asks if sg < 0 else bids        # maker short YES (taker bought YES): the ask side
            if not side:
                continue
            best = min(side, key=lambda l: l[0]) if sg < 0 else max(side, key=lambda l: l[0])
            D = float(best[1])
            m0 = A.mid_at(ts, pt, pp, ts - 60)
            if m0 is None or not 0.10 <= m0 <= 0.90 or abs(y - m0) > ZONE:
                continue
            used = True
            depth.append(D)
            mk = {"res": sg * (res - y)}
            for k, dt in HS:
                if pt[-1] >= ts + dt:
                    mk[k] = sg * (A.mid_at(ts, pt, pp, ts + dt) - y)
            groups["front (first 20 at the touch)"].append((min(z, N), z, D, mk))
            if z > D:
                groups["back (behind the displayed size)"].append((min(z - D, N), z, D, mk))
        n_mk += used
    print(f"{n_mk} weather markets with trades in the snapshot period; {len(depth)} trades")
    print(f"displayed size at the touch the trade hit (contracts): p25 {pct(depth, .25):.0f}, median "
          f"{pct(depth, .5):.0f}, p75 {pct(depth, .75):.0f}, p90 {pct(depth, .9):.0f}")
    print(f"\n{'group':>34s} {'fills':>7s} {'weight':>8s} " + " ".join(f"{k + ' c':>7s}" for k, _ in HS) + f" {'res c':>7s}")
    for name, rs in groups.items():
        out = []
        for k in [h for h, _ in HS] + ["res"]:
            w = sum(r[0] for r in rs if k in r[3])
            out.append(100 * sum(r[0] * r[3][k] for r in rs if k in r[3]) / w if w else float("nan"))
        print(f"{name:>34s} {len(rs):7d} {sum(r[0] for r in rs):8.0f} " + " ".join(f"{v:+7.2f}" for v in out))
    # fills per day of a 20-contract quote: how often the back of the queue is reached at all
    print("\nback-of-queue fills by queue ahead D (contracts):")
    rs = groups["back (behind the displayed size)"]
    for a, b in ((0, 20), (20, 100), (100, 500), (500, 1e9)):
        sel = [r for r in rs if a <= r[2] < b]
        allsel = [r for r in groups["front (first 20 at the touch)"] if a <= r[2] < b]
        if not allsel:
            continue
        w = sum(r[0] for r in sel if "m30" in r[3])
        m30 = 100 * sum(r[0] * r[3]["m30"] for r in sel if "m30" in r[3]) / w if w else float("nan")
        wf = sum(r[0] for r in allsel if "m30" in r[3])
        f30 = 100 * sum(r[0] * r[3]["m30"] for r in allsel if "m30" in r[3]) / wf if wf else float("nan")
        print(f"   D {a:g}..{b:g}: trades {len(allsel)}, reach the back {len(sel)} ({len(sel) / len(allsel):.0%}); "
              f"m30 back {m30:+.2f} c, front {f30:+.2f} c")


if __name__ == "__main__":
    main()
