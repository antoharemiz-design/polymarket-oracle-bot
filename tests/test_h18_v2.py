"""H18 v2 (research/PREREG_H18_V2.md): phase 17 (Configuration D) is the default; relaxes max_share to 35%,
max_price_range to 25 c, max_trades_day to 25/day, and sets test_days to 2.0 (48 h); new-run reuses archived
phase 16 snapshots without a 24 h warm-up."""
import json
import os
import tempfile
import unittest

from polybot import lp
from test_h13 import ISO, NOW, Clock, _Env
import test_h13_v2 as v2
from test_h18 import _h18_events

DAY = 86400


class Phase17ConfigTest(unittest.TestCase):
    def test_phase17_rules(self):
        with _Env(LP_PHASE=None, LP_CAPITAL_USD=None, LP_QUOTE_BUDGET_USD=None, LP_MAX_TRADES_DAY=None,
                  LP_MAX_PRICE_RANGE=None, LP_MAX_MARKET_CAP=None, LP_MAX_SHARE=None, LP_STOP_LOSS_USD=None,
                  LP_TEST_DAYS=None):
            c = lp.from_env(phase=17)
        self.assertEqual(c.phase, 17)
        self.assertEqual((c.max_share, c.max_price_range, c.max_trades_day, c.test_days), (0.35, 0.25, 25.0, 2.0))
        self.assertEqual((c.quote_budget_usd, c.capital_usd, c.stop_loss_usd, c.mtm_stop_usd), (150.0, 175.0, 25.0, 35.0))
        self.assertEqual((c.market_loss_usd, c.event_loss_usd, c.max_market_cap, c.rebalance_h), (4.0, 6.0, 35.0, 6.0))
        self.assertEqual((c.pos_limit_mult, c.pos_hard_mult, c.control_phase, c.paper_queue), (1.0, 1.5, 0, 2))
        self.assertEqual((c.rank_min_age_days, c.min_hours_left, c.min_rate_usd, c.min_quotable), (3.0, 72.0, 5.0, 0.75))

    def test_snapshot_rules_match_phase13(self):
        """new-run reuses phase 13-16 snapshots for phase 17: snapshot-taking settings match (min_age_days stays 0)."""
        a, b = lp.phase13_config(), lp.phase17_config()
        for k in ("kmax", "mid_lo", "mid_hi", "size_floor", "snapshot_gap_s", "max_min_size", "min_age_days",
                  "min_days_left", "exclude_categories", "lookback_h", "snapshots_keep_h"):
            self.assertEqual(getattr(a, k), getattr(b, k), k)


class Phase17SelectionTest(unittest.TestCase):
    """Configuration D accepts range=22 c / tpd=20/day (rejected by phase 16) while still rejecting range=28 c
    and tpd=30/day."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.now = NOW
        self.conds = ["M22", "M28", "B30"]
        self.rw = {c: {"rate": 10.0, "v": 4.5, "min": 10.0} for c in self.conds}
        thin = ([(0.48, 20.0), (0.47, 20.0)], [(0.52, 20.0), (0.53, 20.0)], 0.01)
        self.books = {f"Y{c}": thin for c in self.conds}

    def gamma(self, conds):
        return {c: {"conditionId": c, "question": f"Will milestone {c} occur in 2027?",
                    "events": [{"id": f"E{c}", "title": f"Milestone {c}"}],
                    "clobTokenIds": json.dumps([f"Y{c}", f"N{c}"]), "feesEnabled": False,
                    "createdAt": ISO(self.now - 10 * DAY), "endDate": ISO(self.now + 30 * DAY),
                    "active": True, "closed": False, "acceptingOrders": True}
                for c in conds if c in self.conds}

    def trades(self, c):
        t = self.now + 4 * 1800
        if c == "M22":
            # 140 trades over 7d = 20/day, range = 22c (0.39..0.61) -> rejected by phase 16, kept by phase 17
            return [(t - i * 4000, 0, "B", 0.39 if i == 0 else (0.61 if i == 1 else 0.50), 5.0, f"a{i}")
                    for i in range(140)]
        if c == "M28":
            return [(t - 7200, 0, "B", 0.36, 5.0, "r1"), (t - 3600, 0, "S", 0.64, 5.0, "r2")]
        # 210 trades over 7d = 30/day -> rejected by phase 17
        return [(t - i * 2500, 0, "B", 0.50, 5.0, f"b{i}") for i in range(210)]

    def test_phase16_vs_phase17_selection(self):
        st16 = lp.SnapStore(lp.phase16_config(lp_dir=tempfile.mkdtemp(), lookback_h=2.0, min_quotable=0.5),
                            log=lambda *a: None, clock=Clock(), rewards_fn=lambda: self.rw,
                            books_fn=lambda toks: {t: self.books[t] for t in toks if t in self.books},
                            gamma_fn=self.gamma, trades_fn=self.trades)
        st17 = lp.SnapStore(lp.phase17_config(lp_dir=self.tmp, lookback_h=2.0, min_quotable=0.5),
                            log=lambda *a: None, clock=Clock(), rewards_fn=lambda: self.rw,
                            books_fn=lambda toks: {t: self.books[t] for t in toks if t in self.books},
                            gamma_fn=self.gamma, trades_fn=self.trades)
        for st in (st16, st17):
            for i in range(5):
                st.take(self.now + i * 1800)
        t16, _ = st16.rank(self.now + 4 * 1800)
        t17, _ = st17.rank(self.now + 4 * 1800)
        self.assertEqual(t16, [])
        self.assertEqual([m["cond"] for m in t17], ["M22"])
        self.assertEqual(st17.flow["M22"]["left_out"], "")
        self.assertTrue(st17.flow["M28"]["left_out"].startswith("range 28.0c"), st17.flow["M28"])
        self.assertTrue(st17.flow["B30"]["left_out"].startswith("busy 30.0/day"), st17.flow["B30"])


class Phase17ReportAndServiceTest(unittest.TestCase):
    def test_report_48h_and_share40(self):
        r = lp.h18_report(_h18_events(hours=48.0, m1=18.0, mtm=-1.5, share=0.38, pos=1.0),
                          hours=48.0, share_max=0.40)
        self.assertEqual(r["verdict"], "PASS", r)
        r_bad = lp.h18_report(_h18_events(hours=48.0, share=0.42), hours=48.0, share_max=0.40)
        self.assertIn("no market > 40%", r_bad["verdict"])

    def test_service_and_status_lines(self):
        from polybot import service
        tmp = tempfile.mkdtemp()
        with _Env(LP_PHASE="17"):
            svc = service.Service(data=tmp, mode="paper", geoblock_fn=lambda: {"blocked": False})
            self.assertEqual(svc.config().phase, 17)
            self.assertIsNone(svc.control_arm())
        out = "\n".join(service._h18_lines(_h18_events(hours=10.0), NOW + 36000, phase=17))
        self.assertIn("H18 v2: критерии (research/PREREG_H18_V2.md)", out)
        self.assertIn("из 48", out)
        self.assertIn("≤ 40%", out)


class NewRunPhase17Test(v2.NewRunTest):
    """new-run for phase 17 reuses archived phase 16 snapshots without copying paper-control."""

    def test_snapshots_reused_from_phase16_without_control(self):
        with _Env(LP_PHASE=None):
            data, out = self.run_new_run(phase_a=16, phase_b=8, env_extra="LP_PHASE=17\n")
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
