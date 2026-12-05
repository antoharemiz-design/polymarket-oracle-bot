"""H13 v3 (research/PREREG_H13_V3.md): the live universe now (rewarded markets, not weather/sports/crypto/news, top 300
by M1 per $ at the book now, newest 1000 taker trades each) and the portfolio the bot would pick under several rules.
Run from the repository root: python research/tools/h13v3/universe.py [--reuse]; the data goes to $H13V3_UNIVERSE
(default universe.json in the current directory); --reuse reads it instead of fetching."""
import collections, concurrent.futures as cf, json, os, sys, time
sys.path.insert(0, os.getcwd())
from polybot import lp
OUT = os.environ.get("H13V3_UNIVERSE", "universe.json")
now = time.time()
if "--reuse" not in sys.argv:
    rw = lp.rewards_config()
    cand = [c for c, r in rw.items() if r["rate"] > 0 and r["v"] > 0 and r["min"] <= 200]
    gm = lp.gamma_markets(cand)
    rows = []
    for c, m in gm.items():
        if m.get("closed") or not m.get("acceptingOrders", True) or not m.get("clobTokenIds"):
            continue
        ev = (m.get("events") or [{}])[0]
        q = m.get("question", "")
        cat = lp.market_category(f"{q} {ev.get('title', '')}")
        if cat in ("weather", "sports", "crypto") or lp.topic_news(q):
            continue
        try:
            left_h = (lp._ts(m["endDate"]) - now) / 3600
        except Exception:
            continue
        if left_h < 24:
            continue
        rows.append(dict(c=c, tok=json.loads(m["clobTokenIds"])[0], cat=cat, q=q, ev=ev.get("id") or q, left_h=left_h, **rw[c]))
    bk = lp.books([r["tok"] for r in rows])
    ok = []
    for r in rows:
        b = bk.get(r["tok"])
        if not b or not b[0] or not b[1]:
            continue
        bids, asks, tick = b
        bb, ba = bids[0][0], asks[0][0]
        mid = (bb + ba) / 2
        if not 0.10 <= mid <= 0.90 or (ba - bb) * 100 > 2 * r["v"]:
            continue
        n = max(r["min"], 20.0)
        cap = n * (bb + 1 - ba)
        m1 = r["rate"] * lp.m1_fraction(bids, asks, bb, ba, n, float(r["v"]), float(r["min"]))
        ok.append(dict(r, n=n, cap=cap, mid=mid, m1=m1, touch=[bids[0][1], asks[0][1]]))
    ok.sort(key=lambda x: -x["m1"] / x["cap"])
    top = ok[:300]
    def tape(c):
        try:
            return lp.taker_trades(c, 1000)
        except Exception:
            return []
    with cf.ThreadPoolExecutor(8) as pool:
        tapes = dict(zip([x["c"] for x in top], pool.map(tape, [x["c"] for x in top])))
    for x in top:
        x["tape"] = tapes[x["c"]]
    json.dump(dict(now=now, n_cand=len(ok), top=top), open(OUT, "w"))
