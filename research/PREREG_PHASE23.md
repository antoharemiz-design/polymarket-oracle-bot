# PREREG: Phase 23 — Unthrottled US-Only D=1 Weather LP (Variant B)

**Date:** 2027-01-01
**Branch:** `phase23-us-d1`
**Phase:** `LP_PHASE=23` (`PHASE23` in `polybot/lp.py`)
**Supersedes:** `research/PREREG_H20_V2.md` (Phase 22 Adaptive D `$100` closed 2026-12-30 after 72 h weekday paper hit the pre-agreed Plan B trigger: `M1 = $2.32/d <= $3.0/d`, `entry n = 9 < 10`)

---

## 1. Evidence & Motivation (Step 1 Archive + Live Book Simulation)

Forensic comparison of **Phase 8 Live (`2 Dec`, `D=0`, `comp>=0`: `+$13.48` paid in `8.7 h`, trading `-$32.55`, Net `-$19.07..-$27.79` -> stop `-$30`)**, **Phase 20 Paper (`17-19 Dec`, `D=1`, `sp<=4c`, `$150`: honest M1 `~$7.2-$8.3/d`, `24.5` avg available markets, but non-US drag + `LA 40 NO -$4.20` & `Toronto -$4.10`)**, **Mac 48 h Duel (`22-24 Dec`)**, and **Phase 22 Paper (`27-30 Dec`, `Adaptive D`, `sp<=3c`, `ev_max=1`, `$100`: `M1 = $2.32/d`, `4.6` avg available markets)** established:

1. **Why Phase 8 (`D=0`, `comp=0`) cannot be repeated:** quoting at touch in empty books captures `$38-$41/$100/d` rewards but absorbs `markout = -2.04 c` informed flow, losing `-$19..-$28/day` net.
2. **Why Phase 22 (`Adaptive D`, `sp<=3c`, `ev_max=1`, `$100`) starved of M1:** `max_spread_c = 3.0 c` discarded 46% of quotable weather books (`4 c` spreads) and `Adaptive D` dropped `1 c` spreads to `D=2` (`-55%` score), collapsing active quoting capital to `$47`.
3. **Why Variant B (US-only `D=1`) beats Variant A (US `D=1` + non-US `Adaptive D`) in Step 1 Simulation:**
   - Across `22-30 Dec`, US weather markets consistently delivered **higher M1 realization (`act/pred = 0.384x` vs `0.271x`, `+46%` per slot)** AND **positive entry markout (`+0.44 c` on `D=1`, `+0.73..+1.70 c` on `Adaptive D`)**, whereas non-US markets had negative entry markout (`-0.95 c` on `D=1`, `-0.17..-0.43 c` on `Adaptive D`).
   - Adding non-US markets (Variant A) adds `+$1.98/d` gross rewards (`$4.05 -> $6.03/d` paid) but burns `-$2.21..-$2.56/d` extra trading loss, lowering Live Net (`+$1.57/d` vs **`+$1.81/d`** Base; `+$0.04/d` vs **`+$0.62/d`** Stress) and increasing `-$15` stop-loss risk **5x** (`8.0-17.7%` vs **`1.5-4.5%`** over `72 h`).
4. **Why `pos_hard_mult = 1.0` is added:** forensic audit of `LA 68-69°F (-$4.20)` on Dec 19 proved it was NOT post-taker tilt (`block_after_taker_loss` could not stop it) — it was a single `2.0 N` (`40 NO`) double-fill during a repricing sweep that drifted `10.5 c` over 3 h. Tightening `pos_hard_mult = 1.0` pauses only the touched side for `inflight_s = 60 s` (zero pause on move-away reprices via `note_cancelled` guard), capping single-market exposure at `1.0 N = 20` shares and halving drift tail risk.

---

## 2. Exact Phase 23 Configuration (`PHASE23` in `polybot/lp.py`)

