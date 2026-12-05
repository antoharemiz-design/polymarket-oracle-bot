"""Does activity on the 2 days before a selection predict the next day better than the day before alone?
Tape of the 300 candidates of 5 Dec 10:55 UTC (newest 1000 trades each); selections made 1, 2 and 3 days ago."""
import json, os, statistics as st
d = json.load(open(os.environ.get("H13V3_UNIVERSE", "universe.json"))); now = d["now"]; top = d["top"]
def counts(x, k=6):
    tr = x["tape"]; full = len(tr) >= 1000; oldest = min((t[0] for t in tr), default=now)
    out = []
    for i in range(k):
        a, b = now - (i + 1) * 86400, now - i * 86400
        out.append(None if full and a < oldest else sum(1 for t in tr if a <= t[0] < b))
    return out
C = [counts(x) for x in top]
for lag in (1, 2, 3):          # selection made `lag` days ago; outcome = the day after it (index lag - 1)
    res = {"1 day >= 20 (phase 14)": [], "2 days >= 20 (phase 15)": [], "1 day >= 20, not 2 days": []}
    for c in C:
        o, p1, p2 = c[lag - 1], c[lag], c[lag + 1]
        if o is None or p1 is None or p2 is None:
            continue
        if p1 >= 20:
            res["1 day >= 20 (phase 14)"].append(o)
            res["2 days >= 20 (phase 15)" if p2 >= 20 else "1 day >= 20, not 2 days"].append(o)
    print(f"selection {lag} day(s) ago, outcome = trades on the next day:")
    for k, v in res.items():
        if v:
            print(f"   {k:26s} markets {len(v):3d}; next day >= 20 trades: {sum(1 for o in v if o >= 20) / len(v):4.0%}; "
                  f"< 5 trades: {sum(1 for o in v if o < 5) / len(v):4.0%}; median {st.median(v):5.0f}")
print("pooled over the 3 selections:")
for name, cond in (("2 days >= 20 (phase 15)", lambda p1, p2: p1 >= 20 and p2 >= 20),
                   ("1 day >= 20, not 2 days", lambda p1, p2: p1 >= 20 and p2 < 20)):
    v = []
    for lag in (1, 2, 3):
        for c in C:
            o, p1, p2 = c[lag - 1], c[lag], c[lag + 1]
            if None not in (o, p1, p2) and cond(p1, p2):
                v.append(o)
    print(f"   {name:26s} n {len(v)}; next day >= 20: {sum(o >= 20 for o in v)} ({sum(o >= 20 for o in v)/len(v):.0%}); "
          f"< 5: {sum(o < 5 for o in v)} ({sum(o < 5 for o in v)/len(v):.0%}); median {st.median(v):.0f}")
