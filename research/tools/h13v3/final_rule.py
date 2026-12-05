"""Phase 15 rule on the live universe of 5 Dec 10:55 UTC (universe.json): 2-day activity, back >= 2/$, >= 48 h left,
max share 40% (drop the top market and refill, as lp.allocate does)."""
import contextlib, io, os, runpy, sys
sys.argv = ["universe.py", "--reuse"]
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    g = runpy.run_path(os.path.join(os.path.dirname(os.path.abspath(__file__)), "universe.py"))
top, p14, days_ok, now = g["top"], g["p14"], g["days_ok"], g["now"]
def run(min_left, share_cap, label):
    rule = lambda x: p14(x) and days_ok(x, 2) and x["w"]["back"] / x["cap"] >= 2.0 and x["left_h"] >= min_left
    pas = [x for x in top if rule(x)]
    order = sorted(pas, key=lambda x: -(x["m1"] - 0.01 * x["w"]["back"]) / x["cap"])
    dropped = set()
    while True:
        sel, sp, evs = [], 0.0, set()
        for x in order:
            if x["c"] in dropped or x["ev"] in evs or sp + x["cap"] > 150:
                continue
            evs.add(x["ev"]); sp += x["cap"]; sel.append(x)
        tot = sum(x["m1"] for x in sel)
        big = max(sel, key=lambda x: x["m1"])
        if not share_cap or big["m1"] / tot <= 0.4 or len(sel) < 2:
            break
        dropped.add(big["c"])
    bk = sum(x["w"]["back"] for x in sel)
    print(f"{label}: pass {len(pas)}; picked {len(sel)}, quotes ${sp:.0f}, M1(book now) ${tot:.1f}/day = ${100*tot/sp:.2f} per $100; "
          f"largest share {big['m1']/tot:.0%}; back-of-queue {bk:.0f}/day (~{bk/20:.0f} fills of 20/day)")
    for x in sel:
        tr = x["tape"]
        dd = [sum(1 for t in tr if now - (i + 1) * 86400 <= t[0] < now - i * 86400) for i in range(4)]
        print(f"    {x['q'][:62]:62s} M1 ${x['m1']:5.1f} cap {x['cap']:3.0f} days {dd} back/d {x['w']['back']:4.0f} left {x['left_h']:5.0f} h")
run(0, False, "2 days, back >= 2/$ (no 48 h, no share cap)")
run(48, False, "+ 48 h left")
run(48, True, "+ 48 h left + 40% share cap (the bot's allocate)")
print()
def run2(rule, label, share_cap=True):
    pas = [x for x in top if rule(x)]
    order = sorted(pas, key=lambda x: -(x["m1"] - 0.01 * x["w"]["back"]) / x["cap"])
    dropped = set()
    while True:
        sel, sp, evs = [], 0.0, set()
        for x in order:
            if x["c"] in dropped or x["ev"] in evs or sp + x["cap"] > 150:
                continue
            evs.add(x["ev"]); sp += x["cap"]; sel.append(x)
        tot = sum(x["m1"] for x in sel)
        big = max(sel, key=lambda x: x["m1"])
        if not share_cap or big["m1"] / tot <= 0.4 or len(sel) < 2:
            break
        dropped.add(big["c"])
    bk = sum(x["w"]["back"] for x in sel)
    print(f"{label}: pass {len(pas)}; picked {len(sel)}, quotes ${sp:.0f}, M1 ${100*tot/sp:.2f} per $100; largest {big['m1']/tot:.0%}; "
          f"back {bk:.0f}/day (~{bk/20:.0f} fills/day)")
run2(lambda x: p14(x), "phase 14 rule + share cap")
run2(lambda x: p14(x) and x["left_h"] >= 48, "phase 14 + 48 h + share cap")
run2(lambda x: p14(x) and x["w"]["back"] / x["cap"] >= 2.0 and x["left_h"] >= 48, "phase 14 + back 2/$ + 48 h + share cap")
run2(lambda x: p14(x) and days_ok(x, 2) and x["left_h"] >= 48, "phase 14 + 2 days + 48 h + share cap (back 0.5)")
