"""H14 data study (3 Dec, after the phase 8 live): do the toxic fills of daily-temperature markets come in bursts that a
quote could step away from in time?

    python research/tools/wx_cluster_study.py DATA_DIR [--large 50] [--lat 5]

DATA_DIR: files of research/tools/wx_collect.py. The fills an LP like ours would get are those of wx_adverse2.py
(price inside the reward zone, mid in [0.10, 0.90]), each weighted by min(size, 20). For every fill: was there a large
taker trade (size >= --large contracts) in the same EVENT (any bucket) or in the same MARKET between T minutes and
--lat seconds before it? A quote cancelled when such a trade prints (the bot sees trades on the market channel within
about a second; --lat adds margin) would have missed the fills inside the window and kept the rest.

Reported per window T: share of fill weight inside the window, markout inside / outside (cents per contract, maker's
side, 5 / 30 / 60 minutes and to resolution), and the share of the event's quoting time the windows cover (what the
pause costs in rewards). Events split by date: first half (train) and second half (test) of the data.
"""
import collections
import glob
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
import wx_adverse as A  # noqa: E402

N, ZONE = 20.0, 0.045
HS = (("m5", 300), ("m30", 1800), ("m60", 3600))


def load_events(data):
    ev = collections.defaultdict(list)
    for f in glob.glob(os.path.join(data, "*.json")):
        x = A.load(f)
        if x is None:
            continue
        d, res, pt, pp = x
        ev[d["meta"].get("event") or f].append((d, res, pt, pp))
    return ev


def study(ev, large, lat, windows):
    rows = []        # (event end, window flags {T: (event, market)}, weight, markouts)
    cover = {T: [0.0, 0.0] for T in windows}   # paused seconds, quoting seconds (event's first..last price point)
    for key, ms in ev.items():
        big = sorted((ts, d["meta"]["conditionId"]) for d, _, _, _ in ms for ts, _, _, z in A.maker_fills(d)
                     if z >= large)
        bts = [b[0] for b in big]
        t0 = min(pt[0] for _, _, pt, _ in ms)
        t1 = max(pt[-1] for _, _, pt, _ in ms)
        for T in windows:
            paused, end = 0.0, t0
            for b in bts:
                a, z = max(b + lat, end), min(b + T * 60, t1)
                if z > a:
                    paused += z - a
                    end = z
            cover[T][0] += paused
            cover[T][1] += max(0, t1 - t0)
        endts = max(pt[-1] for _, _, pt, _ in ms)
        for d, res, pt, pp in ms:
            cond = d["meta"]["conditionId"]
            for ts, sg, y, z in A.maker_fills(d):
                m0 = A.mid_at(ts, pt, pp, ts - 60)
                if m0 is None or not 0.10 <= m0 <= 0.90 or abs(y - m0) > ZONE:
                    continue
                mk = {"res": sg * (res - y)}
                for k, dt in HS:
                    if pt[-1] >= ts + dt:
                        mk[k] = sg * (A.mid_at(ts, pt, pp, ts + dt) - y)
                flags = {}
                for T in windows:
                    lo, hi = ts - T * 60, ts - lat
                    i = __import__("bisect").bisect_left(bts, lo)
                    in_ev = in_mk = False
                    while i < len(big) and big[i][0] <= hi:
                        in_ev = True
                        in_mk = in_mk or big[i][1] == cond
                        i += 1
                    flags[T] = (in_ev, in_mk)
                rows.append((endts, flags, min(z, N), z, mk))
    return rows, cover


def avg(sel, k):
    w = sum(r[2] for r in sel if k in r[4])
    return 100 * sum(r[2] * r[4][k] for r in sel if k in r[4]) / w if w else float("nan")


def report(rows, cover, windows, label):
    tot = sum(r[2] for r in rows)
    big_w = sum(r[2] for r in rows if r[3] >= 50)
    print(f"\n{label}: {len(rows)} fills, weight {tot:.0f}; all fills markout "
          + " ".join(f"{k} {avg(rows, k):+.2f}" for k in ("m5", "m30", "m60", "res")))
    print(f"{'window':>8s} {'scope':>7s} {'share':>6s} {'big share':>9s} {'paused':>7s} | "
          f"{'in m5':>6s} {'in m30':>6s} {'in m60':>6s} {'in res':>6s} | {'out m5':>6s} {'out m30':>7s} {'out m60':>7s} {'out res':>7s}")
    for T in windows:
        for j, scope in ((0, "event"), (1, "market")):
            ins = [r for r in rows if r[1][T][j]]
            outs = [r for r in rows if not r[1][T][j]]
            share = sum(r[2] for r in ins) / tot
            bshare = sum(r[2] for r in ins if r[3] >= 50) / big_w if big_w else float("nan")
            paused = cover[T][0] / cover[T][1] if cover[T][1] and scope == "event" else float("nan")
            print(f"{T:>6d} m {scope:>7s} {share:6.1%} {bshare:9.1%} {paused:7.1%} | "
                  + " ".join(f"{avg(ins, k):+6.2f}" for k in ("m5", "m30", "m60", "res")) + " | "
                  + " ".join(f"{avg(outs, k):+7.2f}" for k in ("m5", "m30", "m60", "res")))


def main():
    data = sys.argv[1]
    arg = lambda k, d: type(d)(sys.argv[sys.argv.index(k) + 1]) if k in sys.argv else d
    large, lat = arg("--large", 50.0), arg("--lat", 5)
    windows = (2, 5, 15, 30, 60)
    ev = load_events(data)
    rows, cover = study(ev, large, lat, windows)
    rows.sort(key=lambda r: r[0])
    cut = rows[len(rows) // 2][0]
    print(f"{len(ev)} events; large trade >= {large:g} contracts; reaction {lat} s; split at "
          f"{__import__('time').strftime('%Y-%m-%d', __import__('time').gmtime(cut))}")
    report(rows, cover, windows, "all")
    report([r for r in rows if r[0] < cut], cover, windows, "first half (by event end)")
    report([r for r in rows if r[0] >= cut], cover, windows, "second half")


if __name__ == "__main__":
    main()
