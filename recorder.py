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
import hashlib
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
BROWSER_UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")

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


BITGET_MAX_PAGES = 25


def ann_bitget():
    # The feed answers {"data": {"list": [...], "cursor": "..."}} now, not a bare list, and its
    # items carry createdTime where older responses carried cTime. Page one is almost all
    # copy-trading posts, so the cursor is followed until a page reaches past MAX_TRACK_H, the
    # point after which an event is pruned anyway, instead of reading page one and giving up.
    base = ("https://api.bitget.com/api/v2/public/annoucements"
            "?language=en_US&annType=coin_listings")
    cutoff = time.time() - MAX_TRACK_H * 3600
    out, cursor, pages = [], None, 0
    while pages < BITGET_MAX_PAGES:
        j = get_json(base + ("&cursor=%s" % cursor if cursor else ""))
        d = j.get("data") or []
        items = d.get("list") if isinstance(d, dict) else d
        if not items:
            break
        pages += 1
        oldest = None
        for a in items:
            if not isinstance(a, dict):
                continue
            raw = a.get("cTime") or a.get("createdTime")
            if not raw:
                continue
            ts = int(raw) // 1000
            oldest = ts if oldest is None else min(oldest, ts)
            sub = (a.get("annSubType") or "").lower()
            title = a.get("annTitle", "")
            if "copy" in sub or "copy trade" in title.lower():
                continue
            out.append({"venue": "bitget", "id": "bitget:" + str(a["annId"]),
                        "title": title, "ts": ts, "url": a.get("annUrl", "")})
        if oldest is not None and oldest < cutoff:
            break
        nxt = d.get("cursor") if isinstance(d, dict) else None
        if not nxt or nxt == cursor:
            break
        cursor = nxt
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


UPBIT_LIST = re.compile(r"(market support for|new listing|\uc2e0\uaddc \uc0c1\uc7a5|\uac70\ub798\uc9c0\uc6d0|\uc0c1\uc7a5)", re.I)
UPBIT_SKIP = re.compile(r"(\uc885\ub8cc|delist|investment warning|\uc720\uc758|caution|"
                        r"suspension|trading support end)", re.I)
# A pair added on Upbit for a coin that already trades elsewhere. It is a real listing
# event on Upbit, but it is not a new coin, so it is kept as its own class and counted
# apart from new listings.
UPBIT_NEW_MARKET = re.compile(r"(\ub9c8\ucf13\s*\ub514\uc9c0\ud138\s*\uc790\uc0b0\s*\ucd94\uac00"
                              r"|digital asset addition|new market)", re.I)


def upbit_kind(title):
    """Classify an Upbit trade notice: 'new_listing', 'new_market', or None to skip.

    The skip words win over everything: a notice that ends trading support for a coin
    contains the listing words and must never be recorded as a listing.
    """
    if UPBIT_SKIP.search(title):
        return None
    if UPBIT_LIST.search(title):
        return "new_listing"
    if UPBIT_NEW_MARKET.search(title):
        return "new_market"
    return None


def _epoch_from_iso(s):
    try:
        return int(datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp())
    except Exception:  # noqa: BLE001
        return 0


def ann_upbit():
    """Upbit trade notices. NOT CALLED: api-manager.upbit.com answers 403 to GitHub's runners.

    Kept rather than deleted so the parsing and the two-class rule survive if the feed is ever
    reachable from here again; see ANNOUNCERS for why it is out of the poll.

    Upbit publishes the listing before the market opens, so the announcement time is usually
    well before the first tradable price.

    The endpoint rejects per_page=50 with HTTP 400 (error_code -1, "Bad request");
    20 per page is accepted. One page covers the 30-day horizon the recorder
    keeps, so a single page is fetched per poll and no page-2 request is made.
    """
    out = []
    url = ("https://api-manager.upbit.com/api/v1/announcements?os=web&page=1"
           "&per_page=20&category=trade&_=%d" % int(time.time() * 1000))
    j = get_json(url, headers={"User-Agent": BROWSER_UA, "Accept": "application/json"})
    for a in (j.get("data") or {}).get("notices") or []:
        title = a.get("title") or ""
        out.append({"venue": "upbit", "id": "upbit:" + str(a.get("id")),
                    "title": title, "kind": upbit_kind(title),
                    "ts": _epoch_from_iso(a.get("listed_at") or a.get("first_listed_at")),
                    "url": "https://upbit.com/service_center/notice?id=%s" % a.get("id")})
    return out


