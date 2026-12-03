"""H13 (3 Dec): the reward a passive quote at the touch would earn, by category, from the lp_scan book snapshots of
19-23 Nov (M1, polybot.lp.m1_fraction: our score against the other orders in the zone, two-sided rule).

    python research/tools/cat_m1_study.py SCAN_DIR [--every 3] [--budget 150]

Our quote: both sides at the touch (best bid and best ask), size max(min_size, 20) contracts; quote capital
size * (bid + 1 - ask) dollars. Per market: mean M1 over the snapshots where its mid is in [0.10, 0.90].
Per category: markets, median and top-quartile M1 per $100 of quotes a day, and what the best markets pay for a
--budget dollars portfolio (best M1 per dollar first, one quote per market), the selection the bot makes.
"""
import glob
import gzip
import json
import os
import statistics
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from cat_collect import category  # noqa: E402
from polybot.lp import m1_fraction  # noqa: E402


def main():
    scan = sys.argv[1]
    arg = lambda k, d: type(d)(sys.argv[sys.argv.index(k) + 1]) if k in sys.argv else d
    every, budget = arg("--every", 3), arg("--budget", 150.0)
    meta = json.load(gzip.open(sorted(glob.glob(os.path.join(scan, "meta_*.json.gz")))[-1]))
    acc = {}
    files = sorted(glob.glob(os.path.join(scan, "snap_*.json.gz")))[::every]
    for f in files:
        d = json.load(gzip.open(f))
        for cond, (rate, v, mn) in d["rw"].items():
            bk = d["books"].get(cond)
            if not bk or not bk[1] or not bk[2] or rate <= 0:
                continue
            bids = sorted(bk[1], key=lambda l: -l[0])
            asks = sorted(bk[2], key=lambda l: l[0])
            bb, ba = bids[0][0], asks[0][0]
            mid = (bb + ba) / 2
            if not 0.10 <= mid <= 0.90:
                continue
            size = max(float(mn or 0), 20.0)
            cap = size * (bb + 1 - ba)
            m1 = rate * m1_fraction(bids, asks, bb, ba, size, float(v), float(mn or 0))
            a = acc.setdefault(cond, [0.0, 0.0, 0])
            a[0] += m1
            a[1] += cap
            a[2] += 1
    cats = {}
    for cond, (m1, cap, n) in acc.items():
        m = meta.get(cond) or {}
        cat = category(f"{m.get('question')} {m.get('event_title')}")
        cats.setdefault(cat, []).append((m1 / n, cap / n))
    print(f"{len(files)} snapshots; quote both sides at the touch, size max(min size, 20)")
    print(f"{'category':>9s} {'markets':>7s} {'median $/100':>12s} {'p75 $/100':>9s} {'best ${:.0f}: M1 $/day'.format(budget):>22s} "
          f"{'$/100':>7s} {'markets':>7s}")
    for cat, xs in sorted(cats.items(), key=lambda kv: -len(kv[1])):
        per = sorted(100 * m1 / cap for m1, cap in xs if cap > 0)
        best = sorted(xs, key=lambda x: -x[0] / x[1] if x[1] else 0)
        spent = got = 0.0
        k = 0
        for m1, cap in best:
            if spent + cap > budget:
                continue
            spent += cap
            got += m1
            k += 1
        print(f"{cat:>9s} {len(xs):7d} {statistics.median(per):12.2f} {per[int(.75 * len(per))]:9.2f} "
              f"{got:22.2f} {100 * got / spent if spent else 0:7.2f} {k:7d}")


if __name__ == "__main__":
    main()
