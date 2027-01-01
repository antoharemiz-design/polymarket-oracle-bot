"""H20 (research/PREREG_H20.md, phase 20 H20-D1 default & phase 21 H20-D2 control arm):
deep quoting (D = 1..2 ticks behind touch) + immediate post-only flip-to-maker exit at entry + 1 tick
on Phase 8 weather markets (1-3 c spread filter, automatic M1(D) ranking, free-cash reserve guard,
fills()-before-balances() reconciliation, HTTP/2 client rotation, and price-time queue=3 paper fills).
"""
import asyncio
import datetime
import json
import os
import tempfile
import time
import types
import unittest

from polybot import lp, service
from test_h13 import ISO, NOW, Clock, _Env

DAY = 86400


def _wx_gamma(conds_and_qs, now=NOW):
    out = {}
    for c, q, ev in conds_and_qs:
        out[c] = {
            "conditionId": c, "question": q,
            "events": [{"id": ev, "title": ev}],
            "clobTokenIds": json.dumps([f"Y{c}", f"N{c}"]), "feesEnabled": False,
            "createdAt": ISO(now - 3600), "endDate": ISO(now + 2 * DAY),
            "active": True, "closed": False, "acceptingOrders": True,
        }
    return out


class Phase20ConfigTest(unittest.TestCase):
    def test_phase20_is_default_and_clean_weather_base(self):
        with _Env(LP_PHASE=None, LP_CAPITAL_USD=None, LP_QUOTE_BUDGET_USD=None,
                  LP_STOP_LOSS_USD=None, LP_TEST_DAYS=None, LP_PAPER_QUEUE=None,
                  LP_QUOTE_DEPTH_TICKS=None, LP_MAX_SPREAD_C=None, LP_EXIT_AT_ENTRY_TICKS=None):
            c = lp.from_env()
        self.assertEqual(c.phase, 20)
        self.assertEqual((c.quote_depth_ticks, c.max_spread_c, c.exit_at_entry_ticks), (1, 4.0, 1))
        self.assertEqual((c.exit_entry_max_h, c.exit_entry_max_adverse_c), (0.0, 0.0))
        self.assertEqual((c.inv_reduce_h, c.inv_flatten_h, c.exit_window_h), (0.0, 12.0, 12.0))
        self.assertEqual((c.market_loss_usd, c.markout_kill_usd, c.block_after_taker_loss, c.max_open_pos_markets),
                         (4.0, 3.0, 1, 3))
        self.assertEqual((c.adopt_up_delay_s, c.adopt_resync_checks, c.adopt_resync_s, c.adopt_cash_neutral),
                         (120.0, 3, 180.0, 1))
        self.assertEqual((c.quote_budget_usd, c.capital_usd, c.stop_loss_usd, c.mtm_stop_usd),
                         (150.0, 175.0, 25.0, 35.0))
        self.assertEqual((c.pos_limit_mult, c.pos_hard_mult, c.inflight_s, c.reserve_free_cash_guard), (1.0, 2.0, 60.0, 1))
        self.assertEqual((c.paper_queue, c.test_days, c.control_phase), (3, 2.0, 21))
        # Weather Phase 8 inheritance — NO H13/H18 leaks
        self.assertEqual((c.weather_only, c.wx_window_on, c.wx_window_start_h, c.wx_window_end_h, c.wx_kinds),
                         (1, 1, -72.0, -24.0, "highest"))
        self.assertEqual((c.skip_topics, c.max_trades_day, c.max_price_range, c.flow_charge_c), ("", 0.0, 0.0, 0.0))
        self.assertEqual((c.min_trades_day, c.min_quotable, c.min_comp_levels, c.min_rate_usd, c.lookback_h,
                          c.rebalance_h, c.keep_bonus),
                         (0.0, 0.9, 2.0, 10.0, 1.0, 2.0, 1.5))

    def test_phase21_control_arm_d2(self):
        c21 = lp.phase21_config()
        self.assertEqual((c21.phase, c21.quote_depth_ticks, c21.control_phase, c21.max_spread_c,
                          c21.pos_hard_mult, c21.inflight_s, c21.min_comp_levels, c21.min_quotable,
                          c21.rebalance_h, c21.inv_flatten_h, c21.max_open_pos_markets,
                          c21.exit_entry_max_h, c21.exit_entry_max_adverse_c, c21.block_after_taker_loss),
                         (21, 2, 0, 4.0, 2.0, 60.0, 2.0, 0.9, 2.0, 12.0, 3, 0.0, 0.0, 1))
        with _Env(LP_PHASE="21"):
            e21 = lp.from_env()
        self.assertEqual((e21.phase, e21.quote_depth_ticks, e21.control_phase), (21, 2, 0))


class DepthAndSpreadFilterTest(unittest.TestCase):
    def test_targets_depth_and_max_spread(self):
        # 2c spread: mid 0.50 -> D=0 (0.49/0.51), D=1 (0.48/0.52), D=2 (0.47/0.53) inside v=4.5c
        b1, a1 = ([(0.49, 20.0)], [(0.51, 20.0)])
        self.assertEqual(lp.targets(b1, a1, 0.01, 4.5, 0.0, 20.0, depth_ticks=1, max_spread_c=4.0), (0.48, 0.52))
        self.assertEqual(lp.targets(b1, a1, 0.01, 4.5, 0.0, 20.0, depth_ticks=2, max_spread_c=4.0), (0.47, 0.53))
        # 4c spread (0.48..0.52): mid=0.50 -> D=1 is 0.47/0.53 (dist 3.0c < 4.5c), D=2 is 0.46/0.54 (dist 4.0c < 4.5c)
        b4, a4 = ([(0.48, 20.0)], [(0.52, 20.0)])
        self.assertEqual(lp.targets(b4, a4, 0.01, 4.5, 0.0, 20.0, depth_ticks=1, max_spread_c=4.0), (0.47, 0.53))
        self.assertEqual(lp.targets(b4, a4, 0.01, 4.5, 0.0, 20.0, depth_ticks=2, max_spread_c=4.0), (0.46, 0.54))
        # 5c spread (0.48..0.53) -> rejected by 1-4c filter
        b5, a5 = ([(0.48, 20.0)], [(0.53, 20.0)])
        self.assertEqual(lp.targets(b5, a5, 0.01, 4.5, 0.0, 20.0, depth_ticks=1, max_spread_c=4.0), (None, None))
        # 3c spread with D=3 (0.45..0.54, dist 4.5c >= v=4.5c) -> rejected outside zone
        b3, a3 = ([(0.48, 20.0)], [(0.51, 20.0)])
        self.assertEqual(lp.targets(b3, a3, 0.01, 4.5, 0.0, 20.0, depth_ticks=3, max_spread_c=4.0), (None, None))

    def test_weather_ranking_uses_m1_at_depth_d_and_drops_flicker(self):
        # TIGHT (1c spread, >=2 comp): high M1(D=1); WIDE4 (4c spread, crowded);
        # WIDE5 (5c spread): excluded by max_spread_c=4.0; FLICK (0-1 comp or 50% empty): dropped by min_comp/quotable.
        q1 = "Will the highest temperature in Paris be 5°C on January 17?"
        q2 = "Will the highest temperature in Paris be 6°C on January 17?"
        q3 = "Will the highest temperature in Paris be 7°C on January 17?"
        q4 = "Will the highest temperature in Paris be 8°C on January 17?"
        rw = {c: {"rate": 20.0, "v": 4.5, "min": 20.0} for c in ("TIGHT", "WIDE4", "WIDE5", "FLICK")}
        rw["FLICK"]["rate"] = 50.0
        books = {
            "YTIGHT": ([(0.49, 20.0), (0.48, 20.0)], [(0.50, 20.0), (0.51, 20.0)], 0.01),
            "YWIDE4": ([(0.48, 200.0), (0.47, 200.0)], [(0.52, 200.0), (0.53, 200.0)], 0.01),
            "YWIDE5": ([(0.48, 20.0), (0.47, 20.0)], [(0.53, 20.0), (0.54, 20.0)], 0.01),
            "YFLICK": ([(0.49, 20.0)], [(0.51, 5.0)], 0.01),  # only 1 comp >= min_size=20
        }
        gamma = lambda cs: _wx_gamma([("TIGHT", q1, "EP"), ("WIDE4", q2, "EP"),
                                      ("WIDE5", q3, "EP"), ("FLICK", q4, "EP")])

        cfg20 = lp.phase20_config(lp_dir=tempfile.mkdtemp(), quote_budget_usd=30.0)
        st20 = lp.SnapStore(cfg20, log=lambda *a: None, clock=Clock(NOW),
                            rewards_fn=lambda: rw, books_fn=lambda ts: {t: books[t] for t in ts if t in books},
                            gamma_fn=gamma)
        st20.take(NOW - 1800)
        st20.take(NOW)
        chosen20, sm20 = st20.rank(NOW)
        self.assertEqual([m["cond"] for m in chosen20], ["TIGHT"])
        self.assertEqual(sm20["available_markets"], 2)  # WIDE5 (>4c) and FLICK (<2 comp) both excluded

        e_d1 = lp.evaluate([20.0, 4.5, 20.0], [0.01, books["YTIGHT"][0], books["YTIGHT"][1]], 1,
                           depth_ticks=1, max_spread_c=4.0)
        e_d2 = lp.evaluate([20.0, 4.5, 20.0], [0.01, books["YTIGHT"][0], books["YTIGHT"][1]], 1,
                           depth_ticks=2, max_spread_c=4.0)
        self.assertAlmostEqual(chosen20[0]["m1_usd_day"], e_d1[0], places=3)
        self.assertGreater(e_d1[0], e_d2[0])

        cfg21 = lp.phase21_config(lp_dir=tempfile.mkdtemp(), quote_budget_usd=30.0)
        st21 = lp.SnapStore(cfg21, log=lambda *a: None, clock=Clock(NOW),
                            rewards_fn=lambda: rw, books_fn=lambda ts: {t: books[t] for t in ts if t in books},
                            gamma_fn=gamma)
        st21.take(NOW - 1800)
        st21.take(NOW)
        chosen21, _ = st21.rank(NOW)
        self.assertEqual([m["cond"] for m in chosen21], ["TIGHT"])
        self.assertAlmostEqual(chosen21[0]["m1_usd_day"], e_d2[0], places=3)


