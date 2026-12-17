"""Stage 1 — Reproduce H20 v1.0 bugs on frozen real data from the 16h paper run (NO FIXES APPLIED).

Usage:
    python3 research/tools/repro_h20_bugs.py            # uses cached /tmp/h20_v1_1_real_data.json if present
    python3 research/tools/repro_h20_bugs.py --refresh  # pulls polybot-reports & refreshes live Polymarket data
"""
import argparse
import asyncio
import collections
import concurrent.futures
import datetime
import json
import math
import os
import re
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from polybot import lp, wxfair  # noqa: E402

CACHE_PATH = "/tmp/h20_v1_1_real_data.json"
REPORTS_REPO = "/Users/anton/Projects/polybot-reports"
RUN_START_ISO = "2026-12-16T14:46:00Z"
AUSTIN_COND = "0x02202d763517e65af455526e580c48632d000b00000000000000000000000800"


def _iso_ts(s):
    return datetime.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def _parse_status_md(txt, sha, ts_iso):
    if "H20 (D=1): критерии" not in txt or "| Фаза | running" not in txt:
        return None
    fnum = lambda rx, d=None: float(m.group(1)) if (m := re.search(rx, txt)) else d
    inum = lambda rx, d=None: int(m.group(1)) if (m := re.search(rx, txt)) else d

    port = []
    if "## Портфель" in txt:
        sec = txt.split("## Портфель", 1)[1].split("\n## ", 1)[0]
        for line in sec.splitlines():
            if not line.startswith("| ") or line.startswith("| Рынок") or line.startswith("|---") or "… ещё" in line:
                continue
            cols = [x.strip() for x in line.strip("|").split("|")]
            if len(cols) < 7:
                continue
            q_raw = cols[0]
            exiting = q_raw.endswith("(выход)")
            q_pref = q_raw[:-len("(выход)")].strip() if exiting else q_raw
            port.append({
                "q_prefix": q_pref,
                "exiting": exiting,
                "k": int(cols[1]) if cols[1].isdigit() else 1,
                "pred_m1": float(cols[2]) if cols[2] != "—" else None,
                "last_m1": float(cols[3]) if cols[3] != "—" else None,
                "cap": float(cols[4]) if cols[4] != "—" else None,
                "hrs_left": float(cols[5]) if cols[5] != "—" else None,
            })

    cond_rows = {}
    if "## Рынки" in txt:
        sec = txt.split("## Рынки", 1)[1].split("\n## ", 1)[0]
        for line in sec.splitlines():
            m = re.match(r"^\|\s*(0x[0-9a-f]{64})\s*\|\s*([^|]+)\|\s*([^|]+)\|\s*([^|]+)\|\s*(\d+)\s*\|", line)
            if m:
                c, lm, sh, cl, fl = m.groups()
                cond_rows[c] = {
                    "last_m1": None if lm.strip() == "—" else float(lm.strip()),
                    "share24": None if sh.strip() == "—" else sh.strip(),
                    "comp_levels": None if cl.strip() == "—" else float(cl.strip()),
                    "fills": int(fl),
                }

    b_sec = txt.split("## Ветка B", 1)[1].split("\n## ", 1)[0] if "## Ветка B" in txt else ""
    b_m1 = float(m.group(1)) if (m := re.search(r"M1 \$([0-9.]+)/день", b_sec)) else None
    b_err = int(m.group(1)) if (m := re.search(r"ошибок бота (\d+)", b_sec)) else 0
    b_fills = float(m.group(1)) if (m := re.search(r"входы ([0-9.]+)/день", b_sec)) else 0.0

    return {
        "sha": sha,
        "ts_iso": ts_iso,
        "ts": _iso_ts(ts_iso),
        "elapsed_h": fnum(r"прошло ([0-9.]+) ч из 48"),
        "orders": inum(r"\| Ордеров стоит \| (\d+) \|"),
        "m1_now": fnum(r"\| M1 сейчас \(модель награды\) \| \$([0-9.]+)/день \|"),
        "m1_avg": fnum(r"30-минутных окон: \d+; M1 портфеля \$([0-9.]+)/день"),
        "m1_per100": fnum(r"на \$100 котировок \$([0-9.]+)/день"),
        "cv_pct": fnum(r"; CV (\d+)%"),
        "fact_pred": fnum(r"факт / прогноз ([0-9.]+)"),
        "avg_cap": fnum(r"котировки в среднем \$(\d+)"),
        "avail": inum(r"доступно без бюджета: рынков (\d+)"),
        "places": inum(r"из (\d+) \(критерий 0\)"),
        "fills": inum(r"- исполнений (\d+),", 0),
        "errors": inum(r"запусков процесса \d+; ошибок (\d+)", 0),
        "b_m1": b_m1,
        "b_fills_day": b_fills,
        "b_errors": b_err,
        "portfolio": port,
        "cond_rows": cond_rows,
    }


