"""H13 step 0 (research/PREREG_H13.md): the paper queue model, the H13 selection (categories, persistence, flow
charge, quote size floor), failed live trades taken back, repeated errors counted once."""
import asyncio
import datetime
import json
import os
import tempfile
import time
import types
import unittest

from polybot import lp

ISO = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
NOW = 1_800_000_000.0


class Clock:
    def __init__(self, t=NOW):
        self.t = t

    def __call__(self):
        return self.t


def events(j):
    j.f.flush()
    with open(j.f.name) as f:
        return [json.loads(x) for x in f]


class PaperQueueTest(unittest.TestCase):
    """A paper order stands behind the displayed size at its price and better; the queue in front shrinks with the
    trades on its side and with the book; a trade fills only what is left of it after the queue."""

    def make(self, tape, bids, asks, clock):
        ex = lp.PaperExec(trades_fn=lambda c: [r for r in tape if r[0] <= clock()], queue=1, clock=clock)
        ex.since = 0
        ex.observe("C1", bids, asks, clock())
        return ex

    def test_back_of_queue(self):
        clock = Clock()
        tape = [(NOW + 1, 0, "S", 0.48, 20.0, "k1"),        # eats 20 of the 30 in front
                (NOW + 2, 0, "S", 0.48, 15.0, "k2"),        # 10 left in front: 5 for us
                (NOW + 3, 0, "S", 0.47, 30.0, "k3")]        # through our price: the other 15
        ex = self.make(tape, [(0.48, 30.0), (0.47, 50.0)], [(0.52, 30.0)], clock)
        m = {"cond": "C1"}

        async def go():
            oid = await ex.place(m, "bid", 0.48, 20.0)
            self.assertEqual(ex.orders[oid]["ahead"], 30.0)
            clock.t = NOW + 10
            return oid, await ex.fills([m])
        oid, f = asyncio.run(go())
        self.assertEqual([(x["size"], x["ahead"], x["done"]) for x in f], [(5.0, 10.0, False), (15.0, 0.0, True)])
        self.assertNotIn(oid, ex.orders)

    def test_first_in_queue_without_the_model(self):
        clock = Clock()
        tape = [(NOW + 1, 0, "S", 0.48, 20.0, "k1")]
        ex = lp.PaperExec(trades_fn=lambda c: tape, clock=clock)
        ex.since = 0
        ex.observe("C1", [(0.48, 30.0)], [(0.52, 30.0)], NOW)   # ignored: queue=0

        async def go():
            await ex.place({"cond": "C1"}, "bid", 0.48, 20.0)
            clock.t = NOW + 10
            return await ex.fills([{"cond": "C1"}])
        f = asyncio.run(go())
        self.assertEqual([(x["size"], "ahead" in x) for x in f], [(20.0, False)])

    def test_book_lowers_the_queue_in_time_order(self):
        clock = Clock()
        tape = [(NOW + 5, 0, "S", 0.48, 20.0, "k1"),        # 30 in front: no fill, 10 left in front
                (NOW + 25, 0, "S", 0.48, 15.0, "k2")]       # the book at +20 showed 4: 6 cancelled ahead of us
        ex = self.make(tape, [(0.48, 30.0)], [(0.52, 30.0)], clock)
        m = {"cond": "C1"}

        async def go():
            await ex.place(m, "bid", 0.48, 20.0)
            ex.observe("C1", [(0.48, 4.0)], [(0.52, 30.0)], NOW + 20)    # cancellations ahead of us
            ex.observe("C1", [(0.48, 40.0)], [(0.52, 30.0)], NOW + 21)   # orders joining behind us: no change
            ex.observe("C1", [(0.48, 0.0)], [(0.52, 30.0)], NOW + 40)    # after the trades: not applied to them
            clock.t = NOW + 30
            return await ex.fills([m])
        f = asyncio.run(go())
        self.assertEqual([(x["size"], x["ahead"]) for x in f], [(11.0, 4.0)])

    def test_trades_at_better_prices_eat_the_queue(self):
        clock = Clock()
        tape = [(NOW + 1, 0, "S", 0.49, 10.0, "k1"),        # at a better bid than ours: does not reach us
                (NOW + 2, 1, "B", 0.52, 25.0, "k2")]        # buys NO at 0.52 = sells YES at 0.48: 20 in front
        ex = self.make(tape, [(0.49, 10.0), (0.48, 20.0)], [(0.52, 30.0)], clock)
        m = {"cond": "C1"}

        async def go():
            await ex.place(m, "bid", 0.48, 20.0)
            clock.t = NOW + 10
            return await ex.fills([m])
        f = asyncio.run(go())
        self.assertEqual([(x["size"], x["ahead"]) for x in f], [(5.0, 20.0)])

    def test_the_loop_feeds_the_book(self):
        tmp = tempfile.mkdtemp()
        cfg = lp.phase13_config(lp_dir=tmp)
        ex = lp.PaperExec(trades_fn=lambda c: [], queue=cfg.paper_queue)
        j = lp.Journal(os.path.join(tmp, "paper.jsonl"))
        m = {"cond": "C1", "yes": "Y1", "no": "N1", "N": 20.0, "v": 4.5, "min": 10.0, "rate": 10.0, "tick": 0.01,
             "q": "Will gadget A ship by 2027?"}
        bk = {"Y1": ([(0.48, 70.0), (0.47, 100.0)], [(0.52, 40.0), (0.53, 100.0)], 0.01)}
        t = lp.LPTest(cfg, ex, j, [m], books_fn=lambda toks: bk, log=lambda *a: None, clock=lambda: NOW)
        asyncio.run(t.step(NOW, {"C1": {"rate": 10.0, "v": 4.5, "min": 10.0}}))
        ahead = sorted((o["side"], o["ahead"]) for o in ex.orders.values())
        self.assertEqual(ahead, [("ask", 40.0), ("bid", 70.0)])
        j.close()


