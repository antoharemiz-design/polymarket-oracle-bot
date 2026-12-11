"""H18 (research/PREREG_H18.md): phase 16 rules (phase 17, tests/test_h18_v2.py, is the default now); quiet-flow
diversified liquidity rewards (<= 15 trades/day, <= 15 c YES price range over 7 d, age >= 3 d, cap <= $35,
max share <= 25%, pos <= 1.0 N, no control arm B); new-run reuses snapshots from archived phase 13-16 runs."""
import json
import os
import tempfile
import unittest

from polybot import lp
from test_h13 import ISO, NOW, Clock, _Env, _h13_events
import test_h13_v2 as v2

DAY = 86400


class Phase16ConfigTest(unittest.TestCase):
    def test_phase16_rules(self):
        with _Env(LP_PHASE=None, LP_CAPITAL_USD=None, LP_QUOTE_BUDGET_USD=None, LP_MAX_TRADES_DAY=None,
                  LP_MAX_PRICE_RANGE=None, LP_MAX_MARKET_CAP=None, LP_MAX_SHARE=None, LP_STOP_LOSS_USD=None):
            c = lp.from_env(phase=16)
        self.assertEqual(c.phase, 16)
        self.assertEqual((c.max_trades_day, c.max_price_range, c.quiet_lookback_d, c.max_market_cap, c.rank_min_age_days),
                         (15.0, 0.15, 7.0, 35.0, 3.0))
        self.assertEqual((c.min_trades_day, c.min_side_trades, c.min_back_flow, c.min_days_active, c.control_phase),
                         (0.0, 0, 0.0, 0, 0))
        self.assertEqual((c.max_share, c.markets_max, c.pos_limit_mult, c.pos_hard_mult), (0.25, 10, 1.0, 1.5))
        self.assertEqual((c.quote_budget_usd, c.capital_usd, c.stop_loss_usd, c.mtm_stop_usd), (150.0, 175.0, 25.0, 35.0))
        self.assertEqual((c.market_loss_usd, c.event_loss_usd, c.rebalance_h, c.exit_window_h, c.paper_queue),
                         (4.0, 6.0, 6.0, 12.0, 2))
        self.assertEqual((c.min_hours_left, c.min_rate_usd, c.min_quotable, c.related_filter), (72.0, 5.0, 0.75, 1))

    def test_snapshot_rules_match_phase13(self):
        """new-run reuses phase 13-15 snapshots for phase 16: snapshot-taking settings match (min_age_days stays 0)."""
        a, b = lp.phase13_config(), lp.phase16_config()
        for k in ("kmax", "mid_lo", "mid_hi", "size_floor", "snapshot_gap_s", "max_min_size", "min_age_days",
                  "min_days_left", "exclude_categories", "lookback_h", "snapshots_keep_h"):
            self.assertEqual(getattr(a, k), getattr(b, k), k)


class QuietCheckTest(unittest.TestCase):
    def test_quiet_passes(self):
        cfg = lp.phase16_config()
        tr = [(NOW - i * 36000, 0, "B", 0.45 + (i % 3) * 0.02, 10.0, f"q{i}") for i in range(10)]
        self.assertEqual(lp.quiet_check(tr, NOW, cfg), "")
        self.assertEqual(lp.quiet_check([], NOW, cfg), "")

    def test_busy_fails(self):
        cfg = lp.phase16_config()
        # 120 trades over 7 days = 17.1/day > 15/day
        tr = [(NOW - i * 5000, 0, "B", 0.50, 5.0, f"b{i}") for i in range(120)]
        why = lp.quiet_check(tr, NOW, cfg)
        self.assertTrue(why.startswith("busy "), why)

    def test_truncated_page_fails_as_busy(self):
        cfg = lp.phase16_config()
        # 1000 trades spanning ~1.99 days -> 502.8/day
        tr = [(NOW - i * 172, 0, "B", 0.50, 5.0, f"t{i}") for i in range(1000)]
        why = lp.quiet_check(tr, NOW, cfg)
        self.assertTrue(why.startswith("busy 502."), why)

    def test_volatile_range_fails_including_no_conversion(self):
        cfg = lp.phase16_config()
        # One YES trade at 0.40 and one NO trade at 0.42 (which is YES=0.58) -> range 18c > 15c
        tr = [(NOW - 3600, 0, "B", 0.40, 10.0, "a"), (NOW - 1800, 1, "B", 0.42, 10.0, "b")]
        why = lp.quiet_check(tr, NOW, cfg)
        self.assertTrue(why.startswith("range 18.0c"), why)

    def test_disabled_when_zero(self):
        cfg = lp.phase15_config()
        tr = [(NOW - i * 60, 0, "B", 0.20 if i % 2 else 0.80, 10.0, f"x{i}") for i in range(200)]
        self.assertEqual(lp.quiet_check(tr, NOW, cfg), "")


