"""H13 v2 (research/PREREG_H13_V2.md): phase 14's rules (phase 15, tests/test_h13_v3.py, is the default now); the liquidity filter of the selection; the paper fill
rule that reproduced live (queue=2: the latest displayed size is in front of every trade, nothing carried); the control
arm with the same rule; arm A must have at least 30 fills."""
import asyncio
import json
import os
import tempfile
import unittest

from polybot import lp
from test_h13 import ISO, NOW, Clock, _Env, _control_events, _h13_events


class Phase14ConfigTest(unittest.TestCase):
    def test_phase14_rules(self):
        with _Env(LP_PHASE=None, LP_CAPITAL_USD=None, LP_PAPER_QUEUE=None):
            c = lp.from_env(phase=14)
        self.assertEqual(c.phase, 14)
        self.assertEqual((c.min_trades_day, c.min_side_trades, c.min_back_flow, c.flow_top, c.paper_queue),
                         (20.0, 3, 0.5, 200, 2))
        # the rest is phase 13: not weather, persistent markets, the flow charge, the phase 8 control arm, $150
        self.assertEqual((c.weather_only, c.skip_topics, c.min_quotable, c.flow_charge_c, c.size_floor),
                         (0, "weather,sports,crypto", 0.8, 1.0, 20.0))
        self.assertEqual((c.lookback_h, c.rebalance_h, c.snapshot_gap_s, c.control_phase, c.quote_budget_usd),
                         (24.0, 24.0, 1800.0, 8, 150.0))
        self.assertEqual((c.capital_usd, c.stop_loss_usd, c.mtm_stop_usd, c.test_days), (200.0, 30.0, 45.0, 3.0))

    def test_phase13_keeps_its_rules(self):
        with _Env(LP_PHASE=None, LP_PAPER_QUEUE=None):
            c = lp.from_env(phase=13)
        self.assertEqual((c.phase, c.min_trades_day, c.min_side_trades, c.min_back_flow, c.flow_top, c.paper_queue),
                         (13, 0.0, 0, 0.0, 60, 1))

    def test_phase14_config(self):
        c = lp.phase14_config(quote_budget_usd=100.0)
        self.assertEqual((c.phase, c.min_trades_day, c.paper_queue, c.quote_budget_usd), (14, 20.0, 2, 100.0))

    def test_snapshot_rules_are_those_of_phase13(self):
        """deploy/bin/polybot new-run reuses phase 13 snapshots for phase 14: the settings that shape a snapshot must
        be the same."""
        a, b = lp.phase13_config(), lp.phase14_config()
        for k in ("kmax", "mid_lo", "mid_hi", "size_floor", "snapshot_gap_s", "max_min_size", "min_age_days",
                  "min_days_left", "exclude_categories", "lookback_h", "snapshots_keep_h"):
            self.assertEqual(getattr(a, k), getattr(b, k), k)


class LiquidTest(unittest.TestCase):
    def test_reasons(self):
        cfg = lp.phase14_config()
        self.assertEqual(lp.liquid(cfg, 25.0, {"buy": 10, "sell": 15}, 0.8), "")
        self.assertTrue(lp.liquid(cfg, 19.0, {"buy": 10, "sell": 9}, 0.8).startswith("trades 19.0/day"))
        self.assertTrue(lp.liquid(cfg, 25.0, {"buy": 23, "sell": 2}, 0.8).startswith("one-sided 23/2"))
        self.assertTrue(lp.liquid(cfg, 25.0, {"buy": 23}, 0.8).startswith("one-sided 23/0"))
        self.assertTrue(lp.liquid(cfg, 25.0, {"buy": 10, "sell": 15}, 0.3).startswith("back-of-queue 0.30"))
        self.assertEqual(lp.liquid(lp.phase13_config(), 0.0, {}, 0.0), "")       # phase 13: no filter

    def test_back_flow_counts_both_sides(self):
        entries = [{"ts": NOW, "q": {"C": [10.0, 4.5, 10.0, 0.01, 0.50]}, "touch": {"C": [30.0, 50.0]}}]
        tr = [(NOW + 60, 0, "S", 0.49, 40.0, "a"),          # sells YES
              (NOW + 120, 0, "B", 0.51, 40.0, "b"),         # buys YES
              (NOW + 180, 1, "B", 0.52, 100.0, "c"),        # buys NO = sells YES
              (NOW + 240, 0, "S", 0.40, 100.0, "d")]        # outside the zone: not counted
        sides = {}
        lp.back_flow(tr, entries, "C", 20.0, NOW, NOW + 3600, sides=sides)
        self.assertEqual(sides, {"sell": 2, "buy": 1})


