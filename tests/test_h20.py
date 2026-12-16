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
        self.assertEqual((c.quote_depth_ticks, c.max_spread_c, c.exit_at_entry_ticks), (1, 3.0, 1))
        self.assertEqual((c.inv_reduce_h, c.inv_flatten_h, c.exit_window_h), (0.0, 12.0, 12.0))
        self.assertEqual((c.quote_budget_usd, c.capital_usd, c.stop_loss_usd, c.mtm_stop_usd),
                         (150.0, 175.0, 25.0, 35.0))
        self.assertEqual((c.pos_limit_mult, c.pos_hard_mult, c.reserve_free_cash_guard), (1.0, 1.5, 1))
        self.assertEqual((c.paper_queue, c.test_days, c.control_phase), (3, 2.0, 21))
        # Weather Phase 8 inheritance — NO H13/H18 leaks
        self.assertEqual((c.weather_only, c.wx_window_on, c.wx_window_start_h, c.wx_window_end_h, c.wx_kinds),
                         (1, 1, -72.0, -24.0, "highest"))
        self.assertEqual((c.skip_topics, c.max_trades_day, c.max_price_range, c.flow_charge_c), ("", 0.0, 0.0, 0.0))
        self.assertEqual((c.min_trades_day, c.min_quotable, c.min_rate_usd, c.lookback_h, c.rebalance_h),
                         (0.0, 0.0, 10.0, 1.0, 0.5))

    def test_phase21_control_arm_d2(self):
        c21 = lp.phase21_config()
        self.assertEqual((c21.phase, c21.quote_depth_ticks, c21.control_phase, c21.max_spread_c),
                         (21, 2, 0, 3.0))
        with _Env(LP_PHASE="21"):
            e21 = lp.from_env()
        self.assertEqual((e21.phase, e21.quote_depth_ticks, e21.control_phase), (21, 2, 0))


