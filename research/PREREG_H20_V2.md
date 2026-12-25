# PREREG: H20 v2 — Adaptive D + 7-Point Slot/Capital Management (Phase 22)

**Date:** 2026-12-24
**Branch:** `h20-v2` (PR ready for merge; Stage B live is manual-only)
**Supersedes:** `research/PREREG_H20_V1_2.md` (Phase 20/21; D=2 Live Canary closed 2026-12-24 at 68 h: wallet `-$0.88`, 48 h markout `-0.64 c`, util `65.6%`)

---

## 1. Evidence Foundation (Pre-Registration Calibration)

### 1.1 Step 0 — Exit Markout Separation (`entry_markout600` vs `exit_markout600`)
`polybot/lp.py` previously recorded 600 s markout on closing `sell=True` maker fills, turning profitable `+1 c` maker exits (e.g., Warsaw `-3.50 c`, Paris `-3.50 c`, Tokyo `-5.50 c`) into fake negative adverse selection. After separating `entry_markout600` (`sell=False`) and `exit_markout600` (`sell=True`) on strictly deduplicated 48 h Mac paper logs (2026-12-22 07:10 UTC → 2026-12-24 07:10 UTC; 96 unique windows):

| Arm / Segment | Entry 600 s (n) | Exit 600 s (n) | All 600 s (n) | Live Entry Projection (`-0.8..-1.5 c` queue drag) |
|---|---:|---:|---:|---:|
| **Adaptive D — ALL** | **+0.19 c (24)** | -0.69 c (23) | -0.21 c (47) | **-0.61..-1.31 c** |
| Adaptive D — US | **+0.73 c (10)** | -0.59 c (14) | +0.05 c (24) | -0.07..-0.77 c |
| Adaptive D — non-US | **-0.17 c (14)** | -0.81 c (9) | -0.42 c (23) | -0.97..-1.67 c |
| **D=1 v1.2 — ALL** | -0.41 c (28) | -1.05 c (16) | -0.64 c (44) | -1.21..-1.91 c |
| D=1 v1.2 — US | +0.44 c (11) | -1.50 c (8) | -0.35 c (19) | -0.36..-1.06 c |
| D=1 v1.2 — non-US | -0.95 c (17) | -0.63 c (8) | -0.85 c (25) | -1.75..-2.45 c |

**Finding:** Adaptive D outperforms D=1 v1.2 on **both** US (`+0.73 c` vs `+0.44 c`) and non-US (`-0.17 c` vs `-0.95 c`), by `+0.60 c` overall.

### 1.2 Check 1 — Honest `paid / M1` Calibration & `_close_window()` Fix
- `lp.live_money()` sums 1-min `m1.usd` directly (not `window["m1_usd_day"]`). On VPS D=2 Live across 3 full UTC days (Dec 21–23): Polymarket paid **$3.47** against honest `sum(m1.usd)` **$2.81** = **`1.23x`** (`1.38x`, `1.27x`, `1.07x`).
- Separately, `lp.py:_close_window()` previously summed unweighted `mean(a["m1"])` per market, inflating paper `window["m1_usd_day"]` by **`1.44x`** on Adaptive D (`$5.41/d` reported vs `$3.75/d` honest `sum(m1.usd)`) whenever rebalance swapped markets mid-window. `_close_window()` is now fixed to weight by `samples / win_ticks`, matching `sum(m1.usd)` identically.

### 1.3 Check 2 — Admission Control (`$3/$100/day`) & US Subset Impact
On 48 h Adaptive D data (12 real US round-trips, `+$2.37` PnL, US entry markout `+0.73 c`):
- Uniform **`admission = $3.0/$100/day`** (`>= $0.57/market` at `$19` quote cap):
  - Cuts 4 weak US round-trips (`+$0.07`, `+$0.40`, `-$0.50` LA taker loss at `-3.50 c`, `+$0.60` → net `+$0.57`, NOT `$2.44`).
  - Retains **8/12** US round-trips (**76% of US PnL**: `+$1.80`) and **improves US entry markout** `+0.73 c -> +1.00 c` (`+1.40 c` on `$100` budget).
  - On `$100` budget: lifts active honest M1 density to **`$6.22/$100/d` model -> `$7.65/$100/d` paid (`1.23x`)**, outperforming `$2/$3` (`+$1.00` vs `+$0.97` US PnL, `+1.40 c` vs `+0.93 c` US markout, `$7.65` vs `$6.90` paid/$100).