class H20V11FixesTest(unittest.TestCase):
    def test_1tick_reprice_oscillation_and_crash_sweep_2n_protection(self):
        tmp = tempfile.mkdtemp()
        clk = Clock(NOW)
        cfg = lp.phase20_config(lp_dir=tmp, poll_s=0.0, sample_s=0.0, fill_cooldown_s=0.0, vol_risk_usd=0.0)
        cur = {"bk": ([(0.48, 50.0)], [(0.50, 50.0)], 0.01)}
        ex = lp.PaperExec(trades_fn=lambda c: [], every_s=0.0, lifetime=1, queue=cfg.paper_queue, clock=clk)
        j = lp.Journal(os.path.join(tmp, "p.jsonl"), clock=clk)
        m = {"cond": "C1", "yes": "YC1", "no": "NC1", "N": 20.0, "v": 4.5, "min": 20.0, "rate": 20.0,
             "tick": 0.01, "mid": 0.49, "quote_cap": 20.0,
             "q": "Will the highest temperature in Paris be 5°C on January 17?"}
        t = lp.LPTest(cfg, ex, j, [m], books_fn=lambda ts: {"YC1": cur["bk"]}, log=lambda *a: None, clock=clk)
        cfgs = {"C1": {"v": 4.5, "min": 20.0, "rate": 20.0}}
        asyncio.run(t.step(clk.t, cfgs))
        self.assertEqual((t.st["C1"].orders["bid"][1], t.st["C1"].orders["ask"][1]), (0.47, 0.51))

        # 1) Moved-away cancels (0.48 -> 0.49 on bid, 0.50 -> 0.51 on ask) do NOT inflate inflight;
        #    normal 1-tick oscillation keeps both sides standing on every step (0% odd).
        seq = [(5, 0.49, 0.50, 0.48, 0.51), (10, 0.48, 0.50, 0.47, 0.51),
               (15, 0.48, 0.51, 0.47, 0.52), (20, 0.49, 0.51, 0.48, 0.52),
               (85, 0.48, 0.50, 0.47, 0.51)]
        for dt_s, bb, ba, eb, ea in seq:
            cur["bk"] = ([(bb, 50.0)], [(ba, 50.0)], 0.01)
            clk.t = NOW + dt_s
            asyncio.run(t.step(clk.t, cfgs))
            self.assertEqual((t.st["C1"].orders["bid"][1], t.st["C1"].orders["ask"][1]), (eb, ea))

        # 2) Genuine crash sweep downward (0.48 -> 0.47 -> 0.46 within 10s, touching 0.47 then 0.46)
        #    MUST still track both cancelled bids in inflight and pause the 3rd bid to cap risk <= 2N=40!
        cur["bk"] = ([(0.47, 50.0)], [(0.49, 50.0)], 0.01)
        clk.t += 5
        asyncio.run(t.step(clk.t, cfgs))
        cur["bk"] = ([(0.46, 50.0)], [(0.48, 50.0)], 0.01)
        clk.t += 5
        asyncio.run(t.step(clk.t, cfgs))
        self.assertEqual(t.st["C1"].inflight_sizes(clk.t, cfg.inflight_s)[0], 40.0)
        self.assertIsNone(t.st["C1"].orders["bid"])
        j.close()

    def test_failed_cancel_market_scope_still_tracks_inflight_even_when_moved_away(self):
        tmp = tempfile.mkdtemp()
        clk = Clock(NOW)
        cfg = lp.phase20_config(lp_dir=tmp, poll_s=0.0, sample_s=0.0, fill_cooldown_s=0.0, vol_risk_usd=0.0)
        cur = {"bk": ([(0.48, 50.0)], [(0.50, 50.0)], 0.01)}

        class FailCancelEx(lp.PaperExec):
            async def cancel(self, m, oid):
                await super().cancel(m, oid)
                return "market"

        ex = FailCancelEx(trades_fn=lambda c: [], every_s=0.0, lifetime=1, queue=cfg.paper_queue, clock=clk)
        j = lp.Journal(os.path.join(tmp, "pm.jsonl"), clock=clk)
        m = {"cond": "C1", "yes": "YC1", "no": "NC1", "N": 20.0, "v": 4.5, "min": 20.0, "rate": 20.0,
             "tick": 0.01, "mid": 0.49, "quote_cap": 20.0,
             "q": "Will the highest temperature in Paris be 5°C on January 17?"}
        t = lp.LPTest(cfg, ex, j, [m], books_fn=lambda ts: {"YC1": cur["bk"]}, log=lambda *a: None, clock=clk)
        cfgs = {"C1": {"v": 4.5, "min": 20.0, "rate": 20.0}}
        asyncio.run(t.step(clk.t, cfgs))
        cur["bk"] = ([(0.49, 50.0)], [(0.50, 50.0)], 0.01)
        clk.t += 5
        asyncio.run(t.step(clk.t, cfgs))
        # Because res == "market", unknown cancel outcome STILL conservatively records cancelled bid + ask
        self.assertEqual(t.st["C1"].inflight_sizes(clk.t, cfg.inflight_s), (20.0, 20.0))
        j.close()

    def test_4c_spread_respects_reward_zone_v(self):
        # 4c spread (0.48..0.52): D=1 places 0.47/0.53 (3.0c from mid 0.50) -> inside v=4.5c, outside v=2.5c
        b, a = ([(0.48, 20.0)], [(0.52, 20.0)])
        self.assertEqual(lp.targets(b, a, 0.01, 4.5, 0.0, 20.0, depth_ticks=1, max_spread_c=4.0), (0.47, 0.53))
        ev_in = lp.evaluate([20.0, 4.5, 20.0], [0.01, b, a], 1, depth_ticks=1, max_spread_c=4.0)
        self.assertIsNotNone(ev_in)
        self.assertGreater(ev_in[0], 0.0)
        self.assertEqual(lp.targets(b, a, 0.01, 2.5, 0.0, 20.0, depth_ticks=1, max_spread_c=4.0), (None, None))
        self.assertIsNone(lp.evaluate([20.0, 2.5, 20.0], [0.01, b, a], 1, depth_ticks=1, max_spread_c=4.0))

    def test_crosses_1e4_accepts_usdc_jitter_and_rejects_bad_trades(self):
        # 0.6699999196 NO buy -> YES 0.3300000804 vs bid 0.33 (diff 8.04e-5 <= 1e-4): accepted!
        self.assertEqual(lp.crosses((1, "B", 0.6699999196), 0.33, None), "bid")
        # 0.3399999913 YES buy vs ask 0.34 (diff 8.7e-9? 8.7e-9 -> accepted; 8e-5 -> accepted!)
        self.assertEqual(lp.crosses((0, "B", 0.33992), None, 0.34), "ask")
        # Genuinely non-crossing / sub-cent trades beyond 1e-4 (0.001, 0.005) still rejected!
        self.assertIsNone(lp.crosses((0, "B", 0.339), None, 0.34))
        self.assertIsNone(lp.crosses((0, "B", 0.335), None, 0.34))
        self.assertIsNone(lp.crosses((1, "B", 0.665), 0.33, None))
        self.assertIsNone(lp.crosses((0, "B", 0.33), 0.32, 0.34))

    def test_paper_queue3_through_uses_1e4(self):
        clock = Clock(NOW)
        tape = []
        ex = lp.PaperExec(trades_fn=lambda c: [r for r in tape if r[0] <= clock()], queue=3, clock=clock)
        ex.since = 0
        # 50 sh resting in front of us at 0.34
        ex.observe("C1", [(0.34, 50.0)], [(0.36, 50.0)], NOW)

        async def go():
            await ex.place({"cond": "C1"}, "bid", 0.34, 20.0)
            # 1) NO BUY at 0.66000001 -> YES 0.33999999, sz=30 < 50 ahead: NOT treated as through! -> 0 fill
            tape.append((NOW + 10, 1, "B", 0.66000001, 30.0, "j1"))
            clock.t = NOW + 15
            f1 = await ex.fills([{"cond": "C1"}])
            # 2) Real sweep strictly through 0.34 at YES 0.33 (sz=1) -> through=True, ahead=0 -> 20 fill
            tape.append((NOW + 20, 0, "S", 0.33, 1.0, "j2"))
            clock.t = NOW + 25
            f2 = await ex.fills([{"cond": "C1"}])
            return f1, f2

        f1, f2 = asyncio.run(go())
        self.assertEqual(f1, [])
        self.assertEqual([(x["size"], x["ahead"], x["done"]) for x in f2], [(20.0, 0.0, True)])


class PaperQueue3Test(unittest.TestCase):
    def test_exact_level_queue_and_strict_through_fill(self):
        clock = Clock(NOW)
        tape = []
        ex = lp.PaperExec(trades_fn=lambda c: [r for r in tape if r[0] <= clock()], queue=3, clock=clock)
        ex.since = 0
        # Best bid 0.49 (500 sh) sits above our 0.48 bid (which has 10 sh ahead at 0.48)
        ex.observe("C1", [(0.49, 500.0), (0.48, 10.0)], [(0.51, 500.0), (0.52, 10.0)], NOW)

        async def go():
            await ex.place({"cond": "C1"}, "bid", 0.48, 20.0)
            # 1) Trade exactly at 0.48 for 25 sh: only 10 at 0.48 is ahead (500 at 0.49 ignored!) -> 15 fill
            tape.append((NOW + 10, 0, "S", 0.48, 25.0, "k1"))
            clock.t = NOW + 15
            f1 = await ex.fills([{"cond": "C1"}])
            # 2) Small 1 sh trade strictly through 0.48 at 0.47 -> fills remaining 5 sh in full with ahead=0
            tape.append((NOW + 20, 0, "S", 0.47, 1.0, "k2"))
            clock.t = NOW + 25
            f2 = await ex.fills([{"cond": "C1"}])
            return f1, f2

        f1, f2 = asyncio.run(go())
        self.assertEqual([(x["size"], x["ahead"], x["done"]) for x in f1], [(15.0, 10.0, False)])
        self.assertEqual([(x["size"], x["ahead"], x["done"]) for x in f2], [(5.0, 0.0, True)])