class DepthAndSpreadFilterTest(unittest.TestCase):
    def test_targets_depth_and_max_spread(self):
        # 2c spread: mid 0.50 -> D=0 (0.49/0.51), D=1 (0.48/0.52), D=2 (0.47/0.53) inside v=4.5c
        b1, a1 = ([(0.49, 20.0)], [(0.51, 20.0)])
        self.assertEqual(lp.targets(b1, a1, 0.01, 4.5, 0.0, 20.0, depth_ticks=1, max_spread_c=3.0), (0.48, 0.52))
        self.assertEqual(lp.targets(b1, a1, 0.01, 4.5, 0.0, 20.0, depth_ticks=2, max_spread_c=3.0), (0.47, 0.53))
        # 3c spread (0.48..0.51): mid=0.495 -> D=1 is 0.47 / 0.52 -> dist 2.5c < 4.5c -> accepted
        b3, a3 = ([(0.48, 20.0)], [(0.51, 20.0)])
        self.assertEqual(lp.targets(b3, a3, 0.01, 4.5, 0.0, 20.0, depth_ticks=1, max_spread_c=3.0), (0.47, 0.52))
        # 4c spread (0.48..0.52) -> rejected by 1-3c filter
        b4, a4 = ([(0.48, 20.0)], [(0.52, 20.0)])
        self.assertEqual(lp.targets(b4, a4, 0.01, 4.5, 0.0, 20.0, depth_ticks=1, max_spread_c=3.0), (None, None))
        # 3c spread with D=3 (0.45..0.54, dist 4.5c >= v=4.5c) -> rejected outside zone
        self.assertEqual(lp.targets(b3, a3, 0.01, 4.5, 0.0, 20.0, depth_ticks=3, max_spread_c=3.0), (None, None))

    def test_weather_ranking_uses_m1_at_depth_d(self):
        # TIGHT (1c spread, low competition): M1(D=1) is high; WIDE3 (3c spread, crowded): M1(D=0) could look ok
        # or M1(D=1) is crushed; WIDE4 (4c spread): excluded completely by max_spread_c=3.0.
        q1 = "Will the highest temperature in Paris be 5°C on January 17?"
        q2 = "Will the highest temperature in Paris be 6°C on January 17?"
        q3 = "Will the highest temperature in Paris be 7°C on January 17?"
        rw = {c: {"rate": 20.0, "v": 4.5, "min": 20.0} for c in ("TIGHT", "WIDE3", "WIDE4")}
        books = {
            "YTIGHT": ([(0.49, 20.0), (0.48, 20.0)], [(0.50, 20.0), (0.51, 20.0)], 0.01),
            "YWIDE3": ([(0.48, 200.0), (0.47, 200.0)], [(0.51, 200.0), (0.52, 200.0)], 0.01),
            "YWIDE4": ([(0.48, 20.0)], [(0.52, 20.0)], 0.01),
        }
        gamma = lambda cs: _wx_gamma([("TIGHT", q1, "EP"), ("WIDE3", q2, "EP"), ("WIDE4", q3, "EP")])

        cfg20 = lp.phase20_config(lp_dir=tempfile.mkdtemp(), quote_budget_usd=30.0)
        st20 = lp.SnapStore(cfg20, log=lambda *a: None, clock=Clock(NOW),
                            rewards_fn=lambda: rw, books_fn=lambda ts: {t: books[t] for t in ts if t in books},
                            gamma_fn=gamma)
        st20.take(NOW - 1800)
        st20.take(NOW)
        chosen20, sm20 = st20.rank(NOW)
        self.assertEqual([m["cond"] for m in chosen20], ["TIGHT"])
        self.assertEqual(sm20["available_markets"], 2)  # WIDE4 filtered out by spread > 3c

        # Verify SnapStore computes M1(D=1) for phase 20 and M1(D=2) for phase 21
        e_d1 = lp.evaluate([20.0, 4.5, 20.0], [0.01, books["YTIGHT"][0], books["YTIGHT"][1]], 1,
                           depth_ticks=1, max_spread_c=3.0)
        e_d2 = lp.evaluate([20.0, 4.5, 20.0], [0.01, books["YTIGHT"][0], books["YTIGHT"][1]], 1,
                           depth_ticks=2, max_spread_c=3.0)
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

        # Fill our bid at 0.47; market then drops to (0.41, 0.43)
        t.apply_fill({"order": s.orders["bid"][0], "mkt": "C1", "side": "bid", "price": 0.47,
                      "size": 20.0, "ts": clock.t, "done": True})
        self.cur_book = ([(0.41, 20.0)], [(0.43, 20.0)], 0.01)
        clock.t += 5
        asyncio.run(t.step(clock.t, cfgs))
        # Flip-to-maker: ONLY post-only SELL YES at entry(0.47)+1 tick = 0.48 (never chases down to 0.43, no bid!)
        self.assertIsNone(s.orders["bid"])
        self.assertIsNotNone(s.orders["ask"])
        self.assertAlmostEqual(s.orders["ask"][1], 0.48)
        self.assertTrue(s.orders["ask"][4])  # sell=True

        # If book jumps above 0.48 to (0.50, 0.52), clamp to ob[0][0]+tick = 0.51 so post-only never crosses
        self.cur_book = ([(0.50, 20.0)], [(0.52, 20.0)], 0.01)
        clock.t += 5
        asyncio.run(t.step(clock.t, cfgs))
        self.assertAlmostEqual(s.orders["ask"][1], 0.51)

    def test_no_fill_quotes_only_sell_no_at_entry_minus_1_tick_and_times_out_at_12h(self):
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
        # When book widens to (0.49, 0.51), target SELL NO at entry+1 tick = NO 0.50 == YES 0.50 fits post-only
        self.cur_book = ([(0.49, 20.0)], [(0.51, 20.0)], 0.01)
        clock.t += 5
        asyncio.run(t.step(clock.t, cfgs))
        self.assertAlmostEqual(s.orders["bid"][1], 0.50)

        # Rebalance retires C1 -> keeps flip-to-maker exit alive for 12h (not flattened at 1h!)
        t.apply_rebalance([], {"available_markets": 0, "available_cap": 0, "available_m1": 0}, clock.t)
        clock.t += 6 * 3600
        asyncio.run(t.step(clock.t, cfgs))
        self.assertAlmostEqual(s.pos(), -20.0)
        self.assertAlmostEqual(s.orders["bid"][1], 0.50)

        # Past 12h timeout -> flattened by taker
        clock.t += 6 * 3600 + 10
        asyncio.run(t.step(clock.t, cfgs))
        self.assertAlmostEqual(s.pos(), 0.0)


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


if __name__ == "__main__":
    unittest.main()
