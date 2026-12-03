"""H13 data (3 Dec, after the phase 8 live): the public taker tape of currently rewarded markets in every category,
to measure how toxic the flow a passive quote meets is outside weather.

    python research/tools/cat_collect.py OUT_DIR [--days 7] [--per-cat 60] [--min-rate 10] [--sleep 0.15]

Markets: the current liquidity-rewards list (clob /rewards/markets/current) with a daily reward of at least
--min-rate, a two-sided book with the mid in [0.10, 0.90] (gamma bestBid / bestAsk), at least 2 days to the end and
some volume in the last 24 h. Category by keywords of the question and event title (category()). Up to --per-cat
markets per category, a fixed random sample (seed 13).

One file per market: OUT_DIR/<conditionId>.json {"meta", "trades", "prices"} as research/tools/wx_collect.py:
every taker trade of the last --days days (data-api /v2/trades) and the 1-minute YES price history of the same days
(clob /prices-history). Existing files are skipped. Public endpoints only, no keys.
"""
import json
import os
import random
import re
import sys
import time
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from wx_collect import CLOB, DATA, GAMMA, get  # noqa: E402

CATS = [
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


def category(text):
    t = (text or "").lower()
    for name, rx in CATS:
        if re.search(rx, t):
            return name
    return "other"


def rewards():
    out, cur = [], None
    while True:
        d = get(f"{CLOB}/rewards/markets/current?" + urllib.parse.urlencode({"next_cursor": cur} if cur else {}))
        out += d.get("data") or []
        cur = d.get("next_cursor")
        if not cur or cur == "LTE=" or not d.get("data"):
            return out


def gamma_meta(conds):
    out = {}
    for i in range(0, len(conds), 50):
        q = urllib.parse.urlencode([("condition_ids", c) for c in conds[i:i + 50]] + [("limit", 50)])
        for m in get(f"{GAMMA}/markets?" + q) or []:
            out[m.get("conditionId")] = m
        time.sleep(0.1)
    return out


def trades_since(cond, since):
    out, cur = [], None
    while True:
        q = {"condition_id": cond, "limit": 1000, "taker_only": "true"}
        if cur:
            q["cursor"] = cur
        d = get(f"{DATA}/v2/trades?" + urllib.parse.urlencode(q))
        rows = d.get("data") or []
        out += [{k: t[k] for k in ("side", "outcome_index", "price", "size", "timestamp", "proxy_wallet",
                                   "transaction_hash")} for t in rows if t["timestamp"] >= since]
        cur = (d.get("pagination") or {}).get("next_cursor")
        if not cur or not rows or min(t["timestamp"] for t in rows) < since:
            return out


def main():
    outd = sys.argv[1]
    arg = lambda k, d: type(d)(sys.argv[sys.argv.index(k) + 1]) if k in sys.argv else d
    days, per, min_rate, pause = arg("--days", 7), arg("--per-cat", 60), arg("--min-rate", 10.0), arg("--sleep", 0.15)
    os.makedirs(outd, exist_ok=True)
    now = time.time()
    rw = {r["condition_id"]: r for r in rewards() if float(r.get("total_daily_rate") or 0) >= min_rate}
    print(f"{len(rw)} rewarded markets at >= ${min_rate}/day", flush=True)
    gm = gamma_meta(list(rw))
    pool = {}
    for cond, m in gm.items():
        try:
            bid, ask = float(m.get("bestBid") or 0), float(m.get("bestAsk") or 0)
            end = time.mktime(time.strptime((m.get("endDate") or "")[:19], "%Y-%m-%dT%H:%M:%S")) - time.timezone
        except ValueError:
            continue
        mid = (bid + ask) / 2
        if not (0 < bid < ask) or not 0.10 <= mid <= 0.90 or end < now + 2 * 86400:
            continue
        if float(m.get("volume24hr") or 0) < 50:
            continue
        ev = (m.get("events") or [{}])[0]
        cat = category(f"{m.get('question')} {ev.get('title')}")
        pool.setdefault(cat, []).append(cond)
    print({k: len(v) for k, v in sorted(pool.items())}, flush=True)
    rnd = random.Random(13)
    since = now - days * 86400
    n = 0
    for cat, conds in sorted(pool.items()):
        rnd.shuffle(conds)
        for cond in conds[:per]:
            path = os.path.join(outd, f"{cond}.json")
            if os.path.exists(path):
                continue
            m, r = gm[cond], rw[cond]
            try:
                toks = json.loads(m.get("clobTokenIds") or "[]")
                ev = (m.get("events") or [{}])[0]
                meta = {k: m.get(k) for k in ("question", "conditionId", "endDate", "createdAt", "negRisk",
                                              "volume24hr", "orderPriceMinTickSize", "bestBid", "bestAsk")}
                meta.update(category=cat, event=ev.get("slug"), event_title=ev.get("title"), tokens=toks,
                            rate=float(r.get("total_daily_rate") or 0), max_spread=r.get("rewards_max_spread"),
                            min_size=r.get("rewards_min_size"))
                tr = trades_since(cond, since)
                time.sleep(pause)
                ph = get(f"{CLOB}/prices-history?" + urllib.parse.urlencode(
                    {"market": toks[0], "startTs": int(since), "endTs": int(now), "fidelity": 1})).get("history", []) \
                    if toks else []
                time.sleep(pause)
                with open(path + ".tmp", "w") as f:
                    json.dump({"meta": meta, "trades": tr, "prices": ph}, f)
                os.replace(path + ".tmp", path)
                n += 1
                if n % 25 == 0:
                    print(f"{n} markets", flush=True)
            except Exception as ex:
                print(f"{cond[:12]} failed: {ex!r:.120}", flush=True)
    print(f"done: {n} new markets", flush=True)


if __name__ == "__main__":
    main()