def fetch_and_freeze(cache_path=CACHE_PATH):
    try:
        subprocess.run(["git", "-C", REPORTS_REPO, "pull", "--ff-only"], check=False, capture_output=True, text=True)
    except Exception:
        pass
    lines = subprocess.check_output(
        ["git", "-C", REPORTS_REPO, "log", "--since=2026-12-16 14:40:00Z", "--reverse", "--format=%H %cI"],
        text=True,
    ).strip().splitlines()
    snaps = []
    status_conds = set()
    for line in lines:
        sha, dt = line.split()
        txt = subprocess.check_output(["git", "-C", REPORTS_REPO, "show", f"{sha}:status.md"], text=True)
        parsed = _parse_status_md(txt, sha, dt)
        if parsed is not None:
            snaps.append(parsed)
            status_conds.update(parsed["cond_rows"].keys())

    t_start = _iso_ts(RUN_START_ISO)
    t_end = snaps[-1]["ts"]
    now = t_end

    rw = lp.rewards_config()
    wx_rw = {c: r for c, r in rw.items() if r["rate"] >= 10.0 and r["v"] > 0 and r["min"] <= 200.0}
    fetch_conds = sorted(set(wx_rw) | status_conds)
    gm = lp.gamma_markets(fetch_conds)

    cfg20 = lp.phase20_config()
    wx_in_win = {}
    for c, m in gm.items():
        q = m.get("question") or ""
        if c not in wx_rw or not m.get("active") or m.get("closed") or not m.get("acceptingOrders"):
            continue
        ok, _, where = lp.wx_allowed(cfg20, q, now)
        if ok and where == "in":
            wx_in_win[c] = m

    toks = {}
    for c in set(wx_in_win) | status_conds:
        m = gm.get(c)
        if m and m.get("clobTokenIds"):
            toks[c] = json.loads(m["clobTokenIds"])[0]
    bks = lp.books(list(set(toks.values())))
    books_by_cond = {}
    for c, tok in toks.items():
        if tok in bks:
            bids, asks, tick = bks[tok]
            books_by_cond[c] = {"bids": bids[:20], "asks": asks[:20], "tick": tick}

    def _tr(c):
        try:
            return c, lp.taker_trades(c, limit=500)
        except Exception:
            return c, []

    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        tr_raw = dict(pool.map(_tr, sorted(status_conds)))

    trades = {c: [list(r) for r in rows if t_start <= r[0] <= t_end] for c, rows in tr_raw.items()}
    meta_slim = {
        c: {
            "question": m.get("question"),
            "endDate": m.get("endDate"),
            "createdAt": m.get("createdAt") or m.get("startDate"),
            "event": str((m.get("events") or [{}])[0].get("id") or c),
            "clobTokenIds": m.get("clobTokenIds"),
            "active": bool(m.get("active")) and not m.get("closed") and bool(m.get("acceptingOrders")),
        }
        for c, m in gm.items()
    }
    data = {
        "run_start_iso": RUN_START_ISO,
        "run_start_ts": t_start,
        "captured_iso": snaps[-1]["ts_iso"],
        "captured_ts": t_end,
        "snapshots": snaps,
        "status_conds": sorted(status_conds),
        "wx_in_win_conds": sorted(wx_in_win),
        "rw": {c: rw[c] for c in set(wx_rw) | status_conds if c in rw},
        "meta": meta_slim,
        "books": books_by_cond,
        "trades": trades,
    }
    with open(cache_path, "w") as f:
        json.dump(data, f)
    return data


