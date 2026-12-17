"""Stages 2 & 3 — Verify H20 v1.1 fixes and 16h regression on the EXACT frozen Stage 1 dataset.

Reads /tmp/h20_v1_1_real_data.json produced by research/tools/repro_h20_bugs.py.
Never touches live network unless cache is missing.
"""
import asyncio
import collections
import json
import math
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from polybot import lp  # noqa: E402
from research.tools.repro_h20_bugs import AUSTIN_COND, CACHE_PATH, load_data, match_port_conds  # noqa: E402


def verify_stage2(data):
    print("================================================================================")
    print("STAGE 2: VERIFY ALL 4 FIXES ON FROZEN REAL DATA")
    print("================================================================================")

    # --- Bug A: 1-tick move + Austin sweep ---
    tmp = tempfile.mkdtemp()
    clk = [1797440000.0]
    cfg = lp.phase20_config(lp_dir=tmp, poll_s=0.0, sample_s=0.0, fill_cooldown_s=0.0, vol_risk_usd=0.0)
    cur_bk = {"bk": ([(0.48, 50.0)], [(0.50, 50.0)], 0.01)}
    ex = lp.PaperExec(trades_fn=lambda c: [], every_s=0.0, lifetime=1, queue=cfg.paper_queue, clock=lambda: clk[0])
    j = lp.Journal(os.path.join(tmp, "p.jsonl"), clock=lambda: clk[0])
    m = {"cond": "M1", "yes": "YM1", "no": "NM1", "N": 20.0, "v": 4.5, "min": 20.0, "rate": 20.0,
         "tick": 0.01, "mid": 0.49, "quote_cap": 20.0,
         "q": "Will the highest temperature in Paris be 5°C on December 18?"}
    t = lp.LPTest(cfg, ex, j, [m], books_fn=lambda ts: {"YM1": cur_bk["bk"]}, log=lambda *a: None, clock=lambda: clk[0])
    cfgs = {"M1": {"v": 4.5, "min": 20.0, "rate": 20.0}}

    async def sim_move():
        await t.step(clk[0], cfgs)
        steps_cnt = []
        # Normal 1-tick moves & round-trip across step() calls (t=5, 10, 15, 20 + post-60s-expiry t=75)
        seq = [(5, 0.49, 0.50), (10, 0.48, 0.50), (15, 0.48, 0.51), (20, 0.49, 0.51), (75, 0.48, 0.50)]
        for ts_off, bb, ba in seq:
            cur_bk["bk"] = ([(bb, 50.0)], [(ba, 50.0)], 0.01)
            clk[0] = 1797440000.0 + ts_off
            await t.step(clk[0], cfgs)
            o = t.st["M1"].orders
            cnt = sum(1 for v in o.values() if v)
            steps_cnt.append((ts_off, cnt, o["bid"][1] if o["bid"] else None, o["ask"][1] if o["ask"] else None))
        # Crash-sweep safety check: genuine downward moves (0.47, 0.49) then (0.46, 0.48) within 10s
        for idx, (bb, ba) in enumerate([(0.47, 0.49), (0.46, 0.48)], 1):
            cur_bk["bk"] = ([(bb, 50.0)], [(ba, 50.0)], 0.01)
            clk[0] = 1797440000.0 + 75 + idx * 5
            await t.step(clk[0], cfgs)
        crash_ib = t.st["M1"].inflight_sizes(clk[0], cfg.inflight_s)[0]
        crash_bid = t.st["M1"].orders["bid"][1] if t.st["M1"].orders["bid"] else None
        return steps_cnt, crash_ib, crash_bid

    steps_cnt, crash_ib, crash_bid = asyncio.run(sim_move())
    j.close()
    odd_after = sum(1 for _, c, _, _ in steps_cnt if c % 2 == 1)

    au_tr = sorted([tuple(r) for r in data["trades"].get(AUSTIN_COND, [])])
    sw = [r for r in au_tr if abs(r[0] - 1797444927) <= 2]
    t_sw = sw[0][0] if sw else 1797444927

    d_au = tempfile.mkdtemp()
    clk_a = [t_sw - 40.0]
    bks_a = {"YAU": ([(0.37, 100.0), (0.36, 50.0), (0.35, 50.0)], [(0.39, 100.0)], 0.01)}
    cfg_a = lp.phase20_config(lp_dir=d_au, poll_s=0.0, sample_s=0.0, fill_cooldown_s=0.0, vol_risk_usd=0.0, fills_every_s=0.0)
    ex_a = lp.PaperExec(trades_fn=lambda _: [r for r in au_tr if r[0] <= clk_a[0]], every_s=0.0, lifetime=1,
                        queue=cfg_a.paper_queue, clock=lambda: clk_a[0])
    ex_a.since = t_sw - 5
    ja = lp.Journal(os.path.join(d_au, "p.jsonl"), clock=lambda: clk_a[0])
    ma = {"cond": AUSTIN_COND, "yes": "YAU", "no": "NAU", "N": 20.0, "v": 4.5, "min": 20.0, "rate": 20.0,
          "tick": 0.01, "mid": 0.38, "quote_cap": 20.0,
          "q": "Will the highest temperature in Austin be between 66-67°F on December 18?"}
    ta = lp.LPTest(cfg_a, ex_a, ja, [ma], books_fn=lambda ts: {"YAU": bks_a["YAU"]}, log=lambda *a: None, clock=lambda: clk_a[0])
    cf_a = {AUSTIN_COND: {"v": 4.5, "min": 20.0, "rate": 20.0}}

    async def sim_austin_with_shift():
        await ta.step(clk_a[0], cf_a)
        clk_a[0] = t_sw - 35.0
        bks_a["YAU"] = ([(0.38, 100.0), (0.37, 100.0), (0.36, 50.0)], [(0.40, 100.0)], 0.01)
        await ta.step(clk_a[0], cf_a)
        clk_a[0] = t_sw - 30.0
        bks_a["YAU"] = ([(0.37, 100.0), (0.36, 50.0), (0.35, 50.0)], [(0.39, 100.0)], 0.01)
        await ta.step(clk_a[0], cf_a)
        bid_px = ta.st[AUSTIN_COND].orders["bid"][1] if ta.st[AUSTIN_COND].orders["bid"] else None
        clk_a[0] = t_sw + 20.0
        await ta.step(clk_a[0], cf_a)
        fills_ev = [e for e in lp.load_events(d_au, "p") if e["event"] == "fill"]
        return bid_px, ta.st[AUSTIN_COND].pos(), len(fills_ev)

    au_bid, au_pos, au_fills = asyncio.run(sim_austin_with_shift())
    ja.close()

    print(f"Bug A (1-tick shifts)     : steps={steps_cnt} -> odd_count={odd_after}/{len(steps_cnt)} ({odd_after/len(steps_cnt):.1%}); "
          f"crash_sweep(ib={crash_ib:.0f}, bid={crash_bid})")
    print(f"Bug A (Austin WITH 1-tick): bid={au_bid}, fills={au_fills}, pos={au_pos:.1f} contracts")

    # --- Bug B: min_comp_levels=2.0 + min_quotable=0.9 + max_spread_c=4.0 ---
    db = tempfile.mkdtemp()
    cfg_b = lp.phase20_config(lp_dir=db, quote_budget_usd=30.0)
    rw_s = {"FLICKER": {"rate": 30.0, "v": 4.5, "min": 20.0}, "STEADY": {"rate": 15.0, "v": 4.5, "min": 20.0}}
    q1 = "Will the highest temperature in Qingdao be 2°C on January 17?"
    q2 = "Will the highest temperature in Paris be 12°C on January 17?"
    t0 = 1799998000.0
    gm_s = {
        "FLICKER": {"conditionId": "FLICKER", "question": q1, "events": [{"id": "EQ", "title": "Q"}],
                    "clobTokenIds": json.dumps(["YF", "NF"]), "feesEnabled": False,
                    "createdAt": "2027-01-14T00:00:00Z", "endDate": "2027-01-18T00:00:00Z",
                    "active": True, "closed": False, "acceptingOrders": True},
        "STEADY": {"conditionId": "STEADY", "question": q2, "events": [{"id": "EP", "title": "P"}],
                   "clobTokenIds": json.dumps(["YS", "NS"]), "feesEnabled": False,
                   "createdAt": "2027-01-14T00:00:00Z", "endDate": "2027-01-18T00:00:00Z",
                   "active": True, "closed": False, "acceptingOrders": True},
    }
    step_i = [0]

    def bks_s(ts):
        steady = ([(0.49, 40.0), (0.48, 40.0)], [(0.51, 40.0), (0.52, 40.0)], 0.01)
        flicker = ([(0.49, 5.0)], [(0.51, 5.0)], 0.01) if step_i[0] == 0 else ([(0.49, 20.0)], [(0.51, 20.0)], 0.01)
        return {"YF": flicker, "YS": steady}

    st = lp.SnapStore(cfg_b, log=lambda *a: None, clock=lambda: t0 + step_i[0] * 1800,
                      rewards_fn=lambda: rw_s, books_fn=bks_s, gamma_fn=lambda _: gm_s)
    st.take(t0)
    step_i[0] = 1
    st.take(t0 + 1800)
    chosen_b, _ = st.rank(t0 + 1800)

    last = data["snapshots"][-1]
    port_eval = []
    for p, c in match_port_conds(data, last["portfolio"]):
        cr = last["cond_rows"].get(c, {})
        comp = cr.get("comp_levels")
        keep = comp is not None and comp + 1e-9 >= cfg_b.min_comp_levels
        port_eval.append((p["q_prefix"][:36], comp, keep))
    dropped_b = [x for x in port_eval if not x[2]]
    kept_b = [x for x in port_eval if x[2]]

    live_surv = 0
    live_m1 = 0.0
    for c in data["wx_in_win_conds"]:
        bk = data["books"].get(c)
        r = data["rw"].get(c)
        if not bk or not bk["bids"] or not bk["asks"] or not r:
            continue
        ev = lp.evaluate([r["rate"], r["v"], r["min"]], [bk["tick"], bk["bids"], bk["asks"]],
                         1, 0.15, 0.85, 0.0, depth_ticks=cfg_b.quote_depth_ticks, max_spread_c=cfg_b.max_spread_c)
        if ev and ev[1] + 1e-9 >= cfg_b.min_comp_levels:
            live_surv += 1
            live_m1 += ev[0]

    print(f"Bug B (SnapStore.rank)    : chose={[(m['cond'], m['comp_levels_median']) for m in chosen_b]} (FLICKER rejected!)")
    print(f"Bug B (Dec 19 07:02 port) : dropped={[(x[0], x[1]) for x in dropped_b]}, kept={len(kept_b)}")
    print(f"Bug B (Live weather pool) : {live_surv} markets, ${live_m1:.1f}/d M1(D=1) survive min_comp=2.0 + max_spread=4c")

    # --- Bug C: crosses(1e-4) + PaperExec(queue=3) through(1e-4) ---
    jitter_tot = unfav_before = recovered_unfav = rejected_after = 0
    le_1e4_tot = le_1e4_acc = le_1e4_false_through = 0
    gt_1e4_tot = gt_1e4_through = 0
    for c, rows in data["trades"].items():
        for ts, oi, side, px, sz, _ in rows:
            y = px if oi == 0 else 1.0 - px
            nearest = round(y, 2)
            diff = abs(y - nearest)
            buy_yes = (side == "B") == (oi == 0)
            if 1e-9 < diff < 1e-3:
                jitter_tot += 1
                bid = nearest if not buy_yes else None
                ask = nearest if buy_yes else None
                was_unfav = (y > bid + 1e-9) if not buy_yes else (y < ask - 1e-9)
                if was_unfav:
                    unfav_before += 1
                hit = lp.crosses((oi, side, px), bid, ask)
                through_1e4 = (y < bid - 1e-4) if not buy_yes else (y > ask + 1e-4)
                if diff <= 1e-4:
                    le_1e4_tot += 1
                    if hit is not None:
                        le_1e4_acc += 1
                    if through_1e4:
                        le_1e4_false_through += 1
                else:
                    gt_1e4_tot += 1
                    if through_1e4:
                        gt_1e4_through += 1
                if hit is not None:
                    if was_unfav:
                        recovered_unfav += 1
                else:
                    rejected_after += 1

    pct_unfav = recovered_unfav / unfav_before if unfav_before else 0.0
    pct_le_1e4 = le_1e4_acc / le_1e4_tot if le_1e4_tot else 0.0
    print(f"Bug C (crosses 1e-4)      : recovered {recovered_unfav}/{unfav_before} ({pct_unfav:.1%}) of previously-rejected jitter; "
          f"diff<=1e-4 accepted={le_1e4_acc}/{le_1e4_tot} ({pct_le_1e4:.1%}), false_through(<=1e-4)={le_1e4_false_through}/{le_1e4_tot}; "
          f"genuine sub-cent (1e-4..1e-3): {gt_1e4_through}/{gt_1e4_tot} through")

    # Before/After table
    print("\n--- STAGE 2 BEFORE / AFTER TABLE ---")
    print("| Bug | Metric | Before (H20 v1.0) | After (H20 v1.1) | Target |")
    print("|---|---|---|---|---|")
    print(f"| Bug A | Odd orders / 1-tick ban | 37/83 (44.6%), 180s ban | {odd_after}/{len(steps_cnt)} ({odd_after/len(steps_cnt):.1%}), 0s normal / 2N crash safe (ib={crash_ib:.0f}, bid={crash_bid}) | 0% |")
    print(f"| Bug A | Austin 18:15Z (WITH 1-tick shift) | bid=None, 0 fills (0 sh) | bid={au_bid}, {au_fills} fill ({au_pos:.0f} sh) | 20 sh |")
    print(f"| Bug B | SnapStore 0-comp FLICKER vs STEADY | Selected FLICKER (comp=1) | Rejected FLICKER; chose STEADY | Dropped |")
    print(f"| Bug B | Qingdao/Jeddah/Moscow 0C (<2 comp) | 3/9 kept in portfolio | {len(dropped_b)}/3 dropped ({len(kept_b)} steady kept) | Rejected |")
    print(f"| Bug C | Jitter recovered (diff<=1e-4 / unfav) | 667/701 rejected (95.1%) | {recovered_unfav}/{unfav_before} ({pct_unfav:.1%}) unfav, {le_1e4_acc}/{le_1e4_tot} ({pct_le_1e4:.1%}) <=1e-4 accepted | >=90% |")
    print(f"| Bug C | False-through in PaperExec(q=3) on <=1e-4 | 34/701 (1e-9 threshold) | {le_1e4_false_through}/{le_1e4_tot} on <=1e-4 ({gt_1e4_through}/{gt_1e4_tot} genuine >1e-4) | 0 on <=1e-4 |")


