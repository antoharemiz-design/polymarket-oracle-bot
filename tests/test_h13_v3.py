"""H13 v3 (research/PREREG_H13_V3.md): phase 15 is the default; a market must have been traded on each of the 2 days
before the selection (a one-day news spike is left out), 2 back-of-queue contracts a day per $ and 48 h to its end;
new-run reuses the snapshots of the archived phase 14 run."""
import os
import tempfile
import unittest

from polybot import lp
from test_h13 import NOW, Clock, _Env, _control_events, _h13_events
import test_h13_v2 as v2                         # a module, not its classes: discover would run them twice

DAY = 86400


class Phase15ConfigTest(unittest.TestCase):
    def test_phase15_rules(self):
        with _Env(LP_PHASE=None, LP_CAPITAL_USD=None, LP_PAPER_QUEUE=None, LP_MIN_BACK_FLOW=None,
                  LP_MIN_HOURS_LEFT=None, LP_MIN_DAYS_ACTIVE=None):
            c = lp.from_env(phase=15)
        self.assertEqual(c.phase, 15)
        self.assertEqual((c.min_days_active, c.min_back_flow, c.min_hours_left), (2, 2.0, 48.0))
        # the rest is phase 14: the liquidity filter, queue=2 paper fills, the phase 8 control arm, $150, 3 days
        self.assertEqual((c.min_trades_day, c.min_side_trades, c.flow_top, c.paper_queue, c.control_phase),
                         (20.0, 3, 200, 2, 8))
        self.assertEqual((c.weather_only, c.skip_topics, c.flow_charge_c, c.quote_budget_usd, c.test_days),
                         (0, "weather,sports,crypto", 1.0, 150.0, 3.0))
        self.assertEqual((c.capital_usd, c.stop_loss_usd, c.mtm_stop_usd), (200.0, 30.0, 45.0))

    def test_phase14_keeps_its_rules(self):
        with _Env(LP_PHASE=None, LP_MIN_BACK_FLOW=None, LP_MIN_HOURS_LEFT=None, LP_MIN_DAYS_ACTIVE=None):
            c = lp.from_env(phase=14)
        self.assertEqual((c.phase, c.min_days_active, c.min_back_flow, c.min_hours_left), (14, 0, 0.5, 24.0))

    def test_phase15_config(self):
        c = lp.phase15_config(quote_budget_usd=100.0)
        self.assertEqual((c.phase, c.min_days_active, c.min_back_flow, c.paper_queue, c.quote_budget_usd),
                         (15, 2, 2.0, 2, 100.0))

    def test_snapshot_rules_are_those_of_phase13(self):
        """new-run reuses phase 13 and 14 snapshots for phase 15: the settings that shape a snapshot are the same."""
        a, b = lp.phase13_config(), lp.phase15_config()
        for k in ("kmax", "mid_lo", "mid_hi", "size_floor", "snapshot_gap_s", "max_min_size", "min_age_days",
                  "min_days_left", "exclude_categories", "lookback_h", "snapshots_keep_h"):
            self.assertEqual(getattr(a, k), getattr(b, k), k)


class DayCountsTest(unittest.TestCase):
    def test_counts_per_day_newest_first(self):
        tr = [(NOW - 10, 0, "B", 0.5, 1.0, "a"), (NOW - DAY + 5, 0, "B", 0.5, 1.0, "b"),
              (NOW - DAY - 5, 0, "S", 0.5, 1.0, "c"), (NOW - 3 * DAY - 5, 0, "S", 0.5, 1.0, "d"),
              (NOW + 5, 0, "S", 0.5, 1.0, "e")]                  # after the selection: not counted
        self.assertEqual(lp.day_counts(tr, NOW, 2), [2, 1])
        self.assertEqual(lp.day_counts(tr, NOW, 3), [2, 1, 0])
        self.assertEqual(lp.day_counts([], NOW, 2), [0, 0])

    def test_a_full_page_that_does_not_reach_a_day(self):
        """1000 trades in the last 11 h: the page covers neither day in full (a rate of 2000+ a day); neither is held
        against the market. A full page that covers the last day counts it."""
        tr = [(NOW - 1 - 40 * i, 0, "B", 0.5, 1.0, str(i)) for i in range(1000)]
        self.assertEqual(lp.day_counts(tr, NOW, 2), [None, None])
        self.assertEqual(lp.liquid(lp.phase15_config(), 25.0, {"buy": 10, "sell": 15}, 2.5, [None, None]), "")
        tr = [(NOW - 1 - 100 * i, 0, "B", 0.5, 1.0, str(i)) for i in range(1000)]     # back to 27.8 h before
        self.assertEqual(lp.day_counts(tr, NOW, 2), [864, None])