class FlipToMakerExitTest(unittest.TestCase):
    def _make_test(self, **cfg_kw):
        tmp = tempfile.mkdtemp()
        clock = Clock(NOW)
        cfg = lp.phase20_config(lp_dir=tmp, poll_s=0.0, sample_s=0.0, fill_cooldown_s=0.0,
                                vol_risk_usd=0.0, taker_floor=0.10, **cfg_kw)
        ex = lp.PaperExec(trades_fn=lambda c: [], every_s=0.0, lifetime=1, queue=cfg.paper_queue, clock=clock)
        j = lp.Journal(os.path.join(tmp, "paper.jsonl"), clock=clock)
        m = {"cond": "C1", "yes": "YC1", "no": "NC1", "N": 20.0, "v": 4.5, "min": 20.0, "rate": 20.0,
             "tick": 0.01, "mid": 0.50, "quote_cap": 20.0, "event": "EP",
             "q": "Will the highest temperature in Paris be 5°C on January 17?"}
        self.cur_book = ([(0.48, 20.0)], [(0.50, 20.0)], 0.01)
        t = lp.LPTest(cfg, ex, j, [m], books_fn=lambda ts: {"YC1": self.cur_book}, log=lambda *a: None, clock=clock)
        return t, ex, j, clock, m

    def test_yes_fill_quotes_only_sell_yes_at_entry_plus_1_tick_and_ignores_mid_drop(self):
        t, ex, _, clock, m = self._make_test()
        cfgs = {"C1": {"v": 4.5, "min": 20.0, "rate": 20.0}}
        asyncio.run(t.step(clock.t, cfgs))
        # D=1 on (0.48, 0.50) -> bid 0.47, ask 0.51
        s = t.st["C1"]
        self.assertAlmostEqual(s.orders["bid"][1], 0.47)
        self.assertAlmostEqual(s.orders["ask"][1], 0.51)

        # Option A: Fill bid at 0.47; market drops -5c to (0.41, 0.43) -> stays static at entry+1 = 0.48 (no panic!)
        t.apply_fill({"order": s.orders["bid"][0], "mkt": "C1", "side": "bid", "price": 0.47,
                      "size": 20.0, "ts": clock.t, "done": True})
        self.cur_book = ([(0.41, 20.0)], [(0.43, 20.0)], 0.01)
        clock.t += 5
        asyncio.run(t.step(clock.t, cfgs))
        self.assertIsNone(s.orders["bid"])
        self.assertIsNotNone(s.orders["ask"])
        self.assertAlmostEqual(s.orders["ask"][1], 0.48)
        self.assertTrue(s.orders["ask"][4])  # sell=True

        # If book jumps above 0.48 to (0.50, 0.52), clamp to ob[0][0]+tick = 0.51 so post-only never crosses
        self.cur_book = ([(0.50, 20.0)], [(0.52, 20.0)], 0.01)
        clock.t += 5
        asyncio.run(t.step(clock.t, cfgs))
        self.assertAlmostEqual(s.orders["ask"][1], 0.51)

    def test_no_fill_quotes_only_sell_no_at_entry_minus_1_tick_times_out_at_12h_and_blocks_loss(self):
        t, ex, _, clock, m = self._make_test()
        cfgs = {"C1": {"v": 4.5, "min": 20.0, "rate": 20.0}}
        asyncio.run(t.step(clock.t, cfgs))
        s = t.st["C1"]
        # Fill our ask at YES 0.51 (= NO 0.49)
        t.apply_fill({"order": s.orders["ask"][0], "mkt": "C1", "side": "ask", "price": 0.51,
                      "size": 20.0, "ts": clock.t, "done": True})
        # On (0.48, 0.50), YES=0.50 hits oa[0][0], so post-only clamp places SELL NO at YES=0.49 (NO=0.51)
        clock.t += 5
        asyncio.run(t.step(clock.t, cfgs))
        self.assertIsNone(s.orders["ask"])
        self.assertAlmostEqual(s.orders["bid"][1], 0.49)
        self.assertTrue(s.orders["bid"][4])
        # When book is (0.49, 0.52), target SELL NO at entry+1 tick = NO 0.50 == YES 0.50 fits post-only
        self.cur_book = ([(0.49, 20.0)], [(0.52, 20.0)], 0.01)
        clock.t += 5
        asyncio.run(t.step(clock.t, cfgs))
        self.assertAlmostEqual(s.orders["bid"][1], 0.50)

        # Rebalance retires C1 -> keeps static entry+1 exit alive at +6h (Option A: 12h timeout!)
        t.apply_rebalance([], {"available_markets": 0, "available_cap": 0, "available_m1": 0}, clock.t)
        clock.t += 6 * 3600
        asyncio.run(t.step(clock.t, cfgs))
        self.assertAlmostEqual(s.pos(), -20.0)
        self.assertAlmostEqual(s.orders["bid"][1], 0.50)

        # Past 12h timeout -> flattened by taker (at oa=0.52, 1c adverse vs entry 0.51 -> anti-tilt blocks C1)
        clock.t += 6 * 3600 + 10
        asyncio.run(t.step(clock.t, cfgs))
        self.assertAlmostEqual(s.pos(), 0.0)
        self.assertEqual(t.blocked.get("C1"), "taker loss")

    def test_optional_two_tier_override_switches_to_touch_when_enabled(self):
        t, ex, _, clock, m = self._make_test(exit_entry_max_h=6.0, exit_entry_max_adverse_c=5.0)
        cfgs = {"C1": {"v": 4.5, "min": 20.0, "rate": 20.0}}
        asyncio.run(t.step(clock.t, cfgs))
        s = t.st["C1"]
        t.apply_fill({"order": s.orders["bid"][0], "mkt": "C1", "side": "bid", "price": 0.47,
                      "size": 20.0, "ts": clock.t, "done": True})
        self.cur_book = ([(0.41, 20.0)], [(0.43, 20.0)], 0.01)  # mid=0.42 (-5c >= 5c)
        clock.t += 5
        asyncio.run(t.step(clock.t, cfgs))
        self.assertAlmostEqual(s.orders["ask"][1], 0.43)


class ReserveFreeCashGuardTest(unittest.TestCase):
    def test_phase18_blackout_prevented_and_overflow_prioritized(self):
        tmp = tempfile.mkdtemp()
        clock = Clock(NOW)
        cfg = lp.phase20_config(lp_dir=tmp, poll_s=0.0, sample_s=0.0, capital_usd=175.0, quote_budget_usd=150.0,
                                fill_cooldown_s=0.0, vol_risk_usd=0.0)
        ex = lp.PaperExec(trades_fn=lambda c: [], clock=clock)
        j = lp.Journal(os.path.join(tmp, "paper.jsonl"), clock=clock)
        q = "Will the highest temperature in Paris be 5°C on January 17?"
        mkts = [{"cond": f"C{i}", "yes": f"Y{i}", "no": f"N{i}", "N": 20.0, "v": 4.5, "min": 20.0,
                 "rate": 10.0 + i, "tick": 0.01, "mid": 0.50, "quote_cap": 20.0, "m1_usd_day": 1.0 + i,
                 "event": f"E{i}", "q": q}
                for i in range(1, 5)]
        t = lp.LPTest(cfg, ex, j, mkts,
                      books_fn=lambda ts: {x: ([(0.49, 20.0)], [(0.51, 20.0)], 0.01) for x in ts},
                      log=lambda *a: None, clock=clock)
        cfgs = {f"C{i}": {"v": 4.5, "min": 20.0, "rate": 10.0 + i} for i in range(1, 5)}
        # Simulate Phase 18 scenario: $28 exposure on C1 (> $25 old reserve), C2..C4 flat
        t.st["C1"].yes = 56.0
        t.st["C1"].mid = 0.50  # $28 exposure
        asyncio.run(t.step(clock.t, cfgs))
        # Flat markets C2..C4 MUST STILL QUOTE (no 3.7h blackout!)
        for i in (2, 3, 4):
            self.assertIsNotNone(t.st[f"C{i}"].orders["bid"], f"C{i} frozen!")
            self.assertIsNotNone(t.st[f"C{i}"].orders["ask"], f"C{i} frozen!")

        # Overflow scenario: C1 uses $140 exposure -> avail = 175 - 140 - 5 = $30 -> only top 1 new market (C4, $20) quotes
        t2 = lp.LPTest(cfg, lp.PaperExec(trades_fn=lambda c: [], clock=clock),
                       lp.Journal(os.path.join(tmp, "p2.jsonl"), clock=clock), mkts,
                       books_fn=lambda ts: {x: ([(0.49, 20.0)], [(0.51, 20.0)], 0.01) for x in ts},
                       log=lambda *a: None, clock=clock)
        t2.st["C1"].yes = 280.0
        t2.st["C1"].mid = 0.50
        asyncio.run(t2.step(clock.t, cfgs))
        self.assertIsNotNone(t2.st["C4"].orders["bid"])  # highest M1/cap funded
        self.assertIsNone(t2.st["C2"].orders["bid"])     # lowest M1/cap deferred cleanly


class ReconciliationOrderTest(unittest.TestCase):
    def test_fills_polled_before_balances_eliminates_false_adopt_error(self):
        tmp = tempfile.mkdtemp()
        clock = Clock(NOW)

        class LiveLikeEx(lp.PaperExec):
            in_book = True

            def __init__(self):
                super().__init__(trades_fn=lambda c: [], clock=clock)
                self.pending_fills = []
                self.wallet = (20.0, 0.0)
                self.placed = []

            async def fills(self, markets):
                out, self.pending_fills = self.pending_fills, []
                return out

            async def balances(self, m, fresh=False):
                return self.wallet

            async def place(self, m, side, price, size, sell=False):
                self.placed.append((side, price, size, sell))
                return await super().place(m, side, price, size, sell=sell)

        ex = LiveLikeEx()
        cfg = lp.phase20_config(lp_dir=tmp, poll_s=0.0, sample_s=0.0, fill_cooldown_s=0.0, vol_risk_usd=0.0)
        j = lp.Journal(os.path.join(tmp, "live.jsonl"), clock=clock)
        q = "Will the highest temperature in Paris be 5°C on January 17?"
        m = {"cond": "C1", "yes": "YC1", "no": "NC1", "N": 20.0, "v": 4.5, "min": 20.0,
             "rate": 10.0, "tick": 0.01, "mid": 0.50, "quote_cap": 20.0, "q": q}
        t = lp.LPTest(cfg, ex, j, [m],
                      books_fn=lambda ts: {"YC1": ([(0.49, 20.0)], [(0.51, 20.0)], 0.01)},
                      log=lambda *a: None, clock=clock)
        cfgs = {"C1": {"v": 4.5, "min": 20.0, "rate": 10.0}}
        # Long 20 YES bought at 0.48 -> step 1 places SELL YES at 0.49 (since 0.49+1=0.50 > ask? wait ask=0.51 -> SELL at 0.50)
        t.apply_fill({"order": "O0", "mkt": "C1", "side": "bid", "price": 0.48, "size": 20.0, "ts": clock.t, "done": True})
        asyncio.run(t.step(clock.t, cfgs))
        sell_oid = t.st["C1"].orders["ask"][0]
        # Before next step: SELL filled on chain (wallet is now 0), trade waits in fills(), book moved to force resize check
        clock.t += 120
        ex.wallet = (0.0, 0.0)
        ex.pending_fills = [{"order": sell_oid, "mkt": "C1", "side": "ask", "price": 0.50,
                             "size": 20.0, "ts": clock.t - 1, "done": True, "sell": True}]
        ex.placed.clear()
        asyncio.run(t.step(clock.t, cfgs))
        # Must log 0 errors, reconcile tracked to 0, and NOT attempt a stale sell!
        self.assertEqual(t.errors, 0)
        self.assertAlmostEqual(t.st["C1"].yes, 0.0)
        self.assertFalse(any(p[3] for p in ex.placed))

        # Now test genuine broken 0.0 wallet read (no fill pending): STILL protects tracked position & logs error
        t.st["C1"].yes = 20.0
        t.st["C1"].last_fill = clock.t - 120
        t.st["C1"]._adopt_check = True
        ex.wallet = (0.0, 0.0)
        t._adopt(t.st["C1"], 0.0, 0.0, "before a sale")
        self.assertEqual(t.st["C1"].yes, 20.0)
        self.assertEqual(t.errors, 1)


