"""H13 (3 Dec): out-of-sample net of a rewarded passive quote on non-weather markets, rewards and trading together,
under two market-selection rules. Answers: does picking markets by reward per dollar pick toxic flow (as on weather),
and does a rule that charges each market for its flow do better on the next days?

    python research/tools/cat_net_oos.py SCAN_DIR TAPE_DIR [TAPE_DIR ...] [--budget 150] [--toxic 1.0]
                                         [--first-half-only] [--topic-filter] [--min-trades 20] [--min-side 3]
                                         [--min-flow 50]

SCAN_DIR: research/tools/lp_scan.py book snapshots (19-23 Nov, every 10 minutes). TAPE_DIRs:
research/tools/cat_queue_collect.py files (taker tape and 1-minute mid over the same period; the random sample and
the --conds sample of the best-paying markets). Weather, sports and crypto are left out (fast news, short markets).
The period is split in two halves by time. Per market and half:
  M1     reward of both sides at the touch, size max(min size, 20) (polybot.lp.m1_fraction), $ per day
  cap    quote capital size * (bid + 1 - ask), $
  flow   contracts per day a quote at the back of the touch gets (trades bigger than the displayed size D),
         and their trading result in $ per day with the 30-minute markout (research/tools/cat_queue_study.py method)
Persistent markets only (snapshots with the mid in [0.10, 0.90] in at least 80% of each half; with --first-half-only
80% of the first half and any snapshot of the second, so no knowledge of the second half is used). Second-half M1 and
capital are per snapshot in range (the bot quotes a market only while its mid is in range). One market per event.
--topic-filter: news topics (polybot.lp.topic_news: wars, ministers, "out as", ...) are left out, as the bot's
permanent filter does.
--min-hours H (5 Dec): only markets with a trade in the zone in at least H hours a day of the first half (steady flow,
not one burst); --max-range R: only markets whose trades in the zone stayed within R (price units) in the first half.
--min-trades N, --min-side S, --min-flow X (H13 v2, 4 Dec: the liquidity filter of polybot.lp.liquid; phase 14 is
20, 3, 50): only markets whose first half had at least N taker trades a day inside the reward zone, at least S buys and
S sales of YES among them, and at least X back-of-queue contracts per $100 of quotes a day.
Rule "reward": rank by first-half M1 per dollar (what the bot does). Rule "net": rank by first-half M1 per dollar minus
--toxic cents times the first-half back-of-queue contracts per dollar (a flow charge; the markout itself is too noisy
per market to rank by). Both: fill --budget dollars of quotes, report the second half: M1, trading, net per $100.
"""
import bisect
import glob
import gzip
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from cat_collect import category  # noqa: E402
from polybot.lp import m1_fraction, topic_news  # noqa: E402

SKIP = ("weather", "sports", "crypto")