class LiquidDaysTest(unittest.TestCase):
    def test_reasons(self):
        cfg = lp.phase15_config()
        self.assertEqual(lp.liquid(cfg, 25.0, {"buy": 10, "sell": 15}, 2.5, [30, 21]), "")
        self.assertEqual(lp.liquid(cfg, 25.0, {"buy": 10, "sell": 15}, 2.5, [48, 3]), "days 48/3")
        self.assertEqual(lp.liquid(cfg, 25.0, {"buy": 10, "sell": 15}, 2.5, [5, None]), "days 5/-")
        # the back-of-queue floor is 2 per $ now
        self.assertTrue(lp.liquid(cfg, 25.0, {"buy": 10, "sell": 15}, 1.5, [30, 21]).startswith("back-of-queue 1.50"))
        # phase 14: the days are not looked at
        self.assertEqual(lp.liquid(lp.phase14_config(), 25.0, {"buy": 10, "sell": 15}, 0.8, [48, 3]), "")


class Phase15SelectionTest(v2.Phase14SelectionTest):
    """SnapStore.rank with phase 15: market P is as busy as L in the window, but its trades are a one-day spike (2 on the
    day before); it is left out with "days"; L, traded on both days, is kept."""

    def setUp(self):
        super().setUp()
        self.metas["P"] = ("Will gadget P ship by 2027?", "Gadget P")
        self.rw["P"] = dict(self.rw["L"])
        self.books["YP"] = self.books["YL"]

    def trades(self, c):
        now = NOW + 4 * 1800
        if c in ("L", "P"):
            win = super().trades("L")
            day1 = [(now - 3 * 3600 - 600 * i, 0, "B", 0.30, 5.0, f"{c}1{i}") for i in range(22 if c == "P" else 15)]
            day2 = [(now - DAY - 3600 - 600 * i, 0, "S", 0.30, 5.0, f"{c}2{i}") for i in range(2 if c == "P" else 20)]
            return win + day1 + day2
        return super().trades(c)

    def test_rank(self):
        cfg = lp.phase15_config(lp_dir=self.tmp, lookback_h=2.0)
        st = lp.SnapStore(cfg, log=lambda *a: None, clock=Clock(), rewards_fn=lambda: self.rw,
                          books_fn=lambda toks: {t: self.books[t] for t in toks if t in self.books}, gamma_fn=self.gamma,
                          trades_fn=self.trades)
        for i in range(5):
            st.take(NOW + i * 1800)
        target, summary = st.rank(NOW + 4 * 1800)
        self.assertEqual([m["cond"] for m in target], ["L"])
        why = {c: f["left_out"] for c, f in st.flow.items()}
        self.assertEqual(why["L"], "")
        self.assertEqual(why["P"], "days 30/2")
        self.assertEqual((st.flow["L"]["daily"], st.flow["P"]["daily"]), ([23, 20], [30, 2]))
        self.assertEqual(summary["flow_left_out"]["days"], 4)               # P, and Q, S, K (no trades the day before)
        self.assertNotIn("trades", summary["flow_left_out"])

    def test_a_failing_tape_leaves_the_market_out(self):
        pass                                                                 # phase 14's test covers it


def _fills(ev, hours_from_start):
    return ev + [{"event": "fill", "ts": NOW + h * 3600, "mkt": "C1", "side": "bid", "price": 0.5, "size": 20.0}
                 for h in hours_from_start]


