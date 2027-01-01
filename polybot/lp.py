"""Liquidity-rewards test (research/07_new_niches.md, H10).

Quotes the best bid and the best ask of a few "stable" rewarded markets at the reward minimum size and
measures the three numbers historical data cannot give:
  (a) the REWARD actually paid, against the M1 prediction for the very quotes that rested;
  (b) the markout of our fills 60 s (and 600 s) later;
  (c) our fill rate, contracts per market-day.

Both sides are post-only limit BUYs (YES at the best bid, NO at 1 - best ask), so no inventory is
needed to quote. Net position YES - NO is capped at 3N; balanced YES+NO pairs are merged back to USDC.

  python -m polybot lp-select                      choose markets (public data), writes LP_DIR/markets.json
  python -m polybot lp-paper                       same loop on live public data, fills simulated
                                                   from the public tape (we are first in the queue)
  python -m polybot lp-live --i-understand-live    real orders; needs keys in .env
  python -m polybot lp-phase1 [paper]              phase 1 criteria (48 h paper run)
  python -m polybot lp-earnings                    fetch the actual REWARD per market for each test day
  python -m polybot lp-report [live|paper]         criteria verdict from the journal

NOT run against the exchange in the development environment (no trading keys there).
"""
import asyncio
import bisect
import collections
import concurrent.futures
import dataclasses
import gzip
import itertools
import json
import math
import os
import re
import sys
import time
import urllib.parse
import urllib.request

CLOB = "https://clob.polymarket.com"
GAMMA = "https://gamma-api.polymarket.com"
DATA = "https://data-api.polymarket.com"


@dataclasses.dataclass
class LPConfig:
    lp_dir: str = "journal/lp"
    markets_min: int = 5
    markets_max: int = 8
    capital_usd: float = 200.0         # wallet balance the test may use
    quote_budget_usd: float = 100.0    # resting quotes; the rest is reserve for inventory and unmerged pairs
    max_min_size: float = 20.0         # only markets whose rewards_min_size (our quote size N) is at most this
    pos_limit_mult: float = 3.0        # |YES - NO| <= 3N
    stop_loss_usd: float = 50.0        # mark-to-market loss (rewards excluded) that stops the test; with equity_stop
                                       #   also the loss of the wallet (rewards included once paid)
    mtm_stop_usd: float = 0.0          # > 0 (phase 8): the mark-to-market stop (rewards excluded) at this loss instead;
                                       #   stop_loss_usd then is the wallet's stop only (real money, rewards included)
    poll_s: float = 5.0
    sample_s: float = 60.0
    window_s: float = 1800.0           # phase 1: summary written to the journal every 30 minutes
    fills_every_s: float = 15.0        # paper: how often the public tape is polled for fills
    select_snapshots: int = 48         # selection (PREREG_LP_PHASE1B): 48 book snapshots 30 minutes apart = one day,
    select_gap_s: float = 1800.0       # median M1 per market; a snapshot where we cannot quote counts as 0
    min_comp_levels: float = 3.0       # hard filter: median competitor price levels in the reward zone >= 3
    max_share: float = 0.4             # selection: no market may carry more than this share of predicted M1
    test_days: float = 7.0
    min_age_days: float = 7.0          # H10N: markets younger than a week carried the November loss
    min_days_left: float = 14.0
    mid_lo: float = 0.15
    mid_hi: float = 0.85
    # success criteria (research/07_new_niches.md, section 8)
    reward_ratio_min: float = 0.6      # actual REWARD / M1 prediction for the same quotes
    markout60_min_c: float = -2.1      # cents per contract; break-even at 0.6 x M1 in the worst observed week
    fill_rate_max: float = 30.0        # contracts per market-day; the backtest's worst case (first in queue)
    # H10 closure rule (PREREG_LP_PHASE1B): portfolio M1 in hours 24-48 per $100 of quote capital
    m1_per_100_min: float = 10.0
    # phase 2 (research/PREREG_PHASE2.md): the portfolio is re-selected every rebalance_h hours from the book
    # snapshots of the last lookback_h hours; markets leave the portfolio through an exit (reduce-only quotes,
    # then a taker order). phase = 1 keeps the one-off selection of phases 1 / 1B.
    phase: int = 1
    lookback_h: float = 24.0           # warm-up and selection window
    snapshot_gap_s: float = 1800.0     # snapshots of every rewarded market's book, 30 minutes apart
    rebalance_h: float = 3.0
    kmax: int = 1                      # quote size up to kmax x rewards_min_size, allocated step by step
    exclude_categories: str = ""       # fee categories never quoted (comma-separated feeType values)
    min_hours_left: float = 0.0        # never select a market this close to its endDate
    exit_at_end: int = 0               # 1: exit by endDate (reduce from exit_reduce_h, close by exit_flatten_h before it);
                                       # 0: no endDate exit (weather trades its measured day after endDate)
    exit_reduce_h: float = 1.0         # last hour before endDate: only the side that reduces the position is quoted
    exit_window_h: float = 1.0         # a market leaving the portfolio has this long to exit through quotes
    exit_flatten_h: float = 0.25       # then (or this close to endDate) the rest is closed by a taker order
    dust_shares: float = 5.0           # positions below this are left alone (the exchange's minimum order)
    merge_min_shares: float = 0.0      # > 0: YES + NO pairs are merged from this many on (0: from N, the quote size);
                                       # live 26 Nov: pairs just below N locked the whole wallet (USDC $3.29 left)
    reserve_counts_pairs: int = 0      # 1: unmerged pairs count toward the reserve like the net position
    # phase 4 (26 Nov, after the live loss): safety of the live path
    sell_to_reduce: int = 0            # 1: the side that reduces the position SELLs the token held (post-only) instead of
                                       # buying the other one, and the taker close is a market SELL of exact shares:
                                       # no YES + NO pairs, no merges (they need a relayer key), cash comes back at once
    liquidate_on_stop: int = 0         # 1: the loss stop also closes every position by taker orders (retried every
                                       # flatten_retry_s, at most liquidate_max_h), not only cancels the quotes
    liquidate_max_h: float = 2.0
    market_loss_usd: float = 0.0       # > 0: a market whose own PnL (marked to mid) falls below -this is closed by taker
                                       # and blocked for the rest of the run
    markout_kill_usd: float = 0.0      # > 0: a market whose fills lost this much at the 600 s markout is closed and blocked
    vol_risk_usd: float = 0.0          # > 0: a side may grow the position only while vol_k sigma of the mid over an hour
    vol_k: float = 2.0                 #   costs at most vol_risk_usd on the position after a fill of N
    vol_floor: float = 0.01            #   sigma below this counts as this (price units per hour)
    fill_cooldown_s: float = 0.0       # > 0: after a fill, that side is not quoted again for this long while it would grow
                                       # the position (an informed sweep fills us once, not again and again)
    equity_stop: int = 0               # 1 (live): the loss stop also uses the wallet equity (USDC + on-chain positions at
                                       # mid), read every equity_every_s, so a wrong internal position cannot hide a loss
    equity_every_s: float = 600.0
    wx_local_stop_h: float = -1.0      # >= 0: weather markets are not quoted from this local hour of their measured day on
                                       # (the outcome is being observed: informed flow); -1 = off
    # H11 (research/PREREG_H11.md): fair value of weather markets from METARs and forecast runs (polybot/wxfair.py)
    fv_on: int = 0                     # 1: quotes follow the fair value
    fv_one: float = 0.05               #   |fair - mid| >= this: only the side the model favours is quoted
    fv_pull: float = 0.20              #   |fair - mid| >= this: nothing is quoted, a position against the model is closed
    fv_refresh_s: float = 300.0        #   METARs and forecasts are fetched this often
    fv_require: int = 1                #   1: a weather market without a fair value (no data) is not quoted
    weather_only: int = 0              # 1: only markets polybot.wxfair can value are selected
    # phase 6 (28 Nov, research/PREREG_PHASE6.md): the early window and the city lists
    wx_window_on: int = 0              # 1: weather markets are quoted only from wx_window_start_h to wx_window_end_h local
    wx_window_start_h: float = -72.0   #   hours of their measured day (before it: negative); the backtest found the
    wx_window_end_h: float = -36.0     #   fewest informed fills that early
    wx_cities_allow: str = ""          # comma-separated city slugs of polybot.wxfair (e.g. "denver,istanbul"); empty = all
    wx_cities_block: str = ""          # comma-separated city slugs never quoted
    wx_kinds: str = ""                 # "highest", "lowest" or both (comma-separated); empty = both
    event_markets_max: int = 1         # markets of one event (a city's day: its temperature buckets) in the portfolio;
                                       #   0 = no limit (the backtest of phase 6 quotes every bucket)
    event_loss_usd: float = 0.0        # > 0: when the markets of one event lost this much together (marked to mid,
                                       #   retired ones included), all of them are closed and blocked
    # phase 6 safety (audit of 28 Nov, research/PREREG_PHASE6.md): no taker close into a thin book, no limit on a
    # one-sided book's mid; the defaults leave phases 1-5 as they were
    narrow_spread: float = 1.0         # a book (of the other orders) is narrow when its spread is at most this; the
                                       #   market, event and stop limits and the markout kill count only narrow books
    taker_floor: float = 1.0           # a taker close never sells below the reference price minus this (never buys
                                       #   above it plus this); reference = mean narrow-book mid of the last ref_window_s
    ref_window_s: float = 1800.0       #   (else the last narrow-book mid; never narrow: no taker close)
    # phase 7 (29 Nov, research/PREREG_PHASE7.md): weather markets live only 35-45 h before their measured day, so the
    # selection cannot wait for 24 h of history
    fresh_select: int = 0              # 1: candidates are the markets eligible in the LATEST snapshot (not the window's
                                       #   first), new rewarded markets get their metadata at once
    keep_bonus: float = 1.0            # M1 multiplier of the markets already in the target when re-selecting (> 1:
                                       #   fewer markets leave and come back between two re-selections)
    # phase 8 (1 Dec, research/PREREG_PHASE8.md): small live
    min_rate_usd: float = 0.0          # a market is selected only with a reward of at least this many dollars a day
    pos_hard_mult: float = 0.0         # > 0: |YES - NO| may not reach more than this x N even if every order cancelled in
    inflight_s: float = 180.0          #   the last inflight_s and every resting order fill (phase 7 paper: 2.4 N after
                                       #   re-priced orders filled late); a quote that could break it waits
    live_sell_test: int = 0            # 1: live-check also buys 5 shares and sells them back by the bot's taker close
    hold_until_h: float = 1e9          # weather: a position the taker cannot close keeps its sell quote up to this
                                       #   local hour of its measured day; from then on no quotes (taker tries above the
                                       #   floor go on) and what is left is held to resolution
    inv_reduce_h: float = 0.0          # a position held this long: only the reducing side is quoted (0 = off)
    inv_flatten_h: float = 0.0         # a position held this long is closed by a taker order (0 = off)
    flatten_retry_s: float = 60.0      # after a taker close that did not fill, the next try waits this long (the quotes
                                       # are cancelled before each try and would otherwise never rest)
    exit_improve_ticks: int = 0        # phase 3: quotes that reduce a position sit this many ticks inside the spread
                                       # (first in the queue), never crossing; 0 = join the best price
    reduce_improve_always: int = 0     # 1: also while not exiting / aged, the reducing side is improved (when |pos| >=
                                       # dust) and quoted even outside the reward zone
    inv_fifo: int = 0                  # 1: position age by lots (oldest contract first); only lots older than
                                       # inv_flatten_h are closed by a taker; 0: age since |pos| last was below dust
    exit_mid_lo: float = 0.10          # phase 2: the mid leaving [exit_mid_lo, exit_mid_hi] (the outcome becoming
    exit_mid_hi: float = 0.90          # clear before resolution) starts the market's exit
    pos_limit_usd: float = 1e9         # per market: the position may not grow beyond this many dollars
    snapshots_keep_h: float = 30.0     # snapshot files older than this are deleted
    paper_lifetime: int = 0            # phase 3: paper fills an order by the trades of its whole lifetime (PaperExec)
    related_filter: int = 0            # phase 3: events whose titles share >= 2 rare words (related_groups) count as
                                       # one event, so the portfolio holds one market of them
    flow_filter: int = 0               # phase 3: selection uses the public taker flow of the lookback (flow_stats)
    flow_one_sided: float = 0.80       #   share of contracts bought YES above this or below 1 - this: left out
    flow_min_opp60: float = 0.75       #   share of contracts followed by an opposite trade within 60 min below: left out
    flow_size_mult: float = 1.0        #   N <= this x the smaller side's contracts per 30 min (k is cut to fit)
    flow_top: int = 60                 #   the tape is fetched for this many best candidates (M1 per dollar at k = 1)
    # H13 (3 Dec, research/PREREG_H13.md): rewards on markets with little flow, not weather
    paper_queue: int = 0               # 1: a paper order stands in the queue behind the displayed size at its price and
                                       #   better (PaperExec queue=1); 0: first in the queue (phases 1-8); 2 (H13 v2):
                                       #   behind the displayed size of the latest book at every trade (PaperExec)
    size_floor: float = 0.0            # quote size at least this many contracts, whatever the reward's minimum size
    skip_topics: str = ""              # comma-separated categories of market_category() never selected
    min_quotable: float = 0.0          # selected only if quotable in at least this share of the window's snapshots
    flow_charge_c: float = 0.0         # > 0: the ranking charges this many cents per contract a quote at the back of
                                       #   the touch would have got a day (back_flow over the window) against the M1
    control_phase: int = 0             # > 0 (paper): the service also runs this phase in POLYBOT_DATA/paper-control,
                                       #   with the queue model, as the control arm of research/PREREG_H13.md
    # H13 v2 (4 Dec, research/PREREG_H13_V2.md): only markets with flow a quote at the back of the touch can get
    min_trades_day: float = 0.0        # > 0: taker trades a day inside the reward zone over the window, at least
    min_side_trades: int = 0           #   and at least this many buys of YES and as many sales over the window
    min_back_flow: float = 0.0         # > 0: back-of-queue contracts a day (back_flow) per $ of quote capital, at least
    # H13 v3 (5 Dec, research/PREREG_H13_V3.md): steady flow, not a one-day spike
    min_days_active: int = 0           # > 0: at least min_trades_day taker trades (any price) on each of this many days
                                       #   before the selection (a full tape page that does not reach a day passes it)
    # H18 (9 Dec, research/PREREG_H18.md): quiet-flow diversified liquidity rewards
    max_trades_day: float = 0.0        # > 0: exclude markets with more taker trades/day over quiet_lookback_d
    max_price_range: float = 0.0       # > 0: exclude markets whose YES price range (max - min) over quiet_lookback_d exceeds this
    quiet_lookback_d: float = 7.0      # lookback window in days for the quiet-flow filter
    max_market_cap: float = 0.0        # > 0: exclude markets whose k=1 quote capital exceeds this USD cap
    rank_min_age_days: float = 0.0     # > 0: min market age (days) enforced in rank() so snapshot format stays compatible
    # H20 (15 Dec, research/PREREG_H20.md): deep quoting + flip-to-maker on Phase 8 weather markets
    quote_depth_ticks: int = 0         # ticks behind best bid/ask (0 = join touch; H20-D1 = 1, H20-D2 = 2)
    max_spread_c: float = 0.0          # > 0: only select/quote markets with book spread <= this many cents (H20: 3.0)
    exit_at_entry_ticks: int = 0       # > 0: when |pos| >= dust_shares, quote ONLY post-only SELL at entry + this many ticks
    reserve_free_cash_guard: int = 0   # 1: allocate free cash per flat market instead of freezing all markets at exposure >= reserve
    http_rotate_reqs: int = 5000       # LiveExec: rotate HTTP/2 client before hitting Cloudflare's 10,000 stream limit
    http_rotate_s: float = 5400.0      # LiveExec: also rotate HTTP/2 client after this many seconds
    # H20 v1.2 (20 Dec): live race/PnL fixes, 2-tier smart exit, anti-tilt, concurrent open-position cap
    exit_entry_max_h: float = 0.0      # > 0: max hours to hold static entry+1 before switching to touch maker
    exit_entry_max_adverse_c: float = 0.0  # > 0: max adverse mid move (c) before switching to touch maker
    block_after_taker_loss: int = 0    # 1: block market for rest of run after any losing taker close
    max_open_pos_markets: int = 0      # > 0: pause new quotes on flat markets while >= N markets hold >= dust
    adopt_up_delay_s: float = 0.0      # > 0: defer upward wallet adoption while orders were recently active
    adopt_resync_checks: int = 0       # > 0: resync persistent wallet < tracked after this many agreeing checks
    adopt_resync_s: float = 180.0      # minimum span (s) across consecutive checks before persistent resync
    adopt_cash_neutral: int = 1        # 1: adjust cash on upward adopt / large resync so MTM never fabricates PnL
    # H20 v2 (24 Dec, research/PREREG_H20_V2.md): Adaptive D + 7-point slot/capital management checklist
    adaptive_depth: int = 0            # 1: spread <= 1c -> D=2, 2-3c -> D=1, > max_spread_c skip
    min_pred_m1_per100: float = 0.0    # > 0: admission control floor ($ per $100 quote cap a day; H20 v2: 3.0)
    evict_pred_m1_per100: float = 0.0  # > 0: weak-slot priority eviction ceiling ($ per $100/day; H20 v2: 1.0)
    open_pos_min_frac: float = 0.0     # > 0: positions < this * N (dust) do not consume max_open / max_exiting slots
    max_exiting_open: int = 0          # > 0: cap concurrent exiting markets holding an open position (H20 v2: 2)
    instant_retire_flat: int = 0       # 1: flat exits never hold an exiting slot and retire immediately once flat
    util_alert_min: float = 0.70       # utilization AvgQ/target floor for health alert
    util_alert_h: float = 1.0          # continuous hours below util_alert_min before health alert


# phase 2 settings (research/PREREG_PHASE2.md, user's decisions of 20 November); LP_* variables still override them
PHASE2 = {"quote_budget_usd": 300.0, "capital_usd": 500.0, "stop_loss_usd": 100.0, "markets_min": 1, "markets_max": 40,
          "max_min_size": 200.0, "min_age_days": 0.0, "min_days_left": 0.0, "kmax": 5, "min_hours_left": 1.0,
          "exclude_categories": "economics_fees,finance_prices_fees,mentions_fees,culture_fees",
          "pos_limit_usd": 50.0, "fills_every_s": 30.0, "test_days": 2.0,
          # exit rule (user, 20 Nov: no position into resolution, out within an hour): a position is never held
          # longer than 1 h (reduce-only quotes after 30 min, a taker order at 1 h); markets leave on rebalance,
          # reward removal or the mid leaving [0.10, 0.90]
          "exit_at_end": 0, "inv_reduce_h": 0.5, "inv_flatten_h": 1.0}


# phase 3 (research/PREREG_PHASE3.md, user's decisions of 22-23 November): the phase 2 loop with the new exit rules
# (reducing quotes one tick inside the spread, also before the position ages; position age by FIFO lots, only
# lots older than 1 h are closed by taker), the corrected paper fill model, and the live capital of $300
PHASE3 = {"exit_improve_ticks": 1, "reduce_improve_always": 1, "inv_fifo": 1, "paper_lifetime": 1,
          "capital_usd": 300.0, "quote_budget_usd": 200.0, "stop_loss_usd": 60.0, "merge_min_shares": 5.0,
          "reserve_counts_pairs": 1}
# phase 4 (26 Nov, after the live loss of 25-26 Nov): the phase 3 rules plus the safety of the live path; the
# adverse-selection settings are set from research/lp_phase3_report.md (weather study)
# phase 5 = phase 4 with the risk lessons of the phase 4 paper run (27-28 Nov: the three blocked markets held 40-61
# contracts when they jumped; two of them were not weather): weather only, the position at most N, market loss $4.
# Backtest 12-25 Nov: +$9.06 per $100 a day against +$6.69 for phase 4. The H11 fair value (fv_on) is NOT on: its
# held-out stage 2a failed (research/PREREG_H11.md); LP_FV_ON=1 turns it on for H11 experiments.
PHASE5 = {"weather_only": 1, "pos_limit_mult": 1.0, "market_loss_usd": 4.0}
# phase 6 = phase 5 quoted only early (72-36 h before the local measured day) in the cities that kept their result out
# of sample (research/STATUS_2026-11-28.md; the backtest covers "highest" markets only)
PHASE6 = {"wx_window_on": 1, "wx_window_start_h": -72.0, "wx_window_end_h": -36.0,
          "wx_cities_allow": "denver,istanbul,moscow,taipei", "wx_cities_block": "seoul,tokyo,helsinki,paris,wellington",
          "wx_kinds": "highest", "event_markets_max": 0, "event_loss_usd": 8.0,
          "narrow_spread": 0.10, "taker_floor": 0.10, "ref_window_s": 1800.0, "hold_until_h": 0.0}
# phase 7 = phase 6 (safety, all buckets, event limit) quoted from a market's creation to 24 h before its local
# measured day, in every city, only markets with a reward now (research/PREREG_PHASE7.md): the selection takes fresh
# markets (the latest snapshot, a 1 h window, every 30 min), ranked by M1 per dollar = the reward pool x our share
PHASE7 = {"wx_window_start_h": -72.0, "wx_window_end_h": -24.0, "wx_cities_allow": "", "wx_cities_block": "",
          "fresh_select": 1, "lookback_h": 1.0, "rebalance_h": 0.5, "min_comp_levels": 0.0, "keep_bonus": 1.25}
# phase 8 = phase 7 live and small (research/PREREG_PHASE8.md, user's terms of 30 Nov): quotes $150, capital $200,
# stop $30, markets with a reward of $10 a day or more, 72 h; the position bound counts orders that may fill late
PHASE8 = {"quote_budget_usd": 150.0, "capital_usd": 200.0, "stop_loss_usd": 30.0, "min_rate_usd": 10.0, "test_days": 3.0,
          "pos_hard_mult": 2.0, "inflight_s": 180.0, "live_sell_test": 1,
          # user, 2 Dec: the $30 stop is on the wallet (real money, rewards included once paid); the mark-to-market
          # without the rewards (the strategy's income) stops at $45, a backstop if the wallet cannot be read
          "mtm_stop_usd": 45.0}
# H13 (research/PREREG_H13.md, user's approval of 3 Dec): rewards on persistent markets of other categories than
# weather, sports and crypto; the daily selection charges each market for its flow at the back of the queue; quotes of
# max(min size, 20) at the touch; a position is closed by maker quotes (taker only by the market / event block and the
# stop); paper fills with the queue model; the phase 8 weather rules run beside it as the control arm.
# research/H13_STRATEGIES.md: out of sample (19-23 Nov) $13-17 of M1 and -$3 of trading per $100 a day.
PHASE13 = {"weather_only": 0, "wx_window_on": 0, "wx_cities_allow": "", "wx_cities_block": "", "wx_kinds": "",
           "wx_local_stop_h": -1.0, "fresh_select": 0, "keep_bonus": 1.0, "min_comp_levels": 0.0, "min_rate_usd": 0.0,
           "lookback_h": 24.0, "rebalance_h": 24.0, "snapshot_gap_s": 1800.0, "exclude_categories": "",
           "skip_topics": "weather,sports,crypto", "min_quotable": 0.8, "flow_charge_c": 1.0, "flow_top": 60,
           "size_floor": 20.0, "kmax": 1, "event_markets_max": 1, "max_share": 0.4, "mid_lo": 0.10, "mid_hi": 0.90,
           "min_hours_left": 24.0, "exit_at_end": 1, "inv_reduce_h": 0.0, "inv_flatten_h": 0.0, "exit_window_h": 24.0,
           "market_loss_usd": 6.0, "event_loss_usd": 8.0, "paper_queue": 1, "control_phase": 8}
# H13 v2 (research/PREREG_H13_V2.md, 4 Dec): the H13 test quoted markets nobody trades (0-2 trades a day) or with
# 300-1000+ contracts queued at the touch: 0 fills in its first 5.6 h of quoting, the trading half of H13 untested.
# Phase 14 selects among markets with at least 20 taker trades a day inside the reward zone, both sides, and at least
# 0.5 back-of-queue contracts a day per $ of quotes (19-23 Nov out of sample: net +$13.74, trading -$2.77, 726 contracts per $100 a day).
# Paper fills use the rule that reproduced live (queue=2: the latest displayed size is in front at every trade); the
# control arm uses it too. A new run reuses the snapshots of the archived one (deploy/bin/polybot new-run): no warm-up.
PHASE14 = {"min_trades_day": 20.0, "min_side_trades": 3, "min_back_flow": 0.5, "flow_top": 200, "paper_queue": 2}
# H13 v3 (research/PREREG_H13_V3.md, 5 Dec): phase 14 got 3 fills in its first 15 h: 4 of its 6 markets had 22-48 trades
# on the day before the selection and 0-8 on each of the 6 days before it (news spikes; after the selection 0-11 trades
# in 15 h), and the flow charge of the ranking prefers the markets that barely pass. Phase 15 also wants 20 trades on
# each of the 2 days before the selection and 2 back-of-queue contracts a day per $ (about 15 fills a day for $150 at
# least), and 48 h to the market's end (it lives to the next selection and its exit window).
PHASE15 = {"min_days_active": 2, "min_back_flow": 2.0, "min_hours_left": 48.0}
# H18 (9 Dec, research/PREREG_H18.md): quiet-flow diversified liquidity rewards. Inverts H13 v2/v3's flow floor:
# excludes busy/volatile markets (<= 15 trades/day, <= 15c range over 7d), caps market size <= $35 and share <= 25%,
# keeps 1x N position limit, $4 market stop, $25 wallet stop on $150 quote budget, no control arm B.
PHASE16 = {"min_trades_day": 0.0, "min_side_trades": 0, "min_back_flow": 0.0, "min_days_active": 0,
           "control_phase": 0,
           "max_trades_day": 15.0, "max_price_range": 0.15, "quiet_lookback_d": 7.0,
           "flow_charge_c": 1.0, "flow_top": 200,
           "rank_min_age_days": 3.0, "min_hours_left": 72.0, "min_rate_usd": 5.0, "min_quotable": 0.75,
           "rebalance_h": 6.0, "keep_bonus": 1.25, "related_filter": 1,
           "quote_budget_usd": 150.0, "capital_usd": 175.0, "stop_loss_usd": 25.0, "mtm_stop_usd": 35.0,
           "max_share": 0.25, "max_market_cap": 35.0, "markets_max": 10,
           "pos_limit_mult": 1.0, "pos_hard_mult": 1.5,
           "market_loss_usd": 4.0, "event_loss_usd": 6.0, "exit_window_h": 12.0,
           "paper_queue": 2, "test_days": 3.0}
# H18 v2 (11 Dec, research/PREREG_H18_V2.md): relax the two filters that starved phase 16 of pools
# (max_price_range 15c -> 25c, max_share 25% -> 35%, max_trades_day 15 -> 25); 48 h paper test.
PHASE17 = {"max_share": 0.35, "max_price_range": 0.25, "max_trades_day": 25.0, "test_days": 2.0}
# H18 v3 (12 Dec, research/PREREG_H18_V3.md): fix capital utilization by dropping zero-competitor
# "flickering" markets whose spreads widen past 2*v and pull quotes (avg $110 of $136-$145 in phase 17);
# keep phase 17 pool bounds ($150 quotes, max_share 35%, 48 h paper test) with min_quotable=0.90 and min_comp_levels=2.0.
PHASE18 = {"min_quotable": 0.90, "min_comp_levels": 2.0}
# H20 (15 Dec, research/PREREG_H20.md; v1.1 hotfix 17 Dec; v1.2 Option A live fixes 21 Dec): deep quoting +
# static flip-to-maker (12 h entry + 1 tick) on Phase 8 weather markets. Branch A (phase 20, default): D = 1 tick
# behind touch, 1-4 c spread filter, min_comp_levels=2.0, min_quotable=0.9, rebalance every 2 h (keep_bonus=1.5),
# max 3 concurrent open-position markets, anti-tilt block after losing taker close (keeping proven $4 market_loss /
# $3 markout_kill / 12 h static entry+1 verified on 17-20 Dec tapes), cash-neutral & race-safe _adopt, SELL cancel
# loop fix + 15 s balance backoff, free-cash reserve guard, price-time priority paper queue=3, 48 h paired paper
# alongside Branch B (phase 21: H20-D2).
PHASE20 = {
    "quote_depth_ticks": 1, "max_spread_c": 4.0, "exit_at_entry_ticks": 1,
    "exit_entry_max_h": 0.0, "exit_entry_max_adverse_c": 0.0,
    "min_comp_levels": 2.0, "min_quotable": 0.9,
    "rebalance_h": 2.0, "keep_bonus": 1.5,
    "inv_reduce_h": 0.0, "inv_flatten_h": 12.0, "exit_window_h": 12.0,
    "market_loss_usd": 4.0, "markout_kill_usd": 3.0, "block_after_taker_loss": 1,
    "max_open_pos_markets": 3,
    "adopt_up_delay_s": 120.0, "adopt_resync_checks": 3, "adopt_resync_s": 180.0,
    "quote_budget_usd": 150.0, "capital_usd": 175.0, "stop_loss_usd": 25.0, "mtm_stop_usd": 35.0,
    "pos_limit_mult": 1.0, "pos_hard_mult": 2.0, "inflight_s": 60.0,
    "reserve_free_cash_guard": 1, "paper_queue": 3, "test_days": 2.0,
    "control_phase": 21,
}
# H20 Branch B (paper control arm): identical to PHASE20 except D = 2 ticks behind touch (ranked by M1(D=2)).
PHASE21 = {"quote_depth_ticks": 2, "control_phase": 0}
# H20 v2 (24 Dec, research/PREREG_H20_V2.md; v2.1 25 Dec): Adaptive D (sp<=1c -> D=2, 2-3c -> D=1, >=4c skip) +
# 7-point slot and capital management checklist on $100 quote budget (representative for $100 Live Canary).
# Eviction stays 12 h (4-6 h rejected by simulation). v2.1 fixes allocate() max_share cascade (never collapse 2-4
# markets into 1 worst), sets max_share=0.60 (each k=1 market is only $19 capital with $4 stop), and runs 48 h paper.
PHASE22 = {
    "adaptive_depth": 1, "quote_depth_ticks": 1, "max_spread_c": 3.0,
    "rebalance_h": 1.0, "keep_bonus": 1.5, "max_share": 0.60,
    "inv_flatten_h": 12.0, "exit_window_h": 12.0,
    "min_pred_m1_per100": 3.0, "evict_pred_m1_per100": 1.0,
    "open_pos_min_frac": 0.5, "max_open_pos_markets": 3,
    "max_exiting_open": 2, "instant_retire_flat": 1,
    "util_alert_min": 0.70, "util_alert_h": 1.0,
    "quote_budget_usd": 100.0, "capital_usd": 120.0,
    "stop_loss_usd": 15.0, "mtm_stop_usd": 20.0,
    "test_days": 2.0, "control_phase": 0,
}
# Phase 23 (1 Jan 2027, research/PREREG_PHASE23.md): "Unthrottled US-only D=1" (Variant B).
# Inherits ALL 7 slot/capital management fixes from PHASE22 while restricting to the 11 US weather stations
# (where entry markout remained positive across Dec 17-30), relaxing max_spread_c=4.0 c, event_markets_max=2,
# admission=$2/$100/day, budget=$150 (7 slots), and tightening pos_hard_mult=1.0 to cap single-market drift.
US_WX_CITIES = "atlanta,austin,chicago,dallas,denver,houston,los-angeles,miami,nyc,san-francisco,seattle"
PHASE23 = {
    "wx_cities_allow": US_WX_CITIES,
    "adaptive_depth": 0, "quote_depth_ticks": 1, "max_spread_c": 4.0,
    "event_markets_max": 2,
    "min_pred_m1_per100": 2.0,
    "pos_hard_mult": 1.0,
    "quote_budget_usd": 150.0, "capital_usd": 175.0,
    "stop_loss_usd": 15.0, "mtm_stop_usd": 25.0,
    "markets_max": 7,
    "test_days": 2.0, "control_phase": 0,
}
PHASE4 = {"sell_to_reduce": 1, "liquidate_on_stop": 1, "equity_stop": 1, "equity_every_s": 60.0,
          "market_loss_usd": 6.0, "markout_kill_usd": 3.0, "vol_risk_usd": 4.0, "vol_k": 2.0,
          "fill_cooldown_s": 300.0,
          # research/lp_phase3_report.md: quotes inside the spread lost 4.6 c per contract live (the phase 3 tick-better
          # exits): every quote joins the touch; weather is not quoted on its measured day (local midnight on)
          "exit_improve_ticks": 0, "reduce_improve_always": 0, "wx_local_stop_h": 0.0, "kmax": 1,
          "inv_reduce_h": 1.0, "inv_flatten_h": 2.0}


def from_env(phase=None) -> LPConfig:
    """Settings from LP_* environment variables. The phase (argument, else LP_PHASE, else 20) picks the defaults:
    phase N starts from PHASE2..PHASE8, then either PHASE13..PHASE18 (phases 13..18) or PHASE20..PHASE21 (weather H20).
    A resumed run keeps the phase it started with (polybot/service.py)."""
    c = LPConfig()
    c.phase = int(phase or os.environ.get("LP_PHASE") or 20)
    if c.phase >= 2:
        for k, v in PHASE2.items():
            setattr(c, k, v)
    if c.phase >= 3:
        for k, v in PHASE3.items():
            setattr(c, k, v)
    if c.phase >= 4:
        for k, v in PHASE4.items():
            setattr(c, k, v)
    if c.phase >= 5:
        for k, v in PHASE5.items():
            setattr(c, k, v)
    if c.phase >= 6:
        for k, v in PHASE6.items():
            setattr(c, k, v)
    if c.phase >= 7:
        for k, v in PHASE7.items():
            setattr(c, k, v)
    if c.phase >= 8:
        for k, v in PHASE8.items():
            setattr(c, k, v)
    if 13 <= c.phase < 20:
        for k, v in PHASE13.items():
            setattr(c, k, v)
    if 14 <= c.phase < 20:
        for k, v in PHASE14.items():
            setattr(c, k, v)
    if 15 <= c.phase < 20:
        for k, v in PHASE15.items():
            setattr(c, k, v)
    if 16 <= c.phase < 20:
        for k, v in PHASE16.items():
            setattr(c, k, v)
    if 17 <= c.phase < 20:
        for k, v in PHASE17.items():
            setattr(c, k, v)
    if 18 <= c.phase < 20:
        for k, v in PHASE18.items():
            setattr(c, k, v)
    if c.phase >= 20:
        for k, v in PHASE20.items():
            setattr(c, k, v)
    if c.phase == 21:
        for k, v in PHASE21.items():
            setattr(c, k, v)
    if c.phase >= 22:
        for k, v in PHASE22.items():
            setattr(c, k, v)
    if c.phase >= 23:
        for k, v in PHASE23.items():
            setattr(c, k, v)
    for f in dataclasses.fields(c):
        raw = os.environ.get("LP_" + f.name.upper())
        if raw is not None and f.name != "phase":
            setattr(c, f.name, type(getattr(c, f.name))(raw))
    return c