class LiveExecHttp2ResilienceTest(unittest.TestCase):
    def test_proactive_and_reactive_http2_rotation_and_reconcile(self):
        created = []
        clock = Clock(NOW)

        class FakeSDK:
            def __init__(self, idx, fail_once_exc=None, place_exc=None):
                self.idx = idx
                self.closed = False
                self.fail_once_exc = fail_once_exc
                self.place_exc = place_exc
                self.cancels = []

            async def get_balance_allowance(self, asset_type, token_id=None):
                if self.fail_once_exc:
                    exc, self.fail_once_exc = self.fail_once_exc, None
                    raise exc
                return types.SimpleNamespace(balance=int(175 * 1e6))

            async def place_limit_order(self, **kw):
                if self.place_exc:
                    raise self.place_exc
                return types.SimpleNamespace(ok=True, order_id=f"oid-{self.idx}")

            async def cancel_market_orders(self, market):
                self.cancels.append(market)

            async def close(self):
                self.closed = True

        async def factory():
            c = FakeSDK(len(created))
            created.append(c)
            return c

        c0 = FakeSDK(0)
        created.append(c0)
        ex = lp.LiveExec(c0, log=lambda *a: None, client_factory=factory, rotate_reqs=3, rotate_s=60.0, clock=clock)

        async def go():
            # Proactive rotation on 3rd request
            await ex.collateral()
            await ex.collateral()
            self.assertEqual(ex.rotations, 0)
            await ex.collateral()
            self.assertEqual(ex.rotations, 1)
            self.assertTrue(c0.closed)
            self.assertIs(ex.c, created[1])

            # Reactive rotation + single retry on ConnectionTerminated GOAWAY in read-only collateral()
            created[1].fail_once_exc = RuntimeError("TransportError('<ConnectionTerminated error_code:0, last_stream_id:19999>')")
            cash = await ex.collateral()
            self.assertEqual(cash, 175.0)
            self.assertEqual(ex.rotations, 2)
            self.assertTrue(created[1].closed)

            # Reactive rotation on place() error -> sets needs_reconcile, rotates BEFORE _cancel_market, returns None
            created[2].place_exc = RuntimeError("ConnectionTerminated last_stream_id:19999")
            oid = await ex.place({"cond": "C1", "yes": "Y1", "no": "N1"}, "bid", 0.48, 20.0)
            self.assertIsNone(oid)
            self.assertTrue(ex.needs_reconcile)
            self.assertEqual(ex.rotations, 3)
            self.assertEqual(created[3].cancels, ["C1"])

        asyncio.run(go())


class Phase20ServiceAndReportTest(unittest.TestCase):
    def test_control_arm_launches_h20_d2_only_in_paper(self):
        tmp = tempfile.mkdtemp()
        with _Env(LP_PHASE=None):
            svc_p = service.Service(data=tmp, mode="paper", geoblock_fn=lambda: {"blocked": False})
            arm = svc_p.control_arm()
            self.assertIsNotNone(arm)
            self.assertEqual((arm.force_phase, arm.run_name), (21, "paper-control"))
            self.assertEqual((arm.config().quote_depth_ticks, arm.config().paper_queue, arm.config().control_phase),
                             (2, 3, 0))
            svc_l = service.Service(data=tmp, mode="live", geoblock_fn=lambda: {"blocked": False})
            self.assertIsNone(svc_l.control_arm())

    def test_h20_report_and_status_lines(self):
        def make_ev(mk_c=-0.5, n_entry=12, n_exit=10, flat_cost=0.0, errs=0, hours=48.0):
            ev = [{"event": "start", "ts": NOW, "quote_cap": 150.0},
                  {"event": "rebalance", "ts": NOW, "target": ["C1"], "summary": {"m1_pred": 12.0},
                   "markets": {"C1": {"q": "Paris 5C", "k": 1, "m1_usd_day": 10.0, "quote_cap": 150.0, "N": 20.0}}}]
            n_win = int(hours * 2)
            for i in range(n_win):
                t0 = NOW + i * 1800
                ev.append({"event": "window", "ts": t0 + 1800, "start": t0, "end": t0 + 1800, "m1_usd_day": 10.0,
                           "cap_target": 150.0, "markets": {"C1": {"m1_usd_day": 10.0, "fills": 0, "contracts": 0,
                                                                   "markout60": [], "rebate": 0.0, "samples": 30}}})
            ev.append({"event": "pnl", "ts": NOW, "pnl": 0.0, "positions": {"C1": [0, 0]}})
            ev.append({"event": "pnl", "ts": NOW + hours * 3600, "pnl": -1.0, "positions": {"C1": [0, 0]}})
            for i in range(n_entry):
                ts = NOW + (i + 1) * 3600
                ev.append({"event": "fill", "ts": ts, "mkt": "C1", "side": "bid", "price": 0.48, "size": 20.0, "order": f"E{i}"})
                ev.append({"event": "markout", "ts": ts + 600, "mkt": "C1", "horizon": 600, "side": "bid",
                           "price": 0.48, "size": 20.0, "mid": 0.48 + mk_c / 100.0, "markout": mk_c / 100.0})
            for i in range(n_exit):
                ev.append({"event": "fill", "ts": NOW + 4000 + i * 3600, "mkt": "C1", "side": "ask",
                           "price": 0.49, "size": 20.0, "order": f"X{i}", "sell": True})
            if errs:
                ev.append({"event": "error", "ts": NOW + 100, "error": "ValueError('bug')"})
            return ev

        ev_a = make_ev()
        ev_b = make_ev(mk_c=-0.3, n_entry=8, n_exit=7)
        rep = lp.h20_report(ev_a, ev_b, hours=48.0)
        self.assertEqual(rep["verdict"], "PASS", rep)
        self.assertEqual((rep["entry_fills"], rep["exit_fills"]), (12, 10))
        self.assertAlmostEqual(rep["maker_exit_rate"], 1.0)
        self.assertAlmostEqual(rep["b_entry_fills_day"], 4.0)

        # Fail when 600s markout < -1.5c
        bad_mk = lp.h20_report(make_ev(mk_c=-2.0), ev_b, hours=48.0)
        self.assertTrue(bad_mk["verdict"].startswith("FAIL:"), bad_mk["verdict"])

        # Status lines rendering
        tmp = tempfile.mkdtemp()
        os.makedirs(os.path.join(tmp, "paper"))
        os.makedirs(os.path.join(tmp, "paper-control"))
        with open(os.path.join(tmp, "paper", "paper.jsonl"), "w") as f:
            for e in ev_a:
                f.write(json.dumps(e) + "\n")
        with open(os.path.join(tmp, "paper-control", "paper.jsonl"), "w") as f:
            for e in ev_b:
                f.write(json.dumps(e) + "\n")
        with _Env(LP_PHASE=None, POLYBOT_MODE="paper"):
            txt = service.render_status(tmp, now=NOW + 48 * 3600)
        self.assertIn("H20 (D=1): критерии (research/PREREG_H20.md)", txt)
        self.assertIn("Ветка B (контроль H20-D2: погода, D=2 тика, flip-to-maker)", txt)


class NewRunPhase20Test(unittest.TestCase):
    def test_phase20_does_not_reuse_phase18_snapshots(self):
        import test_h13_v2 as v2
        runner = v2.NewRunTest()
        with _Env(LP_PHASE=None):
            data, out = runner.run_new_run(phase_a=18, phase_b=8, env_extra="")
        self.assertFalse(os.path.exists(os.path.join(data, "paper")))
        self.assertFalse(os.path.exists(os.path.join(data, "paper-control")))
        self.assertNotIn("reused", out)