class Phase16SelectionTest(unittest.TestCase):
    """SnapStore.rank with phase 16: rejects young, oversized, busy, and volatile markets; keeps quiet diversified
    markets with max share <= 25%."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.now = NOW
        # Q1..Q5: 5 valid quiet markets across 5 distinct events; DOM: >25% M1 share (banned by allocate);
        # YNG: <3d old; BIG: cap > $35; BSY: >15/d; VOL: >15c
        self.conds = ["Q1", "Q2", "Q3", "Q4", "Q5", "DOM", "YNG", "BIG", "BSY", "VOL"]
        self.rw = {c: {"rate": 10.0, "v": 4.5, "min": 40.0 if c == "BIG" else 10.0} for c in self.conds}
        self.rw["DOM"]["rate"] = 50.0  # > 25% of M1 -> excluded by max_share=0.25
        thin = ([(0.48, 20.0), (0.47, 20.0)], [(0.52, 20.0), (0.53, 20.0)], 0.01)
        self.books = {f"Y{c}": thin for c in self.conds}

    def gamma(self, conds):
        out = {}
        for c in conds:
            if c not in self.conds:
                continue
            age = 1.0 if c == "YNG" else 10.0
            out[c] = {"conditionId": c, "question": f"Will quiet milestone {c} occur in 2027?",
                      "events": [{"id": f"E{c}", "title": f"Milestone {c}"}],
                      "clobTokenIds": json.dumps([f"Y{c}", f"N{c}"]), "feesEnabled": False,
                      "createdAt": ISO(self.now - age * DAY), "endDate": ISO(self.now + 30 * DAY),
                      "active": True, "closed": False, "acceptingOrders": True}
        return out

    def trades(self, c):
        t = self.now + 4 * 1800
        if c == "BSY":
            return [(t - i * 3600, 0, "B", 0.50, 10.0, f"bsy{i}") for i in range(130)]
        if c == "VOL":
            return [(t - 7200, 0, "B", 0.35, 10.0, "v1"), (t - 3600, 0, "S", 0.55, 10.0, "v2")]
        return [(t - i * DAY, 0, "B", 0.49 + (i % 2) * 0.02, 5.0, f"{c}{i}") for i in range(3)]

    def test_rank_filters_and_diversifies(self):
        cfg = lp.phase16_config(lp_dir=self.tmp, lookback_h=2.0, min_quotable=0.5, max_share=0.25)
        st = lp.SnapStore(cfg, log=lambda *a: None, clock=Clock(), rewards_fn=lambda: self.rw,
                          books_fn=lambda toks: {t: self.books[t] for t in toks if t in self.books}, gamma_fn=self.gamma,
                          trades_fn=self.trades)
        for i in range(5):
            st.take(self.now + i * 1800)
        target, summary = st.rank(self.now + 4 * 1800)
        picked = {m["cond"] for m in target}
        self.assertEqual(picked, {"Q1", "Q2", "Q3", "Q4", "Q5"})
        self.assertNotIn("YNG", st.flow)  # dropped at eligible() via rank_min_age_days
        self.assertTrue(st.flow["BIG"]["left_out"].startswith("cap $"), st.flow["BIG"])
        self.assertTrue(st.flow["BSY"]["left_out"].startswith("busy "), st.flow["BSY"])
        self.assertTrue(st.flow["VOL"]["left_out"].startswith("range "), st.flow["VOL"])
        self.assertLessEqual(summary["largest_share"], 0.25 + 1e-9)


def _h18_events(hours=72.0, m1=18.0, mtm=-1.5, share=0.34, pos=1.0, errors=()):
    ev = _h13_events(NOW, hours=hours, m1=m1, mtm=mtm, errors=errors)
    other = (1.0 - share) / 2.0
    for e in ev:
        if e["event"] == "window":
            for c, sh in zip(("C1", "C2", "C3"), (share, other, other)):
                e["markets"][c]["m1_usd_day"] = m1 * sh
        elif e["event"] == "pnl" and e["ts"] > NOW + 10:
            e["positions"]["C1"] = [20.0 * pos, 0.0]
    return ev


class H18ReportTest(unittest.TestCase):
    def test_pass(self):
        r = lp.h18_report(_h18_events(m1=18.0, mtm=-1.5, share=0.34, pos=1.0))
        self.assertEqual(r["verdict"], "PASS", r)
        self.assertGreater(r["net_usd_day"], 10.0)

    def test_fail_criteria(self):
        r = lp.h18_report(_h18_events(m1=12.0, mtm=-9.0, share=0.34))
        self.assertIn("net >= $10/day", r["verdict"])
        r = lp.h18_report(_h18_events(share=0.40))
        self.assertIn("no market > 35%", r["verdict"])
        r = lp.h18_report(_h18_events(share=0.34, pos=1.8))
        self.assertIn("position <= 1.5 N", r["verdict"])
        r = lp.h18_report(_h18_events(share=0.34, errors=["place rejected"]))
        self.assertIn("bot errors 0", r["verdict"])

    def test_stop_and_running(self):
        ev = _h13_events(NOW, hours=10.0) + [{"event": "stop", "ts": NOW + 36000, "reason": "wallet loss", "pnl": -25.0}]
        self.assertTrue(lp.h18_report(ev)["verdict"].startswith("FAIL: stopped (wallet loss)"))
        self.assertTrue(lp.h18_report(_h13_events(NOW, hours=24.0))["verdict"].startswith("running"))


class Phase16ServiceTest(unittest.TestCase):
    def test_no_control_arm_and_status_lines(self):
        from polybot import service
        tmp = tempfile.mkdtemp()
        with _Env(LP_PHASE="16"):
            svc = service.Service(data=tmp, mode="paper", geoblock_fn=lambda: {"blocked": False})
            self.assertEqual(svc.config().phase, 16)
            self.assertIsNone(svc.control_arm())
        out = "\n".join(service._h18_lines(_h13_events(NOW, hours=10.0), NOW + 36000, phase=16))
        self.assertIn("H18: критерии (research/PREREG_H18.md)", out)
        self.assertIn("Вердикт: идёт", out)


class NewRunPhase16Test(v2.NewRunTest):
    """new-run for phase 16 reuses archived phase 15 snapshots without copying paper-control."""

    def test_snapshots_reused_from_phase15_without_control(self):
        with _Env(LP_PHASE=None):
            data, out = self.run_new_run(phase_a=15, phase_b=8, env_extra="LP_PHASE=16\n")
        self.assertEqual(self.rows(os.path.join(data, "paper", "snaps", "rows.jsonl")), "paper")
        self.assertFalse(os.path.exists(os.path.join(data, "paper-control")))
        self.assertEqual(out.count("reused: no warm-up"), 1, out)

    def test_snapshots_reused(self):
        pass

    def test_not_reused_from_another_phase(self):
        pass

    def test_not_reused_for_an_older_phase(self):
        pass


if __name__ == "__main__":
    unittest.main()
