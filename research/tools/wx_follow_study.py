"""H16 study (3 Dec): can we be the informed flow instead of its counterparty? Follow the taker trades of wallets that
made money as takers on daily-temperature markets, out of sample.

    python research/tools/wx_follow_study.py WXDATA_DIR [--half 1.5] [--min-trades 30] [--min-edge 2] [--min-t 3]
                                                        [--skip-last-h 0] [--tape-price]

WXDATA_DIR: research/tools/wx_collect.py files (taker tape with the taker's wallet, 1-minute mid, outcome).
Events are split by their end date: first half (train), second half (test).
Train: per wallet, the taker's gain to resolution per contract of each trade (payoff - price for a buy of YES, the
opposite for a sell; NO trades as the opposite YES trade). Informed wallets: at least --min-trades trades, mean gain
at least --min-edge cents per contract and t-statistic at least --min-t.
Test: every trade of an informed wallet (one signal per wallet, market and minute) is followed L seconds later by a
taker trade in the same direction at the mid then plus --half cents (half the spread) plus the taker fee
(0.01 * p * (1 - p) per contract, the weather fee schedule). Gain per contract: to resolution, and with an exit 30
minutes later at the mid minus the half spread and fee. --tape-price: instead of the mid and --half, enter at the
price of the first real taker trade in the same direction at or after t + L and exit at the first one in the opposite
direction after 30 minutes (within 10 minutes, else the signal is skipped), the price a taker got.
--skip-last-h: ignore trades less than this many hours before the market's last price (the end of trading).
Control: following every trade of every wallet.
t-statistics clustered by event.
"""
import bisect
import collections
import glob
import math
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import wx_adverse as A  # noqa: E402


def fee(p):
    return 0.01 * p * (1 - p)


def yes_tape(d):
    """Taker trades in YES terms: sorted timestamps, direction (+1 bought YES) and YES price."""
    rows = []
    for t in d["trades"]:
        oi, side, px = int(t["outcome_index"]), t["side"], float(t["price"])
        buy_yes = (side == "BUY") if oi == 0 else (side != "BUY")
        rows.append((int(t["timestamp"]), 1 if buy_yes else -1, px if oi == 0 else 1 - px))
    rows.sort()
    return [r[0] for r in rows], rows


def next_px(yt, t, s, within=600):
    """Price of the first taker trade in direction s at or after t (within `within` seconds): what a taker paid."""
    ts, rows = yt
    for i in range(bisect.bisect_left(ts, t), len(rows)):
        if rows[i][0] > t + within:
            return None
        if rows[i][1] == s:
            return rows[i][2]
    return None


def tstat(by_cluster):
    xs = [sum(v) / len(v) for v in by_cluster.values() if v]
    n = len(xs)
    if n < 3:
        return float("nan"), n
    m = sum(xs) / n
    sd = math.sqrt(sum((x - m) ** 2 for x in xs) / (n - 1))
    return (m / (sd / math.sqrt(n)) if sd else float("nan")), n


def main():
    data = sys.argv[1]
    arg = lambda k, d: type(d)(sys.argv[sys.argv.index(k) + 1]) if k in sys.argv else d
    half, mtr, medge, mt = arg("--half", 1.5) / 100, arg("--min-trades", 30), arg("--min-edge", 2.0) / 100, arg("--min-t", 3.0)
    skip_h = arg("--skip-last-h", 0.0)        # follow only trades at least this many hours before the market's last price
    tape_px = "--tape-price" in sys.argv       # enter / exit at the price of the next real taker trade, not the mid
    mk = []
    for f in glob.glob(os.path.join(data, "*.json")):
        x = A.load(f)
        if x is None:
            continue
        d, res, pt, pp = x
        mk.append((max(pt), d, res, pt, pp))
    mk.sort(key=lambda r: r[0])
    cut = mk[len(mk) // 2][0]
    print(f"{len(mk)} markets; train events end before / test after {__import__('time').strftime('%Y-%m-%d %H:%M', __import__('time').gmtime(cut))} UTC")
    # train: wallet gains
    gains = collections.defaultdict(list)
    for end, d, res, pt, pp in mk:
        if end >= cut:
            continue
        for t in d["trades"]:
            oi, side, px = int(t["outcome_index"]), t["side"], float(t["price"])
            buy_yes = (side == "BUY") if oi == 0 else (side != "BUY")
            y = px if oi == 0 else 1 - px
            s = 1 if buy_yes else -1
            gains[t["proxy_wallet"]].append(s * (res - y))
    good = set()
    for w, g in gains.items():
        n = len(g)
        if n < mtr:
            continue
        m = sum(g) / n
        sd = math.sqrt(sum((x - m) ** 2 for x in g) / (n - 1)) or 1e-9
        if m >= medge and m / (sd / math.sqrt(n)) >= mt:
            good.add(w)
    print(f"train: {len(gains)} taker wallets, informed (>= {mtr} trades, >= {100 * medge:g} c, t >= {mt:g}): {len(good)}")
    test_days = (mk[-1][0] - cut) / 86400
    for lat in (10, 60, 300):
        for label, sel in (("informed", lambda w: w in good), ("everyone", lambda w: True)):
            res_g, x30_g = collections.defaultdict(list), collections.defaultdict(list)
            n_sig, seen = 0, set()
            for end, d, res, pt, pp in mk:
                if end < cut:
                    continue
                ev = d["meta"].get("event")
                yt = yes_tape(d) if tape_px else None
                for t in sorted(d["trades"], key=lambda t: t["timestamp"]):
                    w = t["proxy_wallet"]
                    if not sel(w):
                        continue
                    ts = int(t["timestamp"])
                    if ts > end - skip_h * 3600:
                        continue
                    key = (w, d["meta"]["conditionId"], ts // 60)
                    if key in seen:
                        continue
                    seen.add(key)
                    oi, side = int(t["outcome_index"]), t["side"]
                    s = 1 if ((side == "BUY") if oi == 0 else (side != "BUY")) else -1
                    if tape_px:
                        entry = next_px(yt, ts + lat, s)
                        if entry is None or not 0.05 <= entry <= 0.95:
                            continue
                    else:
                        m0 = A.mid_at(ts, pt, pp, ts + lat)
                        if m0 is None or not 0.05 <= m0 <= 0.95:
                            continue
                        entry = m0 + s * half
                    n_sig += 1
                    res_g[ev].append(s * (res - entry) - fee(entry))
                    if pt[-1] >= ts + lat + 1800:
                        if tape_px:
                            x = next_px(yt, ts + lat + 1800, -s)
                            if x is not None:
                                x30_g[ev].append(s * (x - entry) - fee(entry) - fee(x))
                        else:
                            m30 = A.mid_at(ts, pt, pp, ts + lat + 1800)
                            x30_g[ev].append(s * (m30 - entry) - half - fee(entry) - fee(m30))
            allr = [x for v in res_g.values() for x in v]
            all30 = [x for v in x30_g.values() for x in v]
            if not allr:
                continue
            tr, nev = tstat(res_g)
            t30, _ = tstat(x30_g)
            print(f"   L {lat:3d} s  {label:>8s}: signals {n_sig:6d} ({n_sig / test_days:6.0f}/day), events {nev}; "
                  f"to resolution {100 * sum(allr) / len(allr):+6.2f} c (t {tr:+.1f}); 30-min exit "
                  f"{100 * sum(all30) / max(1, len(all30)):+6.2f} c (t {t30:+.1f}); $ per day at 20 contracts "
                  f"{20 * sum(allr) / test_days:+8.2f}")


if __name__ == "__main__":
    main()
