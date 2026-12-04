"""Phase 2 of the liquidity-rewards test (polybot/lp.py, research/PREREG_PHASE2.md): rolling selection, snapshot
store, rebalancing, exits before the end, paper rebates and closing costs, the phase 2 report."""
import asyncio
import gzip
import importlib.util
import json
import os
import tempfile
import time
import types
import unittest
from decimal import Decimal
from unittest import mock

from polybot import lp

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ISO = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
NOW = 1_800_000_000.0


def book(bid=0.48, ask=0.52, size=100.0, tick=0.01):
    return [tick, [[bid, size], [round(bid - tick, 4), size]], [[ask, size], [round(ask + tick, 4), size]]]


def meta(c, end_h=72.0, fee_type="weather_fees", q=None, event=None, created_h=-48.0, game=False, active=True):
    return {"question": q or f"Will the high in city {c} be 20C?", "event": event or f"E{c}", "token": f"Y{c}",
            "no": f"N{c}", "fee_type": fee_type, "fee_rate": 0.05, "rebate_rate": 0.25, "created": ISO(NOW + created_h * 3600),
            "end": ISO(NOW + end_h * 3600), "neg_risk": False, "game": game, "active": active}


def mk(cond="C1", N=20.0, k=1, end_h=72.0, rate=10.0, quote_cap=20.0, **kw):
    m = {"cond": cond, "yes": f"Y{cond}", "no": f"N{cond}", "N": N, "k": k, "v": 4.5, "min": N / k, "rate": rate,
         "tick": 0.01, "q": f"market {cond}", "end": ISO(NOW + end_h * 3600), "fee_rate": 0.05, "rebate_rate": 0.25,
         "quote_cap": quote_cap, "m1_usd_day": 1.0}
    m.update(kw)
    return m


class Clock:
    def __init__(self, t=NOW):
        self.t = t

    def __call__(self):
        return self.t


class SharedFunctionsTest(unittest.TestCase):
    def test_evaluate_joins_best_prices(self):
        rate, frac_book = 10.0, book()
        m1, comp, cap = lp.evaluate([rate, 4.5, 20.0], frac_book, 1)
        bids, asks = frac_book[1], frac_book[2]
        self.assertAlmostEqual(m1, rate * lp.m1_fraction(bids, asks, 0.48, 0.52, 20.0, 4.5, 20.0))
        self.assertEqual(comp, lp.comp_levels(bids, asks, 0.5, 4.5, 20.0))
        self.assertAlmostEqual(cap, 20.0 * (0.48 + 1 - 0.52))
        m1_3, _, cap3 = lp.evaluate([rate, 4.5, 20.0], frac_book, 3)
        self.assertAlmostEqual(cap3, 3 * cap)
        self.assertGreater(m1_3, m1)

    def test_evaluate_none_outside_zone_or_mid_range(self):
        self.assertIsNone(lp.evaluate([10.0, 4.5, 20.0], book(0.40, 0.60), 1))       # half spread 10 c > v
        self.assertIsNone(lp.evaluate([10.0, 4.5, 20.0], book(0.05, 0.07), 1))       # mid outside [0.15, 0.85]
        self.assertIsNone(lp.evaluate([0.0, 4.5, 20.0], book(), 1))                  # no reward
        self.assertIsNone(lp.evaluate([10.0, 4.5, 20.0], [0.01, [], [[0.5, 10]]], 1))

    def test_eligible_filters(self):
        ok = meta("A")
        self.assertTrue(lp.eligible(ok, NOW))
        self.assertFalse(lp.eligible(dict(ok, game=True), NOW))
        self.assertFalse(lp.eligible(dict(ok, active=False), NOW))
        self.assertFalse(lp.eligible(ok, NOW, exclude=("weather_fees",)))
        self.assertFalse(lp.eligible(dict(ok, question="Will Iran and Israel agree a ceasefire?"), NOW))
        self.assertTrue(lp.eligible(dict(ok, question="Will Iran and Israel agree a ceasefire?"), NOW, topic=False))
        self.assertFalse(lp.eligible(meta("B", end_h=0.5), NOW, min_hours_left=1.0))
        self.assertTrue(lp.eligible(meta("B", end_h=0.5), NOW, min_hours_left=0.0))
        self.assertFalse(lp.eligible(meta("C", created_h=-1), NOW, min_age_days=7))
        self.assertFalse(lp.eligible(dict(ok, end=None), NOW))
        self.assertFalse(lp.eligible(None, NOW))
        self.assertFalse(lp.eligible(ok, NOW, category="politics_fees"))

    def test_snap_rows(self):
        rw = {"A": [10.0, 4.5, 20.0], "B": [10.0, 4.5, 20.0], "C": [5.0, 4.5, 20.0]}
        bk = {"A": book(), "B": book(0.30, 0.50), "C": book()}
        rows = lp.snap_rows(rw, bk, ["A", "B", "D"], 3)
        self.assertEqual(set(rows), {"A"})                 # B outside the zone, C not asked, D has no book
        m1_k, cap_k, comp = rows["A"]
        self.assertEqual(len(m1_k), 3)
        self.assertEqual(len(cap_k), 3)
        self.assertEqual(comp, 4)
        self.assertTrue(cap_k[0] < cap_k[1] < cap_k[2])

    def test_grid_spacing(self):
        es = [{"ts": t} for t in (0, 600, 1795, 3600, 3700, 5400)]
        self.assertEqual([e["ts"] for e in lp.grid(es, 1800)], [0, 1795, 3600, 5400])


class AllocateTest(unittest.TestCase):
    def row(self, c, m1, cap, event=None, kmax=5, conc=0.6):
        # concave M1 in k: each extra unit adds conc of the previous gain
        m1_k, g, tot = [], m1, 0.0
        for _ in range(kmax):
            tot += g; m1_k.append(tot); g *= conc
        return {"cond": c, "event": event or c, "m1_k": m1_k, "cap_k": [cap * (i + 1) for i in range(kmax)]}

    def test_budget_and_kmax(self):
        rows = [self.row("A", 5.0, 10.0), self.row("B", 4.0, 10.0), self.row("C", 1.0, 10.0)]
        out = lp.allocate(rows, 100.0, 5, 40, 0.4)
        self.assertLessEqual(sum(x["quote_cap"] for x in out), 100.0 + 1e-9)
        self.assertTrue(all(1 <= x["k"] <= 5 for x in out))
        self.assertEqual(lp.allocate(rows, 100.0, 1, 40, 1.0)[0]["k"], 1)

    def test_one_market_per_event(self):
        rows = [self.row("A", 5.0, 10.0, event="E"), self.row("B", 4.0, 10.0, event="E"), self.row("C", 3.0, 10.0)]
        out = lp.allocate(rows, 1000.0, 1, 40, 1.0)
        self.assertEqual(sorted(x["cond"] for x in out), ["A", "C"])

    def test_markets_per_event(self):
        rows = [self.row(c, m1, 10.0, event="E") for c, m1 in (("A", 5.0), ("B", 4.0), ("C", 3.0))]
        self.assertEqual(sorted(x["cond"] for x in lp.allocate(rows, 1000.0, 1, 40, 1.0, per_event=2)), ["A", "B"])
        self.assertEqual(len(lp.allocate(rows, 1000.0, 1, 40, 1.0, per_event=0)), 3)    # phase 6: no limit
        self.assertEqual(len(lp.allocate(rows, 1000.0, 3, 40, 1.0, per_event=1)), 1)    # more units, still one market

    def test_capital_share_per_market(self):
        out = lp.allocate([self.row("A", 5.0, 30.0, conc=1.0)], 300.0, 5, 40, 0.4)
        self.assertEqual(out[0]["k"], 4)                   # a fifth unit would put $150 > 40% of $300 in one market
        self.assertAlmostEqual(out[0]["quote_cap"], 120.0)

    def test_m1_share_cut_by_one_unit(self):
        rows = [self.row("A", 10.0, 10.0, conc=0.9)] + [self.row(c, 3.0, 10.0, conc=0.5) for c in "BCD"]
        free = {x["cond"]: x for x in lp.allocate(rows, 150.0, 5, 40, 1.0)}
        capped = {x["cond"]: x for x in lp.allocate(rows, 150.0, 5, 40, 0.4)}
        self.assertIn("A", capped)
        self.assertLess(capped["A"]["k"], free["A"]["k"])
        tot = sum(x["m1_usd_day"] for x in capped.values())
        self.assertLessEqual(capped["A"]["m1_usd_day"] / tot, 0.4 + 1e-9)

    def test_markets_max(self):
        rows = [self.row(c, 5.0 - i * 0.1, 10.0) for i, c in enumerate("ABCDEFG")]
        self.assertLessEqual(len(lp.allocate(rows, 1000.0, 1, 3, 1.0)), 3)


class RankTest(unittest.TestCase):
    def test_median_with_zeros_and_filters(self):
        q = lambda m1, comp: [[m1, m1 * 1.5], [10.0, 20.0], comp]
        snaps = [{"A": q(2.0, 4), "B": q(9.0, 4), "C": q(3.0, 1)},
                 {"A": q(2.0, 4), "C": q(3.0, 1)},
                 {"A": q(2.0, 4), "C": q(3.0, 1)}]
        rows, chosen = lp.rank(snaps, {}, 2, 3.0, 100.0, 40, 1.0)
        self.assertEqual([r["cond"] for r in rows], ["A"])  # B: median M1 0 (quotable once); C: median comp 1 < 3
        self.assertEqual(chosen[0]["cond"], "A")
        self.assertAlmostEqual(rows[0]["quotable_share"], 1.0)

    def test_capital_median_over_quotable_snapshots(self):
        snaps = [{"A": [[2.0], [10.0], 4]}, {"A": [[2.0], [30.0], 4]}, {"A": [[2.0], [20.0], 4]}, {}]
        rows, _ = lp.rank(snaps, {}, 1, 3.0, 100.0, 40, 1.0)
        self.assertAlmostEqual(rows[0]["quote_cap"], 20.0)
        self.assertAlmostEqual(rows[0]["m1_usd_day"], 2.0)    # median of 2, 2, 2, 0

    def test_candidates_limit(self):
        snaps = [{"A": [[2.0], [10.0], 4], "B": [[3.0], [10.0], 4]}]
        rows, _ = lp.rank(snaps, {}, 1, 3.0, 100.0, 40, 1.0, cands=["A"])
        self.assertEqual([r["cond"] for r in rows], ["A"])

    def test_same_choice_as_the_simulator(self):
        spec = importlib.util.spec_from_file_location("lp_levers", os.path.join(ROOT, "research", "tools", "lp_levers.py"))
        L = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(L)
        import random
        rnd = random.Random(5)
        metas, snaps = {}, []
        for i in range(30):
            metas[f"M{i}"] = dict(meta(f"M{i}", event=f"E{i % 22}"), created=ISO(NOW - 30 * 86400), end=ISO(NOW + 30 * 86400))
        for j in range(8):
            rw, bk = {}, {}
            for i in range(30):
                c = f"M{i}"
                if rnd.random() < 0.15:
                    continue
                mn = rnd.choice([10.0, 20.0, 50.0])
                rw[c] = [rnd.uniform(1, 30), rnd.choice([3.5, 4.5]), mn]
                mid = rnd.uniform(0.2, 0.8)
                lv = lambda side: [[round(mid + side * (0.01 + 0.01 * n), 2), rnd.choice([5.0, 20.0, 60.0, 200.0])] for n in range(5)]
                bk[c] = [0.01, lv(-1), lv(+1)]
            snaps.append({"ts": NOW + j * 1800, "rw": rw, "books": bk})
        conf = L.Conf("t", budget=300, alloc="marginal", kmax=5, max_min=200, min_age_days=0, min_days_left=0,
                      exclude=L.TOXIC, markets_max=40, max_share=0.4)
        sim = L.run(conf, metas, snaps, [])
        cands = [c for c, r in snaps[0]["rw"].items() if r[2] <= 200 and L.eligible(metas.get(c), snaps[0]["ts"], conf)]
        rows_by_snap = [lp.snap_rows(s["rw"], s["books"], cands, 5) for s in snaps]
        _, chosen = lp.rank(rows_by_snap, {c: metas[c]["event"] for c in metas}, 5, 3.0, 300.0, 40, 0.4, cands=cands)
        self.assertEqual(sorted(zip(sim["selected"], sim["ks"])), sorted((x["cond"], x["k"]) for x in chosen))
        self.assertAlmostEqual(sim["pred"], sum(x["m1_usd_day"] for x in chosen), places=4)


class ConfigTest(unittest.TestCase):
    def test_phase2_defaults_and_overrides(self):
        old = {k: os.environ.pop(k, None) for k in ("LP_PHASE", "LP_QUOTE_BUDGET_USD", "LP_KMAX")}
        try:
            c = lp.from_env(phase=2)
            self.assertEqual(c.phase, 2)
            self.assertEqual(c.quote_budget_usd, 300.0)
            self.assertEqual(c.capital_usd, 500.0)
            self.assertEqual(c.kmax, 5)
            self.assertEqual((c.exit_improve_ticks, c.inv_fifo, c.paper_lifetime), (0, 0, 0))
            self.assertIn("economics_fees", c.exclude_categories)
            os.environ["LP_PHASE"] = "2"
            os.environ["LP_QUOTE_BUDGET_USD"] = "250"
            self.assertEqual(lp.from_env().quote_budget_usd, 250.0)
            os.environ["LP_PHASE"] = "1"
            c1 = lp.from_env()
            self.assertEqual((c1.phase, c1.max_min_size, c1.kmax), (1, 20.0, 1))
            self.assertEqual(lp.from_env(phase=2).phase, 2)
        finally:
            for k, v in old.items():
                os.environ.pop(k, None)
                if v is not None:
                    os.environ[k] = v
            os.environ.pop("LP_QUOTE_BUDGET_USD", None)
            os.environ.pop("LP_PHASE", None)

    def test_phase2_config(self):
        c = lp.phase2_config(kmax=3)
        self.assertEqual((c.phase, c.kmax, c.max_min_size), (2, 3, 200.0))

    def test_phase13_config(self):                     # the default is phase 14 since 4 Dec (tests/test_h13_v2.py)
        old = {k: os.environ.pop(k, None) for k in ("LP_PHASE", "LP_CAPITAL_USD")}
        try:
            c = lp.from_env(phase=13)
            self.assertEqual(c.phase, 13)
            # H13 (research/PREREG_H13.md): not weather, persistent markets, the flow charge, quotes of 20 at least, paper
            # with the queue model, the phase 8 rules as the control arm, closes by maker quotes
            self.assertEqual((c.weather_only, c.wx_window_on, c.skip_topics, c.min_quotable, c.flow_charge_c),
                             (0, 0, "weather,sports,crypto", 0.8, 1.0))
            self.assertEqual((c.lookback_h, c.rebalance_h, c.fresh_select, c.size_floor, c.kmax, c.event_markets_max),
                             (24.0, 24.0, 0, 20.0, 1, 1))
            self.assertEqual((c.paper_queue, c.control_phase, c.inv_reduce_h, c.inv_flatten_h, c.exit_window_h),
                             (1, 8, 0.0, 0.0, 24.0))
            self.assertEqual((c.quote_budget_usd, c.capital_usd, c.stop_loss_usd, c.mtm_stop_usd, c.test_days),
                             (150.0, 200.0, 30.0, 45.0, 3.0))
            self.assertEqual((c.market_loss_usd, c.event_loss_usd, c.exclude_categories, c.mid_lo, c.mid_hi),
                             (6.0, 8.0, "", 0.10, 0.90))
        finally:
            for k, v in old.items():
                os.environ.pop(k, None)
                if v is not None:
                    os.environ[k] = v

    def test_phase8_rules(self):
        old = {k: os.environ.pop(k, None) for k in ("LP_PHASE", "LP_CAPITAL_USD")}
        try:
            c = lp.from_env(phase=8)                      # the control arm of H13; a resumed phase 8 run
            self.assertEqual(c.phase, 8)
            self.assertEqual(c.paper_queue, 0)
            # phase 8: the user's live terms of 30 Nov
            self.assertEqual((c.quote_budget_usd, c.capital_usd, c.stop_loss_usd, c.min_rate_usd, c.test_days),
                             (150.0, 200.0, 30.0, 10.0, 3.0))
            self.assertEqual((c.pos_hard_mult, c.inflight_s, c.live_sell_test, c.equity_stop), (2.0, 180.0, 1, 1))
            p7 = lp.from_env(phase=7)                     # a resumed phase 7 run keeps its rules
            self.assertEqual((p7.quote_budget_usd, p7.min_rate_usd, p7.pos_hard_mult, p7.live_sell_test), (200.0, 0.0, 0.0, 0))
            # phase 7: from creation to -24 h, every city, fresh selection every 30 min over a 1 h window
            self.assertEqual((c.wx_window_on, c.wx_window_end_h, c.wx_kinds, c.wx_cities_allow, c.wx_cities_block),
                             (1, -24.0, "highest", "", ""))
            self.assertEqual((c.fresh_select, c.lookback_h, c.rebalance_h, c.min_comp_levels, c.keep_bonus),
                             (1, 1.0, 0.5, 0.0, 1.25))
            # phase 6 safety stays
            self.assertEqual((c.taker_floor, c.narrow_spread, c.hold_until_h, c.event_markets_max, c.event_loss_usd),
                             (0.10, 0.10, 0.0, 0, 8.0))
            p6 = lp.from_env(phase=6)                     # a resumed phase 6 run keeps its rules
            self.assertEqual((p6.wx_window_end_h, p6.wx_cities_allow, p6.fresh_select, p6.rebalance_h),
                             (-36.0, "denver,istanbul,moscow,taipei", 0, 3.0))
            p5 = lp.from_env(phase=5)                     # a resumed phase 5 run keeps its rules
            self.assertEqual((p5.wx_window_on, p5.wx_cities_allow), (0, ""))
            # phase 5: weather only, the position at most N, market loss $4; the H11 fair value stays off
            self.assertEqual((c.weather_only, c.pos_limit_mult, c.market_loss_usd, c.fv_on), (1, 1.0, 4.0, 0))
            p4 = lp.from_env(phase=4)                     # a resumed phase 4 run keeps its rules
            self.assertEqual((p4.weather_only, p4.pos_limit_mult, p4.market_loss_usd), (0, 3.0, 6.0))
            # the phase 2 rules stay (rolling selection, exclusions); phase 4: k = 1, 2 h before a taker close
            self.assertEqual((c.kmax, c.max_min_size, c.inv_flatten_h, c.rebalance_h), (1, 200.0, 2.0, 0.5))
            self.assertIn("economics_fees", c.exclude_categories)
            # phase 3 FIFO lots and lifetime paper fills stay; the tick-better quotes are gone (the 25-26 Nov loss)
            self.assertEqual((c.exit_improve_ticks, c.reduce_improve_always, c.inv_fifo, c.paper_lifetime), (0, 0, 1, 1))
            self.assertEqual((c.capital_usd, c.quote_budget_usd, c.stop_loss_usd), (200.0, 150.0, 30.0))
            self.assertEqual((c.sell_to_reduce, c.liquidate_on_stop, c.equity_stop, c.wx_local_stop_h), (1, 1, 1, 0.0))
            p3 = lp.from_env(phase=3)                     # a resumed phase 3 run keeps its rules
            self.assertEqual((p3.exit_improve_ticks, p3.sell_to_reduce, p3.kmax), (1, 0, 5))
            os.environ["LP_CAPITAL_USD"] = "320"
            self.assertEqual(lp.from_env().capital_usd, 320.0)
            self.assertEqual(lp.from_env(phase=8).capital_usd, 320.0)
            self.assertEqual(lp.phase3_config(kmax=2).phase, 3)
        finally:
            for k, v in old.items():
                os.environ.pop(k, None)
                if v is not None:
                    os.environ[k] = v


