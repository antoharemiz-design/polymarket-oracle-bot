"""H13 (3 Dec): out-of-sample reward of the best markets by category. A bot that picks markets by their past M1 gets
the next period's M1 of those markets, not the past one.

    python research/tools/cat_m1_oos.py SCAN_DIR [--budget 150] [--every 2] [--dump-top 25 OUT.json]

SCAN_DIR: research/tools/lp_scan.py book snapshots (19-23 Nov). Our quote: both sides at the touch, size
max(min size, 20), M1 by polybot.lp.m1_fraction (as research/tools/cat_m1_study.py). Snapshots are split in two
halves by time. Persistent markets: in at least 80% of the snapshots of each half with the mid in [0.10, 0.90].
Per category: median M1 per $100 in the second half; the best markets by first-half M1 per dollar that fit --budget
(one quote per market) and what they pay in the first half and in the second half.
--dump-top N OUT.json: write the N best markets by first-half M1 per dollar of every category (for the queue study
of the same markets: research/tools/cat_queue_collect.py --conds).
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
    budget, every = arg("--budget", 150.0), arg("--every", 2)
    meta = json.load(gzip.open(sorted(glob.glob(os.path.join(scan, "meta_*.json.gz")))[-1]))
    files = sorted(glob.glob(os.path.join(scan, "snap_*.json.gz")))[::every]
    h = len(files) // 2
    acc = [{}, {}]
    for k, f in enumerate(files):
        d = json.load(gzip.open(f))
        for cond, (rate, v, mn) in d["rw"].items():
            bk = d["books"].get(cond)
            if not bk or not bk[1] or not bk[2] or rate <= 0:
                continue
            bids = sorted(bk[1], key=lambda l: -l[0])
            asks = sorted(bk[2], key=lambda l: l[0])
            bb, ba = bids[0][0], asks[0][0]
            if not 0.10 <= (bb + ba) / 2 <= 0.90:
                continue
            size = max(float(mn or 0), 20.0)
            m1 = rate * m1_fraction(bids, asks, bb, ba, size, float(v), float(mn or 0))
            a = acc[0 if k < h else 1].setdefault(cond, [0.0, 0.0, 0])
            a[0] += m1
            a[1] += size * (bb + 1 - ba)
            a[2] += 1
    n0, n1 = h, len(files) - h
    cats = {}
    for cond, a0 in acc[0].items():
        a1 = acc[1].get(cond)
        m = meta.get(cond)
        if not a1 or not m or a0[2] < .8 * n0 or a1[2] < .8 * n1:
            continue
        cat = category(f"{m.get('question')} {m.get('event_title')}")
        cats.setdefault(cat, []).append((cond, a0[0] / a0[2], a0[1] / a0[2], a1[0] / a1[2], a1[1] / a1[2]))
    print(f"{len(files)} snapshots, halves {n0}/{n1}; persistent markets (>= 80% of the snapshots of each half); "
          f"budget ${budget:.0f}")
    print(f"{'category':>9s} {'markets':>7s} {'median 2nd $/100':>16s} {'best: 1st $/100':>15s} {'2nd $/100':>9s} "
          f"{'2nd $/day':>9s} {'picked':>6s}")
    dump = {}
    for cat, xs in sorted(cats.items(), key=lambda kv: -len(kv[1])):
        med = statistics.median(100 * x[3] / x[4] for x in xs if x[4])
        best = sorted(xs, key=lambda x: -x[1] / x[2] if x[2] else 0)
        dump[cat] = [x[0] for x in best]
        sp = g0 = g1 = sp1 = 0.0
        k = 0
        for _, m0, c0, m1, c1 in best:
            if sp + c0 > budget:
                continue
            sp, g0, g1, sp1, k = sp + c0, g0 + m0, g1 + m1, sp1 + c1, k + 1
        print(f"{cat:>9s} {len(xs):7d} {med:16.2f} {100 * g0 / sp if sp else 0:15.2f} "
              f"{100 * g1 / sp1 if sp1 else 0:9.2f} {g1:9.2f} {k:6d}")
    if "--dump-top" in sys.argv:
        i = sys.argv.index("--dump-top")
        n, out = int(sys.argv[i + 1]), sys.argv[i + 2]
        json.dump({c: v[:n] for c, v in dump.items()}, open(out, "w"))
        print(f"top {n} per category -> {out}")


if __name__ == "__main__":
    main()