class H20V12LiveFixesTest(unittest.TestCase):
    def _mk(self, c, mid=0.50, q="Will the highest temperature in London be 9°C on January 17?"):
        return {"cond": c, "yes": f"Y{c}", "no": f"N{c}", "N": 20.0, "v": 4.5, "min": 20.0,
                "rate": 10.0, "tick": 0.01, "mid": mid, "quote_cap": 20.0, "event": f"E{c}", "q": q}

    def test_adopt_cash_neutral_eliminates_phantom_pnl_on_dust_reentry(self):
        tmp = tempfile.mkdtemp()
        clk = Clock(NOW)
        cfg = lp.phase21_config(lp_dir=tmp, poll_s=0.0, sample_s=0.0, fill_cooldown_s=0.0, vol_risk_usd=0.0)
        ex = lp.PaperExec(trades_fn=lambda c: [], clock=clk)
        j = lp.Journal(os.path.join(tmp, "p.jsonl"), clock=clk)
        t = lp.LPTest(cfg, ex, j, [self._mk("C1", mid=0.30)], log=lambda *a: None, clock=clk)
        s = t.st["C1"]
        s.mid = s.mark = 0.30
        # Re-entering market with 4.8 NO dust (valued at 4.8 * 0.70 = $3.36) MUST yield $0.00 phantom PnL
        t._adopt(s, 0.0, 4.8, "wallet")
        self.assertAlmostEqual(s.no, 4.8)
        self.assertAlmostEqual(s.mtm(), 0.0, places=6)
        self.assertAlmostEqual(t.pnl(), 0.0, places=6)
        # Small fee trim (20 -> 19.75) still reflects real -$0.075 loss (not erased by cash_adj)
        s.yes, s.no, s.cash = 20.0, 0.0, -6.0
        s.last_fill = clk.t - 120
        t._adopt(s, 19.75, 0.0, "before a sale")
        self.assertAlmostEqual(s.yes, 19.75)
        self.assertAlmostEqual(s.mtm(), -0.25 * 0.30, places=6)
        # Restore replays reconcile cash_adj accurately
        j.close()
        with open(os.path.join(tmp, "p.jsonl")) as f:
            evs = [json.loads(line) for line in f]
        rec_evs = [e for e in evs if e["event"] == "reconcile"]
        self.assertAlmostEqual(rec_evs[0]["cash_adj"], -4.8 * 0.70, places=4)
        self.assertAlmostEqual(rec_evs[1]["cash_adj"], 0.0, places=6)

    def test_london_40_0_double_count_race_prevented(self):
        tmp = tempfile.mkdtemp()
        clk = Clock(NOW)

        class RaceEx(lp.PaperExec):
            in_book = True

            def __init__(self):
                super().__init__(trades_fn=lambda c: [], clock=clk)
                self.wallet_y = 0.0
                self.pending_fills = []

            async def collateral(self, fresh=False):
                return 160.0

            async def balances(self, m, fresh=False):
                return (self.wallet_y, 0.0)

            async def fills(self, markets):
                out, self.pending_fills = self.pending_fills, []
                return out

            async def positions_value(self):
                return self.wallet_y * 0.60

        ex = RaceEx()
        cfg = lp.phase21_config(lp_dir=tmp, poll_s=0.0, sample_s=0.0, fill_cooldown_s=0.0,
                                vol_risk_usd=0.0, equity_every_s=60.0)
        j = lp.Journal(os.path.join(tmp, "r.jsonl"), clock=clk)
        bk = ([(0.59, 50.0)], [(0.61, 50.0)], 0.01)
        t = lp.LPTest(cfg, ex, j, [self._mk("LON", mid=0.60)],
                      books_fn=lambda ts: {"YLON": bk}, log=lambda *a: None, clock=clk)
        cfgs = {"LON": {"v": 4.5, "min": 20.0, "rate": 10.0}}
        asyncio.run(t.step(clk.t, cfgs))
        bid_oid, bid_px = t.st["LON"].orders["bid"][0], t.st["LON"].orders["bid"][1]

        # 60s later: BUY 20 settled on chain (wallet=20), but list_account_trades still empty!
        clk.t += 60.0
        ex.wallet_y = 20.0
        asyncio.run(t.step(clk.t, cfgs))
        self.assertAlmostEqual(t.st["LON"].yes, 0.0)       # deferred — NOT adopted prematurely!
        self.assertAlmostEqual(t.pnl(), 0.0, places=6)

        # 5s later: trade list reports the 20 YES fill -> tracked becomes 20.0 (NOT 40.0!), 0 errors
        clk.t += 5.0
        ex.pending_fills = [{"order": bid_oid, "mkt": "LON", "side": "bid", "price": bid_px,
                             "size": 20.0, "ts": clk.t - 5.0, "done": True}]
        asyncio.run(t.step(clk.t, cfgs))
        self.assertAlmostEqual(t.st["LON"].yes, 20.0)
        self.assertEqual(t.errors, 0)
        self.assertAlmostEqual(t.pnl(), 20.0 * (0.60 - bid_px), places=6)
        j.close()

    def test_sell_cancel_loop_killed_and_persistent_desync_resynced(self):
        tmp = tempfile.mkdtemp()
        clk = Clock(NOW)

        class DesyncEx(lp.PaperExec):
            in_book = True

            def __init__(self):
                super().__init__(trades_fn=lambda c: [], clock=clk)
                self.cancels_n = 0
                self.places_n = 0

            async def collateral(self, fresh=False):
                return 150.0

            async def balances(self, m, fresh=False):
                return (20.0, 0.0)

            async def fills(self, markets):
                return []

            async def positions_value(self):
                return 12.0

            async def place(self, m, side, price, size, sell=False):
                self.places_n += 1
                return await super().place(m, side, price, size, sell=sell)

            async def cancel(self, m, oid):
                self.cancels_n += 1
                return await super().cancel(m, oid)

        ex = DesyncEx()
        cfg = lp.phase21_config(lp_dir=tmp, poll_s=0.0, sample_s=600.0, fill_cooldown_s=0.0,
                                vol_risk_usd=0.0, equity_every_s=60.0)
        j = lp.Journal(os.path.join(tmp, "l.jsonl"), clock=clk)
        bk = ([(0.59, 50.0)], [(0.61, 50.0)], 0.01)
        t = lp.LPTest(cfg, ex, j, [self._mk("LON", mid=0.60)],
                      books_fn=lambda ts: {"YLON": bk}, log=lambda *a: None, clock=clk)
        s = t.st["LON"]
        s.yes, s.cash, s.mid, s.mark = 40.0, -24.0, 0.60, 0.60
        s.lots = [[clk.t - 120.0, 40.0]]
        s.entry_lots = [[clk.t - 120.0, 40.0, 0.60]]
        s.last_fill = clk.t - 120.0
        cfgs = {"LON": {"v": 4.5, "min": 20.0, "rate": 10.0}}

        for _ in range(45):  # 225s > 180s
            asyncio.run(t.step(clk.t, cfgs))
            clk.t += 5.0

        self.assertEqual(ex.cancels_n, 0)                  # ZERO cancel/re-place storm!
        self.assertEqual(ex.places_n, 1)                   # Placed 20.0 SELL once and rested cleanly
        self.assertAlmostEqual(s.yes, 20.0)                # Persistent desync cleanly resynced 40 -> 20
        self.assertAlmostEqual(s.mtm(), 0.0, places=6)     # Cash-neutral resync -> no false market_loss block
        self.assertNotIn("LON", t.blocked)
        j.close()

    def test_sell_not_enough_balance_backoff(self):
        tmp = tempfile.mkdtemp()
        clk = Clock(NOW)

        class RejectSellEx(lp.PaperExec):
            in_book = True

            def __init__(self):
                super().__init__(trades_fn=lambda c: [], clock=clk)
                self.place_tries = 0
                self.last_reject = None

            async def balances(self, m, fresh=False):
                return (0.0, 20.0)

            async def fills(self, markets):
                return []

            async def place(self, m, side, price, size, sell=False):
                self.place_tries += 1
                self.last_reject = "RequestRejectedError('not enough balance / allowance')"
                return None

        ex = RejectSellEx()
        cfg = lp.phase21_config(lp_dir=tmp, poll_s=0.0, sample_s=600.0, fill_cooldown_s=0.0, vol_risk_usd=0.0)
        j = lp.Journal(os.path.join(tmp, "b.jsonl"), clock=clk)
        bk = ([(0.49, 50.0)], [(0.51, 50.0)], 0.01)
        t = lp.LPTest(cfg, ex, j, [self._mk("C1")], books_fn=lambda ts: {"YC1": bk}, log=lambda *a: None, clock=clk)
        t.apply_fill({"order": "O1", "mkt": "C1", "side": "ask", "price": 0.53, "size": 20.0, "ts": clk.t, "done": True})
        cfgs = {"C1": {"v": 4.5, "min": 20.0, "rate": 10.0}}
        asyncio.run(t.step(clk.t, cfgs))
        self.assertEqual(ex.place_tries, 1)
        # 5s and 10s later: still in 15s backoff -> 0 extra retries!
        clk.t += 5.0
        asyncio.run(t.step(clk.t, cfgs))
        clk.t += 5.0
        asyncio.run(t.step(clk.t, cfgs))
        self.assertEqual(ex.place_tries, 1)
        # 16s after reject: backoff expired -> retries once
        clk.t += 6.0
        asyncio.run(t.step(clk.t, cfgs))
        self.assertEqual(ex.place_tries, 2)
        j.close()

    def test_anti_tilt_blocks_reentry_after_taker_loss(self):
        tmp = tempfile.mkdtemp()
        clk = Clock(NOW)
        cfg = lp.phase21_config(lp_dir=tmp, poll_s=0.0, sample_s=0.0, fill_cooldown_s=0.0, vol_risk_usd=0.0)
        ex = lp.PaperExec(trades_fn=lambda c: [], clock=clk)
        j = lp.Journal(os.path.join(tmp, "a.jsonl"), clock=clk)
        m = self._mk("TLV", mid=0.50, q="Will the highest temperature in Tel Aviv be 23°C on January 17?")
        cur_bk = {"bk": ([(0.49, 50.0)], [(0.51, 50.0)], 0.01)}
        t = lp.LPTest(cfg, ex, j, [m], books_fn=lambda ts: {"YTLV": cur_bk["bk"]}, log=lambda *a: None, clock=clk)
        cfgs = {"TLV": {"v": 4.5, "min": 20.0, "rate": 10.0}}
        asyncio.run(t.step(clk.t, cfgs))
        t.apply_fill({"order": "O1", "mkt": "TLV", "side": "bid", "price": 0.47, "size": 20.0, "ts": clk.t, "done": True})
        # Drift down -4c and hit 12h taker flatten -> market closed at a loss -> blocked!
        cur_bk["bk"] = ([(0.42, 50.0)], [(0.44, 50.0)], 0.01)
        clk.t += 12 * 3600 + 10
        asyncio.run(t.step(clk.t, cfgs))
        self.assertAlmostEqual(t.st["TLV"].pos(), 0.0)
        self.assertEqual(t.blocked.get("TLV"), "taker loss")
        # Subsequent rebalance tries to add TLV back -> MUST be ignored!
        t.apply_rebalance([m], {"available_markets": 1, "available_cap": 20, "available_m1": 5}, clk.t)
        self.assertNotIn("TLV", t.target)
        j.close()

    def test_max_open_pos_markets_caps_concurrent_positions(self):
        tmp = tempfile.mkdtemp()
        clk = Clock(NOW)
        cfg = lp.phase21_config(lp_dir=tmp, poll_s=0.0, sample_s=0.0, fill_cooldown_s=0.0, vol_risk_usd=0.0,
                                capital_usd=500.0, quote_budget_usd=200.0, max_open_pos_markets=3)
        ex = lp.PaperExec(trades_fn=lambda c: [], clock=clk)
        j = lp.Journal(os.path.join(tmp, "m.jsonl"), clock=clk)
        mkts = [self._mk(f"C{i}") for i in range(1, 6)]
        bks = {f"YC{i}": ([(0.49, 50.0)], [(0.51, 50.0)], 0.01) for i in range(1, 6)}
        t = lp.LPTest(cfg, ex, j, mkts, books_fn=lambda ts: bks, log=lambda *a: None, clock=clk)
        cfgs = {f"C{i}": {"v": 4.5, "min": 20.0, "rate": 10.0} for i in range(1, 6)}

        # Open positions on 3 markets (1 active + 2 exiting)
        for c in ("C1", "C2", "C3"):
            t.apply_fill({"order": f"O{c}", "mkt": c, "side": "bid", "price": 0.47, "size": 20.0, "ts": clk.t, "done": True})
        t.st["C2"].exit_since = clk.t
        t.st["C3"].exit_since = clk.t
        asyncio.run(t.step(clk.t, cfgs))
        # Flat markets C4 & C5 MUST pause quoting while 3 markets hold positions; C1..C3 keep exit SELL quotes
        self.assertEqual((t.st["C4"].orders["bid"], t.st["C4"].orders["ask"]), (None, None))
        self.assertEqual((t.st["C5"].orders["bid"], t.st["C5"].orders["ask"]), (None, None))
        self.assertIsNotNone(t.st["C1"].orders["ask"])
        self.assertIsNotNone(t.st["C2"].orders["ask"])

        # Once C3 exits (only 2 open < 3), C4 and C5 immediately resume quoting!
        t.apply_fill({"order": "X3", "mkt": "C3", "side": "ask", "price": 0.48, "size": 20.0,
                      "ts": clk.t + 5, "done": True, "sell": True})
        clk.t += 10
        asyncio.run(t.step(clk.t, cfgs))
        self.assertIsNotNone(t.st["C4"].orders["bid"])
        self.assertIsNotNone(t.st["C5"].orders["bid"])
        j.close()