def tickers_from_upbit(title):
    if upbit_kind(title) is None:
        return []
    out = []
    for m in re.finditer(r"\(([A-Z0-9]{2,12})\)", title):
        tk = m.group(1)
        if tk in SKIP_TICKER or tk in out:
            continue
        out.append(tk)
    return out


CEXREADY = "https://cexready.com/new-listings/data.json"
# Venues whose own feed we cannot read (HTX, Kraken) or whose feed buries listings under
# copy-trading notices (Bitget, whose first page is now almost all copy-trade posts).
CEX_VENUES = {"htx": "htx", "kraken": "kraken", "bitget": "bitget"}


def ann_cexready():
    """Supplementary free feed that republishes the exchanges' own listing notices with
    their own announcement time and a link to the original (https://cexready.com).

    Only rows marked method=announcement are used. api-start-time rows carry the trading
    start and first-seen rows carry the moment a pair appeared, so neither can measure a
    window between announcement and first price.
    """
    j = get_json(CEXREADY, headers={"User-Agent": BROWSER_UA, "Accept": "application/json"})
    out = []
    for it in j.get("items") or []:
        if (it.get("method") or "") != "announcement":
            continue
        if (it.get("type") or "").lower() != "spot":
            continue
        venue = CEX_VENUES.get((it.get("exchange") or "").lower())
        if not venue:
            continue
        url = it.get("url") or ""
        tks = [t for t in (it.get("tickers") or []) if t and t not in SKIP_TICKER]
        out.append({"venue": venue,
                    "id": "cex:" + hashlib.sha1(url.encode()).hexdigest()[:16],
                    "title": it.get("title") or "", "ts": _epoch_from_iso(it.get("date")),
                    "url": url, "tickers": tks})
    for name, s in (j.get("sources") or {}).items():
        if s.get("ok") is False:
            note_gap("cexready:" + str(name), "source reported not ok or stale")
    return out


# Bybit is deliberately absent: its API answers 403 "the Amazon CloudFront distribution is
# configured to block access from your country" on GitHub's US runners, so it can never be
# read here. It is left out instead of writing a gap row every ten minutes.
# Upbit is deliberately absent from the announcement feeds. Its announcements host
# (api-manager.upbit.com) answers HTTP 403 Forbidden to GitHub's runner addresses on every poll
# and every query, while the same request from outside GitHub answers 200 - a block on the host,
# not on the query. It began on 20 Dec 2026 at 00:48Z. Upbit's instrument list (api.upbit.com)
# is not blocked, so Upbit prices are still sampled for coins other venues announce. Writing a
# 403 into gaps every ten minutes would describe a permanent fact as a stream of incidents, so
# it is recorded here and in the README once instead.
ANNOUNCERS = {"okx": ann_okx, "kucoin": ann_kucoin, "bitget": ann_bitget,
              "binance": ann_binance, "cexready": ann_cexready}

VENUE_TICKERS = {"upbit": tickers_from_upbit}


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


def pairs_upbit():
    j = get_json("https://api.upbit.com/v1/market/all")
    pref = {"USDT": 0, "KRW": 1, "BTC": 2}
    best = {}
    for r in j:
        m = r.get("market") or ""
        if "-" not in m:
            continue
        quote, base = m.split("-", 1)
        if quote not in pref:
            continue
        if base not in best or pref[quote] < best[base][0]:
            best[base] = (pref[quote], m)
    return {b: v[1] for b, v in best.items()}


def pairs_htx():
    j = get_json("https://api.huobi.pro/v1/common/symbols")
    return {r["base-currency"].upper(): r["symbol"] for r in j.get("data", [])
            if r.get("quote-currency") == "usdt" and r.get("state") == "online"}


PAIRS = {"okx": pairs_okx, "binance": pairs_binance, "kucoin": pairs_kucoin,
         "bitget": pairs_bitget, "gate": pairs_gate, "mexc": pairs_mexc,
         "coinbase": pairs_coinbase, "upbit": pairs_upbit, "htx": pairs_htx}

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