def load_data(refresh=False, cache_path=CACHE_PATH):
    if not refresh and os.path.exists(cache_path):
        with open(cache_path) as f:
            return json.load(f)
    return fetch_and_freeze(cache_path)


def match_port_conds(data, port_rows):
    meta = data["meta"]
    out = []
    for p in port_rows:
        pref = p["q_prefix"].lower()
        matches = [c for c in data["status_conds"] if (meta.get(c, {}).get("question") or "").lower().startswith(pref)]
        if not matches:
            matches = [c for c, m in meta.items() if (m.get("question") or "").lower().startswith(pref)]
        if len(matches) > 1 and p.get("hrs_left") is not None:
            t_end_target = data["captured_ts"] + p["hrs_left"] * 3600
            matches.sort(key=lambda c: abs(lp._ts(meta[c]["endDate"]) - t_end_target) if meta[c].get("endDate") else 1e18)
        out.append((p, matches[0] if matches else None))
    return out


def repro_bug_a(data):
    snaps = data["snapshots"]
    ords = [s["orders"] for s in snaps if s["orders"] is not None]
    odd = [x for x in ords if x % 2 == 1]
    hist = dict(sorted(collections.Counter(ords).items()))
    print("================================================================================")
    print("BUG A: pos_hard_mult=1.5 + inflight_s=180s BANS SIDE ON EVERY 1-TICK MOVE")
    print("================================================================================")
    print(f"Phase 20 running snapshots: {len(snaps)} ({snaps[0]['ts_iso']} .. {snaps[-1]['ts_iso']})")
    print(f"Standing orders histogram : {hist}")
    print(f"Odd standing orders count : {len(odd)}/{len(ords)} ({len(odd)/len(ords):.1%}) -> [min={min(ords)}, med={sorted(ords)[len(ords)//2]}, avg={sum(ords)/len(ords):.2f}, max={max(ords)}]")

    # Replay LPTest.step() with unmodified phase20_config on a 1-tick book move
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
        o0 = {k: (None if v is None else v[1]) for k, v in t.st["M1"].orders.items()}
        cur_bk["bk"] = ([(0.49, 50.0)], [(0.50, 50.0)], 0.01)  # 1-tick bid shift
        res = {}
        for dt in (5, 60, 179, 186):
            clk[0] = 1797440000.0 + dt
            await t.step(clk[0], cfgs)
            o = t.st["M1"].orders
            ib, ia = t.st["M1"].inflight_sizes(clk[0], cfg.inflight_s)
            res[dt] = (sum(1 for v in o.values() if v), o["bid"][1] if o["bid"] else None, o["ask"][1] if o["ask"] else None, ib)
        return o0, res

    o0, res = asyncio.run(sim_move())
    j.close()
    print(f"LPTest 1-tick move repro  : t=0s orders={o0}; at t=5s {res[5]}, t=60s {res[60]}, t=179s {res[179]}, t=186s {res[186]}")

    # Real Austin 18:15:27Z sweep replay
    au_tr = sorted([tuple(r) for r in data["trades"].get(AUSTIN_COND, [])])
    sw = [r for r in au_tr if abs(r[0] - 1797444927) <= 2]
    print(f"Austin 18:15:27Z real sweep ({len(sw)} trades):")
    for ts, oi, side, px, sz, _ in sw:
        y = px if oi == 0 else 1.0 - px
        print(f"    {'BUY ' if (side=='B')==(oi==0) else 'SELL'} {sz:6.1f} @ y={y:.4f} (oi={oi} side={side} px={px})")
    t_sw = sw[0][0] if sw else 1797444927

    def run_austin_sweep(prior_shift):
        d = tempfile.mkdtemp()
        c = [t_sw - 40.0]
        bks = {"YAU": ([(0.37, 100.0), (0.36, 50.0), (0.35, 50.0)], [(0.39, 100.0)], 0.01)}
        cfg_a = lp.phase20_config(lp_dir=d, poll_s=0.0, sample_s=0.0, fill_cooldown_s=0.0, vol_risk_usd=0.0, fills_every_s=0.0)
        ex_a = lp.PaperExec(trades_fn=lambda _: [r for r in au_tr if r[0] <= c[0]], every_s=0.0, lifetime=1, queue=cfg_a.paper_queue, clock=lambda: c[0])
        ex_a.since = t_sw - 5
        ja = lp.Journal(os.path.join(d, "p.jsonl"), clock=lambda: c[0])
        ma = {"cond": AUSTIN_COND, "yes": "YAU", "no": "NAU", "N": 20.0, "v": 4.5, "min": 20.0, "rate": 20.0,
              "tick": 0.01, "mid": 0.38, "quote_cap": 20.0, "q": "Will the highest temperature in Austin be between 66-67°F on December 18?"}
        ta = lp.LPTest(cfg_a, ex_a, ja, [ma], books_fn=lambda ts: {"YAU": bks["YAU"]}, log=lambda *a: None, clock=lambda: c[0])
        cf = {AUSTIN_COND: {"v": 4.5, "min": 20.0, "rate": 20.0}}

        async def go():
            await ta.step(c[0], cf)
            if prior_shift:
                # Was 0.36/0.39 -> shifted up 1 tick to 0.37/0.39 30s before sweep (puts bid in 180s inflight ban!)
                c[0] = t_sw - 35.0
                bks["YAU"] = ([(0.38, 100.0), (0.37, 100.0), (0.36, 50.0)], [(0.40, 100.0)], 0.01)
                await ta.step(c[0], cf)
                c[0] = t_sw - 30.0
                bks["YAU"] = ([(0.37, 100.0), (0.36, 50.0), (0.35, 50.0)], [(0.39, 100.0)], 0.01)
                await ta.step(c[0], cf)
            resting_bid = ta.st[AUSTIN_COND].orders["bid"]
            c[0] = t_sw + 20.0
            await ta.step(c[0], cf)
            fills_ev = [e for e in lp.load_events(d, "p") if e["event"] == "fill"]
            return resting_bid[1] if resting_bid else None, ta.st[AUSTIN_COND].pos(), len(fills_ev)

        res = asyncio.run(go())
        ja.close()
        return res

    r_no_ban = run_austin_sweep(prior_shift=False)
    r_ban = run_austin_sweep(prior_shift=True)
    print(f"Austin replay NO ban      : bid={r_no_ban[0]}, fills={r_no_ban[2]}, pos={r_no_ban[1]:.1f} contracts")
    print(f"Austin replay WITH 1-tick : bid={r_ban[0]} (BANNED!), fills={r_ban[2]}, pos={r_ban[1]:.1f} contracts")

    # Also count >=2c 5s sweeps across all actively held portfolio windows
    held_windows = collections.defaultdict(list)
    meta = data["meta"]
    for i, s in enumerate(snaps):
        t0 = s["ts"]
        t1 = snaps[i + 1]["ts"] if i + 1 < len(snaps) else t0 + 900
        for p, cond in match_port_conds(data, s["portfolio"]):
            if cond and not p["exiting"]:
                held_windows[cond].append((t0 - 900, t1))
    held_sweeps = 0
    for c, spans in held_windows.items():
        tr = sorted([tuple(r) for r in data["trades"].get(c, [])])
        ys_ts = [(r[0], r[3] if r[1] == 0 else 1.0 - r[3]) for r in tr]
        last_t = -1e18
        for k, (t, y) in enumerate(ys_ts):
            if not any(a <= t <= b for a, b in spans):
                continue
            win5 = [y0 for t0, y0 in ys_ts[:k] if t - t0 <= 5]
            if win5 and max(abs(y - min(win5)), abs(y - max(win5))) >= 0.02 - 1e-4 and t - last_t > 5:
                held_sweeps += 1
                last_t = t
    print(f"Active-portfolio >=2c/5s sweeps during exact held windows: {held_sweeps} (VPS captured 0!)")


