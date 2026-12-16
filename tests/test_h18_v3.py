"""H18 v3 (research/PREREG_H18_V3.md): phase 18 is the default; requires min_quotable=0.90 and
min_comp_levels=2.0 on top of phase 17 ($150 quotes, max_share 35%, 48 h paper test) to eliminate
zero-competitor flickering markets; new-run reuses archived phase 13-18 snapshots without a warm-up."""
import json
import os
import tempfile
import unittest

from polybot import lp
from test_h13 import ISO, NOW, Clock, _Env
import test_h13_v2 as v2
from test_h18 import _h18_events

DAY = 86400


class Phase18ConfigTest(unittest.TestCase):
    def test_phase18_config(self):
        with _Env(LP_PHASE="18", LP_CAPITAL_USD=None, LP_QUOTE_BUDGET_USD=None, LP_MAX_TRADES_DAY=None,
                  LP_MAX_PRICE_RANGE=None, LP_MAX_MARKET_CAP=None, LP_MAX_SHARE=None, LP_STOP_LOSS_USD=None,
                  LP_TEST_DAYS=None, LP_MIN_QUOTABLE=None, LP_MIN_COMP_LEVELS=None):
            c = lp.from_env()
        self.assertEqual(c.phase, 18)
        self.assertEqual((c.min_quotable, c.min_comp_levels), (0.90, 2.0))
        self.assertEqual((c.max_share, c.max_price_range, c.max_trades_day, c.test_days), (0.35, 0.25, 25.0, 2.0))
        self.assertEqual((c.quote_budget_usd, c.capital_usd, c.stop_loss_usd, c.mtm_stop_usd), (150.0, 175.0, 25.0, 35.0))
        self.assertEqual((c.market_loss_usd, c.event_loss_usd, c.max_market_cap, c.rebalance_h), (4.0, 6.0, 35.0, 6.0))
        self.assertEqual((c.pos_limit_mult, c.pos_hard_mult, c.control_phase, c.paper_queue), (1.0, 1.5, 0, 2))
        self.assertEqual((c.rank_min_age_days, c.min_hours_left, c.min_rate_usd), (3.0, 72.0, 5.0))

    def test_snapshot_rules_match_phase13(self):
        """new-run reuses phase 13-17 snapshots for phase 18: snapshot-taking settings match (min_age_days stays 0)."""
        a, b = lp.phase13_config(), lp.phase18_config()
        for k in ("kmax", "mid_lo", "mid_hi", "size_floor", "snapshot_gap_s", "max_min_size", "min_age_days",
                  "min_days_left", "exclude_categories", "lookback_h", "snapshots_keep_h"):
            self.assertEqual(getattr(a, k), getattr(b, k), k)


class Phase18SelectionTest(unittest.TestCase):
    """Phase 18 drops markets below 90% quotability (Q80: 8/10 = 80%) and markets with < 2 competitor
    levels >= min_size (C1: 1 level), while keeping steady markets with >= 2 competitor levels (OK2)."""

    def setUp(self):
        self.now = NOW
        self.conds = ["Q80", "C1", "OK2"]
        self.rw = {c: {"rate": 10.0, "v": 4.5, "min": 10.0} for c in self.conds}
        self.step = 0

    def gamma(self, conds):
        return {c: {"conditionId": c, "question": f"Will milestone {c} occur in 2027?",
                    "events": [{"id": f"E{c}", "title": f"Milestone {c}"}],
                    "clobTokenIds": json.dumps([f"Y{c}", f"N{c}"]), "feesEnabled": False,
                    "createdAt": ISO(self.now - 10 * DAY), "endDate": ISO(self.now + 30 * DAY),
                    "active": True, "closed": False, "acceptingOrders": True}
                for c in conds if c in self.conds}

    def books(self, toks):
        ok_book = ([(0.48, 20.0), (0.47, 20.0)], [(0.52, 20.0), (0.53, 20.0)], 0.01)
        one_comp = ([(0.48, 20.0)], [(0.52, 2.0)], 0.01)      # 1 level >= min_size=10
        empty_book = ([], [], 0.01)
        out = {}
        for t in toks:
            if t == "YQ80":
                out[t] = ok_book if self.step < 8 else empty_book
            elif t == "YC1":
                out[t] = one_comp
            elif t == "YOK2":
                out[t] = ok_book
        return out

    def trades(self, c):
        t = self.now + 9 * 1800
        return [(t - 7200, 0, "B", 0.49, 5.0, f"{c}1"), (t - 3600, 0, "S", 0.51, 5.0, f"{c}2")]

    def test_phase17_vs_phase18_selection(self):
        st17 = lp.SnapStore(lp.phase17_config(lp_dir=tempfile.mkdtemp(), lookback_h=5.0, max_share=1.0),
                            log=lambda *a: None, clock=Clock(), rewards_fn=lambda: self.rw,
                            books_fn=self.books, gamma_fn=self.gamma, trades_fn=self.trades)
        st18 = lp.SnapStore(lp.phase18_config(lp_dir=tempfile.mkdtemp(), lookback_h=5.0, max_share=1.0),
                            log=lambda *a: None, clock=Clock(), rewards_fn=lambda: self.rw,
                            books_fn=self.books, gamma_fn=self.gamma, trades_fn=self.trades)
        for i in range(10):
            self.step = i
            st17.take(self.now + i * 1800)
            st18.take(self.now + i * 1800)
        t17, sm17 = st17.rank(self.now + 9 * 1800)
        t18, sm18 = st18.rank(self.now + 9 * 1800)
        self.assertEqual(sm17["available_markets"], 3)
        self.assertEqual(sm18["available_markets"], 1)
        self.assertEqual({m["cond"] for m in t17}, {"Q80", "C1", "OK2"})
        self.assertEqual([m["cond"] for m in t18], ["OK2"])


class Phase18ServiceTest(unittest.TestCase):
    def test_service_and_status_lines(self):
        from polybot import service
        tmp = tempfile.mkdtemp()
        with _Env(LP_PHASE="18"):
            svc = service.Service(data=tmp, mode="paper", geoblock_fn=lambda: {"blocked": False})
            self.assertEqual(svc.config().phase, 18)
            self.assertIsNone(svc.control_arm())
        out = "\n".join(service._h18_lines(_h18_events(hours=10.0), NOW + 36000, phase=18))
        self.assertIn("H18 v3: критерии (research/PREREG_H18_V3.md)", out)
        self.assertIn("из 48", out)
        self.assertIn("≤ 40%", out)


class NewRunPhase18Test(v2.NewRunTest):
    """new-run for phase 18 reuses archived phase 17 snapshots without copying paper-control."""

    def test_snapshots_reused_from_phase17_without_control(self):
        with _Env(LP_PHASE=None):
            data, out = self.run_new_run(phase_a=17, phase_b=8, env_extra="LP_PHASE=18\n")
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