Inherits ALL 7 slot/capital management fixes from `PHASE22` (plus `PHASE2..8` & `PHASE20` live fixes):

| Parameter | Value | Rationale |
|---|---|---|
| `phase` | **`23`** | Phase 23 — Variant B (US-only `D=1`) |
| `wx_cities_allow` | **`atlanta,austin,chicago,dallas,denver,houston,los-angeles,miami,nyc,san-francisco,seattle`** | Strictly the 11 US METAR weather stations in `polybot/wxfair.py` (`0` non-US markets) |
| `adaptive_depth` / `quote_depth_ticks` | **`0` / `1`** | Pure `D = 1` tick behind touch on US markets (`+85%` US M1 vs `Adaptive D`) |
| `max_spread_c` / `min_comp_levels` / `min_quotable` | **`4.0 c` / `2.0` / `0.90`** | Restores `4 c`-spread US books while still excluding empty `0-1` competitor traps |
| `event_markets_max` | **`2`** | Up to 2 adjacent temperature buckets per US city-day (captures multi-bin density like Dec 2) |
| `min_pred_m1_per100` / `evict_pred_m1_per100` | **`$2.0/$100/d` (`>= $0.38/market`) / `$1.0/$100/d`** | Opens 6-7 US slots on `$150` budget (vs `$3` which capped US to 4 slots) |
| `pos_limit_mult` / `pos_hard_mult` / `inflight_s` | **`1.0` / `1.0` / `60.0 s`** | Caps worst-case position at `1.0 N = 20` shares (halves `LA 40 NO` drift risk) |
| `quote_budget_usd` / `markets_max` | **`$150.0` / `7`** | Up to 7 concurrent US weather slots (`~$19` each) |
| `capital_usd` / `stop_loss_usd` / `mtm_stop_usd` | **`$175.0` / `$15.0` / `$25.0`** | Hard `$15` wallet stop-loss (both paper and Live Canary) |
| `rebalance_h` / `keep_bonus` / `max_share` | `1.0 h` / `1.5` / `0.60` | Preserves v2.1 no-cascade `allocate()` fix |
| `exit_at_entry_ticks` / `inv_flatten_h` / `exit_window_h` | `1` / `12.0 h` / `12.0 h` | Static `entry + 1 tick` flip-to-maker up to `12 h`, then taker close |
| `open_pos_min_frac` / `max_open_pos_markets` | `0.5` / `3` | Dust `< 0.5 N` excluded from `max_open=3` |
| `max_exiting_open` / `instant_retire_flat` | `2` / `1` | Max 2 open positions in `(выход)`, flat exits retire immediately |
| `block_after_taker_loss` / `market_loss_usd` / `markout_kill_usd` | `1` / `$4.0` / `$3.0` | Anti-tilt block after losing taker close + per-market loss caps |
| `util_alert_min` / `util_alert_h` | `0.70` / `1.0 h` | Operational monitoring in `status.md` + `polybot-health` |
| `paper_queue` / `test_days` / `control_phase` | `3` / **`2.0` (`48 h`)** / `0` | Price-time priority paper queue (`queue=3`); live uses exchange queue; `flock` PID lock |

---

## 3. Quantitative Expectations (Pre-Registered Before Paper Launch)

Calibrated strictly to `18-30 Dec` realized US performance and `1 Jan` live US orderbooks (`paid = 1.23x` honest model M1):

| Scenario | Paid M1 (`$/day`) | Model M1 (`$/day`) | US Entry Markout `600 s` | Expected Live NET (`$/day`) | `P(stop -$15)` (`48 h / 72 h`) | `p5` Drawdown (`72 h`) | `P(wallet < 0, 72 h)` |
|---|---:|---:|---:|---:|---:|---:|---:|
| **Base Live (`-0.8 c` drag)** | **`$3.4 – $4.7/d`** | `$2.8 – $3.8/d` | `~ -0.36 c` | **`+$1.5 – +$2.0/d`** | **`0.9% – 1.5%`** (stress `<= 4.5%`) | **`-$11.4`** | **`17%`** |
| **Stress Live (`-1.5 c` drag)** | **`$3.4 – $4.7/d`** | `$2.8 – $3.8/d` | `~ -1.06 c` | **`+$0.6/d`** | **`2.6% – 4.5%`** | **`-$14.6`** | **`35%`** |