class FakeEx(lp.PaperExec):
    """PaperExec without the public tape: fills are injected by the test."""

    def __init__(self):
        super().__init__(trades_fn=lambda c: [])
        self.inject = []
        self.merged = []

    async def fills(self, markets):
        out, self.inject = self.inject, []
        return out

    async def merge(self, m, pairs):
        self.merged.append((m["cond"], pairs))
        return pairs


def journal_events(j):
    j.f.flush()
    with open(j.f.name) as f:
        return [json.loads(x) for x in f]


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.clock = Clock()
        self.metas = {"A": meta("A"), "B": meta("B", fee_type="economics_fees"), "C": meta("C", end_h=0.5),
                      "D": meta("D", event="EA")}
        self.rw = {c: {"rate": 10.0, "v": 4.5, "min": 20.0} for c in self.metas}
        self.rw["E"] = {"rate": 10.0, "v": 4.5, "min": 500.0}           # rewards_min_size above 200
        self.books = {f"Y{c}": ([(0.48, 100.0), (0.47, 100.0)], [(0.52, 100.0), (0.53, 100.0)], 0.01) for c in self.metas}
        self.books["YD"] = ([(0.47, 100.0), (0.46, 100.0)], [(0.53, 100.0), (0.54, 100.0)], 0.01)
        self.gamma_calls = 0

    def gamma(self, conds):
        self.gamma_calls += 1
        return {c: {"conditionId": c, "question": self.metas[c]["question"], "events": [{"id": self.metas[c]["event"]}],
                    "clobTokenIds": json.dumps([f"Y{c}", f"N{c}"]), "feesEnabled": True, "feeType": self.metas[c]["fee_type"],
                    "feeSchedule": {"rate": 0.05, "rebateRate": 0.25}, "createdAt": self.metas[c]["created"],
                    "endDate": self.metas[c]["end"], "active": True, "closed": False, "acceptingOrders": True}
                for c in conds if c in self.metas}

    def store(self, **kw):
        cfg = lp.phase2_config(lp_dir=self.tmp, lookback_h=2.0, **kw)
        return lp.SnapStore(cfg, log=lambda *a: None, clock=self.clock, rewards_fn=lambda: self.rw,
                            books_fn=lambda toks: {t: self.books[t] for t in toks if t in self.books}, gamma_fn=self.gamma)

    def test_take_filters_and_persists(self):
        st = self.store()
        sm = st.take(NOW)
        self.assertEqual(sm["n_rewarded"], 4)              # E: min size above 200
        self.assertEqual(sm["n_eligible"], 3)              # B: economics excluded
        self.assertEqual(set(st.entries[-1]["rows"]), {"A", "C", "D"})
        self.assertEqual(len(st.entries[-1]["rows"]["A"][0]), 5)
        files = os.listdir(os.path.join(self.tmp, "snaps"))
        self.assertTrue(any(f.startswith("books_") for f in files))
        with gzip.open(os.path.join(self.tmp, "snaps", [f for f in files if f.startswith("books_")][0]), "rt") as f:
            self.assertIn("A", json.load(f)["books"])
        again = self.store()                               # a restart reads the same snapshots from disk
        self.assertEqual(len(again.entries), 1)
        self.assertEqual(again.meta["A"]["no"], "NA")
        st2 = lp.SnapStore(st.cfg, log=lambda *a: None, clock=self.clock, rewards_fn=lambda: self.rw,
                           books_fn=lambda toks: {}, gamma_fn=self.gamma)
        self.assertEqual(st2.meta_ts, NOW)

    def test_meta_refresh(self):
        st = self.store()
        st.take(NOW)
        st.take(NOW + 1800)
        self.assertEqual(self.gamma_calls, 1)
        st.take(NOW + 6 * 3600 + 1)
        self.assertEqual(self.gamma_calls, 2)

    def test_warm_and_due_and_prune(self):
        st = self.store()
        self.assertTrue(st.due(NOW))
        self.assertFalse(st.warm(NOW))
        for i in range(3):
            st.take(NOW + i * 1800)
        self.assertFalse(st.due(NOW + 2 * 1800 + 60))
        self.assertTrue(st.due(NOW + 3 * 1800))
        self.assertFalse(st.warm(NOW + 2 * 1800))          # 1 h of a 2 h lookback
        st.take(NOW + 3 * 1800)
        self.assertTrue(st.warm(NOW + 3 * 1800))           # 4 snapshots over 1.5 h: the lookback less one gap
        self.assertEqual(json.load(open(os.path.join(self.tmp, "snaps", "state.json")))["warm"], True)
        st.prune(NOW + 32 * 3600)
        self.assertEqual(st.entries, [])
        self.assertFalse(any(f.startswith("books_") for f in os.listdir(os.path.join(self.tmp, "snaps"))))

    def test_warm_needs_most_snapshots(self):
        st = self.store()
        st.take(NOW)
        st.take(NOW + 3 * 1800)                            # an outage in between: 2 of 4 snapshots
        self.assertFalse(st.warm(NOW + 3 * 1800))

    def test_weather_only_selection(self):
        self.metas["W"] = meta("W", q="Will the highest temperature in Seoul (Incheon) be 15°C on January 20?", event="EW")
        self.rw["W"] = {"rate": 10.0, "v": 4.5, "min": 20.0}
        self.books["YW"] = ([(0.48, 100.0), (0.47, 100.0)], [(0.52, 100.0), (0.53, 100.0)], 0.01)
        st = self.store(weather_only=1)
        for i in range(5):
            st.take(NOW + i * 1800)
        target, _ = st.rank(NOW + 4 * 1800)
        self.assertEqual([m["cond"] for m in target], ["W"])     # the other markets are not weather

    def test_rank_market_dicts(self):
        st = self.store()
        for i in range(5):
            st.take(NOW + i * 1800)
        target, summary = st.rank(NOW + 4 * 1800)
        conds = [m["cond"] for m in target]
        self.assertNotIn("C", conds)                       # less than min_hours_left (1 h) to its end
        self.assertNotIn("B", conds)
        self.assertEqual(len([c for c in conds if c in ("A", "D")]), 1)   # A and D share event EA
        m = target[0]
        self.assertEqual(m["N"], m["k"] * m["min"])
        self.assertEqual((m["yes"], m["no"]), (f"Y{m['cond']}", f"N{m['cond']}"))
        for key in ("end", "fee_rate", "rebate_rate", "quote_cap", "m1_usd_day", "tick", "v", "rate"):
            self.assertIn(key, m)
        self.assertEqual(summary["markets"], len(target))
        self.assertEqual(summary["snapshots"], 5)