class Phase14SelectionTest(unittest.TestCase):
    """SnapStore.rank with phase 14: a market nobody trades, one traded from one side only and one whose trades never
    reach the back of a deep queue are left out, with the reason; a busy two-sided market is kept."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        names = {"L": "Will gadget L ship by 2027?", "Q": "Will gadget Q ship by 2027?",
                 "S": "Will gadget S ship by 2027?", "K": "Will gadget K ship by 2027?"}
        self.metas = {c: (q, f"Gadget {c}") for c, q in names.items()}
        self.rw = {c: {"rate": 10.0, "v": 4.5, "min": 10.0} for c in self.metas}
        thin = ([(0.48, 20.0), (0.47, 20.0)], [(0.52, 20.0), (0.53, 20.0)], 0.01)
        deep = ([(0.48, 900.0), (0.47, 100.0)], [(0.52, 900.0), (0.53, 100.0)], 0.01)
        self.books = {"YL": thin, "YQ": thin, "YS": thin, "YK": deep}

    def gamma(self, conds):
        return {c: {"conditionId": c, "question": self.metas[c][0], "events": [{"id": f"E{c}", "title": self.metas[c][1]}],
                    "clobTokenIds": json.dumps([f"Y{c}", f"N{c}"]), "feesEnabled": False,
                    "createdAt": ISO(NOW - 30 * 86400), "endDate": ISO(NOW + 60 * 86400), "active": True,
                    "closed": False, "acceptingOrders": True}
                for c in conds if c in self.metas}

    def trades(self, c):
        t = NOW + 4 * 1800 - 7200 + 30
        if c == "L":                                        # 8 trades in 2 h, both sides, 1 above the 20 in front
            return [(t + 900 * i, 0, "S" if i % 2 else "B", 0.48 if i % 2 else 0.52, 21.0, f"l{i}") for i in range(8)]
        if c == "S":                                        # as busy, but sellers only
            return [(t + 900 * i, 0, "S", 0.48, 21.0, f"s{i}") for i in range(8)]
        if c == "K":                                        # as busy, both sides, never above the 900 queued in front
            return [(t + 900 * i, 0, "S" if i % 2 else "B", 0.48 if i % 2 else 0.52, 30.0, f"k{i}") for i in range(8)]
        return [(t, 0, "S", 0.48, 30.0, "q0")]              # Q: one trade in 2 h

    def test_rank(self):
        cfg = lp.phase14_config(lp_dir=self.tmp, lookback_h=2.0)
        st = lp.SnapStore(cfg, log=lambda *a: None, clock=Clock(), rewards_fn=lambda: self.rw,
                          books_fn=lambda toks: {t: self.books[t] for t in toks if t in self.books}, gamma_fn=self.gamma,
                          trades_fn=self.trades)
        for i in range(5):
            st.take(NOW + i * 1800)
        target, summary = st.rank(NOW + 4 * 1800)
        self.assertEqual([m["cond"] for m in target], ["L"])
        why = {c: f["left_out"] for c, f in st.flow.items()}
        self.assertEqual(why["L"], "")
        self.assertTrue(why["Q"].startswith("trades 12.0/day"), why["Q"])
        self.assertTrue(why["S"].startswith("one-sided 0/8"), why["S"])
        self.assertTrue(why["K"].startswith("back-of-queue 0.00"), why["K"])
        self.assertEqual((st.flow["L"]["buys"], st.flow["L"]["sells"], st.flow["L"]["back_per_day"]), (4, 4, 96.0))
        self.assertEqual(summary["flow_left_out"], {"trades": 1, "one-sided": 1, "back-of-queue": 1})

    def test_a_failing_tape_leaves_the_market_out(self):
        cfg = lp.phase14_config(lp_dir=self.tmp, lookback_h=2.0)
        logs = []

        def trades(c):
            if c == "L":
                raise OSError("tape down")
            return self.trades(c)
        st = lp.SnapStore(cfg, log=logs.append, clock=Clock(), rewards_fn=lambda: self.rw,
                          books_fn=lambda toks: {t: self.books[t] for t in toks if t in self.books}, gamma_fn=self.gamma,
                          trades_fn=trades)
        for i in range(5):
            st.take(NOW + i * 1800)
        target, _ = st.rank(NOW + 4 * 1800)
        self.assertEqual(target, [])
        self.assertNotIn("L", st.flow)
        self.assertTrue(any("tape down" in x for x in logs), logs)


class PaperQueue2Test(unittest.TestCase):
    """queue=2: every trade meets the displayed size at our price and better in the latest book before it; nothing
    is carried from one trade to the next (queue=1 put the order near the front within minutes)."""

    def make(self, tape, bids, asks, clock, queue=2):
        ex = lp.PaperExec(trades_fn=lambda c: [r for r in tape if r[0] <= clock()], queue=queue, clock=clock)
        ex.since = 0
        ex.observe("C1", bids, asks, clock())
        return ex

    def run_tape(self, ex, clock, observe=()):
        m = {"cond": "C1"}

        async def go():
            await ex.place(m, "bid", 0.48, 20.0)
            for ts, bids in observe:
                ex.observe("C1", bids, [(0.52, 30.0)], ts)
            clock.t = NOW + 100
            return await ex.fills([m])
        return asyncio.run(go())

    def test_nothing_is_carried(self):
        tape = [(NOW + 1, 0, "S", 0.48, 20.0, "k1"),        # 30 in front: nothing for us
                (NOW + 2, 0, "S", 0.48, 25.0, "k2")]        # queue=1: 10 left in front, 15 for us; queue=2: 30 again
        clock = Clock()
        f = self.run_tape(self.make(tape, [(0.48, 30.0)], [(0.52, 30.0)], clock), clock)
        self.assertEqual(f, [])
        clock = Clock()
        f = self.run_tape(self.make(tape, [(0.48, 30.0)], [(0.52, 30.0)], clock, queue=1), clock)
        self.assertEqual([(x["size"], x["ahead"]) for x in f], [(15.0, 10.0)])

    def test_the_latest_book_before_the_trade(self):
        tape = [(NOW + 5, 0, "S", 0.48, 20.0, "k1"),        # book at placement: 30 in front, nothing
                (NOW + 25, 0, "S", 0.48, 15.0, "k2"),       # book at +20: 4 in front: 11 for us
                (NOW + 45, 0, "S", 0.48, 15.0, "k3")]       # book at +40: 50 in front (it refilled): nothing
        clock = Clock()
        ex = self.make(tape, [(0.48, 30.0)], [(0.52, 30.0)], clock)
        f = self.run_tape(ex, clock, observe=[(NOW + 20, [(0.48, 4.0)]), (NOW + 40, [(0.48, 50.0)]),
                                              (NOW + 60, [(0.48, 0.0)])])       # after every trade: not applied
        self.assertEqual([(x["size"], x["ahead"], x["ts"]) for x in f], [(11.0, 4.0, NOW + 25)])

    def test_a_book_of_the_seconds_before_the_trade_is_not_used(self):
        tape = [(NOW + 21, 0, "S", 0.48, 20.0, "k1")]       # the book at +20 shows the match already (30 - 20 = 10)
        clock = Clock()
        ex = self.make(tape, [(0.48, 30.0)], [(0.52, 30.0)], clock)
        f = self.run_tape(ex, clock, observe=[(NOW + 10, [(0.48, 30.0)]), (NOW + 20, [(0.48, 10.0)])])
        self.assertEqual(f, [])                             # the book of +10 (30 in front) meets the trade
        tape[0] = (NOW + 23, 0, "S", 0.48, 35.0, "k2")      # 3 s after a book that shows 10 in front: 20 for us
        clock = Clock()
        ex = self.make(tape, [(0.48, 30.0)], [(0.52, 30.0)], clock)
        f = self.run_tape(ex, clock, observe=[(NOW + 20, [(0.48, 10.0)])])
        self.assertEqual([(x["size"], x["ahead"]) for x in f], [(20.0, 10.0)])

    def test_trade_through_our_price(self):
        tape = [(NOW + 5, 0, "S", 0.46, 45.0, "k1")]       # through our 0.48: the 30 there go first, then 15 of us
        clock = Clock()
        ex = self.make(tape, [(0.48, 30.0), (0.47, 10.0)], [(0.52, 30.0)], clock)
        f = self.run_tape(ex, clock)
        self.assertEqual([(x["size"], x["ahead"]) for x in f], [(15.0, 30.0)])

    def test_old_books_are_dropped(self):
        clock = Clock()
        ex = self.make([], [(0.48, 30.0)], [(0.52, 30.0)], clock)

        async def go():
            await ex.place({"cond": "C1"}, "bid", 0.48, 20.0)
        asyncio.run(go())
        o = next(iter(ex.orders.values()))
        for i in range(1, 400):                             # a book every 5 s for 33 minutes
            ex.observe("C1", [(0.48, float(i))], [(0.52, 30.0)], NOW + 5 * i)
        self.assertLessEqual(len(o["obs"]), ex.OBS_KEEP_S / 5 + 2)
        self.assertEqual(ex._queue_at(o, NOW + 5 * 399), 398.0)     # the book of the trade's second: not used
        self.assertEqual(ex._queue_at(o, NOW + 5 * 399 + 3), 399.0)


class H13V2ReportTest(unittest.TestCase):
    def test_fills_of_a_are_a_criterion(self):
        def with_fills(n):
            ev = _h13_events(NOW)
            return ev + [{"event": "fill", "ts": NOW + 600 + i, "mkt": "C1", "side": "bid", "price": 0.5, "size": 20.0}
                         for i in range(n)]
        r = lp.h13_report(with_fills(29), _control_events(NOW), min_fills_a=30)
        self.assertEqual(r["verdict"], "FAIL: A: fills >= 30")
        self.assertEqual(r["fills_a_all"], 29)
        r = lp.h13_report(with_fills(30), _control_events(NOW), min_fills_a=30)
        self.assertEqual(r["verdict"], "PASS")
        r = lp.h13_report(with_fills(0), _control_events(NOW))                 # phase 13: not a criterion
        self.assertEqual(r["verdict"], "PASS")


class Phase14ServiceTest(unittest.TestCase):
    """The control arm takes arm A's fill rule; status.md shows the v2 criteria with the fill count."""

    def test_control_arm_uses_the_queue_of_arm_a(self):
        from polybot import service
        from test_h13 import ControlArmServiceTest
        t = ControlArmServiceTest()
        _, tmp, base, kw = t.setup()
        with _Env(**dict(base, LP_PHASE="14")):
            arm = service.Service(**kw).control_arm()
            self.assertEqual((arm.config().phase, arm.config().paper_queue), (8, 2))
        with _Env(**dict(base, LP_PHASE="13")):
            arm = service.Service(**kw).control_arm()
            self.assertEqual((arm.config().phase, arm.config().paper_queue), (8, 1))

    def test_status_lines(self):
        from polybot import service
        tmp = tempfile.mkdtemp()
        ev = _h13_events(NOW, hours=10.0)
        out = "\n".join(service._h13_lines(tmp, ev, NOW + 36000, phase=14))
        self.assertIn("H13 v2: критерии (research/PREREG_H13_V2.md)", out)
        self.assertIn("| 6 | A: исполнений за 72 ч | 0 | ≥ 30 | ❌ |", out)
        out = "\n".join(service._h13_lines(tmp, ev, NOW + 36000, phase=13))
        self.assertIn("H13: критерии (research/PREREG_H13.md)", out)
        self.assertNotIn("исполнений за 72 ч", out)