def phase3_config(**kw) -> LPConfig:
    """LPConfig with the phase 3 settings (no environment), for tests and research tools."""
    c = phase2_config(phase=3)
    for k, v in PHASE3.items():
        setattr(c, k, v)
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def phase4_config(**kw) -> LPConfig:
    """LPConfig with the phase 4 settings (phase 3 + the safety of the live path), for tests and research tools."""
    c = phase3_config(phase=4)
    for k, v in PHASE4.items():
        setattr(c, k, v)
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def phase5_config(**kw) -> LPConfig:
    """LPConfig with the phase 5 settings (phase 4 + H11 fair value), for tests and research tools."""
    c = phase4_config(phase=5)
    for k, v in PHASE5.items():
        setattr(c, k, v)
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def phase6_config(**kw) -> LPConfig:
    """LPConfig with the phase 6 settings (phase 5 + early window + city lists), for tests and research tools."""
    c = phase5_config(phase=6)
    for k, v in PHASE6.items():
        setattr(c, k, v)
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def phase7_config(**kw) -> LPConfig:
    """LPConfig with the phase 7 settings (phase 6 + fresh selection, every city, quoted to -24 h)."""
    c = phase6_config(phase=7)
    for k, v in PHASE7.items():
        setattr(c, k, v)
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def phase8_config(**kw) -> LPConfig:
    """LPConfig with the phase 8 settings (phase 7, small live sizes, reward of $10 a day or more, position bound)."""
    c = phase7_config(phase=8)
    for k, v in PHASE8.items():
        setattr(c, k, v)
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def phase13_config(**kw) -> LPConfig:
    """LPConfig with the H13 settings (phase 8 + PHASE13), for tests and research tools."""
    c = phase8_config(phase=13)
    for k, v in PHASE13.items():
        setattr(c, k, v)
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def phase15_config(**kw) -> LPConfig:
    """LPConfig with the H13 v3 settings (phase 14 + PHASE15), for tests and research tools."""
    c = phase14_config(phase=15)
    for k, v in PHASE15.items():
        setattr(c, k, v)
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def phase16_config(**kw) -> LPConfig:
    """LPConfig with the H18 settings (phase 15 + PHASE16), for tests and research tools."""
    c = phase15_config(phase=16)
    for k, v in PHASE16.items():
        setattr(c, k, v)
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def phase17_config(**kw) -> LPConfig:
    """LPConfig with the H18 v2 settings (phase 16 + PHASE17), for tests and research tools."""
    c = phase16_config(phase=17)
    for k, v in PHASE17.items():
        setattr(c, k, v)
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def phase18_config(**kw) -> LPConfig:
    """LPConfig with the H18 v3 settings (phase 17 + PHASE18), for tests and research tools."""
    c = phase17_config(phase=18)
    for k, v in PHASE18.items():
        setattr(c, k, v)
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def phase20_config(**kw) -> LPConfig:
    """LPConfig with the H20-D1 settings (phase 8 weather + PHASE20), for tests and research tools."""
    c = phase8_config(phase=20)
    for k, v in PHASE20.items():
        setattr(c, k, v)
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def phase21_config(**kw) -> LPConfig:
    """LPConfig with the H20-D2 control arm settings (phase 20 + PHASE21), for tests and research tools."""
    c = phase20_config(phase=21)
    for k, v in PHASE21.items():
        setattr(c, k, v)
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def phase22_config(**kw) -> LPConfig:
    """LPConfig with the H20 v2 settings (phase 20 + PHASE22 Adaptive D & 7-point slot checklist)."""
    c = phase20_config(phase=22)
    for k, v in PHASE22.items():
        setattr(c, k, v)
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def phase23_config(**kw) -> LPConfig:
    """LPConfig with the Phase 23 settings (phase 22 + PHASE23 US-only D=1, sp<=4c, ev_max=2, adm=$2, $150)."""
    c = phase22_config(phase=23)
    for k, v in PHASE23.items():
        setattr(c, k, v)
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def phase14_config(**kw) -> LPConfig:
    """LPConfig with the H13 v2 settings (phase 13 + PHASE14), for tests and research tools."""
    c = phase13_config(phase=14)
    for k, v in PHASE14.items():
        setattr(c, k, v)
    for k, v in kw.items():
        setattr(c, k, v)
    return c


# H13: market categories by keywords of the question and the event title (research/tools/cat_collect.py, the same
# rules as the study of research/H13_STRATEGIES.md); the first match wins, else "other"
CATEGORIES = [
    ("weather", r"temperature|precipitation|rainfall|snowfall|hurricane|weather"),
    ("crypto", r"bitcoin|\bbtc\b|ethereum|\beth\b|solana|\bxrp\b|crypto|\bfdv\b|airdrop|memecoin|doge|token launch"),
    ("sports", r" vs\.? |\bnba\b|\bnfl\b|\bnhl\b|\bmlb\b|\bufc\b|premier league|champions league|la liga|serie a|"
               r"bundesliga|world cup|super bowl|grand prix|\bf1\b|tennis|\batp\b|\bwta\b|open championship|"
               r"stanley cup|finals|playoffs|mvp|heisman|ballon|\bo/u\b|spread:|win the 20|relegated|top scorer|"
               r"cricket|\bipl\b|boxing|esports|counter-strike|league of legends|dota"),
    ("economy", r"\bfed\b|interest rate|\bcpi\b|inflation|\bgdp\b|unemployment|recession|s&p|nasdaq|dow jones|"
                r"\bipo\b|earnings|stock|price of gold|gold price|oil price|crude|treasury|tariff|market cap"),
    ("culture", r"tweet|\bpost\b.*\bx\b|spotify|billboard|box office|movie|oscar|grammy|youtube|tiktok|mrbeast|"
                r"album|song|netflix|time person|google search|app store"),
    ("politics", r"election|president|trump|senate|house|governor|prime minister|parliament|minister|nominee|"
                 r"party|vote|ceasefire|war\b|ukraine|russia|israel|iran|china|tariff|supreme court|congress|"
                 r"mayor|chancellor|impeach|pope|nato|putin|zelensky|xi jinping|meeting|deal|sanction"),
]
_CATEGORY_RX = [(name, re.compile(rx)) for name, rx in CATEGORIES]


def market_category(text):
    """Category of a market from its question and event title: weather, crypto, sports, economy, culture, politics
    or other."""
    t = (text or "").lower()
    return next((name for name, rx in _CATEGORY_RX if rx.search(t)), "other")


def wx_allowed(cfg, question, now):
    """Phase 6 market filter: (allowed, reason). A weather market must be of an allowed city and kind; with the early
    window, `window` tells where `now` is: "before", "in" or "after" (None when the window is off)."""
    from . import wxfair
    p = wxfair.parse_market(question or "", now)
    if p is None:
        return (not (cfg.wx_cities_allow or cfg.wx_kinds or cfg.wx_window_on)), "not weather", None
    allow = {x.strip() for x in cfg.wx_cities_allow.split(",") if x.strip()}
    block = {x.strip() for x in cfg.wx_cities_block.split(",") if x.strip()}
    kinds = {x.strip() for x in cfg.wx_kinds.split(",") if x.strip()}
    if (allow and p["city"] not in allow) or p["city"] in block:
        return False, f"city {p['city']} not allowed", None
    if kinds and p["kind"] not in kinds:
        return False, f"{p['kind']} markets not allowed", None
    if not cfg.wx_window_on:
        return True, "", None
    h = wx_local_hours(question, now)
    if h is None:
        return False, "no local time", None
    where = "before" if h < cfg.wx_window_start_h else "after" if h >= cfg.wx_window_end_h else "in"
    return True, "", where


def phase2_config(**kw) -> LPConfig:
    """LPConfig with the phase 2 settings (no environment), for tests and research tools."""
    c = LPConfig(phase=2)
    for k, v in PHASE2.items():
        setattr(c, k, v)
    for k, v in kw.items():
        setattr(c, k, v)
    return c


# --------------------------------------------------------------------------------------------------
# classification A (research/PREREG_H10N.md); must stay identical to research/tools/h10_groups.py

NEWS = re.compile(
    r"nvidia|jensen|ian buck|rene haas|kimberly powell|anthropic|openai|\bgpt\b|chatgpt|gemini|claude|fable|muse|"
    r"databricks|ai lab|ai model|arena|livebench|humanity.s last exam|iran|israel|netanyahu|russia|ukraine|"
    r"zelenskyy|hormuz|bab el-mandeb|ukmto|ceasefire|military|\bxi\b|takaichi|syria|out as|leave the trump|"
    r"impeach|arrested|nomination odds|chief of staff|next premier|minister|next israeli government|witkoff|"
    r"trump speak|searched person|mecca agreement", re.I)
STABLE_FIRST = re.compile(r"\bposts? from|\bposts \d|tweets|interest rate|repo rate|monetary policy rate|free app", re.I)


def topic_news(q: str) -> bool:
    return bool(NEWS.search(q or "")) and not STABLE_FIRST.search(q or "")


# --------------------------------------------------------------------------------------------------
# official reward scoring (Polymarket liquidity rewards) and the M1 prediction

def order_score(v_c: float, dist_c: float) -> float:
    """S(v, s) = ((v - s) / v)^2 inside the max spread v (cents), 0 outside."""
    return ((v_c - dist_c) / v_c) ** 2 if 0 <= dist_c < v_c else 0.0


def side_score(levels, mid, v_c, min_size, side) -> float:
    tot = 0.0
    for p, s in levels:
        if s + 1e-9 < min_size:
            continue
        tot += order_score(v_c, ((mid - p) if side == "bid" else (p - mid)) * 100) * s
    return tot


def without_mine(levels, mine: dict):
    """Book levels with our own resting size removed (mine: {price: size})."""
    out = []
    for p, s in levels:
        left = s - mine.get(round(p, 4), 0.0)
        if left > 1e-9:
            out.append((p, left))
    return out


def m1_fraction(bids, asks, my_bid, my_ask, size, v_c, min_size) -> float:
    """Predicted share of the market's pool for our quotes at this instant.

    bids / asks: YES book of the OTHER orders (ours removed), best first. my_bid / my_ask: YES prices
    of our orders or None. Competition = (Q_bid + Q_ask) / 2 of the other orders, an upper bound on
    their summed Q_min (research/07, H10). Two-sided rule: with the midpoint in [0.10, 0.90] a single
    side scores one third; outside that range both sides are required.
    """
    best_b = max([b[0] for b in bids[:1]] + ([my_bid] if my_bid is not None else []), default=None)
    best_a = min([a[0] for a in asks[:1]] + ([my_ask] if my_ask is not None else []), default=None)
    if best_b is None or best_a is None or size + 1e-9 < min_size:
        return 0.0
    mid = (best_b + best_a) / 2
    qb = order_score(v_c, (mid - my_bid) * 100) * size if my_bid is not None else 0.0
    qa = order_score(v_c, (my_ask - mid) * 100) * size if my_ask is not None else 0.0
    mine = max(min(qb, qa), max(qb, qa) / 3) if 0.10 <= mid <= 0.90 else min(qb, qa)
    if mine <= 0:
        return 0.0
    comp = (side_score(bids, mid, v_c, min_size, "bid") + side_score(asks, mid, v_c, min_size, "ask")) / 2
    return mine / (comp + mine)


# weather markets ("highest temperature in <city> ... on <Month> <day>?"): the city's time zone, so the bot knows when
# the measured day starts there (phase 4, wx_local_stop_h)
WX_TZ = {
    "amsterdam": "Europe/Amsterdam", "ankara": "Europe/Istanbul", "athens": "Europe/Athens", "atlanta": "America/New_York",
    "auckland": "Pacific/Auckland", "austin": "America/Chicago", "bangkok": "Asia/Bangkok", "barcelona": "Europe/Madrid",
    "beijing": "Asia/Shanghai", "berlin": "Europe/Berlin", "bogota": "America/Bogota", "boston": "America/New_York",
    "buenos aires": "America/Argentina/Buenos_Aires", "busan": "Asia/Seoul", "cairo": "Africa/Cairo",
    "calgary": "America/Edmonton", "cape town": "Africa/Johannesburg", "chengdu": "Asia/Shanghai",
    "chicago": "America/Chicago", "chongqing": "Asia/Shanghai", "copenhagen": "Europe/Copenhagen",
    "dallas": "America/Chicago", "delhi": "Asia/Kolkata", "denver": "America/Denver", "doha": "Asia/Qatar",
    "dubai": "Asia/Dubai", "dublin": "Europe/Dublin", "guangzhou": "Asia/Shanghai", "hanoi": "Asia/Bangkok",
    "helsinki": "Europe/Helsinki", "ho chi minh city": "Asia/Ho_Chi_Minh", "hong kong": "Asia/Hong_Kong",
    "houston": "America/Chicago", "istanbul": "Europe/Istanbul", "jakarta": "Asia/Jakarta", "jeddah": "Asia/Riyadh",
    "johannesburg": "Africa/Johannesburg", "karachi": "Asia/Karachi", "kuala lumpur": "Asia/Kuala_Lumpur",
    "kyiv": "Europe/Kyiv", "lagos": "Africa/Lagos", "las vegas": "America/Los_Angeles", "lima": "America/Lima",
    "lisbon": "Europe/Lisbon", "london": "Europe/London", "los angeles": "America/Los_Angeles",
    "lucknow": "Asia/Kolkata", "madrid": "Europe/Madrid", "manila": "Asia/Manila", "melbourne": "Australia/Melbourne",
    "mexico city": "America/Mexico_City", "miami": "America/New_York", "milan": "Europe/Rome",
    "minneapolis": "America/Chicago", "montreal": "America/Toronto", "moscow": "Europe/Moscow", "mumbai": "Asia/Kolkata",
    "munich": "Europe/Berlin", "nairobi": "Africa/Nairobi", "new delhi": "Asia/Kolkata", "new york": "America/New_York",
    "new york city": "America/New_York", "nyc": "America/New_York", "osaka": "Asia/Tokyo", "oslo": "Europe/Oslo",
    "panama city": "America/Panama", "paris": "Europe/Paris", "philadelphia": "America/New_York",
    "phoenix": "America/Phoenix", "prague": "Europe/Prague", "qingdao": "Asia/Shanghai", "riyadh": "Asia/Riyadh",
    "rome": "Europe/Rome", "san francisco": "America/Los_Angeles", "santiago": "America/Santiago",
    "sao paulo": "America/Sao_Paulo", "seattle": "America/Los_Angeles", "seoul": "Asia/Seoul",
    "shanghai": "Asia/Shanghai", "shenzhen": "Asia/Shanghai", "singapore": "Asia/Singapore",
    "stockholm": "Europe/Stockholm", "sydney": "Australia/Sydney", "taipei": "Asia/Taipei", "tel aviv": "Asia/Jerusalem",
    "tokyo": "Asia/Tokyo", "toronto": "America/Toronto", "vancouver": "America/Vancouver", "vienna": "Europe/Vienna",
    "warsaw": "Europe/Warsaw", "washington": "America/New_York", "washington dc": "America/New_York",
    "wellington": "Pacific/Auckland", "wuhan": "Asia/Shanghai", "zurich": "Europe/Zurich",
}
_WX_RE = re.compile(r"(?:highest|lowest) temperature in (.+?) (?:be|on) .*?on ([A-Z][a-z]+) (\d{1,2})\b")
_MONTHS = {m: i for i, m in enumerate(("January", "February", "March", "April", "May", "June", "July", "August",
                                         "September", "October", "November", "December"), 1)}


def wx_local_hours(question, now):
    """Hours since local midnight of the measured day of a weather market at `now` (negative before the day starts),
    or None when the question is not a known city's daily temperature market."""
    m = _WX_RE.search(question or "")
    if not m or m.group(2) not in _MONTHS:
        return None
    city = m.group(1).split(" (")[0].strip().lower()
    tz = WX_TZ.get(city)
    if tz is None:
        return None
    try:
        import datetime
        import zoneinfo
        z = zoneinfo.ZoneInfo(tz)
    except Exception:
        return None
    local = datetime.datetime.fromtimestamp(now, z)
    month, day = _MONTHS[m.group(2)], int(m.group(3))
    year = local.year + (1 if month < local.month - 6 else -1 if month > local.month + 6 else 0)
    start = datetime.datetime(year, month, day, tzinfo=z)
    return (local - start).total_seconds() / 3600


def p6_before(cfg, q, now):
    return bool(cfg.wx_window_on) and wx_allowed(cfg, q, now)[2] == "before"


def _wx_market(q):
    from . import wxfair
    return wxfair.parse_market(q) is not None


def targets(bids, asks, tick, v_c, pos, cap, depth_ticks=0, max_spread_c=0.0, adaptive_depth=0):
    """YES prices of our bid and ask (None = no order): join the best prices of the other orders (or sit
    depth_ticks behind the touch when depth_ticks > 0; when adaptive_depth=1, sit 2 ticks behind on 1 c spreads
    and 1 tick behind on 2-3 c spreads), optionally reject books wider than max_spread_c cents,
    stay strictly inside the reward zone around the book mid, and withdraw the side that pushes |YES - NO| beyond cap."""
    if not bids or not asks:
        return None, None
    b, a = bids[0][0], asks[0][0]
    if a - b < tick - 1e-9:
        return None, None
    sp_c = (a - b) * 100.0
    if max_spread_c > 0 and sp_c > max_spread_c + 1e-9:
        return None, None
    eff_depth = (2 if sp_c <= 1.0 + 1e-9 else 1) if adaptive_depth else depth_ticks
    mid = (b + a) / 2
    my_b = round(b - eff_depth * tick, 6)
    my_a = round(a + eff_depth * tick, 6)
    if my_b < tick - 1e-9 or my_a > 1 - tick + 1e-9:
        return None, None
    if (mid - my_b) * 100 >= v_c or (my_a - mid) * 100 >= v_c:
        return None, None
    return (my_b if pos < cap - 1e-9 else None), (my_a if pos > -cap + 1e-9 else None)


def crosses(trade, bid, ask):
    """Does a public taker trade (outcome_index, side, price) trade through our YES bid / ask?
    Returns "bid", "ask" or None. Uses 1e-4 tolerance so Polymarket /v2/trades USDC division jitter
    (e.g. 0.6699999196 -> 0.3300000804 vs bid 0.33) still matches exact-cent touch orders."""
    oi, side, px = trade
    buy_yes, y = (side == "B", px) if oi == 0 else (side != "B", 1 - px)
    if buy_yes and ask is not None and y >= ask - 1e-4:
        return "ask"
    if not buy_yes and bid is not None and y <= bid + 1e-4:
        return "bid"
    return None


# --------------------------------------------------------------------------------------------------
# public data

def _req(url, body=None, timeout=30):
    for i in range(5):
        try:
            hdr = {"User-Agent": "polybot-lp/1.0", "Accept-Encoding": "gzip"}
            data = None
            if body is not None:
                hdr["Content-Type"] = "application/json"; data = json.dumps(body).encode()
            with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=hdr), timeout=timeout) as r:
                raw = r.read()
                return json.loads(gzip.decompress(raw) if raw[:2] == b"\x1f\x8b" else raw)
        except Exception:
            if i == 4:
                raise
            time.sleep(2 ** i)


def rewards_config():
    out, cur = {}, None
    while True:
        d = _req(f"{CLOB}/rewards/markets/current?" + urllib.parse.urlencode({"next_cursor": cur} if cur else {}))
        for r in d.get("data") or []:
            out[r["condition_id"]] = {"rate": float(r.get("total_daily_rate") or 0), "v": float(r["rewards_max_spread"]),
                                      "min": float(r["rewards_min_size"])}
        cur = d.get("next_cursor")
        if not cur or cur == "LTE=" or not d.get("data"):
            return out


def books(tokens):
    """{token: (bids best-first, asks best-first, tick)}"""
    out = {}
    tokens = list(tokens)
    for i in range(0, len(tokens), 100):
        for b in _req(f"{CLOB}/books", [{"token_id": t} for t in tokens[i:i + 100]]):
            out[b["asset_id"]] = (sorted(((float(x["price"]), float(x["size"])) for x in b["bids"]), reverse=True),
                                  sorted((float(x["price"]), float(x["size"])) for x in b["asks"]),
                                  float(b.get("tick_size") or 0.01))
    return out


def gamma_markets(conds):
    out = {}
    conds = list(conds)
    for i in range(0, len(conds), 40):
        q = urllib.parse.urlencode([("condition_ids", c) for c in conds[i:i + 40]] + [("limit", 40)])
        for m in _req(f"{GAMMA}/markets?" + q):
            out[m["conditionId"]] = m
    return out


def taker_trades(cond, limit=200):
    d = _req(f"{DATA}/v2/trades?" + urllib.parse.urlencode({"condition": cond, "taker_only": "true", "limit": limit}))
    return [(r["timestamp"], r["outcome_index"], r["side"][0], float(r["price"]), float(r["size"]),
             f"{r.get('transaction_hash')}:{r['outcome_index']}:{r['price']}:{r['size']}") for r in d.get("data") or []]


def _ts(iso):
    return time.mktime(time.strptime(iso[:19].replace("T", " "), "%Y-%m-%d %H:%M:%S")) - time.timezone


# --------------------------------------------------------------------------------------------------
# market selection (research/PREREG_LP_PHASE1B.md)

class SelectionStopped(Exception):
    """Raised by the sleep function given to select() when the service stops; the snapshots taken so far are on
    disk and the next start continues the same selection."""


def comp_levels(bids, asks, mid, v_c, min_size) -> int:
    """Competitors in the reward zone: price levels of other orders within v cents of the midpoint that carry at
    least rewards_min_size, both sides together. The same measure as comp_levels in the test loop."""
    n = sum(1 for p, z in bids if 0 <= (mid - p) * 100 < v_c and z + 1e-9 >= min_size)
    return n + sum(1 for p, z in asks if 0 <= (p - mid) * 100 < v_c and z + 1e-9 >= min_size)


def _rows(cand, rw, bk, cfg):
    """Quote, M1 prediction, competitor levels and capital per candidate market for one book snapshot. Markets
    where we cannot quote (no reward, best prices outside the zone, mid outside [mid_lo, mid_hi]) are absent."""
    rows = {}
    for c, m in cand:
        tok = json.loads(m["clobTokenIds"])[0]
        if tok not in bk or c not in rw:
            continue
        bids, asks, tick = bk[tok]
        r = rw[c]
        bid, ask = targets(bids, asks, tick, r["v"], 0.0, 1.0, cfg.quote_depth_ticks, cfg.max_spread_c)
        if bid is None or ask is None:
            continue
        mid = (bids[0][0] + asks[0][0]) / 2
        if not cfg.mid_lo <= mid <= cfg.mid_hi:
            continue
        n = r["min"]
        frac = m1_fraction(bids, asks, bid, ask, n, r["v"], r["min"])
        rows[c] = {"cond": c, "q": m.get("question"), "yes": tok, "no": json.loads(m["clobTokenIds"])[1],
                   "event": str((m.get("events") or [{}])[0].get("id") or c), "N": n, "v": r["v"], "min": r["min"],
                   "rate": r["rate"], "tick": tick, "mid": mid, "m1_usd_day": r["rate"] * frac,
                   "comp_levels": comp_levels(bids, asks, mid, r["v"], r["min"]),
                   "quote_cap": n * (bid + 1 - ask), "neg_risk": bool(m.get("negRisk")), "end": m["endDate"]}
    return rows