class Phase2LoopTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.clock = Clock()
        self.cfg = lp.phase2_config(lp_dir=self.tmp, poll_s=0.0, sample_s=0.0)
        self.books = {"YC1": ([(0.48, 100.0)], [(0.52, 100.0)], 0.01), "YC2": ([(0.38, 100.0)], [(0.42, 100.0)], 0.01),
                      "YC3": ([(0.58, 100.0)], [(0.62, 100.0)], 0.01)}
        self.ex = FakeEx()
        self.j = lp.Journal(os.path.join(self.tmp, "paper.jsonl"))

    def make(self, markets=()):
        return lp.LPTest(self.cfg, self.ex, self.j, list(markets), books_fn=lambda toks: {t: self.books[t] for t in toks},
                         log=lambda *a: None, clock=self.clock)

    def cfgs(self, t, rate=10.0):
        return {c: {"v": 4.5, "min": s.m["min"], "rate": rate} for c, s in t.st.items()}

    def step(self, t, dt=0.0, cfgs=None):
        self.clock.t += dt
        asyncio.run(t.step(self.clock.t, cfgs if cfgs is not None else self.cfgs(t)))

    def test_rebalance_adds_resizes_retires(self):
        t = self.make([mk("C1"), mk("C2")])
        self.step(t)
        self.assertEqual(t.st["C1"].orders["bid"][3], 20.0)
        t.apply_rebalance([mk("C1", N=60.0, k=3), mk("C3")], {"m1_pred": 3.0}, self.clock.t)
        self.step(t, 5)
        self.assertEqual(t.st["C1"].orders["bid"][3], 60.0)          # re-quoted at the new size
        self.assertIn("C3", t.st)
        self.assertIsNotNone(t.st["C3"].orders["ask"])
        ev = [e for e in journal_events(self.j) if e["event"] == "rebalance"][-1]
        self.assertEqual((ev["added"], ev["resized"], ev["retired"]), (["C3"], ["C1"], ["C2"]))
        self.assertNotIn("C2", t.st)                       # C2 had no position: dropped at once
        self.assertIn("retired", [e["event"] for e in journal_events(self.j)])
        self.assertEqual(t.target, {"C1", "C3"})

    def test_exit_quotes_reduce_only(self):
        t = self.make([mk("C1")])
        self.step(t)
        oid = t.st["C1"].orders["bid"][0]
        self.ex.inject = [{"order": oid, "mkt": "C1", "side": "bid", "price": 0.48, "size": 20.0, "ts": self.clock.t, "done": True}]
        self.step(t, 1)
        self.assertEqual(t.st["C1"].pos(), 20.0)
        t.apply_rebalance([], {}, self.clock.t)
        self.step(t, 1)
        s = t.st["C1"]
        self.assertIsNone(s.orders["bid"])                 # long YES: only the ask (BUY NO) side, for the position
        self.assertEqual(s.orders["ask"][1], 0.52)
        self.assertEqual(s.orders["ask"][3], 20.0)
        self.ex.inject = [{"order": s.orders["ask"][0], "mkt": "C1", "side": "ask", "price": 0.52, "size": 15.0,
                           "ts": self.clock.t, "done": False}]
        self.step(t, 1)
        self.assertEqual(s.pos(), 5.0)
        self.step(t, 1)
        self.assertEqual(s.orders["ask"][3], 5.0)          # re-quoted for what is left
        self.assertEqual(self.ex.merged[-1], ("C1", 15.0))  # pairs merged while exiting, below N

    def test_flatten_after_exit_window(self):
        t = self.make([mk("C1")])
        self.step(t)
        oid = t.st["C1"].orders["bid"][0]
        self.ex.inject = [{"order": oid, "mkt": "C1", "side": "bid", "price": 0.48, "size": 20.0, "ts": self.clock.t, "done": True}]
        self.step(t, 1)
        t.apply_rebalance([], {}, self.clock.t)
        self.step(t, 1800)
        self.assertEqual(t.st["C1"].pos(), 20.0)           # within the hour: still quoting
        self.step(t, 1801 + 600)                           # past exit_window_h and the 600 s markout
        fl = [e for e in journal_events(self.j) if e["event"] == "flatten"]
        self.assertEqual(len(fl), 1)
        self.assertEqual((fl[0]["side"], fl[0]["price"], fl[0]["size"]), ("ask", 0.48, 20.0))
        fee = 20.0 * 0.05 * 0.52 * 0.48
        self.assertAlmostEqual(fl[0]["fee"], fee)
        self.assertAlmostEqual(fl[0]["cost"], -(20.0 * 0.02 + fee))   # sold 2 c under the mid, plus the taker fee
        self.assertNotIn("C1", t.st)                       # flat and merged: dropped
        self.assertAlmostEqual(t.pnl(), 20.0 * (0.48 - 0.48) - fee, places=9)

    def test_end_near_reduces_then_flattens(self):
        self.cfg.exit_at_end, self.cfg.inv_reduce_h, self.cfg.inv_flatten_h = 1, 0.0, 0.0
        t = self.make([mk("C1", end_h=2.0)])
        self.step(t)
        oid = t.st["C1"].orders["ask"][0]
        self.ex.inject = [{"order": oid, "mkt": "C1", "side": "ask", "price": 0.52, "size": 20.0, "ts": self.clock.t, "done": True}]
        self.step(t, 1)
        self.assertIsNone(t.st["C1"].exit_since)
        self.step(t, 1.5 * 3600)                           # 0.5 h left: exit, reduce only (long NO: bid side)
        s = t.st["C1"]
        self.assertIsNotNone(s.exit_since)
        self.assertIsNone(s.orders["ask"])
        self.assertEqual(s.orders["bid"][3], 20.0)
        self.assertEqual(next(e for e in journal_events(self.j) if e["event"] == "exit")["reason"], "end near")
        self.step(t, 0.3 * 3600)                           # 0.2 h left < exit_flatten_h: taker
        self.assertEqual([e["side"] for e in journal_events(self.j) if e["event"] == "flatten"], ["bid"])

    def test_no_end_exit_by_default(self):
        t = self.make([mk("C1", end_h=0.5)])
        self.step(t)
        self.assertIsNone(t.st["C1"].exit_since)           # weather trades its measured day after endDate
        self.assertIsNotNone(t.st["C1"].orders["bid"])

    def test_position_held_reduce_then_flatten(self):
        t = self.make([mk("C1")])
        self.step(t)
        oid = t.st["C1"].orders["bid"][0]
        self.ex.inject = [{"order": oid, "mkt": "C1", "side": "bid", "price": 0.48, "size": 20.0, "ts": self.clock.t, "done": True}]
        self.step(t, 1)
        s = t.st["C1"]
        self.step(t, 1)                                    # the next pass sees the position
        self.assertIsNotNone(s.pos_since)
        self.step(t, 600)
        self.assertIsNotNone(s.orders["bid"])              # 10 min: still two-sided
        self.step(t, 1200)
        self.assertIsNone(s.orders["bid"])                 # 30 min: only the reducing side
        self.assertEqual(s.orders["ask"][3], 20.0)
        self.assertIsNone(s.exit_since)                    # still in the portfolio
        self.step(t, 1800)
        fl = [e for e in journal_events(self.j) if e["event"] == "flatten"]
        self.assertEqual([(e["side"], e["reason"]) for e in fl], [("ask", "position held 1 h")])
        self.assertAlmostEqual(s.pos(), 0.0)
        self.assertIsNone(s.pos_since)
        self.step(t, 5)
        self.assertIsNotNone(s.orders["bid"])              # flat again: two-sided quotes come back
        self.assertIn("C1", t.st)

    def test_failed_taker_close_waits_and_is_reported(self):
        """A taker close that does not fill is an error in the journal and is not retried for flatten_retry_s, so the
        reducing quote can rest in between (live, 25 Nov: every close was refused and the quotes were cancelled every
        step)."""
        t = self.make([mk("C1")])
        self.step(t)
        oid = t.st["C1"].orders["bid"][0]
        self.ex.inject = [{"order": oid, "mkt": "C1", "side": "bid", "price": 0.48, "size": 20.0, "ts": self.clock.t, "done": True}]
        self.step(t, 1)
        s = t.st["C1"]
        self.step(t, 1)
        calls = []

        async def refuse(m, side, size, bids, asks, **kw):
            calls.append((side, size))
            return None
        self.ex.take = refuse
        self.step(t, 3600)
        self.assertEqual(calls, [("ask", 20.0)])
        self.assertEqual(t.errors, 1)
        err = [e for e in journal_events(self.j) if e["event"] == "error"]
        self.assertIn("taker close failed (position held 1 h)", err[0]["error"])
        self.step(t, 5)
        self.assertEqual(len(calls), 1)                    # paused
        self.assertIsNotNone(s.orders["ask"])              # the reducing quote rests meanwhile
        self.step(t, 60)
        self.assertEqual(len(calls), 2)                    # tried again after the pause

    def test_mid_out_of_range_starts_exit(self):
        t = self.make([mk("C1")])
        self.step(t)
        self.books["YC1"] = ([(0.93, 100.0)], [(0.95, 100.0)], 0.01)
        self.step(t, 5)
        e = next(e for e in journal_events(self.j) if e["event"] == "exit")
        self.assertEqual(e["reason"], "mid out of range")

    def test_reward_removed_starts_exit(self):
        t = self.make([mk("C1")])
        self.step(t)
        self.step(t, 1, cfgs={"C1": None})
        self.assertEqual(next(e for e in journal_events(self.j) if e["event"] == "exit")["reason"], "reward removed")
        self.assertNotIn("C1", t.st)                       # nothing held: dropped

    def test_back_in_portfolio(self):
        t = self.make([mk("C1")])
        self.step(t)
        oid = t.st["C1"].orders["bid"][0]
        self.ex.inject = [{"order": oid, "mkt": "C1", "side": "bid", "price": 0.48, "size": 20.0, "ts": self.clock.t, "done": True}]
        self.step(t, 1)
        t.apply_rebalance([], {}, self.clock.t)
        self.step(t, 1)
        t.apply_rebalance([mk("C1")], {}, self.clock.t)
        self.step(t, 1)
        self.assertIsNone(t.st["C1"].exit_since)
        self.assertIsNotNone(t.st["C1"].orders["ask"])
        self.assertEqual(next(e for e in journal_events(self.j)[::-1] if e["event"] == "rebalance")["back"], ["C1"])

    def test_paper_rebate_on_fill(self):
        t = self.make([mk("C1")])
        self.step(t)
        oid = t.st["C1"].orders["ask"][0]
        self.ex.inject = [{"order": oid, "mkt": "C1", "side": "ask", "price": 0.52, "size": 10.0, "ts": self.clock.t, "done": False}]
        self.step(t, 1)
        f = next(e for e in journal_events(self.j) if e["event"] == "fill")
        self.assertAlmostEqual(f["rebate"], round(10.0 * 0.05 * 0.48 * 0.52 * 0.25, 6))

    def test_position_limit_in_dollars(self):
        self.cfg.pos_limit_usd = 15.0
        t = self.make([mk("C1")])
        self.step(t)
        oid = t.st["C1"].orders["bid"][0]
        self.ex.inject = [{"order": oid, "mkt": "C1", "side": "bid", "price": 0.48, "size": 20.0, "ts": self.clock.t, "done": True}]
        self.step(t, 1)
        self.assertIsNone(t.st["C1"].orders["bid"])        # 20 YES at 0.5 = $10 ... cap 15 / 0.52 = 28.8 shares: one more
        self.assertIsNotNone(t.st["C1"].orders["ask"])     # bid of 20 would reach 40 > 28.8: withdrawn by targets()

    def test_window_fields(self):
        t = self.make([mk("C1", quote_cap=21.0)])
        t.target = {"C1"}
        self.step(t)
        self.step(t, 1800)
        w = next(e for e in journal_events(self.j) if e["event"] == "window")
        self.assertAlmostEqual(w["cap_target"], 21.0)
        self.assertEqual((w["target"], w["exiting"]), (1, 0))
        self.assertIn("rebate", w["markets"]["C1"])

    def test_restore_phase2(self):
        t = self.make([])
        t.apply_rebalance([mk("C1"), mk("C2")], {"m1_pred": 2.0}, self.clock.t)
        self.step(t)
        oid = t.st["C1"].orders["bid"][0]
        self.ex.inject = [{"order": oid, "mkt": "C1", "side": "bid", "price": 0.48, "size": 20.0, "ts": self.clock.t, "done": True}]
        self.step(t, 1)
        t.apply_rebalance([mk("C2")], {"m1_pred": 1.0}, self.clock.t)
        self.step(t, 1)
        pnl = t.pnl()
        t2 = lp.LPTest(self.cfg, FakeEx(), lp.Journal(os.path.join(self.tmp, "x.jsonl")), [], books_fn=lambda toks: {},
                       log=lambda *a: None, clock=self.clock)
        self.assertEqual(t2.restore(journal_events(self.j)), 1)
        self.assertEqual(set(t2.st), {"C1", "C2"})
        self.assertEqual(t2.target, {"C2"})
        self.assertIsNotNone(t2.st["C1"].exit_since)
        self.assertEqual(t2.st["C1"].pos(), 20.0)
        self.assertAlmostEqual(t2.st["C1"].cash, t.st["C1"].cash)
        self.assertEqual(t2.last_rebalance, t.last_rebalance)
        t2.st["C1"].mid = t.st["C1"].mid
        t2.st["C2"].mid = t.st["C2"].mid
        self.assertAlmostEqual(t2.pnl(), pnl)

    def test_restore_retired_keeps_pnl(self):
        evs = [{"event": "rebalance", "ts": NOW, "target": ["C1"], "markets": {"C1": mk("C1")}, "exiting": {}},
               {"event": "fill", "ts": NOW, "mkt": "C1", "side": "bid", "price": 0.4, "size": 10.0},
               {"event": "retired", "ts": NOW + 9, "mkt": "C1", "pnl": 1.5, "yes": 0.0, "no": 0.0}]
        t = self.make([])
        t.restore(evs)
        self.assertNotIn("C1", t.st)
        self.assertAlmostEqual(t.pnl(), 1.5)

    def test_paper_take(self):
        ex = lp.PaperExec(trades_fn=lambda c: [])
        m = mk("C1")
        r = asyncio.run(ex.take(m, "ask", 30.0, [(0.48, 20.0), (0.47, 50.0)], [(0.52, 10.0)]))
        self.assertAlmostEqual(r["size"], 30.0)
        self.assertAlmostEqual(r["price"], (20 * 0.48 + 10 * 0.47) / 30)
        p = 1 - r["price"]
        self.assertAlmostEqual(r["fee"], 30.0 * 0.05 * p * (1 - p))
        r = asyncio.run(ex.take(m, "bid", 30.0, [(0.48, 20.0)], [(0.52, 10.0)]))
        self.assertAlmostEqual(r["size"], 10.0)            # book thinner than the order: partial
        self.assertEqual(asyncio.run(ex.take(m, "bid", 5.0, [(0.48, 20.0)], []))["unfilled"], "empty book")
        r = asyncio.run(ex.take(m, "ask", 30.0, [(0.48, 3.0), (0.30, 5.0), (0.05, 100.0)], [], limit=0.38))
        self.assertAlmostEqual(r["size"], 3.0)             # phase 6: never below the limit
        self.assertEqual(asyncio.run(ex.take(m, "ask", 30.0, [(0.30, 5.0)], [], limit=0.38))["unfilled"],
                         "no orders within the limit")

    def test_paused_does_not_flatten(self):
        t = self.make([mk("C1")])
        self.step(t)
        oid = t.st["C1"].orders["bid"][0]
        self.ex.inject = [{"order": oid, "mkt": "C1", "side": "bid", "price": 0.48, "size": 20.0, "ts": self.clock.t, "done": True}]
        self.step(t, 1)
        t.apply_rebalance([], {}, self.clock.t)
        t.paused = True
        self.step(t, 2 * 3600)
        self.assertNotIn("flatten", [e["event"] for e in journal_events(self.j)])
        self.assertIsNone(t.st["C1"].orders["ask"])


class SnapshotTickTest(unittest.TestCase):
    def test_snapshot_then_rebalance_schedule(self):
        tmp = tempfile.mkdtemp()
        clock = Clock()
        cfg = lp.phase2_config(lp_dir=tmp, lookback_h=1.0)
        calls = []

        class Store:
            def __init__(self):
                self.last = None
            def due(self, now):
                return self.last is None or now - self.last >= 1795
            def take(self, now):
                self.last = now
                calls.append(("take", now))
                return {"ts": now, "n_rewarded": 1, "n_eligible": 1, "n_quotable": 1}
            def warm(self, now):
                return now >= NOW + 1800
            def rank(self, now, keep=()):
                calls.append(("rank", now))
                return [mk("C1")], {"m1_pred": 1.0}

        j = lp.Journal(os.path.join(tmp, "paper.jsonl"))
        t = lp.LPTest(cfg, FakeEx(), j, [], books_fn=lambda toks: {}, log=lambda *a: None, clock=clock, store=Store())
        asyncio.run(t.snapshot_tick(NOW))
        self.assertEqual(calls, [("take", NOW)])           # not warm yet: no rank
        clock.t = NOW + 1800
        asyncio.run(t.snapshot_tick(clock.t))
        self.assertEqual(calls[-1], ("rank", NOW + 1800))
        self.assertIsNotNone(t.pending_target)
        asyncio.run(t.step(clock.t, {}))                   # the target is applied by the loop
        self.assertIn("C1", t.st)
        self.assertIsNone(t.pending_target)
        clock.t = NOW + 3600
        asyncio.run(t.snapshot_tick(clock.t))
        self.assertEqual(calls[-1], ("take", NOW + 3600))  # 30 min later: a snapshot, no new rank
        clock.t = NOW + 1800 + 3 * 3600
        asyncio.run(t.snapshot_tick(clock.t))
        self.assertEqual(calls[-1], ("rank", clock.t))     # 3 h after the last rebalance
        self.assertIn("snapshot", [e["event"] for e in journal_events(j)])


class Phase2ReportTest(unittest.TestCase):
    def events(self, m1=10.0, cap=100.0, hours=48, rebate=0.5, pnl_end=-20.0, pred=10.0):
        ev = [{"event": "start", "ts": NOW},
              {"event": "rebalance", "ts": NOW, "target": ["A", "B", "C"], "added": ["A", "B", "C"], "retired": [],
               "summary": {"m1_pred": pred}, "markets": {}, "quote_cap": cap},
              {"event": "pnl", "ts": NOW, "pnl": 0.0}]
        for i in range(hours * 2):
            s = NOW + i * 1800
            ms = {c: {"m1_usd_day": m1 / 3, "fills": 1, "contracts": 10.0, "markout60": [[-0.5, 10.0]], "rebate": rebate / 3,
                      "samples": 30} for c in "ABC"}
            ev.append({"event": "window", "ts": s + 1800, "start": s, "end": s + 1800, "m1_usd_day": m1, "markets": ms,
                       "cap_target": cap})
        ev.append({"event": "pnl", "ts": NOW + hours * 3600, "pnl": pnl_end})
        return ev

    def test_net_per_100(self):
        r = lp.phase2(self.events())
        self.assertAlmostEqual(r["m1_per100"], 10.0)
        self.assertAlmostEqual(r["rebates_usd"], 0.5 * 96)
        self.assertAlmostEqual(r["rebates_per100"], 0.5 * 96 / 2)
        self.assertAlmostEqual(r["mtm_per100"], -10.0)
        self.assertAlmostEqual(r["net_per100"], 10.0 + 24.0 - 10.0)
        self.assertAlmostEqual(r["fact_over_pred"], 1.0)
        self.assertAlmostEqual(r["cv"], 0.0)
        self.assertAlmostEqual(r["max_share_last24"], 1 / 3)
        self.assertAlmostEqual(r["markout60_c"], -0.5)
        self.assertEqual(r["verdict"], "PASS")

    def test_fail_reasons(self):
        r = lp.phase2(self.events(m1=5.0, rebate=0.0, pnl_end=0.0, pred=20.0))
        self.assertIn("net >= $20", r["verdict"])
        self.assertIn("fact / prediction", r["verdict"])
        r = lp.phase2(self.events(hours=20))
        self.assertIn("net >= $20", r["verdict"])          # less than 48 h: not complete

    def test_no_data(self):
        self.assertEqual(lp.phase2([])["verdict"], "no data")
        self.assertEqual(lp.phase2([{"event": "start", "ts": NOW}])["verdict"], "no data")