class ExitMarkoutSplitTest(unittest.TestCase):
    def _mk(self, c="C1"):
        return {"cond": c, "yes": f"Y{c}", "no": f"N{c}", "N": 20.0, "v": 4.5, "min": 20.0,
                "rate": 10.0, "tick": 0.01, "mid": 0.50, "quote_cap": 20.0, "event": f"E{c}", "q": "NYC 60F"}

    def test_due_markouts_tags_entry_and_exit_separately(self):
        tmp = tempfile.mkdtemp()
        clk = Clock(NOW)
        cfg = lp.phase20_config(lp_dir=tmp, poll_s=0.0, sample_s=0.0, fill_cooldown_s=0.0, vol_risk_usd=0.0)
        ex = lp.PaperExec(trades_fn=lambda c: [], clock=clk)
        j = lp.Journal(os.path.join(tmp, "m.jsonl"), clock=clk)
        t = lp.LPTest(cfg, ex, j, [self._mk("C1")], log=lambda *a: None, clock=clk)
        s = t.st["C1"]
        # Entry fill: BUY YES at 0.48
        t.apply_fill({"order": "E1", "mkt": "C1", "side": "bid", "price": 0.48, "size": 20.0,
                      "ts": clk.t, "done": True})
        # Profitable maker exit 100s later: SELL YES at 0.49 (+1c profit!)
        t.apply_fill({"order": "X1", "mkt": "C1", "side": "ask", "price": 0.49, "size": 20.0,
                      "ts": clk.t + 100.0, "done": True, "sell": True})
        # Mid climbs to 0.525 -> entry markout = +4.5c, exit markout = -3.5c (opportunity cost, NOT adverse selection!)
        s.mids = [(clk.t + 60, 0.50), (clk.t + 160, 0.51), (clk.t + 600, 0.525), (clk.t + 700, 0.525)]
        clk.t += 705.0
        t.due_markouts(clk.t)
        j.close()
        evs = lp.load_events(tmp, "m")
        mk600 = [e for e in evs if e["event"] == "markout" and e["horizon"] == 600]
        self.assertEqual(len(mk600), 2)
        self.assertEqual([e["sell"] for e in mk600], [False, True])
        en_c, en_n = lp.markout_c(evs, 600, sell=False)
        ex_c, ex_n = lp.markout_c(evs, 600, sell=True)
        all_c, all_n = lp.markout_c(evs, 600)
        self.assertEqual((en_n, ex_n, all_n), (1, 1, 2))
        self.assertAlmostEqual(en_c, 4.5, places=4)
        self.assertAlmostEqual(ex_c, -3.5, places=4)
        self.assertAlmostEqual(all_c, 0.5, places=4)

        # Legacy journal fallback (markout events without explicit "sell" key)
        legacy = [{k: v for k, v in e.items() if not (e["event"] == "markout" and k == "sell")} for e in evs]
        self.assertAlmostEqual(lp.markout_c(legacy, 600, sell=False)[0], 4.5, places=4)
        self.assertAlmostEqual(lp.markout_c(legacy, 600, sell=True)[0], -3.5, places=4)

    def test_h20_report_gate_requires_both_entry_and_all_markout(self):
        def make_ev(en_mk_c, ex_mk_c):
            ev = [{"event": "start", "ts": NOW, "quote_cap": 150.0},
                  {"event": "rebalance", "ts": NOW, "target": ["C1"], "summary": {"m1_pred": 12.0},
                   "markets": {"C1": {"q": "NYC 60F", "k": 1, "m1_usd_day": 10.0, "quote_cap": 150.0, "N": 20.0}}}]
            for i in range(96):
                t0 = NOW + i * 1800
                ev.append({"event": "window", "ts": t0 + 1800, "start": t0, "end": t0 + 1800, "m1_usd_day": 10.0,
                           "cap_target": 150.0, "markets": {"C1": {"m1_usd_day": 10.0, "fills": 0, "contracts": 0,
                                                                   "markout60": [], "rebate": 0.0, "samples": 30}}})
            ev.append({"event": "pnl", "ts": NOW, "pnl": 0.0, "positions": {"C1": [0, 0]}})
            ev.append({"event": "pnl", "ts": NOW + 48 * 3600, "pnl": 0.0, "positions": {"C1": [0, 0]}})
            for i in range(12):
                ts = NOW + (i + 1) * 3600
                ev.append({"event": "fill", "ts": ts, "mkt": "C1", "side": "bid", "price": 0.48, "size": 20.0, "order": f"E{i}"})
                ev.append({"event": "markout", "ts": ts + 600, "mkt": "C1", "horizon": 600, "side": "bid",
                           "price": 0.48, "size": 20.0, "mid": 0.48 + en_mk_c / 100.0, "markout": en_mk_c / 100.0, "sell": False})
                ev.append({"event": "fill", "ts": ts + 100, "mkt": "C1", "side": "ask", "price": 0.49, "size": 20.0,
                           "order": f"X{i}", "sell": True})
                ev.append({"event": "markout", "ts": ts + 700, "mkt": "C1", "horizon": 600, "side": "ask",
                           "price": 0.49, "size": 20.0, "mid": 0.49 - ex_mk_c / 100.0, "markout": ex_mk_c / 100.0, "sell": True})
            return ev

        # Case 1: entry PASS (+0.5c), exit drags all to -1.75c -> MUST FAIL (all < -1.5c)
        r1 = lp.h20_report(make_ev(0.5, -4.0), hours=48.0)
        self.assertTrue(r1["verdict"].startswith("FAIL:"), r1)
        self.assertAlmostEqual(r1["entry_mk600_c"], 0.5)
        self.assertAlmostEqual(r1["exit_mk600_c"], -4.0)

        # Case 2: entry FAIL (-2.0c), exit lifts all to -0.5c -> MUST FAIL (entry < -1.5c)
        r2 = lp.h20_report(make_ev(-2.0, 1.0), hours=48.0)
        self.assertTrue(r2["verdict"].startswith("FAIL:"), r2)
        self.assertAlmostEqual(r2["entry_mk600_c"], -2.0)
        self.assertAlmostEqual(r2["mk600_c"], -0.5)

        # Case 3: both PASS (entry +0.5c, exit -1.0c -> all -0.25c) -> PASS
        r3 = lp.h20_report(make_ev(0.5, -1.0), hours=48.0)
        self.assertEqual(r3["verdict"], "PASS", r3)

        # Verify status.md renders entry / exit / all
        tmp = tempfile.mkdtemp()
        os.makedirs(os.path.join(tmp, "paper"))
        with open(os.path.join(tmp, "paper", "paper.jsonl"), "w") as f:
            for e in make_ev(0.5, -1.0):
                f.write(json.dumps(e) + "\n")
        with _Env(LP_PHASE=None, POLYBOT_MODE="paper"):
            txt = service.render_status(tmp, now=NOW + 48 * 3600)
        self.assertIn("вход +0.50 ц (n=12), выход -1.00 ц (n=12), все -0.25 ц (n=24)", txt)


