"""Which paper queue rule reproduces live? (4 Dec, after the H13 control arm B showed -0.09 c at 600 s against -2.04 c
live.) Collects the public books every few seconds and the public taker tape of rewarded markets, then replays
hypothetical quotes that join the touch (the bot's rule: polybot.lp.targets, size max(min size, 20), re-quoted when
the touch moves, as LPTest does) under three fill rules on the same data:

  front   first in the queue: a trade at or through our price fills min(left, size)            (paper of phases 2-8)
  carry   polybot.lp.PaperExec(queue=1): behind the displayed size at our price and better when placed; the queue in
          front shrinks with every trade on our side and with every dip of the displayed size     (H13 arm A and B)
  back    the tape estimator of research/H13_STRATEGIES.md 1.1/1.4: each trade is compared with the displayed size at
          our price and better in the latest book before it, nothing carried: fill min(left, size - D) if size > D
          (reproduced live phase 8 within 10%: -2.07 c against -2.04 c)
  back3   back with the latest book at least 3 s before the trade: the data-api timestamp is the block's, and a book
          polled in the 2 s before it already shows part of the match (`timing`)   (polybot.lp.PaperExec(queue=2))

    python research/tools/queue_rule_check.py collect OUT_DIR --hours 4 [--weather 50] [--other 30] [--poll 5]
    python research/tools/queue_rule_check.py eval OUT_DIR
    python research/tools/queue_rule_check.py timing OUT_DIR

collect: rewarded markets with a daily rate of at least $10, mid in [0.10, 0.90] and the touch inside the reward zone;
the --weather best by rate among the weather markets (polybot.lp.market_category) and the --other best by rate among the
rest that traded at least 20 times in the last 24 h. Books every --poll seconds (touch and depth at the touch), the
tape every 30 s. eval: fills and size-weighted markouts at 60 / 600 / 1800 s (mid of the polled book) per rule and
group, the contracts per $100 of quotes per hour, the mean queue in front at the fill and the share of fills with
less than 1 contract in front (first in the queue). timing: whether "the latest book before the trade" may already show
the trade (the data-api timestamp is the block's; the book changes at the match): for trades at the best level of the
book 60 s before, the displayed size there in the polls around the trade's timestamp.
"""
import concurrent.futures as cf
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from polybot import lp  # noqa: E402

HORIZONS = (60, 600, 1800)
GUARD_S = 3.0                                           # back3: books this much older than the trade's timestamp


def pick(n_wx, n_other, log=print):
    rw = lp.rewards_config()
    cand = [c for c, r in rw.items() if r["rate"] >= 10.0]
    gm = lp.gamma_markets(cand)
    rows = []
    for c, m in gm.items():
        if m.get("closed") or not m.get("acceptingOrders", True) or not m.get("clobTokenIds"):
            continue
        ev = (m.get("events") or [{}])[0]
        cat = lp.market_category(f"{m.get('question')} {ev.get('title', '')}")
        rows.append((c, json.loads(m["clobTokenIds"])[0], cat, m.get("question", ""), rw[c]))
    bk = lp.books([r[1] for r in rows])
    ok = []
    for c, tok, cat, q, r in rows:
        b = bk.get(tok)
        if not b:
            continue
        bids, asks, tick = b
        bid, ask = lp.targets(bids, asks, tick, r["v"], 0.0, 1.0)
        if bid is None or ask is None or not 0.10 <= (bid + ask) / 2 <= 0.90:
            continue
        ok.append((c, tok, cat, q, r))
    wx = sorted((x for x in ok if x[2] == "weather"), key=lambda x: -x[4]["rate"])[:n_wx]
    other = []
    now = time.time()
    for x in sorted((x for x in ok if x[2] not in ("weather", "sports", "crypto")), key=lambda x: -x[4]["rate"])[:4 * n_other]:
        if len(other) >= n_other:
            break
        try:
            tr = lp.taker_trades(x[0], 500)
        except Exception:
            continue
        if sum(1 for t in tr if t[0] >= now - 86400) >= 20:
            other.append(x)
    log(f"{len(ok)} quotable rewarded markets at $10+; weather {len(wx)}, other with flow {len(other)}")
    return [dict(cond=c, token=tok, cat=cat, q=q, v=r["v"], min=r["min"], rate=r["rate"]) for c, tok, cat, q, r in wx + other]


