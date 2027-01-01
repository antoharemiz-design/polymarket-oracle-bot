"""Long-running bot service for a server (systemd unit `polybot`):  python -m polybot service

Runs the liquidity-rewards test of polybot/lp.py, paper mode by default. All state lives in POLYBOT_DATA:
  <mode>/run.json          start and length of the current run; a restart resumes it for the time left
  <mode>/markets.json      the markets of the run
  <mode>/<mode>.jsonl      journal (polybot/lp.py)
  <mode>/status.json       per-minute loop status (polybot/lp.py)
  paper-control/           H13 paper test, arm B (research/PREREG_H13.md): the phase 8 weather rules with the same
                           queue fill model, run beside arm A in the same process; the same files as <mode>/ plus its
                           own service_status.json
  service_status.json      heartbeat of this service, read by the health check and by status.md
  control.json             {"mode": "run" | "stop"}, written by polybot-report from polybot-reports/control.md
  health_state.json        written by the health check
  logs/service.log         rotating log

Environment (/etc/polybot/env, see .env.example):
  POLYBOT_MODE             paper (default) | live
  POLYBOT_DATA             /var/lib/polybot
  POLYBOT_MARKETS          optional fixed markets file (phase 1: deploy/phase1_markets.json)
  POLYBOT_BRANCH           branch the server deploys; live runs only from main
  POLYBOT_ALLOW_LIVE       must be "yes" for live (set by `polybot mode live`)
  POLYMARKET_PRIVATE_KEY, FUNDER_ADDRESS, POLYMARKET_RELAYER_KEY, POLYMARKET_RELAYER_ADDRESS   live only
  LP_*                     test parameters (polybot/lp.py, LPConfig)

Live is refused (the service idles and says why in status.md) unless every condition holds:
POLYBOT_ALLOW_LIVE=yes, a private key, branch main, and Polymarket's geoblock check says not blocked.
While live, the geoblock check repeats every 10 minutes; if it turns blocked, quotes are pulled.
"""
import asyncio
import fcntl
import json
import logging
import logging.handlers
import os
import signal
import threading
import time
import urllib.request

from . import lp

GEOBLOCK = "https://polymarket.com/api/geoblock"
CONTROL_RUN = "paper-control"      # run directory of the control arm (H13, research/PREREG_H13.md)


def env(name, default=""):
    return (os.environ.get(name) or default).strip()