- **Conclusion:** Uniform `$3/$100/d` across all markets; no city-specific exception.

### 1.4 Step 1 Counterfactual Verdict — Why Eviction Stays `12 h`
Counterfactual replay across `eviction in {4, 6, 8, 12} h` x `rebalance_h in {1, 2} h` x `admission in {off, $3/$100/d}` on 48 h Adaptive D and 68 h VPS D=2 Live proved:
- **4–6 h eviction is strictly destructive on both datasets:** weather markets mean-revert on 6–12 h NWP forecast cycles. Evicting at `6 h` cuts `6/6` >6 h Adaptive D positions at a loss (destroying `-$6.88` trading PnL vs only `+$0.02..+$0.26` M1 gained) and loses `-$1.30` extra on VPS D=2 Live (`-$2.22` trading vs `+$0.92` M1).
- Freezes are eliminated without cutting profitable trades via **`dust < 0.5 N` excluded from `max_open=3`** (cut VPS D=2 freeze hours in half: `15.0 h -> 7.5 h` at `$0.00` trading cost) + **`admission = $3/$100/d`** (cut Adaptive D freeze windows by **79%**: `14 -> 3` of 96) + **`(выход) <= 2`** on open positions (flat exits instant).
- **`rebalance_h = 1.0 h`** shows zero conflict with `(выход) <= 2` (`1/96` raw, `0/96` capped) and beats `2.0 h` on utilization (`75.2%` vs `73.5%`), entry markout (`+0.32 c` vs `-0.02 c`), and Net/$100 (`+$8.50` vs `+$7.65`).

---

## 2. Exact Phase 22 Configuration (`PHASE22` in `polybot/lp.py`)

| Parameter | Value | Purpose |
|---|---|---|
| `phase` | `22` | H20 v2 (Adaptive D + 7-point slot checklist) |
| `adaptive_depth` / `max_spread_c` | `1` / `3.0 c` | `spread <= 1 c -> D=2`, `2–3 c -> D=1`, `>= 4 c -> skip` |
| `rebalance_h` / `keep_bonus` / `max_share` | `1.0 h` / `1.5` / `0.60` | Fast rotation; bonus AFTER admission; `max_share=0.60` + no `k=1` cascade collapse on small pools |
| `inv_flatten_h` / `exit_window_h` | `12.0 h` / `12.0 h` | Static `entry + 1 tick` maker exit up to 12 h, then taker flatten (4–6 h explicitly rejected) |
| `min_pred_m1_per100` | **`$3.0/$100/day`** (`>= $0.57/market` at `$19`) | **Checklist #5:** hard admission floor (0 entries `< $0.57/market`) |
| `evict_pred_m1_per100` | **`$1.0/$100/day`** (`< $0.19/market` at `$19`) | **Checklist #7:** weakest slots dropped/evicted first when `$3+` candidate arrives |
| `open_pos_min_frac` / `max_open_pos_markets` | `0.5` / `3` | **Checklist #2:** dust `< 0.5 N` (`< 10` shares at `N=20`) excluded from `max_open=3` |
| `max_exiting_open` / `instant_retire_flat` | `2` / `1` | **Checklist #4:** max 2 open-position `(выход)` slots; flat exits retire immediately without slot |
| `util_alert_min` / `util_alert_h` | `0.70` / `1.0 h` | **Checklist #1:** operational alert in `polybot-health` + Telegram if `AvgQ/target < 70%` for `> 1 h` |
| `quote_budget_usd` | **`$100.0`** | **Both 24 h VPS paper and Live Canary run at `$100`** so utilization is 1:1 representative |
| `capital_usd` / `stop_loss_usd` / `mtm_stop_usd` | `$120` paper (`$170` live) / `$15` / `$20` | Hard wallet stop `$15`; reserve guard never starves `$100` slots |
| `test_days` / `control_phase` | `2.0` (48 h paper; extended after Dec 24–25 24 h `EXTEND_48H`) / `0` | 48 h VPS paper (3.0 days for Live Canary); no control arm B |
| `block_after_taker_loss` / `market_loss_usd` | `1` / `$4.0` | Anti-tilt block after losing taker close; `$4` single-market loss cap |
| PID lockfile (`Service._acquire_lock`) | `fcntl.flock` on `<run_dir>/.service.lock` | Guarantees `0` duplicate PIDs writing to same journal |

