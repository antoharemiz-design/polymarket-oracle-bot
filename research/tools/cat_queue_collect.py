"""H13 data (3 Dec): the public taker tape and 1-minute mid of rewarded markets of every category over the period of
the lp_scan book snapshots (19-23 Nov), for the queue study of research/tools/cat_queue_study.py.

    python research/tools/cat_queue_collect.py SCAN_DIR OUT_DIR [--per-cat 40] [--min-rate 10] [--max-pages 30]
                                               [--conds CONDS.json]

Markets: every market of the snapshots with a daily reward of at least --min-rate in the first snapshot and a two-sided
book with the mid in [0.10, 0.90]; category by keywords (cat_collect.category) of the question and event title of the
newest meta file; a fixed random sample (seed 13) of --per-cat markets per category (weather is in wx_collect data).
One file per market: OUT_DIR/<conditionId>.json {"meta", "trades", "prices"}, trades and prices inside the snapshot
period only. Public endpoints only, no keys.
--conds CONDS.json: instead of the random sample, the markets listed there ({category: [conditionId, ...]}, the
--dump-top output of research/tools/cat_m1_oos.py: the best-paying markets, to test whether they have worse flow).
"""
import glob
import gzip
import json
import os
import random
import sys
import time
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from cat_collect import category  # noqa: E402
from wx_collect import CLOB, DATA, get  # noqa: E402


def trades_between(cond, since, until, max_pages):
    out, cur = [], None
    for _ in range(max_pages):
        q = {"condition_id": cond, "limit": 1000, "taker_only": "true"}
        if cur:
            q["cursor"] = cur
        d = get(f"{DATA}/v2/trades?" + urllib.parse.urlencode(q))
        rows = d.get("data") or []
        out += [{k: t[k] for k in ("side", "outcome_index", "price", "size", "timestamp", "proxy_wallet",
                                   "transaction_hash")} for t in rows if since <= t["timestamp"] < until]
        cur = (d.get("pagination") or {}).get("next_cursor")
        if not cur or not rows or min(t["timestamp"] for t in rows) < since:
            return out, True
    return out, False


def main():
    scan, outd = sys.argv[1], sys.argv[2]
    arg = lambda k, d: type(d)(sys.argv[sys.argv.index(k) + 1]) if k in sys.argv else d
    per, min_rate, max_pages = arg("--per-cat", 40), arg("--min-rate", 10.0), arg("--max-pages", 30)
    os.makedirs(outd, exist_ok=True)
    snaps = sorted(glob.glob(os.path.join(scan, "snap_*.json.gz")))
    first, last = json.load(gzip.open(snaps[0])), json.load(gzip.open(snaps[-1]))
    since, until = int(first["ts"]), int(last["ts"]) + 600
    meta = json.load(gzip.open(sorted(glob.glob(os.path.join(scan, "meta_*.json.gz")))[-1]))
    pool = {}
    for cond, (rate, v, mn) in first["rw"].items():
        bk, m = first["books"].get(cond), meta.get(cond)
        if rate < min_rate or not bk or not m or not bk[1] or not bk[2]:
            continue
        mid = (max(p for p, _ in bk[1]) + min(p for p, _ in bk[2])) / 2
        if not 0.10 <= mid <= 0.90:
            continue
        cat = category(f"{m.get('question')} {m.get('event_title')}")
        if cat != "weather":
            pool.setdefault(cat, []).append(cond)
    if "--conds" in sys.argv:
        pool = {c: [x for x in v if x in meta] for c, v in json.load(open(arg("--conds", ""))).items()
                if c != "weather"}
    else:
        rnd = random.Random(13)
        for conds in pool.values():
            rnd.shuffle(conds)
    print({k: len(v) for k, v in sorted(pool.items())}, flush=True)
    n = 0
    for cat, conds in sorted(pool.items()):
        for cond in conds[:per]:
            path = os.path.join(outd, f"{cond}.json")
            if os.path.exists(path):
                continue
            m = meta[cond]
            try:
                tr, full = trades_between(cond, since, until, max_pages)
                time.sleep(0.15)
                ph = get(f"{CLOB}/prices-history?" + urllib.parse.urlencode(
                    {"market": m["token"], "startTs": since - 3600, "endTs": until + 7200, "fidelity": 1})
                         ).get("history", [])
                time.sleep(0.15)
                info = dict(m, conditionId=cond, category=cat, rate=(first["rw"].get(cond) or [0])[0],
                            tape_complete=full)
                with open(path + ".tmp", "w") as f:
                    json.dump({"meta": info, "trades": tr, "prices": ph}, f)
                os.replace(path + ".tmp", path)
                n += 1
                if n % 25 == 0:
                    print(f"{n} markets", flush=True)
            except Exception as ex:
                print(f"{cond[:12]} failed: {ex!r:.120}", flush=True)
    print(f"done: {n} new markets", flush=True)


if __name__ == "__main__":
    main()