def repro_bug_b(data):
    print("\n================================================================================")
    print("BUG B: min_comp_levels=0.0 LETS IN 0-COMP FLICKERING MARKETS THAT WIDEN TO 10-12c")
    print("================================================================================")
    last = data["snapshots"][-1]
    matched = match_port_conds(data, last["portfolio"])
    print(f"Portfolio at {last['ts_iso']} (7 active + exiting):")
    for p, c in matched:
        bk = data["books"].get(c)
        r = data["rw"].get(c, {})
        cr = last["cond_rows"].get(c, {})
        if not bk or not bk["bids"] or not bk["asks"]:
            print(f"  {p['q_prefix'][:44]:44s} | status_pred=${p['pred_m1']:.2f} last=${p['last_m1']:.2f} comp={cr.get('comp_levels')} | EMPTY BOOK")
            continue
        bids, asks, tick = bk["bids"], bk["asks"], bk["tick"]
        sp_c = round((asks[0][0] - bids[0][0]) * 100, 1)
        mid = (bids[0][0] + asks[0][0]) / 2
        cl = lp.comp_levels(bids, asks, mid, r.get("v", 4.5), r.get("min", 20.0))
        b_ok = lp.targets(bids, asks, tick, r.get("v", 4.5), 0.0, 1.0, depth_ticks=1, max_spread_c=3.0)[0] is not None
        print(f"  {p['q_prefix'][:44]:44s} | pred=${p['pred_m1']:.2f} last={p['last_m1']} st_comp={cr.get('comp_levels')} | live_sp={sp_c:2.0f}c live_comp={cl} D1_sp<=3={b_ok}")

    # Real SnapStore.rank() repro of min_comp_levels=0.0 selecting FLICKERING 0-comp market over STEADY 4-comp market
    d = tempfile.mkdtemp()
    cfg = lp.phase20_config(lp_dir=d, quote_budget_usd=30.0)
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
        # Snapshot 0: 0-comp tight 2c flash; Snapshot 1: still 0-comp tight 2c right before selection (or 1 comp)
        flicker = ([(0.49, 5.0)], [(0.51, 5.0)], 0.01) if step_i[0] == 0 else ([(0.49, 20.0)], [(0.51, 20.0)], 0.01)
        return {"YF": flicker, "YS": steady}

    st = lp.SnapStore(cfg, log=lambda *a: None, clock=lambda: t0 + step_i[0] * 1800,
                      rewards_fn=lambda: rw_s, books_fn=bks_s, gamma_fn=lambda _: gm_s)
    st.take(t0)
    step_i[0] = 1
    st.take(t0 + 1800)
    chosen, _ = st.rank(t0 + 1800)
    print(f"SnapStore.rank (phase20 min_comp=0) chose: {[(m['cond'], m['comp_levels_median'], round(m['m1_usd_day'], 2)) for m in chosen]}")

    # Live universe grid across all frozen wx_in_win markets
    print("Live [-72h, -24h] weather universe (rate >= $10) grid: (markets, total M1(D=1) $/day):")
    header = "  min_comp \\ sp_c |   sp<=3c      |   sp<=4c      |   sp<=5c      |   sp<=6c      |   no cap"
    print(header)
    for mc in (0.0, 1.0, 2.0, 3.0):
        cells = []
        for sp in (3.0, 4.0, 5.0, 6.0, 0.0):
            cnt, tot_m1 = 0, 0.0
            for c in data["wx_in_win_conds"]:
                bk = data["books"].get(c)
                r = data["rw"].get(c)
                if not bk or not bk["bids"] or not bk["asks"] or not r:
                    continue
                ev = lp.evaluate([r["rate"], r["v"], r["min"]], [bk["tick"], bk["bids"], bk["asks"]],
                                 1, 0.15, 0.85, 0.0, depth_ticks=1, max_spread_c=sp)
                if ev and ev[1] + 1e-9 >= mc:
                    cnt += 1
                    tot_m1 += ev[0]
            cells.append(f"{cnt:2d} (${tot_m1:6.1f})")
        print(f"      {mc:4.1f}        | " + " | ".join(cells))