### 7-Point Slot/Capital Management Checklist Implementation Map

| # | Requirement | Status | Code Reference |
|---|---|---|---|
| 1 | Utilization `AvgQ / target` (NOT `/ $150`) + alert if `< 70% > 1 h` | Implemented | `polybot/lp.py` (`win_cap_target`, `low_util_since`, `phase2`), `deploy/bin/polybot-health` |
| 2 | Dust `< 0.5 N` excluded from `max_open_pos_markets` | Implemented | `polybot/lp.py` (`_counts_as_open`, `open_pos_min_frac=0.5`) |
| 3 | Eviction timer calibrated by simulation (`12.0 h`, NOT 4–6 h) | Implemented | `polybot/lp.py` (`PHASE22`: `inv_flatten_h=12.0`, `exit_window_h=12.0`) |
| 4 | Limit `(выход) <= 2` on open positions; flat exits instant | Implemented | `polybot/lp.py` (`apply_rebalance`: `max_exiting_open=2`, `instant_retire_flat=1`) |
| 5 | Admission control `>= $3/$100/d` (`>= $0.57/market`) | Implemented | `polybot/lp.py` (`SnapStore.rank`: `min_pred_m1_per100=3.0` before `keep_bonus`) |
| 6 | Stuck-position monitoring (`>6 h`, `>12 h`, `max_held_h`) in `status.md` | Implemented | `polybot/lp.py` (`status.json`), `polybot/service.py` (`_phase2_lines`, `_h20_v2_lines`), `polybot-health` |
| 7 | Eviction prioritization: `< $1/$100/d` (`< $0.19/market`) leaves first | Implemented | `polybot/lp.py` (`SnapStore.rank` no bonus `< $1`; `apply_rebalance` sorts `to_exit_open` asc) |

---

## 3. Structural Utilization Ceiling & Metric Definition

- **Utilization is strictly `AvgQ / target_cap`** (NOT `AvgQ / $150`!). On a `$100` budget, `target_cap` averages `~$74–$92` (4–5 quality markets passing `$3/$100/d`).
- **Evaluation window (`>= 12 h`):** The PREREG gate `Util >= 70%` is evaluated strictly over a **`>= 12 h` window** (`>= 24` consecutive 30-min windows — full 24 h in Stage A, 48–72 h in Stage B; **never** judged on a 1 h slice). The 1 h threshold (`util_alert_h = 1.0`) applies **only** to the operational diagnostic warning in `polybot-health` and does not fail or stop the run.
- **Honest structural ceiling:** `~75–80%` of `target_cap`, because `max_spread_c = 3.0 c` intentionally pauses quoting during overnight 4–6 c spread widenings (~15–20% of window-hours). Target gate `>= 70%` sits cleanly below the structural ceiling while catching any real slot-freeze regression.

---

## 4. Live Economics Stress-Test (`$100` Budget, Honest M1 x `1.23x` Paid)

Empirical honest M1 density on `$100` budget with `admission = $3/$100/d`:
- Honest model M1 per `$100` active: **`$5.26 – $6.22 / $100 / day`** (`$3.1 – $3.6 / day` on `$55 – $70` active).
- Paid M1 at verified **`1.23x`** (`VPS D=2`, 3 full UTC days): **`$6.47 – $7.65 / $100 / day`** (`$3.8 – $4.5 / day`).

**Pure Stress-Test (assuming NEGATIVE live trading PnL — zero maker profit credited):**