class BackFlowTest(unittest.TestCase):
    def test_back_flow(self):
        entries = [{"ts": NOW, "q": {"C": [10.0, 4.5, 10.0, 0.01, 0.50]}, "touch": {"C": [30.0, 50.0]}},
                   {"ts": NOW + 1800, "q": {"C": [10.0, 4.5, 10.0, 0.01, 0.50]}}]       # an old entry: no touch
        tr = [(NOW + 60, 0, "S", 0.49, 40.0, "a"),          # hits the bids (30 in front): 10 at the back
              (NOW + 120, 0, "B", 0.51, 40.0, "b"),         # hits the asks (50 in front): nothing
              (NOW + 180, 1, "B", 0.52, 100.0, "c"),        # buys NO = sells YES at 0.48: min(100 - 30, 20) = 20
              (NOW + 240, 0, "S", 0.40, 100.0, "d"),        # outside the 4.5 c zone: not counted
              (NOW + 1900, 0, "S", 0.49, 5.0, "e")]         # touch unknown (D = 0): 5
        per_day, k, days = lp.back_flow(tr, entries, "C", 20.0, NOW, NOW + 3600)
        self.assertEqual(k, 4)
        self.assertAlmostEqual(days, 1 / 24)
        self.assertAlmostEqual(per_day, 35.0 * 24)


class CategoryTest(unittest.TestCase):
    def test_categories(self):
        self.assertEqual(lp.market_category("Highest temperature in Seoul on December 4?"), "weather")
        self.assertEqual(lp.market_category("Lakers vs. Celtics"), "sports")
        self.assertEqual(lp.market_category("Will Bitcoin reach $150k in December?"), "crypto")
        self.assertEqual(lp.market_category("Next Prime Minister of Serbia?"), "politics")
        self.assertEqual(lp.market_category("AI bubble burst by...?"), "other")