d = json.load(open(OUT)); now = d["now"]; top = d["top"]
def stats(x, t0, t1):
    tr = [t for t in x["tape"] if t0 <= t[0] < t1]
    inz = [t for t in tr if abs((t[3] if t[1] == 0 else 1 - t[3]) - x["mid"]) <= x["v"] / 100 + 1e-9]
    buys = sum(1 for t in inz if (t[2] == "B") == (t[1] == 0))
    back = 0.0
    for t in inz:
        buy_yes = (t[2] == "B") == (t[1] == 0)
        D = x["touch"][1] if buy_yes else x["touch"][0]
        if t[4] > D:
            back += min(t[4] - D, x["n"])
    ys = [t[3] if t[1] == 0 else 1 - t[3] for t in tr]
    days = (t1 - t0) / 86400
    return dict(trades=len(inz) / days, buys=buys, sells=len(inz) - buys, hours=len({int(t[0] // 3600) for t in inz}),
                back=back / days, rng=(max(ys) - min(ys)) if ys else 0.0)
for x in top:
    x["w"] = stats(x, now - 86400, now)
    x["r6"] = stats(x, now - 6 * 3600, now)
def pick(rule, charge_c):
    sel, sp, evs = [], 0.0, set()
    pas = [x for x in top if rule(x)]
    for x in sorted(pas, key=lambda x: -(x["m1"] - charge_c / 100 * x["w"]["back"]) / x["cap"]):
        if x["ev"] in evs or sp + x["cap"] > 150:
            continue
        evs.add(x["ev"]); sp += x["cap"]; sel.append(x)
    return pas, sel, sp
p14 = lambda x: x["w"]["trades"] >= 20 and min(x["w"]["buys"], x["w"]["sells"]) >= 3 and x["w"]["back"] / x["cap"] >= 0.5
reg = lambda x: p14(x) and x["w"]["hours"] >= 8 and x["r6"]["trades"] * 0.25 >= 3
reg_rng = lambda x: reg(x) and x["w"]["rng"] <= 0.10
reg_rng_flow = lambda x: reg_rng(x) and x["w"]["back"] / x["cap"] >= 3
print(f"candidates {d['n_cand']}, checked top {len(top)} by M1 per $")
for name, rule in (("phase 14", p14), ("+ >= 8 active hours, >= 3 trades in last 6 h", reg),
                   ("+ price range <= 10 c", reg_rng), ("+ back flow >= 3 per $ a day", reg_rng_flow)):
    for ch in (1.0, 0.35):
        pas, sel, sp = pick(rule, ch)
        bk = sum(x["w"]["back"] for x in sel); m1 = sum(x["m1"] for x in sel)
        print(f"{name:48s} charge {ch:4.2f} c: pass {len(pas):3d}; picked {len(sel)}, quotes ${sp:4.0f}, M1(book now) ${m1:5.1f}/day "
              f"= ${100*m1/sp if sp else 0:5.2f} per $100; back-of-queue {bk:5.0f}/day (~{bk/20:4.1f} fills/day)")
        if ch == 1.0 and name == "phase 14" or ch == 0.35 and name.startswith("+ back"):
            for x in sel:
                print(f"      {x['q'][:58]:58s} M1 ${x['m1']:5.1f} cap {x['cap']:4.0f} trades/d {x['w']['trades']:4.0f} hours {x['w']['hours']:2d} "
                      f"last6h {x['r6']['trades']*0.25:3.0f} range {x['w']['rng']:.2f} back/d {x['w']['back']:5.0f} left {x['left_h']:5.0f} h")

def days_ok(x, k=3, need=20):
    tr = x["tape"]
    if len(tr) >= 1000:
        oldest = min(t[0] for t in tr)
    else:
        oldest = 0
    for i in range(k):
        a, b = now - (i + 1) * 86400, now - i * 86400
        if a < oldest:                      # a full page that does not reach this day: busier than the page
            continue
        if sum(1 for t in tr if a <= t[0] < b) < need:
            return False
    return True
print()
for k in (2, 3, 5):
    rule = lambda x, k=k: p14(x) and days_ok(x, k)
    for fl in (0.5, 2.0):
        r2 = lambda x, rule=rule, fl=fl: rule(x) and x["w"]["back"] / x["cap"] >= fl
        pas, sel, sp = pick(r2, 1.0)
        bk = sum(x["w"]["back"] for x in sel); m1 = sum(x["m1"] for x in sel)
        print(f">= 20 trades on each of the last {k} days, back >= {fl}/$: pass {len(pas):3d}; picked {len(sel)}, quotes ${sp:4.0f}, "
              f"M1(book now) ${100*m1/sp if sp else 0:5.2f} per $100; back-of-queue {bk:5.0f}/day (~{bk/20:4.1f} fills/day)")
        if k == 3 and fl == 2.0:
            for x in sel:
                print(f"      {x['q'][:58]:58s} M1 ${x['m1']:5.1f} cap {x['cap']:4.0f} trades/d {x['w']['trades']:4.0f} "
                      f"back/d {x['w']['back']:5.0f} left {x['left_h']:5.0f} h")
print()
rule = lambda x: p14(x) and days_ok(x, 2) and x["w"]["back"] / x["cap"] >= 2.0
pas, sel, sp = pick(rule, 1.0)
for x in sel:
    tr = x["tape"]
    dd = [sum(1 for t in tr if now - (i + 1) * 86400 <= t[0] < now - i * 86400) for i in range(4)]
    print(f"  {x['q'][:60]:60s} M1 ${x['m1']:5.1f} cap {x['cap']:4.0f} trades/d {x['w']['trades']:4.0f} days {dd} back/d {x['w']['back']:5.0f} left {x['left_h']:5.0f} h")
left = collections.Counter()
for x in top:
    if not p14(x): left["phase 14 filter"] += 1
    elif not days_ok(x, 2): left["day -2 under 20 trades"] += 1
    elif x["w"]["back"] / x["cap"] < 2.0: left["back flow under 2/$"] += 1
    else: left["pass"] += 1
print(dict(left))