def collect(out, hours, n_wx, n_other, poll):
    os.makedirs(out, exist_ok=True)
    ms = pick(n_wx, n_other)
    json.dump(ms, open(os.path.join(out, "markets.json"), "w"))
    toks = [m["token"] for m in ms]
    tok2c = {m["token"]: m["cond"] for m in ms}
    fb, ft = open(os.path.join(out, "books.jsonl"), "a"), open(os.path.join(out, "tape.jsonl"), "a")
    seen, t_end = set(), time.time() + hours * 3600
    pool = cf.ThreadPoolExecutor(8)

    def tape_loop():                                    # the tape in its own thread: the book polls keep their pace
        while time.time() < t_end + 120:
            t1 = time.time()
            for c, tr in pool.map(lambda c: (c, _safe_tape(c)), [m["cond"] for m in ms]):
                for t in tr:
                    if t[5] not in seen:
                        seen.add(t[5])
                        ft.write(json.dumps({"c": c, "t": t[:5]}, separators=(",", ":")) + "\n")
            ft.flush()
            time.sleep(max(0.0, 30 - (time.time() - t1)))
    import threading
    th = threading.Thread(target=tape_loop, daemon=True)
    th.start()
    while time.time() < t_end:
        t0 = time.time()
        try:
            bk = lp.books(toks)
            rec = {"ts": t0, "b": {}}
            for tok, (bids, asks, tick) in bk.items():
                rec["b"][tok2c[tok]] = [bids[:6], asks[:6], tick]
            fb.write(json.dumps(rec, separators=(",", ":")) + "\n")
            fb.flush()
        except Exception as e:
            print(f"books failed: {e!r:.120}", flush=True)
        time.sleep(max(0.0, poll - (time.time() - t0)))
    th.join()
    print("done", flush=True)


def _safe_tape(c):
    try:
        return lp.taker_trades(c, 200)
    except Exception:
        return []


def depth(levels, side, price):
    return lp.PaperExec.depth_at(levels, side, price)