class Phase3ExitTest(unittest.TestCase):
    """Phase 3 exit logic (research/PHASE3_PLAN.md): tick-better reducing quotes, FIFO position age."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.clock = Clock()
        self.cfg = lp.phase2_config(lp_dir=self.tmp, poll_s=0.0, sample_s=0.0)
        self.books = {"YC1": ([(0.47, 100.0)], [(0.52, 100.0)], 0.01)}
        self.ex = FakeEx()
        self.j = lp.Journal(os.path.join(self.tmp, "paper.jsonl"))

    def make(self, markets):
        return lp.LPTest(self.cfg, self.ex, self.j, list(markets), books_fn=lambda toks: {t: self.books[t] for t in toks},
                         log=lambda *a: None, clock=self.clock)

    def step(self, t, dt=0.0):
        self.clock.t += dt
        asyncio.run(t.step(self.clock.t, {c: {"v": 4.5, "min": s.m["min"], "rate": 10.0} for c, s in t.st.items()}))

    def fill(self, t, side, size, price=None):
        oid = t.st["C1"].orders[side][0]
        price = price if price is not None else t.st["C1"].orders[side][1]
        self.ex.inject = [{"order": oid, "mkt": "C1", "side": side, "price": price, "size": size, "ts": self.clock.t, "done": True}]
        self.step(t, 1)

    def test_lot_update_fifo(self):
        s = lp.MarketState(mk("C1"))
        s.lot_update(0, 20); s.lot_update(10, 10); s.lot_update(20, -25)
        self.assertEqual(s.lots, [[10, 5]])                 # the oldest lot is consumed first
        s.lot_update(30, -15)
        self.assertEqual(s.lots, [[30, -10]])               # over-reduction opens a lot the other way
        self.assertEqual(s.aged_qty(40, 5), 10)
        self.assertEqual(s.aged_qty(32, 5), 0)

    def test_reduce_price_one_tick_inside(self):
        self.cfg.exit_improve_ticks = 1
        t = self.make([mk("C1")])
        self.assertEqual(t._reduce_price("ask", [(0.47, 1)], [(0.52, 1)], 0.01), 0.51)
        self.assertEqual(t._reduce_price("bid", [(0.47, 1)], [(0.52, 1)], 0.01), 0.48)
        self.assertEqual(t._reduce_price("ask", [(0.50, 1)], [(0.51, 1)], 0.01), 0.51)   # one-tick spread: join
        self.cfg.exit_improve_ticks = 3
        self.assertEqual(t._reduce_price("ask", [(0.49, 1)], [(0.52, 1)], 0.01), 0.50)   # never at the bid
        self.cfg.exit_improve_ticks = 0
        self.assertEqual(t._reduce_price("ask", [(0.47, 1)], [(0.52, 1)], 0.01), 0.52)

    def test_aged_exit_quote_improved(self):
        self.cfg.exit_improve_ticks = 1
        t = self.make([mk("C1")])
        self.step(t)
        self.fill(t, "bid", 20.0)
        self.step(t, 1)
        self.step(t, 1800)                                 # 30 min: reduce only, one tick inside
        s = t.st["C1"]
        self.assertIsNone(s.orders["bid"])
        self.assertEqual(s.orders["ask"][1], 0.51)

    def test_reduce_improve_always(self):
        self.cfg.exit_improve_ticks, self.cfg.reduce_improve_always = 1, 1
        t = self.make([mk("C1")])
        self.step(t)
        self.fill(t, "bid", 20.0)
        self.step(t, 1)
        s = t.st["C1"]
        self.assertEqual(s.orders["ask"][1], 0.51)          # reducing side improved at once
        self.assertEqual(s.orders["bid"][1], 0.47)          # the other side still joins
        self.books["YC1"] = ([(0.40, 100.0)], [(0.52, 100.0)], 0.01)   # outside the zone: only the reducing side
        self.step(t, 1)
        self.assertIsNone(s.orders["bid"])
        self.assertEqual(s.orders["ask"][1], 0.51)

    def test_fifo_flattens_only_old_lots(self):
        self.cfg.inv_fifo = 1
        t = self.make([mk("C1")])
        self.step(t)
        self.fill(t, "bid", 20.0)                          # lot 1 at t0
        self.step(t, 1)
        self.clock.t += 1800
        self.books["YC1"] = ([(0.47, 100.0)], [(0.52, 100.0)], 0.01)
        s = t.st["C1"]
        s.lot_update(self.clock.t, 30); s.yes += 30          # a younger lot of 30 at t0 + 30 min
        self.step(t, 1801)                                 # lot 1 is 1 h old, the young lot 30 min
        fl = [e for e in journal_events(self.j) if e["event"] == "flatten"]
        self.assertEqual(len(fl), 1)
        self.assertAlmostEqual(fl[0]["size"], 20.0)        # only the old lot
        self.assertAlmostEqual(s.pos(), 30.0)

    def churn(self, fifo):
        self.cfg.inv_fifo = fifo
        self.j = lp.Journal(os.path.join(tempfile.mkdtemp(), "paper.jsonl"))
        self.clock = Clock()
        t = self.make([mk("C1")])
        self.step(t)
        for i in range(6):                                 # every lot is consumed within 15 min; |pos| stays >= dust
            side = "bid" if i % 2 == 0 else "ask"
            if t.st["C1"].orders[side]:                    # (the phase 2 rule withdraws the growing side after 30 min)
                self.fill(t, side, 20.0 if i == 0 else 25.0)
            self.step(t, 900)
        return [e for e in journal_events(self.j) if e["event"] == "flatten"]

    def test_fifo_churning_position_not_flattened(self):
        self.assertEqual(self.churn(1), [])
        self.assertTrue(self.churn(0))                     # the phase 2 rule closes the same churning position


if __name__ == "__main__":
    unittest.main()


def _filler_titles(n=600):
    """Distinct weather-like event titles: the common words (temperature, november) are not rare, the town is."""
    out = {}
    for i in range(n):
        town = "".join(chr(97 + (i // 26 ** j) % 26) for j in range(3)) + "ville"
        out[f"EF{i}"] = f"Highest temperature in {town} on November 22?"
    return out


class Phase3SelectionTest(unittest.TestCase):
    """Phase 3 selection filters (research/PHASE3_PLAN.md): related events, one-sided flow, flow-sized k."""

    def test_related_groups(self):
        titles = dict(_filler_titles(), R="Which math problems will AI solve in 2026?",
                      M="How many more Millennium Prize Problems will AI solve in 2026?",
                      B1="Highest temperature in Busan on November 22?", B2="Highest temperature in Busan on November 23?")
        g = lp.related_groups(titles)
        self.assertEqual(g["R"], g["M"])                   # problems + solve
        self.assertNotEqual(g["B1"], g["B2"])              # one rare word (busan) only
        self.assertEqual(len(set(g.values())), len(titles) - 1)

    def test_flow_stats(self):
        tr = [(100, 0, "B", 0.5, 30.0, "a"),               # buys YES (capped at n = 20)
              (400, 0, "S", 0.5, 10.0, "b"),               # sells YES
              (5000, 1, "B", 0.5, 5.0, "c"),               # buys NO = sells YES; less than 60 min before t1
              (7000, 0, "B", 0.5, 5.0, "d"),
              (9000, 0, "B", 0.5, 5.0, "e")]               # after t1
        f = lp.flow_stats(tr, 0, 7200, 20)
        self.assertEqual(f["trades"], 4)
        self.assertAlmostEqual(f["buy_yes_share"], 25 / 40)
        self.assertAlmostEqual(f["opp60"], 20 / 30)        # the buy at 100 s meets the sell at 400 s; the sell at 400 s
        self.assertAlmostEqual(f["side_per_30m"], 15 / 4)  # waits 6600 s; trades of the last hour do not count
        self.assertEqual(lp.flow_stats([], 0, 7200, 20)["trades"], 0)

    def test_flow_keep(self):
        cfg = lp.phase2_config()
        f = {"trades": 50, "buy_yes_share": 0.5, "opp60": 0.9, "side_per_30m": 45.0}
        self.assertEqual(lp.flow_keep(f, 20, cfg), 2)      # N = k x 20 <= 45 contracts per 30 min
        self.assertEqual(lp.flow_keep(dict(f, side_per_30m=1000.0), 20, cfg), cfg.kmax)
        self.assertEqual(lp.flow_keep(dict(f, side_per_30m=10.0), 20, cfg), 0)
        self.assertEqual(lp.flow_keep(dict(f, buy_yes_share=0.85), 20, cfg), 0)
        self.assertEqual(lp.flow_keep(dict(f, buy_yes_share=0.15), 20, cfg), 0)
        self.assertEqual(lp.flow_keep(dict(f, opp60=0.7), 20, cfg), 0)
        self.assertEqual(lp.flow_keep({"trades": 0}, 20, cfg), 0)

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.clock = Clock()
        self.metas = {c: meta(c) for c in ("X", "Y", "Z")}
        self.rw = {c: {"rate": 10.0, "v": 4.5, "min": 20.0} for c in self.metas}
        self.books = {f"Y{c}": ([(0.48, 100.0), (0.47, 100.0)], [(0.52, 100.0), (0.53, 100.0)], 0.01) for c in self.metas}
        self.fetched = []

    def gamma(self, conds):
        return {c: {"conditionId": c, "question": self.metas[c]["question"],
                    "events": [{"id": self.metas[c]["event"], "title": self.metas[c].get("title")}],
                    "clobTokenIds": json.dumps([f"Y{c}", f"N{c}"]), "feesEnabled": True, "feeType": "weather_fees",
                    "feeSchedule": {"rate": 0.05, "rebateRate": 0.25}, "createdAt": self.metas[c]["created"],
                    "endDate": self.metas[c]["end"], "active": True, "closed": False, "acceptingOrders": True}
                for c in conds if c in self.metas}

    def trades(self, c):
        self.fetched.append(c)
        now = NOW + 4 * 1800
        out = []
        for i in range(120):                               # one trade a minute over the 2 h lookback
            t = now - 7200 + 30 + i * 60
            buy = True if c == "Y" else i % 2 == 0         # Y: every taker buys YES
            out.append((t, 0, "B" if buy else "S", 0.5, 20.0 if c == "X" else 2.7, f"{c}{i}"))
        return out

    def store(self, **kw):
        cfg = lp.phase2_config(lp_dir=self.tmp, lookback_h=2.0, max_share=1.0, **kw)
        return lp.SnapStore(cfg, log=lambda *a: None, clock=self.clock, rewards_fn=lambda: self.rw,
                            books_fn=lambda toks: {t: self.books[t] for t in toks if t in self.books}, gamma_fn=self.gamma,
                            trades_fn=self.trades)

    def ranked(self, **kw):
        st = self.store(**kw)
        for i in range(5):
            st.take(NOW + i * 1800)
        return st, st.rank(NOW + 4 * 1800)

    def test_flow_filter_in_rank(self):
        st, (target, summary) = self.ranked(flow_filter=1)
        k = {m["cond"]: m["k"] for m in target}
        self.assertNotIn("Y", k)                           # one-sided
        self.assertEqual(k["Z"], 2)                        # 60 sells x 2.7 over 2 h = 40.5 a side per 30 min
        self.assertEqual(k["X"], 5)                        # dense flow: kmax
        self.assertEqual((summary["flow_checked"], summary["flow_dropped"]), (3, 1))
        self.assertEqual(st.flow["Y"]["k_max"], 0)

    def test_flow_filter_off_by_default(self):
        st, (target, summary) = self.ranked()
        self.assertEqual(self.fetched, [])
        self.assertIn("Y", {m["cond"] for m in target})
        self.assertNotIn("flow_checked", summary)

    def test_related_filter_in_rank(self):
        self.metas["X"]["title"] = "Which math problems will AI solve in 2026?"
        self.metas["Y"]["title"] = "How many more Millennium Prize Problems will AI solve in 2026?"
        st = self.store(related_filter=1)
        st.take(NOW)
        for e, t in _filler_titles().items():              # the rest of the rewarded events (word frequencies)
            st.meta[e] = {"event": e, "event_title": t}
        for i in range(1, 5):
            st.take(NOW + i * 1800)
        target, summary = st.rank(NOW + 4 * 1800)
        conds = {m["cond"] for m in target}
        self.assertEqual(len(conds & {"X", "Y"}), 1)
        self.assertIn("Z", conds)
        self.assertEqual(summary["groups_merged"], 1)
        self.assertEqual(st.meta["X"]["event_title"], "Which math problems will AI solve in 2026?")


class PaperLifetimeTest(unittest.TestCase):
    """Phase 3 paper fill model: an order cancelled before the tape is read still gets the trades of its lifetime."""

    def run_case(self, lifetime, poll_at=30.0):
        clock = Clock()
        tape = [(NOW + 5, 0, "S", 0.47, 10.0, "k1"),        # sells YES through our 0.48 bid while it stands
                (NOW + 15, 0, "S", 0.45, 10.0, "k2")]       # after the re-price, through neither bid
        ex = lp.PaperExec(trades_fn=lambda c: [r for r in tape if r[0] <= clock()], lifetime=lifetime, clock=clock)
        m = {"cond": "C1"}

        async def go():
            oid = await ex.place(m, "bid", 0.48, 20.0)
            clock.t = NOW + 10
            await ex.cancel(m, oid)                         # re-priced before the poll
            await ex.place(m, "bid", 0.44, 20.0)
            clock.t = NOW + poll_at
            return oid, await ex.fills([m])
        return asyncio.run(go())

    def test_phase2_misses_the_cancelled_order(self):
        _, f = self.run_case(0)
        self.assertEqual(f, [])

    def test_lifetime_fills_the_cancelled_order(self):
        oid, f = self.run_case(1)
        self.assertEqual([(x["order"], x["side"], x["price"], x["size"], x["ts"]) for x in f], [(oid, "bid", 0.48, 10.0, NOW + 5)])

    def test_cancelled_orders_expire(self):
        _, f = self.run_case(1, poll_at=10 + lp.PaperExec.GONE_KEEP_S + 1)
        self.assertEqual(f, [])

    def test_late_fill_of_a_cancelled_order_keeps_the_new_one(self):
        clock = Clock()
        cfg = lp.phase2_config(lp_dir=tempfile.mkdtemp())
        j = lp.Journal(os.path.join(cfg.lp_dir, "paper.jsonl"))
        t = lp.LPTest(cfg, lp.PaperExec(trades_fn=lambda c: []), j, [mk("C1")], books_fn=lambda toks: {}, log=lambda *a: None,
                      clock=clock)
        s = t.st["C1"]
        s.orders["bid"] = ("paper-2", 0.44, NOW, 20.0)
        t.apply_fill({"order": "paper-1", "mkt": "C1", "side": "bid", "price": 0.48, "size": 10.0, "ts": NOW, "done": True})
        self.assertEqual(s.yes, 10.0)
        self.assertEqual(s.orders["bid"][0], "paper-2")
        j.close()


class LiveAccountingTest(unittest.TestCase):
    """Live: wallet equity every 10 minutes, rewards of every market of the day, both in the phase 2/3 report."""

    def test_equity_and_earnings(self):
        clock = Clock()
        cfg = lp.phase3_config(lp_dir=tempfile.mkdtemp())
        j = lp.Journal(os.path.join(cfg.lp_dir, "live.jsonl"), clock=clock)

        class Ex(FakeEx):
            cash = 300.0

            async def collateral(self):
                return self.cash

            async def earnings(self, day):
                return {"C1": 1.5, "GONE": 2.0}            # GONE left the test during the day

        ex = Ex()
        t = lp.LPTest(cfg, ex, j, [mk("C1")], books_fn=lambda toks: {"YC1": ([(0.48, 100.0)], [(0.52, 100.0)], 0.01)},
                      log=lambda *a: None, clock=clock)
        clock.t = NOW - 300                                # just before midnight UTC of the next day? (any day change)
        day0 = time.strftime("%Y-%m-%d", time.gmtime(clock.t))

        async def go():
            await t.step(clock.t, {"C1": {"rate": 10.0, "v": 4.5, "min": 20.0}})
            ex.cash = 310.0
            clock.t += 86400                                 # the next day, 24 h later
            await t.step(clock.t, {"C1": {"rate": 10.0, "v": 4.5, "min": 20.0}})
        asyncio.run(go())
        ev = journal_events(j)
        eq = [e for e in ev if e["event"] == "equity"]
        self.assertEqual(len(eq), 2)
        self.assertAlmostEqual(eq[0]["collateral"], 300.0)
        self.assertAlmostEqual(eq[1]["equity"] - eq[0]["equity"], 10.0)
        earn = [e for e in ev if e["event"] == "earnings"]
        self.assertEqual(earn[0]["day"], day0)
        self.assertEqual(earn[0]["by_market"], {"C1": 1.5, "GONE": 2.0})
        j.close()


class Phase3CapitalTest(unittest.TestCase):
    """Live 26 Nov: pairs below N were never merged and did not count toward the reserve, so two-sided quoting
    locked the whole wallet in YES + NO pairs (USDC $3.29 left, every order refused)."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.clock = Clock()
        self.cfg = lp.phase3_config(lp_dir=self.tmp, poll_s=0.0, sample_s=0.0)
        self.ex = FakeEx()
        self.j = lp.Journal(os.path.join(self.tmp, "live.jsonl"))
        self.t = lp.LPTest(self.cfg, self.ex, self.j, [mk("C1"), mk("C2")],
                           books_fn=lambda toks: {t: ([(0.48, 100.0)], [(0.52, 100.0)], 0.01) for t in toks},
                           log=lambda *a: None, clock=self.clock)

    def step(self, dt=0.0):
        self.clock.t += dt
        asyncio.run(self.t.step(self.clock.t, {c: {"v": 4.5, "min": 20.0, "rate": 10.0} for c in self.t.st}))

    def test_preset(self):
        self.assertEqual((self.cfg.merge_min_shares, self.cfg.reserve_counts_pairs), (5.0, 1))
        c2 = lp.phase2_config(lp_dir=self.tmp)
        self.assertEqual((c2.merge_min_shares, c2.reserve_counts_pairs), (0.0, 0))   # phase 2 replays unchanged

    def test_pairs_merged_from_five(self):
        self.step()
        s = self.t.st["C1"]
        s.yes, s.no = 7.0, 6.0                              # 6 pairs, N = 20
        self.step(1)
        self.assertEqual(self.ex.merged, [("C1", 6.0)])
        self.assertEqual((s.yes, s.no), (1.0, 0.0))
        s.yes, s.no = 4.0, 4.0                              # below 5: left alone
        self.step(1)
        self.assertEqual(len(self.ex.merged), 1)

    def test_pairs_count_toward_reserve(self):
        self.step()
        self.assertIsNotNone(self.t.st["C2"].orders["bid"])
        self.ex.merge = lambda m, pairs: asyncio.sleep(0, result=0.0)   # merges failing: the pairs stay
        s = self.t.st["C1"]
        s.yes = s.no = 100.0                                # $100 locked = the reserve (capital 300 - quotes 200)
        self.step(1)
        self.assertIsNone(self.t.st["C2"].orders["bid"])   # flat market: no side may grow a position
        self.assertIsNone(self.t.st["C2"].orders["ask"])