def main():
    scan = sys.argv[1]
    tapes = [a for a in sys.argv[2:] if not a.startswith("--") and os.path.isdir(a)]
    arg = lambda k, d: type(d)(sys.argv[sys.argv.index(k) + 1]) if k in sys.argv else d
    budget, toxic = arg("--budget", 150.0), arg("--toxic", 1.0) / 100
    min_trades, min_flow, min_side = arg("--min-trades", 0.0), arg("--min-flow", 0.0), arg("--min-side", 1)
    min_hours, max_range = arg("--min-hours", 0.0), arg("--max-range", 1.0)
    strict1 = "--first-half-only" in sys.argv   # persistence required in the first half only (no look-ahead)
    topic = "--topic-filter" in sys.argv       # leave out the news topics of polybot.lp.topic_news (classification A)
    md = {}
    for t in tapes:
        for f in glob.glob(os.path.join(t, "*.json")):
            d = json.load(open(f))
            m = d["meta"]
            cat = m.get("category") or category(f"{m.get('question')} {m.get('event_title')}")
            if cat in SKIP or not d["prices"] or not m.get("tape_complete", True):
                continue
            if topic and topic_news(m.get("question") or ""):
                continue
            md[m["conditionId"]] = (cat, m.get("event_title") or m.get("question"), d)
    files = sorted(glob.glob(os.path.join(scan, "snap_*.json.gz")))
    snaps = []
    for f in files:
        s = json.load(gzip.open(f))
        snaps.append((s["ts"], {c: s["books"].get(c) for c in md}, {c: s["rw"].get(c) for c in md}))
    sts = [s[0] for s in snaps]
    t_lo, t_hi = sts[0], sts[-1] + 600
    t_mid = (t_lo + t_hi) / 2
    days = [(t_mid - t_lo) / 86400, (t_hi - t_mid) / 86400]
    nsn = [sum(1 for t in sts if t < t_mid), sum(1 for t in sts if t >= t_mid)]
    acc = {}
    for ts, books, rws in snaps:
        hf = 0 if ts < t_mid else 1
        for c in md:
            bk, rw = books.get(c), rws.get(c)
            if not bk or not rw or not bk[1] or not bk[2] or rw[0] <= 0:
                continue
            bids = sorted(bk[1], key=lambda l: -l[0])
            asks = sorted(bk[2], key=lambda l: l[0])
            bb, ba = bids[0][0], asks[0][0]
            if not 0.10 <= (bb + ba) / 2 <= 0.90:
                continue
            size = max(float(rw[2] or 0), 20.0)
            a = acc.setdefault(c, [[0.0, 0.0, 0, 0.0, 0.0, size, 0, 0, 0, set(), []] for _ in range(2)])[hf]
            a[0] += rw[0] * m1_fraction(bids, asks, bb, ba, size, float(rw[1]), float(rw[2] or 0))
            a[1] += size * (bb + 1 - ba)
            a[2] += 1
    for c, (cat, ev, d) in md.items():
        if c not in acc:
            continue
        pts = sorted((int(x["t"]), float(x["p"])) for x in d["prices"])
        pt, pp = [t for t, _ in pts], [p for _, p in pts]
        mid_at = lambda t: pp[bisect.bisect_right(pt, t) - 1] if bisect.bisect_right(pt, t) else None
        for t in d["trades"]:
            ts = int(t["timestamp"])
            if not t_lo <= ts < t_hi:
                continue
            i = bisect.bisect_right(sts, ts) - 1
            if i < 0 or ts - sts[i] > 600:
                continue
            bk, rw = snaps[i][1].get(c), snaps[i][2].get(c)
            if not bk or not rw:
                continue
            oi, side, px, z = int(t["outcome_index"]), t["side"], float(t["price"]), float(t["size"])
            buy_yes = (side == "BUY") if oi == 0 else (side != "BUY")
            sg, y = (-1 if buy_yes else 1), (px if oi == 0 else 1 - px)
            lv = bk[2] if sg < 0 else bk[1]
            if not lv:
                continue
            D = float((min(lv, key=lambda l: l[0]) if sg < 0 else max(lv, key=lambda l: l[0]))[1])
            m0 = mid_at(ts - 60)
            if m0 is None or not 0.10 <= m0 <= 0.90 or abs(y - m0) > float(rw[1]) / 100:
                continue
            a = acc[c][0 if ts < t_mid else 1]
            a[6] += 1
            a[7 if buy_yes else 8] += 1
            a[9].add(ts // 3600)
            a[10].append(y)
            if z <= D:
                continue
            q = min(z - D, a[5])
            a[3] += q
            if pt[-1] >= ts + 1800:
                a[4] += q * sg * (mid_at(ts + 1800) - y)
    rows = []
    for c, (a0, a1) in acc.items():
        if a0[2] < .8 * nsn[0] or a1[2] < (1 if strict1 else .8 * nsn[1]):
            continue
        cat, ev, _ = md[c]
        cap0, cap1 = a0[1] / a0[2], a1[1] / a1[2]
        if a0[6] / days[0] < min_trades or min(a0[7], a0[8]) < min_side or 100 * a0[3] / days[0] / cap0 < min_flow:
            continue
        if len(a0[9]) / days[0] < min_hours:            # hours a day with a trade in the zone: steady flow, not a burst
            continue
        if a0[10] and max(a0[10]) - min(a0[10]) > max_range:   # the price moved more than this in the first half
            continue
        rows.append(dict(c=c, cat=cat, ev=ev, cap0=cap0, cap1=cap1, trades0=a0[6] / days[0],
                         m1_0=a0[0] / a0[2], m1_1=a1[0] / a1[2],
                         fl0=a0[3] / days[0], fl1=a1[3] / days[1], tr0=a0[4] / days[0], tr1=a1[4] / days[1]))
    print(f"{len(md)} markets with tape, {len(rows)} persistent; halves {days[0]:.1f} + {days[1]:.1f} days; "
          f"budget ${budget:.0f}; flow charge {100 * toxic:g} c per back-of-queue contract")
    tot = {k: sum(r[k] for r in rows) for k in ("cap1", "m1_1", "fl1", "tr1")}
    if not rows:                                         # the filters left nothing
        return
    print(f"all persistent: second half M1 ${100 * tot['m1_1'] / tot['cap1']:.2f} per $100, back-of-queue contracts "
          f"{100 * tot['fl1'] / tot['cap1']:.0f} per $100, trading ${100 * tot['tr1'] / tot['cap1']:+.2f} per $100 "
          f"(markout {100 * tot['tr1'] / tot['fl1'] if tot['fl1'] else 0:+.2f} c)")
    for name, key in (("reward", lambda r: r["m1_0"] / r["cap0"]),
                      ("net", lambda r: (r["m1_0"] - toxic * r["fl0"]) / r["cap0"])):
        sp = 0.0
        ev = set()
        pick = []
        for r in sorted(rows, key=key, reverse=True):
            if r["ev"] in ev or sp + r["cap0"] > budget:
                continue
            ev.add(r["ev"])
            sp += r["cap0"]
            pick.append(r)
        cap = sum(r["cap1"] for r in pick)
        m1, fl, tr = (sum(r[k] for r in pick) for k in ("m1_1", "fl1", "tr1"))
        m1a, tra = sum(r["m1_0"] for r in pick), sum(r["tr0"] for r in pick)
        cats = {}
        for r in pick:
            cats[r["cat"]] = cats.get(r["cat"], 0) + 1
        print(f"rule {name:>6s}: {len(pick)} markets {cats}")
        print(f"   first half:  M1 ${100 * m1a / sp:6.2f} per $100, trading ${100 * tra / sp:+6.2f}")
        print(f"   second half: M1 ${100 * m1 / cap:6.2f} per $100, back-of-queue contracts {100 * fl / cap:5.0f} per $100, "
              f"markout {100 * tr / fl if fl else 0:+.2f} c, trading ${100 * tr / cap:+6.2f}, "
              f"net ${100 * (m1 + tr) / cap:+6.2f} per $100 (${m1 + tr:+.2f} a day)")


if __name__ == "__main__":
    main()