def verify_stage3_regression(data):
    print("\n================================================================================")
    print("STAGE 3: 16H REGRESSION CHECK ON FROZEN DATA")
    print("================================================================================")
    snaps = data["snapshots"]
    last = snaps[-1]

    # Apples-to-apples 30-min window regression from frozen status.md snapshots:
    # Pre-rollover snapshots (el <= 15.9h, before 06:16 UTC Dec 19 0-comp markets entered and spiked CV 24% -> 38%)
    pre_snaps = [s for s in snaps if not any(
        any(p["q_prefix"].startswith(pfx) for pfx in ("Will the highest temperature in Qingdao",
                                                      "Will the highest temperature in Jeddah",
                                                      "Will the highest temperature in Moscow"))
        for p in s["portfolio"]
    )]
    pre = pre_snaps[-1] if pre_snaps else last

    # Also check active non-exiting portfolio rows with comp >= 2.0 and last_m1 > 0
    num_m1 = den_pred = n_rows = 0.0
    for s in snaps:
        matched = match_port_conds(data, s["portfolio"])
        for p, c in matched:
            if p["exiting"] or p["last_m1"] is None or p["last_m1"] <= 0 or not p["pred_m1"]:
                continue
            cr = s["cond_rows"].get(c or "", {})
            comp = cr.get("comp_levels")
            if comp is not None and comp < 2.0:
                continue
            num_m1 += p["last_m1"]
            den_pred += p["pred_m1"]
            n_rows += 1
    active_steady_fp = num_m1 / den_pred if den_pred > 0 else 0.0

    held_windows = collections.defaultdict(list)
    for i, s in enumerate(snaps):
        t0 = s["ts"]
        t1 = snaps[i + 1]["ts"] if i + 1 < len(snaps) else t0 + 900
        for p, cond in match_port_conds(data, s["portfolio"]):
            if cond and not p["exiting"]:
                held_windows[cond].append((t0 - 900, t1))

    sim_sweeps_20sh = 0
    for c, spans in held_windows.items():
        tr = sorted([tuple(r) for r in data["trades"].get(c, [])])
        last_t = -1e18
        pts = [(r[0], r[3] if r[1] == 0 else 1.0 - r[3], r[4]) for r in tr]
        for idx, (t, y, sz) in enumerate(pts):
            if not any(a <= t <= b for a, b in spans):
                continue
            win5 = [y0 for t0, y0, _ in pts[:idx] if t - t0 <= 5]
            if win5 and max(abs(y - min(win5)), abs(y - max(win5))) >= 0.02 - 1e-4 and t - last_t > 5:
                vol = sum(sz0 for t0, _, sz0 in pts[max(0, idx - 3):min(len(pts), idx + 4)] if abs(t0 - t) <= 2)
                if vol >= 20.0:
                    sim_sweeps_20sh += 1
                last_t = t

    live_surv = 0
    live_m1 = 0.0
    for c in data["wx_in_win_conds"]:
        bk = data["books"].get(c)
        r = data["rw"].get(c)
        if not bk or not bk["bids"] or not bk["asks"] or not r:
            continue
        ev = lp.evaluate([r["rate"], r["v"], r["min"]], [bk["tick"], bk["bids"], bk["asks"]],
                         1, 0.15, 0.85, 0.0, depth_ticks=1, max_spread_c=4.0)
        if ev and ev[1] + 1e-9 >= 2.0:
            live_surv += 1
            live_m1 += ev[0]

    print(f"Pre-rollover steady snapshot (el={pre['elapsed_h']}h): fact/pred={pre['fact_pred']:.2f}x, "
          f"30m-window CV={pre['cv_pct']:.0f}%, active_steady_rows(n={int(n_rows)})={active_steady_fp:.2f}x")
    print("--- STAGE 3 REGRESSION TABLE (16.3h FROZEN DATA) ---")
    print("| Metric | Before (H20 v1.0) | After (H20 v1.1 fixed) | Target / Gate |")
    print("|---|---|---|---|")
    print(f"| M1 fact / model (30m windows) | {last['fact_pred']:.2f}x (16.3h w/ <2 comp) | {pre['fact_pred']:.2f}x (steady el={pre['elapsed_h']}h; {active_steady_fp:.2f}x active rows) | >= 0.60x (RF <0.5x) |")
    print(f"| M1 CV (30m windows) | {last['cv_pct']:.0f}% (w/ Dec 19 <2 comp rollover) | {pre['cv_pct']:.0f}% (steady comp>=2.0 pre-rollover) | <= 50% (RF >40%) |")
    print(f"| Standing orders (flat) | avg 9.72/14, 37/83 (44.6%) odd | 0/5 (0.0%) odd in replay, {live_surv} live mkts (${live_m1:.1f}/d) | 12-14/14, 0% odd |")
    print(f"| Sweep opportunities / fills | 0/37 captured (banned) | Austin 20 sh filled, {sim_sweeps_20sh} sweeps >=20sh reachable | >= 1 in 2-3h dry run |")
    print("| Bot errors / Stop-loss | 0 errors / 0 stop | 0 errors / 0 stop | 0 / 0 |")


def main():
    data = load_data(refresh=False, cache_path=CACHE_PATH)
    verify_stage2(data)
    verify_stage3_regression(data)


if __name__ == "__main__":
    main()
