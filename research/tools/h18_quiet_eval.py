"""H18 walk-forward & live portfolio check: strictly out-of-sample (Days -10..-3 selection -> last 72h test)
plus current phase16 selection preview. Public API only, no keys.

usage: python3 research/tools/h18_quiet_eval.py
"""
import concurrent.futures
import gzip
import json
import os
import sys
import time
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from polybot import lp  # noqa: E402

H = {"User-Agent": "research-client/1.0", "Accept-Encoding": "gzip"}


def _get(url):
    for i in range(3):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=H), timeout=15) as r:
                raw = r.read()
                return json.loads(gzip.decompress(raw) if raw[:2] == b"\x1f\x8b" else raw)
        except Exception:
            time.sleep(0.5 * (i + 1))
    return None


def _sim_72h(trades, N, mid_now, q_ahead=0.0, stop_usd=4.0):
    pos, cash, fills, stopped = 0.0, 0.0, 0, False
    for _, py, sz, sy in trades:
        if stopped:
            break
        eff = max(0.0, sz - q_ahead)
        if eff <= 1e-6:
            continue
        if sy == "B" and pos > -N + 1e-6:
            qf = min(eff, N + pos)
            pos -= qf; cash += qf * py; fills += 1
        elif sy == "S" and pos < N - 1e-6:
            qf = min(eff, N - pos)
            pos += qf; cash -= qf * py; fills += 1
        if cash + pos * py < -stop_usd:
            cash += pos * (py - (0.02 if pos > 0 else -0.02))
            pos = 0.0; stopped = True
    return (cash + pos * mid_now) / 3.0, fills, stopped


def main():
    cfg = lp.phase16_config()
    rw = lp.rewards_config()
    cands = [(c, r) for c, r in rw.items() if float(r["min"]) <= 50 and float(r["rate"]) >= cfg.min_rate_usd]
    cands.sort(key=lambda kv: -float(kv[1]["rate"]) / max(cfg.size_floor, float(kv[1]["min"])))
    top_conds = [c for c, _ in cands[:400]]
    meta = lp.gamma_markets(top_conds)
    toks = [json.loads(meta[c]["clobTokenIds"])[0] for c in top_conds if c in meta and meta[c].get("clobTokenIds")]
    bks = lp.books(toks)
    now = time.time()
    skip = {x.strip() for x in cfg.skip_topics.split(",") if x.strip()}
    elig = []
    for c in top_conds:
        m = meta.get(c)
        if not m or not m.get("clobTokenIds"):
            continue
        ev = (m.get("events") or [{}])[0]
        q = m.get("question") or ""
        if lp.market_category(f"{q} {ev.get('title') or ''}") in skip:
            continue
        try:
            age_d = (now - lp._ts(m["createdAt"])) / 86400 if m.get("createdAt") else 0.0
            hl = (lp._ts(m["endDate"]) - now) / 3600 if m.get("endDate") else 9999.0
        except Exception:
            continue
        if age_d < cfg.rank_min_age_days or hl < cfg.min_hours_left:
            continue
        b = bks.get(json.loads(m["clobTokenIds"])[0])
        if not b or not b[0] or not b[1]:
            continue
        bids, asks, _ = b
        bb, ba = bids[0][0], asks[0][0]
        mid = (bb + ba) / 2
        if not (cfg.mid_lo <= mid <= cfg.mid_hi):
            continue
        r = rw[c]
        if (ba - bb) / 2 >= float(r["v"]) / 100.0 - 1e-9:
            continue
        N = max(float(r["min"]), cfg.size_floor)
        m1 = float(r["rate"]) * lp.m1_fraction(bids, asks, bb, ba, N, float(r["v"]), float(r["min"]))
        cap = N * (bb + (1.0 - ba))
        if m1 < 1.0 or cap <= 0 or cap > cfg.max_market_cap:
            continue
        elig.append({"c": c, "ev": str(ev.get("id") or c), "q": q, "m1": m1, "cap": cap, "mid": mid,
                     "N": N, "db": bids[0][1], "da": asks[0][1]})

    def fetch_t(x):
        d = _get("https://data-api.polymarket.com/v2/trades?" + urllib.parse.urlencode(
            {"condition": x["c"], "taker_only": "true", "limit": 500}))
        return x, (d.get("data") if d else [])

    rows = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
        for x, trs in pool.map(fetch_t, elig):
            pts = sorted((float(t["timestamp"]),
                          float(t["price"]) if t["outcome_index"] == 0 else 1.0 - float(t["price"]),
                          float(t["size"]),
                          t["side"][0] if t["outcome_index"] == 0 else ("S" if t["side"][0] == "B" else "B"))
                         for t in trs)
            t_split, t_start = now - 3 * 86400, now - 10 * 86400
            tr_train = [p for p in pts if t_start <= p[0] < t_split]
            tr_test = [p for p in pts if p[0] >= t_split]
            trunc = len(pts) >= 490 and pts[0][0] > t_start
            tpd_tr = len(tr_train) / 7.0 if not trunc else 999.0
            ps_tr = [p[1] for p in tr_train]
            rng_tr = (max(ps_tr) - min(ps_tr)) if len(ps_tr) >= 2 else 0.0
            wc_d, _, wc_st = _sim_72h(tr_test, x["N"], x["mid"], 0.0, cfg.market_loss_usd)
            bq_d, _, _ = _sim_72h(tr_test, x["N"], x["mid"], min(x["db"], x["da"]), cfg.market_loss_usd)
            rows.append({**x, "tpd_tr": tpd_tr, "rng_tr": rng_tr, "wc_d": wc_d, "bq_d": bq_d, "wc_st": wc_st})

    flt = [r for r in rows if r["tpd_tr"] <= cfg.max_trades_day and r["rng_tr"] <= cfg.max_price_range]
    alloc_in = [{"cond": r["c"], "event": r["ev"], "m1_usd_day": r["m1"], "quote_cap": r["cap"],
                 "m1_k": [r["m1"]], "cap_k": [r["cap"]], "k": 1} for r in flt]
    chosen = lp.allocate(alloc_in, cfg.quote_budget_usd, cfg.kmax, cfg.markets_max, cfg.max_share, cfg.event_markets_max)
    by_c = {r["c"]: r for r in flt}
    port = [by_c[x["cond"]] for x in chosen]
    m1_s = sum(r["m1"] for r in port)
    cap_s = sum(r["cap"] for r in port)
    wc_s = sum(r["wc_d"] for r in port)
    bq_s = sum(r["bq_d"] for r in port)
    top_sh = max((r["m1"] / m1_s for r in port), default=0.0) if m1_s else 0.0
    print(f"H18 OOS (Train -10..-3d -> Test last 72h): elig={len(flt)}/{len(rows)}, picked={len(port)}, cap=${cap_s:.1f}, top={top_sh:.0%}")
    print(f"  Spot M1=${m1_s:.2f}/d (0.45x=${0.45 * m1_s:.2f}/d) | OOS WC=${wc_s:+.2f}/d | OOS BQ=${bq_s:+.2f}/d")
    print(f"  Net(0.45x M1, WC)=${0.45 * m1_s + wc_s:+.2f}/d | Net(0.45x M1, BQ)=${0.45 * m1_s + bq_s:+.2f}/d")
    for r in port:
        print(f"  - M1=${r['m1']:5.2f} cap=${r['cap']:4.1f} WC=${r['wc_d']:+5.2f} BQ=${r['bq_d']:+5.2f} | {r['q'][:60]}")


if __name__ == "__main__":
    main()
