"""Back-of-queue floors under the phase 15 rule (2 days, 48 h, 40% share cap) on the universe of universe.py."""
import contextlib, io, os, runpy
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    g = runpy.run_path(os.path.join(os.path.dirname(os.path.abspath(__file__)), "final_rule.py"))
p14, days_ok, run2 = g["p14"], g["days_ok"], g["run2"]
for fl in (0.5, 1.0, 2.0, 3.0, 4.0, 6.0):
    run2(lambda x, fl=fl: p14(x) and days_ok(x, 2) and x["w"]["back"] / x["cap"] >= fl and x["left_h"] >= 48,
         f"2 days + 48 h + back >= {fl}/$ + share cap")
