"""Real reward income of weather 'highest' markets by city and lead window, from the 30-min snapshots of
19-23 Nov (/home/user/p2scan: reward rate, books, metadata). M1 = the bot's own reward model (lp.evaluate: our N at
the best prices, our share of the qualifying liquidity, the market's real daily rate). Quote capital as in lp."""
import collections, glob, gzip, json, sys
sys.path.insert(0, __import__("os").path.dirname(__import__("os").path.dirname(__import__("os").path.dirname(__import__("os").path.abspath(__file__)))))
from polybot import lp, wxfair

snaps = sorted(glob.glob("/home/user/p2scan/snap_*.json.gz"))
metas = sorted(glob.glob("/home/user/p2scan/meta_*.json.gz"))
meta = {}
for p in metas[::12]:
    meta.update(json.load(gzip.open(p)))
for p in metas[-1:]:
    meta.update(json.load(gzip.open(p)))

def win(h):
    return ("before -36" if h < -36 else "-36..-24" if h < -24 else "-24..-12" if h < -12 else "-12..0" if h < 0 else "day")

acc = collections.defaultdict(lambda: [0.0, 0.0, 0.0, 0])   # (city, win) -> [m1 $/day sum, cap sum, rate sum, n]
rewarded = collections.Counter(); seen = collections.Counter()
n_snap = 0
for p in snaps:
    d = json.load(gzip.open(p))
    t, rw, books = d["ts"], d["rw"], d["books"]
    n_snap += 1
    for c, m in meta.items():
        q = m.get("question") or ""
        if not q.startswith("Will the highest temperature"):
            continue
        pm = wxfair.parse_market(q, t)
        if pm is None:
            continue
        h = lp.wx_local_hours(q, t)
        if h is None or h > 24:
            continue
        seen[pm["city"]] += 1
        r = rw.get(c)
        bk = books.get(c)
        if not r or r[0] <= 0:
            continue
        rewarded[pm["city"]] += 1
        key = (pm["city"], win(h))
        acc[key][2] += r[0]; acc[key][3] += 1
        if not bk:
            continue
        ev = lp.evaluate(r, bk, 1)
        if ev is None:
            continue
        acc[key][0] += ev[0]; acc[key][1] += ev[2]
print("snapshots", n_snap)
out = {}
for (city, w), (m1, cap, rate, n) in acc.items():
    out.setdefault(city, {})[w] = {"m1_day": m1 / n_snap, "cap": cap / n_snap, "rate_avg": rate / max(n, 1), "obs": n}
json.dump({"out": out, "rewarded": rewarded, "seen": seen},
          open(sys.argv[1] if len(sys.argv) > 1 else "wx_real_rewards.json", "w"))
tot = collections.defaultdict(lambda: [0.0, 0.0])
for city, ws in out.items():
    for w, x in ws.items():
        tot[w][0] += x["m1_day"]; tot[w][1] += x["cap"]
print("ALL weather: window -> M1 $/day (our N in every rewarded quotable market), quote capital $, M1 per $100/day")
for w in ("before -36", "-36..-24", "-24..-12", "-12..0", "day"):
    m1, cap = tot[w]
    print(f"  {w:10s} M1 ${m1:7.1f}/day  capital ${cap:7.0f}  per $100 {100*m1/cap if cap else 0:6.2f}")
print("cities by M1 $/day (all windows before the day):")
rows = []
for city, ws in out.items():
    m1 = sum(x["m1_day"] for w, x in ws.items() if w != "day"); cap = sum(x["cap"] for w, x in ws.items() if w != "day")
    rows.append((m1, cap, city, {w: round(x["m1_day"], 1) for w, x in ws.items()}))
for m1, cap, city, ws in sorted(rows, reverse=True)[:30]:
    print(f"  {city:16s} M1 ${m1:6.1f}/day cap ${cap:5.0f} per $100 {100*m1/cap if cap else 0:6.1f}  rewarded {rewarded[city]/max(seen[city],1):.0%}  {ws}")
for city in ("denver", "istanbul", "moscow", "taipei"):
    print(city, "rewarded share of observations:", f"{rewarded[city]/max(seen[city],1):.0%}", out.get(city))
