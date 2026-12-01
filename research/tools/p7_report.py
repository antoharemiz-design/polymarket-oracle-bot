"""Phase 7 final report from the server's journal (research/PREREG_PHASE7.md criteria), with what status.md does not
show: the loss of every blocked market after its close, the event losses, and the episode of the largest position
(the fills, places and cancels of that market in the 20 minutes before it: phase 7 reached 2.4 N when re-priced
orders filled late).

usage (on the server, read-only):
  sudo runuser -u polybot -- env PYTHONPATH=/opt/polybot/current /opt/polybot/current/.venv/bin/python \
      /opt/polybot/current/research/tools/p7_report.py /var/lib/polybot/paper
  (after `polybot new-run` the run is in /var/lib/polybot/paper-archived-<time>)"""
import collections
import json
import os
import sys
import time

from polybot import lp


def main():
    run_dir = sys.argv[1] if len(sys.argv) > 1 else "/var/lib/polybot/paper"
    ev = lp.load_events(run_dir, "paper") or lp.load_events(run_dir, "live")
    if not ev:
        print(f"no journal in {run_dir}")
        return 1
    hms = lambda ts: time.strftime("%m-%d %H:%M:%S", time.gmtime(ts))
    r = lp.phase2(ev, hours=1e6)
    cfg = lp.phase7_config(lp_dir="")
    c6 = lp.phase6_check(ev, cfg)
    q, n_of, ev_of = {}, {}, {}
    for e in ev:
        if e["event"] == "rebalance":
            for c, m in (e.get("markets") or {}).items():
                q[c], n_of[c], ev_of[c] = m.get("q") or q.get(c), float(m.get("N") or 0), m.get("event") or ev_of.get(c)
    print(f"run: {r.get('hours')} h; net per $100 a day {r.get('net_per100')} = M1 {r.get('m1_per100')} + rebates "
          f"{r.get('rebates_per100')} + mark-to-market {r.get('mtm_per100')}; quotes on average ${r.get('quote_cap_usd')}")
    print(f"fills {r.get('fills')}, markout 60 s {r.get('markout60_c')} c, 600 s {r.get('markout600_c')} c; "
          f"taker closes {r.get('flattens')} (${r.get('flatten_cost_usd')}); errors {r.get('errors')}, downtime {r.get('downtime_h')} h")
    print(f"criterion 2: quotes outside the window {c6['bad']} of {c6['places']}; criterion 3: largest position {c6['max_pos_n']} N")
    # criterion 4: the loss of each market (retired: its final PnL) and of each event
    pnl = {}
    for e in ev:
        if e["event"] == "retired":
            pnl[e["mkt"]] = float(e.get("pnl") or 0.0)
    last = next((e for e in reversed(ev) if e["event"] == "pnl"), None)
    blocked = {e["mkt"]: e for e in ev if e["event"] == "block"}
    worst = sorted(pnl.items(), key=lambda kv: kv[1])[:8]
    print("criterion 4: the worst markets (final PnL after the close; limit $6):")
    for c, v in worst:
        print(f"   {v:7.2f}  {(q.get(c) or c)[:70]}" + (f"   (blocked at {blocked[c].get('pnl')})" if c in blocked else ""))
    by_ev = collections.defaultdict(float)
    for c, v in pnl.items():
        by_ev[ev_of.get(c) or c] += v
    w = sorted(by_ev.items(), key=lambda kv: kv[1])[:3]
    print("   worst events (limit $10): " + "; ".join(f"{k}: {v:.2f}" for k, v in w))
    for c, e in blocked.items():
        if c not in pnl:
            print(f"   blocked, not retired yet: {(q.get(c) or c)[:60]} blocked at {e.get('pnl')}")
    # the largest position and how it came about
    best = (0.0, None, None)
    for e in ev:
        if e["event"] == "pnl":
            for c, yn in (e.get("positions") or {}).items():
                if n_of.get(c) and abs(yn[0] - yn[1]) / n_of[c] > best[0]:
                    best = (abs(yn[0] - yn[1]) / n_of[c], c, e["ts"])
    k, c, t = best
    if c:
        print(f"largest position {k:.2f} N: {(q.get(c) or c)[:70]} at {hms(t)}; its orders in the 20 minutes before:")
        for e in ev:
            if e.get("mkt") == c and e["event"] in ("place", "cancel", "fill", "flatten") and t - 1200 <= e["ts"] <= t + 60:
                print(f"   {hms(e['ts'])} {e['event']:7s} {e.get('side')} {e.get('price')} x {e.get('size', '')} "
                      f"{'order ' + str(e.get('order')) if e.get('order') else ''} "
                      f"{'(trade at ' + hms(e['fill_ts']) + ')' if e.get('fill_ts') else ''}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