def replay(ms, books, tape):
    """books: [(ts, {cond: [bids, asks, tick]})] in time order; tape: {cond: [(ts, oi, side, px, size)]}.
    Returns {rule: [fill dicts]} and quote dollar-hours per group."""
    out = {"front": [], "carry": [], "back": [], "back3": []}
    qhours = {}
    mid_s = {}                                           # cond -> [(ts, mid)]
    for m in ms:
        c, size = m["cond"], max(m["min"], 20.0)
        trs = sorted(tape.get(c, []))
        ti = 0
        orders = {}                                      # side -> order state (one per side, all rules share placement)
        last_ts = None
        for ts, bk in books:
            b = bk.get(c)
            if not b:
                continue
            bids, asks, tick = b
            bids, asks = [tuple(x) for x in bids], [tuple(x) for x in asks]
            # trades between the previous poll and this one, against the orders standing since then
            while ti < len(trs) and trs[ti][0] <= ts:
                tts, oi, side, px, z = trs[ti]
                ti += 1
                if last_ts is None or tts < last_ts - 1:
                    continue
                hit = lp.crosses((oi, side, px), orders["bid"]["price"] if orders.get("bid") else None,
                                 orders["ask"]["price"] if orders.get("ask") else None)
                buy_yes = (side == "B") if oi == 0 else (side != "B")
                on = "ask" if buy_yes else "bid"
                o = orders.get(on)
                if o is not None:                        # carry: the trade eats the queue in front
                    o["d_carry_at"] = o["d_carry"]
                    o["d_carry"] = max(0.0, o["d_carry"] - z)
                if not hit:
                    continue
                o = orders[hit]
                guard = next((d for t, d in reversed(o["hist"]) if t <= tts - GUARD_S), o["hist"][0][1])
                for rule, ahead in (("front", 0.0), ("carry", o["d_carry_at"]), ("back", o["d_last"]), ("back3", guard)):
                    q = min(o["left"][rule], max(0.0, z - ahead))
                    if q > 1e-9:
                        o["left"][rule] -= q
                        out[rule].append({"c": c, "cat": m["cat"], "ts": tts, "side": hit, "price": o["price"], "size": q,
                                          "ahead": ahead})
            if bids and asks:
                mid_s.setdefault(c, []).append((ts, (bids[0][0] + asks[0][0]) / 2))
            want = dict(zip(("bid", "ask"), lp.targets(bids, asks, tick, m["v"], 0.0, 1.0)))
            for side in ("bid", "ask"):
                o = orders.get(side)
                if o is not None and (want[side] is None or abs(o["price"] - want[side]) > 1e-9
                                      or all(v <= 1e-9 for v in o["left"].values())):
                    orders[side] = o = None
                if o is None and want[side] is not None:
                    d = depth(bids if side == "bid" else asks, side, want[side])
                    orders[side] = o = {"price": want[side], "d_carry": d, "d_carry_at": d, "d_last": d,
                                        "hist": [(ts, d)], "left": {r: size for r in out}}
                elif o is not None:
                    d = depth(bids if side == "bid" else asks, side, o["price"])
                    o["d_carry"] = min(o["d_carry"], d)  # carry: a dip of the displayed size is a cancel in front
                    o["d_last"] = d                      # back: the latest displayed size, nothing carried
                    o["hist"] = o["hist"][-6:] + [(ts, d)]   # back3: the latest one at least GUARD_S before the trade
            if last_ts is not None and want["bid"] is not None and want["ask"] is not None:
                g = "weather" if m["cat"] == "weather" else "other"
                qhours[g] = qhours.get(g, 0.0) + size * (want["bid"] + 1 - want["ask"]) * (ts - last_ts) / 3600
            last_ts = ts
    return out, qhours, mid_s


def markouts(fills, mid_s):
    import bisect
    keys = {c: [t for t, _ in v] for c, v in mid_s.items()}
    res = {}
    for f in fills:
        ts, ks = mid_s.get(f["c"]), keys.get(f["c"])
        if not ts:
            continue
        sg = 1 if f["side"] == "bid" else -1
        g = res.setdefault(f["cat"] == "weather" and "weather" or "other",
                           {"n": 0, "q": 0.0, "ahead": 0.0, "front": 0, **{h: [0.0, 0.0] for h in HORIZONS}})
        g["n"] += 1
        g["q"] += f["size"]
        g["ahead"] += f.get("ahead", 0.0)
        g["front"] += f.get("ahead", 0.0) < 1.0
        for h in HORIZONS:
            i = bisect.bisect_left(ks, f["ts"] + h)
            if i < len(ks) and ks[i] - (f["ts"] + h) < 120:
                g[h][0] += f["size"] * sg * (ts[i][1] - f["price"]) * 100
                g[h][1] += f["size"]
    return res