| Assumed Live Trading PnL (`/$100/day`) | Paid M1 (`1.23x`, `/$100/day`) | Stress Live Net (`/$100/day`) | Stress Live Net (`$/day` on `$60–$70` active) | Verdict |
|---|---:|---:|---:|---|
| **`-$2.00`** | `$6.47 – $7.65` | **`+$4.47 – +$5.65`** | **`+$2.7 – +$3.9 / day`** | Profitable |
| **`-$3.00`** | `$6.47 – $7.65` | **`+$3.47 – +$4.65`** | **`+$2.1 – +$3.2 / day`** | Profitable |
| **`-$4.00`** | `$6.47 – $7.65` | **`+$2.47 – +$3.65`** | **`+$1.5 – +$2.5 / day`** | Still profitable |
| `-$6.50` (break-even floor) | `$6.47 – $7.65` | `~$0.00 – +$1.15` | `~$0.0 – +$0.8 / day` | Break-even |

**Realistic Live Canary `$100` expectation (with `-1.0..-1.5 c` live queue drag on Adaptive D fills):**
- **Expected Live Net:** **`+$2.5 – +$4.6 / day`** (`+$3.7 – +$6.7 / $100 / day`), i.e. `~$75–$135/month` on `$100` Canary before scaling to `$150`.

---

## 5. Pre-Registered Gates & Failure Classification

### Stage A — 24 h VPS Paper Gate (`LP_PHASE=22`, `POLYBOT_MODE=paper`, `$100` budget)

| # | Criterion | Pass Threshold | Failure Class |
|---|---|---|---|
| 1 | Utilization `AvgQ / target_cap` **(over window `>= 12 h`)** | `>= 70%` (`>= 24` windows = `>= 12 h`; never judged on 1 h) | Capital |
| 2 | Entry markout 600 s (`sell=False`) & All 600 s + **minimum N** | `entry >= -0.5 c` (`n >= 10`), `US entry >= -0.5 c` (`n >= 5`), `all >= -1.5 c` (`n >= 15`) | Strategy |
| 3 | Max position hold time (`max_held_h`) | `<= 12.1 h` | Capital |
| 4 | Max concurrent open positions in `(выход)` | `<= 2` | Capital |
| 5 | Entries below `$3/$100/d` (`< $0.57/market`) | `0` | Capital |
| 6 | Duplicate PIDs (`flock`), bot errors, stop-loss, position | `0` dupes; `0` bot errors; no stop; `<= 2.0 N` | Ops / Strategy |

- **Explicit `EXTEND_48H` rule:** When `test_days = 1.0` (24 h) completes with 0 ops/admission/exit violations and non-toxic markout (`entry >= -0.6 c`, `all >= -1.5 c`, `util >= 68%`), the verdict returns **`EXTEND_48H`** (never false `PASS`) if **any** minimum sample size is not yet met (`entry n < 10`, `all n < 15`, or `US entry n < 5`) OR metrics are borderline (`util in [68%, 70%)` or `entry in [-0.6, -0.5) c`).
- **STRICT NO AUTO-TRANSITION TO LIVE:** When `test_days = 1.0` expires, `Service._main()` (`polybot/service.py:513-515`) cancels all quotes, marks `run.json` `completed (reason="time")`, and enters `phase="complete"` idle (`sudo polybot new-run` required). `test_days = 1.0` **NEVER** switches mode, never touches `POLYBOT_ALLOW_LIVE`, and never starts Stage B. Stage B starts **ONLY** after explicit manual review and manual root execution of `sudo polybot live-check` + `sudo polybot mode live` (interactive `LIVE` confirmation) + `sudo polybot new-run`.

### Stage B — 48–72 h Live Canary `$100` Gate (MANUAL START ONLY — `LP_PHASE=22`, `POLYBOT_MODE=live`, `LP_TEST_DAYS=3.0`, `LP_CAPITAL_USD=170`, `LP_STOP_LOSS_USD=15`)