def book_upbit(sym):
    d = get_json("https://api.upbit.com/v1/orderbook?markets=%s" % sym)[0]
    units = d.get("orderbook_units") or []
    bids = [[u["bid_price"], u["bid_size"]] for u in units]
    asks = [[u["ask_price"], u["ask_size"]] for u in units]
    return bids, asks


def book_htx(sym):
    d = get_json("https://api.huobi.pro/market/depth?symbol=%s&type=step0" % sym)["tick"]
    return d["bids"], d["asks"]


BOOKS = {"okx": book_okx, "binance": book_binance, "kucoin": book_kucoin,
         "bitget": book_bitget, "gate": book_gate, "mexc": book_mexc,
         "coinbase": book_coinbase, "upbit": book_upbit, "htx": book_htx}


# ---------------------------------------------------------------------- core

# ------------------------------------------------------------------ identity
# A ticker is not an asset: the same string can name different coins on different venues, so a
# listing measured across venues has to be matched by contract address, not by ticker. Only the
# venues whose public API publishes an address are asked; a venue that publishes none is simply
# absent, and a window whose two ends cannot be matched stays unknown.

def kucoin_chains(coin):
    j = get_json("https://api.kucoin.com/api/v3/currencies/%s" % coin)
    d = (j or {}).get("data") or {}
    out = []
    for c in d.get("chains") or []:
        addr = (c.get("contractAddress") or "").strip()
        if addr:
            out.append({"chain": c.get("chainName"), "chainId": c.get("chainId"),
                        "contract": addr})
    if not out:
        addr = (d.get("contractAddress") or "").strip()
        if addr:
            out.append({"chain": None, "chainId": None, "contract": addr})
    return out


IDENTITY = {"kucoin": kucoin_chains}
IDENTITY_REFRESH_H = 6
IDENTITY_PER_POLL = 8


def refresh_identity(state, per_poll=IDENTITY_PER_POLL):
    """Record, per tracked coin and per venue, the contract address that venue publishes.

    Written into events.json as ev["identity"][venue] = {"chains": [...], "checked": iso,
    "source": venue}. Filled for a new coin once, re-checked every IDENTITY_REFRESH_H hours
    while the coin is watched, and capped per poll so one busy poll cannot flood a venue's API.
    A venue that answers without an address is stored with empty chains: that is the answer,
    not a failure, and it keeps the lookup from repeating every ten minutes.
    """
    now = utcnow()
    done = 0
    for tk, ev in sorted((state.get("events") or {}).items()):
        if ev.get("status") == "closed":
            continue
        ident = ev.setdefault("identity", {})
        for venue, fn in IDENTITY.items():
            have = ident.get(venue) or {}
            if have and now.timestamp() - _epoch_from_iso(have.get("checked")) < IDENTITY_REFRESH_H * 3600:
                continue
            if done >= per_poll:
                return done
            try:
                chains = fn(tk)
            except Exception as e:  # noqa: BLE001
                note_gap("identity:" + venue, e)
                ident[venue] = {"chains": have.get("chains") or [], "checked": iso(now),
                                "source": venue, "error": str(e)[:200]}
            else:
                ident[venue] = {"chains": chains, "checked": iso(now), "source": venue}
            done += 1
    return done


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
        extract = VENUE_TICKERS.get(venue, tickers_from)
        for a in anns:
            if a["ts"] < horizon:
                continue
            for tk in (a.get("tickers") or extract(a["title"])):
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
                                       "url": a.get("url", ""),
                                       "kind": a.get("kind") or "new_listing"})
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
                                             "ts": int(time.time()), "kind": "new_pair"}],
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


EVENT_KINDS = ("new_listing", "new_market", "new_pair")


def event_counts(events):
    """Announcements per class. Counted per announcement, not per ticker: a coin can
    have a new_listing on one venue and a new_market on another, and the two classes
    must stay apart."""
    out = {k: 0 for k in EVENT_KINDS}
    for ev in events.values():
        for a in ev.get("anns") or []:
            k = a.get("kind") or "new_listing"
            out[k] = out.get(k, 0) + 1
    return out


def public_state(state):
    out = {k: v for k, v in state.items() if k != "pairs"}
    out["counts"] = event_counts(state["events"])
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
            refresh_identity(state)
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