def evaluate(out_dir):
    ms = json.load(open(os.path.join(out_dir, "markets.json")))
    books = [(r["ts"], r["b"]) for r in map(json.loads, open(os.path.join(out_dir, "books.jsonl")))]
    tape = {}
    for r in map(json.loads, open(os.path.join(out_dir, "tape.jsonl"))):
        tape.setdefault(r["c"], []).append(tuple(r["t"]))
    fills, qh, mid_s = replay(ms, books, tape)
    hours = (books[-1][0] - books[0][0]) / 3600
    print(f"{len(ms)} markets, {len(books)} books over {hours:.1f} h; trades {sum(len(v) for v in tape.values())}")
    print("rule   group    fills  contracts  per $100·h   m60 c   m600 c  m1800 c   ahead  first")
    rows = {}
    for rule, fs in fills.items():
        mk = markouts(fs, mid_s)
        for g, x in sorted(mk.items()):
            v = {h: (x[h][0] / x[h][1] if x[h][1] else None) for h in HORIZONS}
            rows[(rule, g)] = dict(fills=x["n"], contracts=x["q"], per100h=100 * x["q"] / qh[g] if qh.get(g) else None,
                                   ahead=x["ahead"] / x["n"], first=x["front"] / x["n"], **{f"m{h}": v[h] for h in HORIZONS})
            f = lambda y: "   —  " if y is None else f"{y:+7.2f}"
            print(f"{rule:6s} {g:8s} {x['n']:6d} {x['q']:9.0f}  {100 * x['q'] / qh[g] if qh.get(g) else 0:9.1f}  "
                  f"{f(v[60])}  {f(v[600])}  {f(v[1800])}  {x['ahead'] / x['n']:6.0f}  {x['front'] / x['n']:5.0%}")
    json.dump({f"{r}/{g}": v for (r, g), v in rows.items()}, open(os.path.join(out_dir, "result.json"), "w"), indent=1)
    return rows


def timing(out_dir, ks=(-60, -30, -10, -5, 0, 3, 5, 10, 30)):
    import bisect
    books = [json.loads(x) for x in open(os.path.join(out_dir, "books.jsonl"))]
    bts = [b["ts"] for b in books]

    def depth(b, c, side, y):
        x = b["b"].get(c)
        if not x:
            return None
        return depth_of(x[0] if side == "bid" else x[1], side, y)
    acc = {k: [0.0, 0] for k in ks}
    n = 0
    for r in map(json.loads, open(os.path.join(out_dir, "tape.jsonl"))):
        c, (ts, oi, sd, px, z) = r["c"], r["t"]
        if ts < bts[0] + 70 or ts > bts[-1] - 40 or z < 5:
            continue
        buy_yes = (sd == "B") == (oi == 0)
        y, side = (px if oi == 0 else 1 - px), ("ask" if buy_yes else "bid")
        i0 = bisect.bisect_right(bts, ts - 60) - 1
        b0 = books[i0]["b"].get(c)
        if not b0 or not b0[0] or not b0[1] or abs((b0[1] if side == "ask" else b0[0])[0][0] - y) > 1e-9:
            continue
        d0 = depth(books[i0], c, side, y)
        if not d0:
            continue
        n += 1
        for k in ks:
            dk = depth(books[bisect.bisect_right(bts, ts + k) - 1], c, side, y)
            if dk is not None:
                acc[k][0] += max(-1.0, min(1.0, (dk - d0) / z))
                acc[k][1] += 1
    print(f"{n} trades at the best level of the book 60 s before; the displayed size there, change from 60 s before "
          f"over the trade size, in the latest poll at or before the trade's timestamp plus k:")
    for k in ks:
        print(f"  k {k:+4d} s: {acc[k][0] / acc[k][1]:+.3f}" if acc[k][1] else f"  k {k:+4d} s: —")
    return {k: acc[k][0] / acc[k][1] for k in ks if acc[k][1]}


def depth_of(levels, side, y):
    return sum(z for p, z in levels if (p >= y - 1e-9 if side == "bid" else p <= y + 1e-9))


if __name__ == "__main__":
    cmd, d = sys.argv[1], sys.argv[2]
    arg = lambda k, dflt: type(dflt)(sys.argv[sys.argv.index(k) + 1]) if k in sys.argv else dflt
    if cmd == "collect":
        collect(d, arg("--hours", 4.0), arg("--weather", 50), arg("--other", 30), arg("--poll", 5.0))
    elif cmd == "timing":
        timing(d)
    else:
        evaluate(d)