class EarlyStopTest(unittest.TestCase):
    """research/PREREG_H13_V3.md: under 10 fills of A in its first 36 h of quoting is a FAIL at once."""

    def test_early_stop(self):
        r = lp.h13_report(_fills(_h13_events(NOW, hours=40.0), [1] * 9), _control_events(NOW), min_fills_a=30,
                          early=(36.0, 10))
        self.assertEqual(r["verdict"], "FAIL: A has 9 fills in its first 36 h (< 10): early stop, 30 fills in 72 h "
                                       "cannot be reached")

    def test_fills_after_36_h_do_not_count_for_it(self):
        r = lp.h13_report(_fills(_h13_events(NOW, hours=40.0), [1] * 9 + [37] * 5), _control_events(NOW),
                          min_fills_a=30, early=(36.0, 10))
        self.assertTrue(r["verdict"].startswith("FAIL: A has 9 fills in its first 36 h"), r["verdict"])

    def test_running_while_on_track(self):
        r = lp.h13_report(_fills(_h13_events(NOW, hours=40.0), [1] * 10), _control_events(NOW), min_fills_a=30,
                          early=(36.0, 10))
        self.assertTrue(r["verdict"].startswith("running"), r["verdict"])
        r = lp.h13_report(_fills(_h13_events(NOW, hours=30.0), []), _control_events(NOW), min_fills_a=30,
                          early=(36.0, 10))
        self.assertTrue(r["verdict"].startswith("running"), r["verdict"])     # before 36 h: no verdict yet

    def test_full_run(self):
        r = lp.h13_report(_fills(_h13_events(NOW), [1] * 30), _control_events(NOW), min_fills_a=30, early=(36.0, 10))
        self.assertEqual(r["verdict"], "PASS")
        r = lp.h13_report(_fills(_h13_events(NOW), [1] * 12), _control_events(NOW), min_fills_a=30, early=(36.0, 10))
        self.assertEqual(r["verdict"], "FAIL: A: fills >= 30")
        r = lp.h13_report(_fills(_h13_events(NOW), [1] * 5), _control_events(NOW), min_fills_a=30)   # phase 14: none
        self.assertEqual(r["verdict"], "FAIL: A: fills >= 30")


class Phase15ServiceTest(unittest.TestCase):
    def test_status_lines(self):
        from polybot import service
        tmp = tempfile.mkdtemp()
        ev = _h13_events(NOW, hours=10.0)
        out = "\n".join(service._h13_lines(tmp, ev, NOW + 36000, phase=15))
        self.assertIn("H13 v3: критерии (research/PREREG_H13_V3.md)", out)
        self.assertIn("| 6 | A: исполнений за 72 ч | 0 | ≥ 30; на 36 ч ≥ 10, иначе ранняя остановка | ❌ |", out)
        self.assertIn("Вердикт: идёт", out)
        out = "\n".join(service._h13_lines(tmp, _h13_events(NOW, hours=37.0), NOW + 37 * 3600, phase=15))
        self.assertIn("Вердикт: **FAIL: A has 0 fills in its first 36 h (< 10): early stop", out)
        out = "\n".join(service._h13_lines(tmp, _h13_events(NOW, hours=37.0), NOW + 37 * 3600, phase=14))
        self.assertIn("Вердикт: идёт", out)                                    # phase 14: no early stop


class NewRunPhase15Test(v2.NewRunTest):
    """new-run for phase 15 reuses the archived phase 14 run's snapshots (and phase 13's, tested in test_h13_v2)."""

    def test_snapshots_reused_from_phase14(self):
        data, out = self.run_new_run(phase_a=14, phase_b=8, env_extra="LP_PHASE=15\n")
        self.assertEqual(self.rows(os.path.join(data, "paper", "snaps", "rows.jsonl")), "paper")
        self.assertEqual(self.rows(os.path.join(data, "paper-control", "snaps", "rows.jsonl")), "paper-control")
        self.assertFalse(os.path.exists(os.path.join(data, "paper", "run.json")))
        self.assertEqual(out.count("reused: no warm-up"), 2, out)

    def test_snapshots_reused(self):
        pass                                                                 # inherited: run by test_h13_v2

    def test_not_reused_from_another_phase(self):
        pass

    def test_not_reused_for_an_older_phase(self):
        pass


if __name__ == "__main__":
    unittest.main()