def median(vals):
    v = sorted(vals)
    n = len(v)
    return 0.0 if not n else v[n // 2] if n % 2 else (v[n // 2 - 1] + v[n // 2]) / 2


def choose(rows, cfg):
    """Greedy by M1 per dollar of quote capital, one market per event, within markets_max and the quote
    budget; then, while one market carries more than max_share of the predicted M1, drop it and refill."""
    banned = set()
    while True:
        out, events, cap = [], set(), 0.0
        for x in sorted(rows, key=lambda x: -x["m1_usd_day"] / x["quote_cap"]):
            if x["cond"] in banned or x["event"] in events or x["m1_usd_day"] <= 0:
                continue
            if len(out) >= cfg.markets_max or cap + x["quote_cap"] > cfg.quote_budget_usd:
                continue
            out.append(x); events.add(x["event"]); cap += x["quote_cap"]
        tot = sum(x["m1_usd_day"] for x in out)
        top = max(out, key=lambda x: x["m1_usd_day"], default=None)
        if top is None or tot <= 0 or top["m1_usd_day"] / tot <= cfg.max_share or len(out) < 2:
            return out
        banned.add(top["cond"])


def _candidates(meta, cfg, now):
    """Stable (classification A), active, at least min_age_days old, at least min_days_left to go, not a game."""
    cand = []
    for c, m in meta.items():
        q = m.get("question") or ""
        if topic_news(q) or not m.get("active") or m.get("closed") or not m.get("acceptingOrders") or not m.get("clobTokenIds"):
            continue
        born = m.get("createdAt") or m.get("startDate")
        if not born or not m.get("endDate") or now - _ts(born) < cfg.min_age_days * 86400 or _ts(m["endDate"]) - now < cfg.min_days_left * 86400:
            continue
        if m.get("gameStartTime"):
            continue
        cand.append((c, {"question": q, "clobTokenIds": m["clobTokenIds"], "endDate": m["endDate"],
                         "negRisk": bool(m.get("negRisk")), "events": [{"id": (m.get("events") or [{}])[0].get("id")}]}))
    return cand


_SNAP_FIELDS = ("m1_usd_day", "comp_levels", "mid", "N", "v", "min", "rate", "tick", "quote_cap")


def select(cfg: LPConfig, now=None, log=print, sleep=time.sleep, clock=time.time,
           rewards_fn=None, gamma_fn=None, books_fn=None):
    """Market selection over one day (research/PREREG_LP_PHASE1B.md).

    The candidate set is fixed at the first snapshot. Then select_snapshots book snapshots are taken
    select_gap_s apart; each snapshot re-reads the reward config, so a market whose reward is removed, whose
    best prices leave the reward zone or whose mid leaves [mid_lo, mid_hi] counts as M1 = 0 and 0 competitor
    levels there. Per market: M1 = median over all snapshots, competitor levels = median over all snapshots.
    Hard filter: median competitor levels >= min_comp_levels. Then choose(): M1 per dollar, one market per
    event, quote budget, no market above max_share of the predicted M1.

    Every snapshot is appended to <lp_dir>/selection/snapshots.jsonl, so a restart (update, reboot) continues
    the selection instead of starting the day again. sleep() may raise SelectionStopped."""
    rewards_fn, gamma_fn, books_fn = rewards_fn or rewards_config, gamma_fn or gamma_markets, books_fn or books
    n_snap = max(1, cfg.select_snapshots)
    sdir = os.path.join(cfg.lp_dir, "selection")
    os.makedirs(sdir, exist_ok=True)
    cpath, spath = os.path.join(sdir, "candidates.json"), os.path.join(sdir, "snapshots.jsonl")
    rewarded = lambda: {c: r for c, r in rewards_fn().items() if r["rate"] > 0 and r["min"] <= cfg.max_min_size}
    saved = None
    if os.path.exists(cpath):
        with open(cpath) as f:
            saved = json.load(f)
    if saved:
        cand = [(c, m) for c, m in saved["cand"]]
    else:
        now = now or clock()
        cand = _candidates(gamma_fn(rewarded()), cfg, now)
        with open(cpath + ".tmp", "w") as f:
            json.dump({"time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)), "cand": cand}, f)
        os.replace(cpath + ".tmp", cpath)
    snaps = []
    if os.path.exists(spath):
        with open(spath) as f:
            for line in f:
                try:
                    snaps.append(json.loads(line))
                except ValueError:
                    pass                                   # a line cut by a crash; that snapshot is taken again
    if snaps or saved:
        log(f"selection continues: {len(cand)} candidates fixed at {saved['time'] if saved else '?'}, "
            f"{len(snaps)}/{n_snap} snapshots on disk")
    else:
        log(f"selection starts: {len(cand)} candidates, {n_snap} snapshots every {cfg.select_gap_s / 60:.0f} min")
    while len(snaps) < n_snap:
        if snaps:
            wait = snaps[-1]["ts"] + cfg.select_gap_s - clock()
            if wait > 0:
                sleep(wait)
        try:
            rw = rewarded()
            live = [(c, m) for c, m in cand if c in rw]
            rows = _rows(live, rw, books_fn([json.loads(m["clobTokenIds"])[0] for _, m in live]), cfg)
        except SelectionStopped:
            raise
        except Exception as e:                              # the public API failed even after retries
            log(f"selection snapshot failed ({e!r:.200}); next try in 5 minutes")
            sleep(min(300.0, cfg.select_gap_s))
            continue
        snap = {"k": len(snaps) + 1, "ts": clock(),
                "rows": {c: [round(x[k], 6) if isinstance(x[k], float) else x[k] for k in _SNAP_FIELDS] for c, x in rows.items()}}
        with open(spath, "a") as f:
            f.write(json.dumps(snap) + "\n")
            f.flush()
            os.fsync(f.fileno())
        snaps.append(snap)
        log(f"selection snapshot {len(snaps)}/{n_snap}: {len(rows)} markets quotable")
    # aggregate
    rows, stats = [], {}
    for c, m in cand:
        vals = [s["rows"].get(c) for s in snaps]
        seen = [v for v in vals if v]
        if not seen:
            continue
        last = dict(zip(_SNAP_FIELDS, seen[-1]))            # the latest reward parameters and quote
        m1s = [v[0] if v else 0.0 for v in vals]
        comps = [v[1] if v else 0 for v in vals]
        x = {"cond": c, "q": m.get("question"), "yes": json.loads(m["clobTokenIds"])[0], "no": json.loads(m["clobTokenIds"])[1],
             "event": str((m.get("events") or [{}])[0].get("id") or c), "N": last["N"], "v": last["v"], "min": last["min"],
             "rate": last["rate"], "tick": last["tick"], "mid": last["mid"], "quote_cap": last["quote_cap"],
             "neg_risk": bool(m.get("negRisk")), "end": m["endDate"],
             "m1_usd_day": median(m1s), "comp_levels_median": median(comps), "quotable_share": len(seen) / len(vals),
             "m1_snapshots": [round(v, 3) for v in m1s]}
        stats[c] = [(m.get("question") or "")[:90], round(x["m1_usd_day"], 3), x["comp_levels_median"], round(x["quotable_share"], 3)]
        rows.append(x)
    passed = [x for x in rows if x["comp_levels_median"] + 1e-9 >= cfg.min_comp_levels]
    out = choose(passed, cfg)
    cap = sum(x["quote_cap"] for x in out)
    tot = sum(x["m1_usd_day"] for x in out)
    span_h = (snaps[-1]["ts"] - snaps[0]["ts"]) / 3600 if snaps else 0.0
    gap_h = max((b["ts"] - a["ts"] for a, b in zip(snaps, snaps[1:])), default=0.0) / 3600
    log(f"selection over {len(snaps)} snapshots ({span_h:.1f} h, longest gap {gap_h:.1f} h): candidates quotable at least "
        f"once {len(rows)}; median competitor levels >= {cfg.min_comp_levels:g}: {len(passed)}; with median M1 > 0: "
        f"{sum(1 for x in passed if x['m1_usd_day'] > 0)}")
    log(f"selected {len(out)} markets, quote capital ${cap:.0f}, median M1 prediction ${tot:.2f}/day, "
        f"largest share {max((x['m1_usd_day'] / tot for x in out), default=0):.0%}")
    if len(out) < cfg.markets_min:
        log(f"fewer than {cfg.markets_min} markets pass the filters; the test should not start")
    with open(os.path.join(sdir, "summary.json"), "w") as f:
        json.dump({"snapshots": len(snaps), "span_h": span_h, "longest_gap_h": gap_h, "min_comp_levels": cfg.min_comp_levels,
                   "candidates_quotable": len(rows), "passed_filter": len(passed), "selected": [x["cond"] for x in out],
                   "stats": stats}, f)
    with open(os.path.join(cfg.lp_dir, "markets.json"), "w") as f:
        json.dump({"time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(clock())), "markets": out}, f, indent=1)
    return out


# --------------------------------------------------------------------------------------------------
# phase 2: rolling selection (research/PREREG_PHASE2.md). The same functions run in the bot and in the
# simulator research/tools/lp_levers.py, so the prediction and the paper test are comparable.

def evaluate(rw, book, k, mid_lo=0.15, mid_hi=0.85, size_floor=0.0, depth_ticks=0, max_spread_c=0.0,
             adaptive_depth=0):
    """(M1 $/day, competitor levels, quote capital $) of quoting max(k x rewards_min_size, size_floor) at
    depth_ticks behind the touch (or adaptive_depth) of one book snapshot, or None where we cannot quote (no reward,
    outside the zone, spread > max_spread_c, or mid outside [mid_lo, mid_hi]). rw = [rate, v, min]; book = [tick, bids, asks]."""
    rate, v, mn = rw
    if v <= 0 or mn <= 0 or rate <= 0:
        return None
    tick, bids, asks = book
    b, a = targets(bids, asks, tick, v, 0.0, 1.0, depth_ticks, max_spread_c, adaptive_depth)
    if b is None or a is None:
        return None
    mid = (bids[0][0] + asks[0][0]) / 2
    if not mid_lo <= mid <= mid_hi:
        return None
    size = max(k * mn, size_floor)
    return rate * m1_fraction(bids, asks, b, a, size, v, mn), comp_levels(bids, asks, mid, v, mn), size * (b + 1 - a)


def eligible(meta_c, now, exclude=(), topic=True, category="", min_age_days=0.0, min_hours_left=0.0):
    """Permanent filters for one market's metadata (SnapStore / research/tools/lp_scan.py format): active, not a
    game, not a news topic (classification A), fee category not excluded, old enough, far enough from its end."""
    if not meta_c or not meta_c.get("active", True) or meta_c.get("game"):
        return False
    if topic and topic_news(meta_c.get("question") or ""):
        return False
    ft = meta_c.get("fee_type") or "none"
    if (category and ft != category) or ft in exclude:
        return False
    try:
        if now - _ts(meta_c["created"]) < min_age_days * 86400 or _ts(meta_c["end"]) - now < min_hours_left * 3600:
            return False
    except Exception:
        return False
    return True


def snap_rows(rw, books_by_cond, conds, kmax, mid_lo=0.15, mid_hi=0.85, size_floor=0.0, depth_ticks=0,
              max_spread_c=0.0, adaptive_depth=0):
    """One snapshot -> {cond: [m1 at k = 1..kmax, capital at k = 1..kmax, competitor levels]} for the markets of
    `conds` we can quote there; the others are absent (M1 0, 0 competitor levels)."""
    out = {}
    for c in conds:
        r, bk = rw.get(c), books_by_cond.get(c)
        if not r or not bk:
            continue
        ev = [evaluate(r, bk, k, mid_lo, mid_hi, size_floor, depth_ticks, max_spread_c, adaptive_depth)
              for k in range(1, kmax + 1)]
        if ev[0] is None:
            continue
        out[c] = [[round(e[0], 6) for e in ev], [round(e[2], 4) for e in ev], ev[0][1]]
    return out


def allocate(rows, budget, kmax, markets_max, max_share, per_event=1):
    """Quote budget in steps of one rewards_min_size: each step goes to the option with the best marginal M1 per
    dollar (a new market at k = 1, at most per_event markets per event (0 = no limit), or one more unit on a chosen
    market, up to kmax). No
    market takes more than max_share of the budget; if one carries more than max_share of the predicted M1, its
    size is cut by one unit (dropped at k = 1) and the budget is spread again.
    rows: [{cond, event, m1_k, cap_k, ...}] -> the chosen rows with k, m1_usd_day and quote_cap at that k."""
    banned, kcap, best_fallback = set(), {}, None
    while True:
        k, events, cap = {}, collections.Counter(), 0.0
        while True:
            best = None
            for x in rows:
                c = x["cond"]
                if c in banned:
                    continue
                cur = k.get(c, 0)
                full = per_event > 0 and events[x["event"]] >= per_event
                if cur >= min(kmax, kcap.get(c, kmax)) or (cur == 0 and (full or len(k) >= markets_max)):
                    continue
                if x["cap_k"][cur] > max(budget * max_share, x["cap_k"][0]):
                    continue
                gain = x["m1_k"][cur] - (x["m1_k"][cur - 1] if cur else 0.0)
                cost = x["cap_k"][cur] - (x["cap_k"][cur - 1] if cur else 0.0)
                if gain <= 0 or cost <= 0 or cap + cost > budget:
                    continue
                if best is None or gain / cost > best[0]:
                    best = (gain / cost, c, cost, x["event"])
            if best is None:
                break
            _, c, cost, e = best
            if c not in k:
                events[e] += 1
            k[c] = k.get(c, 0) + 1; cap += cost
        out = []
        for x in rows:
            if x["cond"] in k:
                kk = k[x["cond"]]
                out.append(dict(x, k=kk, m1_usd_day=x["m1_k"][kk - 1], quote_cap=x["cap_k"][kk - 1]))
        tot = sum(x["m1_usd_day"] for x in out)
        top = max(out, key=lambda x: x["m1_usd_day"], default=None)
        if top is None or tot <= 0 or top["m1_usd_day"] / tot <= max_share:
            return out
        # Keep the most-diversified multi-market fallback so an infeasible k=1 ban cascade
        # (e.g. 2-3 available markets with max_share=0.4) never collapses into 1 worst market.
        share = top["m1_usd_day"] / tot
        if best_fallback is None or (len(out) > 1 and (
                share < best_fallback[0] - 1e-9 or (abs(share - best_fallback[0]) <= 1e-9 and tot > best_fallback[1]))):
            best_fallback = (share, tot, out)
        if len(out) < 2:
            return best_fallback[2] if best_fallback is not None else out
        if top["k"] > 1:
            kcap[top["cond"]] = top["k"] - 1
        else:
            banned.add(top["cond"])


def rank(snaps, events, kmax, comp_min, budget, markets_max, max_share, cands=None, adjust=None, per_event=1,
         min_quotable=0.0):
    """Portfolio from the snapshot rows of the selection window (snap_rows of each snapshot, oldest first).
    Per market: M1 at each k = median over all snapshots (0 where we could not quote), capital at each k = median
    over the snapshots where we could quote, competitor levels = median (0 where we could not quote).
    Kept: median competitor levels >= comp_min, median M1 at k = 1 above 0 and (H13) quotable in at least
    min_quotable of the snapshots; then allocate().
    cands: the markets considered (default: every market quotable at least once in the window).
    adjust: phase 3, rows -> rows before allocate() (the flow filter drops markets and cuts k).
    Returns (all kept rows, chosen rows)."""
    cands = sorted({c for s in snaps for c in s}) if cands is None else cands
    rows = []
    for c in cands:
        vals = [s.get(c) for s in snaps]
        seen = [v for v in vals if v]
        if not seen:
            continue
        comp = median([v[2] if v else 0 for v in vals])
        m1_k = [median([v[0][i] if v else 0.0 for v in vals]) for i in range(kmax)]
        cap_k = [median([v[1][i] for v in seen]) for i in range(kmax)]
        if comp + 1e-9 < comp_min or m1_k[0] <= 0 or len(seen) < min_quotable * len(vals) - 1e-9:
            continue
        rows.append({"cond": c, "event": events.get(c, c), "m1_usd_day": m1_k[0], "quote_cap": cap_k[0], "comp": comp,
                     "m1_k": m1_k, "cap_k": cap_k, "k": 1, "quotable_share": len(seen) / len(vals)})
    if adjust is not None:
        rows = adjust(rows)
    return rows, allocate(rows, budget, kmax, markets_max, max_share, per_event)


WORD = re.compile(r"[a-z]{4,}")


def _words(title):
    return {w[:-1] if w.endswith("s") and len(w) > 4 else w for w in WORD.findall((title or "").lower())}


def related_groups(titles, max_df=0.002, min_shared=2):
    """Phase 3: events that are one bet in substance (\"Which math problems will AI solve in 2026?\" and \"How many
    more Millennium Prize Problems will AI solve in 2026?\"). Words of 4+ letters (plural s dropped) that appear in
    at most max(2, max_df x events) titles are rare; events sharing >= min_shared rare words are linked, and linked
    events form one group. titles: {event id: title} over all rewarded events -> {event id: group id}."""
    words = {e: _words(t) for e, t in titles.items()}
    df = collections.Counter(w for ws in words.values() for w in ws)
    lim = max(2.0, max_df * len(words))
    by_word = collections.defaultdict(list)
    for e, ws in words.items():
        for w in ws:
            if df[w] <= lim:
                by_word[w].append(e)
    shared = collections.Counter()
    for es in by_word.values():
        for a, b in itertools.combinations(sorted(es), 2):
            shared[(a, b)] += 1
    parent = {e: e for e in titles}

    def find(e):
        while parent[e] != e:
            parent[e] = parent[parent[e]]
            e = parent[e]
        return e
    for (a, b), n in sorted(shared.items()):
        if n >= min_shared:
            ra, rb = find(a), find(b)
            if ra != rb:
                parent[max(ra, rb)] = min(ra, rb)
    return {e: find(e) for e in titles}


def flow_stats(trades, t0, t1, n):
    """Phase 3: the public taker flow of a market over [t0, t1). trades: taker_trades() rows. Each trade counts as
    min(size, n) contracts (what it could fill of a quote of n). Returns {trades, buy_yes_share (contracts where the
    taker bought YES or sold NO), opp60 (share of contracts followed by an opposite-direction trade within 60 min;
    only trades at least 60 min before t1 count), side_per_30m (the smaller direction's contracts per 30 min)}."""
    rows = sorted((ts, (sd == "B") == (oi == 0), float(sz)) for ts, oi, sd, px, sz, *_ in trades if t0 <= ts < t1)
    if not rows:
        return {"trades": 0, "buy_yes_share": None, "opp60": None, "side_per_30m": 0.0}
    tot = sum(min(z, n) for _, _, z in rows)
    buy = sum(min(z, n) for _, b, z in rows if b)
    ts_b = [t for t, b, _ in rows if b]
    ts_s = [t for t, b, _ in rows if not b]
    den = ok = 0.0
    for t, b, z in rows:
        if t > t1 - 3600:
            continue
        opp = ts_s if b else ts_b
        j = bisect.bisect_right(opp, t)
        den += min(z, n)
        ok += min(z, n) if j < len(opp) and opp[j] - t <= 3600 else 0.0
    return {"trades": len(rows), "buy_yes_share": buy / tot if tot else None, "opp60": ok / den if den else None,
            "side_per_30m": min(buy, tot - buy) / ((t1 - t0) / 1800)}


def back_flow(trades, entries, cond, n, t0, t1, gap_s=1800.0, sides=None):
    """H13: contracts a day a quote of n at the BACK of the touch would have got over [t0, t1) (research/tools/
    cat_net_oos.py). trades: taker_trades() rows; entries: SnapStore snapshot entries (oldest first) with the touch
    sizes ("touch": {cond: [best bid size, best ask size]}) and "q" ({cond: [rate, v, min, tick, mid]}). A trade inside
    the reward zone of the latest snapshot before it (at most gap_s + 60 s old) fills min(z - D, n) when z > D, D =
    displayed size at the touch it hits (0 when not recorded). Returns (contracts a day, trades counted, days covered);
    the newest 1000 trades only cover part of the window when the market is busy: the rate is over what they cover.
    sides: a dict that receives the trades counted by direction ({"buy": buys of YES, "sell": sales of YES})."""
    snaps = [(e["ts"], (e.get("touch") or {}).get(cond), e["q"][cond]) for e in entries if cond in (e.get("q") or {})]
    if not snaps:
        return 0.0, 0, 0.0
    sts = [x[0] for x in snaps]
    rows = [r for r in trades if t0 <= r[0] < t1]
    if len(trades) >= 1000 and rows:                    # a full page: covered only from its oldest trade on
        t0 = max(t0, min(r[0] for r in trades))
    tot, k = 0.0, 0
    for ts, oi, sd, px, sz, *_ in rows:
        i = bisect.bisect_right(sts, ts) - 1
        if i < 0 or ts - sts[i] > gap_s + 60:
            continue
        _, touch, q = snaps[i]
        buy_yes = (sd == "B") == (oi == 0)
        y = px if oi == 0 else 1 - px
        if abs(y - q[4]) > q[1] / 100 + 1e-9:
            continue
        d = float(touch[1] if buy_yes else touch[0]) if touch else 0.0
        k += 1
        if sides is not None:
            sides["buy" if buy_yes else "sell"] = sides.get("buy" if buy_yes else "sell", 0) + 1
        if sz > d:
            tot += min(sz - d, n)
    days = max(t1 - t0, 3600.0) / 86400
    return tot / days, k, days


def day_counts(trades, now, days):
    """Taker trades (any price) on each of the `days` days before `now`, newest first; None for a day the tape page does
    not reach while it is full (1000 rows: busier than the page shows)."""
    full = len(trades) >= 1000
    oldest = min((r[0] for r in trades), default=now)
    out = []
    for i in range(days):
        a, b = now - (i + 1) * 86400, now - i * 86400
        out.append(None if full and a < oldest else sum(1 for r in trades if a <= r[0] < b))
    return out


def liquid(cfg, trades_day, sides, back_per_usd, daily=None):
    """H13 v2 liquidity filter (research/PREREG_H13_V2.md): why a market is left out ("" = kept). trades_day: taker
    trades a day inside the reward zone; sides: {"buy", "sell"} counts over the window; back_per_usd: back-of-queue
    contracts a day per $ of quote capital. H13 v3 (research/PREREG_H13_V3.md): daily, day_counts() of the
    min_days_active days before the selection, each at least min_trades_day."""
    if cfg.min_days_active > 0 and daily is not None and any(n is not None and n < cfg.min_trades_day for n in daily):
        return "days " + "/".join("-" if n is None else str(n) for n in daily)
    if cfg.min_trades_day > 0 and trades_day < cfg.min_trades_day - 1e-9:
        return f"trades {trades_day:.1f}/day"
    if cfg.min_side_trades > 0 and min(sides.get("buy", 0), sides.get("sell", 0)) < cfg.min_side_trades:
        return f"one-sided {sides.get('buy', 0)}/{sides.get('sell', 0)}"
    if cfg.min_back_flow > 0 and back_per_usd < cfg.min_back_flow - 1e-9:
        return f"back-of-queue {back_per_usd:.2f}/$/day"
    return ""


def _quiet_stats(trades, now, lookback_d):
    """(trades_per_day, yes_price_range) over `lookback_d` days before `now`."""
    t0 = now - lookback_d * 86400
    win = [r for r in trades if t0 <= r[0] <= now]
    full = len(trades) >= 1000
    oldest = min((r[0] for r in trades), default=now)
    days = max((now - oldest) / 86400, 1.0 / 24.0) if (full and oldest > t0) else max(lookback_d, 1.0)
    ps = [r[3] if r[1] == 0 else (1.0 - r[3]) for r in win]
    rng = (max(ps) - min(ps)) if len(ps) >= 2 else 0.0
    return len(win) / days, rng


def quiet_check(trades, now, cfg):
    """H18 quiet-flow filter (research/PREREG_H18.md): exclude markets with too many trades/day or too wide a YES
    price range over cfg.quiet_lookback_d days. Empty string = kept."""
    if cfg.max_trades_day <= 0 and cfg.max_price_range <= 0:
        return ""
    tpd, rng = _quiet_stats(trades, now, cfg.quiet_lookback_d)
    if cfg.max_trades_day > 0 and tpd > cfg.max_trades_day + 1e-9:
        return f"busy {tpd:.1f}/day"
    if cfg.max_price_range > 0 and rng > cfg.max_price_range + 1e-9:
        return f"range {rng * 100:.1f}c"
    return ""


def flow_keep(f, n_unit, cfg):
    """Phase 3 flow filter for one market: the largest k allowed (0 = left out). n_unit: rewards_min_size."""
    if not f or not f["trades"] or f["buy_yes_share"] is None or f["opp60"] is None:
        return 0
    if not (1 - cfg.flow_one_sided <= f["buy_yes_share"] <= cfg.flow_one_sided) or f["opp60"] < cfg.flow_min_opp60:
        return 0
    return min(cfg.kmax, int(cfg.flow_size_mult * f["side_per_30m"] / n_unit + 1e-9))


def grid(entries, gap_s=1800.0, key=lambda e: e["ts"]):
    """Snapshots on the selection grid: oldest first, each at least gap_s - 10 s after the previous kept one."""
    out = []
    for e in sorted(entries, key=key):
        if not out or key(e) - key(out[-1]) >= gap_s - 10:
            out.append(e)
    return out


def meta_of(gm):
    """Metadata kept per market from a gamma market object (the lp_scan format plus the NO token)."""
    ev = (gm.get("events") or [{}])[0]
    fs = gm.get("feeSchedule") or {}
    toks = json.loads(gm["clobTokenIds"]) if gm.get("clobTokenIds") else [None, None]
    return {"question": gm.get("question"), "event": str(ev.get("id") or gm.get("conditionId")), "token": toks[0],
            "event_title": ev.get("title"),
            "no": toks[1] if len(toks) > 1 else None,
            "fee_type": gm.get("feeType") if gm.get("feesEnabled") else None,
            "fee_rate": float(fs.get("rate") or 0.0) if gm.get("feesEnabled") else 0.0,
            "rebate_rate": float(fs.get("rebateRate") or 0.0) if gm.get("feesEnabled") else 0.0,
            "created": gm.get("createdAt") or gm.get("startDate"), "end": gm.get("endDate"),
            "neg_risk": bool(gm.get("negRisk")), "game": bool(gm.get("gameStartTime")),
            "active": bool(gm.get("active")) and not gm.get("closed") and bool(gm.get("acceptingOrders"))}


def _trim(levels, mid, v_c, side):
    out = []
    for p, s in levels:
        if ((mid - p) if side == "bid" else (p - mid)) * 100 > 2 * v_c or len(out) >= 40:
            break
        out.append([p, round(s, 2)])
    return out


class SnapStore:
    """Book snapshots of every rewarded market that passes the permanent filters, every snapshot_gap_s, kept on
    disk for snapshots_keep_h (a restart loses nothing):
      <lp_dir>/snaps/rows.jsonl              per snapshot {"ts", "n_rewarded", "n_eligible", "rows": snap_rows, "q":
                                             {cond: [rate, v, min, tick, mid]}} of the quotable markets
      <lp_dir>/snaps/books_<UTC>.json.gz     the books themselves (research/tools/lp_scan.py format), for audits
      <lp_dir>/snaps/meta.json               market metadata, refreshed every 6 hours"""

    META_EVERY_S = 6 * 3600

    def __init__(self, cfg: LPConfig, log=print, clock=time.time, rewards_fn=None, books_fn=None, gamma_fn=None,
                 trades_fn=None):
        self.cfg, self.log, self.clock = cfg, log, clock
        self.rewards_fn, self.books_fn, self.gamma_fn = rewards_fn or rewards_config, books_fn or books, gamma_fn or gamma_markets
        self.trades_fn = trades_fn or (lambda c: taker_trades(c, 1000))
        self.flow = {}                                     # phase 3: flow_stats of the last rank, for the journal
        self.dir = os.path.join(cfg.lp_dir, "snaps")
        os.makedirs(self.dir, exist_ok=True)
        self.rows_path, self.meta_path = os.path.join(self.dir, "rows.jsonl"), os.path.join(self.dir, "meta.json")
        self.exclude = tuple(x.strip() for x in cfg.exclude_categories.split(",") if x.strip())
        self.entries, self.meta, self.meta_ts = [], {}, 0.0
        self.load()

    def load(self):
        if os.path.exists(self.rows_path):
            with open(self.rows_path) as f:
                for line in f:
                    try:
                        self.entries.append(json.loads(line))
                    except ValueError:
                        pass                               # a line cut by a crash
        m = None
        if os.path.exists(self.meta_path):
            try:
                with open(self.meta_path) as f:
                    m = json.load(f)
            except ValueError:
                m = None
        if m:
            self.meta, self.meta_ts = m["meta"], m["ts"]
        self.prune(self.clock())

    def prune(self, now):
        keep = now - self.cfg.snapshots_keep_h * 3600
        if self.entries and self.entries[0]["ts"] < keep:
            self.entries = [e for e in self.entries if e["ts"] >= keep]
            with open(self.rows_path + ".tmp", "w") as f:
                for e in self.entries:
                    f.write(json.dumps(e, separators=(",", ":")) + "\n")
            os.replace(self.rows_path + ".tmp", self.rows_path)
        for name in os.listdir(self.dir):
            if name.startswith("books_") and name.endswith(".json.gz"):
                try:
                    t = time.mktime(time.strptime(name[6:21], "%Y%m%dT%H%M%S")) - time.timezone
                except ValueError:
                    continue
                if t < keep:
                    os.remove(os.path.join(self.dir, name))

    def last_ts(self):
        return self.entries[-1]["ts"] if self.entries else None

    def due(self, now):
        return not self.entries or now - self.entries[-1]["ts"] >= self.cfg.snapshot_gap_s - 5

    def window(self, now):
        """Snapshots of the selection window (lookback_h before now) on the 30-minute grid."""
        return grid([e for e in self.entries if now - self.cfg.lookback_h * 3600 <= e["ts"] <= now], self.cfg.snapshot_gap_s)

    def warm(self, now):
        """Enough history to select: the window spans lookback_h less one gap and holds at least 3/4 of its
        snapshots (a long outage during the warm-up extends the warm-up)."""
        w = self.window(now)
        need = self.cfg.lookback_h * 3600 / self.cfg.snapshot_gap_s
        return bool(w) and now - w[0]["ts"] >= self.cfg.lookback_h * 3600 - self.cfg.snapshot_gap_s - 60 and len(w) >= 0.75 * need

    def take(self, now=None):
        """One snapshot now. Returns its summary entry (without rows)."""
        now = now or self.clock()
        cfg = self.cfg
        rw = {c: r for c, r in self.rewards_fn().items() if r["rate"] > 0 and r["v"] > 0 and r["min"] <= cfg.max_min_size}
        missing = [c for c in rw if c not in self.meta]
        if not self.meta or now - self.meta_ts > self.META_EVERY_S or len(missing) > 50:
            gm = self.gamma_fn(list(rw))
            self.meta, self.meta_ts = {c: meta_of(m) for c, m in gm.items()}, now
            with open(self.meta_path + ".tmp", "w") as f:
                json.dump({"ts": now, "meta": self.meta}, f)
            os.replace(self.meta_path + ".tmp", self.meta_path)
        elif missing and cfg.fresh_select:              # phase 7: a market new to the rewards, known at once
            gm = self.gamma_fn(missing)
            self.meta.update({c: meta_of(m) for c, m in gm.items()})
            with open(self.meta_path + ".tmp", "w") as f:
                json.dump({"ts": self.meta_ts, "meta": self.meta}, f)
            os.replace(self.meta_path + ".tmp", self.meta_path)
        ok = [c for c in rw if eligible(self.meta.get(c), now, self.exclude, min_age_days=cfg.min_age_days,
                                        min_hours_left=cfg.min_days_left * 24)]
        toks = {c: self.meta[c]["token"] for c in ok if self.meta[c].get("token")}
        bk = self.books_fn(list(toks.values()))
        books_c, q = {}, {}
        for c, t in toks.items():
            if t not in bk:
                continue
            bids, asks, tick = bk[t]
            if not bids or not asks:
                books_c[c] = [tick, [], []]
                continue
            mid = (bids[0][0] + asks[0][0]) / 2
            books_c[c] = [tick, _trim(bids, mid, rw[c]["v"], "bid"), _trim(asks, mid, rw[c]["v"], "ask")]
        rwl = {c: [rw[c]["rate"], rw[c]["v"], rw[c]["min"]] for c in rw}
        rows = snap_rows(rwl, books_c, ok, cfg.kmax, cfg.mid_lo, cfg.mid_hi, cfg.size_floor,
                         cfg.quote_depth_ticks, cfg.max_spread_c, cfg.adaptive_depth)
        touch = {}
        for c in rows:
            tick, bids, asks = books_c[c]
            q[c] = rwl[c] + [tick, round((bids[0][0] + asks[0][0]) / 2, 6)]
            touch[c] = [bids[0][1], asks[0][1]]         # H13: the queue at the touch (back_flow)
        stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime(now))
        path = os.path.join(self.dir, f"books_{stamp}.json.gz")
        with gzip.open(path + ".tmp", "wt") as f:
            json.dump({"ts": now, "rw": rwl, "books": books_c}, f, separators=(",", ":"))
        os.replace(path + ".tmp", path)
        entry = {"ts": now, "n_rewarded": len(rw), "n_eligible": len(ok), "rows": rows, "q": q, "elig": sorted(ok),
                 "touch": touch}
        with open(self.rows_path, "a") as f:
            f.write(json.dumps(entry, separators=(",", ":")) + "\n")
            f.flush()
            os.fsync(f.fileno())
        self.entries.append(entry)
        self.prune(now)
        w = self.window(now)
        summary = {"ts": now, "n_rewarded": len(rw), "n_eligible": len(ok), "n_quotable": len(rows)}
        with open(os.path.join(self.dir, "state.json.tmp"), "w") as f:     # for status.md during the warm-up
            json.dump(dict(summary, window=len(w), first=w[0]["ts"] if w else None, warm=self.warm(now),
                           need=int(round(self.cfg.lookback_h * 3600 / self.cfg.snapshot_gap_s))), f)
        os.replace(os.path.join(self.dir, "state.json.tmp"), os.path.join(self.dir, "state.json"))
        return summary

    def rank(self, now, keep=()):
        """Target portfolio now: rank() over the window, then the market dicts the test loop quotes (N = k x min,
        reward parameters and tick of the latest snapshot where the market was quotable). Markets closer than
        min_hours_left to their end are left out. keep: the current target (phase 7: its M1 counts keep_bonus times
        in the ranking). Returns (target markets, summary)."""
        cfg = self.cfg
        w = self.window(now)
        snaps = [e["rows"] for e in w]
        # candidates: the markets rewarded and eligible at the window's first snapshot (as in the simulator runs of
        # 20 Nov: markets new within the window, still without competitors, did worse), still eligible now.
        # Phase 7: at the latest snapshot (a weather market lives 35-45 h before its day: it is never 24 h old
        # inside the window)
        ref = (w[-1] if cfg.fresh_select else w[0]) if w else None
        first = set(ref.get("elig") or ref["rows"]) if ref else set()
        left = cfg.min_hours_left if cfg.exit_at_end else -1e6
        cands = sorted(c for c in first if eligible(self.meta.get(c), now, self.exclude,
                                                   min_age_days=cfg.rank_min_age_days, min_hours_left=left))
        skip = {x.strip() for x in cfg.skip_topics.split(",") if x.strip()}
        if skip:                                        # H13: categories never selected (weather, sports, crypto)
            def cat_of(c):
                m = self.meta.get(c) or {}
                return market_category(f"{m.get('question') or ''} {m.get('event_title') or ''}")
            cands = [c for c in cands if cat_of(c) not in skip]
        if cfg.weather_only:                            # phase 5: only markets the fair value model can value
            from . import wxfair
            cands = [c for c in cands if wxfair.parse_market((self.meta.get(c) or {}).get("question", ""), now)]
        if cfg.min_rate_usd > 0:                        # phase 8: a reward of at least min_rate_usd a day (the latest
            def rate_of(c):                             # snapshot that could quote the market)
                return next((e["q"][c][0] for e in reversed(w) if c in e["q"]), 0.0)
            cands = [c for c in cands if rate_of(c) + 1e-9 >= cfg.min_rate_usd]
        if cfg.wx_window_on or cfg.wx_cities_allow or cfg.wx_cities_block or cfg.wx_kinds:
            def p6_ok(c):                               # phase 6: allowed city and kind, and the early window is open
                q = (self.meta.get(c) or {}).get("question", "")     # at some time before the next rebalance (the
                ok, _, where = wx_allowed(cfg, q, now)               # step does not quote it before the window and
                if not ok:                                           # exits it after)
                    return False
                if where is None:
                    return True
                return where != "after" and wx_allowed(cfg, q, now + cfg.rebalance_h * 3600)[2] != "before"
            cands = [c for c in cands if p6_ok(c)]
        if cfg.wx_local_stop_h >= 0:                    # phase 4: weather markets whose measured day starts before the
            def wx_ok(c):                               # next rebalance are not selected (they would exit at once)
                h = wx_local_hours((self.meta.get(c) or {}).get("question", ""), now + cfg.rebalance_h * 3600)
                return h is None or h < cfg.wx_local_stop_h
            cands = [c for c in cands if wx_ok(c)]
        events = {c: (self.meta.get(c) or {}).get("event", c) for c in cands}
        groups_merged = 0
        if cfg.related_filter:
            titles = {}
            for c, m in self.meta.items():
                titles.setdefault(m.get("event", c), m.get("event_title") or m.get("question") or "")
            g = related_groups(titles)
            events = {c: g.get(e, e) for c, e in events.items()}
            groups_merged = len({(self.meta.get(c) or {}).get("event", c) for c in cands}) - len(set(events.values()))
        adjust = None
        if cfg.flow_filter:
            last_q = {}
            for e in w:
                last_q.update(e["q"])

            def adjust(rows):
                self.flow = {}
                best = sorted(rows, key=lambda x: -x["m1_k"][0] / max(x["cap_k"][0], 1e-9))[:cfg.flow_top]
                out = []
                for x in best:
                    c = x["cond"]
                    unit = last_q[c][2] if c in last_q else None
                    if not unit:
                        continue
                    try:
                        tr = self.trades_fn(c)
                    except Exception as e:                 # no tape: the market is left out this time
                        self.log(f"flow {c[:10]}: {e!r:.100}")
                        continue
                    t0 = now - cfg.lookback_h * 3600
                    if len(tr) >= 1000:                    # newest 1000 trades only: the window is what they cover
                        t0 = max(t0, min(r[0] for r in tr))
                    f = flow_stats(tr, t0, now, unit)
                    kc = flow_keep(f, unit, cfg)
                    self.flow[c] = dict(f, k_max=kc)
                    if kc < 1:
                        continue
                    if kc < cfg.kmax:                      # no gain beyond kc: allocate() stops there
                        x = dict(x, m1_k=x["m1_k"][:kc] + [x["m1_k"][kc - 1]] * (cfg.kmax - kc))
                    out.append(x)
                return out
        if cfg.flow_charge_c > 0:                       # H13: M1 minus the flow a quote at the back of the touch
            inner0 = adjust                             # would get, flow_charge_c cents per contract (the study's
                                                        # rule "net", research/H13_STRATEGIES.md)
            def adjust(rows):
                rows = inner0(rows) if inner0 else rows
                self.flow = {}
                best = sorted(rows, key=lambda x: -x["m1_k"][0] / max(x["cap_k"][0], 1e-9))[:cfg.flow_top]
                out = []
                t0 = now - cfg.lookback_h * 3600

                def tape(c):
                    try:
                        return self.trades_fn(c)
                    except Exception as e:                 # no tape: the market is left out this time
                        return e
                with concurrent.futures.ThreadPoolExecutor(8) as pool:   # phase 14: 200 tapes, 8 at a time
                    tapes = dict(zip([x["cond"] for x in best], pool.map(tape, [x["cond"] for x in best])))
                for x in best:
                    c = x["cond"]
                    last = next((e["q"][c] for e in reversed(w) if c in e["q"]), None)
                    if last is None:
                        continue
                    n = max(last[2], cfg.size_floor)
                    tr = tapes[c]
                    if isinstance(tr, Exception):
                        self.log(f"flow {c[:10]}: {tr!r:.100}")
                        continue
                    sides = {}
                    per_day, k, days = back_flow(tr, w, c, n, t0, now, cfg.snapshot_gap_s, sides=sides)
                    charge = cfg.flow_charge_c / 100 * per_day
                    cap1 = max(x["cap_k"][0], 1e-9)
                    daily = day_counts(tr, now, cfg.min_days_active) if cfg.min_days_active > 0 else None
                    why = liquid(cfg, k / days if days else 0.0, sides, per_day / cap1, daily)
                    if not why and cfg.max_market_cap > 0 and cap1 > cfg.max_market_cap + 1e-9:
                        why = f"cap ${cap1:.0f}"
                    if not why:
                        why = quiet_check(tr, now, cfg)
                    quiet_extra = {}
                    if cfg.max_trades_day > 0 or cfg.max_price_range > 0:
                        qtpd, qrng = _quiet_stats(tr, now, cfg.quiet_lookback_d)
                        quiet_extra = {"quiet_tpd": round(qtpd, 2), "quiet_range_c": round(qrng * 100, 1)}
                    self.flow[c] = {"back_per_day": round(per_day, 2), "trades": k, "days": round(days, 3),
                                    "charge": round(charge, 4), "m1": round(x["m1_k"][0], 4),
                                    "buys": sides.get("buy", 0), "sells": sides.get("sell", 0),
                                    "back_per_usd": round(per_day / cap1, 3), "left_out": why,
                                    **({"daily": daily} if daily is not None else {}),
                                    **quiet_extra}
                    if why:                                # H13 v2: a market whose flow cannot reach our quote
                        continue
                    out.append(dict(x, m1_k=[v - charge for v in x["m1_k"]], flow_charge=charge))
                return out
        adm_rejected = [0]
        if cfg.min_pred_m1_per100 > 0 or cfg.evict_pred_m1_per100 > 0:
            # H20 v2 Checklist #5 & #7: apply admission floor BEFORE keep_bonus so weak markets never sneak in;
            # slots below evict_pred_m1_per100 are also dropped unconditionally and prioritized first for eviction.
            inner_adm = adjust

            def adjust(rows):
                rows = inner_adm(rows) if inner_adm else rows
                out_a = []
                for x in rows:
                    cap1 = float(x["cap_k"][0]) if x["cap_k"] else 0.0
                    p100 = (float(x["m1_k"][0]) * 100.0 / cap1) if cap1 > 0 else 0.0
                    floor = cfg.min_pred_m1_per100 if cfg.min_pred_m1_per100 > 0 else cfg.evict_pred_m1_per100
                    if p100 + 1e-9 < floor:
                        adm_rejected[0] += 1
                        continue
                    out_a.append(x)
                return out_a
        bonus = {c for c in keep} if cfg.keep_bonus != 1.0 else set()
        if bonus:                                       # phase 7: the markets already quoted rank keep_bonus higher
            inner = adjust

            def adjust(rows):
                rows = inner(rows) if inner else rows
                out_b = []
                for x in rows:
                    cap1 = float(x["cap_k"][0]) if x["cap_k"] else 0.0
                    p100 = (float(x["m1_k"][0]) * 100.0 / cap1) if cap1 > 0 else 0.0
                    # Checklist #7: markets below evict_pred_m1_per100 receive NO keep_bonus
                    if x["cond"] in bonus and (cfg.evict_pred_m1_per100 <= 0 or p100 >= cfg.evict_pred_m1_per100 - 1e-9):
                        out_b.append(dict(x, m1_k=[v * cfg.keep_bonus for v in x["m1_k"]], _bonused=True))
                    else:
                        out_b.append(x)
                return out_b
        rows, chosen = rank(snaps, events, cfg.kmax, cfg.min_comp_levels, cfg.quote_budget_usd, cfg.markets_max,
                            cfg.max_share, cands=cands, adjust=adjust, per_event=cfg.event_markets_max,
                            min_quotable=cfg.min_quotable)
        for x in chosen:                                # H13: the predicted M1 without the flow charge
            if x.get("flow_charge"):
                x["m1_usd_day"] += x["flow_charge"]
        for x in rows + chosen:                         # the predicted M1 without the bonus (adjust() made new
            if x.get("_bonused"):                       # dicts; allocate() copies them: no dict is seen twice)
                x["m1_k"] = [v / cfg.keep_bonus for v in x["m1_k"]]
        for x in chosen:
            if x.get("_bonused"):
                x["m1_usd_day"] /= cfg.keep_bonus
        out = []
        for x in chosen:
            c, m = x["cond"], self.meta[x["cond"]]
            last = next(e["q"][c] for e in reversed(w) if c in e["q"])
            rate, v, mn, tick, mid = last
            out.append({"cond": c, "q": m.get("question"), "yes": m["token"], "no": m["no"], "event": m.get("event", c),
                        "k": x["k"], "N": max(x["k"] * mn, cfg.size_floor), "v": v, "min": mn, "rate": rate, "tick": tick,
                        "mid": mid,
                        "quote_cap": round(x["quote_cap"], 4), "m1_usd_day": round(x["m1_usd_day"], 4),
                        "comp_levels_median": x["comp"], "end": m.get("end"), "neg_risk": m.get("neg_risk", False),
                        "fee_type": m.get("fee_type"), "fee_rate": m.get("fee_rate", 0.0), "rebate_rate": m.get("rebate_rate", 0.0)})
        tot = sum(x["m1_usd_day"] for x in out)
        summary = {"snapshots": len(w), "span_h": (w[-1]["ts"] - w[0]["ts"]) / 3600 if w else 0.0, "candidates": len(cands),
                   "passed": len(rows), "markets": len(out), "quote_cap": sum(x["quote_cap"] for x in out), "m1_pred": tot,
                   "largest_share": max((x["m1_usd_day"] / tot for x in out), default=0.0) if tot else 0.0,
                   # what the filters left before the budget: the capacity of the strategy
                   "available_markets": len(rows), "available_cap": round(sum(x["cap_k"][0] for x in rows), 2),
                   "available_m1": round(sum(x["m1_k"][0] for x in rows), 2)}
        if cfg.min_pred_m1_per100 > 0:
            summary["admission_rejected"] = adm_rejected[0]
        if cfg.min_pred_m1_per100 > 0:
            summary["admission_rejected"] = adm_rejected[0]
        if cfg.related_filter:
            summary["groups_merged"] = groups_merged
        if cfg.flow_charge_c > 0:
            picked = {x["cond"] for x in out}
            summary["flow_checked"] = len(self.flow)
            summary["flow_charge"] = round(sum(f["charge"] for c, f in self.flow.items() if c in picked), 4)
            summary["flow"] = {c: f for c, f in self.flow.items() if c in picked}
            left = collections.Counter(f["left_out"].split(" ")[0] for f in self.flow.values() if f.get("left_out"))
            if left:                                    # H13 v2: the liquidity filter's verdicts over the candidates
                summary["flow_left_out"] = dict(left)
        if cfg.flow_filter:
            summary["flow_checked"] = len(self.flow)
            summary["flow_dropped"] = sum(1 for f in self.flow.values() if f["k_max"] < 1)
        return out, summary


# --------------------------------------------------------------------------------------------------
# executors: paper (simulated fills from the public tape) and live (SDK)

class PaperExec:
    """Orders are virtual. A public taker trade through our price fills us first (worst case,
    the same model as the backtest); with queue=1 (H13, research/PREREG_H13.md) the order stands in the queue instead:
    behind the displayed size at its price and better when it is placed (`ahead`), the queue in front shrinks with the
    trades on its side at its price or better and with the book (never above the displayed size at its price and
    better, LPTest calls observe() with each book), and a trade fills it only for the part above the queue in front
    (2 Dec live: our fills came from the back of the queue, -2.04 c at 600 s, while the first-in-queue paper showed
    +0.21 c). With queue=2 (H13 v2, research/PREREG_H13_V2.md) nothing is carried: every trade meets the displayed size
    at our price and better in the latest book at least BOOK_GUARD_S before it and fills only what is above it. queue=1 advanced the order
    with every trade and every dip of the displayed size and put it near the front within minutes: the H13 control arm
    showed -0.09 c at 600 s against -2.04 c live; the queue=2 rule is the estimator that reproduced live within 10%
    (research/H13_STRATEGIES.md 1.1, 1.4; research/tools/queue_rule_check.py). Interface shared with LiveExec:
      place(m, side, price, size) -> order id or None      side "bid" = BUY YES, "ask" = BUY NO at 1 - price
      cancel(m, oid) -> "one" | "market"                   "market": every order of ours in m is gone
      fills(markets) -> [{order, mkt, side, price, size, ts, done}]
    The tape is read every every_s. Phase 2 (lifetime=0): only the orders standing at that moment are filled, so an
    order cancelled in between never gets the trades that went through it while it stood. Phase 3 (lifetime=1): a
    cancelled order is kept for GONE_KEEP_S and filled by the trades of its lifetime, as on the exchange.
    guard (research replays): (ts, side, price) -> False skips a fill.
    """

    in_book = False                       # virtual orders never appear in the public book
    GONE_KEEP_S = 600.0                   # the public tape can lag; cancelled orders wait this long for their trades
    OBS_KEEP_S = 900.0                    # queue=2: books kept this long for the trades still to come
    BOOK_GUARD_S = 3.0                    # queue=2: a trade meets the latest book at least this much older than its
                                          # timestamp (the block's: a book of the 2 s before it may show the match)

    def __init__(self, trades_fn=taker_trades, every_s=0.0, lifetime=0, clock=time.time, guard=None, queue=0):
        self.clock, self.lifetime, self.guard, self.qmodel = clock, lifetime, guard, queue
        self.n, self.orders, self.seen, self.since = 0, {}, set(), clock()
        self.gone = {}                                  # lifetime=1: cancelled order id -> order with its end time
        self.trades_fn, self.every_s, self.last_poll = trades_fn, every_s, 0.0
        self.skipped = 0
        self.books = {}                                 # queue=1: market -> (bids, asks) of the last observe()

    @staticmethod
    def depth_at(levels, side, price):
        """Displayed size at `price` and better on one side of the YES book: bids at or above a bid price, asks at or
        below an ask price (side "ask" also for a sale of YES, "bid" for a sale of NO: the same YES side)."""
        if side == "bid":
            return sum(z for p, z in levels if p >= price - 1e-9)
        return sum(z for p, z in levels if p <= price + 1e-9)

    @staticmethod
    def depth_exact(levels, price):
        """Displayed size strictly at `price` (price-time priority queue at our level, queue=3)."""
        return sum(z for p, z in levels if abs(p - price) <= 1e-9)

    def _book_depth(self, levels, side, price):
        return self.depth_exact(levels, price) if self.qmodel == 3 else self.depth_at(levels, side, price)

    def observe(self, cond, bids, asks, ts=None):
        """queue=1: the book of the other orders now. Every resting order of the market records the displayed size at
        its price and better, applied (in time order with the trades) as an upper bound of the queue in front of it:
        orders ahead that were cancelled leave the queue. Only a bound below the ones already known is kept.
        queue=2: every book is recorded; a trade meets the displayed size at our price and better in the latest book
        BOOK_GUARD_S before it. queue=3 (H20): exact level size at our price, while strict price-through sweeps
        fill our order in full."""
        if not self.qmodel:
            return
        ts = self.clock() if ts is None else ts
        self.books[cond] = (bids, asks)
        for o in self.orders.values():
            if o["mkt"] != cond:
                continue
            d = self._book_depth(bids if o["side"] == "bid" else asks, o["side"], o["price"])
            if self.qmodel in (2, 3):
                o["obs"].append((ts, d))
                while len(o["obs"]) > 1 and o["obs"][1][0] < ts - self.OBS_KEEP_S:   # the tape lags a few minutes
                    o["ahead"] = o["obs"].pop(0)[1]
                continue
            low = min([o["ahead"]] + [x[1] for x in o["obs"]])
            if d < low - 1e-9:
                o["obs"].append((ts, d))

    async def place(self, m, side, price, size, sell=False):
        self.n += 1
        oid = f"paper-{self.n}"
        self.orders[oid] = {"mkt": m["cond"], "side": side, "price": price, "rem": size, "t": self.clock(), "sell": sell}
        if self.qmodel:
            b = self.books.get(m["cond"])
            self.orders[oid].update(ahead=self._book_depth(b[0] if side == "bid" else b[1], side, price) if b else 0.0,
                                    obs=[])
        return oid

    def _queue_at(self, o, ts):
        """queue=1: apply the book bounds recorded up to ts to the order's queue in front. queue=2/3: the displayed
        size in the latest book at least BOOK_GUARD_S before ts (at placement when none)."""
        if self.qmodel in (2, 3):
            while o["obs"] and o["obs"][0][0] <= ts - self.BOOK_GUARD_S:
                o["ahead"] = o["obs"].pop(0)[1]
            return o["ahead"]
        while o["obs"] and o["obs"][0][0] <= ts:
            o["ahead"] = min(o["ahead"], o["obs"].pop(0)[1])
        return o["ahead"]

    def _gone(self, oid, o):
        if o is not None and self.lifetime:
            o["end"] = self.clock()
            self.gone[oid] = o

    async def cancel(self, m, oid):
        self._gone(oid, self.orders.pop(oid, None))
        return "one"

    async def cancel_all(self):
        for oid in list(self.orders):
            self._gone(oid, self.orders.pop(oid))

    async def fills(self, markets):
        out = []
        now = self.clock()
        if now - self.last_poll < self.every_s:
            return out
        self.last_poll = now
        self.gone = {oid: o for oid, o in self.gone.items() if now - o["end"] <= self.GONE_KEEP_S}
        books = dict(self.orders, **self.gone)
        busy = [m for m in markets if any(o["mkt"] == m["cond"] for o in books.values())]
        sem = asyncio.Semaphore(8)                      # the tapes of many markets (phase 2: up to 40) in parallel

        async def tape(cond):
            async with sem:
                return await asyncio.to_thread(self.trades_fn, cond)
        tapes = await asyncio.gather(*(tape(m["cond"]) for m in busy), return_exceptions=True)
        for m, tp in zip(busy, tapes):
            if isinstance(tp, BaseException):
                raise tp
            mine = [(oid, o) for oid, o in books.items() if o["mkt"] == m["cond"]]
            if not mine:
                continue
            for ts, oi, side, px, sz, key in sorted(tp):
                if key in self.seen or ts < self.since:
                    continue
                self.seen.add(key)
                live = [(oid, o) for oid, o in mine if o["t"] <= ts + 1 and ts <= o.get("end", ts) and o["rem"] > 1e-9]
                live.sort(key=lambda x: "end" not in x[1])  # an order that stood at the trade before one placed after it
                if self.qmodel:                          # the trade eats the queue in front of every order it reaches
                    buy_yes, y = (side == "B", px) if oi == 0 else (side != "B", 1 - px)
                    reached = [(oid, o) for oid, o in live if o["side"] == ("ask" if buy_yes else "bid")]
                    for _, o in reached:
                        o["d0"] = self._queue_at(o, ts)
                        if self.qmodel == 1:             # queue=2 carries nothing: the next book sets the queue
                            o["ahead"] = max(0.0, o["ahead"] - sz)
                bid = next((o["price"] for _, o in live if o["side"] == "bid"), None)
                ask = next((o["price"] for _, o in live if o["side"] == "ask"), None)
                hit = crosses((oi, side, px), bid, ask)
                if not hit:
                    continue
                oid, o = next((oid, o) for oid, o in live if o["side"] == hit)
                if self.guard is not None and not self.guard(ts, hit, o["price"]):
                    self.skipped += 1
                    continue
                y = px if oi == 0 else 1 - px
                through = (y < o["price"] - 1e-4) if hit == "bid" else (y > o["price"] + 1e-4)
                if self.qmodel == 3 and through:
                    ahead = 0.0
                    q = o["rem"]
                else:
                    ahead = o.get("d0", 0.0) if self.qmodel else 0.0
                    q = min(o["rem"], max(0.0, sz - ahead))
                if q <= 1e-9:                           # the queue in front took the whole trade
                    continue
                o["rem"] -= q
                done = o["rem"] <= 1e-9
                if done:
                    self.orders.pop(oid, None)
                    self.gone.pop(oid, None)
                f = {"order": oid, "mkt": m["cond"], "side": hit, "price": o["price"], "size": q, "ts": ts, "done": done,
                     "sell": bool(o.get("sell"))}
                if self.qmodel:
                    f["ahead"] = round(ahead, 2)
                out.append(f)
        return out

    async def merge(self, m, pairs):
        return pairs

    async def take(self, m, side, size, bids, asks, sell=False, limit=None):
        """Paper taker order of `size` against the other orders' YES book: side "ask" = BUY NO (closes a long YES)
        walking the YES bids, side "bid" = BUY YES walking the YES asks, never past `limit` (YES price: the lowest bid
        for "ask", the highest ask for "bid"; None = the whole book). Taker fee fee_rate x p x (1 - p) per share of the
        token bought. Returns {side, price (YES terms, size-weighted), size, fee}, or {size: 0, unfilled: why}."""
        levels = bids if side == "ask" else asks
        left, got, val = size, 0.0, 0.0
        for p, z in levels:
            if limit is not None and (p < limit - 1e-9 if side == "ask" else p > limit + 1e-9):
                break
            q = min(left, z)
            got += q; val += q * p; left -= q
            if left <= 1e-9:
                break
        if got <= 1e-9:
            return {"side": side, "size": 0.0, "unfilled": "no orders within the limit" if levels else "empty book"}
        px = val / got
        tp = 1 - px if side == "ask" else px
        r = {"side": side, "price": px, "size": got, "fee": got * float(m.get("fee_rate") or 0.0) * tp * (1 - tp)}
        if sell:                                        # same price in YES terms: selling YES into the bids
            r["sell"] = True
        return r

    async def reward_pct(self):
        return None

    async def scoring(self, oids):
        return None

    async def earnings(self, day):
        return None

    async def close(self):
        await self.cancel_all()


_CONN_ERR = re.compile(
    r"ConnectionTerminated|RemoteProtocolError|LocalProtocolError|TransportError|"
    r"ReadError|WriteError|ConnectError|PoolTimeout|GOAWAY|last_stream_id|BrokenPipe|ConnectionReset", re.I)


class LiveExec:
    """Real post-only BUY orders through the official SDK (polymarket-client)."""

    in_book = True

    def __init__(self, client, log=print, wallet=None, client_factory=None, rotate_reqs=5000, rotate_s=5400.0,
                 clock=time.time):
        self.c, self.log = client, log
        self.wallet = wallet              # the funder (proxy) address: data-api positions of the whole wallet
        self._factory = client_factory
        self._rotate_reqs, self._rotate_s, self._clock = rotate_reqs, rotate_s, clock
        self._reqs = 0
        self._client_t = clock()
        self._rot_lock = asyncio.Lock()
        self.rotations = 0
        self.needs_reconcile = False
        self.ours = {}                    # order id -> [cond, side, price, size, matched]
        self.seen = set()
        self.counted = {}                 # (trade id, order id) -> contracts counted, until the trade fails or the run ends
        self.since = str(int(time.time()))
        self.last_reject = None           # phase 8: the exchange's reason of the last refused order (an error)

    @staticmethod
    def _is_conn_err(exc):
        return bool(_CONN_ERR.search(repr(exc)))

    async def _rotate(self, reason="proactive", force=False) -> bool:
        """Recreate the underlying HTTP/2 SDK client before Cloudflare's 10,000-stream GOAWAY or after a transport drop.
        Tolerates objects built without __init__ (tests, research tools): no factory = no rotation."""
        factory = getattr(self, "_factory", None)
        if factory is None:
            return False
        lock = getattr(self, "_rot_lock", None)
        if lock is None:
            lock = self._rot_lock = asyncio.Lock()
        clock = getattr(self, "_clock", time.time)
        async with lock:
            rreqs, rs = getattr(self, "_rotate_reqs", 0), getattr(self, "_rotate_s", 0.0)
            if not force and (rreqs <= 0 or getattr(self, "_reqs", 0) < rreqs) and (
                    rs <= 0 or clock() - getattr(self, "_client_t", 0.0) < rs):
                return False
            new_c = await factory()
            old_c, self.c = self.c, new_c
            self._reqs = 0
            self._client_t = clock()
            self.rotations = getattr(self, "rotations", 0) + 1
            self.log(f"http client rotated ({reason}, rotation #{self.rotations})")
            try:
                if hasattr(old_c, "close"):
                    await old_c.close()
            except Exception:
                pass
            return True

    async def _safe_rotate(self, reason="connection error") -> bool:
        try:
            return await self._rotate(reason, force=True)
        except Exception as e:
            self.log(f"http client rotation failed: {e!r:.150}")
            return False

    async def maybe_rotate(self):
        self._reqs = getattr(self, "_reqs", 0) + 1
        if getattr(self, "_factory", None) is None:
            return
        rreqs, rs = getattr(self, "_rotate_reqs", 0), getattr(self, "_rotate_s", 0.0)
        clock = getattr(self, "_clock", time.time)
        if ((rreqs > 0 and self._reqs >= rreqs) or
                (rs > 0 and clock() - getattr(self, "_client_t", 0.0) >= rs)):
            try:
                await self._rotate("limit")
            except Exception as e:
                self.log(f"http client rotation failed: {e!r:.150}")

    async def _retry_read(self, fn):
        """Run an idempotent SDK read call with proactive rotation and one retry after a connection reset."""
        await self.maybe_rotate()
        try:
            return await fn()
        except Exception as e:
            if self._is_conn_err(e) and await self._safe_rotate("connection error"):
                return await fn()
            raise

    @classmethod
    async def create(cls, private_key, wallet, relayer_key, relayer_address, log=print,
                     rotate_reqs=5000, rotate_s=5400.0):
        from polymarket import AsyncSecureClient
        from polymarket.auth import RelayerApiKey
        api_key = RelayerApiKey(key=relayer_key, address=relayer_address) if relayer_key and relayer_address else None

        async def make():
            return await AsyncSecureClient.create(private_key=private_key, wallet=wallet or None, api_key=api_key)

        return cls(await make(), log, wallet=wallet or None, client_factory=make,
                   rotate_reqs=rotate_reqs, rotate_s=rotate_s)

    async def place(self, m, side, price, size, sell=False):
        """Post-only limit order. side "bid" = BUY YES at price, "ask" = BUY NO at 1 - price; with sell=True the side
        sells the token held instead: "ask" = SELL YES at price, "bid" = SELL NO at 1 - price (sell_to_reduce)."""
        if sell:
            token, paid = (m["yes"], price) if side == "ask" else (m["no"], round(1 - price, 4))
        else:
            token, paid = (m["yes"], price) if side == "bid" else (m["no"], round(1 - price, 4))
        await self.maybe_rotate()
        try:
            r = await self.c.place_limit_order(token_id=token, price=str(paid), size=str(size),
                                               side="SELL" if sell else "BUY", post_only=True)
        except Exception as e:
            if type(e).__name__ == "RequestRejectedError" and getattr(e, "status", 500) < 500:
                self.log(f"place rejected: {e!r:.200}")      # refused by the exchange (e.g. not enough balance)
                self.last_reject = f"{e!r:.200}"
                return None
            self.needs_reconcile = True
            if self._is_conn_err(e):
                await self._safe_rotate("connection error")
            self.log(f"place failed with unknown outcome: {e!r}; cancelling every order in the market")
            await self._cancel_market(m["cond"])
            return None
        if getattr(r, "ok", False):
            self.ours[r.order_id] = [m["cond"], side, price, float(size), 0.0, bool(sell)]
            return r.order_id
        self.log(f"place rejected: {getattr(r, 'code', r)}")
        self.last_reject = str(getattr(r, "code", r))[:200]
        return None

    async def _cancel_market(self, cond):
        for attempt in range(5):
            try:
                await self.c.cancel_market_orders(market=cond)
                return
            except Exception as e:
                if self._is_conn_err(e):
                    await self._safe_rotate("connection error")
                self.log(f"cancel_market_orders failed: {e!r}")
                await asyncio.sleep(0.5 * (attempt + 1))

    async def cancel(self, m, oid):
        await self.maybe_rotate()
        try:
            await self.c.cancel_order(order_id=oid)
            return "one"                  # canceled, or already filled / expired: either way it no longer rests
        except Exception as e:
            self.needs_reconcile = True
            if self._is_conn_err(e):
                await self._safe_rotate("connection error")
            self.log(f"cancel failed with unknown outcome: {e!r}; cancelling every order in the market")
            await self._cancel_market(m["cond"])
            return "market"

    async def cancel_all(self):
        await self.maybe_rotate()
        for attempt in range(2):
            try:
                r = await self.c.cancel_all()
                self.log(f"cancel_all: {len(r.canceled)} canceled, {len(r.not_canceled)} not canceled")
                return
            except Exception as e:
                if attempt == 0 and self._is_conn_err(e) and await self._safe_rotate("connection error"):
                    continue
                self.log(f"cancel_all failed: {e!r}")

    async def fills(self, markets):
        """Our maker fills from the account trade list; each (trade, our order) pair is counted once.
        A trade is counted when it is matched; it can still fail on chain (status FAILED). 2 Dec live: the bot counted
        20 more contracts than the wallet held in two markets, exactly one order's size (a matched trade that failed,
        then the order matched again). So (H13 step 0): a counted trade that turns FAILED is reversed (an item with
        "reversal": True and the size counted, for LPTest.apply_unfill), and an order is never counted above its size
        (the excess is logged and skipped)."""
        out = []
        try:
            items = await self._retry_read(
                lambda: self._collect_trades())
            for t in items:
                failed = str(getattr(t, "status", "")).upper().endswith("FAILED")
                for mo in t.maker_orders:
                    key = (t.id, mo.order_id)
                    if mo.order_id not in self.ours:
                        continue
                    rec = self.ours[mo.order_id]
                    if failed:
                        q = self.counted.pop(key, None)
                        if q:                           # counted when matched, failed since: take it back
                            rec[4] -= q
                            self.log(f"trade {t.id} of order {mo.order_id[:12]} failed on chain: {q:.2f} reversed")
                            out.append({"order": mo.order_id, "mkt": rec[0], "side": rec[1], "price": rec[2], "size": q,
                                        "ts": t.matched_at.timestamp(), "done": False, "reversal": True,
                                        "sell": rec[5] if len(rec) > 5 else False})
                        self.seen.add(key)
                        continue
                    if key in self.seen:
                        continue
                    self.seen.add(key)
                    q = min(float(mo.matched_amount), max(0.0, rec[3] - rec[4]))
                    if q < float(mo.matched_amount) - 1e-6:
                        self.log(f"trade {t.id} of order {mo.order_id[:12]}: {float(mo.matched_amount):.2f} matched, but "
                                 f"only {rec[3] - rec[4]:.2f} of the order was left; {q:.2f} counted")
                    if q <= 1e-9:
                        continue
                    rec[4] += q
                    self.counted[key] = q
                    out.append({"order": mo.order_id, "mkt": rec[0], "side": rec[1], "price": rec[2],
                                "size": q, "ts": t.matched_at.timestamp(), "done": rec[4] >= rec[3] - 1e-9,
                                "sell": rec[5] if len(rec) > 5 else False})
        except Exception as e:
            self.log(f"trade list failed: {e!r}")
        return out

    async def _collect_trades(self):
        return [t async for t in self.c.list_account_trades(after=self.since).iter_items()]

    @staticmethod
    def asset_type(token):
        """The exchange's asset type of a token: weather markets created from 2 Dec use protocol v2 position ids,
        whose balance is read only as CONDITIONAL-V2 (as CONDITIONAL it reads 0: 2 Dec live, the wallet read the
        tokens bought as nothing, a false $30 stop, and a reconcile that wiped the tracked positions). The same test
        polymarket-client uses for its own order checks."""
        try:
            from polymarket._internal.protocol import is_v2_position_id
            return "CONDITIONAL-V2" if is_v2_position_id(str(token)) else "CONDITIONAL"
        except Exception:
            return "CONDITIONAL"

    async def refresh(self, asset_type, token_id=None):
        """Refresh the exchange's balance of an asset. The CLOB answers /balance-allowance from a cache that our maker
        fills do not update (2 Dec live: the token balances lagged, the wallet read $17 low while the website showed
        no loss, and a sale of 20 tokens met a cached 17.52); /balance-allowance/update refreshes it.
        polymarket-client 0.18 calls it only after a refused order, so this uses its request builder."""
        try:
            from polymarket._internal.actions import account as acc
            from polymarket._internal.wallet import signature_type_for
            ctx = self.c._ctx
            path, params = acc.build_update_balance_allowance_request(asset_type=asset_type, token_id=token_id,
                                                                      signature_type=signature_type_for(ctx.wallet_type))
            await ctx.secure_clob.get_bytes(path, params=params)
            return True
        except Exception as e:                          # the read goes on with the cached value; logged once
            if not getattr(self, "_refresh_warned", False):
                self._refresh_warned = True
                self.log(f"balance refresh failed (cached balances are read): {e!r:.200}")
            return False

    async def collateral(self, fresh=False):
        """USDC of the wallet (on-chain balance; resting orders do not lock it on chain); fresh: refreshed first."""
        if fresh:
            await self.refresh("COLLATERAL")
        b = await self._retry_read(lambda: self.c.get_balance_allowance(asset_type="COLLATERAL"))
        return b.balance / 1e6

    async def balances(self, m, fresh=False):
        """On-chain shares (YES, NO) held by the wallet in market m; fresh: the exchange's cache refreshed first."""
        out = []
        for tok in (m["yes"], m["no"]):
            kind = self.asset_type(tok)
            if fresh:
                await self.refresh(kind, tok)
            b = await self._retry_read(lambda k=kind, t=tok: self.c.get_balance_allowance(asset_type=k, token_id=t))
            out.append(b.balance / 1e6)
        return tuple(out)

    async def positions_value(self):
        """Value of every position of the wallet at Polymarket's current prices (data-api /positions: what the
        website's portfolio shows, also tokens of markets the bot no longer tracks), or None (no wallet address,
        or the call failed)."""
        if not self.wallet or getattr(self, "_positions_off", False):
            return None
        try:                                            # /positions answers 410 since 2 Dec: /v2/positions
            d = await asyncio.to_thread(_req, f"{DATA}/v2/positions?" + urllib.parse.urlencode(
                {"user": self.wallet, "limit": 500}))
            rows = d.get("data") if isinstance(d, dict) else d
            return sum(float(r.get("current_value") or r.get("currentValue") or 0.0) for r in rows or [])
        except Exception as e:
            if not getattr(self, "_positions_warned", False):
                self._positions_warned = True
                self.log(f"positions read failed (the bot's markets are counted alone): {e!r:.200}")
            if "410" in repr(e) or "404" in repr(e):
                self._positions_off = True
            return None

    MIN_TAKE_USD = 1.0                    # the exchange's minimum spend of a marketable BUY order

    async def take(self, m, side, size, bids, asks, slippage=0.02, wait_s=10.0, sell=False, limit=None):
        """Taker order closing a position. sell=True (phase 4): a market SELL of the token held, exact shares
        (_take_sell). Otherwise (phases 2-3): a fill-and-kill BUY of the other token, merged afterwards (below).
        limit (phase 6, YES terms): the lowest YES price a close of a long YES may get, the highest a close of a long
        NO may pay. Returns the fill, {size: 0, unfilled: why} when nothing could fill (no orders, none within the
        limits, a FAK that matched nothing), or None on an error (exception, rejection, wallet short)."""
        if sell:
            return await self._take_sell(m, side, size, bids, asks, slippage, wait_s, limit)
        return await self._take_buy(m, side, size, bids, asks, slippage, wait_s, limit)

    @staticmethod
    def _unfilled(side, why):
        return {"side": side, "size": 0.0, "unfilled": why}

    @staticmethod
    def _tick_floor(x, tick):
        return max(tick, math.floor(x / tick + 1e-9) * tick)

    async def _take_sell(self, m, side, size, bids, asks, slippage, wait_s, limit=None):
        """Close a long YES (side "ask") by a FAK market SELL of YES into the YES bids, or a long NO (side "bid") by
        a FAK SELL of NO into the NO bids (1 - YES asks); never below the best price minus `slippage` (min_price).
        The shares are exact (at most what the wallet holds); the sold shares and the USDC received are the order's
        making and taking amounts, the wallet change is the fallback."""
        levels = bids if side == "ask" else asks
        if not levels:
            return self._unfilled(side, "empty book")
        tick = float(m.get("tick") or 0.01)
        ref = levels[0][0] if side == "ask" else 1 - levels[0][0]      # best bid of the token sold
        token, k = (m["yes"], 0) if side == "ask" else (m["no"], 1)
        floor = self._tick_floor(ref - slippage, tick)
        if limit is not None:                                           # phase 6: never below the reference floor
            low = limit if side == "ask" else 1 - limit                 # lowest price of the token sold
            if ref < low - 1e-9:
                return self._unfilled(side, "no orders within the limit")
            floor = max(floor, math.ceil(low / tick - 1e-9) * tick)
        dec = max(2, len(f"{tick:.6f}".rstrip("0").split(".")[1]))
        try:
            await self.maybe_rotate()
            before = await self.balances(m, fresh=True)
            shares = math.floor(min(size, before[k]) * 100 + 1e-9) / 100
            if shares < 1e-9:
                self.log(f"taker close skipped: the wallet holds {before[k]:.2f} of the token to sell")
                return None
            r = await self.c.place_market_order(token_id=token, side="SELL", shares=f"{shares:.2f}",
                                                min_price=f"{floor:.{dec}f}", order_type="FAK")
        except Exception as e:
            if self._is_conn_err(e):
                await self._safe_rotate("connection error")
                self.needs_reconcile = True
            self.log(f"closing order failed: {e!r}")
            return None
        if not getattr(r, "ok", False):
            msg = f"{getattr(r, 'code', r)} {getattr(r, 'message', '')}".rstrip()
            if "no orders found to match" in msg:               # a FAK that matched nothing: the book, not an error
                self.log(f"taker close did not fill: {msg}")
                return self._unfilled(side, "FAK matched nothing")
            self.log(f"closing order rejected: {msg}")
            return None
        try:
            sold, usd = float(r.making_amount), float(r.taking_amount)
        except Exception:
            sold = usd = 0.0
        if not 0 < sold <= shares + 1e-6:                     # implausible amounts: trust the wallet instead
            sold = usd = 0.0
        got, t0 = 0.0, time.time()
        while time.time() - t0 < wait_s:                     # wait for the settlement, so the balances agree
            await asyncio.sleep(1.0)
            try:
                after = await self.balances(m, fresh=True)
            except Exception:
                continue
            got = before[k] - after[k]
            if got > 1e-9 and got >= 0.99 * sold:
                break
        got = sold or got
        if got <= 1e-9:
            return self._unfilled(side, "nothing sold")
        paid = usd / sold if sold and 0 < usd < sold else ref           # price of the token sold
        px = paid if side == "ask" else 1 - paid                        # in YES terms
        tp = px if side == "ask" else 1 - px
        self.log(f"taker close success: sold {got:.2f} {'YES' if k == 0 else 'NO'} at {paid:.3f} "
                 f"(asked {size:.2f}, floor {floor:.{dec}f}, received ${usd or got * paid:.2f})")
        return {"side": side, "price": px, "size": got, "fee": got * float(m.get("fee_rate") or 0.0) * tp * (1 - tp),
                "sell": True}

    async def _take_buy(self, m, side, size, bids, asks, slippage, wait_s, limit=None):
        """Taker order closing a position (phase 2 exit): a fill-and-kill BUY of the NO token (side "ask", long YES)
        or of the YES token (side "bid", long NO); the pairs are merged afterwards.
        A market BUY is sized in USDC (polymarket-client: `amount`; `shares` is refused for BUY, 25 Nov live):
        `size` shares at the best price of the other orders, at most `slippage` worse (`max_price`). Fills deeper
        in the book buy fewer shares, and the rest is closed at a later step. The spend is at least
        MIN_TAKE_USD, so a small lot may buy a few more shares than `size`.
        The bought shares and their price are the order's taking and making amounts; the on-chain balance change is
        the fallback, and reconcile() adopts any difference later."""
        levels = bids if side == "ask" else asks
        if not levels:
            return self._unfilled(side, "empty book")
        best = levels[0][0]
        token, pay = (m["no"], 1 - best) if side == "ask" else (m["yes"], best)
        top = min(0.99, round(pay + slippage, 2))
        if limit is not None:                                           # phase 6: never above the reference cap
            high = 1 - limit if side == "ask" else limit                # highest price of the token bought
            if pay > high + 1e-9:
                return self._unfilled(side, "no orders within the limit")
            top = min(top, math.floor(high * 100 + 1e-9) / 100)
        amount = max(self.MIN_TAKE_USD, int(size * pay * 100 + 1e-6) / 100)
        try:
            await self.maybe_rotate()
            before = await self.balances(m, fresh=True)
            r = await self.c.place_market_order(token_id=token, side="BUY", amount=f"{amount:.2f}",
                                                max_price=f"{top:.2f}", order_type="FAK")
        except Exception as e:
            if self._is_conn_err(e):
                await self._safe_rotate("connection error")
                self.needs_reconcile = True
            self.log(f"closing order failed: {e!r}")
            return None
        if not getattr(r, "ok", False):
            msg = f"{getattr(r, 'code', r)} {getattr(r, 'message', '')}".rstrip()
            if "no orders found to match" in msg:
                self.log(f"taker close did not fill: {msg}")
                return self._unfilled(side, "FAK matched nothing")
            self.log(f"closing order rejected: {msg}")
            return None
        try:
            shares, spent = float(r.taking_amount), float(r.making_amount)
        except Exception:
            shares = spent = 0.0
        if not 0 < shares <= 3 * amount / max(pay, 0.01):   # implausible amounts: trust the wallet instead
            shares = spent = 0.0
        got, t0 = 0.0, time.time()
        while time.time() - t0 < wait_s:              # wait for the settlement, so the merge finds the shares
            await asyncio.sleep(1.0)
            try:
                after = await self.balances(m, fresh=True)
            except Exception:
                continue
            got = (after[1] - before[1]) if side == "ask" else (after[0] - before[0])
            if got > 1e-9 and got >= 0.99 * shares:
                break
        got = shares or got
        if got <= 1e-9:
            return self._unfilled(side, "nothing bought")
        paid = spent / shares if shares and 0 < spent < shares else pay   # average price of the bought token
        px = 1 - paid if side == "ask" else paid      # in YES terms
        tp = 1 - px if side == "ask" else px
        self.log(f"closing order filled: {side} {got:.2f} at {paid:.3f} (asked {size:.2f}, spent ${spent or amount:.2f})")
        return {"side": side, "price": px, "size": got, "fee": got * float(m.get("fee_rate") or 0.0) * tp * (1 - tp)}

    async def merge(self, m, pairs):
        """YES + NO pairs back into USDC through the relayer (polymarket-client needs a relayer or builder API key for
        it: without one every merge fails, 26 Nov). Returns the pairs merged (the wallet change), 0.0 on failure."""
        try:
            before = await self.balances(m, fresh=True)
            h = await self.c.merge_positions(condition_id=m["cond"], amount="max")
            await h.wait()
            after = await self.balances(m, fresh=True)
            done = max(0.0, min(before[0] - after[0], before[1] - after[1]))
            if done <= 1e-9:
                self.log(f"merge failed: the transaction left the balances unchanged ({before} -> {after})")
                return 0.0
            self.log(f"merge success: {done:.2f} pairs -> ${done:.2f} USDC")
            return done                                   # what the chain merged ("max": maybe more than tracked)
        except Exception as e:
            self.log(f"merge failed: {e!r}")
            return 0.0

    async def reward_pct(self):
        try:
            return dict(await self._retry_read(lambda: self.c.get_reward_percentages()))
        except Exception as e:
            self.log(f"reward percentages failed: {e!r}")
            return None

    async def scoring(self, oids):
        try:
            return await self._retry_read(lambda: self.c.get_orders_scoring(order_ids=list(oids))) if oids else {}
        except Exception as e:
            self.log(f"orders scoring failed: {e!r}")
            return None

    async def earnings(self, day):
        try:
            return await self._retry_read(lambda: self._collect_earnings(day))
        except Exception as e:
            self.log(f"earnings for {day} failed: {e!r}")
            return None

    async def _collect_earnings(self, day):
        out = {}
        async for e in self.c.list_user_earnings_for_day(date=day).iter_items():
            out[e.condition_id] = out.get(e.condition_id, 0.0) + float(e.earnings)
        return out

    def start_heartbeat(self):
        """Exchange-side dead-man switch: if heartbeats stop (process or server dies), Polymarket cancels
        our open orders. Once started it cannot be disarmed for the session."""
        self.hb_task = asyncio.create_task(self._heartbeat())

    async def _heartbeat(self):
        from polymarket import OrderHeartbeatMismatchError
        hb = ""
        while True:
            try:
                await self.maybe_rotate()
                try:
                    r = await self.c.send_order_heartbeat(heartbeat_id=hb)
                except OrderHeartbeatMismatchError as e:
                    r = await self.c.send_order_heartbeat(heartbeat_id=e.heartbeat_id)
                hb = r.heartbeat_id
            except asyncio.CancelledError:
                raise
            except Exception as e:
                if self._is_conn_err(e) and await self._safe_rotate("heartbeat connection error"):
                    continue
                self.log(f"heartbeat error: {e!r}")
            await asyncio.sleep(5)

    async def close(self):
        await self.cancel_all()
        if getattr(self, "hb_task", None):
            self.hb_task.cancel()
        await self.c.close()


# --------------------------------------------------------------------------------------------------
# the test loop

class Journal:
    def __init__(self, path, clock=time.time):
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self.f = open(path, "a", buffering=1)
        self.clock = clock                              # research replays stamp events with their own clock

    def write(self, event, ts=None, **kw):
        kw.update(ts=ts if ts is not None else self.clock(), event=event)
        self.f.write(json.dumps(kw, separators=(",", ":")) + "\n")

    def close(self):
        self.f.close()


class MarketState:
    def __init__(self, m):
        self.m = m
        self.orders = {"bid": None, "ask": None}       # side -> (order id, YES price, placed at, size)
        self.yes = self.no = self.cash = 0.0
        self.mid = None
        self.mids = []                                  # (ts, mid of the other orders) for markouts
        self.exit_since = None                          # phase 2: left the portfolio (or lost its reward) at this time
        self.pos_since = None                           # phase 2: since when |YES - NO| >= dust_shares
        self.lots = []                                  # phase 3 (inv_fifo): [ts, signed YES - NO quantity], oldest first
        self.entry_lots = []                            # H20: [ts, signed YES - NO quantity, yes_price], oldest first
        self.exit_reason = ""                           # H20: reason exit_since was set
        self.flatten_retry_at = 0.0                     # no taker close before this time (the last one did not fill)
        self.cool = {"bid": 0.0, "ask": 0.0}            # phase 4: a side is not re-quoted to grow before this time
        self.mk_usd = 0.0                               # phase 4: dollars of the 600 s markouts of this market's fills
        self.mark = None                                # phase 6: the last mid of a narrow book (spread <= narrow_spread)
        self.marks = []                                 # phase 6: (ts, mid) of the narrow books, the last hour
        self.wait = None                                # phase 6: why the last taker close could not fill (kind, ts)
        self.inflight = {}                              # phase 8: cancelled order id -> [side, size left, cancel ts]
        self.last_fill = -1e18                          # phase 8: when the last fill was booked (the wallet may lag it)
        self.fair = None                                # H11: (ts, fair value, fair - mid) at the last step
        self.book = None                                # (bids, asks) of the other orders at the last step
        self.wallet_cap = None                          # H20 v1.2: (ts, yes, no) of latest fresh wallet balance read
        self.last_order_activity = -1e18                # H20 v1.2: ts of latest order place/cancel on this market
        self.wallet_over_since = None                   # H20 v1.2: first ts wallet > tracked was seen while deferred
        self.short_streak = None                        # H20 v1.2: [count, first_ts, last_ts, yes, no] for resync
        self.sell_retry_at = {"bid": 0.0, "ask": 0.0}   # H20 v1.2: backoff ts after SELL not-enough-balance reject
        try:
            self.end_ts = _ts(m["end"]) if m.get("end") else None
        except Exception:
            self.end_ts = None

    def set_market(self, m):
        self.m = m
        try:
            self.end_ts = _ts(m["end"]) if m.get("end") else None
        except Exception:
            self.end_ts = None

    def lot_update(self, ts, dq, price=None):
        """Position change dq (YES - NO) at ts: the same direction as the lots adds a lot; the opposite direction
        consumes the oldest lots first, and what is left over opens a lot the other way."""
        rem_dq = dq
        while abs(rem_dq) > 1e-9 and self.lots and self.lots[0][1] * rem_dq < 0:
            take = min(abs(rem_dq), abs(self.lots[0][1]))
            self.lots[0][1] += take if self.lots[0][1] < 0 else -take
            rem_dq += -take if rem_dq > 0 else take
            if abs(self.lots[0][1]) < 1e-9:
                self.lots.pop(0)
        if abs(rem_dq) > 1e-9:
            self.lots.append([ts, rem_dq])
        rem_e = dq
        while abs(rem_e) > 1e-9 and self.entry_lots and self.entry_lots[0][1] * rem_e < 0:
            take = min(abs(rem_e), abs(self.entry_lots[0][1]))
            self.entry_lots[0][1] += take if self.entry_lots[0][1] < 0 else -take
            rem_e += -take if rem_e > 0 else take
            if abs(self.entry_lots[0][1]) < 1e-9:
                self.entry_lots.pop(0)
        if abs(rem_e) > 1e-9:
            self.entry_lots.append([ts, rem_e, price])

    def avg_entry_yes(self):
        """Size-weighted average entry price in YES terms of current open lots, or None if unavailable."""
        num = den = 0.0
        for _, q, p in self.entry_lots:
            if p is not None and abs(q) > 1e-9:
                num += abs(q) * float(p)
                den += abs(q)
        return (num / den) if den > 1e-9 else None

    def aged_qty(self, now, age_s):
        """Contracts of the position held at least age_s (FIFO lots)."""
        return sum(abs(q) for t, q in self.lots if now - t >= age_s)

    def hours_left(self, now):
        return (self.end_ts - now) / 3600 if self.end_ts is not None else float("inf")

    def pos(self):
        return self.yes - self.no

    def sigma_1h(self, now, window_s=1800.0):
        """Volatility of the mid (price units per hour) from the minute changes of the last window_s, or None with
        fewer than 10 minutes of samples."""
        pts, last = [], None
        for t, m in self.mids:
            if t >= now - window_s and (last is None or t - last >= 60.0):
                pts.append(m)
                last = t
        if len(pts) < 10:
            return None
        d = [b - a for a, b in zip(pts, pts[1:])]
        mean = sum(d) / len(d)
        var = sum((x - mean) ** 2 for x in d) / max(1, len(d) - 1)
        return math.sqrt(var * 60.0)

    def book_fill(self, side, price, size, sell=False, fee=0.0):
        """A fill or taker close of `size` at YES `price`: side "bid" makes YES - NO grow, "ask" shrink. sell=True:
        the token held was sold (ask = SELL YES, bid = SELL NO), the same as buying the other one and merging."""
        if sell and side == "ask":
            self.yes -= size; self.cash += size * price
        elif sell:
            self.no -= size; self.cash += size * (1 - price)
        elif side == "bid":
            self.yes += size; self.cash -= size * price
        else:
            self.no += size; self.cash -= size * (1 - price)
        self.cash -= fee

    def mtm(self):
        return self.cash + (self.yes * self.mid + self.no * (1 - self.mid) if self.mid is not None else 0.0)

    def mtm_mark(self):
        """Phase 6: the mark-to-market at the last narrow-book mid (the mid when the book was never narrow): what the
        loss limits use, so a one-sided book cannot trip them."""
        m = self.mark if self.mark is not None else self.mid
        return self.cash + (self.yes * m + self.no * (1 - m) if m is not None else 0.0)

    def note_cancelled(self, cur, now, ob=None, oa=None):
        """Phase 8 / H20 v1.1: a cancelled order may still fill (a trade matched before the cancel, reported later).
        Orders that sell the token held cannot grow |YES - NO| and are not kept. When ob/oa are provided (normal
        deep-quote re-price where cancel succeeded cleanly), orders cancelled because the market moved strictly AWAY
        from them (best bid > cancelled bid price, or best ask < cancelled ask price) were never reached and carry
        zero late-fill risk."""
        if cur and not (len(cur) > 4 and cur[4]):
            side = "bid" if self.orders.get("bid") is cur else "ask" if self.orders.get("ask") is cur else None
            if side == "bid" and ob and ob[0][0] > cur[1] + 1e-9:
                return
            if side == "ask" and oa and oa[0][0] < cur[1] - 1e-9:
                return
            if side:
                self.inflight[cur[0]] = [side, float(cur[3]), now]

    def inflight_sizes(self, now, keep_s):
        """Phase 8: (bid, ask) contracts of the cancelled orders of the last keep_s that may still fill."""
        self.inflight = {k: v for k, v in self.inflight.items() if now - v[2] <= keep_s and v[1] > 1e-9}
        return (sum(v[1] for v in self.inflight.values() if v[0] == "bid"),
                sum(v[1] for v in self.inflight.values() if v[0] == "ask"))

    def ref_price(self, now, window_s):
        """Phase 6: reference price of the taker closes: the mean narrow-book mid of the last window_s, else the last
        narrow-book mid, else None."""
        xs = [m for t, m in self.marks if now - t <= window_s]
        return sum(xs) / len(xs) if xs else self.mark

    def exposure(self):
        if self.mid is None:
            return 0.0
        p = self.pos()
        return p * self.mid if p > 0 else -p * (1 - self.mid)

    def locked(self):
        """USDC held in YES + NO pairs until they are merged ($1 a pair)."""
        return max(0.0, min(self.yes, self.no))


class LPTest:
    """The quoting loop. Phase 1 / 1B: a fixed set of markets. Phase 2 and 3 (cfg.phase >= 2, with a SnapStore): the
    portfolio is re-selected every rebalance_h hours inside run(); markets that leave it, lose their reward or come
    within exit_reduce_h of their end quote only the side that reduces the position, and after exit_window_h (or
    within exit_flatten_h of the end) the rest is closed by a taker order. A market is dropped once it is flat."""

    def __init__(self, cfg: LPConfig, ex, journal: Journal, markets, books_fn=books, rewards_fn=rewards_config,
                 log=print, clock=time.time, control_fn=None, store=None, fair=None):
        self.cfg, self.ex, self.j, self.log, self.clock = cfg, ex, journal, log, clock
        self.fair = fair                                # H11: polybot.wxfair.WxFair (refresh(questions, now), value(q, now))
        self.fair_t = -1e18
        self.control_fn = control_fn                    # returns "run" or "stop"; "stop" pulls every quote
        self.paused = False
        self.end_reason = None
        self.books_fn, self.rewards_fn = books_fn, rewards_fn
        self.store = store                              # phase 2: snapshots and rebalances run inside run()
        self.st = {m["cond"]: MarketState(m) for m in markets}
        self.target = set(self.st)                      # the current portfolio; other markets in st are exiting
        self.pending = []                               # (due ts, horizon, cond, side, price, size, sell)
        self.stopped = None
        self.last_sample = 0.0
        self.day = None
        self.win = None                                 # current 30-minute window index
        self.acc = self._new_acc()
        self.win_ticks = 0                              # sample ticks elapsed in current 30-min window (true M1 weight)
        self.win_cap = []                               # active quoting capital of the target portfolio at each sample
        self.win_cap_target = []                        # intended target portfolio capital at each sample (for Util%)
        self.low_util_since = None                      # Checklist #1: timestamp when Util% dropped below util_alert_min
        self.errors = 0
        self.errors_repeated = 0                        # the same error again within ERROR_REPEAT_S (not in errors)
        self.err_last = {}                              # error key -> when it was last counted
        self.close_waits = 0                            # phase 6: taker closes that could not fill (market state, not
                                                        #   an error of the bot: no orders, none above the floor)
        self.closed_pnl = 0.0                           # mark-to-market of the markets that left the test
        self.last_rebalance = None
        self.pending_target = None                      # (markets, summary, ts) from the snapshot task, for step()
        self.last_equity = -1e18                        # live: wallet equity (USDC + positions at mid) every 10 min
        self.equity0 = None                             # phase 4: the first equity of the run (equity_stop)
        self.blocked = {}                               # phase 4: market -> reason; closed and never quoted again
        self.blocked_events = set()                     # phase 6: events whose markets lost event_loss_usd together
        self.event_closed = collections.defaultdict(float)   # phase 6: event -> PnL of its retired markets
        self.liquidating = None                         # phase 4: since when the stop closes every position
        self.status_path = os.path.join(os.path.dirname(getattr(journal.f, "name", "") or "."), "status.json")

    ERROR_REPEAT_S = 1800.0

    def _error(self, msg, key=None, **kw):
        """An error of the run: counted and journaled. The same key again within ERROR_REPEAT_S is counted only in
        errors_repeated (2 Dec live: 3047 errors, a few conditions repeated every minute for hours)."""
        now = self.clock()
        if key is not None:
            t = self.err_last.get(key)
            if t is not None and now - t < self.ERROR_REPEAT_S:
                self.errors_repeated += 1
                return
            self.err_last[key] = now
        self.errors += 1
        self.j.write("error", error=str(msg)[:300], **kw)

    @staticmethod
    def _fresh():
        return {"m1": [], "frac": [], "comp_levels": [], "comp_size": [], "places": 0, "cancels": 0,
                "fills": 0, "contracts": 0.0, "markout60": [], "rebate": 0.0}

    def _new_acc(self):
        return {c: self._fresh() for c in self.st}

    def _a(self, c):
        a = self.acc.get(c)
        if a is None:
            a = self.acc[c] = self._fresh()
        return a

    def _counts_as_open(self, s):
        """Checklist #2: dust (< open_pos_min_frac * N when configured, else < dust_shares) does not consume a
        max_open_pos_markets or max_exiting_open slot."""
        thr = (max(self.cfg.dust_shares, self.cfg.open_pos_min_frac * float(s.m.get("N") or 0.0))
               if self.cfg.open_pos_min_frac > 0 else self.cfg.dust_shares)
        return abs(s.pos()) >= thr - 1e-9

    def _close_window(self, now):
        w = self.win
        per = {}
        mean = lambda xs: sum(xs) / len(xs) if xs else None
        # Sample-weighted window M1 (fixes 1.44x double-count inflation when rebalance swaps markets mid-window:
        # a market present for k of N window ticks contributes sum(m1)/N instead of mean(m1) at 100% weight).
        ticks = max(1, self.win_ticks, max((len(a["m1"]) for a in self.acc.values()), default=1))
        for c, a in self.acc.items():
            m1_w = (sum(a["m1"]) / ticks) if a["m1"] else None
            per[c] = {"m1_usd_day": m1_w, "m1_active_rate": mean(a["m1"]), "frac": mean(a["frac"]),
                      "comp_levels": mean(a["comp_levels"]), "comp_size": mean(a["comp_size"]),
                      "samples": len(a["m1"]), "places": a["places"], "cancels": a["cancels"],
                      "fills": a["fills"], "contracts": a["contracts"], "markout60": a["markout60"],
                      "rebate": a["rebate"]}
            s = self.st.get(c)
            if s is not None and self.cfg.phase >= 2:
                per[c].update(k=s.m.get("k"), exiting=s.exit_since is not None)
        tot = sum(v["m1_usd_day"] or 0.0 for v in per.values())
        extra = {}
        if self.cfg.phase >= 2:
            cap_act = mean(self.win_cap)
            cap_tgt = mean(self.win_cap_target)
            util = round(cap_act / cap_tgt, 4) if (cap_act is not None and cap_tgt and cap_tgt > 0) else None
            extra = {"cap_target": cap_act, "target_cap": cap_tgt, "util_pct": util,
                     "target": len(self.target),
                     "exiting": sum(1 for s in self.st.values() if s.exit_since is not None),
                     "exiting_open": sum(1 for s in self.st.values()
                                         if s.exit_since is not None and self._counts_as_open(s))}
        self.j.write("window", ts=now, start=w * self.cfg.window_s, end=(w + 1) * self.cfg.window_s,
                     m1_usd_day=tot, markets=per, pnl=self.pnl(), errors=self.errors, **extra)
        self.acc = self._new_acc()
        self.win_ticks = 0
        self.win_cap = []
        self.win_cap_target = []

    def pnl(self):
        return self.closed_pnl + sum(s.mtm() for s in self.st.values())

    def pnl_mark(self):
        """Phase 6: the PnL the loss stop uses (narrow-book marks)."""
        return self.closed_pnl + sum(s.mtm_mark() for s in self.st.values())

    def restore(self, events):
        """Rebuild positions and cash of a resumed run from its own journal (fills, merges, closing orders), so a
        restart keeps the position limit and the mark-to-market stop. Phase 2: the markets (portfolio and exiting
        ones) come from the rebalance events. Returns the number of fills replayed."""
        n = 0
        for e in events:
            ev = e["event"]
            if ev == "rebalance":
                exiting = e.get("exiting") or {}
                for c, m in (e.get("markets") or {}).items():
                    s = self.st.get(c)
                    if s is None:
                        s = self.st[c] = MarketState(m)
                    else:
                        s.set_market(m)
                    s.exit_since = exiting.get(c)
                self.target = set(e.get("target") or [])
                self.last_rebalance = e["ts"]
                continue
            if ev == "exit":
                s = self.st.get(e.get("mkt"))
                if s is not None and s.exit_since is None:
                    s.exit_since = e["ts"]
                    s.exit_reason = e.get("reason", "")
                continue
            if ev == "retired":
                if self.st.pop(e["mkt"], None) is not None:
                    self.closed_pnl += e.get("pnl", 0.0)
                    if e.get("ev"):
                        self.event_closed[e["ev"]] += e.get("pnl", 0.0)
                continue
            if ev == "block":
                self.blocked[e["mkt"]] = e.get("reason", "")
                if e.get("reason") == "event loss" and e.get("ev"):
                    self.blocked_events.add(e["ev"])
                continue
            if ev == "equity":
                if self.equity0 is None:
                    self.equity0 = e.get("equity")
                continue
            if ev == "stop":                            # a stop survives a restart (2 Dec live: a restart forgot it)
                self.stopped = e.get("reason") or "stop"
                continue
            if ev == "liquidate":
                self.liquidating = e["ts"]
                continue
            if ev == "liquidated":
                self.liquidating = None
                continue
            s = self.st.get(e.get("mkt"))
            if s is None:
                continue
            if ev in ("fill", "flatten"):
                s.book_fill(e["side"], e["price"], e["size"], sell=bool(e.get("sell")), fee=e.get("fee", 0.0))
                s.lot_update(e.get("fill_ts", e.get("ts", 0.0)), e["size"] if e["side"] == "bid" else -e["size"],
                             price=None if e.get("sell") else e.get("price"))
                n += ev == "fill"
            elif ev == "unfill":                        # a fill whose trade failed on chain (live)
                s.book_fill(e["side"], e["price"], -e["size"], sell=bool(e.get("sell")))
                s.lot_update(e.get("fill_ts", e.get("ts", 0.0)), -e["size"] if e["side"] == "bid" else e["size"])
            elif ev == "merge":
                s.yes -= e["pairs"]; s.no -= e["pairs"]; s.cash += e["pairs"]
            elif ev == "reconcile" and "cash_adj" in e:
                ch = e.get("chain") or [s.yes, s.no]
                s.yes, s.no = float(ch[0]), float(ch[1])
                s.cash += float(e["cash_adj"])
                if abs(s.pos()) < self.cfg.dust_shares and self.cfg.inv_fifo:
                    s.lots = []
                    s.entry_lots = []
        if n or self.last_rebalance is not None:
            self.j.write("restored", fills=n, positions={c: [x.yes, x.no, round(x.cash, 6)] for c, x in self.st.items()})
        return n

    async def reconcile(self):
        """Live: adopt the on-chain YES / NO balances when they differ from the tracked position (a fill we
        never saw, or a restart without the journal). Cash is shared across markets and is not reconciled."""
        if not hasattr(self.ex, "balances"):
            return
        for cond, s in self.st.items():
            try:
                yes, no = await self._balances(s.m)
                s.wallet_cap = (self.clock(), yes, no)
            except Exception as e:
                self.log(f"balance read failed for {cond[:10]}: {e!r}")
                continue
            self._adopt(s, yes, no, "reconcile")

    async def _balances(self, m):
        """Live wallet shares of market m, the exchange's cache refreshed first (phase 8, 2 Dec)."""
        try:
            return await self.ex.balances(m, fresh=True)
        except TypeError:                                # an executor without the refresh (tests, research)
            return await self.ex.balances(m)

    ADOPT_AFTER_FILL_S = 60.0

    def _apply_adopt(self, s, yes, no, why, now, resync=False):
        old_y, old_n = s.yes, s.no
        dy, dn = yes - old_y, no - old_n
        px = s.mark if s.mark is not None else (s.mid if s.mid is not None else float(s.m.get("mid") or 0.5))
        cash_adj = 0.0
        if self.cfg.adopt_cash_neutral:
            # Debit/credit cash on upward adoption (dust re-entry / unseen fill) and large (>1 share) resyncs so
            # MTM never fabricates phantom PnL; keep small fee trims (0 < -d <= 1.0) reflected as real loss.
            adj_y = dy if (dy > 0 or dy < -1.0) else 0.0
            adj_n = dn if (dn > 0 or dn < -1.0) else 0.0
            cash_adj = -(adj_y * px + adj_n * (1.0 - px))
            s.cash += cash_adj
        extra = {"cash_adj": round(cash_adj, 6)}
        if resync:
            extra["resync"] = True
        self.j.write("reconcile", mkt=s.m["cond"], tracked=[old_y, old_n], chain=[yes, no], why=why, **extra)
        s.yes, s.no = yes, no
        if abs(s.pos()) < self.cfg.dust_shares and self.cfg.inv_fifo:
            s.lots = []
            s.entry_lots = []
        elif self.cfg.inv_fifo:
            dq = (yes - no) - (old_y - old_n)
            if abs(dq) > 0.01:
                s.lot_update(now, dq, price=px if dq * (yes - no) > 0 else None)

    def _adopt(self, s, yes, no, why="wallet"):
        """Phase 8 / H20 v1.2: align tracked YES / NO with wallet without fabricating PnL or double-counting fills.
        Not within ADOPT_AFTER_FILL_S of a fill. When wallet < tracked by more than max(1, 10%), logs an error and
        keeps tracked (protects against a single broken 0 read), breaking persistent deadlocks only after
        adopt_resync_checks agreeing checks over >= adopt_resync_s (2x stricter for all-zero reads). When wallet >
        tracked with recent order activity and adopt_up_delay_s > 0, defers adoption so list_account_trades reports
        the fill first (prevents the 40/0 double-count race)."""
        now = self.clock()
        if now - s.last_fill < self.ADOPT_AFTER_FILL_S:
            return
        far = lambda w, t: t - w > max(1.0, 0.1 * abs(t))   # the wallet well below the tracked position
        if far(yes, s.yes) or far(no, s.no):            # a broken read must not wipe a position (2 Dec live: the
            self._error(f"wallet and tracked position differ ({why}): tracked {s.yes:.2f} / "   # v2 tokens read 0):
                        f"{s.no:.2f}, wallet {yes:.2f} / {no:.2f}; not adopted",              # an error, the
                        key=("adopt", s.m["cond"]), mkt=s.m["cond"])                         # tracked one kept
            s.wallet_over_since = None
            if self.cfg.adopt_resync_checks > 0:
                zero_read = yes < 1e-6 and no < 1e-6
                need_n = self.cfg.adopt_resync_checks * (2 if zero_read else 1)
                need_s = self.cfg.adopt_resync_s * (2 if zero_read else 1)
                st = s.short_streak
                if st is None or abs(yes - st[3]) > 0.1 or abs(no - st[4]) > 0.1:
                    s.short_streak = [1, now, now, yes, no]
                elif now - st[2] >= 30.0:
                    st[0] += 1
                    st[2] = now
                if s.short_streak[0] >= need_n and now - s.short_streak[1] >= need_s:
                    self.log(f"wallet/tracked persistent desync resynced ({why}): "
                             f"{s.yes:.2f}/{s.no:.2f} -> {yes:.2f}/{no:.2f} after {s.short_streak[0]} checks")
                    self._apply_adopt(s, yes, no, why, now, resync=True)
                    s.short_streak = None
            return
        s.short_streak = None
        if abs(yes - s.yes) <= 0.01 and abs(no - s.no) <= 0.01:
            s.wallet_over_since = None
            return
        up = yes > s.yes + 0.01 or no > s.no + 0.01
        if up and self.cfg.adopt_up_delay_s > 0:
            recent_act = any(s.orders.values()) or bool(s.inflight) or (
                why != "reconcile" and now - s.last_order_activity < self.cfg.adopt_up_delay_s)
            if recent_act:
                if s.wallet_over_since is None:
                    s.wallet_over_since = now
                    return
                if now - s.wallet_over_since < self.cfg.adopt_up_delay_s:
                    return
        s.wallet_over_since = None
        self._apply_adopt(s, yes, no, why, now, resync=False)

    def apply_fill(self, f):
        s = self.st[f["mkt"]]
        a = self._a(f["mkt"])
        a["fills"] += 1
        a["contracts"] += f["size"]
        s.book_fill(f["side"], f["price"], f["size"], sell=bool(f.get("sell")))
        s.lot_update(f["ts"], f["size"] if f["side"] == "bid" else -f["size"],
                     price=None if f.get("sell") else f.get("price"))
        if f["order"] in s.inflight:                    # phase 8: a cancelled order filled after all
            s.inflight[f["order"]][1] -= f["size"]
        s.last_fill = self.clock()
        s.wallet_over_since = None
        s.short_streak = None
        grows = (f["side"] == "bid") == (s.pos() > 0)
        if self.cfg.fill_cooldown_s > 0 and grows:      # an informed sweep: do not stand in its way again at once
            s.cool[f["side"]] = f["ts"] + self.cfg.fill_cooldown_s
        o = s.orders[f["side"]]
        if f.get("done") and o and o[0] == f["order"]:
            s.orders[f["side"]] = None
        is_sell = bool(f.get("sell"))
        for h in (60, 600, 1800):                       # 1800 s: H13 criterion 3 (research/PREREG_H13.md)
            self.pending.append((f["ts"] + h, h, f["mkt"], f["side"], f["price"], f["size"], is_sell))
        # maker rebate: a share of the taker fee rate x p x (1 - p) per contract (estimate; feeSchedule of the market)
        p = f["price"] if f["side"] == "bid" else 1 - f["price"]
        rebate = f["size"] * float(s.m.get("fee_rate") or 0.0) * p * (1 - p) * float(s.m.get("rebate_rate") or 0.0)
        a["rebate"] += rebate
        extra = {"rebate": round(rebate, 6)} if self.cfg.phase >= 2 else {}
        if f.get("sell"):
            extra["sell"] = True
        if "ahead" in f:                                # paper queue model: contracts in front when it filled
            extra["ahead"] = f["ahead"]
        self.j.write("fill", mkt=f["mkt"], side=f["side"], price=f["price"], size=f["size"], fill_ts=f["ts"],
                     order=f["order"], **extra)

    def apply_unfill(self, f):
        """Live: a fill counted earlier whose trade failed on chain (LiveExec.fills): the position, cash and lots
        go back, its pending markouts are dropped, an "unfill" event is journaled (restore() replays it)."""
        s = self.st[f["mkt"]]
        a = self._a(f["mkt"])
        a["contracts"] -= f["size"]
        s.book_fill(f["side"], f["price"], -f["size"], sell=bool(f.get("sell")))
        s.lot_update(f["ts"], -f["size"] if f["side"] == "bid" else f["size"])
        if f["order"] in s.inflight:
            s.inflight[f["order"]][1] += f["size"]
        drop = {60, 600, 1800}
        is_sell = bool(f.get("sell"))
        keep = []
        for p in reversed(self.pending):                # the newest markouts of that fill
            p_sell = bool(p[6]) if len(p) > 6 else False
            if p[1] in drop and p[2:6] == (f["mkt"], f["side"], f["price"], f["size"]) and p_sell == is_sell:
                drop.discard(p[1])
                continue
            keep.append(p)
        self.pending = keep[::-1]
        self.j.write("unfill", mkt=f["mkt"], side=f["side"], price=f["price"], size=f["size"], fill_ts=f["ts"],
                     order=f["order"], **({"sell": True} if f.get("sell") else {}))

    def due_markouts(self, now):
        keep = []
        for item in self.pending:
            due, h, cond, side, price, size = item[:6]
            sell = bool(item[6]) if len(item) > 6 else False
            s = self.st.get(cond)
            if s is None:
                continue
            t_l, later = next(((t, m) for t, m in s.mids if t >= due), (None, None))
            if later is None:
                if now - due <= 600:
                    keep.append((due, h, cond, side, price, size, sell))
                continue                                # otherwise no book sample after the horizon: dropped
            mk = (later - price) if side == "bid" else (price - later)
            self.j.write("markout", mkt=cond, horizon=h, side=side, price=price, size=size, mid=later,
                         markout=mk, sell=sell)
            if h == 60:
                self._a(cond)["markout60"].append([round(100 * mk, 3), size])
            elif h == 600 and any(t == t_l for t, _ in s.marks):   # the kill counts narrow books only
                s.mk_usd += mk * size
        self.pending = keep

    # ---- phase 2: portfolio changes and exits

    def apply_rebalance(self, target, summary, now):
        """New target portfolio: new markets start quoting at their size, markets whose size changed re-quote at
        the new size, markets no longer in the target start their exit. Written to the journal with every market
        dict, so a restart rebuilds the same state."""
        want = {m["cond"]: m for m in target if m["cond"] not in self.blocked and m.get("event") not in self.blocked_events}
        # Checklist #4 & #7: cap concurrent open-position exits at max_exiting_open (flat exits retire immediately
        # without consuming a slot). Weakest-yield (<$1/$100/d) open markets enter exiting first; excess open
        # markets stay in target until an exiting slot frees up, trimming lowest-yield new additions to stay in budget.
        if self.cfg.max_exiting_open > 0:
            cur_ex_open = sum(1 for c, s in self.st.items()
                              if c not in want and s.exit_since is not None and self._counts_as_open(s))
            to_exit_open = [c for c, s in self.st.items()
                            if c not in want and s.exit_since is None and self._counts_as_open(s)]
            to_exit_open.sort(key=lambda c: (
                float(self.st[c].m.get("m1_usd_day") or 0.0) / max(float(self.st[c].m.get("quote_cap") or 19.0), 1e-9),
                c,
            ))
            allow = max(0, self.cfg.max_exiting_open - cur_ex_open)
            retained = to_exit_open[allow:]
            if retained:
                for c in retained:
                    want[c] = self.st[c].m
                # Trim lowest-yield brand-new flat additions if retaining pushed total quote_cap above budget
                new_cands = [c for c in want if c not in self.st]
                new_cands.sort(key=lambda c: (
                    float(want[c].get("m1_usd_day") or 0.0) / max(float(want[c].get("quote_cap") or 19.0), 1e-9),
                    c,
                ))
                while new_cands and sum(float(m.get("quote_cap") or 0.0) for m in want.values()) > self.cfg.quote_budget_usd + 1e-9:
                    drop_c = new_cands.pop(0)
                    want.pop(drop_c, None)
        added, resized, retired, back = [], [], [], []
        for c, m in want.items():
            s = self.st.get(c)
            if s is None:
                self.st[c] = MarketState(m)
                self._a(c)
                added.append(c)
                continue
            if s.exit_since is not None:
                s.exit_since = None
                s.exit_reason = ""
                back.append(c)
            if abs(s.m["N"] - m["N"]) > 1e-9:
                resized.append(c)
            s.set_market(m)
        for c, s in self.st.items():
            if c not in want and s.exit_since is None:
                s.exit_since = now
                s.exit_reason = "rebalance"
                retired.append(c)
        self.target = set(want)
        self.last_rebalance = now
        cap = sum(float(m.get("quote_cap") or 0.0) for m in want.values())
        self.j.write("rebalance", ts=now, target=sorted(want), added=added, resized=resized, retired=retired, back=back,
                     quote_cap=cap, summary=summary, markets={c: s.m for c, s in self.st.items()},
                     exiting={c: s.exit_since for c, s in self.st.items() if s.exit_since is not None})
        self.log(f"rebalance: {len(want)} markets, quote capital ${cap:.0f}, predicted M1 "
                 f"${sum(float(m.get('m1_usd_day') or 0.0) for m in want.values()):.2f}/day; +{len(added)} new, "
                 f"{len(resized)} resized, {len(retired)} exiting; available {summary.get('available_markets', '?')} "
                 f"markets, ${summary.get('available_cap', 0):.0f} of quotes, M1 ${summary.get('available_m1', 0):.2f}/day")

    def _event_lost(self, ev):
        """Phase 6: the markets of event ev (live and retired) lost event_loss_usd together, or it is blocked."""
        if not ev or self.cfg.event_loss_usd <= 0:
            return False
        if ev in self.blocked_events:
            return True
        tot = self.event_closed.get(ev, 0.0) + sum(x.mtm_mark() for x in self.st.values() if x.m.get("event") == ev)
        return tot < -self.cfg.event_loss_usd

    def _exit_quotes(self, s, ob, oa, now=None):
        """Reduce-only quotes of an exiting market: join the best price on the side that shrinks |YES - NO|, for at
        most the position (no flip); nothing below dust_shares. Phase 6: with no order on that side, the quote rests
        at the reference price (at least a tick from the other side); from hold_until_h of the measured day no quote
        (the rest is held to resolution)."""
        pos = s.pos()
        none = ({"bid": None, "ask": None}, {"bid": 0.0, "ask": 0.0})
        if abs(pos) < self.cfg.dust_shares:
            return none
        if now is not None and self._past_hold(s, now):
            return none
        q = round(min(s.m["N"], abs(pos)), 2)
        tick = s.m.get("tick") or 0.01
        ref = s.ref_price(now, self.cfg.ref_window_s) if now is not None and self.cfg.taker_floor < 1.0 else None
        if pos > 0:
            if oa:
                px = self._reduce_price("ask", ob, oa, tick)
            elif ref is not None:
                px = max(math.ceil(ref / tick - 1e-9) * tick, (ob[0][0] + tick) if ob else tick)
            else:
                return none
            return {"bid": None, "ask": round(min(px, 1 - tick), 6)}, {"bid": 0.0, "ask": q}
        if ob:
            px = self._reduce_price("bid", ob, oa, tick)
        elif ref is not None:
            px = min(math.floor(ref / tick + 1e-9) * tick, (oa[0][0] - tick) if oa else 1 - tick)
        else:
            return none
        return {"bid": round(max(px, tick), 6), "ask": None}, {"bid": q, "ask": 0.0}

    def _entry_exit_quotes(self, s, ob, oa, now=None):
        """H20 flip-to-maker exit: quote ONLY the reducing post-only SELL side at entry + exit_at_entry_ticks
        ticks of profit, clamped so it never crosses the opposing touch (never chasing the mid down)."""
        pos = s.pos()
        none = ({"bid": None, "ask": None}, {"bid": 0.0, "ask": 0.0})
        if abs(pos) < self.cfg.dust_shares:
            return none
        if now is not None and self._past_hold(s, now):
            return none
        entry = s.avg_entry_yes()
        if entry is None:
            return self._exit_quotes(s, ob, oa, now)
        # H20 v1.2 Tier 2 fallback: after exit_entry_max_h OR adverse mid move >= exit_entry_max_adverse_c,
        # drop static entry+1 anchor and join touch (still 0% maker fee) before the next forecast run hits.
        if (now is not None and self.cfg.exit_entry_max_h > 0
                and s.pos_since is not None and now - s.pos_since >= self.cfg.exit_entry_max_h * 3600):
            return self._exit_quotes(s, ob, oa, now)
        if self.cfg.exit_entry_max_adverse_c > 0 and s.mid is not None:
            adverse = (entry - s.mid) if pos > 0 else (s.mid - entry)
            if adverse * 100.0 >= self.cfg.exit_entry_max_adverse_c - 1e-9:
                return self._exit_quotes(s, ob, oa, now)
        tick = s.m.get("tick") or 0.01
        d = self.cfg.exit_at_entry_ticks * tick
        q = round(abs(pos), 2)
        if pos > 0:
            target = math.ceil((entry + d) / tick - 1e-9) * tick
            floor = (ob[0][0] + tick) if ob else tick
            px = round(min(max(target, floor), 1 - tick), 6)
            if ob and px <= ob[0][0] + 1e-9:
                return none
            return {"bid": None, "ask": px}, {"bid": 0.0, "ask": q}
        target = math.floor((entry - d) / tick + 1e-9) * tick
        ceil_px = (oa[0][0] - tick) if oa else (1 - tick)
        px = round(max(min(target, ceil_px), tick), 6)
        if oa and px >= oa[0][0] - 1e-9:
            return none
        return {"bid": px, "ask": None}, {"bid": q, "ask": 0.0}

    def _past_hold(self, s, now):
        """Phase 6: the weather market is at or past hold_until_h of its measured day (no more quotes)."""
        if self.cfg.hold_until_h >= 1e8:
            return False
        h = wx_local_hours(s.m.get("q"), now)
        return h is not None and h >= self.cfg.hold_until_h

    def _reduce_price(self, side, ob, oa, tick):
        """Price of a quote that reduces the position: exit_improve_ticks inside the spread, never at or through the
        other side; the best price when the spread is one tick (or there is no other side)."""
        n = self.cfg.exit_improve_ticks
        if side == "ask":
            best = oa[0][0]
            if n <= 0 or not ob:
                return best
            return round(max(best - n * tick, ob[0][0] + tick), 6) if best - ob[0][0] > tick + 1e-9 else best
        best = ob[0][0]
        if n <= 0 or not oa:
            return best
        return round(min(best + n * tick, oa[0][0] - tick), 6) if oa[0][0] - best > tick + 1e-9 else best

    async def _flatten(self, s, now, ob, oa, reason="", qty=None):
        """Close the position of an exiting market with a taker order: BUY NO against the YES bids when long YES,
        BUY YES against the YES asks when long NO; the pairs are merged afterwards (phase 4: SELL of the token held).
        Phase 6: never past the reference price -/+ taker_floor; when no order is within it (or there is no
        reference), nothing is sent, the reduce-only quote keeps resting and the next try is in flatten_retry_s.
        A close that could not fill is market state (close_waits, a "close_wait" event), not an error of the bot."""
        pos = s.pos()
        side = "ask" if pos > 0 else "bid"
        want = round(min(abs(pos), qty) if qty else abs(pos), 2)
        limit = None
        if self.cfg.taker_floor < 1.0:
            ref = s.ref_price(now, self.cfg.ref_window_s)
            levels = ob if side == "ask" else oa
            if ref is None:
                return self._close_wait(s, now, reason, side, want, "no reference", "the book was never narrow")
            limit = ref - self.cfg.taker_floor if side == "ask" else ref + self.cfg.taker_floor
            if not levels:
                return self._close_wait(s, now, reason, side, want, "empty book",
                                        f"no {'bids' if side == 'ask' else 'asks'}; reference {ref:.3f}")
            best = levels[0][0]
            if (best < limit - 1e-9) if side == "ask" else (best > limit + 1e-9):
                return self._close_wait(s, now, reason, side, want, "beyond the floor",
                                        f"best {best:.3f}, limit {limit:.3f} (reference {ref:.3f})")
        for side_ in ("bid", "ask"):
            cur = s.orders[side_]
            if cur:
                res = await self.ex.cancel(s.m, cur[0])
                for o in (s.orders.values() if res == "market" else [cur]):
                    s.note_cancelled(o, now)
                s.orders = {"bid": None, "ask": None} if res == "market" else dict(s.orders, **{side_: None})
                s.last_order_activity = now
                self.j.write("cancel", mkt=s.m["cond"], side=side_, price=cur[1], scope=res)
        kw = {"sell": True} if self.cfg.sell_to_reduce else {}
        if limit is not None:
            kw["limit"] = round(limit, 6)
        entry_before = s.avg_entry_yes()
        r = await self.ex.take(s.m, side, want, ob, oa, **kw)
        if r is not None and r.get("size", 0.0) <= 1e-9:
            return self._close_wait(s, now, reason, side, want, "not filled", r.get("unfilled") or "nothing filled")
        if not r:
            s.flatten_retry_at = now + self.cfg.flatten_retry_s
            self._error(f"taker close failed ({reason}): {s.m.get('q', s.m['cond'])[:60]} "
                        f"{side} {want:.2f}; next try in {self.cfg.flatten_retry_s:.0f} s", key=("flatten", s.m["cond"]))
            return
        s.wait = None
        s.book_fill(side, r["price"], r["size"], sell=bool(r.get("sell")), fee=r.get("fee", 0.0))
        s.lot_update(now, r["size"] if side == "bid" else -r["size"], price=None if r.get("sell") else r["price"])
        mid = s.mid if s.mid is not None else r["price"]
        # cost against the mid: buying YES above it ("bid") or selling YES (buying NO) below it ("ask"), plus the fee
        loss = r["size"] * ((r["price"] - mid) if side == "bid" else (mid - r["price"])) + r.get("fee", 0.0)
        self.j.write("flatten", mkt=s.m["cond"], side=side, price=r["price"], size=r["size"], fee=r.get("fee", 0.0),
                     sell=bool(r.get("sell")), mid=s.mid, cost=round(-loss, 6), hours_left=round(s.hours_left(now), 3),
                     since_exit_h=round((now - s.exit_since) / 3600, 3) if s.exit_since else None, reason=reason,
                     held_h=round((now - s.pos_since) / 3600, 3) if s.pos_since else None, limit=limit)
        if abs(s.pos()) < self.cfg.dust_shares:
            s.pos_since = None
        if self.cfg.block_after_taker_loss and s.m["cond"] not in self.blocked:
            adverse_c = (((entry_before - r["price"]) if side == "ask" else (r["price"] - entry_before)) * 100.0
                         if entry_before is not None else 0.0)
            if s.mtm_mark() < -0.50 or (entry_before is not None and adverse_c >= 1.0):
                cond = s.m["cond"]
                self.blocked[cond] = "taker loss"
                self.target.discard(cond)
                self.j.write("block", mkt=cond, reason="taker loss", pnl=round(s.mtm(), 4),
                             markout_usd=round(s.mk_usd, 4), ev=s.m.get("event"))
                self.log(f"market blocked (taker loss): {s.m.get('q', cond)[:60]}; its PnL {s.mtm():.2f}, "
                         f"600 s markouts {s.mk_usd:.2f}")

    def _close_wait(self, s, now, reason, side, want, kind, detail):
        """A taker close that cannot fill now: retried in flatten_retry_s; journaled when its kind changes or every
        15 minutes (the attempts in between are counted)."""
        s.flatten_retry_at = now + self.cfg.flatten_retry_s
        self.close_waits += 1
        kind0, t0, n0 = s.wait or (None, -1e18, 0)
        if kind != kind0 or now - t0 >= 900:
            self.j.write("close_wait", mkt=s.m["cond"], reason=reason, kind=kind, detail=detail, side=side, size=want,
                         attempts=n0 + 1)
            s.wait = (kind, now, 0)
        else:
            s.wait = (kind0, t0, n0 + 1)

    def _drop_finished(self):
        """Exiting markets with no position (below dust), no orders, no unmerged pairs and no pending markout
        leave the test; their mark-to-market moves to closed_pnl."""
        for cond, s in list(self.st.items()):
            if s.exit_since is None or abs(s.pos()) >= self.cfg.dust_shares or s.orders["bid"] or s.orders["ask"]:
                continue
            if min(s.yes, s.no) >= self.cfg.dust_shares or any(p[2] == cond for p in self.pending):
                continue
            pnl = s.mtm()
            self.closed_pnl += pnl
            if s.m.get("event"):
                self.event_closed[s.m["event"]] += pnl
            del self.st[cond]
            self.j.write("retired", mkt=cond, pnl=pnl, yes=s.yes, no=s.no, ev=s.m.get("event"))

    async def snapshot_tick(self, now):
        """Phase 2, one pass of the snapshot task: a snapshot when one is due; then, if rebalance_h has passed since
        the last rebalance (or there was none) and the store is warm, a new target for step() to apply."""
        if self.store.due(now):
            sm = await asyncio.to_thread(self.store.take, now)
            self.j.write("snapshot", **sm)
            now = self.clock()
        if self.pending_target is None and self.store.warm(now) and (
                self.last_rebalance is None or now - self.last_rebalance >= self.cfg.rebalance_h * 3600 - 60):
            target, summary = await asyncio.to_thread(self.store.rank, now, set(self.target))
            self.pending_target = (target, summary, now)

    async def _snapshots(self):
        while True:
            try:
                await self.snapshot_tick(self.clock())
            except asyncio.CancelledError:
                raise
            except Exception as e:                       # the public API failed even after retries
                self._error("snapshot: " + repr(e), key=("snapshot", type(e).__name__))
                await asyncio.sleep(300)
                continue
            await asyncio.sleep(5)

    # ---- the loop

    @staticmethod
    def _wallet_short(s, yes, no):
        far = lambda w, t: t - w > max(1.0, 0.1 * abs(t))
        return far(yes, s.yes) or far(no, s.no)

    @staticmethod
    def _wallet_diff(s, yes, no):
        return abs(yes - s.yes) > 0.01 or abs(no - s.no) > 0.01

    async def _poll_fills(self, now):
        for f in await self.ex.fills([s.m for s in self.st.values()]):
            if f["mkt"] not in self.st:
                continue
            if f.get("reversal"):                       # live: a counted trade failed on chain
                self.apply_unfill(f)
                s = self.st[f["mkt"]]
                cur = s.orders.get(f["side"])
                res = await self.ex.cancel(s.m, f["order"])   # the order may rest again: it is not quoted any more
                if cur and cur[0] == f["order"]:
                    s.note_cancelled(cur, now)
                    s.orders[f["side"]] = None
                if res == "market":
                    for o in s.orders.values():
                        if o:
                            s.note_cancelled(o, now)
                    s.orders = {"bid": None, "ask": None}
                continue
            self.apply_fill(f)

    async def step(self, now, cfgs):
        w = int(now // self.cfg.window_s)               # close the window before anything of this step is counted
        if self.win is None:
            self.win = w
        elif w != self.win:
            self._close_window(now)
            self.win = w
        if self.pending_target is not None:
            target, summary, t = self.pending_target
            self.pending_target = None
            self.apply_rebalance(target, summary, t)
        p2 = self.cfg.phase >= 2
        if self.fair is not None and self.cfg.fv_on and now - self.fair_t >= self.cfg.fv_refresh_s:
            self.fair_t = now
            try:
                await asyncio.to_thread(self.fair.refresh, [s.m.get("q", "") for s in self.st.values()], now)
            except Exception as e:
                self.log(f"fair value refresh failed: {e!r:.200}")
        bk = await asyncio.to_thread(self.books_fn, [s.m["yes"] for s in self.st.values()])
        live_early_fills = self.cfg.phase >= 20 and getattr(self.ex, "in_book", False)
        if live_early_fills:
            await self._poll_fills(now)
            if getattr(self.ex, "needs_reconcile", False):
                self.ex.needs_reconcile = False
                await self.reconcile()
        over, over_mkts = False, set()
        if self.cfg.reserve_free_cash_guard:
            inv_usd = sum(s.exposure() + (s.locked() if self.cfg.reserve_counts_pairs else 0.0)
                          for s in self.st.values())
            avail = max(0.0, self.cfg.capital_usd + min(0.0, self.pnl()) - inv_usd - 5.0)
            active = [(c, s) for c, s in self.st.items()
                      if s.exit_since is None and not (self.cfg.sell_to_reduce and abs(s.pos()) >= self.cfg.dust_shares)]
            active.sort(key=lambda kv: (
                0 if any(kv[1].orders.values()) else 1,
                -float(kv[1].m.get("m1_usd_day") or 0.0) / max(float(kv[1].m.get("quote_cap") or 1.0), 1e-9),
                kv[0],
            ))
            for c, s in active:
                need = float(s.m.get("quote_cap") or s.m["N"])
                if avail >= need - 1e-9:
                    avail -= need
                else:
                    over_mkts.add(c)
        else:
            reserve = self.cfg.capital_usd - self.cfg.quote_budget_usd
            over = sum(s.exposure() + (s.locked() if self.cfg.reserve_counts_pairs else 0.0)
                       for s in self.st.values()) >= reserve
        if self.cfg.max_open_pos_markets > 0:
            open_pos_mkts = sum(1 for x in self.st.values() if self._counts_as_open(x))
            if open_pos_mkts >= self.cfg.max_open_pos_markets:
                for c, x in self.st.items():
                    if not self._counts_as_open(x):
                        over_mkts.add(c)
        sample = now - self.last_sample >= self.cfg.sample_s
        for cond, s in list(self.st.items()):
            b = bk.get(s.m["yes"])
            if not b:
                continue
            bids, asks, tick = b
            # our own resting orders are removed from the book before it is read, but only on the exchange
            # (paper orders are not in it) and only once they have had a poll interval to show up
            def mine(side):
                o = s.orders[side]
                if not o or not getattr(self.ex, "in_book", False) or now - o[2] < self.cfg.poll_s:
                    return {}
                return {round(o[1], 4): o[3]}
            ob, oa = without_mine(bids, mine("bid")), without_mine(asks, mine("ask"))
            s.book = (ob, oa)
            if hasattr(self.ex, "observe"):             # paper queue model (H13): the queue in front of our orders
                self.ex.observe(cond, ob, oa, now)
            narrow = False
            if ob and oa:
                s.mid = (ob[0][0] + oa[0][0]) / 2
                s.mids = (s.mids + [(now, s.mid)])[-400:]
                narrow = oa[0][0] - ob[0][0] <= self.cfg.narrow_spread + 1e-9
                if narrow:                              # phase 6: the prices the limits and taker closes trust
                    s.mark = s.mid
                    s.marks = [x for x in s.marks if now - x[0] <= 3600] + [(now, s.mid)]
            if p2 and cond not in self.blocked and s.mid is not None and narrow:   # limits on narrow books only
                why_b = ("market loss" if self.cfg.market_loss_usd > 0 and s.mtm() < -self.cfg.market_loss_usd else
                         "toxic flow" if self.cfg.markout_kill_usd > 0 and s.mk_usd < -self.cfg.markout_kill_usd else
                         "event loss" if self._event_lost(s.m.get("event")) else None)
                if why_b:                               # phase 4: closed now by taker, never quoted again in this run
                    self.blocked[cond] = why_b
                    self.target.discard(cond)
                    self.j.write("block", mkt=cond, reason=why_b, pnl=round(s.mtm(), 4), markout_usd=round(s.mk_usd, 4),
                                 ev=s.m.get("event"))
                    if why_b == "event loss":           # phase 6: every market of the event at once
                        ev = s.m.get("event")
                        self.blocked_events.add(ev)
                        for c2, x in self.st.items():
                            if c2 not in self.blocked and x.m.get("event") == ev:
                                self.blocked[c2] = why_b
                                self.target.discard(c2)
                                self.j.write("block", mkt=c2, reason=why_b, pnl=round(x.mtm(), 4),
                                             markout_usd=round(x.mk_usd, 4), ev=ev)
                    self.log(f"market blocked ({why_b}): {s.m.get('q', cond)[:60]}; its PnL {s.mtm():.2f}, "
                             f"600 s markouts {s.mk_usd:.2f}")
            if cond in cfgs:
                c = cfgs[cond] or {"v": s.m["v"], "min": s.m["min"], "rate": 0.0}
            else:                                       # phase 2: a market added since the last reward refresh
                c = {"v": s.m["v"], "min": s.m["min"], "rate": float(s.m.get("rate") or 0.0) if p2 else 0.0}
            cap = self.cfg.pos_limit_mult * s.m["N"]
            if s.mid is not None and self.cfg.pos_limit_usd < 1e8:
                cap = min(cap, self.cfg.pos_limit_usd / max(s.mid, 1 - s.mid))
            over_c = (cond in over_mkts) if self.cfg.reserve_free_cash_guard else (over or cond in over_mkts)
            if over_c:
                cap = min(cap, abs(s.pos()))           # capital guard: no side may grow the position
            exiting = aged = False
            if p2:
                wxh = wx_local_hours(s.m.get("q"), now) if self.cfg.wx_local_stop_h >= 0 else None
                p6 = (wx_allowed(self.cfg, s.m.get("q"), now)
                      if self.cfg.wx_window_on or self.cfg.wx_cities_allow or self.cfg.wx_cities_block or self.cfg.wx_kinds
                      else (True, "", None))
                why = (f"blocked: {self.blocked[cond]}" if cond in self.blocked else
                       p6[1] if not p6[0] else
                       "early window over" if p6[2] == "after" else
                       "weather measured day" if wxh is not None and wxh >= self.cfg.wx_local_stop_h else
                       "reward removed" if c["rate"] <= 0 else
                       "end near" if self.cfg.exit_at_end and s.hours_left(now) < self.cfg.exit_reduce_h else
                       "mid out of range" if s.mid is not None and not self.cfg.exit_mid_lo <= s.mid <= self.cfg.exit_mid_hi else None)
                if s.exit_since is None and why:
                    s.exit_since = now
                    s.exit_reason = why
                    self.j.write("exit", mkt=cond, reason=why, hours_left=round(s.hours_left(now), 3), mid=s.mid)
                exiting = s.exit_since is not None
                if abs(s.pos()) < self.cfg.dust_shares:
                    s.pos_since = None
                    if self.cfg.inv_fifo:
                        s.lots = []
                        s.entry_lots = []
                elif self.cfg.inv_fifo:
                    s.pos_since = s.lots[0][0] if s.lots else now
                elif s.pos_since is None:
                    s.pos_since = now
                aged = (self.cfg.inv_reduce_h > 0 and s.pos_since is not None
                        and now - s.pos_since >= self.cfg.inv_reduce_h * 3600)
            urgent_exit = exiting and s.exit_reason not in ("", "rebalance")
            flip_exit = (p2 and self.cfg.exit_at_entry_ticks > 0
                         and abs(s.pos()) >= self.cfg.dust_shares and not urgent_exit)
            if flip_exit:
                want, size = self._entry_exit_quotes(s, ob, oa, now)
            elif exiting or aged:
                want, size = self._exit_quotes(s, ob, oa, now)
            else:
                want = dict(zip(("bid", "ask"), targets(ob, oa, tick, c["v"], s.pos(), cap,
                                                        self.cfg.quote_depth_ticks, self.cfg.max_spread_c,
                                                        self.cfg.adaptive_depth)))
                size = {"bid": s.m["N"], "ask": s.m["N"]}
                if p2 and self.cfg.reduce_improve_always and abs(s.pos()) >= self.cfg.dust_shares:
                    red = "ask" if s.pos() > 0 else "bid"
                    if (oa if red == "ask" else ob):       # quoted even outside the zone, at full size N
                        want[red] = self._reduce_price(red, ob, oa, tick)
                pos = s.pos()
                grows = {"bid": pos >= -1e-9, "ask": pos <= 1e-9}
                if self.cfg.vol_risk_usd > 0:           # phase 4: a fill of N may not put more than vol_risk_usd at
                    sig = s.sigma_1h(now)               # risk in a vol_k sigma hour
                    if sig is not None:
                        lim = self.cfg.vol_risk_usd / (self.cfg.vol_k * max(sig, self.cfg.vol_floor))
                        for side in ("bid", "ask"):
                            if want[side] is not None and grows[side] and abs(pos) + s.m["N"] > lim:
                                want[side] = None
                for side in ("bid", "ask"):             # phase 4: no new position into a sweep that just filled us
                    if want[side] is not None and grows[side] and now < s.cool[side]:
                        want[side] = None
            fv_edge = None
            if self.fair is not None and self.cfg.fv_on:
                fv = self.fair.value(s.m.get("q", ""), now)
                if fv is not None and s.mid is not None:
                    fv_edge = fv["p"] - s.mid
                    s.fair = (now, fv["p"], fv_edge)
                    if sample:
                        self.j.write("fair", mkt=cond, p=round(fv["p"], 4), mid=s.mid, edge=round(fv_edge, 4),
                                     m_obs=fv["m_obs"], mu=None if fv["mu"] is None else round(fv["mu"], 2),
                                     sigma=fv["sigma"], h_end=round(fv["h_end"], 2))
                    if not (exiting or aged):
                        if abs(fv_edge) >= self.cfg.fv_pull:
                            want = {"bid": None, "ask": None}   # model and market disagree hard: stand aside
                        elif fv_edge >= self.cfg.fv_one:
                            want["ask"] = None              # YES cheap by the model: do not sell it
                        elif fv_edge <= -self.cfg.fv_one:
                            want["bid"] = None              # YES dear by the model: do not buy it
                elif fv is None and self.cfg.fv_require and s.m.get("q") and _wx_market(s.m.get("q")):
                    want = {"bid": None, "ask": None}       # a weather market without data: not quoted
            if self.stopped or self.paused or (c["rate"] <= 0 and not exiting):
                want = {"bid": None, "ask": None}
            if p2 and not exiting and p6_before(self.cfg, s.m.get("q"), now):
                want = {"bid": None, "ask": None}       # phase 6: the early window has not started yet
            sell = {"bid": False, "ask": False}
            if self.cfg.sell_to_reduce:                 # phase 4: the reducing side sells the token held
                for side, held in (("ask", s.yes), ("bid", s.no)):
                    if want[side] is not None and size[side] > 0 and held >= self.cfg.dust_shares:
                        sell[side] = True
                        size[side] = min(size[side], math.floor(held * 100 + 1e-9) / 100)
            for side in ("bid", "ask"):
                cur = s.orders[side]
                was_sell = len(cur) > 4 and cur[4] if cur else False
                if cur and was_sell:
                    cmp_size = size[side]
                    if s.wallet_cap is not None and now - s.wallet_cap[0] <= 600.0 and s.last_fill <= s.wallet_cap[0]:
                        cap_h = s.wallet_cap[1] if side == "ask" else s.wallet_cap[2]
                        cmp_size = min(cmp_size, math.floor(cap_h * 100 + 1e-9) / 100)
                    same_px = want[side] is not None and abs(cur[1] - want[side]) <= 1e-9
                    resize = (cur[3] < cmp_size - 1e-9) and (
                        not same_px or s.last_fill > cur[2] or now - cur[2] >= 30.0)
                else:
                    resize = abs(cur[3] - size[side]) > 1e-9 if cur else False
                if cur and (want[side] is None or abs(cur[1] - want[side]) > 1e-9 or resize or was_sell != sell[side]):
                    res = await self.ex.cancel(s.m, cur[0])
                    if res == "market":
                        for o in list(s.orders.values()):
                            s.note_cancelled(o, now)
                        s.orders = {"bid": None, "ask": None}
                    else:
                        if self.cfg.quote_depth_ticks > 0 or self.cfg.adaptive_depth:
                            s.note_cancelled(cur, now, ob=ob, oa=oa)
                        else:
                            s.note_cancelled(cur, now)
                        s.orders[side] = None
                    s.last_order_activity = now
                    self.j.write("cancel", mkt=cond, side=side, price=cur[1], scope=res)
                    self._a(cond)["cancels"] += 1
            for side in ("bid", "ask"):
                if s.orders[side] is None and want[side] is not None and size[side] > 0:
                    if sell[side] and now < s.sell_retry_at[side]:
                        continue
                    if self.cfg.pos_hard_mult > 0:         # phase 8: even if every order cancelled in the last
                        ib, ia = s.inflight_sizes(now, self.cfg.inflight_s)   # inflight_s (this step's included)
                        worst = (s.pos() + ib if side == "bid" else -s.pos() + ia) + size[side]   # and this one
                        if worst > self.cfg.pos_hard_mult * s.m["N"] + 1e-9:                    # fill: wait
                            continue
                    if sell[side] and getattr(self.ex, "in_book", False) and hasattr(self.ex, "balances"):
                        try:                               # phase 8 (2 Dec live): sell what the wallet holds
                            yes, no = await self._balances(s.m)
                            s.wallet_cap = (self.clock(), yes, no)
                            if self._wallet_diff(s, yes, no):
                                await self._poll_fills(now)
                                yes, no = await self._balances(s.m)
                                s.wallet_cap = (self.clock(), yes, no)
                        except Exception as e:
                            self.log(f"balance read failed before a sale: {e!r:.150}")
                            continue
                        self._adopt(s, yes, no, "before a sale")
                        held = min(s.yes, yes) if side == "ask" else min(s.no, no)   # never more than the wallet
                        size[side] = min(size[side], math.floor(held * 100 + 1e-9) / 100)
                        if size[side] < self.cfg.dust_shares:
                            continue
                    oid = await self.ex.place(s.m, side, want[side], size[side], **({"sell": True} if sell[side] else {}))
                    if not oid and getattr(self.ex, "last_reject", None):   # phase 8: a refused order is an error
                        rej = self.ex.last_reject
                        if sell[side] and "not enough balance" in str(rej).lower():
                            s.sell_retry_at[side] = now + 15.0
                        self._error(f"place rejected ({side} {size[side]:.2f} at {want[side]}): {rej}",
                                    key=("place", cond, side), mkt=cond)
                        self.ex.last_reject = None
                    if oid:
                        s.orders[side] = (oid, want[side], now, size[side], sell[side])
                        s.last_order_activity = now
                        self.j.write("place", mkt=cond, side=side, price=want[side], size=size[side])
                        self._a(cond)["places"] += 1
            if self.liquidating and abs(s.pos()) >= self.cfg.dust_shares and now >= s.flatten_retry_at:
                await self._flatten(s, now, ob, oa, "stop: liquidate")
            if p2 and not (self.stopped or self.paused) and abs(s.pos()) >= self.cfg.dust_shares:
                due = None
                if cond in self.blocked:
                    due = f"blocked: {self.blocked[cond]}"
                elif fv_edge is not None and abs(fv_edge) >= self.cfg.fv_pull and fv_edge * s.pos() < 0 \
                        and now >= s.flatten_retry_at:
                    due = "fair value against the position"
                elif exiting and now - s.exit_since >= (
                        min(self.cfg.exit_window_h, 1.0)
                        if urgent_exit and self.cfg.exit_at_entry_ticks > 0 else self.cfg.exit_window_h) * 3600:
                    due = "exit window"
                elif exiting and self.cfg.exit_at_end and s.hours_left(now) < self.cfg.exit_flatten_h:
                    due = "end near"
                elif self.cfg.inv_flatten_h > 0 and s.pos_since is not None and now - s.pos_since >= self.cfg.inv_flatten_h * 3600:
                    due = "position held 1 h" if abs(self.cfg.inv_flatten_h - 1.0) < 1e-9 else "position held"
                qty = None
                if due and due.startswith("position held") and self.cfg.inv_fifo:
                    qty = s.aged_qty(now, self.cfg.inv_flatten_h * 3600)   # only the lots older than the limit
                    if qty < self.cfg.dust_shares:
                        due = None
                if due and now < s.flatten_retry_at:
                    due = None
                if due:
                    await self._flatten(s, now, ob, oa, due, qty)
            if sample:
                my_b = s.orders["bid"][1] if s.orders["bid"] else None
                my_a = s.orders["ask"][1] if s.orders["ask"] else None
                sz = s.m["N"] if not (exiting or aged or flip_exit) else max((o[3] for o in s.orders.values() if o), default=0.0)
                frac = m1_fraction(ob, oa, my_b, my_a, sz, c["v"], c["min"])
                # competitors seen in the book: price levels and resting size of other orders inside the zone
                lv = [(p, z) for p, z in ob if s.mid is not None and 0 <= (s.mid - p) * 100 < c["v"] and z + 1e-9 >= c["min"]]
                lv += [(p, z) for p, z in oa if s.mid is not None and 0 <= (p - s.mid) * 100 < c["v"] and z + 1e-9 >= c["min"]]
                self.j.write("m1", ts=now, mkt=cond, frac=frac, usd=c["rate"] * frac * self.cfg.sample_s / 86400,
                             bid=my_b, ask=my_a, mid=s.mid, comp_levels=len(lv), comp_size=sum(z for _, z in lv))
                a = self._a(cond)
                a["m1"].append(c["rate"] * frac); a["frac"].append(frac)
                a["comp_levels"].append(len(lv)); a["comp_size"].append(sum(z for _, z in lv))
        if sample:
            self.win_ticks += 1
        if sample and p2:                               # quote capital of the target portfolio; phase 6: only the
            def quoting(c):                             # markets quoting now (not waiting for their window, exiting
                x = self.st.get(c)                      # or without orders)
                return x is not None and (self.cfg.phase < 6 or (x.exit_since is None and any(x.orders.values())))
            act_cap = sum(float(self.st[c].m.get("quote_cap") or 0.0) for c in self.target if quoting(c))
            tgt_cap = sum(float(self.st[c].m.get("quote_cap") or 0.0) for c in self.target if c in self.st)
            self.win_cap.append(act_cap)
            self.win_cap_target.append(tgt_cap)
            if tgt_cap > 0 and act_cap / tgt_cap < self.cfg.util_alert_min - 1e-9:
                if self.low_util_since is None:
                    self.low_util_since = now
            else:
                self.low_util_since = None
        if not live_early_fills:
            await self._poll_fills(now)
        if getattr(self.ex, "needs_reconcile", False):
            self.ex.needs_reconcile = False
            await self._poll_fills(now)
            await self.reconcile()
        self.due_markouts(now)
        for cond, s in self.st.items():
            pairs = min(s.yes, s.no)
            need = min(s.m["N"], self.cfg.dust_shares) if p2 and s.exit_since is not None else s.m["N"]
            if self.cfg.merge_min_shares > 0:
                need = min(need, self.cfg.merge_min_shares)
            if pairs >= need:
                done = await self.ex.merge(s.m, pairs)
                if done:
                    s.yes -= done; s.no -= done; s.cash += done
                    self.j.write("merge", mkt=cond, pairs=done)
        if self.liquidating:
            left = {c: round(x.pos(), 2) for c, x in self.st.items() if abs(x.pos()) >= self.cfg.dust_shares}
            if not left or now - self.liquidating > self.cfg.liquidate_max_h * 3600:
                self.j.write("liquidated", left=left, pnl=self.pnl())
                self.log(f"liquidation {'done' if not left else 'stopped after the time limit'}: "
                         f"{len(left)} positions left, PnL {self.pnl():.2f}")
                self.liquidating = None
        if p2:
            self._drop_finished()
        if sample:
            self.last_sample = now
            pct = await self.ex.reward_pct()
            if pct is not None:
                self.j.write("reward_pct", pct={c: pct.get(c) for c in self.st})
            oids = [o[0] for s in self.st.values() for o in s.orders.values() if o]
            sc = await self.ex.scoring(oids)
            if sc is not None:
                self.j.write("scoring", scoring=sum(1 for v in sc.values() if v), orders=len(oids))
            pnl = self.pnl()
            self.j.write("pnl", ts=now, pnl=pnl, exposure=sum(x.exposure() for x in self.st.values()),
                         positions={c: [x.yes, x.no] for c, x in self.st.items()})
            try:
                st = {"ts": now, "pnl": pnl, "errors": self.errors, "stopped": self.stopped,
                      "orders": sum(1 for x in self.st.values() for o in x.orders.values() if o),
                      "m1_usd_day_now": sum(a["m1"][-1] for a in self.acc.values() if a["m1"])}
                if p2:
                    q_now = self.win_cap[-1] if self.win_cap else 0.0
                    t_now = self.win_cap_target[-1] if self.win_cap_target else 0.0
                    util_now = round(q_now / t_now, 4) if t_now > 0 else None
                    open_cnt = sum(1 for x in self.st.values() if self._counts_as_open(x))
                    dust_cnt = sum(1 for x in self.st.values()
                                   if abs(x.pos()) >= 1e-6 and not self._counts_as_open(x))
                    ex_open = [x for x in self.st.values() if x.exit_since is not None and self._counts_as_open(x)]
                    ex_gt6 = sum(1 for x in ex_open if x.pos_since is not None and now - x.pos_since >= 6 * 3600)
                    ex_gt12 = sum(1 for x in ex_open if x.pos_since is not None and now - x.pos_since >= 12 * 3600)
                    max_held = max(((now - x.pos_since) / 3600.0 for x in self.st.values()
                                    if x.pos_since is not None and abs(x.pos()) >= self.cfg.dust_shares), default=0.0)
                    low_u_h = round((now - self.low_util_since) / 3600.0, 2) if self.low_util_since is not None else 0.0
                    st.update(target=len(self.target), exiting=sum(1 for x in self.st.values() if x.exit_since is not None),
                              exiting_open=len(ex_open), exiting_open_gt6h=ex_gt6, exiting_open_gt12h=ex_gt12,
                              open_pos_markets=open_cnt, dust_pos_markets=dust_cnt, max_held_h=round(max_held, 2),
                              quote_cap=q_now, target_cap=t_now, util_pct=util_now,
                              low_util_since=self.low_util_since, low_util_h=low_u_h,
                              last_rebalance=self.last_rebalance,
                              next_rebalance=(self.last_rebalance + self.cfg.rebalance_h * 3600) if self.last_rebalance else None,
                              exposure=sum(x.exposure() for x in self.st.values()))
                with open(self.status_path + ".tmp", "w") as f:
                    json.dump(st, f)
                os.replace(self.status_path + ".tmp", self.status_path)
            except OSError:
                pass
            pm = self.pnl_mark()                       # phase 6: at narrow-book marks (= pnl in phases 1-5)
            lim = self.cfg.mtm_stop_usd or self.cfg.stop_loss_usd    # phase 8: its own limit (rewards excluded)
            if pm <= -lim and not self.stopped:
                await self._stop(f"stop_loss {pm:.2f}", pm, f"mark-to-market {pm:.2f} (rewards excluded)", now, lim)
        every = self.cfg.equity_every_s if self.cfg.equity_stop else 600.0
        if hasattr(self.ex, "collateral") and now - self.last_equity >= every:
            self.last_equity = now                      # the real result of a live run: rewards paid, fees and all
            try:
                try:
                    cash = await self.ex.collateral(fresh=True)   # phase 8: the exchange's cache refreshed first
                except TypeError:
                    cash = await self.ex.collateral()
                pos = 0.0
                for x in self.st.values():
                    mk = x.mark if x.mark is not None else x.mid    # phase 6: the narrow-book mark
                    if mk is None:
                        continue
                    if self.cfg.equity_stop and hasattr(self.ex, "balances"):
                        y, n = await self._balances(x.m)
                        x.wallet_cap = (self.clock(), y, n)
                        if self._wallet_diff(x, y, n):
                            await self._poll_fills(now)
                            y, n = await self._balances(x.m)
                            x.wallet_cap = (self.clock(), y, n)
                        self._adopt(x, y, n)                       # phase 8: the tracked position follows the wallet
                    else:
                        y, n = x.yes, x.no
                    pos += y * mk + n * (1 - mk)
                # phase 8: every position of the wallet (data-api, as the website shows: also tokens of markets the
                # bot no longer tracks); the bot's own markets are a floor, so a failed or late read cannot stop it
                pv = await self.ex.positions_value() if hasattr(self.ex, "positions_value") else None
                held = max(pos, pv) if pv is not None else pos
                eq = cash + held
                if self.equity0 is None:
                    self.equity0 = eq
                self.j.write("equity", collateral=round(cash, 6), positions_usd=round(held, 6), equity=round(eq, 6),
                             positions_bot=round(pos, 6), positions_wallet=None if pv is None else round(pv, 6))
                if self.cfg.equity_stop and eq - self.equity0 <= -self.cfg.stop_loss_usd and not self.stopped:
                    await self._stop(f"equity_stop {eq - self.equity0:.2f}", self.pnl(),
                                     f"wallet equity {eq:.2f} vs {self.equity0:.2f} at the start", now, self.cfg.stop_loss_usd)
            except Exception as e:
                self.log(f"equity read failed: {e!r}")
        day = time.strftime("%Y-%m-%d", time.gmtime(now))
        if self.day and day != self.day:
            e = await self.ex.earnings(self.day)
            if e is not None:                           # every market of the day, also those that left the test
                self.j.write("earnings", day=self.day, by_market={c: float(v) for c, v in e.items()})
        self.day = day

    async def _stop(self, reason, pnl, what, now, limit=None):
        """The loss stop: every quote is cancelled; with liquidate_on_stop every position is then closed by taker orders
        (step(), retried every flatten_retry_s, at most liquidate_max_h); run() ends after that."""
        self.stopped = reason
        self.log(f"STOP: {what}; limit -{limit if limit is not None else self.cfg.stop_loss_usd:.0f}")
        await self.ex.cancel_all()
        for x in self.st.values():
            for o in list(x.orders.values()):
                x.note_cancelled(o, now)
            x.orders = {"bid": None, "ask": None}
        self.j.write("stop", reason=self.stopped, pnl=pnl)
        if self.cfg.liquidate_on_stop and any(abs(x.pos()) >= self.cfg.dust_shares for x in self.st.values()):
            self.liquidating = now
            self.j.write("liquidate", positions={c: round(x.pos(), 2) for c, x in self.st.items()
                                                 if abs(x.pos()) >= self.cfg.dust_shares})
            self.log("liquidating every position by taker orders")

    async def run(self):
        t_end = self.clock() + self.cfg.test_days * 86400
        cfgs, cfg_t = {}, -1e18
        self.j.write("start", markets=[s.m["cond"] for s in self.st.values()], config=dataclasses.asdict(self.cfg),
                     quote_cap=sum(float(s.m.get("quote_cap") or 0.0) for s in self.st.values()))
        await self.reconcile()
        snaps = asyncio.create_task(self._snapshots()) if self.store is not None else None
        try:
            while self.clock() < t_end and (not self.stopped or self.liquidating):
                now = self.clock()
                if self.control_fn is not None:
                    paused = self.control_fn() == "stop"
                    if paused != self.paused:
                        self.paused = paused
                        self.j.write("pause" if paused else "resume")
                try:
                    if now - cfg_t > 3600 or not set(self.st) <= set(cfgs):
                        allr = await asyncio.to_thread(self.rewards_fn)
                        cfgs, cfg_t = {c: allr.get(c) for c in self.st}, now
                        gone = [c for c, v in cfgs.items() if not v or v["rate"] <= 0]
                        if gone:
                            self.j.write("reward_removed", markets=gone)
                    await self.step(now, cfgs)
                except Exception as e:                  # a network error must not end a 48-hour run
                    self._error(repr(e), key=("step", repr(e)[:60]))
                    if getattr(self.ex, "in_book", False):  # live: order state unknown, start clean
                        await self.ex.cancel_all()
                        for x in self.st.values():
                            for o in list(x.orders.values()):
                                x.note_cancelled(o, now)
                            x.orders = {"bid": None, "ask": None}
                await asyncio.sleep(max(0.0, self.cfg.poll_s - (self.clock() - now)))
        except asyncio.CancelledError:
            self.end_reason = "cancelled"
            raise
        finally:
            if snaps is not None:
                snaps.cancel()
                await asyncio.gather(snaps, return_exceptions=True)
            await self.ex.cancel_all()
            if self.win is not None:
                self._close_window(self.clock())
            self.end_reason = self.end_reason or self.stopped or "time"
            self.j.write("end", reason=self.end_reason, pnl=self.pnl())


# --------------------------------------------------------------------------------------------------
# report and success criteria

def summarize(events, cfg: LPConfig):
    """Criteria of research/07_new_niches.md, section 8. The reward ratio uses only complete UTC days
    for which actual earnings were fetched, and the M1 prediction of the same days."""
    earned = {}
    for e in events:
        if e["event"] == "earnings":
            for c, v in e["by_market"].items():
                earned[(e["day"], c)] = v                # a later fetch of the same day replaces an earlier one
    days_with = {d for d, _ in earned}
    day_of = lambda ts: time.strftime("%Y-%m-%d", time.gmtime(ts))
    m1_all = sum(e["usd"] for e in events if e["event"] == "m1")
    m1_days = sum(e["usd"] for e in events if e["event"] == "m1" and day_of(e["ts"]) in days_with)
    actual = sum(earned.values()) if earned else None
    mk = {h: [e for e in events if e["event"] == "markout" and e["horizon"] == h] for h in (60, 600)}
    mko = {h: (100 * sum(e["markout"] * e["size"] for e in v) / sum(e["size"] for e in v)) if v else None for h, v in mk.items()}
    fills = [e for e in events if e["event"] == "fill"]
    t0 = min((e["ts"] for e in events if e["event"] == "start"), default=None)
    t1 = max((e["ts"] for e in events if e["event"] in ("pnl", "end", "m1")), default=None)
    n_mk = len({e["mkt"] for e in events if e["event"] == "m1"})
    days = (t1 - t0) / 86400 if t0 is not None and t1 is not None else 0.0
    contracts = sum(f["size"] for f in fills)
    rate = contracts / (n_mk * days) if n_mk and days > 0 else None
    pnls = [e["pnl"] for e in events if e["event"] in ("pnl", "end")]
    out = {"days": round(days, 2), "markets": n_mk, "m1_pred_usd_all": round(m1_all, 2),
           "m1_pred_usd_days_with_earnings": round(m1_days, 2), "reward_actual_usd": actual,
           "reward_ratio": (actual / m1_days) if actual is not None and m1_days > 0 else None,
           "markout60_c": mko[60], "markout600_c": mko[600], "fills": len(fills), "contracts": contracts,
           "fill_rate": rate, "mtm_pnl_usd": pnls[-1] if pnls else 0.0,
           "stopped": any(e["event"] == "stop" for e in events)}
    out["net_usd"] = out["mtm_pnl_usd"] + (actual or 0.0)
    checks = {
        f"reward >= {cfg.reward_ratio_min:.1f} x M1": out["reward_ratio"] is not None and out["reward_ratio"] >= cfg.reward_ratio_min,
        f"markout60 >= {cfg.markout60_min_c:.1f} c": mko[60] is not None and mko[60] >= cfg.markout60_min_c,
        f"fill rate <= {cfg.fill_rate_max:.0f} contracts/market-day": rate is not None and rate <= cfg.fill_rate_max,
    }
    out["checks"] = checks
    out["verdict"] = "PASS" if all(checks.values()) else "FAIL: " + ", ".join(k for k, v in checks.items() if not v)
    return out


def _wq(pairs, q):
    """size-weighted quantile of [value, weight] pairs"""
    pairs = sorted(pairs)
    tot = sum(w for _, w in pairs)
    acc = 0.0
    for v, w in pairs:
        acc += w
        if acc >= q * tot - 1e-12:
            return v
    return None


def phase1(events, cv_max=0.5, share_max=0.4, exclude=(), m1_per_100_min=None, quote_cap_usd=None):
    """Phase 1 gate (research/PREREG_LP_PHASE1.md, amended 2026-11-16): stability of the portfolio M1 over
    the 30-minute windows of hours 24-48, and no market above share_max of M1 over the last 24 hours.
    Markouts are reported as data, not as a criterion. `exclude`: condition ids left out of everything.
    m1_per_100_min (research/PREREG_LP_PHASE1B.md): H10 closes if the portfolio M1 of hours 24-48 per $100 of
    quote capital is below it. Quote capital: quote_cap_usd, else the latest start event's quote_cap."""
    starts = [e["ts"] for e in events if e["event"] == "start"]
    wins = sorted((e for e in events if e["event"] == "window"), key=lambda e: e["start"])
    if not starts or not wins:
        return {"verdict": "no data"}
    ex = set(exclude)
    mk_of = lambda w: {c: v for c, v in w["markets"].items() if c not in ex}
    m1_of = lambda w: sum(v["m1_usd_day"] or 0.0 for v in mk_of(w).values())
    t0, t_last = min(starts), wins[-1]["end"]
    half = [w for w in wins if w["start"] >= t0 + 86400]
    last24 = [w for w in wins if w["start"] >= t_last - 86400]
    port = [m1_of(w) for w in half]
    mean = sum(port) / len(port) if port else 0.0
    cv = (sum((x - mean) ** 2 for x in port) / len(port)) ** 0.5 / mean if port and mean > 0 else None
    conds = sorted({c for w in wins for c in mk_of(w)})
    tot24 = sum(m1_of(w) for w in last24)
    avg = lambda v: sum(v) / len(v) if v else None
    per = {}
    for c in conds:
        xs = [w["markets"][c]["m1_usd_day"] or 0.0 for w in half if c in w["markets"]]
        mu = avg(xs) or 0.0
        sd = (sum((x - mu) ** 2 for x in xs) / len(xs)) ** 0.5 if xs else 0.0
        mk = [m for w in wins for m in (w["markets"].get(c) or {}).get("markout60", [])]
        per[c] = {"m1_usd_day_2nd_half": mu, "cv": sd / mu if mu > 0 else None,
                  "share_last24": (sum(w["markets"][c]["m1_usd_day"] or 0.0 for w in last24 if c in w["markets"]) / tot24) if tot24 else None,
                  "comp_levels": avg([w["markets"][c]["comp_levels"] for w in half if c in w["markets"] and w["markets"][c].get("comp_levels") is not None]),
                  "places": sum(w["markets"][c].get("places", 0) for w in wins if c in w["markets"]),
                  "cancels": sum(w["markets"][c].get("cancels", 0) for w in wins if c in w["markets"]),
                  "fills": sum(w["markets"][c]["fills"] for w in wins if c in w["markets"]),
                  "contracts": sum(w["markets"][c]["contracts"] for w in wins if c in w["markets"]),
                  "markout60_mean_c": (sum(v * q for v, q in mk) / sum(q for _, q in mk)) if mk else None,
                  "markout60_p5_c": _wq(mk, 0.05) if mk else None}
    mk_all = [m for w in wins for v in mk_of(w).values() for m in v.get("markout60", [])]
    q = sum(w for _, w in mk_all)
    hours = (t_last - t0) / 3600
    ticks = sorted({round(e["ts"]) for e in events if e["event"] in ("m1", "pnl")})
    downtime = sum(b - a for a, b in zip(ticks, ticks[1:]) if b - a > 300)
    out = {"hours": round(hours, 1), "windows_2nd_half": len(half), "excluded": sorted(ex),
           "downtime_h": round(downtime / 3600, 2), "process_starts": len(starts),
           "portfolio_m1_usd_day_2nd_half": mean, "cv": cv,
           "max_share_last24": max((v["share_last24"] or 0.0 for v in per.values()), default=None),
           "fills": sum(v["fills"] for v in per.values()), "contracts": sum(v["contracts"] for v in per.values()),
           "contracts_per_market_day": sum(v["contracts"] for v in per.values()) / (len(conds) * hours / 24) if conds and hours else None,
           "markout60": {"n_fills": len(mk_all), "mean_c": sum(v * w for v, w in mk_all) / q if q else None,
                         "p5_c": _wq(mk_all, 0.05) if mk_all else None, "p25_c": _wq(mk_all, 0.25) if mk_all else None,
                         "p50_c": _wq(mk_all, 0.5) if mk_all else None,
                         "share_worse_than_-2.1c": sum(w for v, w in mk_all if v < -2.1) / q if q else None},
           "expected_week_usd": 7 * mean, "markets": per}
    if quote_cap_usd is None:
        quote_cap_usd = next((e.get("quote_cap") for e in sorted((e for e in events if e["event"] == "start"),
                                                                  key=lambda e: -e["ts"]) if e.get("quote_cap")), None)
    out["quote_cap_usd"] = quote_cap_usd
    out["m1_per_100usd_2nd_half"] = mean * 100 / quote_cap_usd if quote_cap_usd and port else None
    full = hours >= 48 - 0.6
    checks = {
        f"M1 CV <= {cv_max:.0%} (hours 24-48)": full and cv is not None and cv <= cv_max,
        f"no market > {share_max:.0%} of M1 (last 24 h)": out["max_share_last24"] is not None and out["max_share_last24"] <= share_max,
    }
    out["h10_closed"] = None
    if m1_per_100_min is not None:
        keep = full and out["m1_per_100usd_2nd_half"] is not None and out["m1_per_100usd_2nd_half"] >= m1_per_100_min
        checks[f"M1 >= ${m1_per_100_min:g}/day per $100 of quotes (hours 24-48)"] = keep
        out["h10_closed"] = bool(full and not keep)
    out["checks"] = checks
    out["verdict"] = "PASS" if all(checks.values()) else "FAIL: " + ", ".join(k for k, v in checks.items() if not v)
    if out["h10_closed"]:
        out["verdict"] += " -> H10 closes (PREREG_LP_PHASE1B)"
    return out


def phase6_check(events, cfg=None):
    """Phase 6 rule check of a run journal (research/PREREG_PHASE6.md): every quote placed before its market's exit
    is in an allowed city and kind and inside the early window; the largest |YES - NO| of each market against its N;
    the blocks by reason; the markets quoted per city; the taker closes that waited (market state, not errors: no
    orders, none within the floor) and the positions held past hold_until_h (to resolution)."""
    from . import wxfair
    cfg = cfg or phase6_config(lp_dir="")
    q, n_of, exited = {}, {}, set()
    places, bad, worst, blocks, cities = 0, [], 0.0, collections.Counter(), collections.Counter()
    quoted, waits, wait_mk, last_pos, last_ts = set(), 0, collections.Counter(), {}, None
    for e in events:
        ev = e.get("event")
        if ev == "rebalance":
            for c, m in (e.get("markets") or {}).items():
                q[c] = m.get("q") or q.get(c)
                n_of[c] = float(m.get("N") or n_of.get(c) or 0.0)
            exited = set(e.get("exiting") or {})        # a market back in the portfolio quotes normally again
        elif ev == "exit":
            exited.add(e.get("mkt"))
        elif ev == "retired":
            exited.discard(e.get("mkt"))
        elif ev == "place":
            c = e.get("mkt")
            places += 1
            if c in exited:                            # reduce-only quotes of an exiting market
                continue
            ok, why, where = wx_allowed(cfg, q.get(c), e["ts"])
            if not ok or (cfg.wx_window_on and where != "in"):
                bad.append({"ts": e["ts"], "mkt": c, "q": (q.get(c) or "")[:80], "why": why or f"window: {where}"})
            if c not in quoted:
                quoted.add(c)
                p = wxfair.parse_market(q.get(c) or "", e["ts"])
                cities[p["city"] if p else "not weather"] += 1
        elif ev == "pnl":
            last_pos, last_ts = e.get("positions") or {}, e["ts"]
            for c, yn in last_pos.items():
                if n_of.get(c):
                    worst = max(worst, abs(yn[0] - yn[1]) / n_of[c])
        elif ev == "block":
            blocks[e.get("reason", "")] += 1
        elif ev == "close_wait":
            waits += int(e.get("attempts") or 1)
            wait_mk[e.get("kind", "")] += 1
    held = [c for c, yn in last_pos.items() if abs(yn[0] - yn[1]) >= cfg.dust_shares and last_ts is not None
            and cfg.hold_until_h < 1e8 and (wx_local_hours(q.get(c), last_ts) or -1e9) >= cfg.hold_until_h]
    return {"places": places, "bad": len(bad), "bad_first": bad[:5], "max_pos_n": round(worst, 2),
            "blocks": dict(blocks), "cities": dict(cities), "close_waits": waits, "close_wait_kinds": dict(wait_mk),
            "held_to_resolution": len(held)}


def live_money(events):
    """Phase 8: the money of a live run by UTC day: M1 of the model (the "m1" samples), the rewards Polymarket paid
    (the "earnings" event written at the day change), the 600 s markout (cents, size-weighted; split into entry,
    exit and all fills) and the fills; the wallet (the "equity" events: USDC + positions at mid) at the start and now."""
    day = lambda ts: time.strftime("%Y-%m-%d", time.gmtime(ts))
    d = collections.defaultdict(lambda: {"m1": 0.0, "paid": None, "mk_c": 0.0, "mk_n": 0.0,
                                         "emk_c": 0.0, "emk_n": 0.0, "xmk_c": 0.0, "xmk_n": 0.0, "fills": 0})
    eq = [e for e in events if e.get("event") == "equity" and e.get("equity") is not None]
    flags = _markout_sell_flags(events)
    for i, e in enumerate(events):
        ev = e.get("event")
        if ev == "m1":
            d[day(e["ts"])]["m1"] += float(e.get("usd") or 0.0)
        elif ev == "earnings":
            d[e["day"]]["paid"] = sum(float(v) for v in (e.get("by_market") or {}).values())
        elif ev == "markout" and e.get("horizon") == 600:
            x = d[day(e["ts"])]
            val = 100 * float(e["markout"]) * float(e["size"])
            sz = float(e["size"])
            x["mk_c"] += val; x["mk_n"] += sz
            if flags[i]:
                x["xmk_c"] += val; x["xmk_n"] += sz
            else:
                x["emk_c"] += val; x["emk_n"] += sz
        elif ev == "fill":
            d[day(e["ts"])]["fills"] += 1
    days = [{"day": k, "m1": round(v["m1"], 2), "paid": None if v["paid"] is None else round(v["paid"], 2),
             "ratio": round(v["paid"] / v["m1"], 2) if v["paid"] is not None and v["m1"] > 0 else None,
             "markout600_c": round(v["mk_c"] / v["mk_n"], 2) if v["mk_n"] else None,
             "entry_markout600_c": round(v["emk_c"] / v["emk_n"], 2) if v["emk_n"] else None,
             "exit_markout600_c": round(v["xmk_c"] / v["xmk_n"], 2) if v["xmk_n"] else None,
             "fills": v["fills"]}
            for k, v in sorted(d.items())]
    full = [x for x in days if x["paid"] is not None and x["m1"] > 0]
    mk_all, _ = markout_c(events, 600)
    mk_en, _ = markout_c(events, 600, sell=False)
    mk_ex, _ = markout_c(events, 600, sell=True)
    return {"days": days, "paid": round(sum(x["paid"] for x in full), 2), "m1_paid_days": round(sum(x["m1"] for x in full), 2),
            "ratio": round(sum(x["paid"] for x in full) / sum(x["m1"] for x in full), 2) if full else None,
            "markout600_c": None if mk_all is None else round(mk_all, 2),
            "entry_markout600_c": None if mk_en is None else round(mk_en, 2),
            "exit_markout600_c": None if mk_ex is None else round(mk_ex, 2),
            "equity0": eq[0]["equity"] if eq else None, "equity": eq[-1]["equity"] if eq else None}


def phase2(events, net_per100_min=20.0, cv_max=0.5, share_max=0.4, ratio_min=0.6, hours=48.0):
    """Phase 2 paper report (research/PREREG_PHASE2.md) over the first `hours` hours of quoting (from the first
    start event). Per $100 of quote capital (the target portfolio's capital, averaged over the 30-minute windows):
      M1 (reward model of the quotes that rested), maker rebates, mark-to-market change (fills, markouts, closing
      orders and their fees, valued at mid), and their sum, the net. Plus CV of the window M1, the largest market
      share of M1 over the last 24 hours, fact / prediction of rank(), fills, markouts, exits, turnover."""
    starts = [e["ts"] for e in events if e["event"] == "start"]
    if not starts:
        return {"verdict": "no data"}
    t0 = min(starts)
    t1 = t0 + hours * 3600
    wins = sorted((e for e in events if e["event"] == "window" and t0 <= e["start"] < t1), key=lambda e: e["start"])
    if not wins:
        return {"verdict": "no data", "t0": t0}
    t_last = wins[-1]["end"]
    port = [w["m1_usd_day"] for w in wins]
    m1 = sum(port) / len(port)
    caps = [w["cap_target"] for w in wins if w.get("cap_target") is not None]
    cap = sum(caps) / len(caps) if caps else None
    cv = (sum((x - m1) ** 2 for x in port) / len(port)) ** 0.5 / m1 if m1 > 0 else None
    days = (t_last - wins[0]["start"]) / 86400
    per100 = (lambda x: x * 100 / cap / days) if cap and days > 0 else (lambda x: None)
    inside = [e for e in events if t0 <= e["ts"] <= t_last]
    rebates = sum(m.get("rebate", 0.0) or 0.0 for w in wins for m in w["markets"].values())
    pnls = [e["pnl"] for e in inside if e["event"] in ("pnl", "end")]
    mtm = (pnls[-1] - pnls[0]) if len(pnls) > 1 else 0.0
    flat = [e for e in inside if e["event"] == "flatten"]
    reb = [e for e in inside if e["event"] == "rebalance"]
    # prediction of rank() and target quote_cap for the time each target was in force
    pred, tgt_caps = [], []
    for w in wins:
        r = next((e for e in reversed(reb) if e["ts"] <= w["start"] + 1), None)
        if r is not None:
            pred.append(float((r.get("summary") or {}).get("m1_pred") or 0.0))
        if w.get("target_cap") is not None:
            tgt_caps.append(float(w["target_cap"]))
        elif r is not None and r.get("quote_cap") is not None:
            tgt_caps.append(float(r["quote_cap"]))
    pred_m1 = sum(pred) / len(pred) if pred else None
    tgt_cap = sum(tgt_caps) / len(tgt_caps) if tgt_caps else None
    util = (cap / tgt_cap) if (cap is not None and tgt_cap and tgt_cap > 0) else None
    ex_open_vals = [int(w["exiting_open"]) for w in wins if w.get("exiting_open") is not None]
    max_ex_open = max(ex_open_vals) if ex_open_vals else None
    max_flat_held = max((float(e["held_h"]) for e in flat if e.get("held_h") is not None), default=0.0)
    last24 = [w for w in wins if w["start"] >= t_last - 86400]
    tot24 = sum(w["m1_usd_day"] for w in last24)
    share = {}
    for w in last24:
        for c, m in w["markets"].items():
            share[c] = share.get(c, 0.0) + (m["m1_usd_day"] or 0.0)
    mk = [x for w in wins for m in w["markets"].values() for x in m.get("markout60", [])]
    q = sum(z for _, z in mk)
    mk600_all, mk600_all_n = markout_c(events, 600, t0, t_last)
    mk600_en, mk600_en_n = markout_c(events, 600, t0, t_last, sell=False)
    mk600_ex, mk600_ex_n = markout_c(events, 600, t0, t_last, sell=True)
    contracts = sum(m["contracts"] for w in wins for m in w["markets"].values())
    market_hours = sum(1 for w in wins for m in w["markets"].values() if m.get("samples")) * 0.5
    turnover = [len(e.get("added") or []) / max(1, len(e.get("target") or [])) for e in reb[1:]]
    ticks = sorted({round(e["ts"]) for e in inside if e["event"] in ("m1", "pnl")})
    out = {"hours": round((t_last - t0) / 3600, 1), "windows": len(wins), "quote_cap_usd": cap,
           "target_cap_usd": tgt_cap, "utilization": util,
           "max_exiting_open": max_ex_open, "max_flatten_held_h": round(max_flat_held, 2),
           "m1_usd_day": m1, "m1_per100": m1 * 100 / cap if cap else None,
           "rebates_usd": rebates, "rebates_per100": per100(rebates),
           "mtm_usd": mtm, "mtm_per100": per100(mtm),
           "net_usd_day": m1 + (rebates + mtm) / days if days > 0 else None,
           "net_per100": (m1 * 100 / cap + per100(rebates) + per100(mtm)) if cap and days > 0 else None,
           "cv": cv, "max_share_last24": max(share.values()) / tot24 if share and tot24 > 0 else None,
           "pred_m1_usd_day": pred_m1, "fact_over_pred": m1 / pred_m1 if pred_m1 else None,
           "fills": sum(m["fills"] for w in wins for m in w["markets"].values()), "contracts": contracts,
           "contracts_per_market_day": contracts / (market_hours / 24) if market_hours else None,
           "markout60_c": sum(v * z for v, z in mk) / q if q else None, "markout60_p5_c": _wq(mk, 0.05) if mk else None,
           "markout600_c": mk600_all, "markout600_n": mk600_all_n,
           "entry_markout600_c": mk600_en, "entry_markout600_n": mk600_en_n,
           "exit_markout600_c": mk600_ex, "exit_markout600_n": mk600_ex_n,
           "rebalances": len(reb), "markets_per_rebalance": sum(len(e.get("target") or []) for e in reb) / len(reb) if reb else None,
           "turnover": sum(turnover) / len(turnover) if turnover else None,
           "exits": sum(1 for e in inside if e["event"] == "exit") + sum(len(e.get("retired") or []) for e in reb),
           "flattens": len(flat), "flatten_contracts": sum(e["size"] for e in flat),
           "flatten_cost_usd": sum(e.get("cost", 0.0) for e in flat),
           "retired": sum(1 for e in inside if e["event"] == "retired"),
           "downtime_h": round(sum(b - a for a, b in zip(ticks, ticks[1:]) if b - a > 300) / 3600, 2),
           "process_starts": len(starts), "errors": sum(1 for e in inside if e["event"] == "error")}
    # live: rewards actually paid (the latest fetch of each day) and the wallet equity (USDC + positions at mid)
    earned = {}
    for e in events:
        if e["event"] == "earnings":
            for c, v in (e.get("by_market") or {}).items():
                earned[(e["day"], c)] = v
    if earned:
        out["reward_actual_usd"] = sum(earned.values())
        out["reward_actual_days"] = sorted({d for d, _ in earned})
        out["reward_actual_over_m1"] = out["reward_actual_usd"] / (m1 * days) if m1 > 0 and days > 0 else None
    eq = [e for e in inside if e["event"] == "equity"]
    if len(eq) > 1:
        out["equity_start"], out["equity_end"] = eq[0]["equity"], eq[-1]["equity"]
        out["equity_change_usd"] = eq[-1]["equity"] - eq[0]["equity"]
        out["equity_per100"] = per100(out["equity_change_usd"])
    full = out["hours"] >= hours - 0.6
    checks = {
        f"net >= ${net_per100_min:g}/day per $100 of quotes": full and out["net_per100"] is not None and out["net_per100"] >= net_per100_min,
        f"M1 CV <= {cv_max:.0%}": full and cv is not None and cv <= cv_max,
        f"no market > {share_max:.0%} of M1 (last 24 h)": out["max_share_last24"] is not None and out["max_share_last24"] <= share_max,
        f"M1 fact / prediction >= {ratio_min:g}": out["fact_over_pred"] is not None and out["fact_over_pred"] >= ratio_min,
    }
    out["checks"] = checks
    out["verdict"] = "PASS" if all(checks.values()) else "FAIL: " + ", ".join(k for k, v in checks.items() if not v)
    return out


_NET_ERR = re.compile(r"URLError|HTTPError|Timeout|timed out|Connection|RemoteDisconnected|IncompleteRead|SSL|"
                      r"Temporary failure|Name or service|Too Many Requests|Bad Gateway|Service Unavailable|Gateway Time", re.I)


def _markout_sell_flags(events):
    """Return a list of bools parallel to `events` indicating whether each 'markout' event came from a closing
    (sell=True) fill. Uses the event's explicit 'sell' field when present; for legacy journals without it, matches
    against preceding 'fill' events on (mkt, side, price, size) with fill_ts + horizon <= markout.ts."""
    fills_by_key = collections.defaultdict(list)
    for i, e in enumerate(events):
        if e.get("event") == "fill":
            k = (e.get("mkt"), e.get("side"), round(float(e.get("price") or 0.0), 6),
                 round(float(e.get("size") or 0.0), 6))
            fts = float(e["fill_ts"] if e.get("fill_ts") is not None else e.get("ts") or 0.0)
            fills_by_key[k].append((fts, bool(e.get("sell")), i))
    used = set()
    flags = [False] * len(events)
    for idx, e in enumerate(events):
        if e.get("event") != "markout":
            continue
        if "sell" in e:
            flags[idx] = bool(e["sell"])
            continue
        h = float(e.get("horizon") or 0.0)
        mts = float(e.get("ts") or 0.0)
        k = (e.get("mkt"), e.get("side"), round(float(e.get("price") or 0.0), 6),
             round(float(e.get("size") or 0.0), 6))
        best = None
        for fts, is_sell, fidx in fills_by_key.get(k, ()):
            if (fidx, h) in used:
                continue
            lag = mts - (fts + h)
            if -5.0 <= lag <= 700.0:
                if best is None or abs(lag) < best[0]:
                    best = (abs(lag), is_sell, fidx)
        if best is not None:
            used.add((best[2], h))
            flags[idx] = best[1]
    return flags


def markout_c(events, horizon, t0=None, t1=None, sell=None):
    """Size-weighted markout of the fills at `horizon` seconds, in cents, and the number of fills measured.
    sell=None: all fills; sell=False: entry fills only; sell=True: closing (sell=True) fills only."""
    flags = _markout_sell_flags(events) if sell is not None else None
    mk = [e for i, e in enumerate(events)
          if e["event"] == "markout" and e.get("horizon") == horizon
          and (t0 is None or e["ts"] >= t0) and (t1 is None or e["ts"] <= t1)
          and (sell is None or flags[i] == bool(sell))]
    q = sum(float(e["size"]) for e in mk)
    return (100 * sum(float(e["markout"]) * float(e["size"]) for e in mk) / q if q else None), len(mk)


def max_pos_n(events):
    """Largest |YES - NO| of a market over its size N (pnl events against the N of the latest rebalance)."""
    n_of, worst = {}, 0.0
    for e in events:
        if e["event"] == "rebalance":
            for c, m in (e.get("markets") or {}).items():
                n_of[c] = float(m.get("N") or n_of.get(c) or 0.0)
        elif e["event"] == "pnl":
            for c, yn in (e.get("positions") or {}).items():
                if n_of.get(c):
                    worst = max(worst, abs(yn[0] - yn[1]) / n_of[c])
    return worst


def h13_report(events_a, events_b, hours=72.0, m1_min=10.0, trade_min=-5.0, net_min=8.0, m30_min=-2.0,
               b_mk_max=-1.0, min_fills=30, share_max=0.4, pos_max=2.0, min_fills_a=0, early=None):
    """H13 paper test (research/PREREG_H13.md). Arm A (phase 13) over its first `hours` of quoting, per $100 of quotes
    a day: M1, trading (mark-to-market of fills, closes and fees, plus rebates) and the net; 30-minute markout; the
    largest market's share of M1; errors other than public-API failures; the largest position in N. Arm B (phase 8
    weather rules with the same queue model) validates the fill model: its 600 s markout must be at most -1 c over at
    least 30 fills, otherwise the test is void and nothing is concluded about A.
    min_fills_a > 0 (H13 v2, phase 14, research/PREREG_H13_V2.md): A must have at least that many fills over its
    `hours`, so its trading result is measured, not assumed (phase 13 had no fill in its first 5.6 h of quoting).
    early (H13 v3, phase 15, research/PREREG_H13_V3.md): (h, n): once A has quoted h hours with fewer than n fills in
    them, the verdict is a FAIL at once (min_fills_a can no longer be met at a plausible rate: stop early).
    verdict: 'PASS', 'FAIL: ...', 'VOID: ...' or 'running: ...' (A has not quoted `hours` yet); a loss stop of A
    is a FAIL at once."""
    a = phase2(events_a, net_per100_min=net_min, hours=hours) if events_a else {"verdict": "no data"}
    starts = [e["ts"] for e in events_a if e["event"] == "start"]
    t0 = min(starts) if starts else None
    t1 = (t0 + hours * 3600) if t0 is not None else None
    inside = [e for e in events_a if t0 is not None and t0 <= e["ts"] <= t1]
    errs = [e for e in inside if e["event"] == "error"]
    net_errs = sum(1 for e in errs if _NET_ERR.search(e.get("error", "")))
    m30, n30 = markout_c(events_a, 1800, t0, t1)
    n_fill = sum(1 for e in inside if e["event"] == "fill")
    b_mk, b_n = markout_c(events_b, 600) if events_b else (None, 0)
    trade = None
    if a.get("mtm_per100") is not None:
        trade = a["mtm_per100"] + (a.get("rebates_per100") or 0.0)
    out = {"a": a, "hours_a": a.get("hours", 0.0), "m1_per100": a.get("m1_per100"), "trade_per100": trade,
           "net_per100": a.get("net_per100"), "m30_c": m30, "fills_a": n30, "max_share": a.get("max_share_last24"),
           "errors_bot": len(errs) - net_errs, "errors_net": net_errs, "max_pos_n": max_pos_n(inside),
           "b_markout600_c": b_mk, "fills_b": b_n, "fills_a_all": n_fill}
    v = lambda x, ok: x is not None and ok(x)
    checks = {
        f"B: markout 600 s <= {b_mk_max:g} c over >= {min_fills} fills": b_n >= min_fills and v(b_mk, lambda x: x <= b_mk_max),
        f"A: M1 >= ${m1_min:g} per $100 a day": v(out["m1_per100"], lambda x: x >= m1_min),
        f"A: trading >= ${trade_min:g} per $100 a day": v(trade, lambda x: x >= trade_min),
        f"A: m30 >= {m30_min:g} c (if >= {min_fills} fills)": n30 < min_fills or v(m30, lambda x: x >= m30_min),
        f"A: net >= ${net_min:g} per $100 a day": v(out["net_per100"], lambda x: x >= net_min),
        f"A: no market > {share_max:.0%} of M1": v(out["max_share"], lambda x: x <= share_max),
        "A: bot errors 0": out["errors_bot"] == 0,
        f"A: position <= {pos_max:g} N": out["max_pos_n"] <= pos_max + 1e-9,
    }
    if min_fills_a:
        checks[f"A: fills >= {min_fills_a}"] = n_fill >= min_fills_a
    out["checks"] = checks
    first = next(iter(checks))
    stop = next((e for e in events_a if e["event"] == "stop"), None)
    out["stopped"] = stop.get("reason") if stop else None
    n_early = (sum(1 for e in inside if e["event"] == "fill" and e["ts"] <= t0 + early[0] * 3600)
               if early and t0 is not None else None)
    if stop is not None:                                # the loss stop ended arm A: a failure whatever else holds
        out["verdict"] = f"FAIL: A stopped ({out['stopped']}) after {out['hours_a']:.1f} h"
    elif early and out["hours_a"] >= early[0] and n_early < early[1]:
        out["verdict"] = (f"FAIL: A has {n_early} fills in its first {early[0]:g} h (< {early[1]}): early stop, "
                          f"{min_fills_a} fills in {hours:g} h cannot be reached")
    elif out["hours_a"] < hours - 0.6:
        out["verdict"] = f"running: A quoted {out['hours_a']:.1f} h of {hours:g}"
    elif not checks[first]:
        out["verdict"] = (f"VOID: B has {b_n} fills, markout 600 s "
                          + ("—" if b_mk is None else f"{b_mk:+.2f} c") + "; nothing is concluded about A")
    else:
        bad = [k for k, ok in checks.items() if not ok]
        out["verdict"] = "PASS" if not bad else "FAIL: " + ", ".join(bad)
    return out


def h18_report(events, hours=72.0, m1_min=10.0, trade_min=-5.0, net_usd_min=10.0, net_per100_min=8.0,
               share_max=0.35, pos_max=1.5):
    """H18 paper test (research/PREREG_H18.md, phase 16): quiet-flow diversified liquidity rewards over `hours` of
    quoting. Criteria: M1 >= $10/$100/day, trading >= -$5/$100/day, net >= $10/day (and >= $8/$100/day), largest
    market <= 35% of M1, bot errors 0, position <= 1.5 N. No control arm B."""
    a = phase2(events, net_per100_min=net_per100_min, hours=hours) if events else {"verdict": "no data"}
    starts = [e["ts"] for e in events if e["event"] == "start"]
    t0 = min(starts) if starts else None
    t1 = (t0 + hours * 3600) if t0 is not None else None
    inside = [e for e in events if t0 is not None and t0 <= e["ts"] <= t1]
    errs = [e for e in inside if e["event"] == "error"]
    net_errs = sum(1 for e in errs if _NET_ERR.search(e.get("error", "")))
    m30, n30 = markout_c(events, 1800, t0, t1)
    n_fill = sum(1 for e in inside if e["event"] == "fill")
    trade = (a["mtm_per100"] + (a.get("rebates_per100") or 0.0)) if a.get("mtm_per100") is not None else None
    out = {"a": a, "hours_a": a.get("hours", 0.0), "m1_per100": a.get("m1_per100"), "trade_per100": trade,
           "net_usd_day": a.get("net_usd_day"), "net_per100": a.get("net_per100"),
           "m30_c": m30, "fills_a": n30, "fills_a_all": n_fill,
           "max_share": a.get("max_share_last24"),
           "errors_bot": len(errs) - net_errs, "errors_net": net_errs, "max_pos_n": max_pos_n(inside)}
    v = lambda x, ok: x is not None and ok(x)
    checks = {
        f"M1 >= ${m1_min:g} per $100 a day": v(out["m1_per100"], lambda x: x >= m1_min),
        f"trading >= ${trade_min:g} per $100 a day": v(trade, lambda x: x >= trade_min),
        f"net >= ${net_usd_min:g}/day and >= ${net_per100_min:g} per $100 a day": (
            v(out["net_usd_day"], lambda x: x >= net_usd_min) and v(out["net_per100"], lambda x: x >= net_per100_min)),
        f"no market > {share_max:.0%} of M1": v(out["max_share"], lambda x: x <= share_max),
        "bot errors 0": out["errors_bot"] == 0,
        f"position <= {pos_max:g} N": out["max_pos_n"] <= pos_max + 1e-9,
    }
    out["checks"] = checks
    stop = next((e for e in events if e["event"] == "stop"), None)
    out["stopped"] = stop.get("reason") if stop else None
    if stop is not None:
        out["verdict"] = f"FAIL: stopped ({out['stopped']}) after {out['hours_a']:.1f} h"
    elif out["hours_a"] < hours - 0.6:
        out["verdict"] = f"running: quoted {out['hours_a']:.1f} h of {hours:g}"
    else:
        bad = [k for k, ok in checks.items() if not ok]
        out["verdict"] = "PASS" if not bad else "FAIL: " + ", ".join(bad)
    return out


def h20_report(events_a, events_b=None, hours=48.0, net_usd_min=3.0, fill_ratio_lo=0.10, fill_ratio_hi=0.50,
               d0_fills_day=38.7, ratio_min=0.6, mk600_min=-1.5, pos_max=2.0):
    """H20 paper test (research/PREREG_H20.md, phase 20): deep quoting (D=1) + flip-to-maker on Phase 8 weather
    markets over `hours` of quoting, alongside Branch B (phase 21, D=2). Checks all 5 PREREG_H20 gates: Net >= $3/day,
    entry fill rate 10%-50% of D=0, M1 ratio >= 0.6x model, markout 600 s (entry AND all) >= -1.5 c, 0 bot errors /
    no stop / pos <= 2 N."""
    def _arm_stats(ev):
        r = phase2(ev, net_per100_min=net_usd_min * 100 / 150.0, hours=hours) if ev else {"verdict": "no data"}
        starts = [e["ts"] for e in ev if e["event"] == "start"]
        t0 = min(starts) if starts else None
        t1 = (t0 + hours * 3600) if t0 is not None else None
        inside = [e for e in ev if t0 is not None and t0 <= e["ts"] <= t1]
        errs = [e for e in inside if e["event"] == "error"]
        net_errs = sum(1 for e in errs if _NET_ERR.search(e.get("error", "")))
        entry = [e for e in inside if e["event"] == "fill" and not e.get("sell")]
        exits = [e for e in inside if e["event"] == "fill" and e.get("sell")]
        flats = [e for e in inside if e["event"] == "flatten"]
        hrs = r.get("hours", 0.0)
        days = hrs / 24.0 if hrs else 0.0
        entry_day = len(entry) / days if days > 1e-6 else None
        fill_vs_d0 = (entry_day / d0_fills_day) if entry_day is not None and d0_fills_day > 0 else None
        exit_tot = len(exits) + len(flats)
        hit = (len(exits) / exit_tot) if exit_tot > 0 else None
        mk60, n60 = markout_c(ev, 60, t0, t1)
        mk600, n600 = markout_c(ev, 600, t0, t1)
        entry_mk600, n_entry600 = markout_c(ev, 600, t0, t1, sell=False)
        exit_mk600, n_exit600 = markout_c(ev, 600, t0, t1, sell=True)
        ratio = r.get("reward_actual_over_m1") if r.get("reward_actual_over_m1") is not None else r.get("fact_over_pred")
        return {
            "a": r, "hours": hrs, "m1_usd_day": r.get("m1_usd_day"), "m1_per100": r.get("m1_per100"),
            "net_usd_day": r.get("net_usd_day"), "net_per100": r.get("net_per100"),
            "m1_ratio": ratio, "fact_over_pred": r.get("fact_over_pred"),
            "entry_fills": len(entry), "exit_fills": len(exits), "flattens": len(flats),
            "entry_fills_day": entry_day, "fill_rate_vs_d0": fill_vs_d0, "maker_exit_rate": hit,
            "mk60_c": mk60, "n60": n60, "mk600_c": mk600, "n600": n600,
            "entry_mk600_c": entry_mk600, "n_entry600": n_entry600,
            "exit_mk600_c": exit_mk600, "n_exit600": n_exit600,
            "max_share": r.get("max_share_last24"),
            "errors_bot": len(errs) - net_errs, "errors_net": net_errs,
            "max_pos_n": max_pos_n(inside),
            "stop": next((e for e in ev if e["event"] == "stop"), None),
        }

    sa = _arm_stats(events_a or [])
    sb = _arm_stats(events_b or []) if events_b else None
    v = lambda x, ok: x is not None and ok(x)
    checks = {
        f"net >= ${net_usd_min:g}/day on $150": v(sa["net_usd_day"], lambda x: x >= net_usd_min),
        f"fill rate {fill_ratio_lo:.0%}-{fill_ratio_hi:.0%} of D=0": (
            v(sa["fill_rate_vs_d0"], lambda x: fill_ratio_lo <= x <= fill_ratio_hi)),
        f"M1 ratio >= {ratio_min:g}x model": v(sa["m1_ratio"], lambda x: x >= ratio_min),
        f"markout 600 s (entry & all) >= {mk600_min:g} c": (
            sa["n_entry600"] > 0 and v(sa["entry_mk600_c"], lambda x: x >= mk600_min)
            and sa["n600"] > 0 and v(sa["mk600_c"], lambda x: x >= mk600_min)),
        f"bot errors 0, no stop, pos <= {pos_max:g} N": (
            sa["errors_bot"] == 0 and sa["stop"] is None and sa["max_pos_n"] <= pos_max + 1e-9),
    }
    stop = sa["stop"]
    out = {
        "a": sa["a"], "hours_a": sa["hours"],
        "m1_usd_day": sa["m1_usd_day"], "m1_per100": sa["m1_per100"],
        "net_usd_day": sa["net_usd_day"], "net_per100": sa["net_per100"],
        "m1_ratio": sa["m1_ratio"], "fact_over_pred": sa["fact_over_pred"],
        "entry_fills": sa["entry_fills"], "exit_fills": sa["exit_fills"], "flattens": sa["flattens"],
        "entry_fills_day": sa["entry_fills_day"], "fill_rate_vs_d0": sa["fill_rate_vs_d0"],
        "maker_exit_rate": sa["maker_exit_rate"],
        "mk60_c": sa["mk60_c"], "mk600_c": sa["mk600_c"], "n600": sa["n600"],
        "entry_mk600_c": sa["entry_mk600_c"], "n_entry600": sa["n_entry600"],
        "exit_mk600_c": sa["exit_mk600_c"], "n_exit600": sa["n_exit600"],
        "max_share": sa["max_share"], "errors_bot": sa["errors_bot"], "errors_net": sa["errors_net"],
        "max_pos_n": sa["max_pos_n"], "stopped": stop.get("reason") if stop else None,
        "checks": checks,
    }
    if sb is not None:
        out.update(
            b_hours=sb["hours"], b_m1_usd_day=sb["m1_usd_day"], b_net_usd_day=sb["net_usd_day"],
            b_entry_fills=sb["entry_fills"], b_entry_fills_day=sb["entry_fills_day"],
            b_fill_rate_vs_d0=sb["fill_rate_vs_d0"], b_maker_exit_rate=sb["maker_exit_rate"],
            b_mk60_c=sb["mk60_c"], b_mk600_c=sb["mk600_c"], b_n600=sb["n600"],
            b_entry_mk600_c=sb["entry_mk600_c"], b_n_entry600=sb["n_entry600"],
            b_exit_mk600_c=sb["exit_mk600_c"], b_n_exit600=sb["n_exit600"],
            b_errors=sb["errors_bot"],
        )
    if stop is not None:
        out["verdict"] = f"FAIL: stopped ({out['stopped']}) after {out['hours_a']:.1f} h"
    elif out["hours_a"] < hours - 0.6:
        out["verdict"] = f"running: A quoted {out['hours_a']:.1f} h of {hours:g}"
    else:
        bad = [k for k, ok in checks.items() if not ok]
        out["verdict"] = "PASS" if not bad else "FAIL: " + ", ".join(bad)
    return out


_US_WX = ("nyc", "new york", "dallas", "miami", "san francisco", "chicago",
          "los angeles", "atlanta", "seattle", "austin", "denver", "houston")


def _is_us_wx(q):
    ql = (q or "").lower()
    return "°f" in ql or any(c in ql for c in _US_WX)


def h20_v2_report(events, hours=24.0, util_min=0.70, util_min_hours=12.0, mk600_min=-0.5, us_mk600_min=-1.5,
                  max_held_max=12.1, max_ex_open=2, min_pred_per100=3.0, pos_max=2.0,
                  live_mode=False, min_entry_fills=10, min_all_fills=15, min_us_fills=5, min_us_fills_live=10):
    """H20 v2 report (research/PREREG_H20_V2.md, phase 22): Adaptive D + 7-point slot/capital checklist on $100
    quote budget. Separates strategy failure (markout / wallet / stop) from capital-management failure (utilization
    < 70% of target_cap over >= 12 h window, exiting_open > 2, max_held_h > 12.1 h, admission violations < $3/$100/d).
    Stage A requires min sample sizes (entry n >= 10, all n >= 15, US entry n >= 5) for PASS, returning EXTEND_48H
    when operational/quality gates pass or are borderline but sample size is still below minimum."""
    ev = events or []
    r = phase2(ev, net_per100_min=2.0, hours=hours) if ev else {"verdict": "no data"}
    starts = [e["ts"] for e in ev if e["event"] == "start"]
    t0 = min(starts) if starts else None
    t1 = (t0 + hours * 3600) if t0 is not None else None
    inside = [e for e in ev if t0 is not None and t0 <= e["ts"] <= t1]
    errs = [e for e in inside if e["event"] == "error"]
    net_errs = sum(1 for e in errs if _NET_ERR.search(e.get("error", "")))
    rebs = [e for e in inside if e["event"] == "rebalance"]
    qmap = {}
    for rb in rebs:
        for c, m in (rb.get("markets") or {}).items():
            if m.get("q"):
                qmap[c] = m["q"]

    # Track open position lifecycles to compute true max_held_h (closed AND still-open) and admission violations
    pos_q, open_since = collections.defaultdict(float), {}
    max_held_h = float(r.get("max_flatten_held_h") or 0.0)
    bad_adm = 0
    entry_fills = [e for e in inside if e["event"] == "fill" and not e.get("sell")]
    exit_fills = [e for e in inside if e["event"] == "fill" and e.get("sell")]
    flattens = [e for e in inside if e["event"] == "flatten"]
    for e in inside:
        if e["event"] in ("fill", "flatten"):
            c = e["mkt"]
            dq = e["size"] if e["side"] == "bid" else -e["size"]
            prev = pos_q[c]
            pos_q[c] += dq
            if abs(prev) < 5.0 and abs(pos_q[c]) >= 5.0:
                open_since[c] = e["ts"]
                if e["event"] == "fill" and not e.get("sell") and min_pred_per100 > 0:
                    rb = next((x for x in reversed(rebs) if x["ts"] <= e["ts"]), None)
                    if rb is not None:
                        m = (rb.get("markets") or {}).get(c)
                        if m is not None and c in (rb.get("target") or []):
                            cap_m = float(m.get("quote_cap") or 0.0)
                            p100 = (float(m.get("m1_usd_day") or 0.0) * 100.0 / cap_m) if cap_m > 0 else 0.0
                            if p100 + 1e-9 < min_pred_per100:
                                bad_adm += 1
            elif abs(pos_q[c]) < 5.0 and c in open_since:
                max_held_h = max(max_held_h, (e["ts"] - open_since.pop(c)) / 3600.0)
    t_now = inside[-1]["ts"] if inside else (t0 or 0.0)
    for c, ts_o in open_since.items():
        if abs(pos_q[c]) >= 5.0:
            max_held_h = max(max_held_h, (t_now - ts_o) / 3600.0)

    mk600_all, n600 = markout_c(ev, 600, t0, t1)
    entry_mk600, n_en = markout_c(ev, 600, t0, t1, sell=False)
    exit_mk600, n_ex = markout_c(ev, 600, t0, t1, sell=True)
    us_ev = [e for e in ev if e.get("event") not in ("fill", "markout") or _is_us_wx(qmap.get(e.get("mkt"), ""))]
    us_en_mk600, us_n_en = markout_c(us_ev, 600, t0, t1, sell=False)

    lm = live_money(ev) if live_mode else None
    wallet_d = ((lm["equity"] - lm["equity0"])
                if lm and lm.get("equity") is not None and lm.get("equity0") is not None else None)
    stop = next((e for e in ev if e["event"] == "stop"), None)
    util = r.get("utilization")
    util_win_h = (r.get("windows") or 0) * 0.5
    max_ex = r.get("max_exiting_open") or 0
    max_pn = max_pos_n(inside)
    err_bot = len(errs) - net_errs
    hrs = r.get("hours", 0.0)

    v = lambda x, ok: x is not None and ok(x)
    util_ok = util_win_h + 1e-9 >= util_min_hours and v(util, lambda x: x >= util_min)
    if live_mode:
        sample_ok = us_n_en >= min_us_fills_live
        mk_val_ok = (v(entry_mk600, lambda x: x >= us_mk600_min)
                     and (us_n_en == 0 or v(us_en_mk600, lambda x: x >= us_mk600_min)))
        mk_ok = mk_val_ok and sample_ok
        mk_label = f"entry markout 600 s (US n>={min_us_fills_live} & all) >= {us_mk600_min:g} c"
    else:
        sample_ok = (n_en >= min_entry_fills and n600 >= min_all_fills and us_n_en >= min_us_fills)
        mk_val_ok = (v(entry_mk600, lambda x: x >= mk600_min)
                     and v(mk600_all, lambda x: x >= -1.5)
                     and (us_n_en == 0 or v(us_en_mk600, lambda x: x >= mk600_min)))
        mk_ok = mk_val_ok and sample_ok
        mk_label = (f"entry markout 600 s >= {mk600_min:g} c (entry n>={min_entry_fills}, "
                    f"all n>={min_all_fills}, US n>={min_us_fills})")

    checks = {
        f"utilization AvgQ/target >= {util_min:.0%} (window >= {util_min_hours:g} h)": util_ok,
        mk_label: mk_ok,
        f"max_held_h <= {max_held_max:g} h": max_held_h <= max_held_max + 1e-9,
        f"exiting open positions <= {max_ex_open}": max_ex <= max_ex_open,
        f"0 entries < ${min_pred_per100:g}/$100/d": bad_adm == 0,
        f"bot errors 0, no stop, pos <= {pos_max:g} N": err_bot == 0 and stop is None and max_pn <= pos_max + 1e-9,
    }
    if live_mode:
        checks["wallet delta >= $0"] = wallet_d is not None and wallet_d >= 0.0

    # Separate strategy failure vs capital-management failure (PREREG_H20_V2.md)
    strat_fail = (not mk_ok) or (stop is not None) or (live_mode and wallet_d is not None and wallet_d < 0.0)
    cap_fail = ((not util_ok) or (max_ex > max_ex_open)
                or (max_held_h > max_held_max + 1e-9) or (bad_adm > 0))
    fail_class = ("dual" if strat_fail and cap_fail else
                  "strategy" if strat_fail else
                  "capital" if cap_fail else "none")

    out = {
        "a": r, "hours": hrs, "util_window_h": round(util_win_h, 1),
        "quote_cap_usd": r.get("quote_cap_usd"), "target_cap_usd": r.get("target_cap_usd"),
        "utilization": util, "m1_usd_day": r.get("m1_usd_day"), "m1_per100": r.get("m1_per100"),
        "net_usd_day": r.get("net_usd_day"), "net_per100": r.get("net_per100"),
        "entry_fills": len(entry_fills), "exit_fills": len(exit_fills), "flattens": len(flattens),
        "mk600_c": mk600_all, "n600": n600,
        "entry_mk600_c": entry_mk600, "n_entry600": n_en,
        "exit_mk600_c": exit_mk600, "n_exit600": n_ex,
        "us_entry_mk600_c": us_en_mk600, "us_n_entry600": us_n_en,
        "sample_ok": sample_ok,
        "max_held_h": round(max_held_h, 2), "max_exiting_open": max_ex,
        "bad_admission_entries": bad_adm, "errors_bot": err_bot, "errors_net": net_errs,
        "max_pos_n": max_pn, "stopped": stop.get("reason") if stop else None,
        "wallet_delta": wallet_d, "paid_ratio": lm.get("ratio") if lm else None,
        "fail_class": fail_class, "checks": checks,
    }
    if stop is not None:
        out["verdict"] = f"FAIL ({fail_class}): stopped ({out['stopped']}) after {hrs:.1f} h"
    elif hrs < hours - 0.6:
        out["verdict"] = f"running: quoted {hrs:.1f} h of {hours:g}"
    else:
        bad = [k for k, ok in checks.items() if not ok]
        if not bad:
            out["verdict"] = "PASS"
        else:
            ops_clean = (err_bot == 0 and bad_adm == 0 and max_ex <= max_ex_open and max_held_h <= max_held_max + 1e-9)
            util_border = (util_win_h + 1e-9 >= util_min_hours and util is not None and 0.68 <= util)
            mk_not_toxic = (n_en == 0 or (entry_mk600 is not None and entry_mk600 >= -0.6)) and (
                n600 == 0 or (mk600_all is not None and mk600_all >= -1.5))
            need_extend = ((not sample_ok)
                           or (util is not None and 0.68 <= util < util_min)
                           or (entry_mk600 is not None and -0.6 <= entry_mk600 < mk600_min))
            if (not live_mode and hours <= 24.5 and ops_clean and util_border and mk_not_toxic and need_extend):
                reasons = []
                if not sample_ok:
                    reasons.append(f"n<{min_entry_fills}/{min_all_fills}/{min_us_fills} "
                                   f"(entry={n_en}, all={n600}, US={us_n_en})")
                if util is not None and util < util_min:
                    reasons.append(f"util={util:.1%}")
                if entry_mk600 is not None and entry_mk600 < mk600_min:
                    reasons.append(f"entry_mk={entry_mk600:+.2f}c")
                out["verdict"] = "EXTEND_48H: " + ", ".join(reasons)
            else:
                out["verdict"] = f"FAIL ({fail_class}): " + ", ".join(bad)
    return out


def phase23_report(events, hours=48.0, live_mode=False, min_avail_us=4.0, min_m1_model=2.40,
                   paid_mult=1.23, us_mk600_min=-0.5, min_us_fills=5, min_us_fills_live=10,
                   min_net_per100_live=3.0, max_held_max=12.1, max_ex_open=2,
                   min_pred_per100=2.0, pos_max=1.05):
    """Phase 23 report (research/PREREG_PHASE23.md, Variant B: US-only D=1, sp<=4c, ev_max=2, adm=$2/$100/d, $150).
    Step 2 (48 h paper) PASS gates:
      - avg available US markets >= 4.0
      - honest M1 model >= $2.40/day (projected paid >= $3.00/day at 1.23x)
      - US entry markout 600 s >= -0.5 c on >= 5 fills
      - paper net >= $0/day (M1 + trading >= 0)
      - 0 bad admissions (< $2/$100/d), 0 non-US markets quoted, max_held_h <= 12.1 h, exiting_open <= 2
      - 0 bot errors, no stop, max position <= 1.05 N (pos_hard_mult=1.0 protection)
    Step 3 (48-72 h Live Canary $150, stop $15) PASS gates:
      - wallet delta >= $0, Net/$100 >= $3.0/day, paid/M1 >= 0.6x
      - US entry markout 600 s >= -0.5 c on >= 10 fills (hard refuse < -1.0 c)
      - 0 errors, 0 stops, 0 limit violations, 0 non-US markets.
    """
    base = h20_v2_report(events, hours=hours, util_min=0.70, util_min_hours=12.0,
                         mk600_min=us_mk600_min, us_mk600_min=us_mk600_min,
                         max_held_max=max_held_max, max_ex_open=max_ex_open,
                         min_pred_per100=min_pred_per100, pos_max=pos_max,
                         live_mode=live_mode, min_entry_fills=min_us_fills,
                         min_all_fills=min_us_fills, min_us_fills=min_us_fills,
                         min_us_fills_live=min_us_fills_live)
    ev = events or []
    starts = [e["ts"] for e in ev if e["event"] == "start"]
    t0 = min(starts) if starts else None
    t1 = (t0 + hours * 3600) if t0 is not None else None
    inside = [e for e in ev if t0 is not None and t0 <= e["ts"] <= t1]
    rebs = [e for e in inside if e["event"] == "rebalance"]
    avails = [float(rb["summary"]["available_markets"]) for rb in rebs
              if isinstance(rb.get("summary"), dict) and "available_markets" in rb["summary"]]
    avg_avail = (sum(avails) / len(avails)) if avails else None
    non_us_targets = 0
    for rb in rebs:
        mkts = rb.get("markets") or {}
        for c in (rb.get("target") or []):
            q = (mkts.get(c) or {}).get("q") or ""
            if q and not _is_us_wx(q):
                non_us_targets += 1

    m1_day = base.get("m1_usd_day")
    m1_paid_est = (m1_day * paid_mult) if m1_day is not None else None
    net_day = base.get("net_usd_day")
    net_p100 = base.get("net_per100")
    us_mk = base.get("us_entry_mk600_c")
    us_n = base.get("us_n_entry600") or 0
    err_bot = base.get("errors_bot") or 0
    stop = base.get("stopped")
    max_pn = base.get("max_pos_n") or 0.0
    max_held = base.get("max_held_h") or 0.0
    max_ex = base.get("max_exiting_open") or 0
    bad_adm = base.get("bad_admission_entries") or 0
    wallet_d = base.get("wallet_delta")
    paid_ratio = base.get("paid_ratio")
    hrs = base.get("hours") or 0.0
    qcap = base.get("quote_cap_usd")
    live_net_p100 = ((wallet_d / (hrs / 24.0)) / qcap * 100.0
                     if (live_mode and wallet_d is not None and hrs > 0 and qcap and qcap > 0) else None)

    v = lambda x, ok: x is not None and ok(x)
    req_n = min_us_fills_live if live_mode else min_us_fills
    mk_ok = (us_n >= req_n) and v(us_mk, lambda x: x >= us_mk600_min)
    limits_ok = (max_held <= max_held_max + 1e-9 and max_ex <= max_ex_open
                 and bad_adm == 0 and non_us_targets == 0)
    ops_ok = (err_bot == 0 and stop is None and max_pn <= pos_max + 1e-9)

    if live_mode:
        checks = {
            "wallet delta >= $0": wallet_d is not None and wallet_d >= 0.0,
            f"US entry markout 600 s >= {us_mk600_min:g} c (n>={req_n})": mk_ok,
            f"live Net/$100 >= ${min_net_per100_live:g}/d": v(live_net_p100, lambda x: x >= min_net_per100_live),
            "paid / M1 >= 0.6x": v(paid_ratio, lambda x: x >= 0.6),
            "slot & US-only limits (held<=12.1h, ex<=2, adm=0, nonUS=0)": limits_ok,
            f"bot errors 0, no stop, pos <= {pos_max:g} N": ops_ok,
        }
    else:
        checks = {
            f"avg available US pool >= {min_avail_us:g} markets": v(avg_avail, lambda x: x >= min_avail_us),
            f"M1 model >= ${min_m1_model:.2f}/d (paid >= $3.00/d)": v(m1_day, lambda x: x >= min_m1_model),
            f"US entry markout 600 s >= {us_mk600_min:g} c (n>={req_n})": mk_ok,
            "paper Net (M1 + trading) >= $0/d": v(net_day, lambda x: x >= 0.0),
            "slot & US-only limits (held<=12.1h, ex<=2, adm=0, nonUS=0)": limits_ok,
            f"bot errors 0, no stop, pos <= {pos_max:g} N": ops_ok,
        }

    out = dict(base, avg_avail_us=round(avg_avail, 2) if avg_avail is not None else None,
               non_us_targets=non_us_targets, m1_paid_est=m1_paid_est,
               live_net_per100=live_net_p100, checks=checks)
    if stop is not None:
        out["verdict"] = f"FAIL: stopped ({stop}) after {hrs:.1f} h"
    elif hrs < hours - 0.6:
        out["verdict"] = f"running: quoted {hrs:.1f} h of {hours:g}"
    else:
        bad = [k for k, ok in checks.items() if not ok]
        out["verdict"] = "PASS" if not bad else "FAIL: " + ", ".join(bad)
    return out


def load_events(lp_dir, mode):
    path = os.path.join(lp_dir, f"{mode}.jsonl")
    if not os.path.exists(path):
        return []
    with open(path) as f:
        return [json.loads(line) for line in f]


# --------------------------------------------------------------------------------------------------
# CLI entry points (called from polybot/__main__.py)

async def _live_exec(cfg=None):
    from .config import load_dotenv
    load_dotenv()
    key = os.environ.get("POLYMARKET_PRIVATE_KEY", "").strip()
    if not key:
        raise SystemExit("POLYMARKET_PRIVATE_KEY is not set")
    cfg = cfg or from_env()
    return await LiveExec.create(key, os.environ.get("FUNDER_ADDRESS", "").strip(),
                                 os.environ.get("POLYMARKET_RELAYER_KEY", "").strip(),
                                 os.environ.get("POLYMARKET_RELAYER_ADDRESS", "").strip(),
                                 rotate_reqs=cfg.http_rotate_reqs, rotate_s=cfg.http_rotate_s)


async def sell_round_trip(ex, m, bids, asks, out=print, books_fn=None, size=5.0, floor=0.10):
    """Phase 8 live-check: the bot's taker close on the real exchange, which phase 3 never managed and phases 4-7 only
    ran in the SDK simulator. A market BUY of `size` YES (about size x the best ask, at most 2 c above it), then the
    bot's own close: a market SELL of the shares held, never below the mid minus `floor`. Costs the spread on 5
    shares and the fees, a few cents. True when both legs filled and the shares are gone; if the sale fails, the
    shares stay in the wallet (sell them on polymarket.com)."""
    r = await ex.take(m, "bid", size, bids, asks, sell=False)
    if not r or r.get("size", 0.0) <= 1e-9:
        out(f"   !! the market BUY did not fill: {r}")
        return False
    held = (await ex.balances(m, fresh=True))[0]
    out(f"   bought {r['size']:.2f} YES at {r['price']:.3f}; the wallet holds {held:.2f}")
    bk = (await asyncio.to_thread(books_fn or books, [m["yes"]])).get(m["yes"])
    b2, a2 = (bk[0], bk[1]) if bk else (bids, asks)
    mid = (b2[0][0] + a2[0][0]) / 2 if b2 and a2 else bids[0][0]
    r2 = await ex.take(m, "ask", held, b2, a2, sell=True, limit=round(mid - floor, 6))
    left = (await ex.balances(m, fresh=True))[0]
    if not r2 or r2.get("size", 0.0) <= 1e-9 or left >= 1.0:
        out(f"   !! the taker close did not sell the shares: {r2}; the wallet holds {left:.2f} YES")
        return False
    out(f"   sold {r2['size']:.2f} YES at {r2['price']:.3f} (floor {mid - floor:.3f}); the wallet holds {left:.2f} YES; "
        f"round trip cost about ${r['size'] * r['price'] - r2['size'] * r2['price']:.2f}")
    return True


async def live_check(cfg, out=print):
    """Before a live run (research/PREREG_PHASE3.md, step 0): the keys, the wallet, the exchange allowance and the
    order path, without spending money (phase 8, live_sell_test: plus a real 5-share round trip, sell_round_trip). One post-only BUY of the exchange minimum size rests 10 ticks below the
    best bid of a liquid rewarded market for a few seconds and is cancelled; it fills only if that market falls
    10 ticks within seconds (then it is a normal small position, closed by the bot's rules or by hand).
    Returns 0 when every step passed, 1 otherwise."""
    ok = True

    def bad(msg):
        nonlocal ok
        ok = False
        out("   !! " + msg)
    ex = await LiveExec.create(os.environ.get("POLYMARKET_PRIVATE_KEY", ""), os.environ.get("FUNDER_ADDRESS"),
                               os.environ.get("POLYMARKET_RELAYER_KEY"), os.environ.get("POLYMARKET_RELAYER_ADDRESS"),
                               log=out, rotate_reqs=cfg.http_rotate_reqs, rotate_s=cfg.http_rotate_s)
    cond = None
    try:
        b = await ex.c.get_balance_allowance(asset_type="COLLATERAL")
        cash = b.balance / 1e6
        out(f"1. wallet USDC ${cash:.2f} (planned capital ${cfg.capital_usd:.0f}); allowances {b.allowances}")
        if cash < 0.9 * cfg.capital_usd:
            bad(f"below 90% of the planned capital: the bot will refuse to start a live run")
        if not any(int(v) > 0 for v in (b.allowances or {}).values()):
            bad("no USDC allowance for the exchange: trade once on polymarket.com with this wallet, then check again")
        rw = await asyncio.to_thread(rewards_config)
        top = sorted((c for c, r in rw.items() if r["rate"] > 0 and r["min"] <= cfg.max_min_size),
                     key=lambda c: -rw[c]["rate"])[:40]
        gm = await asyncio.to_thread(gamma_markets, top)
        pick = None
        # phase 8 (2 Dec live): a market with protocol v2 tokens first, so the round trip also tests their balances
        order = sorted(top, key=lambda c: LiveExec.asset_type(
            meta_of(gm[c]).get("token") if gm.get(c) else "") != "CONDITIONAL-V2")
        for c in order:
            g = gm.get(c)
            if not g or not g.get("active") or g.get("closed") or not g.get("acceptingOrders") or g.get("gameStartTime"):
                continue
            m = meta_of(g)
            bk = (await asyncio.to_thread(books, [m["token"]])).get(m["token"])
            if bk and bk[0] and bk[1] and 0.2 <= bk[0][0][0] <= 0.8:
                pick = (c, m, g, bk)
                break
        if pick is None:
            bad("no liquid rewarded market found for the order test")
            return 1
        cond, m, g, (bids, asks, tick) = pick
        size = max(5.0, float(g.get("orderMinSize") or 5.0))
        price = round(max(tick, bids[0][0] - 10 * tick), 4)
        out(f"2. order test on \"{(g.get('question') or cond)[:60]}\" ({LiveExec.asset_type(m['token'])} tokens): "
            f"best bid {bids[0][0]}, our post-only BUY YES "
            f"{size:g} at {price} (${size * price:.2f} would be spent only if it filled)")
        oid = await ex.place({"cond": cond, "yes": m["token"], "no": m["no"]}, "bid", price, size)
        if not oid:
            bad("the order was not accepted (see the reason above)")
        else:
            out(f"   accepted: {oid}")
            await asyncio.sleep(3)
            sc = await ex.scoring([oid])
            out(f"   reward scoring of the order: {sc}")
            res = await ex.cancel({"cond": cond}, oid)
            out(f"   cancelled ({res})")
        n = 0
        async for _ in ex.c.list_account_trades(after=str(int(time.time()) - 7 * 86400)).iter_items():
            n += 1
            if n >= 50:
                break
        out(f"3. account trade list readable: {n} trades in the last 7 days")
        day = time.strftime("%Y-%m-%d", time.gmtime(time.time() - 86400))
        e = await ex.earnings(day)
        out(f"4. reward earnings readable: {day}: ${sum((e or {}).values()):.2f}" if e is not None else "4. earnings: failed")
        if e is None:
            bad("reward earnings could not be read")
        pct = await ex.reward_pct()
        out(f"5. reward percentages readable: {'yes' if pct is not None else 'no'}")
        # 6 (26 Nov): the calls that failed live, built and signed by the SDK but NOT posted: a market SELL of
        # shares (phase 4 taker close) and a market BUY of an amount (phase 2-3 taker close)
        try:
            await ex.c.create_market_order(token_id=m["token"], side="SELL", shares=f"{size:.2f}",
                                           min_price=f"{max(tick, bids[0][0] - 2 * tick):.4f}", order_type="FAK")
            await ex.c.create_market_order(token_id=m["no"], side="BUY", amount="1.00",
                                           max_price=f"{min(0.99, 1 - bids[0][0] + 2 * tick):.4f}", order_type="FAK")
            out("6. taker close orders (market SELL of shares, market BUY of an amount): built and signed, not posted")
        except Exception as e:
            bad(f"a taker close order cannot be built: {e!r:.200}")
        # 7: selling the tokens held (sell_to_reduce) needs the exchange's approval of the conditional tokens
        tb = await ex.c.get_balance_allowance(asset_type="CONDITIONAL", token_id=m["token"])
        if any(int(v) > 0 for v in (tb.allowances or {}).values()):
            out("7. conditional token allowance for the exchange: set (the bot can sell the tokens it holds)")
        elif cfg.sell_to_reduce:
            bad("no conditional token allowance: the bot could buy but not sell; sell any token once on "
                "polymarket.com with this wallet, then check again")
        else:
            out("7. note: no conditional token allowance (only needed with sell_to_reduce)")
        if cfg.live_sell_test:                         # phase 8: the close path on the real exchange (real money)
            out(f"8. taker close test on the real exchange: buy 5 YES of \"{(g.get('question') or cond)[:50]}\" and "
                f"sell them back with the bot's close (costs a few cents)")
            mk = {"cond": cond, "yes": m["token"], "no": m["no"], "tick": tick, "fee_rate": m.get("fee_rate", 0.0)}
            bk = (await asyncio.to_thread(books, [m["token"]])).get(m["token"])
            if not bk or not bk[0] or not bk[1]:
                bad("no book for the taker close test")
            elif not await sell_round_trip(ex, mk, bk[0], bk[1], out):
                bad("the taker close test failed: no live run until it passes")
        if os.environ.get("POLYMARKET_RELAYER_KEY") and os.environ.get("POLYMARKET_RELAYER_ADDRESS"):
            out("9. relayer key: set (YES + NO pairs can be merged)")
        elif cfg.sell_to_reduce:
            out("9. note: no relayer key: polymarket-client cannot merge YES + NO pairs without one; with "
                "sell_to_reduce the bot forms no pairs, pairs made by hand wait for the outcome ($1 each)")
        else:
            bad("no relayer key: polymarket-client merges pairs only through the relayer (with a relayer or builder "
                "API key); without one the pairs lock the capital (phases 2-3)")
    except Exception as e:
        bad(f"failed: {e!r:.300}")
    finally:
        if cond:
            await ex._cancel_market(cond)
        await ex.c.close()
    out("RESULT: OK, the live path works" if ok else "RESULT: fix the problems marked !! before a live run")
    return 0 if ok else 1


def cli(cmd, args):
    from .config import load_dotenv
    load_dotenv()
    cfg = from_env()
    if cmd == "lp-live-check":
        sys.exit(asyncio.run(live_check(cfg)))
    if cmd == "lp-select":
        for m in select(cfg):
            print(f"  ${m['m1_usd_day']:6.2f}/day  N={m['N']:.0f}  v={m['v']}c  mid {m['mid']:.3f}  cap ${m['quote_cap']:.0f}  {m['q'][:70]}")
        return
    if cmd == "lp-report":
        mode = args[0] if args else "live"
        s = summarize(load_events(cfg.lp_dir, mode), cfg)
        for k, v in s.items():
            print(f"{k}: {v}")
        return
    if cmd == "lp-phase1":
        # lp-phase1 [paper] [--exclude TEXT ...]: TEXT matches market questions in LP_DIR/markets.json
        mode = args[0] if args and not args[0].startswith("--") else "paper"
        texts = [args[i + 1] for i, a in enumerate(args) if a == "--exclude" and i + 1 < len(args)]
        with open(os.path.join(cfg.lp_dir, "markets.json")) as f:
            ms = json.load(f)["markets"]
        qs = {m["cond"]: m["q"] for m in ms}
        ex = {c for c, q in qs.items() for t in texts if t.lower() in (q or "").lower()}
        qcap = sum(float(m.get("quote_cap") or 0.0) for m in ms if m["cond"] not in ex) or None
        r = phase1(load_events(cfg.lp_dir, mode), exclude=ex, m1_per_100_min=cfg.m1_per_100_min, quote_cap_usd=qcap)
        print("excluded:", [qs[c][:60] for c in ex])
        for k, v in r.items():
            if k != "markets":
                print(f"{k}: {v}")
        for c, v in (r.get("markets") or {}).items():
            print(" ", (qs.get(c) or c)[:50], {k: (round(x, 3) if isinstance(x, float) else x) for k, x in v.items()})
        return
    if cmd == "lp-phase2":
        # lp-phase2 [paper|live]: phase 2 report (research/PREREG_PHASE2.md) from LP_DIR/<mode>.jsonl
        mode = args[0] if args else "paper"
        r = phase2(load_events(cfg.lp_dir, mode))
        for k, v in r.items():
            print(f"{k}: {round(v, 4) if isinstance(v, float) else v}")
        return
    if cmd == "lp-earnings":
        # fetch the rewards actually paid for every complete UTC day of the live run (every market of the wallet,
        # the rolling portfolio included) and append them to the journal; a later fetch of a day replaces it
        lp_dir = os.path.join(os.environ["POLYBOT_DATA"], "live") if os.environ.get("POLYBOT_DATA") else cfg.lp_dir
        ev = load_events(lp_dir, "live")
        t0 = min((e["ts"] for e in ev if e["event"] == "start"), default=None)
        if t0 is None:
            raise SystemExit(f"no live journal in {lp_dir}")

        async def go():
            ex = await _live_exec()
            j = Journal(os.path.join(lp_dir, "live.jsonl"))
            day = time.strftime("%Y-%m-%d", time.gmtime(t0))
            last = time.strftime("%Y-%m-%d", time.gmtime(time.time() - 86400))
            tot = 0.0
            while day <= last:                              # complete UTC days only
                e = await ex.earnings(day)
                if e is not None:
                    j.write("earnings", day=day, by_market={c: float(v) for c, v in e.items()})
                    tot += sum(float(v) for v in e.values())
                    print(day, f"${sum(float(v) for v in e.values()):.2f}")
                day = time.strftime("%Y-%m-%d", time.gmtime(time.mktime(time.strptime(day, "%Y-%m-%d")) - time.timezone + 86400))
            print(f"total ${tot:.2f}")
            j.close()
            await ex.c.close()
        asyncio.run(go())
        return
    sel = json.load(open(os.path.join(cfg.lp_dir, "markets.json")))["markets"]
    if len(sel) < cfg.markets_min:
        raise SystemExit(f"only {len(sel)} markets selected; need {cfg.markets_min}")
    if cmd == "lp-paper":
        prior = load_events(cfg.lp_dir, "paper") if os.environ.get("LP_RESUME") == "1" else []
        t = LPTest(cfg, PaperExec(every_s=cfg.fills_every_s, lifetime=cfg.paper_lifetime), Journal(os.path.join(cfg.lp_dir, "paper.jsonl")), sel)
        t.restore(prior)                                  # LP_RESUME=1: continue the same run after a restart
        asyncio.run(t.run())
        return
    if cmd == "lp-live":
        if "--i-understand-live" not in args:
            raise SystemExit("lp-live sends real orders. Re-run with --i-understand-live.")
        async def go():
            ex = await _live_exec()
            try:
                bal = await ex.c.get_balance_allowance(asset_type="COLLATERAL")
                if bal.balance / 1e6 < cfg.capital_usd * 0.9:
                    raise SystemExit(f"collateral ${bal.balance / 1e6:.2f} is below the planned ${cfg.capital_usd:.0f}")
                if bal.balance / 1e6 > cfg.capital_usd * 1.5:
                    print(f"warning: wallet holds ${bal.balance / 1e6:.2f}; the stop protects only ${cfg.stop_loss_usd:.0f} of it")
                await LPTest(cfg, ex, Journal(os.path.join(cfg.lp_dir, "live.jsonl")), sel).run()
            finally:
                await ex.close()
        asyncio.run(go())
        return
    raise SystemExit(f"unknown command {cmd}")