def geoblock(timeout=15):
    """Polymarket's own check for the server's IP: {"blocked": bool, "country": ..., ...} or None."""
    try:
        req = urllib.request.Request(GEOBLOCK, headers={"User-Agent": "polybot-service/1.0"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except Exception:
        return None


def release():
    """Commit of the running release: /opt/polybot/releases/<sha>/polybot/service.py -> <sha>."""
    return os.path.basename(os.path.dirname(os.path.dirname(os.path.realpath(__file__))))


def _read_json(path, default=None):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _write_json(path, obj):
    # a temporary name per thread and process: the status is written from the service and the selection threads,
    # and a shared name let one os.replace() move the other's half-written file (WARNING of 21 Nov)
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f)
    os.replace(tmp, path)


class _Prefixed(logging.LoggerAdapter):
    def process(self, msg, kwargs):
        return f"[{self.extra['prefix']}] {msg}", kwargs


class Service:
    def __init__(self, data=None, mode=None, clock=time.time, books_fn=None, rewards_fn=None, trades_fn=None,
                 geoblock_fn=geoblock, gamma_fn=None, run_name=None, phase=None, overrides=None, log=None):
        """run_name, phase, overrides, log: the control arm (control_arm()) runs in POLYBOT_DATA/<run_name> with
        the given phase's settings and overrides, and logs through the main service's log with a prefix."""
        self.data = data or env("POLYBOT_DATA", "/var/lib/polybot")
        self.mode = (mode or env("POLYBOT_MODE", "paper")).lower()
        self.clock = clock
        self.run_name = run_name or self.mode
        self.is_control = self.run_name != self.mode
        self.force_phase, self.overrides = phase, dict(overrides or {})
        self.run_dir = os.path.join(self.data, self.run_name)
        os.makedirs(self.run_dir, exist_ok=True)
        os.makedirs(os.path.join(self.data, "logs"), exist_ok=True)
        self.books_fn, self.rewards_fn, self.trades_fn, self.gamma_fn = books_fn, rewards_fn, trades_fn, gamma_fn
        self.geoblock_fn = geoblock_fn
        self.log = log or self._logger()
        self.test = None
        self.phase, self.detail = "starting", ""
        self._sel_stop = threading.Event()
        self.geo = {"t": 0.0, "blocked": None, "country": None}

    def _logger(self):
        lg = logging.getLogger(f"polybot.service.{id(self)}")
        lg.setLevel(logging.INFO)
        lg.propagate = False
        fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%dT%H:%M:%SZ")
        fmt.converter = time.gmtime
        fh = logging.handlers.RotatingFileHandler(os.path.join(self.data, "logs", "service.log"),
                                                  maxBytes=5_000_000, backupCount=5)
        fh.setFormatter(fmt)
        lg.addHandler(fh)
        sh = logging.StreamHandler()
        sh.setFormatter(fmt)
        lg.addHandler(sh)
        return lg

    # ---- state files

    def run_path(self):
        return os.path.join(self.run_dir, "run.json")

    def load_run(self):
        return _read_json(self.run_path())

    def save_run(self, run):
        _write_json(self.run_path(), run)

    def config(self, phase=None):
        """LPConfig of this service: LP_* environment, the phase given (else the forced phase of a control arm, else
        LP_PHASE or 20), then the overrides of a control arm."""
        cfg = lp.from_env(phase=phase or self.force_phase)
        for k, v in self.overrides.items():
            setattr(cfg, k, v)
        cfg.lp_dir = self.run_dir
        return cfg

    def run_config(self):
        """config() of the current run: a resumed run keeps the phase (and defaults) it started with."""
        cfg, run = self.config(), self.load_run()
        if run and int(run.get("phase", 1)) != cfg.phase:
            cfg = self.config(phase=int(run.get("phase", 1)))
        return cfg

    def status_path(self):
        return os.path.join(self.run_dir if self.is_control else self.data, "service_status.json")

    def control(self):
        c = _read_json(os.path.join(self.data, "control.json"), {}) or {}
        return "stop" if str(c.get("mode", "run")).lower() == "stop" else "run"

    def write_status(self):
        st = {"ts": self.clock(), "mode": self.mode, "phase": self.phase, "detail": self.detail,
              "release": release(), "branch": env("POLYBOT_BRANCH", "main"), "pid": os.getpid()}
        run = self.load_run()
        if run:
            st.update(run_started=run["started"], run_ends=run["started"] + run["test_days"] * 86400,
                      run_completed=run.get("completed"))
        if self.test is not None:
            st.update(pnl=self.test.pnl(), paused=self.test.paused, stopped=self.test.stopped, errors=self.test.errors,
                      errors_repeated=getattr(self.test, "errors_repeated", 0),
                      orders=sum(1 for s in self.test.st.values() for o in s.orders.values() if o))
        if self.mode == "live":
            st.update(geoblocked=self.geo["blocked"], country=self.geo["country"])
        if self.is_control:
            st.update(run_name=self.run_name)
        try:
            _write_json(self.status_path(), st)
        except OSError as e:
            self.log.warning(f"status write failed: {e!r}")

    # ---- live safety

    async def live_wallet_short(self, cfg):
        """A new live run starts only with the planned capital in the wallet: the reason to refuse, or None."""
        try:
            ex = await lp.LiveExec.create(env("POLYMARKET_PRIVATE_KEY"), env("FUNDER_ADDRESS"),
                                          env("POLYMARKET_RELAYER_KEY"), env("POLYMARKET_RELAYER_ADDRESS"), log=self.log.info,
                                          rotate_reqs=cfg.http_rotate_reqs, rotate_s=cfg.http_rotate_s)
        except Exception as e:
            return f"live client failed to start: {e!r:.200}"
        try:
            cash = await ex.collateral()
        except Exception as e:
            return f"wallet balance read failed: {e!r:.200}"
        finally:
            await ex.c.close()
        self.log.info(f"live: wallet USDC ${cash:.2f}, planned capital ${cfg.capital_usd:.0f}")
        if cash < 0.9 * cfg.capital_usd:
            return (f"wallet holds ${cash:.2f} USDC, below 90% of the planned capital ${cfg.capital_usd:.0f}; "
                    f"fund it (or set LP_CAPITAL_USD) and start again")
        return None

    def live_blockers(self):
        reasons = []
        if env("POLYBOT_ALLOW_LIVE") != "yes":
            reasons.append("POLYBOT_ALLOW_LIVE is not 'yes' (run: sudo polybot mode live)")
        if not env("POLYMARKET_PRIVATE_KEY"):
            reasons.append("no POLYMARKET_PRIVATE_KEY (run: sudo polybot keys)")
        if env("POLYBOT_BRANCH", "main") != "main":
            reasons.append(f"live runs only from the main branch, this server deploys {env('POLYBOT_BRANCH')}")
        g = self.geoblock_fn()
        if g is None:
            reasons.append("Polymarket geoblock check did not answer")
        elif g.get("blocked"):
            reasons.append(f"Polymarket blocks this server's IP (country {g.get('country')})")
        return reasons

    def control_for_test(self):
        if self.control() == "stop":
            self.detail = "paused by control.md"
            return "stop"
        if self.mode == "live":
            now = self.clock()
            if now - self.geo["t"] > 600:
                g = self.geoblock_fn()
                self.geo = {"t": now, "blocked": None if g is None else bool(g.get("blocked")),
                            "country": None if g is None else g.get("country")}
                if self.geo["blocked"]:
                    self.log.error(f"geoblock: this IP is now blocked ({self.geo['country']}); quotes pulled")
            if self.geo["blocked"]:
                self.detail = f"paused: geoblocked ({self.geo['country']})"
                return "stop"
        self.detail = ""
        return "run"

    # ---- main

    def select_markets(self, cfg):
        path = env("POLYBOT_MARKETS")
        if path and os.path.exists(path):
            with open(path) as f:
                ms = json.load(f)["markets"]
            self.log.info(f"markets from {path}: {len(ms)}")
            return ms

        return lp.select(cfg, log=self.log.info, sleep=lambda sec: self._sleep(sec))

    def _sleep(self, sec):
        """Sleep in a worker thread; wakes every few seconds so status stays fresh and a stop is seen at once."""
        end = time.time() + sec
        while time.time() < end:
            if self._sel_stop.is_set():
                raise lp.SelectionStopped()
            self.write_status()
            time.sleep(min(2.0, max(0.0, end - time.time())))
        if self._sel_stop.is_set():
            raise lp.SelectionStopped()

    def snap_store(self, cfg):
        return lp.SnapStore(cfg, log=self.log.info, clock=self.clock, rewards_fn=self.rewards_fn,
                            books_fn=self.books_fn, gamma_fn=self.gamma_fn,
                            **({"trades_fn": self.trades_fn} if self.trades_fn else {}))

    def warm_up(self, store):
        """Phase 2 warm-up (research/PREREG_PHASE2.md): a snapshot of every rewarded market's book every
        snapshot_gap_s until the store holds lookback_h of history; no quotes meanwhile. Runs in a thread; the
        snapshots are on disk, so a restart continues the warm-up. A stop raises lp.SelectionStopped."""
        cfg = store.cfg
        while True:
            now = self.clock()
            if store.warm(now):
                w = store.window(now)
                self.log.info(f"warm-up done: {len(w)} snapshots over {(w[-1]['ts'] - w[0]['ts']) / 3600:.1f} h")
                return
            if store.due(now):
                try:
                    sm = store.take(now)
                except lp.SelectionStopped:
                    raise
                except Exception as e:                  # the public API failed even after retries
                    self.log.warning(f"warm-up snapshot failed ({e!r:.200}); next try in 5 minutes")
                    self._sleep(min(300.0, cfg.snapshot_gap_s))
                    continue
                self.log.info(f"warm-up snapshot {len(store.window(now))}: {sm['n_quotable']} markets quotable, "
                              f"{sm['n_eligible']} eligible, {sm['n_rewarded']} rewarded")
                continue
            self._sleep(max(1.0, store.last_ts() + cfg.snapshot_gap_s - self.clock()))

    async def _status_loop(self):
        while True:
            self.write_status()
            await asyncio.sleep(30)

    async def _idle(self, stop, phase, detail=""):
        self.phase, self.detail = phase, detail
        self.log.info(f"{phase}: {detail}" if detail else phase)
        self.write_status()
        await stop.wait()

    def control_arm(self):
        """Arm B of a paired paper test (H13 phases 13-15 -> phase 8; H20 phase 20 -> phase 21 H20-D2): when the
        run's settings name a control_phase, a second Service in POLYBOT_DATA/paper-control quotes that phase's rules
        with the same queue fill model as arm A, in paper only. None otherwise."""
        if self.is_control or self.mode != "paper":
            return None
        cfg = self.run_config()
        if not cfg.control_phase:
            return None
        arm = Service(self.data, "paper", clock=self.clock, books_fn=self.books_fn, rewards_fn=self.rewards_fn,
                      trades_fn=self.trades_fn, geoblock_fn=self.geoblock_fn, gamma_fn=self.gamma_fn,
                      run_name=CONTROL_RUN, phase=int(cfg.control_phase),
                      overrides={"paper_queue": cfg.paper_queue or 1, "control_phase": 0},
                      log=_Prefixed(self.log, {"prefix": "B"}))
        if getattr(self, "fair_fn", None):
            arm.fair_fn = self.fair_fn
        return arm

    async def run_arm(self, stop, retry_s=60.0):
        """The control arm's loop: _main, restarted after an error (it must not stop arm A; an error of arm A
        restarts the whole service through systemd)."""
        status = asyncio.create_task(self._status_loop())
        try:
            while not stop.is_set():
                try:
                    await self._main(stop)
                    return
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    self.log.error(f"control arm failed: {e!r:.300}; restart in {retry_s:.0f} s")
                    self.phase, self.detail, self.test = "error", repr(e)[:200], None
                    self.write_status()
                    try:
                        await asyncio.wait_for(stop.wait(), retry_s)
                    except asyncio.TimeoutError:
                        pass
        finally:
            status.cancel()
            self.write_status()

    def _acquire_lock(self):
        """Prevent duplicate twin PIDs from writing to the same run_dir simultaneously (23 Dec incident)."""
        path = os.path.join(self.run_dir, ".service.lock")
        fd = open(path, "a+")
        try:
            fcntl.flock(fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            fd.seek(0)
            holder = fd.read().strip() or "unknown"
            fd.close()
            self.log.error(f"another polybot instance already holds {path} (pid={holder}); refusing to start")
            return None
        fd.seek(0)
        fd.truncate()
        fd.write(f"{os.getpid()}\n")
        fd.flush()
        return fd

    async def run(self, stop=None):
        lock_fd = self._acquire_lock()
        if lock_fd is None:
            return
        stop = stop or asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, stop.set)
            except (NotImplementedError, RuntimeError, ValueError):
                pass
        status = asyncio.create_task(self._status_loop())
        arm, tasks, arm_stop = None, [], asyncio.Event()
        try:
            arm = self.control_arm()
        except Exception as e:                          # the control arm must never keep arm A from running
            self.log.error(f"control arm not started: {e!r:.300}")
        if arm is not None:
            self.log.info(f"control arm: phase {arm.force_phase} in {arm.run_dir} with the queue fill model")

            async def relay():
                await stop.wait()
                arm_stop.set()
            tasks = [asyncio.create_task(arm.run_arm(arm_stop)), asyncio.create_task(relay())]
        try:
            await self._main(stop)
        finally:
            status.cancel()
            self.write_status()
            if tasks:                                   # stop the arm too (arm A failed, or a stop was asked)
                arm_stop.set()
                tasks[1].cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
            try:
                fcntl.flock(lock_fd.fileno(), fcntl.LOCK_UN)
            finally:
                lock_fd.close()

    async def _in_thread(self, fn, stop, *args):
        """Run fn in a worker thread until it returns or `stop` is set (then it is told to stop and None is returned;
        what it wrote to disk is kept)."""
        self._sel_stop.clear()
        job = asyncio.create_task(asyncio.to_thread(fn, *args))
        waiter = asyncio.create_task(stop.wait())
        done, _ = await asyncio.wait({job, waiter}, return_when=asyncio.FIRST_COMPLETED)
        if job not in done:
            self._sel_stop.set()
            await asyncio.gather(job, return_exceptions=True)
            return None, False
        waiter.cancel()
        return job.result(), True

    async def _main(self, stop):
        cfg = self.config()
        self.log.info(f"service start: mode {self.mode}, release {release()}, branch {env('POLYBOT_BRANCH', 'main')}"
                      + (f", control arm {self.run_name}" if self.is_control else ""))
        if self.mode not in ("paper", "live"):
            return await self._idle(stop, "error", f"unknown POLYBOT_MODE {self.mode!r}")
        if self.mode == "live":
            why = self.live_blockers()
            if why:
                return await self._idle(stop, "refused", "; ".join(why))
        run, now = self.load_run(), self.clock()
        if run and (run.get("completed") or now >= run["started"] + run["test_days"] * 86400):
            if not run.get("completed"):
                run["completed"] = run["started"] + run["test_days"] * 86400
                self.save_run(run)
            return await self._idle(stop, "complete", "run finished; start a new one with: sudo polybot new-run")
        if run and int(run.get("phase", 1)) != cfg.phase:     # a run keeps the phase (and defaults) it started with
            cfg = self.config(phase=int(run.get("phase", 1)))
        mpath = os.path.join(self.run_dir, "markets.json")
        resumed = bool(run)
        store = None
        if cfg.phase >= 2:
            store = self.snap_store(cfg)
            markets = []
            if not run:
                why = await self.live_wallet_short(cfg) if self.mode == "live" else None
                if why:                                 # checked before the warm-up and again before quoting starts
                    return await self._idle(stop, "refused", why)
                self.phase = "warming"
                self.write_status()
                _, finished = await self._in_thread(self.warm_up, stop, store)
                if not finished:
                    self.log.info("stop requested during the warm-up; the snapshots taken so far are kept")
                    return
                why = await self.live_wallet_short(cfg) if self.mode == "live" else None
                if why:
                    return await self._idle(stop, "refused", why)
                now = self.clock()                      # the run's clock starts when quoting starts, after the warm-up
                run = {"started": now, "test_days": cfg.test_days, "mode": self.mode, "phase": cfg.phase}
                self.save_run(run)
                self.log.info(f"new phase {cfg.phase} run for {cfg.test_days} days: rolling selection every "
                              f"{cfg.rebalance_h:g} h")
            else:
                self.log.info(f"resuming phase {cfg.phase} run started "
                              f"{time.strftime('%Y-%m-%d %H:%M', time.gmtime(run['started']))} UTC")
        elif not run:
            self.phase = "selecting"
            self.write_status()
            markets, finished = await self._in_thread(self.select_markets, stop, cfg)
            if not finished:
                self.log.info("stop requested during selection; the snapshots taken so far are kept")
                return
            if len(markets) < cfg.markets_min:
                return await self._idle(stop, "error", f"only {len(markets)} markets pass the filters, need {cfg.markets_min}")
            now = self.clock()                          # the run's clock starts when quoting starts, after selection
            _write_json(mpath, {"time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)), "markets": markets})
            run = {"started": now, "test_days": cfg.test_days, "mode": self.mode, "phase": 1}
            self.save_run(run)
            self.log.info(f"new run: {len(markets)} markets for {cfg.test_days} days")
        else:
            markets = _read_json(mpath, {}).get("markets") or []
            self.log.info(f"resuming run started {time.strftime('%Y-%m-%d %H:%M', time.gmtime(run['started']))} UTC")
        cfg.test_days = (run["started"] + run["test_days"] * 86400 - now) / 86400
        if self.mode == "paper":
            ex = lp.PaperExec(**({"trades_fn": self.trades_fn} if self.trades_fn else {}), every_s=cfg.fills_every_s,
                              lifetime=cfg.paper_lifetime, queue=cfg.paper_queue)
        else:
            ex = await lp.LiveExec.create(env("POLYMARKET_PRIVATE_KEY"), env("FUNDER_ADDRESS"),
                                          env("POLYMARKET_RELAYER_KEY"), env("POLYMARKET_RELAYER_ADDRESS"), log=self.log.info,
                                          rotate_reqs=cfg.http_rotate_reqs, rotate_s=cfg.http_rotate_s)
            ex.start_heartbeat()
        journal = lp.Journal(os.path.join(self.run_dir, f"{self.mode}.jsonl"))
        kw = {}
        if self.books_fn:
            kw["books_fn"] = self.books_fn
        if self.rewards_fn:
            kw["rewards_fn"] = self.rewards_fn
        prior = lp.load_events(self.run_dir, self.mode) if resumed else []
        if cfg.fv_on:                                   # H11: fair value of weather markets
            from . import wxfair
            kw["fair"] = self.fair_fn() if getattr(self, "fair_fn", None) else wxfair.WxFair(clock=self.clock)
        self.test = lp.LPTest(cfg, ex, journal, markets, log=self.log.info, clock=self.clock,
                              control_fn=self.control_for_test, store=store, **kw)
        if prior:
            self.log.info(f"positions restored from the journal: {self.test.restore(prior)} fills")
        self.phase = "running"
        self.write_status()
        task = asyncio.create_task(self.test.run())
        waiter = asyncio.create_task(stop.wait())
        try:
            done, _ = await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED)
            if task not in done:
                self.log.info("stop requested: cancelling quotes")
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                return
            waiter.cancel()
            task.result()
        finally:
            await ex.close()
            journal.close()
        if self.test.stopped:
            run["completed"] = self.clock(); run["reason"] = self.test.stopped
            self.save_run(run)
            return await self._idle(stop, "stopped", self.test.stopped)
        run["completed"] = self.clock(); run["reason"] = "time"
        self.save_run(run)
        await self._idle(stop, "complete", "run finished; start a new one with: sudo polybot new-run")


# --------------------------------------------------------------------------------------------------
# status.md

def _ago(sec):
    if sec is None:
        return "—"
    sec = max(0, int(sec))
    return f"{sec} с" if sec < 120 else f"{sec // 60} мин" if sec < 7200 else f"{sec / 3600:.1f} ч"


def _phase2_lines(events, now, phase=2, loop_st=None, hours=None):
    """status.md sections of a phase 2 run: the report so far (lp.phase2), the portfolio, exits, last errors."""
    r = lp.phase2(events, hours=hours if hours is not None else 48.0)
    fmt = lambda x, f="{:.2f}": "—" if x is None else f.format(x)
    reb = [e for e in events if e["event"] == "rebalance"]
    last = reb[-1] if reb else None
    wins = [e for e in events if e["event"] == "window"]
    lastw = wins[-1]["markets"] if wins else {}
    pos = {}
    for e in events:
        if e["event"] == "pnl":
            pos = e.get("positions") or pos
    out = [f"## Ход прогона (фаза {phase})", ""]
    crit = {5: 6, 6: 10, 7: 10, 8: 10, 13: 8, 14: 8, 15: 8, 16: 8, 17: 8, 18: 8, 20: 2, 21: 2, 22: 2, 23: 0}.get(phase, 20)   # net per $100 a day of the phase's preregistration
    if last:
        nxt = last["ts"] + lp.from_env(phase=max(2, phase)).rebalance_h * 3600
        sm = last.get("summary") or {}
        out.append(f"- переотбор: последний {time.strftime('%m-%d %H:%M UTC', time.gmtime(last['ts']))}, следующий ~"
                   f"{time.strftime('%H:%M UTC', time.gmtime(nxt))}; рынков {len(last.get('target') or [])}, котировки на "
                   f"${last.get('quote_cap', 0):.0f}, прогноз M1 ${sm.get('m1_pred', 0):.2f}/день; "
                   f"переотборов {len(reb)}, обновление портфеля {fmt(r.get('turnover'), '{:.0%}')}"
                   + (f"; доступно без бюджета: рынков {sm['available_markets']}, котировки ${sm.get('available_cap', 0):.0f}, "
                      f"M1 ${sm.get('available_m1', 0):.2f}/день" if "available_markets" in sm else ""))
    else:
        out.append("- переотбора ещё не было")
    out += [f"- 30-минутных окон: {r.get('windows', 0)}; M1 портфеля ${fmt(r.get('m1_usd_day'))}/день, на $100 котировок "
            f"${fmt(r.get('m1_per100'))}/день; CV {fmt(r.get('cv'), '{:.0%}')}; крупнейшая доля за 24 ч "
            f"{fmt(r.get('max_share_last24'), '{:.0%}')} (порог 40%); факт / прогноз {fmt(r.get('fact_over_pred'))}",
            f"- на $100 котировок в день: M1 ${fmt(r.get('m1_per100'))} + рибейты ${fmt(r.get('rebates_per100'))} + "
            f"переоценка позиций ${fmt(r.get('mtm_per100'))} = **${fmt(r.get('net_per100'))}** (критерий: не меньше "
            f"${crit}); котировки в среднем ${fmt(r.get('quote_cap_usd'), '{:.0f}')}",
            f"- исполнений {r.get('fills', 0)}, контрактов {r.get('contracts', 0):.0f} "
            f"({fmt(r.get('contracts_per_market_day'), '{:.0f}')} на рынок в сутки); markout 60 с {fmt(r.get('markout60_c'))} ц, "
            f"p5 {fmt(r.get('markout60_p5_c'))} ц; 600 с вход {fmt(r.get('entry_markout600_c'), '{:+.2f}')} ц "
            f"(n={r.get('entry_markout600_n', 0)}), выход {fmt(r.get('exit_markout600_c'), '{:+.2f}')} ц "
            f"(n={r.get('exit_markout600_n', 0)}), все {fmt(r.get('markout600_c'), '{:+.2f}')} ц",
            f"- выходы из рынков {r.get('exits', 0)}, закрытий тейкером {r.get('flattens', 0)} "
            f"({r.get('flatten_contracts', 0):.0f} контрактов, ${r.get('flatten_cost_usd', 0.0):.2f}), рынков завершено {r.get('retired', 0)}",
            f"- простой {fmt(r.get('downtime_h'))} ч; запусков процесса {r.get('process_starts', 0)}; ошибок {r.get('errors', 0)}", ""]
    if phase >= 20:
        ls = loop_st or {}
        u_str = f"{fmt(r.get('utilization'), '{:.1%}')} (${fmt(r.get('quote_cap_usd'), '{:.0f}')} / ${fmt(r.get('target_cap_usd'), '{:.0f}')})"
        low_u = float(ls.get("low_util_h") or 0.0)
        u_warn = f" ⚠ <70% уже {low_u:.1f} ч" if low_u >= 1.0 else ""
        out[-1:-1] = [
            f"- слоты и капитал: AvgQ/target {u_str}{u_warn}; открытых поз. (≥0.5N) {ls.get('open_pos_markets', '—')}, "
            f"пыли (<0.5N) {ls.get('dust_pos_markets', '—')}; в (выход) открытых {ls.get('exiting_open', '—')} "
            f"(пик {fmt(r.get('max_exiting_open'), '{:.0f}')}, лимит ≤ 2); позиций в выходе > 6 ч: {ls.get('exiting_open_gt6h', 0)} "
            f"(> 12 ч: {ls.get('exiting_open_gt12h', 0)}); макс. удержание сейчас {fmt(ls.get('max_held_h'), '{:.1f}')} ч "
            f"(тейкер-пик {fmt(r.get('max_flatten_held_h'), '{:.1f}')} ч)"
        ]
    if (6 <= phase < 13) or phase >= 20:                # early weather window audit (phases 6-8 and H20)
        cfg6 = lp.from_env(phase=phase)
        c6 = lp.phase6_check(events, cfg6)
        win = (f"до {cfg6.wx_window_end_h:g} ч" if phase >= 7 else f"{cfg6.wx_window_start_h:g}…{cfg6.wx_window_end_h:g} ч")
        out[-1:-1] = [f"- правила фазы {phase}: котировок вне окна ({win}) / вне городов **{c6['bad']}** из {c6['places']} "
                      f"(критерий 0); наибольшая позиция {c6['max_pos_n']:.1f} N (критерий ≤ 2 N); блокировки "
                      + (", ".join(f"{k} {v}" for k, v in sorted(c6['blocks'].items())) or "нет") + "; рынков по городам "
                      + (", ".join(f"{k} {v}" for k, v in sorted(c6['cities'].items())) or "пока нет"),
                      f"- закрытия тейкером, которые ждут (состояние рынка, не ошибки бота; критерий 4 их не считает): "
                      f"попыток {c6['close_waits']}"
                      + (" (" + ", ".join(f"{k} {v}" for k, v in sorted(c6['close_wait_kinds'].items())) + ")"
                         if c6['close_wait_kinds'] else "")
                      + f"; позиций держим до разрешения: {c6['held_to_resolution']}"]
    if last:
        ms = last.get("markets") or {}
        target = set(last.get("target") or [])
        rows = sorted(ms, key=lambda c: -float(ms[c].get("m1_usd_day") or 0.0))
        out += ["## Портфель", "", "| Рынок | k | прогноз M1, $/день | M1 последнего окна | котировки, $ | до конца, ч | YES / NO |",
                "|---|---|---|---|---|---|---|"]
        for c in rows[:25]:
            m = ms[c]
            try:
                hl = (lp._ts(m["end"]) - now) / 3600 if m.get("end") else None
            except Exception:
                hl = None
            yn = pos.get(c) or [0, 0]
            name = (m.get("q") or c)[:60] + ("" if c in target else " (выход)")
            out.append(f"| {name} | {m.get('k', 1)} | {fmt(m.get('m1_usd_day'))} | {fmt((lastw.get(c) or {}).get('m1_usd_day'))} | "
                       f"{fmt(m.get('quote_cap'), '{:.0f}')} | {fmt(hl, '{:.1f}')} | {yn[0]:.0f} / {yn[1]:.0f} |")
        if len(rows) > 25:
            out.append(f"| … ещё {len(rows) - 25} | | | | | | |")
        out.append("")
    errs = [e for e in events if e["event"] == "error"][-5:]
    out += ["## Последние ошибки", ""] + ([f"- {time.strftime('%m-%d %H:%M', time.gmtime(e['ts']))} {e['error'][:160]}" for e in errs] or ["- нет"]) + [""]
    return out


def _h13_lines(data, events_a, now, phase=13):
    """status.md of the H13 paper test (research/PREREG_H13.md; phase 14: research/PREREG_H13_V2.md, with the A fill
    count criterion; phase 15: research/PREREG_H13_V3.md, the same criteria and an early stop at 36 h with under 10
    fills of A): the criteria table over arm A (this run) and arm B (POLYBOT_DATA/paper-control), and the state of
    arm B."""
    fmt = lambda x, f="{:.2f}": "—" if x is None else f.format(x)
    cdir = os.path.join(data, CONTROL_RUN)
    events_b = lp.load_events(cdir, "paper")
    v2 = phase >= 14
    r = lp.h13_report(events_a, events_b, min_fills_a=30 if v2 else 0, early=(36.0, 10) if phase >= 15 else None)
    ok = list(r["checks"].values())
    mark = lambda *i: "✅" if all(ok[k] for k in i) else "❌"
    title = ("H13 v3: критерии (research/PREREG_H13_V3.md)" if phase >= 15 else
             "H13 v2: критерии (research/PREREG_H13_V2.md)" if v2 else "H13: критерии (research/PREREG_H13.md)")
    out = [f"## {title}", "",
           ("Вердикт: идёт, A котирует " + fmt(r['hours_a'], '{:.1f}') + " ч из 72; до конца ❌ значит «пока не выполнен»"
            if r["verdict"].startswith("running") else f"Вердикт: **{r['verdict']}**"), "",
           "| # | Критерий | Сейчас | Порог | |", "|---|---|---|---|---|",
           f"| 1 | B: markout 600 с | {fmt(r['b_markout600_c'], '{:+.2f}')} ц, исполнений {r['fills_b']} | "
           f"≤ −1.0 ц при ≥ 30 исполнениях, иначе тест недействителен | {mark(0)} |",
           f"| 2 | A: M1 на $100 котировок в день | ${fmt(r['m1_per100'])} | ≥ $10 | {mark(1)} |",
           f"| 3 | A: торговля на $100 в день; markout 1800 с | ${fmt(r['trade_per100'])}; {fmt(r['m30_c'], '{:+.2f}')} ц, "
           f"исполнений {r['fills_a']} | ≥ −$5; ≥ −2 ц при ≥ 30 исполнениях | {mark(2, 3)} |",
           f"| 4 | A: нетто (M1 + торговля) на $100 в день | **${fmt(r['net_per100'])}** | ≥ $8 | {mark(4)} |",
           f"| 5 | A: крупнейший рынок; ошибки бота (сбои API отдельно); позиция | {fmt(r['max_share'], '{:.0%}')}; "
           f"{r['errors_bot']} ({r['errors_net']}); {r['max_pos_n']:.1f} N | ≤ 40%; 0; ≤ 2 N | {mark(5, 6, 7)} |"]
    if v2:
        out.append(f"| 6 | A: исполнений за 72 ч | {r['fills_a_all']} | ≥ 30"
                   + ("; на 36 ч ≥ 10, иначе ранняя остановка" if phase >= 15 else "") + f" | {mark(8)} |")
    out.append("")
    cst = _read_json(os.path.join(cdir, "service_status.json"), {}) or {}
    crun = _read_json(os.path.join(cdir, "run.json"), {}) or {}
    out += [f"## Ветка B (контроль: правила фазы 8 на погоде, та же модель очереди{' queue=2' if v2 else ''})", ""]
    if not cst and not crun:
        return out + ["- ещё не запускалась", ""]
    age = now - cst["ts"] if cst.get("ts") else None
    line = f"- состояние: {cst.get('phase', '—')}" + (f" — {cst['detail']}" if cst.get("detail") else "")
    if age is None or age > 180:
        line += f" (❌ статус не обновлялся {_ago(age)})"
    if crun.get("started"):
        el = (now - crun["started"]) / 3600
        tot = crun["test_days"] * 24
        line += (f"; котирует с {time.strftime('%m-%d %H:%M UTC', time.gmtime(crun['started']))}, "
                 f"прошло {min(el, tot):.1f} ч из {tot:.0f}" + (", завершён" if crun.get("completed") else ""))
    else:
        ws = _read_json(os.path.join(cdir, "snaps", "state.json"), {}) or {}
        if ws:
            line += f"; прогрев: снимок {ws.get('window', 0)} из {ws.get('need', 0)}"
    out.append(line)
    if events_b:
        b = lp.phase2(events_b, hours=72.0)
        m60, n = lp.markout_c(events_b, 60)
        m600, _ = lp.markout_c(events_b, 600)
        m1800, _ = lp.markout_c(events_b, 1800)
        out += [f"- исполнений {n}; markout 60 с {fmt(m60, '{:+.2f}')} ц, 600 с {fmt(m600, '{:+.2f}')} ц, "
                f"1800 с {fmt(m1800, '{:+.2f}')} ц (live фазы 8: 600 с −2.04 ц)",
                f"- на $100 котировок в день: M1 ${fmt(b.get('m1_per100'))}, переоценка ${fmt(b.get('mtm_per100'))}, "
                f"нетто ${fmt(b.get('net_per100'))}; ошибок {b.get('errors', 0)}"]
    return out + [""]


def _h18_lines(events, now, phase=16):
    """status.md of the H18 paper test (PREREG_H18.md phase 16, PREREG_H18_V2.md phase 17, PREREG_H18_V3.md phase 18)."""
    fmt = lambda x, f="{:.2f}": "—" if x is None else f.format(x)
    v2 = phase >= 17
    v3 = phase >= 18
    hours = 48.0 if v2 else 72.0
    share_max = 0.40 if v2 else 0.35
    r = lp.h18_report(events, hours=hours, share_max=share_max)
    ok = list(r["checks"].values())
    mark = lambda *i: "✅" if all(ok[k] for k in i) else "❌"
    title = ("H18 v3: критерии (research/PREREG_H18_V3.md)" if v3
             else "H18 v2: критерии (research/PREREG_H18_V2.md)" if v2
             else "H18: критерии (research/PREREG_H18.md)")
    return [f"## {title}", "",
            (f"Вердикт: идёт, котирует {fmt(r['hours_a'], '{:.1f}')} ч из {hours:g}; до конца ❌ значит «пока не выполнен»"
             if r["verdict"].startswith("running") else f"Вердикт: **{r['verdict']}**"), "",
            "| # | Критерий | Сейчас | Порог | |", "|---|---|---|---|---|",
            f"| 1 | M1 на $100 котировок в день | ${fmt(r['m1_per100'])} | ≥ $10 | {mark(0)} |",
            f"| 2 | Торговля на $100 в день | ${fmt(r['trade_per100'])}; markout 1800 с {fmt(r['m30_c'], '{:+.2f}')} ц, "
            f"исполнений {r['fills_a_all']} | ≥ −$5 | {mark(1)} |",
            f"| 3 | Нетто (M1 + торговля) | **${fmt(r['net_usd_day'])}/день** (${fmt(r['net_per100'])}/$100) | ≥ $10/день и ≥ $8/$100 | {mark(2)} |",
            f"| 4 | Крупнейший рынок; ошибки (API); позиция | {fmt(r['max_share'], '{:.0%}')}; "
            f"{r['errors_bot']} ({r['errors_net']}); {r['max_pos_n']:.1f} N | ≤ {share_max:.0%}; 0; ≤ 1.5 N | {mark(3, 4, 5)} |", ""]


def _h20_lines(data, events_a, now, phase=20):
    """status.md of the H20 paper test (research/PREREG_H20.md, phase 20 H20-D1 vs control arm phase 21 H20-D2)."""
    fmt = lambda x, f="{:.2f}": "—" if x is None else f.format(x)
    cdir = os.path.join(data, CONTROL_RUN)
    events_b = lp.load_events(cdir, "paper")
    r = lp.h20_report(events_a, events_b, hours=48.0)
    ok = list(r["checks"].values())
    mark = lambda i: "✅" if ok[i] else "❌"
    out = ["## H20 (D=1): критерии (research/PREREG_H20.md)", "",
           (f"Вердикт: идёт, A котирует {fmt(r['hours_a'], '{:.1f}')} ч из 48; до конца ❌ значит «пока не выполнен»"
            if r["verdict"].startswith("running") else f"Вердикт: **{r['verdict']}**"), "",
           "| # | Критерий | Сейчас | Порог | |", "|---|---|---|---|---|",
           f"| 1 | Нетто (M1 + торговля) на $150 | **${fmt(r['net_usd_day'])}/день** | ≥ $3/день | {mark(0)} |",
           f"| 2 | Входы от D=0 (exit hit rate) | {fmt(r['fill_rate_vs_d0'], '{:.0%}')} ({fmt(r['entry_fills_day'], '{:.1f}')}/д, "
           f"exit hit {fmt(r['maker_exit_rate'], '{:.0%}')}) | 10%–50% от D=0 | {mark(1)} |",
           f"| 3 | M1 факт / модель | {fmt(r['m1_ratio'])}× (M1 ${fmt(r['m1_usd_day'])}/д) | ≥ 0.6× | {mark(2)} |",
           f"| 4 | Markout 600 с (вход / выход / все) | вход {fmt(r['entry_mk600_c'], '{:+.2f}')} ц (n={r['n_entry600']}), "
           f"выход {fmt(r['exit_mk600_c'], '{:+.2f}')} ц (n={r['n_exit600']}), все {fmt(r['mk600_c'], '{:+.2f}')} ц (n={r['n600']}) "
           f"| вход и все ≥ −1.5 ц | {mark(3)} |",
           f"| 5 | Ошибки бота (API); стоп; позиция | {r['errors_bot']} ({r['errors_net']}); {'стоп' if r['stopped'] else 'нет'}; "
           f"{r['max_pos_n']:.1f} N | 0; нет; ≤ 2 N | {mark(4)} |", ""]
    cst = _read_json(os.path.join(cdir, "service_status.json"), {}) or {}
    crun = _read_json(os.path.join(cdir, "run.json"), {}) or {}
    out += ["## Ветка B (контроль H20-D2: погода, D=2 тика, flip-to-maker)", ""]
    if not cst and not crun:
        return out + ["- ещё не запускалась", ""]
    age = now - cst["ts"] if cst.get("ts") else None
    line = f"- состояние: {cst.get('phase', '—')}" + (f" — {cst['detail']}" if cst.get("detail") else "")
    if age is None or age > 180:
        line += f" (❌ статус не обновлялся {_ago(age)})"
    if crun.get("started"):
        el = (now - crun["started"]) / 3600
        tot = crun["test_days"] * 24
        line += (f"; котирует с {time.strftime('%m-%d %H:%M UTC', time.gmtime(crun['started']))}, "
                 f"прошло {min(el, tot):.1f} ч из {tot:.0f}" + (", завершён" if crun.get("completed") else ""))
    else:
        ws = _read_json(os.path.join(cdir, "snaps", "state.json"), {}) or {}
        if ws:
            line += f"; прогрев: снимок {ws.get('window', 0)} из {ws.get('need', 0)}"
    out.append(line)
    if events_b:
        out += [f"- нетто **${fmt(r.get('b_net_usd_day'))}/день** (против D=1: **${fmt(r['net_usd_day'])}/день**), "
                f"M1 ${fmt(r.get('b_m1_usd_day'))}/день; входы {fmt(r.get('b_entry_fills_day'), '{:.1f}')}/день "
                f"({fmt(r.get('b_fill_rate_vs_d0'), '{:.0%}')} от D=0), exit hit {fmt(r.get('b_maker_exit_rate'), '{:.0%}')}",
                f"- markout 60 с {fmt(r.get('b_mk60_c'), '{:+.2f}')} ц, 600 с вход {fmt(r.get('b_entry_mk600_c'), '{:+.2f}')} ц "
                f"(n={r.get('b_n_entry600', 0)}), выход {fmt(r.get('b_exit_mk600_c'), '{:+.2f}')} ц "
                f"(n={r.get('b_n_exit600', 0)}), все {fmt(r.get('b_mk600_c'), '{:+.2f}')} ц; "
                f"ошибок бота {r.get('b_errors', 0)}"]
    return out + [""]


def _phase23_lines(events, now, mode="paper", hours=None):
    """status.md criteria table for Phase 23 (research/PREREG_PHASE23.md, Variant B: US-only D=1, $150)."""
    fmt = lambda x, f="{:.2f}": "—" if x is None else f.format(x)
    live = mode == "live"
    hours = float(hours) if hours is not None else (72.0 if live else 48.0)
    r = lp.phase23_report(events, hours=hours, live_mode=live)
    ok = list(r["checks"].values())
    mark = lambda i: "✅" if ok[i] else "❌"
    title = ("Phase 23 Live Canary (США D=1, $150): критерии (research/PREREG_PHASE23.md)" if live
             else "Phase 23 (США D=1, $150 paper): критерии (research/PREREG_PHASE23.md)")
    out = [f"## {title}", "",
           (f"Вердикт: идёт, котирует {fmt(r['hours'], '{:.1f}')} ч из {hours:g}; до конца ❌ значит «пока не выполнен»"
            if r["verdict"].startswith("running") else f"Вердикт: **{r['verdict']}**"), "",
           "| # | Критерий | Сейчас | Порог | |", "|---|---|---|---|---|"]
    if live:
        out += [
            f"| 1 | Кошелёк (реальный Δ) | **${fmt(r['wallet_delta'], '{:+.2f}')}** | ≥ $0 | {mark(0)} |",
            f"| 2 | Entry markout 600 с (США) | **{fmt(r['us_entry_mk600_c'], '{:+.2f}')} ц** (n={r['us_n_entry600']}) "
            f"| ≥ −0.5 ц при n≥10 (отказ < −1.0 ц) | {mark(1)} |",
            f"| 3 | Live Net на $100/день | ${fmt(r['live_net_per100'], '{:+.2f}')} | ≥ $3.00/д | {mark(2)} |",
            f"| 4 | Выплаты / M1 модели | {fmt(r['paid_ratio'])}× (M1 ${fmt(r['m1_usd_day'])}/д) | ≥ 0.6× | {mark(3)} |",
            f"| 5 | Слоты и US-only (удерж.; выход; adm<$2; не-США) | {fmt(r['max_held_h'], '{:.1f}')} ч; "
            f"пик {r['max_exiting_open']}; {r['bad_admission_entries']}; {r['non_us_targets']} "
            f"| ≤12.1 ч; ≤2; 0; 0 | {mark(4)} |",
            f"| 6 | Ошибки бота (API); стоп; позиция | {r['errors_bot']} ({r['errors_net']}); "
            f"{'стоп' if r['stopped'] else 'нет'}; {r['max_pos_n']:.2f} N | 0; нет; ≤ 1.05 N | {mark(5)} |",
        ]
    else:
        out += [
            f"| 1 | Средний доступный пул США | **{fmt(r['avg_avail_us'], '{:.1f}')}** рынков "
            f"(Util {fmt(r['utilization'], '{:.1%}')}, ${fmt(r['quote_cap_usd'], '{:.0f}')}/${fmt(r['target_cap_usd'], '{:.0f}')}) "
            f"| ≥ 4.0 рынков | {mark(0)} |",
            f"| 2 | M1 модели (оценка paid 1.23×) | **${fmt(r['m1_usd_day'])}/д** (paid ~${fmt(r['m1_paid_est'])}/д) "
            f"| ≥ $2.40/д (paid ≥ $3.00/д) | {mark(1)} |",
            f"| 3 | Entry markout 600 с (США) | **{fmt(r['us_entry_mk600_c'], '{:+.2f}')} ц** (n={r['us_n_entry600']}) "
            f"| ≥ −0.5 ц при n≥5 | {mark(2)} |",
            f"| 4 | Paper Net (M1 + торговля) | **${fmt(r['net_usd_day'], '{:+.2f}')}/д** "
            f"(${fmt(r['net_per100'], '{:+.2f}')}/$100) | ≥ $0/д | {mark(3)} |",
            f"| 5 | Слоты и US-only (удерж.; выход; adm<$2; не-США) | {fmt(r['max_held_h'], '{:.1f}')} ч; "
            f"пик {r['max_exiting_open']}; {r['bad_admission_entries']}; {r['non_us_targets']} "
            f"| ≤12.1 ч; ≤2; 0; 0 | {mark(4)} |",
            f"| 6 | Ошибки бота (API); стоп; позиция | {r['errors_bot']} ({r['errors_net']}); "
            f"{'стоп' if r['stopped'] else 'нет'}; {r['max_pos_n']:.2f} N | 0; нет; ≤ 1.05 N | {mark(5)} |",
        ]
    return out + [""]


def _h20_v2_lines(events, now, mode="paper", hours=None):
    """status.md criteria table for H20 v2 (research/PREREG_H20_V2.md, phase 22 Adaptive D + 7-point checklist)."""
    fmt = lambda x, f="{:.2f}": "—" if x is None else f.format(x)
    live = mode == "live"
    hours = float(hours) if hours is not None else (72.0 if live else 48.0)
    r = lp.h20_v2_report(events, hours=hours, live_mode=live)
    ok = list(r["checks"].values())
    mark = lambda i: "✅" if ok[i] else "❌"
    title = ("H20 v2 Live Canary ($100): критерии (research/PREREG_H20_V2.md)" if live
             else "H20 v2 (Adaptive D, $100 paper): критерии (research/PREREG_H20_V2.md)")
    mk_thr = ("США (n≥10) и все ≥ −1.5 ц" if live
              else "вход ≥ −0.5 ц (n≥10), США (n≥5), все ≥ −1.5 ц (n≥15); ниже n → EXTEND_48H")
    out = [f"## {title}", "",
           (f"Вердикт: идёт, котирует {fmt(r['hours'], '{:.1f}')} ч из {hours:g}; до конца ❌ значит «пока не выполнен»"
            if r["verdict"].startswith("running") else f"Вердикт: **{r['verdict']}** (класс сбоя: {r['fail_class']})"), "",
           "| # | Критерий | Сейчас | Порог | |", "|---|---|---|---|---|",
           f"| 1 | Utilization AvgQ / target (окно {fmt(r.get('util_window_h'), '{:.1f}')} ч) | **{fmt(r['utilization'], '{:.1%}')}** "
           f"(${fmt(r['quote_cap_usd'], '{:.0f}')} / ${fmt(r['target_cap_usd'], '{:.0f}')}) | ≥ 70% на окне ≥ 12 ч | {mark(0)} |",
           f"| 2 | Entry markout 600 с (США / вход / все) | США {fmt(r['us_entry_mk600_c'], '{:+.2f}')} ц (n={r['us_n_entry600']}), "
           f"вход {fmt(r['entry_mk600_c'], '{:+.2f}')} ц (n={r['n_entry600']}), все {fmt(r['mk600_c'], '{:+.2f}')} ц (n={r['n600']}) "
           f"| {mk_thr} | {mark(1)} |",
           f"| 3 | Макс. удержание позиции | {fmt(r['max_held_h'], '{:.1f}')} ч | ≤ 12.1 ч | {mark(2)} |",
           f"| 4 | Открытых позиций в (выход) | пик {r['max_exiting_open']} | ≤ 2 | {mark(3)} |",
           f"| 5 | Входов < $3/$100/д (< $0.57/рынок) | {r['bad_admission_entries']} | 0 | {mark(4)} |",
           f"| 6 | Ошибки бота (API); стоп; позиция | {r['errors_bot']} ({r['errors_net']}); {'стоп' if r['stopped'] else 'нет'}; "
           f"{r['max_pos_n']:.1f} N | 0; нет; ≤ 2 N | {mark(5)} |"]
    if live:
        out.append(f"| 7 | Кошелёк (реальный Δ) | ${fmt(r['wallet_delta'], '{:+.2f}')} "
                   f"(paid/M1 {fmt(r['paid_ratio'])}×) | ≥ $0 | {mark(6)} |")
    return out + [""]


def _live_lines(events, phase=8):
    """status.md of a live run: the wallet and, by UTC day, the model's M1 against the rewards paid, the 600 s
    markout and the fills."""
    r = lp.live_money(events)
    fmt = lambda x, f="{:.2f}": "—" if x is None else f.format(x)
    d_eq = (r["equity"] - r["equity0"]) if r["equity"] is not None and r["equity0"] is not None else None
    out = [f"## Live: деньги (фаза {phase})", "",
           f"- кошелёк (USDC + позиции по mid): на старте ${fmt(r['equity0'])}, сейчас ${fmt(r['equity'])}, "
           f"изменение ${fmt(d_eq)} (награды входят, когда выплачены)",
           f"- выплачено наград за полные дни ${fmt(r['paid'])} против M1 модели ${fmt(r['m1_paid_days'])}: "
           f"**{fmt(r['ratio'])}** (критерий: не меньше 0.6)", "",
           "| День (UTC) | M1 модели, $ | Выплачено, $ | Выплачено / M1 | Markout 600 с (вход / выход / все), ц | Исполнений |",
           "|---|---|---|---|---|---|"]
    for x in r["days"]:
        mk_str = (f"{fmt(x.get('entry_markout600_c'), '{:+.2f}')} / "
                  f"{fmt(x.get('exit_markout600_c'), '{:+.2f}')} / "
                  f"{fmt(x.get('markout600_c'), '{:+.2f}')}")
        out.append(f"| {x['day']} | {fmt(x['m1'])} | {fmt(x['paid'])} | {fmt(x['ratio'])} | {mk_str} | {x['fills']} |")
    return out + [""]


def render_status(data, now=None, log_lines=50):
    now = now or time.time()
    st = _read_json(os.path.join(data, "service_status.json"), {}) or {}
    hs = _read_json(os.path.join(data, "health_state.json"), {}) or {}
    mode = st.get("mode") or env("POLYBOT_MODE", "paper")
    run_dir = os.path.join(data, mode)
    loop_st = _read_json(os.path.join(run_dir, "status.json"), {}) or {}
    markets = {m["cond"]: m for m in (_read_json(os.path.join(run_dir, "markets.json"), {}) or {}).get("markets", [])}
    age = now - st["ts"] if st.get("ts") else None
    alive = age is not None and age < 180
    out = ["# polybot — статус", "",
           f"Обновлено: {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(now))} (сервер публикует этот файл раз в 15 минут, "
           "сразу — если бот упал, сменилась фаза или есть тревога)", ""]
    if hs.get("alert"):
        out += [f"> ⚠ **ТРЕВОГА:** {hs.get('message', '')}", ""]
    run_line = "—"
    if st.get("run_started"):
        el = (now - st["run_started"]) / 3600
        tot = (st["run_ends"] - st["run_started"]) / 3600
        run_line = (f"начат {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(st['run_started']))}, "
                    f"прошло {min(el, tot):.1f} ч из {tot:.0f}" + (", завершён" if st.get("run_completed") else f", осталось {max(0, tot - el):.1f} ч"))
    run = _read_json(os.path.join(run_dir, "run.json"), {}) or {}
    cfg = lp.from_env(phase=run.get("phase"))
    warm_line = "warming — прогрев: снимки книг всех рынков с наградой, без котировок"
    ws = _read_json(os.path.join(run_dir, "snaps", "state.json"), {}) or {}
    if ws:
        left = max(0.0, cfg.lookback_h - (now - ws["first"]) / 3600) if ws.get("first") else cfg.lookback_h
        warm_line = (f"warming — прогрев без котировок: снимок {ws.get('window', 0)} из {ws.get('need', 48)} "
                     f"(каждые {cfg.snapshot_gap_s / 60:.0f} мин), "
                      f"до старта котирования ~{left:.1f} ч; последний снимок {_ago(now - ws['ts'])} назад, "
                      f"рынков котируемо {ws.get('n_quotable', 0)} из {ws.get('n_eligible', 0)}")
    sel_line = "selecting — отбор рынков"
    spath = os.path.join(run_dir, "selection", "snapshots.jsonl")
    if os.path.exists(spath):
        with open(spath) as f:
            k = sum(1 for _ in f)
        left = max(0, cfg.select_snapshots - k) * cfg.select_gap_s / 3600
        sel_line += f": снимок {k} из {cfg.select_snapshots} (каждые {cfg.select_gap_s / 60:.0f} мин), до старта котирования ~{left:.1f} ч"
    else:
        sel_line += f": {cfg.select_snapshots} снимков книги каждые {cfg.select_gap_s / 60:.0f} мин"
    rows = [("Бот", f"✅ работает ({mode})" if alive else f"❌ не отвечает {_ago(age)}"),
            ("Фаза", {"selecting": sel_line, "warming": warm_line, "running": "running — котирует",
                      "complete": "complete — прогон завершён"}.get(st.get("phase"), st.get("phase", "—"))
             + (f" — {st['detail']}" if st.get("detail") else "")),
            ("Прогон", run_line),
            ("Версия", f"ветка {st.get('branch', '—')}, коммит {str(st.get('release', '—'))[:10]}"),
            ("Последние данные рынка", _ago(now - loop_st["ts"]) + " назад" if loop_st.get("ts") else "—"),
            ("PnL (переоценка по mid, без наград)", f"${loop_st.get('pnl', st.get('pnl', 0.0)) or 0.0:.2f}"),
            ("Ордеров стоит", str(loop_st.get("orders", st.get("orders", "—")))),
            ("M1 сейчас (модель награды)", f"${loop_st.get('m1_usd_day_now', 0.0) or 0.0:.2f}/день"),
            ("Проверка здоровья", "⚠ " + hs["message"] if hs.get("alert") else
             f"ок, перезапусков подряд {hs.get('count', 0)}, проверка {_ago(now - hs['ts']) + ' назад' if hs.get('ts') else '—'}")]
    if loop_st.get("target_cap"):
        u_now = loop_st.get("util_pct")
        rows.insert(-1, ("Utilization сейчас (AvgQ / target)",
                         f"{u_now:.0%} (${loop_st.get('quote_cap', 0):.0f} / ${loop_st.get('target_cap', 0):.0f})"
                         if u_now is not None else "—"))
    if mode == "live":
        rows.append(("Геоблок", "заблокирован" if st.get("geoblocked") else f"не заблокирован ({st.get('country') or '—'})"))
    out += ["| | |", "|---|---|"] + [f"| {a} | {b} |" for a, b in rows] + [""]
    events = lp.load_events(run_dir, mode)
    run_h = (float(run["test_days"]) * 24.0) if run.get("test_days") else (cfg.test_days * 24.0)
    if mode == "paper" and 13 <= cfg.phase <= 15:
        out += _h13_lines(data, events, now, phase=cfg.phase)
    elif mode == "paper" and 16 <= cfg.phase <= 18:
        out += _h18_lines(events, now, phase=cfg.phase)
    elif cfg.phase >= 23:
        out += _phase23_lines(events, now, mode=mode, hours=run_h)
    elif cfg.phase >= 22:
        out += _h20_v2_lines(events, now, mode=mode, hours=run_h)
    elif mode == "paper" and cfg.phase >= 20:
        out += _h20_lines(data, events, now, phase=cfg.phase)
    if events and cfg.phase >= 2:
        out += _phase2_lines(events, now, phase=cfg.phase, loop_st=loop_st, hours=run_h if cfg.phase >= 22 else 48.0)
    if events and mode == "live" and cfg.phase >= 8:
        out += _live_lines(events, phase=cfg.phase)
    elif events:
        qcap = sum(float(m.get("quote_cap") or 0.0) for m in markets.values()) or None
        r = lp.phase1(events, m1_per_100_min=cfg.m1_per_100_min, quote_cap_usd=qcap)
        wins = [e for e in events if e["event"] == "window"]
        port = [w["m1_usd_day"] for w in wins]
        mu = sum(port) / len(port) if port else 0.0
        cv_all = ((sum((x - mu) ** 2 for x in port) / len(port)) ** 0.5 / mu) if port and mu > 0 else None
        mk = r.get("markout60") or {}
        fmt = lambda x, f="{:.2f}": "—" if x is None else f.format(x)
        ticks = sorted({round(e["ts"]) for e in events if e["event"] in ("m1", "pnl")})
        down_h = sum(b - a for a, b in zip(ticks, ticks[1:]) if b - a > 300) / 3600
        n_starts = sum(1 for e in events if e["event"] == "start")
        gone = [e for e in events if e["event"] == "reward_removed"]
        removed = set(gone[-1]["markets"]) if gone and now - gone[-1]["ts"] < 7200 else set()
        out += ["## Ход прогона", "",
                f"- 30-минутных окон: {len(wins)}; M1 портфеля в среднем ${mu:.2f}/день; CV по всем окнам {fmt(cv_all, '{:.0%}')}; "
                f"CV в часы 24–48: {fmt(r.get('cv'), '{:.0%}') if r.get('windows_2nd_half') else 'ещё нет'}",
                f"- крупнейшая доля рынка в M1 за последние 24 ч: {fmt(r.get('max_share_last24'), '{:.0%}')} (порог 40%)",
                f"- M1 в часы 24–48 на $100 котировок: "
                + (f"${r['m1_per_100usd_2nd_half']:.2f}/день" if r.get("m1_per_100usd_2nd_half") is not None else "ещё нет")
                + f" (меньше ${cfg.m1_per_100_min:g} — H10 закрывается; котировки на {fmt(qcap, '${:.0f}')})",
                f"- простой: {down_h:.2f} ч; запусков процесса: {n_starts}",
                f"- исполнений: {r.get('fills', 0)}, контрактов {r.get('contracts', 0):.0f}; markout 60 с: среднее {fmt(mk.get('mean_c'))} ц, "
                f"p5 {fmt(mk.get('p5_c'))} ц, доля хуже −2.1 ц {fmt(mk.get('share_worse_than_-2.1c'), '{:.0%}')}", ""]
        last = wins[-1]["markets"] if wins else {}
        pos = {}
        for e in events:
            if e["event"] == "pnl":
                pos = e.get("positions") or pos
        out += ["## Рынки", "", "| Рынок | M1 последнего окна, $/день | доля M1 за 24 ч | уровней конкурентов | исполнений | YES / NO |",
                "|---|---|---|---|---|---|"]
        per = r.get("markets") or {}
        for c in markets or per:
            m = last.get(c) or {}
            p = per.get(c) or {}
            yn = pos.get(c) or [0, 0]
            name = (markets.get(c) or {}).get("q", c)[:70] + (" (награда снята, не котируем)" if c in removed else "")
            out.append(f"| {name} | {fmt(m.get('m1_usd_day'))} | {fmt(p.get('share_last24'), '{:.0%}')} | "
                       f"{fmt(m.get('comp_levels'), '{:.1f}')} | {p.get('fills', 0)} | {yn[0]:.0f} / {yn[1]:.0f} |")
        out.append("")
        errs = [e for e in events if e["event"] == "error"][-5:]
        out += ["## Последние ошибки", ""] + ([f"- {time.strftime('%m-%d %H:%M', time.gmtime(e['ts']))} {e['error'][:160]}" for e in errs] or ["- нет"]) + [""]
    logp = os.path.join(data, "logs", "service.log")
    if os.path.exists(logp):
        with open(logp, errors="replace") as f:
            tail = f.readlines()[-log_lines:]
        out += [f"## Лог (последние {len(tail)} строк)", "", "```"] + [x.rstrip("\n") for x in tail] + ["```", ""]
    return "\n".join(out)


def main(args):
    if args and args[0] == "status-md":
        print(render_status(env("POLYBOT_DATA", "/var/lib/polybot")))
        return
    asyncio.run(Service().run())