def repro_bug_c(data):
    print("\n================================================================================")
    print("BUG C: crosses() 1e-9 TOLERANCE vs POLYMARKET USDC ROUNDING JITTER")
    print("================================================================================")
    tot = exact = jitter = genuine_subcent = 0
    rejected_unfav = through_false_fav = jitter_le_1e4 = 0
    samples = []
    for c, rows in data["trades"].items():
        for ts, oi, side, px, sz, _ in rows:
            tot += 1
            y = px if oi == 0 else 1.0 - px
            nearest = round(y, 2)
            diff = abs(y - nearest)
            buy_yes = (side == "B") == (oi == 0)
            if diff <= 1e-9:
                exact += 1
            elif diff < 1e-3:
                jitter += 1
                if diff <= 1e-4:
                    jitter_le_1e4 += 1
                bid = nearest if not buy_yes else None
                ask = nearest if buy_yes else None
                hit = lp.crosses((oi, side, px), bid, ask)
                if hit is None:
                    rejected_unfav += 1
                    if len(samples) < 10:
                        samples.append((c[:12], oi, side, px, y, nearest, diff, sz))
                else:
                    # Favorable rounding direction makes unmodified through_1e9 trigger!
                    through_1e9 = (y < bid - 1e-9) if not buy_yes else (y > ask + 1e-9)
                    if through_1e9:
                        through_false_fav += 1
            else:
                genuine_subcent += 1
    print(f"Total trades (52 mkts, 16h)     : {tot}")
    print(f"Exact cent (diff <= 1e-9)       : {exact} ({exact/tot:.1%})")
    print(f"USDC jitter (1e-9 < diff < 1e-3): {jitter} ({jitter/tot:.1%}) [with diff <= 1e-4: {jitter_le_1e4}/{jitter}]")
    print(f"Genuine sub-cent (>= 0.1c)      : {genuine_subcent} ({genuine_subcent/tot:.1%})")
    print(f"Jitter REJECTED by crosses(1e-9): {rejected_unfav}/{jitter} ({rejected_unfav/jitter:.1%} of jitter, {rejected_unfav/tot:.1%} of all trades)")
    print(f"Jitter FALSE-THROUGH in q=3     : {through_false_fav}/{jitter} (queue=3 gives ahead=0 on exact-cent touch)")
    print("Concrete rejected examples:")
    for c, oi, side, px, y, nr, diff, sz in samples:
        print(f"  {c} oi={oi} side={side} px={px:.10f} -> y={y:.10f} vs touch {nr:.2f} (diff={diff:.2e}, sz={sz:.1f}) -> None")


