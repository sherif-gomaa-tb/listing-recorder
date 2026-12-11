#!/usr/bin/env python3
"""Read-only new-listing recorder.

Reads the public listing-announcement feeds of the major venues, diffs the
public spot instrument lists of venues with no readable feed, and then samples
best bid/ask and top-of-book depth once a minute on every venue where the coin
trades on spot.

No orders, no funds, no accounts, no API keys. Public data only.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import time
import urllib.request
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(ROOT, "data")
SAMPLES = os.path.join(DATA, "samples")
EVENTS_PATH = os.path.join(DATA, "events.json")
GAPS_PATH = os.path.join(DATA, "gaps.jsonl")
UA = "listing-recorder/1.0 (read-only public market data)"

POLL_MIN = 10
MAX_TRACK_H = 168
LIVE_SAMPLE_H = 8
ANNOUNCE_HORIZON_H = 48
SKIP_TITLE = ("copy trade", "copy-trading", "tradfi", "bstocks", "stock future",
              "tokenized securit", "collateral asset", "delist", "will remove",
              "migration", "resume listing", "futures will launch", "xstock",
              "stock perpetual", "stock pe", "pre-ipo", "index perpetual",
              "etf", "on earn", "margin", "will add", "convert pre-market",
              "stock option")
LIST_WORDS = re.compile(r"(list|listing|launch|world premiere|initial listing)", re.I)
SKIP_TICKER = {"USDT", "USDC", "USD", "ETF", "API", "VIP", "BTC", "ETH"}


def utcnow():
    return datetime.now(timezone.utc)


def iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def get(url, timeout=20, tries=2, headers=None):
    last = None
    for _ in range(tries):
        try:
            req = urllib.request.Request(
                url, headers=headers or {"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read().decode("utf-8", "replace")
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(1.0)
    raise last


def get_json(url, **kw):
    return json.loads(get(url, **kw))


def load(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return default


def dump(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, indent=1, sort_keys=True)
    os.replace(tmp, path)


def append_jsonl(path, rows):
    if not rows:
        return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a") as f:
        for r in rows:
            f.write(json.dumps(r, separators=(",", ":")) + "\n")


def note_gap(source, err):
    append_jsonl(GAPS_PATH, [{"ts": iso(utcnow()), "source": source,
                              "error": str(err)[:300]}])


# ------------------------------------------------------------- announcements

def ann_okx():
    out = []
    for page in (1, 2, 3):
        j = get_json("https://www.okx.com/api/v5/support/announcements"
                     "?annType=announcements-new-listings&page=%d" % page)
        if j.get("code") != "0" or not j.get("data"):
            break
        d = j["data"][0]
        for a in d.get("details", []):
            out.append({"venue": "okx", "id": "okx:" + str(a["url"]),
                        "title": a["title"], "ts": int(a["pTime"]) // 1000,
                        "url": a["url"]})
        if page >= int(d.get("totalPage", page)):
            break
    return out


def ann_kucoin():
    j = get_json("https://api.kucoin.com/api/v3/announcements"
                 "?annType=new-listings&lang=en_US&pageSize=50")
    return [{"venue": "kucoin", "id": "kucoin:" + str(a["annId"]),
             "title": a["annTitle"], "ts": int(a["cTime"]) // 1000,
             "url": a.get("annUrl", "")} for a in j["data"]["items"]]


def ann_bitget():
    j = get_json("https://api.bitget.com/api/v2/public/annoucements"
                 "?language=en_US&annType=coin_listings")
    out = []
    for a in j.get("data", []):
        sub = (a.get("annSubType") or "").lower()
        title = a.get("annTitle", "")
        if "copy" in sub or "copy trade" in title.lower():
            continue
        out.append({"venue": "bitget", "id": "bitget:" + str(a["annId"]),
                    "title": title, "ts": int(a["cTime"]) // 1000,
                    "url": a.get("annUrl", "")})
    return out


def ann_binance():
    j = get_json("https://www.binance.com/bapi/composite/v1/public/cms/article/list/query"
                 "?type=1&catalogId=48&pageNo=1&pageSize=20",
                 headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json",
                          "clienttype": "web", "lang": "en"})
    out = []
    for c in j["data"]["catalogs"]:
        for a in c.get("articles", []):
            out.append({"venue": "binance", "id": "binance:" + str(a["id"]),
                        "title": a["title"], "ts": int(a["releaseDate"]) // 1000,
                        "url": "https://www.binance.com/en/support/announcement"})
    return out


def ann_bybit():
    j = get_json("https://api.bybit.com/v5/announcements/index"
                 "?locale=en-US&type=new_crypto&limit=30")
    return [{"venue": "bybit", "id": "bybit:" + str(a["id"]), "title": a["title"],
             "ts": int(a["startDateTimestamp"]), "url": a.get("url", "")}
            for a in j["result"]["list"]]


ANNOUNCERS = {"okx": ann_okx, "kucoin": ann_kucoin, "bitget": ann_bitget,
              "binance": ann_binance, "bybit": ann_bybit}


def tickers_from(title):
    low = title.lower()
    for bad in SKIP_TITLE:
        if bad in low:
            return []
    if not LIST_WORDS.search(title):
        return []
    found = [m.group(1) for m in re.finditer(r"\(([A-Z0-9]{2,12})\)", title)]
    if not found:
        found = [m.group(1) for m in
                 re.finditer(r"\b([A-Z0-9]{2,12})\s*\([A-Za-z0-9][A-Za-z0-9 .\-]{0,40}\)", title)]
    found += [m.group(1) for m in re.finditer(r"\b([A-Z0-9]{2,12})USDT\b", title)]
    out = []
    for f in found:
        if f not in SKIP_TICKER and f not in out:
            out.append(f)
    return out


# --------------------------------------------------------------- instruments

def pairs_okx():
    j = get_json("https://www.okx.com/api/v5/public/instruments?instType=SPOT")
    return {r["baseCcy"]: r["instId"] for r in j["data"]
            if r["quoteCcy"] == "USDT" and r["state"] == "live"}


def pairs_binance():
    j = get_json("https://data-api.binance.vision/api/v3/exchangeInfo")
    return {s["baseAsset"]: s["symbol"] for s in j["symbols"]
            if s["quoteAsset"] == "USDT" and s["status"] == "TRADING"}


def pairs_kucoin():
    j = get_json("https://api.kucoin.com/api/v2/symbols")
    return {r["baseCurrency"]: r["symbol"] for r in j["data"]
            if r["quoteCurrency"] == "USDT" and r.get("enableTrading")}


def pairs_bitget():
    j = get_json("https://api.bitget.com/api/v2/spot/public/symbols")
    return {r["baseCoin"]: r["symbol"] for r in j.get("data", [])
            if r.get("quoteCoin") == "USDT" and r.get("status") == "online"}


def pairs_gate():
    j = get_json("https://api.gateio.ws/api/v4/spot/currency_pairs")
    return {r["base"]: r["id"] for r in j
            if r["quote"] == "USDT" and r.get("trade_status") == "tradable"}


def pairs_mexc():
    j = get_json("https://api.mexc.com/api/v3/exchangeInfo")
    return {s["baseAsset"]: s["symbol"] for s in j["symbols"]
            if s["quoteAsset"] == "USDT" and s.get("status") == "1"}


def pairs_coinbase():
    j = get_json("https://api.exchange.coinbase.com/products")
    return {r["base_currency"]: r["id"] for r in j
            if r["quote_currency"] == "USD" and r.get("status") == "online"}


def pairs_bybit():
    j = get_json("https://api.bybit.com/v5/market/instruments-info?category=spot&limit=1000")
    return {r["baseCoin"]: r["symbol"] for r in j["result"]["list"]
            if r["quoteCoin"] == "USDT" and r.get("status") == "Trading"}


PAIRS = {"okx": pairs_okx, "binance": pairs_binance, "kucoin": pairs_kucoin,
         "bitget": pairs_bitget, "gate": pairs_gate, "mexc": pairs_mexc,
         "coinbase": pairs_coinbase, "bybit": pairs_bybit}

DIFF_ONLY = {"gate", "mexc", "coinbase"}


# --------------------------------------------------------------------- books

def _depth(levels, mid, side):
    lim = mid * (0.99 if side == "bid" else 1.01)
    tot = 0.0
    for lv in levels:
        try:
            px, qty = float(lv[0]), float(lv[1])
        except Exception:  # noqa: BLE001
            continue
        if (side == "bid" and px < lim) or (side == "ask" and px > lim):
            continue
        tot += px * qty
    return round(tot, 2)


def book_okx(sym):
    d = get_json("https://www.okx.com/api/v5/market/books?instId=%s&sz=20" % sym)["data"][0]
    return d["bids"], d["asks"]


def book_binance(sym):
    d = get_json("https://data-api.binance.vision/api/v3/depth?symbol=%s&limit=20" % sym)
    return d["bids"], d["asks"]


def book_kucoin(sym):
    d = get_json("https://api.kucoin.com/api/v1/market/orderbook/level2_20?symbol=%s" % sym)["data"]
    return d["bids"], d["asks"]


def book_bitget(sym):
    d = get_json("https://api.bitget.com/api/v2/spot/market/orderbook?symbol=%s&limit=20" % sym)["data"]
    return d["bids"], d["asks"]


def book_gate(sym):
    d = get_json("https://api.gateio.ws/api/v4/spot/order_book?currency_pair=%s&limit=20" % sym)
    return d["bids"], d["asks"]


def book_mexc(sym):
    d = get_json("https://api.mexc.com/api/v3/depth?symbol=%s&limit=20" % sym)
    return d["bids"], d["asks"]


def book_coinbase(sym):
    d = get_json("https://api.exchange.coinbase.com/products/%s/book?level=1" % sym)
    return d["bids"], d["asks"]


def book_bybit(sym):
    d = get_json("https://api.bybit.com/v5/market/orderbook?category=spot&symbol=%s&limit=20" % sym)["result"]
    return d["b"], d["a"]


BOOKS = {"okx": book_okx, "binance": book_binance, "kucoin": book_kucoin,
         "bitget": book_bitget, "gate": book_gate, "mexc": book_mexc,
         "coinbase": book_coinbase, "bybit": book_bybit}


# ---------------------------------------------------------------------- core

def refresh_pairs(state, gaps_on_error=True):
    for venue, fn in PAIRS.items():
        try:
            state.setdefault("pairs", {})[venue] = fn()
        except Exception as e:  # noqa: BLE001
            if gaps_on_error:
                note_gap("pairs:" + venue, e)


def new_events_from_announcements(state):
    created = []
    now = utcnow()
    horizon = now.timestamp() - 30 * 86400
    for venue, fn in ANNOUNCERS.items():
        try:
            anns = fn()
        except Exception as e:  # noqa: BLE001
            note_gap("ann:" + venue, e)
            continue
        for a in anns:
            if a["ts"] < horizon:
                continue
            for tk in tickers_from(a["title"]):
                ev = state["events"].get(tk)
                if ev is None:
                    ev = state["events"][tk] = {
                        "ticker": tk, "first_seen": iso(now), "anns": [],
                        "ann_ts": a["ts"], "first_tradable": {}, "status": "watching"}
                    created.append((tk, venue, a["title"]))
                else:
                    ev["ann_ts"] = max(ev.get("ann_ts") or 0, a["ts"])
                if all(x["id"] != a["id"] for x in ev["anns"]):
                    ev["anns"].append({"venue": a["venue"], "id": a["id"],
                                       "title": a["title"], "ts": a["ts"],
                                       "url": a.get("url", "")})
    return created


def new_events_from_diffs(state, prev_digest):
    created = []
    now = iso(utcnow())
    for venue in DIFF_ONLY:
        cur = set(state.get("pairs", {}).get(venue, {}))
        prev = set(prev_digest.get(venue) or [])
        if not prev:
            continue
        for tk in sorted(cur - prev):
            if tk in state["events"]:
                continue
            if not re.fullmatch(r"[A-Z0-9]{2,12}", tk):
                continue
            state["events"][tk] = {"ticker": tk, "first_seen": now,
                                   "anns": [{"venue": venue, "id": "pair_new:" + tk,
                                             "title": "new spot pair on " + venue,
                                             "ts": int(time.time())}],
                                   "ann_ts": int(time.time()),
                                   "first_tradable": {venue: now},
                                   "status": "watching"}
            created.append((tk, venue, "new spot pair"))
    return created


def sample_once(state, minute_slot):
    rows = []
    now = utcnow()
    n = now.timestamp()
    for tk, ev in state["events"].items():
        age_h = (n - float(ev.get("ann_ts") or 0)) / 3600.0
        if age_h > MAX_TRACK_H:
            ev["status"] = "closed"
            continue
        for venue, fn in BOOKS.items():
            sym = state.get("pairs", {}).get(venue, {}).get(tk)
            if not sym:
                continue
            ft = ev["first_tradable"].get(venue)
            if ft is None:
                ft = ev["first_tradable"][venue] = iso(now)
            live_h = (n - datetime.strptime(ft, "%Y-%m-%dT%H:%M:%SZ")
                      .replace(tzinfo=timezone.utc).timestamp()) / 3600.0
            if live_h > LIVE_SAMPLE_H and minute_slot % 5:
                continue
            try:
                bids, asks = fn(sym)
                if not bids or not asks:
                    continue
                b, a = float(bids[0][0]), float(asks[0][0])
                if b <= 0 or a <= 0:
                    continue
                mid = (a + b) / 2.0
                rows.append({"t": iso(now), "tk": tk, "v": venue, "s": sym,
                             "b": b, "a": a, "m": round(mid, 10),
                             "sb": _depth(bids, mid, "bid"),
                             "sa": _depth(asks, mid, "ask"),
                             "sp": round((a - b) / mid * 10000, 2)})
            except Exception as e:  # noqa: BLE001
                note_gap("book:" + venue, e)
    return rows


def prune(state):
    cut = time.time() - 60 * 86400
    for tk in [k for k, v in state["events"].items()
               if float(v.get("ann_ts") or 0) < cut]:
        del state["events"][tk]


def public_state(state):
    out = {k: v for k, v in state.items() if k != "pairs"}
    return out


def _git(args, timeout=180):
    return subprocess.run(["git"] + args, cwd=ROOT, capture_output=True, timeout=timeout)


def _line_union(rel, ltext):
    """Write remote copy of a jsonl file unioned with the local rows, none lost."""
    path = os.path.join(ROOT, rel)
    rtext = open(path, encoding="utf-8").read() if os.path.exists(path) else ""
    seen, out = set(), []
    for line in rtext.splitlines() + ltext.splitlines():
        if line.strip() and line not in seen:
            seen.add(line)
            out.append(line)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(out) + ("\n" if out else ""))


def _merge_states(remote_state, local_state):
    merged = {"events": {}, "pairs_digest": (local_state.get("pairs_digest")
                                            or remote_state.get("pairs_digest") or {})}
    for src in (remote_state.get("events") or {}, local_state.get("events") or {}):
        for tk, e in src.items():
            cur = merged["events"].get(tk)
            if cur is None:
                merged["events"][tk] = dict(e)
                continue
            if e.get("first_seen") and (not cur.get("first_seen")
                                        or e["first_seen"] < cur["first_seen"]):
                cur["first_seen"] = e["first_seen"]
            if e.get("ann_ts") and (not cur.get("ann_ts") or e["ann_ts"] < cur["ann_ts"]):
                cur["ann_ts"] = e["ann_ts"]
            ids = {a.get("id") for a in cur.get("anns") or []}
            for a in e.get("anns") or []:
                if a.get("id") not in ids:
                    cur.setdefault("anns", []).append(a)
                    ids.add(a.get("id"))
            ft = cur.get("first_tradable") or {}
            cur["first_tradable"] = ft
            for v, ts in (e.get("first_tradable") or {}).items():
                if v not in ft or str(ts) < str(ft[v]):
                    ft[v] = ts
            if cur.get("status") != "watching" and e.get("status") == "watching":
                cur["status"] = "watching"
    return merged


def _resync(msg):
    """Rebuild on origin/main, re-applying local data by union so no row is lost."""
    _git(["rebase", "--abort"], timeout=60)
    _git(["merge", "--abort"], timeout=60)
    rels = ["data/gaps.jsonl"]
    if os.path.isdir(SAMPLES):
        rels += ["data/samples/" + f for f in sorted(os.listdir(SAMPLES))
                 if f.endswith(".jsonl")]
    saved = {}
    for rel in rels:
        p = os.path.join(ROOT, rel)
        saved[rel] = open(p, encoding="utf-8").read() if os.path.exists(p) else ""
    local_state = load(EVENTS_PATH, {"events": {}, "pairs": {}}) or {}
    if _git(["reset", "--hard", "origin/main"], timeout=120).returncode != 0:
        return False
    for rel in rels:
        _line_union(rel, saved[rel])
    remote_state = load(EVENTS_PATH, {"events": {}, "pairs": {}}) or {}
    dump(EVENTS_PATH, public_state(_merge_states(remote_state, local_state)))
    _git(["add", "-A"], timeout=120)
    _git(["commit", "-m", msg + " (resync)"], timeout=120)
    return True


def git_commit(msg):
    try:
        _git(["rebase", "--abort"], timeout=60)
        _git(["merge", "--abort"], timeout=60)
        subprocess.run(["git", "add", "-A"], cwd=ROOT, check=True,
                       capture_output=True, timeout=120)
        subprocess.run(["git", "commit", "-m", msg], cwd=ROOT,
                       capture_output=True, timeout=120)
        for _ in range(3):
            _git(["fetch", "origin", "main"], timeout=120)
            if _git(["rebase", "origin/main"], timeout=180).returncode != 0:
                if not _resync(msg):
                    time.sleep(3)
                    continue
            p = _git(["push", "origin", "HEAD:main"], timeout=180)
            if p.returncode == 0:
                return
            note_gap("git-push", p.stderr.decode("utf-8", "replace")[-300:])
            time.sleep(3)
        note_gap("git-push", "gave up after 3 attempts")
    except Exception as e:  # noqa: BLE001
        note_gap("git", e)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--minutes", type=int, default=345)
    ap.add_argument("--once", action="store_true")
    args = ap.parse_args()

    os.makedirs(SAMPLES, exist_ok=True)
    state = load(EVENTS_PATH, {"events": {}, "pairs": {}})
    state.setdefault("events", {})
    state.setdefault("pairs", {})
    start = time.time()
    deadline = start + args.minutes * 60
    last_poll = 0.0
    last_commit = time.time()
    minute_slot = 0
    print("recorder start %s, %d known events" % (iso(utcnow()), len(state["events"])), flush=True)

    while True:
        loop_t0 = time.time()
        if loop_t0 - last_poll > POLL_MIN * 60 or last_poll == 0.0:
            prev_digest = {v: list(x) for v, x in (state.get("pairs_digest") or {}).items()}
            refresh_pairs(state)
            made = new_events_from_announcements(state)
            made += new_events_from_diffs(state, prev_digest)
            state["pairs_digest"] = {v: sorted(state["pairs"].get(v, {})) for v in DIFF_ONLY}
            last_poll = loop_t0
            for tk, venue, title in made:
                print("NEW %s via %s: %s" % (tk, venue, title[:90]), flush=True)

        rows = sample_once(state, minute_slot)
        minute_slot += 1
        if rows:
            month = utcnow().strftime("%Y-%m")
            append_jsonl(os.path.join(SAMPLES, month + ".jsonl"), rows)
            print("%s sampled %d rows" % (iso(utcnow()), len(rows)), flush=True)

        prune(state)
        dump(EVENTS_PATH, public_state(state))
        if time.time() - last_commit > 10 * 60:
            git_commit("data %s" % iso(utcnow()))
            last_commit = time.time()
        if args.once or time.time() >= deadline:
            break
        time.sleep(max(1.0, 60 - (time.time() - loop_t0)))

    dump(EVENTS_PATH, public_state(state))
    git_commit("data %s (run end)" % iso(utcnow()))
    live = sum(1 for e in state["events"].values() if e["status"] == "watching")
    print("recorder end %s, %d events (%d watching)" % (iso(utcnow()), len(state["events"]), live))


if __name__ == "__main__":
    main()