class H13SelectionTest(unittest.TestCase):
    """SnapStore.rank with the H13 settings: weather / sports / crypto left out, persistent markets only, the flow at
    the back of the touch charged against the M1, quotes of at least 20."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.metas = {"A": ("Will gadget A ship by 2027?", "Gadget A"),
                      "D": ("Will gadget D ship by 2027?", "Gadget D"),
                      "W": ("Highest temperature in Seoul on December 9?", "Seoul weather"),
                      "P": ("Will gadget P ship by 2027?", "Gadget P")}
        self.rw = {c: {"rate": 10.0, "v": 4.5, "min": 10.0} for c in self.metas}
        deep = ([(0.48, 100.0), (0.47, 100.0)], [(0.52, 100.0), (0.53, 100.0)], 0.01)
        thin = ([(0.48, 20.0), (0.47, 20.0)], [(0.52, 20.0), (0.53, 20.0)], 0.01)
        self.books = {"YA": deep, "YD": thin, "YW": thin, "YP": thin}

    def gamma(self, conds):
        return {c: {"conditionId": c, "question": self.metas[c][0], "events": [{"id": f"E{c}", "title": self.metas[c][1]}],
                    "clobTokenIds": json.dumps([f"Y{c}", f"N{c}"]), "feesEnabled": False,
                    "createdAt": ISO(NOW - 30 * 86400), "endDate": ISO(NOW + 60 * 86400), "active": True,
                    "closed": False, "acceptingOrders": True}
                for c in conds if c in self.metas}

    def trades(self, c):
        now = NOW + 4 * 1800
        if c == "D":                                        # big sells through the touch, one a minute
            return [(now - 7200 + 30 + 60 * i, 0, "S", 0.48, 200.0, f"d{i}") for i in range(120)]
        return [(now - 7200 + 30 + 60 * i, 0, "S", 0.48, 5.0, f"{c}{i}") for i in range(120)]

    def test_rank(self):
        clock = Clock()
        cfg = lp.phase13_config(lp_dir=self.tmp, lookback_h=2.0)
        st = lp.SnapStore(cfg, log=lambda *a: None, clock=clock, rewards_fn=lambda: self.rw,
                          books_fn=lambda toks: {t: self.books[t] for t in toks if t in self.books}, gamma_fn=self.gamma,
                          trades_fn=self.trades)
        for i in range(5):
            if i >= 2:                                      # P: quotable in 2 of 5 snapshots only
                self.books.pop("YP", None)
            st.take(NOW + i * 1800)
        self.assertIn("touch", st.entries[-1])
        target, summary = st.rank(NOW + 4 * 1800)
        self.assertEqual([m["cond"] for m in target], ["A"])
        self.assertEqual(target[0]["N"], 20.0)              # min size 10, quotes of 20 at least
        self.assertGreater(st.flow["D"]["back_per_day"], 1000)   # D pays more M1 per dollar, but its flow costs more
        self.assertEqual(st.flow["A"]["back_per_day"], 0.0)
        self.assertNotIn("W", st.flow)                      # weather never considered
        self.assertNotIn("P", st.flow)                      # not persistent: left out before the tape is read
        self.assertIn("A", summary["flow"])


class FakeClient:
    """polymarket-client stand-in: list_account_trades returns self.trades (ClobTrade-like objects)."""

    def __init__(self):
        self.trades = []
        self.cancelled = []

    def list_account_trades(self, after):
        trades = list(self.trades)

        class P:
            async def iter_items(self):
                for t in trades:
                    yield t
        return P()

    async def cancel_order(self, order_id):
        self.cancelled.append(order_id)


def trade(tid, status, oid, amount, ts=NOW):
    return types.SimpleNamespace(id=tid, status=status, matched_at=datetime.datetime.fromtimestamp(ts, datetime.timezone.utc),
                                 maker_orders=[types.SimpleNamespace(order_id=oid, matched_amount=str(amount))])


class LiveFailedTradeTest(unittest.TestCase):
    """2 Dec live: the bot counted 20 contracts more than the wallet held in two markets (one order's size)."""

    def ex(self):
        ex = lp.LiveExec(FakeClient(), log=lambda *a: None)
        ex.ours["O1"] = ["C1", "bid", 0.48, 20.0, 0.0, False]
        return ex

    def test_failed_trade_is_reversed_and_the_rematch_counted(self):
        ex = self.ex()
        ex.c.trades = [trade("T1", "MATCHED", "O1", 20)]
        f1 = asyncio.run(ex.fills([]))
        self.assertEqual([(x["size"], x["done"], x.get("reversal")) for x in f1], [(20.0, True, None)])
        ex.c.trades = [trade("T1", "TRADE_STATUS_FAILED", "O1", 20), trade("T2", "MATCHED", "O1", 20)]
        f2 = asyncio.run(ex.fills([]))
        self.assertEqual([(x["size"], x.get("reversal")) for x in f2], [(20.0, True), (20.0, None)])
        f3 = asyncio.run(ex.fills([]))                      # nothing twice
        self.assertEqual(f3, [])
        self.assertEqual(ex.ours["O1"][4], 20.0)

    def test_an_order_is_never_counted_above_its_size(self):
        ex = self.ex()
        ex.c.trades = [trade("T1", "MATCHED", "O1", 20), trade("T9", "MATCHED", "O1", 20)]
        f = asyncio.run(ex.fills([]))
        self.assertEqual([x["size"] for x in f], [20.0])

    def test_a_trade_failed_before_it_was_seen_is_never_counted(self):
        ex = self.ex()
        ex.c.trades = [trade("T1", "FAILED", "O1", 20)]
        self.assertEqual(asyncio.run(ex.fills([])), [])

    def test_the_loop_takes_the_fill_back(self):
        tmp = tempfile.mkdtemp()
        cfg = lp.phase13_config(lp_dir=tmp)
        j = lp.Journal(os.path.join(tmp, "live.jsonl"))
        m = {"cond": "C1", "yes": "Y1", "no": "N1", "N": 20.0, "v": 4.5, "min": 10.0, "rate": 10.0, "tick": 0.01,
             "q": "Will gadget A ship by 2027?"}

        class Ex(lp.PaperExec):
            def __init__(self):
                super().__init__(trades_fn=lambda c: [])
                self.out, self.cancels = [], []

            async def fills(self, markets):
                out, self.out = self.out, []
                return out

            async def cancel(self, m, oid):
                self.cancels.append(oid)
                return "one"
        ex = Ex()
        t = lp.LPTest(cfg, ex, j, [m], books_fn=lambda toks: {}, log=lambda *a: None, clock=lambda: NOW)
        f = {"order": "O1", "mkt": "C1", "side": "bid", "price": 0.48, "size": 20.0, "ts": NOW, "done": True}
        t.apply_fill(f)
        self.assertEqual(t.st["C1"].yes, 20.0)
        ex.out = [dict(f, reversal=True, done=False)]
        asyncio.run(t.step(NOW + 5, {"C1": {"rate": 10.0, "v": 4.5, "min": 10.0}}))
        s = t.st["C1"]
        self.assertEqual((s.yes, s.no, round(s.cash, 9)), (0.0, 0.0, 0.0))
        self.assertEqual(ex.cancels, ["O1"])
        self.assertFalse([p for p in t.pending if p[2] == "C1"])
        ev = events(j)
        self.assertEqual([e["size"] for e in ev if e["event"] == "unfill"], [20.0])
        t2 = lp.LPTest(cfg, ex, j, [m], books_fn=lambda toks: {}, log=lambda *a: None, clock=lambda: NOW)
        t2.restore(ev)                                      # a restart replays the fill and its reversal
        self.assertEqual((t2.st["C1"].yes, round(t2.st["C1"].cash, 9)), (0.0, 0.0))
        j.close()


class RepeatedErrorTest(unittest.TestCase):
    def test_same_error_counted_once_per_half_hour(self):
        tmp = tempfile.mkdtemp()
        clock = Clock()
        j = lp.Journal(os.path.join(tmp, "x.jsonl"))
        t = lp.LPTest(lp.phase13_config(lp_dir=tmp), lp.PaperExec(trades_fn=lambda c: []), j, [], books_fn=lambda toks: {},
                      log=lambda *a: None, clock=clock)
        for _ in range(60):                                 # every minute for an hour
            t._error("taker close failed", key=("flatten", "C1"))
            clock.t += 60
        t._error("another market", key=("flatten", "C2"))
        self.assertEqual((t.errors, t.errors_repeated), (3, 58))
        self.assertEqual(sum(1 for e in events(j) if e["event"] == "error"), 3)
        j.close()


if __name__ == "__main__":
    unittest.main()


def _h13_events(t0, hours=72.0, m1=18.0, cap=150.0, mtm=-4.5, mk30=-0.01, fills=40, errors=()):
    """A synthetic arm A journal: windows of 30 minutes over `hours`, three markets with equal M1, a mark-to-market
    change of `mtm`, `fills` fills with a 1800 s markout of `mk30`."""
    ev = [{"event": "start", "ts": t0},
          {"event": "rebalance", "ts": t0, "target": ["C1", "C2", "C3"], "summary": {"m1_pred": m1},
           "markets": {c: {"N": 20.0} for c in ("C1", "C2", "C3")}},
          {"event": "pnl", "ts": t0 + 1, "pnl": 0.0, "positions": {"C1": [20.0, 0.0]}}]
    n = int(hours * 2)
    for i in range(n):
        s = t0 + i * 1800
        ev.append({"event": "window", "ts": s + 1800, "start": s, "end": s + 1800, "m1_usd_day": m1, "cap_target": cap,
                   "markets": {c: {"m1_usd_day": m1 / 3, "fills": 0, "contracts": 0.0, "samples": 10, "rebate": 0.0,
                                   "markout60": []} for c in ("C1", "C2", "C3")}})
    for i in range(fills):
        ev.append({"event": "markout", "ts": t0 + 3600 + i * 60, "mkt": "C1", "horizon": 1800, "side": "bid",
                   "price": 0.5, "size": 20.0, "mid": 0.5, "markout": mk30})
    for msg in errors:
        ev.append({"event": "error", "ts": t0 + 7200, "error": msg})
    ev.append({"event": "pnl", "ts": t0 + n * 1800 - 1, "pnl": mtm, "positions": {"C1": [30.0, 0.0]}})
    return ev


def _control_events(t0, mk600=-0.02, fills=40):
    return [{"event": "start", "ts": t0}] + [
        {"event": "markout", "ts": t0 + 600 + i * 60, "mkt": "W1", "horizon": 600, "side": "bid", "price": 0.3,
         "size": 10.0, "mid": 0.3, "markout": mk600} for i in range(fills)]


class H13ReportTest(unittest.TestCase):
    """research/PREREG_H13.md: criteria 1-5 over arm A's 72 h of quoting and arm B's 600 s markout."""

    def test_pass(self):
        r = lp.h13_report(_h13_events(NOW), _control_events(NOW))
        self.assertEqual(r["verdict"], "PASS", r["checks"])
        self.assertAlmostEqual(r["m1_per100"], 12.0, places=6)
        self.assertAlmostEqual(r["trade_per100"], -1.0, places=2)
        self.assertAlmostEqual(r["net_per100"], 11.0, places=2)
        self.assertAlmostEqual(r["b_markout600_c"], -2.0)
        self.assertEqual((r["fills_b"], r["fills_a"]), (40, 40))
        self.assertAlmostEqual(r["max_pos_n"], 1.5)

    def test_void_when_the_control_does_not_show_adverse_selection(self):
        r = lp.h13_report(_h13_events(NOW), _control_events(NOW, mk600=-0.005))
        self.assertTrue(r["verdict"].startswith("VOID"), r["verdict"])
        r = lp.h13_report(_h13_events(NOW), _control_events(NOW, fills=29))       # too few fills: void too
        self.assertTrue(r["verdict"].startswith("VOID"), r["verdict"])
        r = lp.h13_report(_h13_events(NOW), [])
        self.assertTrue(r["verdict"].startswith("VOID"), r["verdict"])

    def test_fail(self):
        r = lp.h13_report(_h13_events(NOW, m1=12.0), _control_events(NOW))         # $8 of M1, net $7
        self.assertTrue(r["verdict"].startswith("FAIL"), r["verdict"])
        self.assertIn("M1 >= $10", r["verdict"])
        self.assertIn("net >= $8", r["verdict"])
        r = lp.h13_report(_h13_events(NOW, mtm=-27.0), _control_events(NOW))       # trading -$6 per $100 a day
        self.assertIn("trading >= $-5", r["verdict"])
        r = lp.h13_report(_h13_events(NOW, mk30=-0.03), _control_events(NOW))      # m30 -3 c over 40 fills
        self.assertIn("m30", r["verdict"])
        r = lp.h13_report(_h13_events(NOW, mk30=-0.03, fills=20), _control_events(NOW))   # under 30 fills: not judged
        self.assertEqual(r["verdict"], "PASS")

    def test_errors_of_the_public_api_are_counted_apart(self):
        r = lp.h13_report(_h13_events(NOW, errors=["snapshot: URLError(TimeoutError('timed out'))"]), _control_events(NOW))
        self.assertEqual((r["errors_bot"], r["errors_net"], r["verdict"]), (0, 1, "PASS"))
        r = lp.h13_report(_h13_events(NOW, errors=["place rejected (bid 20.00 at 0.503): not enough balance"]),
                          _control_events(NOW))
        self.assertEqual((r["errors_bot"], r["errors_net"]), (1, 0))
        self.assertIn("bot errors 0", r["verdict"])

    def test_a_stop_fails_at_once(self):
        ev = _h13_events(NOW, hours=10.0) + [{"event": "stop", "ts": NOW + 36000, "reason": "mark-to-market loss", "pnl": -45.0}]
        r = lp.h13_report(ev, _control_events(NOW))
        self.assertTrue(r["verdict"].startswith("FAIL: A stopped (mark-to-market loss)"), r["verdict"])

    def test_running(self):
        r = lp.h13_report(_h13_events(NOW, hours=24.0), _control_events(NOW))
        self.assertTrue(r["verdict"].startswith("running"), r["verdict"])
        r = lp.h13_report([], [])
        self.assertTrue(r["verdict"].startswith("running"), r["verdict"])


class _Env:
    def __init__(self, **kw):
        self.kw, self.old = kw, {}

    def __enter__(self):
        for k, v in self.kw.items():
            self.old[k] = os.environ.get(k)
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def __exit__(self, *a):
        for k, v in self.old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


class ControlArmServiceTest(unittest.TestCase):
    """Arm B runs beside arm A in paper: POLYBOT_DATA/paper-control, the phase 8 rules, the queue fill model, its own
    journal and status; never in live; status.md shows the H13 criteria and arm B."""

    def setup(self):
        from polybot import service
        tmp = tempfile.mkdtemp()
        end = ISO(time.time() + 5 * 86400)
        rew = {"CB": {"rate": 10.0, "v": 4.5, "min": 20.0}, "CX": {"rate": 10.0, "v": 4.5, "min": 20.0}}
        gm = {"CB": {"conditionId": "CB", "question": "Will the highest temperature in Paris be 15°C on December 8?",
                     "events": [{"id": "EB", "title": "Highest temperature in Paris on December 8?"}],
                     "clobTokenIds": json.dumps(["YB", "NB"]), "createdAt": "2026-01-01T00:00:00Z",
                     "endDate": end, "active": True, "closed": False, "acceptingOrders": True},
              "CX": {"conditionId": "CX", "question": "Will the Fed cut rates in December?",
                     "events": [{"id": "EX", "title": "Fed decision in December?"}],
                     "clobTokenIds": json.dumps(["YX", "NX"]), "createdAt": "2026-01-01T00:00:00Z",
                     "endDate": end, "active": True, "closed": False, "acceptingOrders": True}}
        busy = {t: ([(0.48, 100.0), (0.47, 100.0)], [(0.52, 100.0), (0.53, 100.0)], 0.01) for t in ("YB", "YX")}
        base = {"POLYBOT_MARKETS": "", "LP_PHASE": None, "LP_SNAPSHOT_GAP_S": "0.2", "LP_LOOKBACK_H": str(0.4 / 3600),
                "LP_TEST_DAYS": str(60 / 86400), "LP_POLL_S": "0.01", "LP_SAMPLE_S": "0.05"}
        kw = dict(data=tmp, mode="paper", books_fn=lambda toks: {t: busy[t] for t in toks if t in busy},
                  rewards_fn=lambda: rew, trades_fn=lambda c: [], geoblock_fn=lambda: {"blocked": False, "country": "FI"},
                  gamma_fn=lambda conds: gm)
        return service, tmp, base, kw

    def run_for(self, svc, seconds):
        async def go():
            stop = asyncio.Event()
            asyncio.get_running_loop().call_later(seconds, stop.set)
            await svc.run(stop)
        asyncio.run(go())

    def test_both_arms_run(self):
        service, tmp, base, kw = self.setup()
        with _Env(**base):
            svc = service.Service(**kw)
            arm = svc.control_arm()
            self.assertEqual(arm.run_dir, os.path.join(tmp, "paper-control"))
            c = arm.config()
            self.assertEqual((c.phase, c.paper_queue, c.control_phase, c.weather_only), (8, 2, 0, 1))   # phase 14
            self.run_for(svc, 2.5)
        a = lp.load_events(os.path.join(tmp, "paper"), "paper")
        b = lp.load_events(os.path.join(tmp, "paper-control"), "paper")
        sa = next(x for x in a if x["event"] == "start")["config"]
        sb = next(x for x in b if x["event"] == "start")["config"]
        self.assertEqual((sa["phase"], sa["paper_queue"], sa["control_phase"]), (14, 2, 8))
        self.assertEqual((sb["phase"], sb["paper_queue"], sb["control_phase"]), (8, 2, 0))
        with open(os.path.join(tmp, "paper", "run.json")) as f:
            self.assertEqual(json.load(f)["phase"], 14)
        with open(os.path.join(tmp, "paper-control", "run.json")) as f:
            self.assertEqual(json.load(f)["phase"], 8)
        with open(os.path.join(tmp, "paper-control", "service_status.json")) as f:
            self.assertEqual(json.load(f)["run_name"], "paper-control")
        with open(os.path.join(tmp, "service_status.json")) as f:
            self.assertNotIn("run_name", json.load(f))
        reb = [x for x in a if x["event"] == "rebalance"]
        self.assertTrue(reb)
        self.assertNotIn("CB", reb[-1]["target"])                       # weather is arm B's, never arm A's
        with _Env(**base):
            st = service.render_status(tmp)
        self.assertIn("H13 v2: критерии", st)
        self.assertIn("Ветка B (контроль", st)
        self.assertIn("Ход прогона (фаза 14)", st)
        self.assertNotIn("правила фазы 14", st)                         # the phase 6 weather check is not for H13

    def test_no_control_arm_in_live_or_phase8(self):
        service, tmp, base, kw = self.setup()
        with _Env(**base):
            self.assertIsNone(service.Service(**dict(kw, mode="live")).control_arm())
        with _Env(**dict(base, LP_PHASE="8")):
            self.assertIsNone(service.Service(**kw).control_arm())
            self.assertIsNone(service.Service(**kw).control_arm())

    def test_a_failing_control_arm_does_not_stop_arm_a(self):
        service, tmp, base, kw = self.setup()
        with _Env(**base):
            svc = service.Service(**kw)
            orig = service.Service.control_arm

            def broken(self):
                arm = orig(self)

                async def boom(stop):
                    raise RuntimeError("control arm broke")
                arm._main = boom
                return arm
            service.Service.control_arm = broken
            try:
                self.run_for(svc, 1.5)
            finally:
                service.Service.control_arm = orig
        a = lp.load_events(os.path.join(tmp, "paper"), "paper")
        self.assertIn("start", [x["event"] for x in a])
        with open(os.path.join(tmp, "paper-control", "service_status.json")) as f:
            self.assertIn("control arm broke", json.load(f)["detail"])