def check_hidden_and_baseline(data):
    print("\n================================================================================")
    print("EXTRA CHECKS & STAGE 3 BASELINE ('BEFORE')")
    print("================================================================================")
    # Check same-second split bursts & vol_risk_usd sigma_1h
    split_bursts = total_bursts = high_vol_mkts = 0
    for c, rows in data["trades"].items():
        by_key = collections.defaultdict(list)
        for ts, oi, side, px, sz, _ in rows:
            y = px if oi == 0 else 1.0 - px
            by_key[(ts, round(y, 2), (side == "B") == (oi == 0))].append(sz)
        for szs in by_key.values():
            if len(szs) >= 2:
                total_bursts += 1
                if max(szs) < 20.0 <= sum(szs):
                    split_bursts += 1
        # rough 1h price swing check
        pts = sorted((r[0], r[3] if r[1] == 0 else 1.0 - r[3]) for r in rows)
        for i, (t1, y1) in enumerate(pts):
            w = [y0 for t0, y0 in pts[:i+1] if t1 - t0 <= 3600]
            if w and max(w) - min(w) > 0.25:
                high_vol_mkts += 1
                break
    print(f"Same-second/price bursts with max(sz)<20<=sum(sz): {split_bursts}/{total_bursts}")
    print(f"Markets ever swinging >25c in 1h (vol_risk check): {high_vol_mkts}/{len(data['trades'])}")
    last = data["snapshots"][-1]
    ords = [s["orders"] for s in data["snapshots"] if s["orders"] is not None]
    odd = sum(1 for x in ords if x % 2 == 1)
    print(f"Stage 3 Baseline ({last['ts_iso']}, {last['elapsed_h']}h):")
    print(f"  M1 avg=${last['m1_avg']:.2f}/d, M1/$100=${last['m1_per100']:.2f}, fact/pred={last['fact_pred']:.2f}x, "
          f"CV={last['cv_pct']:.0f}%, avg_cap=${last['avg_cap']:.0f}, fills={last['fills']}, errors={last['errors']}, "
          f"odd_orders={odd}/{len(ords)} ({odd/len(ords):.1%}), avg_orders={sum(ords)/len(ords):.2f}/14")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--refresh", action="store_true")
    args = ap.parse_args()
    data = load_data(refresh=args.refresh)
    repro_bug_a(data)
    repro_bug_b(data)
    repro_bug_c(data)
    check_hidden_and_baseline(data)


if __name__ == "__main__":
    main()