| # | Criterion | Pass Threshold | Failure Class |
|---|---|---|---|
| 1 | Utilization `AvgQ / target_cap` **(over window `>= 12 h`)** | `>= 70%` | Capital |
| 2 | Entry markout 600 s (US `n >= 10` & all, live queue) | `>= -1.5 c` | Strategy |
| 3 | Max position hold time (`max_held_h`) | `<= 12.1 h` | Capital |
| 4 | Max concurrent open positions in `(выход)` | `<= 2` | Capital |
| 5 | Entries below `$3/$100/d` (`< $0.57/market`) | `0` | Capital |
| 6 | Duplicate PIDs (`flock`), bot errors, stop-loss, position | `0` dupes; `0` bot errors; no stop (`-$15`); `<= 2.0 N` | Ops / Strategy |
| 7 | Real wallet delta & `paid / honest_M1` | `wallet >= $0` AND `paid / M1 >= 0.6x` | Strategy |

### Mandatory Failure Separation Rule
- **Strategy failure (`fail_class = strategy`):** Markout `< threshold` or `wallet < $0` / stop-loss while `Util >= 70%` and slot checks pass → **Close H20 passive LP permanently**, pivot to Plan B (deterministic METAR `M_obs > hi` / intra-event `Sum YES != 1.00` arbitrage).
- **Capital-management failure (`fail_class = capital`):** `Util < 70%`, `(выход) > 2`, `max_held_h > 12.1 h`, or admission violation while markout & per-dollar M1 are healthy → Diagnose and fix the capital/slot bug without discarding Adaptive D.
- **Dual failure (`fail_class = dual`):** Both strategy AND capital failed → **Close H20 permanently**, do not iterate further.

---

## 6. Deployment Sequence (Reference Only — Execute ONLY After PREREG Approval & PR Merge)

1. Approve this PREREG → open PR from `h20-v2` → merge to `main`.
2. On VPS (Stage A — 24 h paper on `$100`):
   - `sudo polybot update`
   - Ensure `/etc/polybot/env` has `LP_PHASE=22`, `POLYBOT_MODE=paper`, `POLYBOT_ALLOW_LIVE=no`, and remove any stale `LP_QUOTE_BUDGET_USD` / `LP_CAPITAL_USD` / `LP_TEST_DAYS` overrides from Phase 21.
   - `sudo polybot new-run` (fresh ~1 h weather warm-up, then 24 h paper).
3. After Stage A PASS → Stage B (Live Canary `$100`, 72 h):
   - `sudo polybot live-check`
   - Set `LP_TEST_DAYS=3.0`, `LP_CAPITAL_USD=170`, `LP_STOP_LOSS_USD=15` in `/etc/polybot/env`
   - `sudo polybot mode live && sudo polybot new-run`

---

## 7. Addendum v2.1 (2026-12-25) — First 24 h Paper Audit & `max_share` Cascade Fix

First Stage A 24 h paper run (`2026-12-24 10:12 UTC -> 2026-12-25 10:12 UTC`, commit `de0583172c`, Christmas Eve/Day) completed cleanly (`0` errors, `0` dup PIDs, `0` auto-live, `max_held_h=12.0 h`, `max_exiting_open=1`, `0` admission violations, `Net=+$5.83/$100/d`, `entry_mk600=+0.36 c`, `US=+1.50 c`) with formal verdict **`EXTEND_48H: n<10/15/5 (entry=4, all=7, US=2), util=68.8%`**.

Forensic audit of all 25 rebalances revealed a bug in `polybot/lp.py:allocate()`: when 2–4 markets passed admission, `max_share=0.40` was mathematically infeasible and entered a `k=1` ban cascade, collapsing 2–4 good markets into **1 worst market** on **7/25 hours** (and banning #1 on 2 more hours, discarding `36%` of predicted M1 and halving fill count).

**v2.1 patch (`h20-v2-1-max-share-fix`):**
1. `allocate()` preserves the best multi-market fallback whenever a `k=1` ban cascade cannot satisfy `max_share` (never collapsing 2–4 markets into 1 worst market; genuine outliers with feasible alternatives are still banned).
2. `PHASE22`: `max_share = 0.60` (each `k=1` market risks only `$19` capital with `$4` stop) and `test_days = 2.0` (48 h extended Stage A paper on post-Christmas liquidity).
3. `service.render_status()`: uses actual `run["test_days"] * 24` for Stage A verdict window (`48 h`).