class LiveTakeTest(unittest.TestCase):
    """LiveExec.take: the closing order is a FAK market BUY sized in USDC (polymarket-client refuses `shares` for a
    BUY: every live close failed on 25 Nov), and the shares bought come from the order's taking amount."""

    def client(self, resp=None, fill=None, exc=None):
        class C:
            def __init__(self):
                self.bal = {"YC1": 0.0, "NC1": 0.0}
                self.sent = []

            async def get_balance_allowance(self, asset_type, token_id):
                return types.SimpleNamespace(balance=int(self.bal[token_id] * 1e6))

            async def place_market_order(self, **kw):
                self.sent.append(kw)
                if exc:
                    raise exc
                if fill:
                    self.bal[kw["token_id"]] += fill
                return resp
        return C()

    def take(self, c, side, size, bids, asks):
        log = []
        ex = lp.LiveExec(c, log=log.append)
        return asyncio.run(ex.take(mk("C1"), side, size, bids, asks, wait_s=1.5)), log

    def test_long_yes_buys_no_with_usdc(self):
        resp = types.SimpleNamespace(ok=True, taking_amount=Decimal("20"), making_amount=Decimal("10.6"), status="matched")
        c = self.client(resp, fill=20.0)
        r, log = self.take(c, "ask", 20.0, [(0.47, 50.0)], [(0.49, 50.0)])
        self.assertEqual(c.sent, [{"token_id": "NC1", "side": "BUY", "amount": "10.60", "max_price": "0.55",
                                   "order_type": "FAK"}])
        self.assertNotIn("shares", c.sent[0])
        self.assertAlmostEqual(r["size"], 20.0)
        self.assertAlmostEqual(r["price"], 0.47)           # YES terms: 1 - 10.60 / 20
        self.assertAlmostEqual(r["fee"], 20.0 * 0.05 * 0.53 * 0.47)
        self.assertIn("closing order filled", log[-1])

    def test_long_no_buys_yes_partial_fill(self):
        resp = types.SimpleNamespace(ok=True, taking_amount=Decimal("12.5"), making_amount=Decimal("6.25"), status="matched")
        r, _ = self.take(self.client(resp, fill=12.5), "bid", 30.0, [(0.47, 50.0)], [(0.49, 12.0), (0.51, 50.0)])
        self.assertAlmostEqual(r["size"], 12.5)            # deeper fills buy fewer shares; the rest closes later
        self.assertAlmostEqual(r["price"], 0.5)

    def test_small_lot_spends_the_minimum(self):
        resp = types.SimpleNamespace(ok=True, taking_amount=Decimal("6"), making_amount=Decimal("0.9"), status="matched")
        c = self.client(resp, fill=6.0)
        self.take(c, "bid", 5.0, [(0.12, 50.0)], [(0.15, 50.0)])
        self.assertEqual((c.sent[0]["token_id"], c.sent[0]["amount"], c.sent[0]["max_price"]), ("YC1", "1.00", "0.17"))

    def test_wallet_fallback_when_amounts_missing(self):
        resp = types.SimpleNamespace(ok=True, taking_amount=Decimal("0"), making_amount=Decimal("0"), status="delayed")
        r, _ = self.take(self.client(resp, fill=19.0), "ask", 20.0, [(0.47, 50.0)], [(0.49, 50.0)])
        self.assertAlmostEqual(r["size"], 19.0)
        self.assertAlmostEqual(r["price"], 0.47)           # no amounts: the best price

    def test_place_refused_by_exchange_keeps_other_orders(self):
        class RequestRejectedError(Exception):
            def __init__(self, msg, status):
                super().__init__(msg)
                self.status = status

        class C:
            cancelled = []

            async def place_limit_order(self, **kw):
                raise RequestRejectedError("not enough balance / allowance", 400)

            async def cancel_market_orders(self, market):
                self.cancelled.append(market)

        log = []
        ex = lp.LiveExec(C(), log=log.append)
        self.assertIsNone(asyncio.run(ex.place(mk("C1"), "bid", 0.48, 20.0)))
        self.assertEqual(C.cancelled, [])                  # nothing was placed: the market's orders stay
        self.assertIn("place rejected", log[-1])

    def test_rejected_and_failed(self):
        # a FAK that matched nothing is the book, not an error (phase 6): {size 0, unfilled}
        rej = types.SimpleNamespace(ok=False, code="fak_not_filled", message="no orders found to match")
        r, log = self.take(self.client(rej), "ask", 20.0, [(0.47, 50.0)], [(0.49, 50.0)])
        self.assertEqual((r["size"], r["unfilled"]), (0.0, "FAK matched nothing"))
        self.assertIn("taker close did not fill", log[-1])
        rej = types.SimpleNamespace(ok=False, code="balance", message="not enough balance / allowance")
        r, log = self.take(self.client(rej), "ask", 20.0, [(0.47, 50.0)], [(0.49, 50.0)])
        self.assertIsNone(r)                               # a real rejection: an error
        self.assertIn("closing order rejected: balance", log[-1])
        r, log = self.take(self.client(exc=RuntimeError("down")), "ask", 20.0, [(0.47, 50.0)], [(0.49, 50.0)])
        self.assertIsNone(r)
        self.assertIn("closing order failed", log[-1])
        r, _ = self.take(self.client(), "ask", 20.0, [], [(0.49, 50.0)])
        self.assertEqual(r["unfilled"], "empty book")      # no bids to sell into

    def test_buy_close_within_the_limit(self):
        c = self.client(types.SimpleNamespace(ok=True, taking_amount="20", making_amount="10.6"), fill=20.0)
        ex = lp.LiveExec.__new__(lp.LiveExec)
        ex.c, ex.log, ex.MIN_TAKE_USD = c, (lambda *_: None), 1.0
        ex.balances = lambda m, fresh=False: asyncio.sleep(0, (c.bal["YC1"], c.bal["NC1"]))
        r = asyncio.run(ex.take(mk("C1"), "ask", 20.0, [(0.47, 50.0)], [(0.49, 50.0)], wait_s=1.5, limit=0.40))
        self.assertEqual(c.sent[-1]["max_price"], "0.55")   # NO at most 1 - 0.47 + 0.02, under the cap 1 - 0.40
        r = asyncio.run(ex.take(mk("C1"), "ask", 20.0, [(0.47, 50.0)], [(0.49, 50.0)], wait_s=1.5, limit=0.50))
        self.assertEqual(r["unfilled"], "no orders within the limit")   # best bid 0.47 below the floor 0.50
        self.assertEqual(len(c.sent), 1)                   # nothing sent


class LiveCheckTest(unittest.TestCase):
    """lp-live-check: keys, wallet, allowance and a far-from-market post-only order placed and cancelled."""

    def run_check(self, cash, allow, cfg=None, token_allow=10 ** 12, broken_sdk=False):
        log = []
        built = []

        class C:
            async def get_balance_allowance(self, asset_type, token_id=None):
                class B:
                    balance = int(cash * 1e6)
                    allowances = {"exchange": allow if asset_type == "COLLATERAL" else token_allow}
                return B()

            async def create_market_order(self, *, token_id, side, amount=None, shares=None, min_price=None,
                                          max_price=None, order_type="FAK"):
                if broken_sdk or (side == "BUY" and amount is None) or (side == "SELL" and shares is None):
                    raise ValueError("amount is required for BUY market orders.")
                built.append((token_id, side, amount, shares))

            def list_account_trades(self, after):
                class P:
                    async def iter_items(self):
                        for i in range(3):
                            yield i
                return P()

            async def close(self):
                pass

        class Ex:
            c = C()
            placed, cancelled = [], []

            async def place(self, m, side, price, size):
                self.placed.append((m["cond"], side, price, size))
                return "oid-1"

            async def scoring(self, oids):
                return {o: True for o in oids}

            async def cancel(self, m, oid):
                self.cancelled.append(oid)
                return "one"

            async def _cancel_market(self, cond):
                pass

            async def earnings(self, day):
                return {"X": 1.0}

            async def reward_pct(self):
                return {}
        ex = Ex()

        async def create(*a, **k):
            return ex
        gm = {"C1": {"conditionId": "C1", "question": "Will it rain?", "events": [{"id": "E1"}],
                     "clobTokenIds": json.dumps(["Y1", "N1"]), "active": True, "closed": False, "acceptingOrders": True,
                     "orderMinSize": 5}}
        with mock.patch.object(lp.LiveExec, "create", create), \
                mock.patch.object(lp, "rewards_config", lambda: {"C1": {"rate": 10.0, "v": 4.5, "min": 20.0}}), \
                mock.patch.object(lp, "gamma_markets", lambda conds: gm), \
                mock.patch.object(lp, "books", lambda toks: {"Y1": ([(0.45, 100.0)], [(0.47, 100.0)], 0.01)}):
            rc = asyncio.run(lp.live_check(cfg or lp.phase4_config(), out=log.append))
        self.built = built
        return rc, log, ex

    def test_ok(self):
        rc, log, ex = self.run_check(300.0, 10 ** 12)
        self.assertEqual(rc, 0)
        self.assertEqual(ex.placed, [("C1", "bid", 0.35, 5.0)])      # 10 ticks below the best bid, exchange minimum
        self.assertEqual(ex.cancelled, ["oid-1"])
        self.assertEqual([(b[0], b[1]) for b in self.built], [("Y1", "SELL"), ("N1", "BUY")])   # built, never posted
        self.assertTrue(any(x.startswith("9. note: no relayer key") for x in log))
        self.assertFalse(any(x.startswith("8. taker close test") for x in log))     # phases 4-7: no real trade
        self.assertIn("RESULT: OK", log[-1])

    def test_phase8_sells_on_the_real_exchange(self):
        calls = []

        async def trip(ex, m, bids, asks, out=print, **kw):
            calls.append((m["yes"], m["no"], bids[0][0], asks[0][0]))
            return True
        with mock.patch.object(lp, "sell_round_trip", trip):
            rc, log, _ = self.run_check(300.0, 10 ** 12, cfg=lp.phase8_config())
        self.assertEqual((rc, calls), (0, [("Y1", "N1", 0.45, 0.47)]))
        self.assertTrue(any(x.startswith("8. taker close test on the real exchange") for x in log))

        async def fail(*a, **kw):
            return False
        with mock.patch.object(lp, "sell_round_trip", fail):
            rc, log, _ = self.run_check(300.0, 10 ** 12, cfg=lp.phase8_config())
        self.assertEqual(rc, 1)
        self.assertTrue(any("the taker close test failed" in x for x in log))

    def test_taker_close_contract_is_checked(self):
        rc, log, _ = self.run_check(300.0, 10 ** 12, broken_sdk=True)
        self.assertEqual(rc, 1)
        self.assertTrue(any("taker close order cannot be built" in x for x in log))

    def test_selling_needs_the_token_allowance(self):
        rc, log, _ = self.run_check(300.0, 10 ** 12, token_allow=0)
        self.assertEqual(rc, 1)
        self.assertTrue(any("no conditional token allowance" in x for x in log))

    def test_phase3_needs_a_relayer_key(self):
        rc, log, _ = self.run_check(300.0, 10 ** 12, cfg=lp.phase3_config())
        self.assertEqual(rc, 1)
        self.assertTrue(any("merges pairs only through the relayer" in x for x in log))

    def test_short_wallet_and_no_allowance(self):
        rc, log, _ = self.run_check(100.0, 0)
        self.assertEqual(rc, 1)
        self.assertTrue(any("below 90%" in x for x in log))
        self.assertTrue(any("no USDC allowance" in x for x in log))


class EarningsCommandTest(unittest.TestCase):
    def test_every_complete_day_and_every_market(self):
        data = tempfile.mkdtemp()
        os.makedirs(os.path.join(data, "live"))
        t0 = time.time() - 2.5 * 86400
        with open(os.path.join(data, "live", "live.jsonl"), "w") as f:
            f.write(json.dumps({"ts": t0, "event": "start", "markets": ["A"]}) + "\n")

        class C:
            async def close(self):
                pass

        class Ex:
            c = C()

            async def earnings(self, day):
                return {"A": 1.0, "B": 2.5}              # B joined the rolling portfolio later

        async def fake():
            return Ex()
        with mock.patch.object(lp, "_live_exec", fake), mock.patch.dict(os.environ, {"POLYBOT_DATA": data}), \
                mock.patch("builtins.print"):
            lp.cli("lp-earnings", [])
        ev = lp.load_events(os.path.join(data, "live"), "live")
        earn = [e for e in ev if e["event"] == "earnings"]
        days = [e["day"] for e in earn]
        self.assertEqual(days[0], time.strftime("%Y-%m-%d", time.gmtime(t0)))
        self.assertEqual(days[-1], time.strftime("%Y-%m-%d", time.gmtime(time.time() - 86400)))
        self.assertEqual(len(days), len(set(days)))
        self.assertEqual(earn[0]["by_market"], {"A": 1.0, "B": 2.5})


