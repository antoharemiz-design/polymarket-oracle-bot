"""H14 estimate (3 Dec): rewards and trading of a weather LP that quotes a side only when the queue ahead at the touch
is short, against one that always quotes (phase 8), from the lp_scan book snapshots and the weather tape, 19-23 Nov.

    python research/tools/wx_h14_estimate.py WXDATA_DIR SCAN_DIR [--qmax 20]

Every snapshot (10 minutes) and weather market with the mid in [0.10, 0.90]:
  always   both sides at the touch, size max(min size, 20), behind the displayed size D of its level
  short-q  a side only when its D <= --qmax (one side scores a third, polybot.lp.m1_fraction)
  front    both sides, first in the queue (D = 0): what paper assumed until now
Reward: rate * M1 share for the 10 minutes. Fills: every taker trade of the next 10 minutes on a quoted side fills
min(z - D, size) when z > D. Markout of the fills in cents (maker's side) at 5 and 30 minutes; trading $ = contracts *
markout. Net per $100 of quotes a day = (reward + trading) / quote capital, with the 30-minute markout (inventory held
for half an hour, phase 8 held up to 2 h) and with the 5-minute markout (a fast exit at the mid). The books are up to
10 minutes old and queue changes inside the 10 minutes are not seen: an estimate, not a backtest.
"""
import bisect
import glob
import gzip
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
import wx_adverse as A  # noqa: E402
from polybot.lp import m1_fraction  # noqa: E402


def main():
    wx, scan = sys.argv[1], sys.argv[2]
    qmax = float(sys.argv[sys.argv.index("--qmax") + 1]) if "--qmax" in sys.argv else 20.0
    tape = {}
    for f in glob.glob(os.path.join(wx, "*.json")):
        x = A.load(f)
        if x is None:
            continue
        d, res, pt, pp = x
        fl = A.maker_fills(d)
        tape[d["meta"]["conditionId"]] = ([t[0] for t in fl], fl, pt, pp)
    pol = {k: {"rw": 0.0, "cap": 0.0, "c": 0.0, "m5": 0.0, "m30": 0.0, "w5": 0.0, "w30": 0.0}
           for k in ("always", "short-q", "front")}
    snaps = sorted(glob.glob(os.path.join(scan, "snap_*.json.gz")))
    seen = set()
    for f in snaps:
        s = json.load(gzip.open(f))
        t0 = s["ts"]
        for cond, (rate, v, mn) in s["rw"].items():
            if cond not in tape or rate <= 0:
                continue
            bk = s["books"].get(cond)
            if not bk or not bk[1] or not bk[2]:
                continue
            bids = sorted(bk[1], key=lambda l: -l[0])
            asks = sorted(bk[2], key=lambda l: l[0])
            bb, ba = bids[0][0], asks[0][0]
            mid = (bb + ba) / 2
            if not 0.10 <= mid <= 0.90:
                continue
            seen.add(cond)
            size = max(float(mn or 0), 20.0)
            Db, Da = float(bids[0][1]), float(asks[0][1])
            ts_list, fl, pt, pp = tape[cond]
            i, j = bisect.bisect_left(ts_list, t0), bisect.bisect_left(ts_list, t0 + 600)
            for name in pol:
                if name == "short-q":
                    qb, qa = (bb if Db <= qmax else None), (ba if Da <= qmax else None)
                else:
                    qb, qa = bb, ba
                if qb is None and qa is None:
                    continue
                front = name == "front"
                p = pol[name]
                p["rw"] += rate * m1_fraction(bids, asks, qb, qa, size, float(v), float(mn or 0)) * 600 / 86400
                p["cap"] += size * ((qb or 0) + (1 - qa if qa is not None else 0)) * 600 / 86400
                for ts, sg, y, z in fl[i:j]:
                    if sg > 0 and qb is None or sg < 0 and qa is None:
                        continue
                    D = 0.0 if front else (Db if sg > 0 else Da)
                    q = min(z, size) if front else (min(z - D, size) if z > D else 0.0)
                    if q <= 0 or abs(y - mid) > float(v) / 100:
                        continue
                    p["c"] += q
                    for k, dt in (("m5", 300), ("m30", 1800)):
                        if pt[-1] >= ts + dt:
                            p[k] += q * sg * (A.mid_at(ts, pt, pp, ts + dt) - y)
                            p["w" + k[1:]] += q
    print(f"{len(snaps)} snapshots, {len(seen)} weather markets; short queue: D <= {qmax:g} contracts")
    print(f"{'policy':>8s} {'quote-days $':>12s} {'reward $/100':>12s} {'contracts/100':>13s} {'m5 c':>6s} {'m30 c':>6s} "
          f"{'net(m30)':>9s} {'net(m5)':>8s}")
    for name, p in pol.items():
        if not p["cap"]:
            continue
        m5 = 100 * p["m5"] / p["w5"] if p["w5"] else 0.0
        m30 = 100 * p["m30"] / p["w30"] if p["w30"] else 0.0
        per = 100 / p["cap"]
        rw, c = p["rw"] * per, p["c"] * per
        print(f"{name:>8s} {p['cap']:12.1f} {rw:12.2f} {c:13.0f} {m5:+6.2f} {m30:+6.2f} "
              f"{rw + c * m30 / 100:+9.2f} {rw + c * m5 / 100:+8.2f}")


if __name__ == "__main__":
    main()