> **Honest expectation:** This is a conservative `+$45–$60/month` strategy on `$150` capital (`~$1.5–$2.0/d` base live net), **not** `$13.48/day`.

---

## 4. Step 2 — 48 h VPS Paper Gate (`LP_PHASE=23`, `POLYBOT_MODE=paper`, `LP_TEST_DAYS=2.0`)

### PASS Criteria (ALL must hold at `48.0 h`)
| # | Criterion | Pass Threshold |
|---|---|---|
| 1 | Average available US pool (`available_markets` across rebalances) | **`>= 4.0` markets** (target `4–10`) |
| 2 | Actual M1 (honest sample-weighted) | **`>= $2.40/d` model** (`>= $3.00/d` projected paid at `1.23x`) |
| 3 | US Entry Markout `600 s` (`sell=False`, paper `queue=3`) | **`>= -0.5 c`** on **`>= 5` fills** (corresponds to `-1.0..-1.5 c` live) |
| 4 | Paper Net (`M1 + trading`) | **`>= $0/d`** |
| 5 | Slot & US-only invariants | `max_held_h <= 12.1 h`, `max_exiting_open <= 2`, `bad_admission (< $2/$100/d) == 0`, `non_us_targets == 0` |
| 6 | Operational cleanliness | `0` bot errors, `0` stops, `max_pos_n <= 1.05 N`, `0` duplicate PIDs (`flock`) |

### Hard Refusal Criteria (Close Weather LP Permanently)
- `M1 < $2.40/d` model (`< $3.00/d` paid)
- OR `US entry markout 600 s < -0.5 c` on `>= 5` fills
- OR average available US pool `< 4.0` markets
- OR stop-loss triggered

> **NO AUTO-TRANSITION TO LIVE:** At `48.0 h`, `Service._main()` cancels all quotes and enters `phase=complete` idle. Step 3 starts **only** by explicit manual command.

---

## 5. Step 3 — 48–72 h Live Canary Gate (`$150`, stop `$15`, MANUAL START ONLY)

Started **only** if Step 2 finishes `PASS` and user explicitly approves:
- `POLYBOT_MODE=live`, `LP_PHASE=23`, `LP_QUOTE_BUDGET_USD=150`, `LP_CAPITAL_USD=175`, `LP_STOP_LOSS_USD=15`, `LP_TEST_DAYS=3.0`.
- **PASS Criteria:**
  1. Real wallet delta `>= $0` AND live `Net / $100 >= $3.00/d` AND `paid / M1 >= 0.6x`
  2. Live US entry markout `600 s >= -0.5 c` on `>= 10` fills
  3. `0` bot errors, `0` stops (`-$15`), `0` limit/slot/US-only violations
- **Hard Refusal Criteria (Close Weather LP Permanently):** `wallet < $0` OR `US entry markout 600 s < -1.0 c` on `>= 10` fills OR `-$15` stop-loss triggered.

---

## 6. VPS Deployment Commands (ONLY After PR Merge & Approval — Do NOT Run Yet)

```bash
sudo polybot update
# Verify /etc/polybot/env has LP_PHASE=23, POLYBOT_MODE=paper, LP_TEST_DAYS=2.0
# and NO stale overrides (LP_QUOTE_BUDGET_USD, LP_CAPITAL_USD, LP_STOP_LOSS_USD)
sudo grep -E '^(LP_|POLYBOT_)' /etc/polybot/env
sudo polybot new-run
sudo polybot start
sudo polybot logs 30
```