class Phase4SafetyTest(unittest.TestCase):
    """Phase 4 (26 Nov, after the live loss): sell-to-reduce (no pairs, no merges), liquidation on the loss stop, the
    per-market loss and markout blocks, the volatility cap, the fill cooldown, the equity stop, weather local time."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.clock = Clock()
        self.cfg = lp.phase4_config(lp_dir=self.tmp, poll_s=0.0, sample_s=0.0)
        self.ex = FakeEx()
        self.j = lp.Journal(os.path.join(self.tmp, "live.jsonl"))
        self.books = {"YC1": ([(0.48, 100.0)], [(0.52, 100.0)], 0.01), "YC2": ([(0.38, 100.0)], [(0.42, 100.0)], 0.01)}

    def make(self, markets=None, **kw):
        for k, v in kw.items():
            setattr(self.cfg, k, v)
        return lp.LPTest(self.cfg, self.ex, self.j, markets or [mk("C1")],
                         books_fn=lambda toks: {t: self.books[t] for t in toks if t in self.books},
                         log=lambda *a: None, clock=self.clock)

    def step(self, t, dt=0.0):
        self.clock.t += dt
        asyncio.run(t.step(self.clock.t, {c: {"v": 4.5, "min": s.m["min"], "rate": 10.0} for c, s in t.st.items()}))

    def fill(self, t, cond, side, price, size, sell=False):
        oid = t.st[cond].orders[side][0]
        self.ex.inject = [{"order": oid, "mkt": cond, "side": side, "price": price, "size": size, "ts": self.clock.t,
                           "done": True, "sell": sell}]

    def test_preset(self):
        c = lp.phase4_config(lp_dir=self.tmp)
        self.assertEqual((c.phase, c.sell_to_reduce, c.liquidate_on_stop, c.equity_stop), (4, 1, 1, 1))
        self.assertEqual(c.inv_fifo, 1)                                       # phase 3 FIFO lots kept
        self.assertEqual((c.exit_improve_ticks, c.reduce_improve_always), (0, 0))   # never inside the spread
        self.assertEqual((c.wx_local_stop_h, c.kmax, c.inv_flatten_h), (0.0, 1, 2.0))
        self.assertEqual(lp.phase3_config(lp_dir=self.tmp).sell_to_reduce, 0)

    def test_reducing_side_sells_the_token_held(self):
        t = self.make(fill_cooldown_s=0.0)
        self.step(t)
        self.assertFalse(t.st["C1"].orders["ask"][4])      # flat: the ask buys NO as before
        self.fill(t, "C1", "bid", 0.48, 20.0)
        self.step(t, 1)
        self.step(t, 1)
        s = t.st["C1"]
        self.assertEqual((s.yes, s.no), (20.0, 0.0))
        self.assertTrue(s.orders["ask"][4])                 # long YES: the ask now SELLs the 20 YES held
        o = self.ex.orders[s.orders["ask"][0]]
        self.assertTrue(o["sell"])
        self.fill(t, "C1", "ask", 0.51, 20.0, sell=True)
        self.step(t, 1)
        self.assertEqual((s.yes, s.no), (0.0, 0.0))         # no pair: nothing to merge
        self.assertAlmostEqual(s.cash, 20 * (0.51 - 0.48))
        self.assertEqual(self.ex.merged, [])
        ev = journal_events(self.j)
        self.assertTrue(any(e["event"] == "fill" and e.get("sell") for e in ev))
        t2 = lp.LPTest(self.cfg, FakeEx(), lp.Journal(os.path.join(self.tmp, "x.jsonl")), [], books_fn=lambda k: {},
                       log=lambda *a: None, clock=self.clock)
        t2.restore([{"event": "rebalance", "ts": NOW, "target": ["C1"], "markets": {"C1": mk("C1")}, "exiting": {}}] + ev)
        self.assertEqual((t2.st["C1"].yes, t2.st["C1"].no), (0.0, 0.0))
        self.assertAlmostEqual(t2.st["C1"].cash, s.cash)

    def test_taker_close_sells(self):
        t = self.make(fill_cooldown_s=0.0)
        self.step(t)
        self.fill(t, "C1", "bid", 0.48, 20.0)
        self.step(t, 1)
        self.step(t, 1)
        self.step(t, 7200)                                   # held 2 h: closed by taker, selling the YES held
        s = t.st["C1"]
        fl = [e for e in journal_events(self.j) if e["event"] == "flatten"]
        self.assertEqual(len(fl), 1)
        self.assertTrue(fl[0]["sell"])
        self.assertEqual((s.yes, s.no), (0.0, 0.0))

    def test_stop_liquidates_every_position(self):
        t = self.make(fill_cooldown_s=0.0, market_loss_usd=0.0)
        self.step(t)
        self.fill(t, "C1", "bid", 0.48, 20.0)
        self.step(t, 1)
        t.st["C1"].cash -= 100.0                            # a loss beyond the stop
        self.step(t, 120)
        self.assertTrue(t.stopped)
        self.assertIsNotNone(t.liquidating)                 # the stop is checked at the end of a pass
        self.step(t, 5)
        self.assertIsNone(t.liquidating)                    # the next pass closed everything
        s = t.st["C1"]
        self.assertAlmostEqual(s.pos(), 0.0)
        ev = journal_events(self.j)
        self.assertEqual([e["event"] for e in ev if e["event"] in ("stop", "liquidate", "flatten", "liquidated")],
                         ["stop", "liquidate", "flatten", "liquidated"])
        self.assertEqual([e for e in ev if e["event"] == "flatten"][0]["reason"], "stop: liquidate")

    def test_liquidation_retries_until_flat(self):
        t = self.make(fill_cooldown_s=0.0, market_loss_usd=0.0)
        self.step(t)
        self.fill(t, "C1", "bid", 0.48, 20.0)
        self.step(t, 1)
        t.st["C1"].cash -= 100.0
        calls = []
        real = self.ex.take

        async def flaky(m, side, size, bids, asks, **kw):
            calls.append(size)
            return None if len(calls) == 1 else await real(m, side, size, bids, asks, **kw)
        self.ex.take = flaky
        self.step(t, 120)
        self.step(t, 5)
        self.assertIsNotNone(t.liquidating)                 # the first try failed: still liquidating
        self.step(t, 5)
        self.assertEqual(len(calls), 1)                     # waits flatten_retry_s
        self.step(t, 60)
        self.assertEqual(len(calls), 2)
        self.assertIsNone(t.liquidating)
        self.assertAlmostEqual(t.st["C1"].pos(), 0.0)

    def test_market_loss_blocks_and_closes(self):
        t = self.make([mk("C1"), mk("C2")], fill_cooldown_s=0.0)
        self.step(t)
        self.fill(t, "C1", "bid", 0.48, 20.0)
        self.step(t, 1)
        t.st["C1"].cash -= 7.0                              # its own PnL below -6
        self.step(t, 1)
        self.assertIn("C1", t.blocked)
        self.assertAlmostEqual(t.st["C1"].pos(), 0.0)       # closed by taker at once
        self.assertIsNotNone(t.st["C2"].orders["bid"])      # the other market keeps quoting
        t.apply_rebalance([mk("C1"), mk("C2")], {}, self.clock.t)
        self.assertNotIn("C1", t.target)                    # never selected again in this run
        self.step(t, 1)
        self.assertIsNone(t.st["C1"].orders["bid"])

    def test_markout_kill(self):
        t = self.make(fill_cooldown_s=0.0)
        self.step(t)
        t.st["C1"].mk_usd = -3.5
        self.step(t, 1)
        self.assertEqual(t.blocked.get("C1"), "toxic flow")

    def test_volatility_cap_withdraws_the_growing_side(self):
        t = self.make(fill_cooldown_s=0.0)
        s = t.st["C1"]
        s.mids = [(self.clock.t - 1800 + 60 * i, 0.5 + (0.03 if i % 2 else -0.03)) for i in range(30)]
        self.step(t)                                        # sigma ~ 0.06 x sqrt(60) per hour: 4 / (2 x sigma) < 20
        self.assertIsNone(s.orders["bid"])
        self.assertIsNone(s.orders["ask"])
        s.mids = [(self.clock.t - 1800 + 60 * i, 0.5) for i in range(30)]
        self.step(t, 1)
        self.assertIsNotNone(s.orders["bid"])               # calm: both sides back

    def test_fill_cooldown(self):
        t = self.make()
        self.step(t)
        self.fill(t, "C1", "bid", 0.48, 20.0)
        self.step(t, 1)
        s = t.st["C1"]
        self.step(t, 1)
        self.assertIsNone(s.orders["bid"])                  # the side that filled would grow the position: paused
        self.assertIsNotNone(s.orders["ask"])               # the reducing side stays
        self.step(t, 300)
        self.assertIsNotNone(s.orders["bid"])

    def test_equity_stop(self):
        class Ex(FakeEx):
            cash = 300.0

            async def collateral(self):
                return self.cash

            async def balances(self, m):
                return (0.0, 0.0)
        self.ex = Ex()
        t = self.make()
        self.step(t)
        self.assertEqual(t.equity0, 300.0)
        self.ex.cash = 230.0                                # the wallet lost $70, the internal MTM sees nothing
        self.step(t, 61)
        self.assertTrue(t.stopped.startswith("equity_stop"))

    def test_weather_local_time(self):
        q = "Will the highest temperature in Seoul (Incheon) be 15°C on November 26?"
        at = time.mktime(time.strptime("2026-11-26 00:05", "%Y-%m-%d %H:%M")) - time.timezone   # 09:05 KST
        self.assertAlmostEqual(lp.wx_local_hours(q, at), 9 + 5 / 60, places=3)
        self.assertAlmostEqual(lp.wx_local_hours(q, at - 86400), 9 + 5 / 60 - 24, places=3)
        self.assertIsNone(lp.wx_local_hours("Will BTC be above 100k on November 26?", at))
        q2 = "Will the highest temperature in Dallas be between 54-55°F on November 26?"
        self.assertAlmostEqual(lp.wx_local_hours(q2, at), 18 + 5 / 60 - 24, places=3)      # 18:05 on 25 Nov in Dallas

    def test_weather_measured_day_exit(self):
        q = "Will the highest temperature in Seoul (Incheon) be 15°C on November 26?"
        self.clock.t = time.mktime(time.strptime("2026-11-26 00:05", "%Y-%m-%d %H:%M")) - time.timezone
        t = self.make([mk("C1", q=q)], wx_local_stop_h=6.0)
        self.step(t)
        ex = [e for e in journal_events(self.j) if e["event"] == "exit"]
        self.assertEqual(ex[0]["reason"], "weather measured day")
        self.assertNotIn("place", [e["event"] for e in journal_events(self.j)])   # never quoted
        self.assertNotIn("C1", t.st)                                               # flat, so it left at once


class Phase5FairValueTest(unittest.TestCase):
    """H11 in the loop (phase 5): quotes follow the fair value of polybot.wxfair (here a fixed fake)."""
    Q = "Will the highest temperature in Seoul (Incheon) be 15°C on January 20?"

    class Fair:
        def __init__(self):
            self.p, self.refreshed = 0.5, []

        def refresh(self, questions, now):
            self.refreshed.append(now)

        def value(self, q, now):
            if self.p is None or "temperature" not in q:
                return None
            return {"p": self.p, "mu": 15.0, "sigma": 1.0, "m_obs": None, "h_end": 30.0, "models": 2, "obs": 0}

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.clock = Clock()
        self.cfg = lp.phase5_config(lp_dir=self.tmp, poll_s=0.0, sample_s=0.0, fill_cooldown_s=0.0, market_loss_usd=0.0,
                                    fv_on=1)
        self.ex = FakeEx()
        self.j = lp.Journal(os.path.join(self.tmp, "paper.jsonl"))
        self.fair = self.Fair()
        self.t = lp.LPTest(self.cfg, self.ex, self.j, [mk("C1", q=self.Q)],
                           books_fn=lambda toks: {t: ([(0.48, 100.0)], [(0.52, 100.0)], 0.01) for t in toks},
                           log=lambda *a: None, clock=self.clock, fair=self.fair)

    def step(self, dt=0.0):
        self.clock.t += dt
        asyncio.run(self.t.step(self.clock.t, {c: {"v": 4.5, "min": 20.0, "rate": 10.0} for c in self.t.st}))

    def quotes(self):
        o = self.t.st["C1"].orders
        return (o["bid"] is not None, o["ask"] is not None)

    def test_preset(self):
        c = lp.phase5_config(lp_dir=self.tmp)
        self.assertEqual((c.phase, c.fv_on, c.weather_only, c.pos_limit_mult, c.market_loss_usd), (5, 0, 1, 1.0, 4.0))
        self.assertEqual((c.sell_to_reduce, c.wx_local_stop_h), (1, 0.0))   # phase 4 kept

    def test_sides_follow_the_edge(self):
        self.step()
        self.assertEqual(self.quotes(), (True, True))              # fair 0.50 = mid: both sides
        self.fair.p = 0.60                                           # YES cheap by the model
        self.step(1)
        self.assertEqual(self.quotes(), (True, False))
        self.fair.p = 0.40                                           # YES dear by the model
        self.step(1)
        self.assertEqual(self.quotes(), (False, True))
        self.fair.p = 0.80                                           # hard disagreement: stand aside
        self.step(1)
        self.assertEqual(self.quotes(), (False, False))
        ev = [e for e in journal_events(self.j) if e["event"] == "fair"]
        self.assertEqual([round(e["edge"], 2) for e in ev], [0.0, 0.1, -0.1, 0.3])
        self.assertTrue(self.fair.refreshed)

    def test_position_against_the_model_is_closed(self):
        self.step()
        oid = self.t.st["C1"].orders["bid"][0]
        self.ex.inject = [{"order": oid, "mkt": "C1", "side": "bid", "price": 0.48, "size": 20.0, "ts": self.clock.t, "done": True}]
        self.step(1)
        self.assertEqual(self.t.st["C1"].pos(), 20.0)
        self.fair.p = 0.20                                           # long YES, the model says it is worth 0.20
        self.step(1)
        fl = [e for e in journal_events(self.j) if e["event"] == "flatten"]
        self.assertEqual(fl[0]["reason"], "fair value against the position")
        self.assertAlmostEqual(self.t.st["C1"].pos(), 0.0)

    def test_no_data_no_quotes(self):
        self.fair.p = None
        self.step()
        self.assertEqual(self.quotes(), (False, False))

    def test_position_cap_is_n(self):
        self.step()
        oid = self.t.st["C1"].orders["bid"][0]
        self.ex.inject = [{"order": oid, "mkt": "C1", "side": "bid", "price": 0.48, "size": 20.0, "ts": self.clock.t, "done": True}]
        self.step(1)
        self.step(1)
        self.assertEqual(self.quotes(), (False, True))               # long N: the bid may not grow it further


class Phase6Test(unittest.TestCase):
    """Phase 6: weather quoted only 72-36 h before the local measured day, only in the allowed cities, never in the
    blocked ones, "highest" markets only; position at most N and market loss $4 from phase 5."""
    # NOW = 2027-01-15 08:00 UTC = 01:00 in Denver (UTC-7)
    IN = "Will the highest temperature in Denver be between 40-41°F on January 17?"        # 47 h before: in the window
    BEFORE = "Will the highest temperature in Denver be between 40-41°F on January 19?"    # 95 h before
    AFTER = "Will the highest temperature in Denver be between 40-41°F on January 16?"     # 23 h before
    SEOUL = "Will the highest temperature in Seoul (Incheon) be 5°C on January 17?"
    CHICAGO = "Will the highest temperature in Chicago be between 40-41°F on January 17?"
    LOWEST = "Will the lowest temperature in Denver be between 20-21°F on January 17?"

    def test_preset(self):
        c = lp.phase6_config(lp_dir=tempfile.mkdtemp())
        self.assertEqual((c.phase, c.weather_only, c.pos_limit_mult, c.market_loss_usd, c.fv_on), (6, 1, 1.0, 4.0, 0))
        self.assertEqual(c.wx_cities_block, "seoul,tokyo,helsinki,paris,wellington")
        self.assertEqual((c.event_markets_max, c.event_loss_usd, c.wx_kinds), (0, 8.0, "highest"))

    def test_filter(self):
        c = lp.phase6_config(lp_dir=tempfile.mkdtemp())
        self.assertEqual(lp.wx_allowed(c, self.IN, NOW), (True, "", "in"))
        self.assertEqual(lp.wx_allowed(c, self.BEFORE, NOW)[2], "before")
        self.assertEqual(lp.wx_allowed(c, self.AFTER, NOW)[2], "after")
        self.assertFalse(lp.wx_allowed(c, self.SEOUL, NOW)[0])             # blocked
        self.assertFalse(lp.wx_allowed(c, self.CHICAGO, NOW)[0])           # not in the allow list
        self.assertFalse(lp.wx_allowed(c, self.LOWEST, NOW)[0])            # "highest" only
        self.assertFalse(lp.wx_allowed(c, "Will BTC be above 100k on January 17?", NOW)[0])
        c.wx_cities_allow = ""                                              # without an allow list: all but the blocked
        self.assertTrue(lp.wx_allowed(c, self.CHICAGO, NOW)[0])
        self.assertFalse(lp.wx_allowed(c, self.SEOUL, NOW)[0])

    def make(self, q):
        self.tmp = tempfile.mkdtemp()
        self.clock = Clock()
        cfg = lp.phase6_config(lp_dir=self.tmp, poll_s=0.0, sample_s=0.0, fill_cooldown_s=0.0)
        self.j = lp.Journal(os.path.join(self.tmp, "paper.jsonl"))
        self.ex = FakeEx()
        return lp.LPTest(cfg, self.ex, self.j, [mk("C1", q=q)], log=lambda *a: None, clock=self.clock,
                         books_fn=lambda toks: {t: ([(0.48, 100.0)], [(0.52, 100.0)], 0.01) for t in toks})

    def step(self, t, dt=0.0):
        self.clock.t += dt
        asyncio.run(t.step(self.clock.t, {c: {"v": 4.5, "min": 20.0, "rate": 10.0} for c in t.st}))

    def test_quotes_only_in_the_window(self):
        t = self.make(self.IN)
        self.step(t)
        self.assertIsNotNone(t.st["C1"].orders["bid"])
        self.assertIsNotNone(t.st["C1"].orders["ask"])
        t = self.make(self.BEFORE)
        self.step(t)
        self.assertEqual(t.st["C1"].orders, {"bid": None, "ask": None})
        self.assertIsNone(t.st["C1"].exit_since)                           # waits for its window
        self.step(t, (95 - 71) * 3600)                                      # 71 h before: inside now
        self.assertIsNotNone(t.st["C1"].orders["bid"])

    def test_window_over_and_blocked_city_exit(self):
        for q, reason in ((self.AFTER, "early window over"), (self.SEOUL, "city seoul not allowed"),
                          (self.LOWEST, "lowest markets not allowed")):
            t = self.make(q)
            self.step(t)
            ev = [e for e in journal_events(self.j) if e["event"] == "exit"]
            self.assertEqual(ev[0]["reason"], reason)
            self.assertNotIn("place", [e["event"] for e in journal_events(self.j)])

    def test_selection(self):
        st = StoreTest()
        st.setUp()
        qs = {"IN": self.IN, "IN2": "Will the highest temperature in Denver be between 42-43°F on January 17?",
              "SOON": "Will the highest temperature in Denver be between 40-41°F on January 18?",   # 73 h before
              "BEFORE": self.BEFORE, "AFTER": self.AFTER, "SEOUL": self.SEOUL, "CHICAGO": self.CHICAGO,
              "LOWEST": self.LOWEST}
        st.metas = {c: meta(c, q=q, event="E17" if c in ("IN", "IN2") else f"E{c}") for c, q in qs.items()}
        st.rw = {c: {"rate": 10.0, "v": 4.5, "min": 20.0} for c in qs}
        st.books = {f"Y{c}": ([(0.48, 100.0), (0.47, 100.0)], [(0.52, 100.0), (0.53, 100.0)], 0.01) for c in qs}
        cfg = lp.phase6_config(lp_dir=st.tmp, lookback_h=2.0, min_comp_levels=0)
        store = lp.SnapStore(cfg, log=lambda *a: None, clock=st.clock, rewards_fn=lambda: st.rw,
                             books_fn=lambda toks: {t: st.books[t] for t in toks if t in st.books}, gamma_fn=st.gamma)
        now = NOW - 2 * 3600                                                 # 23:00 in Denver on 14 January
        for i in range(5):
            store.take(now - (4 - i) * 1800)
        target, _ = store.rank(now)
        # in the window, or entering it before the next rebalance (3 h); two buckets of one event (no event limit)
        self.assertEqual(sorted(m["cond"] for m in target), ["IN", "IN2", "SOON"])

    def test_event_loss(self):
        self.tmp = tempfile.mkdtemp()
        self.clock = Clock()
        cfg = lp.phase6_config(lp_dir=self.tmp, poll_s=0.0, sample_s=0.0, fill_cooldown_s=0.0, market_loss_usd=0.0,
                               markout_kill_usd=0.0, inv_reduce_h=0.0, inv_flatten_h=0.0, vol_risk_usd=0.0)
        self.j = lp.Journal(os.path.join(self.tmp, "paper.jsonl"))
        self.ex = FakeEx()
        q2 = "Will the highest temperature in Denver be between 42-43°F on January 17?"
        books = {"YC1": ([(0.48, 100.0)], [(0.52, 100.0)], 0.01), "YC2": ([(0.48, 100.0)], [(0.52, 100.0)], 0.01)}
        t = lp.LPTest(cfg, self.ex, self.j, [mk("C1", q=self.IN, event="E17"), mk("C2", q=q2, event="E17")],
                      log=lambda *a: None, clock=self.clock, books_fn=lambda toks: {x: books[x] for x in toks})
        self.step(t)
        fill = lambda c: {"order": t.st[c].orders["bid"][0], "mkt": c, "side": "bid", "price": 0.48, "size": 20.0,
                          "ts": self.clock.t, "done": True}
        self.ex.inject = [fill("C1")]
        self.step(t, 1)
        books["YC1"] = ([(0.24, 100.0)], [(0.26, 100.0)], 0.01)            # C1 -$4.60: below the $8 event limit
        self.step(t, 1)
        self.assertEqual(t.blocked, {})
        self.ex.inject = [fill("C2")]
        self.step(t, 1)
        books["YC2"] = ([(0.24, 100.0)], [(0.26, 100.0)], 0.01)            # together -$9.20
        self.step(t, 1)
        self.assertEqual(t.blocked, {"C1": "event loss", "C2": "event loss"})
        self.assertEqual(t.blocked_events, {"E17"})
        # the price fell 0.50 -> 0.25 within the half hour: the bids (0.24) are under the reference floor, so the
        # closes wait with their sell quotes resting; when the reference has caught up, they close
        ev = journal_events(self.j)
        self.assertFalse(any(e["event"] == "flatten" for e in ev))
        self.assertTrue(any(e["event"] == "close_wait" and e["kind"] == "beyond the floor" for e in ev))
        self.assertEqual(t.errors, 0)
        for _ in range(4):
            self.step(t, 600)
        self.assertEqual(sum(1 for e in journal_events(self.j) if e["event"] == "flatten"), 2)
        # a restart keeps the event blocked
        t2 = lp.LPTest(cfg, self.ex, lp.Journal(os.path.join(self.tmp, "paper2.jsonl")), [], log=lambda *a: None,
                       clock=self.clock, books_fn=lambda toks: {x: books[x] for x in toks})
        t2.restore(journal_events(self.j))
        self.assertEqual(t2.blocked_events, {"E17"})

    def test_rule_check(self):
        m = lambda q: {"q": q, "N": 20.0}
        ev = [{"event": "rebalance", "ts": NOW, "markets": {"IN": m(self.IN), "AFTER": m(self.AFTER), "SEOUL": m(self.SEOUL)},
               "exiting": {}},
              {"event": "place", "ts": NOW, "mkt": "IN", "side": "bid"},
              {"event": "place", "ts": NOW, "mkt": "SEOUL", "side": "bid"},            # a blocked city: a violation
              {"event": "exit", "ts": NOW, "mkt": "AFTER", "reason": "early window over"},
              {"event": "place", "ts": NOW, "mkt": "AFTER", "side": "ask"},            # reduce-only after the exit
              {"event": "pnl", "ts": NOW, "positions": {"IN": [30.0, 0.0], "AFTER": [0.0, 10.0]}},
              {"event": "block", "ts": NOW, "mkt": "IN", "reason": "event loss"}]
        r = lp.phase6_check(ev)
        self.assertEqual((r["places"], r["bad"], r["max_pos_n"]), (3, 1, 1.5))
        self.assertEqual(r["bad_first"][0]["mkt"], "SEOUL")
        self.assertEqual(r["blocks"], {"event loss": 1})
        self.assertEqual(r["cities"], {"denver": 1, "seoul": 1})
        from polybot import service
        md = "\n".join(service._phase2_lines(ev, NOW, phase=6))
        self.assertIn("правила фазы 6", md)
        self.assertIn("(критерий: не меньше $10)", md)

    def safety(self, books, start_h=-46.0, **kw):
        """A phase 6 test with a long 20 YES bought at 0.48 at start_h before the Denver day of 17 Jan."""
        self.tmp = tempfile.mkdtemp()
        self.clock = Clock(NOW + (47 + start_h) * 3600)
        cfg = lp.phase6_config(lp_dir=self.tmp, poll_s=0.0, sample_s=0.0, fill_cooldown_s=0.0, **kw)
        self.j = lp.Journal(os.path.join(self.tmp, "paper.jsonl"), clock=self.clock)
        self.ex = FakeEx()
        self.books = books
        t = lp.LPTest(cfg, self.ex, self.j, [mk("C1", q=self.IN, event="E17")], log=lambda *a: None, clock=self.clock,
                      books_fn=lambda toks: {x: self.books[x] for x in toks})
        self.step(t)
        self.ex.inject = [{"order": t.st["C1"].orders["bid"][0], "mkt": "C1", "side": "bid", "price": 0.48, "size": 20.0,
                           "ts": self.clock.t, "done": True}]
        self.step(t, 1)
        return t

    def ev(self, kind):
        return [e for e in journal_events(self.j) if e["event"] == kind]

    def test_one_sided_book_trips_no_limit(self):
        # the bids under 0.48 are pulled: the mid of the book is 0.275 (-$4.10), but the book is not narrow
        books = {"YC1": ([(0.48, 100.0)], [(0.52, 100.0)], 0.01)}
        t = self.safety(books, stop_loss_usd=4.0)
        books["YC1"] = ([(0.04, 100.0)], [(0.51, 100.0)], 0.01)
        self.step(t, 5)
        self.assertEqual((t.blocked, t.stopped, self.ev("flatten")), ({}, None, []))
        self.assertAlmostEqual(t.pnl_mark(), 20 * (0.50 - 0.48), places=6)    # marked at the last narrow mid
        books["YC1"] = ([(0.26, 100.0)], [(0.28, 100.0)], 0.01)   # a narrow book at 0.27: a real fall, -$4.20
        self.step(t, 5)
        self.assertEqual(t.blocked, {"C1": "market loss"})

    def test_thin_book_close_stops_at_the_floor(self):
        books = {"YC1": ([(0.48, 100.0)], [(0.52, 100.0)], 0.01)}
        t = self.safety(books, start_h=-36.5)
        books["YC1"] = ([(0.47, 3.0), (0.30, 5.0), (0.05, 100.0)], [(0.51, 100.0)], 0.01)   # narrow at 0.49
        for dt in (1800, 3600):                             # -36 h: exit; -35 h: the exit window's taker close
            self.step(t, dt)
        fl = self.ev("flatten")
        self.assertEqual([(round(e["price"], 2), e["size"]) for e in fl], [(0.47, 3.0)])  # floor 0.49 - 0.10
        self.assertAlmostEqual(fl[0]["limit"], 0.39)
        self.assertAlmostEqual(t.st["C1"].pos(), 17.0)
        books["YC1"] = ([(0.30, 5.0), (0.05, 100.0)], [(0.51, 100.0)], 0.01)   # the 3 at 0.47 are gone
        self.step(t, 1)
        self.step(t, 61)
        self.assertEqual(len(self.ev("flatten")), 1)        # nothing sold at 0.30 or 0.05
        self.assertEqual(t.errors, 0)
        self.assertEqual(self.ev("close_wait")[-1]["kind"], "beyond the floor")
        self.assertEqual(t.st["C1"].orders["ask"][1:4:2], (0.51, 17.0))   # the sell quote keeps resting

    def test_empty_bids_hold_to_resolution(self):
        books = {"YC1": ([(0.48, 100.0)], [(0.52, 100.0)], 0.01)}
        t = self.safety(books, start_h=-36.5)
        books["YC1"] = ([], [(0.51, 100.0)], 0.01)
        calls = []
        real = self.ex.take

        async def spy(*a, **kw):
            calls.append(kw.get("limit"))
            return await real(*a, **kw)
        self.ex.take = spy
        for _ in range(6):                                  # -36 h .. -33.5 h
            self.step(t, 1800)
        self.assertEqual((calls, t.errors), ([], 0))       # nothing sent into an empty book, no error
        self.assertTrue(t.close_waits > 0)
        self.assertEqual(t.st["C1"].orders["ask"][1], 0.51)  # the sell quote rests
        self.step(t, 34 * 3600)                             # the measured day has started (hold_until_h = 0)
        self.step(t, 1)
        self.assertEqual(t.st["C1"].orders, {"bid": None, "ask": None})   # no quotes any more
        self.assertAlmostEqual(t.st["C1"].pos(), 20.0)     # held to resolution
        reb = {"event": "rebalance", "ts": 0, "markets": {"C1": {"q": self.IN, "N": 20.0}}, "exiting": {}}
        r = lp.phase6_check([reb] + journal_events(self.j))
        self.assertEqual((r["held_to_resolution"], r["bad"]), (1, 0), r["bad_first"])
        self.assertGreater(r["close_waits"], 0)
        books["YC1"] = ([(0.45, 100.0)], [(0.47, 100.0)], 0.01)   # bids come back above the floor: sold
        self.step(t, 120)
        self.step(t, 120)
        self.assertNotIn("C1", t.st)

    def test_exit_quote_on_an_empty_side(self):
        books = {"YC1": ([(0.48, 100.0)], [(0.52, 100.0)], 0.01)}
        t = self.safety(books, start_h=-36.5)
        books["YC1"] = ([(0.30, 100.0)], [], 0.01)          # no asks at all (and bids below the floor)
        self.step(t, 1800)
        self.assertEqual(t.st["C1"].orders["ask"][1], 0.5)    # the sell quote at the reference price
        self.assertEqual(t.errors, 0)

    def test_quote_capital_counts_quoting_markets_only(self):
        self.tmp = tempfile.mkdtemp()
        self.clock = Clock()
        cfg = lp.phase6_config(lp_dir=self.tmp, poll_s=0.0, sample_s=0.0)
        self.j = lp.Journal(os.path.join(self.tmp, "paper.jsonl"))
        t = lp.LPTest(cfg, FakeEx(), self.j, [mk("C1", q=self.IN, quote_cap=20.0), mk("C2", q=self.BEFORE, quote_cap=30.0)],
                      log=lambda *a: None, clock=self.clock,
                      books_fn=lambda toks: {x: ([(0.48, 100.0)], [(0.52, 100.0)], 0.01) for x in toks})
        t.target = {"C1", "C2"}
        self.step(t)
        self.assertEqual(t.win_cap[-1], 20.0)              # C2 waits for its window: not counted

    def test_window_ends_while_quoting(self):
        t = self.make(self.IN)
        self.step(t)
        oid = t.st["C1"].orders["bid"][0]
        self.ex.inject = [{"order": oid, "mkt": "C1", "side": "bid", "price": 0.48, "size": 20.0, "ts": self.clock.t, "done": True}]
        self.step(t, 1)
        self.step(t, 12 * 3600)                                             # 35 h before: the window is over
        ev = journal_events(self.j)
        self.assertEqual([e["reason"] for e in ev if e["event"] == "exit"], ["early window over"])
        self.assertTrue(any(e["event"] == "flatten" for e in ev))           # the position is closed
        self.assertNotIn("C1", t.st)                                         # flat and exited: the market left


class Phase7Test(unittest.TestCase):
    """Phase 7: weather markets from their creation to 24 h before the local measured day, every city, only with a
    reward now; the selection takes fresh markets (the latest snapshot, a 1 h window, every 30 min)."""
    # NOW = 2027-01-15 08:00 UTC; Paris (UTC+1): 17 Jan starts 16 Jan 23:00 UTC (-39 h), 16 Jan at -15 h
    IN = "Will the highest temperature in Paris be 5°C on January 17?"
    IN2 = "Will the highest temperature in Seoul (Incheon) be 1°C on January 17?"     # 17 Jan starts 16 Jan 15:00 UTC
    LATE = "Will the highest temperature in Paris be 5°C on January 16?"
    LOW = "Will the lowest temperature in Paris be 1°C on January 17?"

    def store(self, fresh=1, **kw):
        st = StoreTest()
        st.setUp()
        qs = {"IN": self.IN, "LATE": self.LATE, "LOW": self.LOW, "NORW": self.IN.replace("5°C", "6°C")}
        st.metas = {c: meta(c, q=q, event="EP17" if c in ("IN", "NORW") else f"E{c}", created_h=-2.0) for c, q in qs.items()}
        st.rw = {c: {"rate": 10.0, "v": 4.5, "min": 20.0} for c in ("IN", "LATE", "LOW")}   # NORW: no reward
        st.books = {f"Y{c}": ([(0.48, 100.0), (0.47, 100.0)], [(0.52, 100.0), (0.53, 100.0)], 0.01) for c in qs}
        self.st = st
        cfg = lp.phase7_config(lp_dir=st.tmp, fresh_select=fresh, **kw)
        calls = []

        def gamma(conds):
            calls.append(sorted(conds))
            return st.gamma(conds)
        self.gamma_calls = calls
        return lp.SnapStore(cfg, log=lambda *a: None, clock=st.clock, rewards_fn=lambda: st.rw,
                            books_fn=lambda toks: {t: st.books[t] for t in toks if t in st.books}, gamma_fn=gamma)

    def test_preset(self):
        c = lp.phase7_config(lp_dir=tempfile.mkdtemp())
        self.assertEqual((c.phase, c.wx_window_end_h, c.wx_cities_allow, c.wx_cities_block, c.wx_kinds), (7, -24.0, "", "", "highest"))
        self.assertEqual((c.fresh_select, c.lookback_h, c.rebalance_h, c.min_comp_levels), (1, 1.0, 0.5, 0.0))
        self.assertEqual((c.pos_limit_mult, c.market_loss_usd, c.taker_floor, c.event_loss_usd), (1.0, 4.0, 0.10, 8.0))

    def add_new(self):
        new = "Will the highest temperature in Paris be 7°C on January 17?"     # created after the first snapshot
        self.st.metas["NEW"] = meta("NEW", q=new, event="EP17", created_h=-0.2)
        self.st.rw["NEW"] = {"rate": 10.0, "v": 4.5, "min": 20.0}
        self.st.books["YNEW"] = ([(0.48, 100.0)], [(0.52, 100.0)], 0.01)

    def test_a_new_market_is_selected_at_once(self):
        store = self.store(max_share=1.0)                           # (two markets: no 40% share cap)
        store.take(NOW - 1800)
        self.add_new()
        store.take(NOW)
        self.assertEqual(self.gamma_calls[-1], ["NEW"])          # only the new market's metadata is fetched
        self.assertTrue(store.warm(NOW))                          # a 1 h window: warm after two snapshots
        target, summary = store.rank(NOW)
        # rewarded, "highest", inside the window (-39 h): IN and NEW (two buckets of one event); not LATE (-15 h,
        # after -24 h), not LOW ("lowest"), not NORW (no reward)
        self.assertEqual(sorted(m["cond"] for m in target), ["IN", "NEW"])
        self.assertGreater(summary["available_cap"], 0)
        self.assertEqual(summary["available_markets"], 2)

    def test_phase6_rule_misses_new_markets(self):
        old = self.store(fresh=0, max_share=1.0)                 # candidates from the window's first snapshot
        old.take(NOW - 1800)
        self.add_new()
        old.meta["NEW"] = lp.meta_of(self.st.gamma(["NEW"])["NEW"])     # even with its metadata known
        old.take(NOW)
        self.assertNotIn("NEW", [m["cond"] for m in old.rank(NOW)[0]])

    def test_keep_bonus(self):
        store = self.store(quote_budget_usd=25.0, max_share=1.0)    # room for one market
        self.st.metas["S"] = meta("S", q=self.IN2, event="ES17", created_h=-2.0)
        self.st.rw["S"] = {"rate": 11.0, "v": 4.5, "min": 20.0}     # pays a little more than IN (10)
        self.st.books["YS"] = ([(0.48, 100.0), (0.47, 100.0)], [(0.52, 100.0), (0.53, 100.0)], 0.01)
        for t in (NOW - 1800, NOW):
            store.take(t)
        free = store.rank(NOW)[0]
        self.assertEqual([m["cond"] for m in free], ["S"])
        kept = store.rank(NOW, keep={"IN"})[0]                     # IN already quoted: 1.25 x 10 > 11, it stays
        self.assertEqual([m["cond"] for m in kept], ["IN"])
        self.assertAlmostEqual(kept[0]["m1_usd_day"] * 11 / 10, free[0]["m1_usd_day"], places=3)   # without the bonus
        self.assertEqual([m["cond"] for m in store.rank(NOW, keep={"LOW"})[0]], ["S"])

    def test_exit_at_minus_24_h(self):
        tmp = tempfile.mkdtemp()
        clock = Clock(NOW + 14.5 * 3600)                    # Paris 17 Jan: -24.5 h
        cfg = lp.phase7_config(lp_dir=tmp, poll_s=0.0, sample_s=0.0)
        j = lp.Journal(os.path.join(tmp, "paper.jsonl"), clock=clock)
        t = lp.LPTest(cfg, FakeEx(), j, [mk("C1", q=self.IN, event="EP17")], log=lambda *a: None, clock=clock,
                      books_fn=lambda toks: {x: ([(0.48, 100.0)], [(0.52, 100.0)], 0.01) for x in toks})
        rate = lambda: {c: {"v": 4.5, "min": 20.0, "rate": 10.0} for c in t.st}
        asyncio.run(t.step(clock.t, rate()))
        self.assertIsNotNone(t.st["C1"].orders["bid"])
        clock.t += 3600                                      # -23.5 h
        asyncio.run(t.step(clock.t, rate()))
        self.assertEqual([e["reason"] for e in journal_events(j) if e["event"] == "exit"], ["early window over"])
        r = lp.phase6_check([{"event": "rebalance", "ts": 0, "markets": {"C1": {"q": self.IN, "N": 20.0}}, "exiting": {}}]
                            + journal_events(j), cfg)
        self.assertEqual(r["bad"], 0)


class Phase8Test(unittest.TestCase):
    """Phase 8: phase 7 live and small; markets with a reward of $10 a day or more; |YES - NO| bounded by 2N even
    when re-priced orders fill late (phase 7 paper: 2.4 N); the money of a live run in status.md."""
    IN = Phase7Test.IN

    def make(self, books):
        self.tmp = tempfile.mkdtemp()
        self.clock = Clock(NOW)
        cfg = lp.phase8_config(lp_dir=self.tmp, poll_s=0.0, sample_s=0.0, fill_cooldown_s=0.0, vol_risk_usd=0.0)
        self.j = lp.Journal(os.path.join(self.tmp, "paper.jsonl"), clock=self.clock)
        self.ex = FakeEx()
        self.books = books
        return lp.LPTest(cfg, self.ex, self.j, [mk("C1", q=self.IN, event="EP17")], log=lambda *a: None, clock=self.clock,
                         books_fn=lambda toks: {x: self.books[x] for x in toks})

    def step(self, t, dt=0.0):
        self.clock.t += dt
        asyncio.run(t.step(self.clock.t, {c: {"v": 4.5, "min": 20.0, "rate": 10.0} for c in t.st}))

    def test_late_fills_of_repriced_orders_stay_within_2n(self):
        books = {"YC1": ([(0.48, 100.0)], [(0.52, 100.0)], 0.01)}
        t = self.make(books)
        self.step(t)
        o1 = t.st["C1"].orders["bid"][0]
        books["YC1"] = ([(0.49, 100.0)], [(0.53, 100.0)], 0.01)          # the best bid moves: re-priced
        self.step(t, 5)
        o2 = t.st["C1"].orders["bid"][0]
        self.assertNotEqual(o1, o2)
        self.assertEqual(t.st["C1"].inflight_sizes(self.clock.t, 180.0), (20.0, 20.0))   # both cancelled sides may fill
        books["YC1"] = ([(0.50, 100.0)], [(0.54, 100.0)], 0.01)          # again: 0 + 20 + 20 + 20 > 2N
        self.step(t, 5)
        self.assertIsNone(t.st["C1"].orders["bid"])                       # the bid waits
        # the worst case arrives: both cancelled bids filled late
        self.ex.inject = [{"order": o, "mkt": "C1", "side": "bid", "price": p, "size": 20.0, "ts": self.clock.t, "done": True}
                          for o, p in ((o1, 0.48), (o2, 0.49))]
        self.step(t, 1)
        self.assertLessEqual(t.st["C1"].pos(), 40.0 + 1e-9)               # at most 2N
        self.assertEqual(t.st["C1"].inflight_sizes(self.clock.t, 180.0)[0], 0.0)
        self.assertIsNone(t.st["C1"].orders["bid"])                       # long 2N: no bid at all
        # phase 7 (no bound) would have re-quoted the bid after the second re-price
        t7 = lp.LPTest(lp.phase7_config(lp_dir=tempfile.mkdtemp(), poll_s=0.0, sample_s=0.0, fill_cooldown_s=0.0,
                                        vol_risk_usd=0.0), FakeEx(), lp.Journal(os.path.join(tempfile.mkdtemp(), "p.jsonl")),
                       [mk("C1", q=self.IN, event="EP17")], log=lambda *a: None, clock=self.clock,
                       books_fn=lambda toks: {x: self.books[x] for x in toks})
        for b in (0.48, 0.49, 0.50):
            books["YC1"] = ([(b, 100.0)], [(b + 0.04, 100.0)], 0.01)
            asyncio.run(t7.step(self.clock.t, {"C1": {"v": 4.5, "min": 20.0, "rate": 10.0}}))
            self.clock.t += 5
        self.assertIsNotNone(t7.st["C1"].orders["bid"])

    def test_inflight_expires(self):
        books = {"YC1": ([(0.48, 100.0)], [(0.52, 100.0)], 0.01)}
        t = self.make(books)
        self.step(t)
        for b in (0.49, 0.50):
            books["YC1"] = ([(b, 100.0)], [(b + 0.04, 100.0)], 0.01)
            self.step(t, 5)
        self.assertIsNone(t.st["C1"].orders["bid"])
        self.step(t, 181)                                                 # no late fill came: quoting again
        self.assertIsNotNone(t.st["C1"].orders["bid"])

    def test_reward_floor(self):
        st = Phase7Test()
        store = st.store(max_share=1.0, min_rate_usd=10.0)
        st.st.rw["LOW"]["rate"] = 0.0
        st.st.metas["CHEAP"] = meta("CHEAP", q="Will the highest temperature in Paris be 9°C on January 17?", event="EP17",
                                    created_h=-2.0)
        st.st.rw["CHEAP"] = {"rate": 6.0, "v": 4.5, "min": 20.0}           # rewarded, but under $10 a day
        st.st.books["YCHEAP"] = ([(0.48, 100.0)], [(0.52, 100.0)], 0.01)
        for t in (NOW - 1800, NOW):
            store.take(t)
        self.assertEqual([m["cond"] for m in store.rank(NOW)[0]], ["IN"])
        store.cfg.min_rate_usd = 0.0
        self.assertEqual(sorted(m["cond"] for m in store.rank(NOW)[0]), ["CHEAP", "IN"])

    def test_live_money(self):
        day = lambda h: NOW + h * 3600
        ev = [{"event": "equity", "ts": day(0), "equity": 200.0},
              {"event": "m1", "ts": day(1), "usd": 10.0}, {"event": "m1", "ts": day(2), "usd": 5.0},
              {"event": "markout", "ts": day(1), "horizon": 600, "markout": 0.01, "size": 20.0},
              {"event": "markout", "ts": day(1), "horizon": 600, "markout": -0.02, "size": 10.0},
              {"event": "markout", "ts": day(1), "horizon": 60, "markout": 0.5, "size": 10.0},
              {"event": "fill", "ts": day(1)},
              {"event": "earnings", "ts": day(20), "day": time.strftime("%Y-%m-%d", time.gmtime(day(1))), "by_market": {"C1": 12.0}},
              {"event": "equity", "ts": day(21), "equity": 211.5}]
        r = lp.live_money(ev)
        self.assertEqual((r["paid"], r["m1_paid_days"], r["ratio"], r["equity0"], r["equity"]), (12.0, 15.0, 0.8, 200.0, 211.5))
        self.assertAlmostEqual(r["days"][0]["markout600_c"], 0.0)          # (20 x 1 c - 10 x 2 c) / 30
        from polybot import service
        md = "\n".join(service._live_lines(ev))
        self.assertIn("Live: деньги (фаза 8)", md)
        self.assertIn("**0.80**", md)


class Phase8StopTest(unittest.TestCase):
    """Phase 8 (user, 2 Dec): the $30 stop is on the wallet (real money, rewards included once paid); the
    mark-to-market without the rewards stops at $45, so the strategy's trading loss alone (paid back by the rewards)
    does not stop a live run before the rewards arrive."""

    def make(self, ex):
        self.clock = Clock(NOW)
        cfg = lp.phase8_config(lp_dir=tempfile.mkdtemp(), poll_s=0.0, sample_s=0.0, equity_every_s=60.0)
        t = lp.LPTest(cfg, ex, lp.Journal(os.path.join(tempfile.mkdtemp(), "j.jsonl")), [mk("C1", q=Phase7Test.IN, event="EP17")],
                      log=lambda *a: None, clock=self.clock,
                      books_fn=lambda toks: {x: ([(0.48, 100.0)], [(0.52, 100.0)], 0.01) for x in toks})
        return t

    def step(self, t, dt=0.0):
        self.clock.t += dt
        asyncio.run(t.step(self.clock.t, {"C1": {"v": 4.5, "min": 20.0, "rate": 10.0}}))

    def test_preset(self):
        c = lp.phase8_config(lp_dir=tempfile.mkdtemp())
        self.assertEqual((c.stop_loss_usd, c.mtm_stop_usd, c.equity_stop), (30.0, 45.0, 1))
        self.assertEqual(lp.phase7_config(lp_dir=tempfile.mkdtemp()).mtm_stop_usd, 0.0)   # earlier phases unchanged

    def test_mark_to_market_stops_at_45(self):
        t = self.make(FakeEx())                             # paper: no wallet
        self.step(t)
        t.closed_pnl = -35.0                                # a trading loss beyond $30 but within $45: no stop
        self.step(t, 1)
        self.assertIsNone(t.stopped)
        t.closed_pnl = -46.0
        self.step(t, 1)
        self.assertTrue(t.stopped.startswith("stop_loss"))

    def test_wallet_stops_at_30(self):
        class Ex(FakeEx):
            cash = 197.0

            async def collateral(self):
                return self.cash

            async def balances(self, m):
                return (0.0, 0.0)
        ex = Ex()
        t = self.make(ex)
        self.step(t)
        self.assertEqual(t.equity0, 197.0)
        t.closed_pnl = -40.0                                # the trading loss without the rewards: $40
        ex.cash = 197.0 - 40.0 + 25.0                       # the wallet got $25 of rewards: down $15
        self.step(t, 61)
        self.assertIsNone(t.stopped)                        # a live run that pays its way goes on
        ex.cash = 166.0                                     # the wallet down $31: stop
        self.step(t, 61)
        self.assertTrue(t.stopped.startswith("equity_stop"))


class Phase8WalletTest(unittest.TestCase):
    """2 Dec live: the exchange's cached token balances lagged the maker fills, so the wallet read $17 low (the
    website showed no loss) and a sale of the tracked 18 / 20 tokens met 17.52 / 19.75 in the wallet and was refused.
    Now the cache is refreshed before every read, the wallet counts every position (data-api, the bot's markets as
    a floor), the tracked position follows the wallet, a sale never asks for more than the wallet holds, and a
    refused order is an error."""

    class Ex(FakeEx):
        in_book = True

        def __init__(self):
            super().__init__()
            self.cash, self.wallet_tokens, self.cached, self.pv = 197.74, {}, {}, None
            self.placed, self.reject = [], None

        async def collateral(self, fresh=False):
            return self.cash

        async def balances(self, m, fresh=False):
            src = self.wallet_tokens if fresh else self.cached
            return tuple(src.get(t, 0.0) for t in (m["yes"], m["no"]))

        async def positions_value(self):
            return self.pv

        async def place(self, m, side, price, size, sell=False):
            self.placed.append((side, price, size, sell))
            if self.reject:
                self.last_reject = self.reject
                return None
            return await super().place(m, side, price, size, sell=sell)

    def make(self):
        self.clock = Clock(NOW)
        self.ex = self.Ex()
        self.tmp = tempfile.mkdtemp()
        self.j = lp.Journal(os.path.join(self.tmp, "live.jsonl"), clock=self.clock)
        cfg = lp.phase8_config(lp_dir=self.tmp, poll_s=0.0, sample_s=0.0, equity_every_s=60.0, fill_cooldown_s=0.0,
                               vol_risk_usd=0.0)
        return lp.LPTest(cfg, self.ex, self.j, [mk("C1", q=Phase7Test.IN, event="EP17")], log=lambda *a: None,
                         clock=self.clock, books_fn=lambda toks: {x: ([(0.48, 100.0)], [(0.52, 100.0)], 0.01) for x in toks})

    def step(self, t, dt=0.0):
        self.clock.t += dt
        asyncio.run(t.step(self.clock.t, {"C1": {"v": 4.5, "min": 20.0, "rate": 10.0}}))

    def fill(self, t, size=20.0):
        oid = t.st["C1"].orders["bid"][0]
        self.ex.inject = [{"order": oid, "mkt": "C1", "side": "bid", "price": 0.48, "size": size, "ts": self.clock.t, "done": True}]
        self.ex.cash -= 0.48 * 19.75
        self.ex.wallet_tokens = {"YC1": 19.75}            # the wallet got 19.75 of the 20 the trade list reported
        self.step(t, 1)

    def test_wallet_counts_the_tokens(self):
        t = self.make()
        self.step(t)
        self.assertAlmostEqual(t.equity0, 197.74)
        self.fill(t)
        self.step(t, 61)
        eq = [e for e in journal_events(self.j) if e["event"] == "equity"][-1]
        # cash 188.26 + 19.75 tokens at mid 0.50: no phantom loss (the cached balance alone said 0 tokens)
        self.assertAlmostEqual(eq["equity"], 197.74 - 0.48 * 19.75 + 19.75 * 0.50, places=4)
        self.assertGreater(eq["equity"], 197.0)
        self.assertIsNone(t.stopped)

    def test_whole_wallet_value_with_the_bots_markets_as_floor(self):
        t = self.make()
        self.step(t)
        self.fill(t)
        self.ex.pv = 25.0                                    # data-api: more (a token of a market no longer tracked)
        self.step(t, 61)
        self.assertAlmostEqual([e for e in journal_events(self.j) if e["event"] == "equity"][-1]["positions_usd"], 25.0)
        self.ex.pv = 0.0                                     # data-api late or wrong: the bot's markets as a floor
        self.step(t, 61)
        eq = [e for e in journal_events(self.j) if e["event"] == "equity"][-1]
        self.assertAlmostEqual(eq["positions_usd"], 19.75 * 0.50, places=4)
        self.assertEqual(eq["positions_wallet"], 0.0)

    def test_sale_follows_the_wallet(self):
        t = self.make()
        self.step(t)
        self.fill(t)
        self.assertAlmostEqual(t.st["C1"].yes, 20.0)        # the trade list's count
        self.step(t, 3601)                                   # an hour later: the reducing side sells what is held
        sells = [p for p in self.ex.placed if p[3]]
        self.assertTrue(sells)
        self.assertAlmostEqual(sells[-1][2], 19.75)          # not 20: the wallet holds 19.75
        self.assertAlmostEqual(t.st["C1"].yes, 19.75)        # the tracked position follows the wallet
        rec = [e for e in journal_events(self.j) if e["event"] == "reconcile"]
        self.assertEqual(rec[0]["chain"], [19.75, 0.0])

    def test_no_adoption_right_after_a_fill(self):
        t = self.make()
        self.step(t)
        self.fill(t)
        self.ex.wallet_tokens = {}                           # the wallet has not settled the fill yet
        t._adopt(t.st["C1"], 0.0, 0.0)
        self.assertAlmostEqual(t.st["C1"].yes, 20.0)        # within a minute of the fill: kept

    def test_refused_order_is_an_error(self):
        t = self.make()
        self.ex.reject = "RequestRejectedError('not enough balance / allowance')"
        self.step(t)
        self.assertGreaterEqual(t.errors, 1)
        err = [e for e in journal_events(self.j) if e["event"] == "error"]
        self.assertIn("place rejected", err[0]["error"])


class Phase8V2Test(unittest.TestCase):
    """2 Dec live, second incident: the tokens of the new weather markets (protocol v2) read 0, the restart's
    reconcile wiped the tracked positions (false market-loss blocks) and the wallet stop fired again; a restart
    had forgotten the first stop. Now: v2 asset type, no wipe from a read below the tracked position, a stop that
    survives a restart, data-api /v2/positions."""

    def test_asset_type(self):
        self.assertEqual(lp.LiveExec.asset_type("1" + "1" * 70), "CONDITIONAL")
        v2 = "984699776824988492576382169462733414702841603064563999694974669223387725824"
        try:
            import polymarket  # noqa: F401
            self.assertEqual(lp.LiveExec.asset_type(v2), "CONDITIONAL-V2")
        except ImportError:
            self.assertEqual(lp.LiveExec.asset_type(v2), "CONDITIONAL")   # no SDK: the old answer

    def make(self):
        w = Phase8WalletTest()
        t = w.make()
        w.step(t)
        w.fill(t)
        self.w = w
        return t

    def test_a_low_read_does_not_wipe_the_position(self):
        t = self.make()
        self.w.clock.t += 120
        t._adopt(t.st["C1"], 0.0, 0.0)                     # the broken read of 2 Dec
        self.assertAlmostEqual(t.st["C1"].yes, 20.0)        # kept
        err = [e for e in journal_events(self.w.j) if e["event"] == "error"]
        self.assertIn("not adopted", err[-1]["error"])
        t._adopt(t.st["C1"], 19.75, 0.0)                    # the small fee-like difference: adopted
        self.assertAlmostEqual(t.st["C1"].yes, 19.75)
        t._adopt(t.st["C1"], 25.0, 0.0)                     # more in the wallet (a fill never seen): adopted
        self.assertAlmostEqual(t.st["C1"].yes, 25.0)

    def test_a_stop_survives_a_restart(self):
        t = self.make()
        asyncio.run(t._stop("equity_stop -38.64", -1.0, "wallet", self.w.clock.t, 30.0))
        self.assertTrue(t.liquidating)
        j = self.w.j
        ev = journal_events(j)
        t2 = self.w.make()                                  # (a new bot, a new journal)
        t2.restore(ev)
        self.assertEqual(t2.stopped, "equity_stop -38.64")
        self.assertTrue(t2.liquidating)                     # the liquidation goes on
        j.write("liquidated", left={}, pnl=0.0)
        t3 = self.w.make()
        t3.restore(journal_events(j))
        self.assertEqual((t3.stopped, t3.liquidating), ("equity_stop -38.64", None))

    def test_positions_v2(self):
        ex = lp.LiveExec.__new__(lp.LiveExec)
        ex.wallet, ex.log = "0xabc", (lambda *a: None)
        calls = []

        def req(url, *a, **k):
            calls.append(url)
            return {"data": [{"current_value": 10.5}, {"current_value": 2.25}]}
        with mock.patch.object(lp, "_req", req):
            self.assertAlmostEqual(asyncio.run(ex.positions_value()), 12.75)
        self.assertIn("/v2/positions?", calls[0])

        def gone(url, *a, **k):
            raise RuntimeError("HTTP Error 410: Gone")
        ex2 = lp.LiveExec.__new__(lp.LiveExec)
        ex2.wallet, ex2.log = "0xabc", (lambda *a: None)
        with mock.patch.object(lp, "_req", gone):
            self.assertIsNone(asyncio.run(ex2.positions_value()))
            self.assertIsNone(asyncio.run(ex2.positions_value()))      # not asked again
        self.assertTrue(ex2._positions_off)