class NewRunTest(unittest.TestCase):
    """deploy/bin/polybot new-run (paper, phase 14): the archived phase 13 run's book snapshots, and the phase 8
    control arm's, are copied into the new run directories, so the new run quotes without a warm-up."""
    ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    def run_new_run(self, phase_a=13, phase_b=8, env_extra=""):
        import shutil
        import subprocess
        tmp = tempfile.mkdtemp()
        data, etc, bin_ = (os.path.join(tmp, x) for x in ("data", "etc", "bin"))
        for d in (etc, bin_):
            os.makedirs(d)
        for run, ph in (("paper", phase_a), ("paper-control", phase_b)):
            os.makedirs(os.path.join(data, run, "snaps"))
            with open(os.path.join(data, run, "run.json"), "w") as f:
                json.dump({"started": NOW, "test_days": 3.0, "mode": "paper", "phase": ph}, f)
            with open(os.path.join(data, run, "snaps", "rows.jsonl"), "w") as f:
                f.write(json.dumps({"ts": NOW, "run": run}) + "\n")
        with open(os.path.join(etc, "env"), "w") as f:
            f.write("POLYBOT_MODE=paper\n" + env_extra)
        real_install = shutil.which("install")
        stubs = {"systemctl": "#!/bin/sh\nexit 0\n", "id": "#!/bin/sh\necho 0\n",
                 # the test runs without the polybot user: the owner options are dropped
                 "install": "#!/bin/sh\nargs=\"\"\nskip=0\nfor a in \"$@\"; do\n  if [ $skip = 1 ]; then skip=0; continue; fi\n"
                            "  case \"$a\" in -o|-g) skip=1;; *) args=\"$args '$a'\";; esac\ndone\n"
                            f"eval exec {real_install} $args\n"}
        for name, body in stubs.items():
            with open(os.path.join(bin_, name), "w") as f:
                f.write(body)
            os.chmod(os.path.join(bin_, name), 0o755)
        env = dict(os.environ, PATH=bin_ + os.pathsep + os.environ.get("PATH", ""), POLYBOT_DATA=data,
                   POLYBOT_ETC=etc, POLYBOT_ROOT=tmp)
        out = subprocess.run(["bash", os.path.join(self.ROOT, "deploy", "bin", "polybot"), "new-run"], env=env,
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        return data, out.stdout

    def rows(self, path):
        with open(path) as f:
            return json.loads(f.readline())["run"]

    def test_snapshots_reused(self):
        data, out = self.run_new_run(env_extra="LP_PHASE=14\n")
        self.assertEqual(self.rows(os.path.join(data, "paper", "snaps", "rows.jsonl")), "paper")
        self.assertEqual(self.rows(os.path.join(data, "paper-control", "snaps", "rows.jsonl")), "paper-control")
        self.assertFalse(os.path.exists(os.path.join(data, "paper", "run.json")))     # a new run, not a resumed one
        self.assertEqual(out.count("reused: no warm-up"), 2, out)
        arch = [d for d in os.listdir(data) if d.startswith("paper-archived-")]
        self.assertEqual(len(arch), 1)
        self.assertTrue(os.path.exists(os.path.join(data, arch[0], "snaps", "rows.jsonl")))   # copied, not moved

    def test_not_reused_from_another_phase(self):
        data, out = self.run_new_run(phase_a=8, phase_b=13)
        self.assertFalse(os.path.exists(os.path.join(data, "paper")))
        self.assertFalse(os.path.exists(os.path.join(data, "paper-control")))
        self.assertNotIn("reused", out)

    def test_not_reused_for_an_older_phase(self):
        data, out = self.run_new_run(env_extra="LP_PHASE=13\n")
        self.assertFalse(os.path.exists(os.path.join(data, "paper")))
        self.assertNotIn("reused", out)


if __name__ == "__main__":
    unittest.main()
