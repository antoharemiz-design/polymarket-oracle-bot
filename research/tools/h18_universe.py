"""H18 step 1: every market whose startDate (≈ creation, when the book opens) is in [FROM, TO), from gamma, saved
as JSONL (one market per line). Hourly windows on start_date_min / start_date_max (gamma caps offset at ~2000).

usage: h18_universe.py FROM_ISO TO_ISO OUT.jsonl
Public API, no keys.
"""
import datetime as dt
import json
import sys
import time
import urllib.parse
import urllib.request

H = {"User-Agent": "research-client/1.0"}
KEEP = ("id", "question", "slug", "createdAt", "startDate", "acceptingOrdersTimestamp", "endDate", "negRisk",
        "negRiskOther", "enableOrderBook", "volumeNum", "volume24hr", "liquidityNum", "feesEnabled", "feeType",
        "takerBaseFee", "conditionId", "clobTokenIds", "outcomes", "outcomePrices", "closed", "lastTradePrice",
        "rewardsMinSize", "rewardsMaxSpread", "groupItemTitle", "orderMinSize", "orderPriceMinTickSize",
        "umaResolutionStatuses", "resolutionSource", "cyom", "rfqEnabled", "bestBid", "bestAsk")


def get(url):
    for i in range(7):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=H), timeout=40) as r:
                return json.load(r)
        except Exception as e:  # noqa: BLE001
            print("retry", i, e, flush=True)
            time.sleep(min(2 ** i, 30))
    raise RuntimeError(url)


def iso(t):
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def window(a, b, f, seen):
    n, off = 0, 0
    while True:
        q = {"order": "createdAt", "ascending": "false", "limit": 100, "offset": off,
             "start_date_min": iso(a), "start_date_max": iso(b)}
        ms = get("https://gamma-api.polymarket.com/markets?" + urllib.parse.urlencode(q))
        for m in ms:
            if m["id"] in seen:
                continue
            seen.add(m["id"])
            ev = (m.get("events") or [{}])[0]
            r = {k: m.get(k) for k in KEEP}
            r["event_slug"], r["event_id"], r["event_title"] = ev.get("slug"), ev.get("id"), ev.get("title")
            r["series"] = ev.get("seriesSlug")
            r["tags"] = [t.get("slug") for t in (ev.get("tags") or []) if isinstance(t, dict)]
            f.write(json.dumps(r) + "\n")
            n += 1
        off += len(ms)
        if len(ms) < 100:
            return n
        if off >= 2000:
            return None  # too many: caller splits


def main():
    lo = dt.datetime.fromisoformat(sys.argv[1].replace("Z", "+00:00"))
    hi = dt.datetime.fromisoformat(sys.argv[2].replace("Z", "+00:00"))
    out = sys.argv[3]
    seen, total = set(), 0
    with open(out, "w") as f:
        stack = []
        t = lo
        while t < hi:
            stack.append((t, min(hi, t + dt.timedelta(hours=1))))
            t += dt.timedelta(hours=1)
        stack.reverse()
        while stack:
            a, b = stack.pop()
            n = window(a, b, f, seen)
            if n is None:
                mid = a + (b - a) / 2
                stack += [(mid, b), (a, mid)]
                continue
            total += n
            print(iso(a), n, total, flush=True)
    print("markets", total)


if __name__ == "__main__":
    main()