class H20V2Phase22Test(unittest.TestCase):
    def _mk(self, c, mid=0.50, m1=1.20, cap=19.0, q="Will the highest temperature in NYC be between 60°F and 61°F on January 17?"):
        return {"cond": c, "yes": f"Y{c}", "no": f"N{c}", "N": 20.0, "v": 4.5, "min": 20.0,
                "rate": 10.0, "tick": 0.01, "mid": mid, "quote_cap": cap, "m1_usd_day": m1,
                "event": f"E{c}", "q": q}

    def test_phase22_defaults_and_adaptive_depth(self):
        c = lp.from_env(phase=22)
        self.assertEqual((c.adaptive_depth, c.max_spread_c, c.rebalance_h, c.inv_flatten_h), (1, 3.0, 1.0, 12.0))
        self.assertEqual((c.min_pred_m1_per100, c.evict_pred_m1_per100, c.open_pos_min_frac), (3.0, 1.0, 0.5))
        self.assertEqual((c.max_open_pos_markets, c.max_exiting_open, c.instant_retire_flat), (3, 2, 1))
        self.assertEqual((c.quote_budget_usd, c.capital_usd, c.stop_loss_usd, c.test_days, c.control_phase, c.max_share),
                         (100.0, 120.0, 15.0, 2.0, 0, 0.60))
        # Adaptive D: 1c -> D=2, 2c -> D=1, 3c -> D=1, 4c -> skip
        self.assertEqual(lp.targets([(0.49, 50)], [(0.50, 50)], 0.01, 4.5, 0.0, 20.0, 1, 3.0, 1), (0.47, 0.52))
        self.assertEqual(lp.targets([(0.49, 50)], [(0.51, 50)], 0.01, 4.5, 0.0, 20.0, 1, 3.0, 1), (0.48, 0.52))
        self.assertEqual(lp.targets([(0.48, 50)], [(0.51, 50)], 0.01, 4.5, 0.0, 20.0, 1, 3.0, 1), (0.47, 0.52))
        self.assertEqual(lp.targets([(0.48, 50)], [(0.52, 50)], 0.01, 4.5, 0.0, 20.0, 1, 3.0, 1), (None, None))

    def test_dust_below_half_n_ignored_in_max_open_slots(self):
        tmp = tempfile.mkdtemp()
        clk = Clock(NOW)
        cfg = lp.phase22_config(lp_dir=tmp, poll_s=0.0, sample_s=60.0, fill_cooldown_s=0.0,
                                vol_risk_usd=0.0, capital_usd=500.0, quote_budget_usd=200.0,
                                wx_window_on=0, wx_local_stop_h=-1.0)
        ex = lp.PaperExec(trades_fn=lambda c: [], clock=clk)
        j = lp.Journal(os.path.join(tmp, "d.jsonl"), clock=clk)
        mkts = [self._mk(f"C{i}") for i in range(1, 5)]
        bks = {f"YC{i}": ([(0.49, 50.0)], [(0.51, 50.0)], 0.01) for i in range(1, 5)}
        t = lp.LPTest(cfg, ex, j, mkts, books_fn=lambda ts: bks, log=lambda *a: None, clock=clk)
        cfgs = {f"C{i}": {"v": 4.5, "min": 20.0, "rate": 10.0} for i in range(1, 5)}
        # 2 full positions (20 sh) + 1 dust position (5 sh < 0.5N=10): MUST NOT freeze flat C4!
        t.apply_fill({"order": "O1", "mkt": "C1", "side": "bid", "price": 0.48, "size": 20.0, "ts": clk.t, "done": True})
        t.apply_fill({"order": "O2", "mkt": "C2", "side": "ask", "price": 0.52, "size": 20.0, "ts": clk.t, "done": True})
        t.apply_fill({"order": "O3", "mkt": "C3", "side": "ask", "price": 0.52, "size": 5.0, "ts": clk.t, "done": True})
        asyncio.run(t.step(clk.t, cfgs))
        self.assertIsNotNone(t.st["C4"].orders["bid"])   # Flat C4 still quoting!
        self.assertIsNotNone(t.st["C3"].orders["bid"])   # Dust C3 still gets exit SELL!
        # Once C3 grows to 10 sh (>= 0.5N) -> now 3 full positions -> flat C4 pauses!
        t.apply_fill({"order": "O3b", "mkt": "C3", "side": "ask", "price": 0.52, "size": 5.0, "ts": clk.t + 1, "done": True})
        clk.t += 5.0
        asyncio.run(t.step(clk.t, cfgs))
        self.assertEqual((t.st["C4"].orders["bid"], t.st["C4"].orders["ask"]), (None, None))
        j.close()

    def test_max_exiting_open_cap_and_weakest_first_prioritization(self):
        tmp = tempfile.mkdtemp()
        clk = Clock(NOW)
        cfg = lp.phase22_config(lp_dir=tmp, poll_s=0.0, sample_s=60.0, quote_budget_usd=100.0)
        ex = lp.PaperExec(trades_fn=lambda c: [], clock=clk)
        j = lp.Journal(os.path.join(tmp, "e.jsonl"), clock=clk)
        # 3 open markets: A (weak $0.10/d < $1/$100), B ($0.80/d), C ($1.50/d) + 1 flat F ($0.70/d)
        mA, mB, mC, mF = (self._mk("A", m1=0.10), self._mk("B", m1=0.80),
                          self._mk("C", m1=1.50), self._mk("F", m1=0.70))
        t = lp.LPTest(cfg, ex, j, [mA, mB, mC, mF], log=lambda *a: None, clock=clk)
        for c in ("A", "B", "C"):
            t.apply_fill({"order": f"O{c}", "mkt": c, "side": "bid", "price": 0.48, "size": 20.0, "ts": clk.t, "done": True})
        # Rebalance proposes 5 brand-new markets N1..N5 (dropping A, B, C, F)
        new_t = [self._mk(f"N{i}", m1=2.0 + 0.1 * i) for i in range(1, 6)]
        t.apply_rebalance(new_t, {"available_markets": 5, "available_cap": 95, "available_m1": 11}, clk.t + 3600)
        ex_open = [c for c, s in t.st.items() if s.exit_since is not None and t._counts_as_open(s)]
        self.assertEqual(len(ex_open), 2)
        self.assertEqual(set(ex_open), {"A", "B"})       # Weakest A (<$1/$100) and B exit; strong C retained!
        self.assertIn("C", t.target)
        self.assertIsNotNone(t.st["F"].exit_since)       # Flat F exits immediately without taking an open slot
        self.assertLessEqual(sum(t.st[c].m["quote_cap"] for c in t.target), 100.0 + 1e-6)
        j.close()

    def test_admission_control_runs_before_keep_bonus(self):
        tmp = tempfile.mkdtemp()
        clk = Clock(NOW)
        cfg = lp.phase22_config(lp_dir=tmp, lookback_h=0.5, snapshot_gap_s=1800.0, min_comp_levels=2.0,
                                weather_only=0, wx_window_on=0, wx_local_stop_h=-1.0, wx_kinds="", min_rate_usd=0.0)
        # C_WEAK: $0.40/d on $19 ($2.1/$100 < $3 floor; even with keep_bonus 1.5x -> $3.16, MUST still be rejected!)
        # C_GOOD: $0.90/d on $19 ($4.7/$100 >= $3 floor -> accepted!)
        store = lp.SnapStore(cfg, clock=clk, log=lambda *a: None)
        store.meta = {
            "C_WEAK": {"question": "Weak", "token": "YW", "no": "NW", "event": "EW", "active": True,
                       "created": "2025-01-01T00:00:00Z", "end": "2027-06-01T00:00:00Z", "fee_type": "none"},
            "C_GOOD": {"question": "Good", "token": "YG", "no": "NG", "event": "EG", "active": True,
                       "created": "2025-01-01T00:00:00Z", "end": "2027-06-01T00:00:00Z", "fee_type": "none"},
        }
        store.entries = [{
            "ts": NOW, "elig": ["C_WEAK", "C_GOOD"],
            "rows": {"C_WEAK": [[0.40], [19.0], 4], "C_GOOD": [[0.90], [19.0], 4]},
            "q": {"C_WEAK": [10.0, 4.5, 20.0, 0.01, 0.50], "C_GOOD": [20.0, 4.5, 20.0, 0.01, 0.50]},
        }]
        chosen, summary = store.rank(NOW, keep=["C_WEAK"])
        self.assertEqual([m["cond"] for m in chosen], ["C_GOOD"])
        self.assertEqual(summary["admission_rejected"], 1)

    def test_close_window_sample_weighted_m1_no_double_count(self):
        tmp = tempfile.mkdtemp()
        clk = Clock(NOW)
        cfg = lp.phase22_config(lp_dir=tmp, poll_s=0.0, sample_s=60.0)
        ex = lp.PaperExec(trades_fn=lambda c: [], clock=clk)
        j = lp.Journal(os.path.join(tmp, "w.jsonl"), clock=clk)
        mA, mB = self._mk("A", m1=2.0), self._mk("B", m1=2.0)
        t = lp.LPTest(cfg, ex, j, [mA], log=lambda *a: None, clock=clk)
        t.win = int(NOW // cfg.window_s)
        # 6 ticks on A ($2.0/d) + 24 ticks on B ($2.0/d) in one 30-tick window -> true M1 MUST be $2.00/d (not $4.00!)
        t._a("A")["m1"] = [2.0] * 6
        t._a("B")["m1"] = [2.0] * 24
        t.win_ticks = 30
        t.win_cap = [19.0] * 30
        t.win_cap_target = [19.0] * 30
        t._close_window(NOW + 1800)
        j.close()
        wins = [e for e in lp.load_events(tmp, "w") if e["event"] == "window"]
        self.assertEqual(len(wins), 1)
        self.assertAlmostEqual(wins[0]["m1_usd_day"], 2.0, places=6)
        self.assertAlmostEqual(wins[0]["util_pct"], 1.0, places=4)

    def test_h20_v2_report_separates_strategy_vs_capital_vs_dual_and_flock(self):
        def make_v2(util=0.78, en_mk_c=0.3, ex_open=1, max_held=5.0, bad_adm=False, n_en=10, n_ex=10, n_win=48):
            ev = [{"event": "start", "ts": NOW, "quote_cap": 95.0},
                  {"event": "rebalance", "ts": NOW, "target": ["C1"], "summary": {"m1_pred": 6.0},
                   "markets": {"C1": {"q": "Will the highest temperature in NYC be 60°F?", "k": 1,
                                      "m1_usd_day": 0.40 if bad_adm else 1.20, "quote_cap": 19.0, "N": 20.0}}}]
            for i in range(n_win):
                t0 = NOW + i * 1800
                ev.append({"event": "window", "ts": t0 + 1800, "start": t0, "end": t0 + 1800, "m1_usd_day": 4.0,
                           "cap_target": 95.0 * util, "target_cap": 95.0, "exiting_open": ex_open,
                           "markets": {"C1": {"m1_usd_day": 4.0, "fills": 0, "contracts": 0,
                                              "markout60": [], "rebate": 0.0, "samples": 30}}})
            ev.append({"event": "pnl", "ts": NOW, "pnl": 0.0, "positions": {"C1": [0, 0]}})
            ev.append({"event": "pnl", "ts": NOW + n_win * 1800, "pnl": 1.0, "positions": {"C1": [0, 0]}})
            for i in range(n_en):
                ts = NOW + (i + 1) * 3600
                ev.append({"event": "fill", "ts": ts, "mkt": "C1", "side": "bid", "price": 0.48, "size": 20.0, "order": f"E{i}"})
                ev.append({"event": "markout", "ts": ts + 600, "mkt": "C1", "horizon": 600, "side": "bid",
                           "price": 0.48, "size": 20.0, "mid": 0.48 + en_mk_c / 100.0, "markout": en_mk_c / 100.0, "sell": False})
                if i < n_ex:
                    ev.append({"event": "fill", "ts": ts + 600, "mkt": "C1", "side": "ask", "price": 0.49, "size": 20.0,
                               "order": f"X{i}", "sell": True})
                    ev.append({"event": "markout", "ts": ts + 1200, "mkt": "C1", "horizon": 600, "side": "ask",
                               "price": 0.49, "size": 20.0, "mid": 0.495, "markout": -0.005, "sell": True})
            if max_held > 0:
                ev.append({"event": "flatten", "ts": NOW + 20 * 3600, "mkt": "C1", "side": "ask", "price": 0.47,
                           "size": 20.0, "sell": True, "held_h": max_held, "cost": -0.2})
            return ev

        # PASS requires entry n>=10, all n>=15, US n>=5, util>=70% over >=12h
        self.assertEqual(lp.h20_v2_report(make_v2(), hours=24.0)["verdict"], "PASS")
        # Low sample size (e.g. entry n=6 < 10) -> explicit EXTEND_48H (not PASS, not FAIL)
        r_low_n = lp.h20_v2_report(make_v2(n_en=6, n_ex=6), hours=24.0)
        self.assertTrue(r_low_n["verdict"].startswith("EXTEND_48H:"), r_low_n)
        # Short window (< 12h, e.g. 2 windows = 1h) MUST NOT pass utilization gate
        r_short = lp.h20_v2_report(make_v2(n_win=2), hours=1.0)
        self.assertFalse(next(iter(r_short["checks"].values())))
        # Clean failure classification
        self.assertEqual(lp.h20_v2_report(make_v2(util=0.60), hours=24.0)["fail_class"], "capital")
        self.assertEqual(lp.h20_v2_report(make_v2(en_mk_c=-1.0), hours=24.0)["fail_class"], "strategy")
        self.assertEqual(lp.h20_v2_report(make_v2(util=0.60, en_mk_c=-1.0), hours=24.0)["fail_class"], "dual")
        self.assertEqual(lp.h20_v2_report(make_v2(bad_adm=True), hours=24.0)["bad_admission_entries"], 10)
        self.assertTrue(lp.h20_v2_report(make_v2(util=0.69), hours=24.0)["verdict"].startswith("EXTEND_48H"))

        # flock PID lock prevents concurrent duplicate Service.run() on the same run_dir
        tmp = tempfile.mkdtemp()
        s1 = service.Service(data=tmp, mode="paper", geoblock_fn=lambda: {"blocked": False})
        s2 = service.Service(data=tmp, mode="paper", geoblock_fn=lambda: {"blocked": False})
        lock1 = s1._acquire_lock()
        self.assertIsNotNone(lock1)
        try:
            self.assertIsNone(s2._acquire_lock())
        finally:
            import fcntl
            fcntl.flock(lock1.fileno(), fcntl.LOCK_UN)
            lock1.close()
        lock2 = s2._acquire_lock()
        self.assertIsNotNone(lock2)
        lock2.close()

    def test_allocate_no_max_share_cascade_collapse_on_small_pool(self):
        # Dec 24-25 production bug: 2-4 available markets with max_share=0.40 collapsed into 1 worst market!
        row = lambda c, m1: {"cond": c, "event": f"E{c}", "m1_k": [m1], "cap_k": [19.0]}
        # Case 1 (19:04 UTC): 3 markets ($2.50, $1.68, $0.84) with max_share=0.40 -> MUST keep all 3 ($5.02), NOT 1 ($0.84)!
        out3 = lp.allocate([row("A", 2.50), row("B", 1.68), row("C", 0.84)], 100.0, 1, 40, 0.40)
        self.assertEqual({x["cond"] for x in out3}, {"A", "B", "C"})
        self.assertAlmostEqual(sum(x["m1_usd_day"] for x in out3), 5.02, places=4)
        # Case 2 (22:01 / 08:50 / 09:49 UTC): 2 markets ($1.78, $0.71) -> MUST keep BOTH ($2.49), NOT 1 ($0.71)!
        out2 = lp.allocate([row("A", 1.78), row("B", 0.71)], 100.0, 1, 40, 0.40)
        self.assertEqual({x["cond"] for x in out2}, {"A", "B"})
        # Case 3 (10:12 UTC): 5 markets ($2.72 + 4x$0.965 = $6.58) with PHASE22 max_share=0.60 -> keeps ALL 5!
        out5 = lp.allocate([row("A", 2.72), row("B", 1.00), row("C", 0.98), row("D", 0.96), row("E", 0.92)],
                           100.0, 1, 40, 0.60)
        self.assertEqual(len(out5), 5)
        # Case 4: Genuine dominant outlier with 4 balanced alternatives STILL gets banned when feasible!
        out_dom = lp.allocate([row("DOM", 10.0), row("A", 1.0), row("B", 1.0), row("C", 1.0), row("D", 1.0)],
                              100.0, 1, 40, 0.40)
        self.assertEqual({x["cond"] for x in out_dom}, {"A", "B", "C", "D"})

    def test_phase23_config_us_only_d1_and_all_7_slot_fixes(self):
        cfg = lp.from_env(23)
        cfg2 = lp.phase23_config()
        self.assertEqual(cfg, cfg2)
        # US-only 11 stations from wxfair.WX_STATIONS
        allow = {x.strip() for x in cfg.wx_cities_allow.split(",") if x.strip()}
        self.assertEqual(allow, {
            "atlanta", "austin", "chicago", "dallas", "denver",
            "houston", "los-angeles", "miami", "nyc", "san-francisco", "seattle",
        })
        # Core Variant B parameters
        self.assertEqual(cfg.adaptive_depth, 0)
        self.assertEqual(cfg.quote_depth_ticks, 1)
        self.assertEqual(cfg.max_spread_c, 4.0)
        self.assertEqual(cfg.min_comp_levels, 2.0)
        self.assertEqual(cfg.event_markets_max, 2)
        self.assertEqual(cfg.min_pred_m1_per100, 2.0)
        self.assertEqual(cfg.pos_hard_mult, 1.0)
        self.assertEqual(cfg.quote_budget_usd, 150.0)
        self.assertEqual(cfg.capital_usd, 175.0)
        self.assertEqual(cfg.stop_loss_usd, 15.0)
        self.assertEqual(cfg.markets_max, 7)
        self.assertEqual(cfg.paper_queue, 3)
        self.assertEqual(cfg.test_days, 2.0)
        self.assertEqual(cfg.control_phase, 0)
        # All 7 Phase 22 slot-management fixes inherited
        self.assertEqual(cfg.open_pos_min_frac, 0.5)
        self.assertEqual(cfg.max_open_pos_markets, 3)
        self.assertEqual(cfg.exit_at_entry_ticks, 1)
        self.assertEqual(cfg.inv_flatten_h, 12.0)
        self.assertEqual(cfg.exit_window_h, 12.0)
        self.assertEqual(cfg.block_after_taker_loss, 1)
        self.assertEqual(cfg.max_exiting_open, 2)
        self.assertEqual(cfg.instant_retire_flat, 1)
        self.assertEqual(cfg.util_alert_min, 0.70)
        self.assertEqual(cfg.evict_pred_m1_per100, 1.0)

    def test_phase23_wx_allowed_only_us_cities(self):
        cfg = lp.phase23_config()
        now = 1798800000.0  # 2027-01-01 10:40 UTC -> Jan 3 is inside [-72h, -24h]
        for q in (
            "Will the highest temperature in New York City be between 40°F and 41°F on January 3?",
            "Will the highest temperature in Los Angeles be between 64°F and 65°F on January 3?",
            "Will the highest temperature in Austin be between 76°F and 77°F on January 3?",
            "Will the highest temperature in San Francisco be between 56°F and 57°F on January 3?",
            "Will the highest temperature in Miami be between 74°F and 75°F on January 3?",
            "Will the highest temperature in Chicago be between 34°F and 35°F on January 3?",
        ):
            ok, why, where = lp.wx_allowed(cfg, q, now)
            self.assertTrue(ok, f"US market rejected: {q} ({why})")
            self.assertEqual(where, "in")
        for q in (
            "Will the highest temperature in London be 8°C on January 3?",
            "Will the highest temperature in Toronto be 1°C on January 3?",
            "Will the highest temperature in Munich be 2°C on January 3?",
            "Will the highest temperature in Seoul (Incheon) be 3°C on January 3?",
            "Will the highest temperature in Buenos Aires be 30°C on January 3?",
            "Will the highest temperature in Hong Kong be 19°C on January 3?",
        ):
            ok, why, _ = lp.wx_allowed(cfg, q, now)
            self.assertFalse(ok, f"non-US market leaked through: {q}")

    def test_phase23_event_markets_max_2_and_admission_2(self):
        # Allocate up to 2 adjacent bins per US city-day (not 3, not capped at 1)
        rows = [
            {"cond": "NYC1", "event": "EV_NYC", "m1_k": [1.20], "cap_k": [19.0]},
            {"cond": "NYC2", "event": "EV_NYC", "m1_k": [1.00], "cap_k": [19.0]},
            {"cond": "NYC3", "event": "EV_NYC", "m1_k": [0.90], "cap_k": [19.0]},
            {"cond": "AUS1", "event": "EV_AUS", "m1_k": [0.80], "cap_k": [19.0]},
            {"cond": "AUS2", "event": "EV_AUS", "m1_k": [0.50], "cap_k": [19.0]},
        ]
        cfg = lp.phase23_config()
        out = lp.allocate(rows, cfg.quote_budget_usd, cfg.kmax, cfg.markets_max, cfg.max_share, cfg.event_markets_max)
        conds = {x["cond"] for x in out}
        self.assertEqual(conds, {"NYC1", "NYC2", "AUS1", "AUS2"})
        self.assertNotIn("NYC3", conds)

    def test_phase23_pos_hard_mult_1_caps_sweep_without_move_away_pause(self):
        # With pos_hard_mult=1.0, normal move-away reprice keeps 2 orders immediately (0s delay),
        # while a market moving INTO our resting order pauses that side for inflight_s=60s so
        # worst-case position cannot reach 2.0N = 40 shares (the Dec 19 LA -$4.20 drift failure).
        cfg = lp.phase23_config()
        t_now = [1798800000.0]  # 2027-01-01 10:40 UTC -> Jan 3 is inside [-72h, -24h]
        m = self._mk("C1", mid=0.51, m1=1.20, cap=19.0,
                     q="Will the highest temperature in Austin be between 76°F and 77°F on January 3?")
        ex = lp.PaperExec(trades_fn=lambda _: [], clock=lambda: t_now[0], queue=3)
        books_cur = {m["yes"]: ([(0.50, 50.0), (0.49, 50.0)], [(0.52, 50.0), (0.53, 50.0)], 0.01)}
        tmp = tempfile.mkdtemp()
        j = lp.Journal(os.path.join(tmp, "p23.jsonl"))
        t = lp.LPTest(cfg, ex, j, [m], books_fn=lambda _: books_cur, clock=lambda: t_now[0])
        cfgs = {m["cond"]: {"v": 4.5, "min": 20.0, "rate": 30.0}}
        # Step 1: initial D=1 orders at bid=0.49, ask=0.53 (2 orders standing)
        asyncio.run(t.step(t_now[0], cfgs))
        s = t.st[m["cond"]]
        self.assertEqual(s.orders["bid"][1], 0.49)
        self.assertEqual(s.orders["ask"][1], 0.53)
        # Step 2: market ticks UP (0.51 / 0.53): bid moves AWAY -> reprices immediately to 0.50;
        # ask (0.53) was reached by top-of-book -> inflight pause for 60s blocks placing new 0.54 (prevents 40 NO!)
        t_now[0] += 5.0
        books_cur[m["yes"]] = ([(0.51, 50.0), (0.50, 50.0)], [(0.53, 50.0), (0.54, 50.0)], 0.01)
        asyncio.run(t.step(t_now[0], cfgs))
        self.assertIsNotNone(s.orders["bid"])
        self.assertEqual(s.orders["bid"][1], 0.50)
        self.assertIsNone(s.orders["ask"])  # paused 60s because old 0.53 could still fill!
        # Step 3: after inflight_s (61s) with no fill, ask safely resumes at 0.54
        t_now[0] += 61.0
        asyncio.run(t.step(t_now[0], cfgs))
        self.assertIsNotNone(s.orders["ask"])
        self.assertEqual(s.orders["ask"][1], 0.54)
        j.close()

    def test_phase23_report_and_status_rendering(self):
        def make_p23(avail=5, m1=3.10, mk_c=0.40, n_en=6, pnl_end=0.50, non_us=False,
                     bad_adm=False, live=False, wallet_d=4.0, paid_ratio=1.20):
            q = ("Will the highest temperature in London be 8°C on January 3?" if non_us
                 else "Will the highest temperature in Austin be between 76°F and 77°F on January 3?")
            ev = [{"event": "start", "ts": NOW, "quote_cap": 114.0},
                  {"event": "rebalance", "ts": NOW, "target": ["C1"],
                   "summary": {"m1_pred": 5.5, "available_markets": avail},
                   "markets": {"C1": {"q": q, "k": 1, "m1_usd_day": 0.25 if bad_adm else 0.90,
                                      "quote_cap": 19.0, "N": 20.0}}}]
            for i in range(96):  # 48 h
                t0 = NOW + i * 1800
                ev.append({"event": "window", "ts": t0 + 1800, "start": t0, "end": t0 + 1800, "m1_usd_day": m1,
                           "cap_target": 95.0, "target_cap": 114.0, "exiting_open": 1,
                           "markets": {"C1": {"m1_usd_day": m1, "fills": 0, "contracts": 0,
                                              "markout60": [], "rebate": 0.0, "samples": 30}}})
            ev.append({"event": "pnl", "ts": NOW, "pnl": 0.0, "positions": {"C1": [0, 0]}})
            ev.append({"event": "pnl", "ts": NOW + 48 * 3600, "pnl": pnl_end, "positions": {"C1": [0, 0]}})
            for i in range(n_en):
                ts = NOW + (i + 1) * 3600
                ev.append({"event": "fill", "ts": ts, "mkt": "C1", "side": "bid", "price": 0.48, "size": 20.0, "order": f"E{i}"})
                ev.append({"event": "markout", "ts": ts + 600, "mkt": "C1", "horizon": 600, "side": "bid",
                           "price": 0.48, "size": 20.0, "mid": 0.48 + mk_c / 100.0, "markout": mk_c / 100.0, "sell": False})
                ev.append({"event": "fill", "ts": ts + 600, "mkt": "C1", "side": "ask", "price": 0.49, "size": 20.0,
                           "order": f"X{i}", "sell": True})
            if live:
                ev.append({"event": "equity", "ts": NOW, "equity": 175.0})
                ev.append({"event": "equity", "ts": NOW + 48 * 3600, "equity": 175.0 + wallet_d})
                ev.append({"event": "m1", "ts": NOW + 100, "mkt": "C1", "frac": 0.1, "usd": m1})
                ev.append({"event": "earnings", "ts": NOW + 48 * 3600,
                           "day": time.strftime("%Y-%m-%d", time.gmtime(NOW + 100)),
                           "by_market": {"C1": m1 * paid_ratio}})
            return ev

        self.assertTrue(lp.phase23_report([], hours=48.0)["verdict"].startswith("running"))
        self.assertEqual(lp.phase23_report(make_p23(), hours=48.0)["verdict"], "PASS")
        self.assertTrue(lp.phase23_report(make_p23(avail=3), hours=48.0)["verdict"].startswith("FAIL"))
        self.assertTrue(lp.phase23_report(make_p23(m1=2.0), hours=48.0)["verdict"].startswith("FAIL"))
        self.assertTrue(lp.phase23_report(make_p23(mk_c=-0.8), hours=48.0)["verdict"].startswith("FAIL"))
        self.assertTrue(lp.phase23_report(make_p23(n_en=4), hours=48.0)["verdict"].startswith("FAIL"))
        self.assertTrue(lp.phase23_report(make_p23(non_us=True), hours=48.0)["verdict"].startswith("FAIL"))
        self.assertTrue(lp.phase23_report(make_p23(bad_adm=True), hours=48.0)["verdict"].startswith("FAIL"))
        # Live Canary pass/fail
        self.assertEqual(lp.phase23_report(make_p23(live=True, n_en=10, wallet_d=8.0), hours=48.0, live_mode=True)["verdict"], "PASS")
        self.assertTrue(lp.phase23_report(make_p23(live=True, n_en=10, wallet_d=-1.0), hours=48.0, live_mode=True)["verdict"].startswith("FAIL"))
        # status.md rendering uses Phase 23 section
        tmp = tempfile.mkdtemp()
        os.makedirs(os.path.join(tmp, "paper"), exist_ok=True)
        with open(os.path.join(tmp, "paper", "run.json"), "w") as f:
            json.dump({"phase": 23, "test_days": 2.0}, f)
        with open(os.path.join(tmp, "paper", "paper.jsonl"), "w") as f:
            for e in make_p23():
                f.write(json.dumps(e) + "\n")
        md = service.render_status(tmp, now=NOW + 48 * 3600 + 60)
        self.assertIn("Phase 23 (США D=1, $150 paper)", md)
        self.assertIn("Вердикт: **PASS**", md)


if __name__ == "__main__":
    unittest.main()
