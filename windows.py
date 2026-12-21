#!/usr/bin/env python3
"""Measurable listing windows for the venues that announce before trading opens.

A window is the gap between the venue's own listing announcement and the first
trade on that venue:

    window = first_trade_ts(venue) - ann_ts(venue)

`first_trade_ts` comes from the venue's own public kline series: the open time of
the earliest candle at or after the announcement. It is deliberately not the
moment this recorder first saw a book, which is what `events.json`
`first_tradable` holds: that one moves with our own start time and turned a
13 December listing into a 6.5-day "window" when HTX was added on 19 December.

Venues covered: kucoin, bitget, binance, htx. They publish the listing notice
before the market opens, so their windows can be measured. Kraken only publishes
"available for trading" notices at the trading time itself, so its window is zero
by construction and it is left out on purpose.

A window counts as measurable when it is longer than 5 minutes. Recording only:
public market data, no orders, no funds, no keys.
"""
from __future__ import annotations

import json
import os
import time
import urllib.request
from datetime import datetime, timezone

UA = "listing-recorder/1.0 (read-only public market data)"
BROWSER_UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")

VENUES = ("kucoin", "bitget", "binance", "htx")
MIN_WINDOW_S = 5 * 60
# Announcements older than this are not worth a kline lookup; the recorder stops
# tracking events after 7 days anyway.
LOOKBACK_S = 30 * 86400


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _get_json(url, timeout=20, tries=2):
    last = None
    for _ in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": BROWSER_UA,
                                                       "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(2)
    raise last


def _first_binance(sym, since):
    """Earliest 1m candle at or after the announcement.

    api.binance.com answers 451 from restricted locations (GitHub's US runners included),
    so the public market-data mirror data-api.binance.vision is the fallback: same data,
    same public endpoints, no key.
    """
    for host in ("https://api.binance.com", "https://data-api.binance.vision"):
        url = ("%s/api/v3/klines?symbol=%s&interval=1m&startTime=%d&limit=1"
               % (host, sym, int(since) * 1000))
        try:
            rows = _get_json(url)
        except Exception:  # noqa: BLE001
            continue
        if isinstance(rows, list) and rows:
            return int(rows[0][0]) // 1000
    return None


def _first_kucoin(sym, since):
    """KuCoin returns at most 1500 candles per call, so ask for a bounded span."""
    for span in (86400, 7 * 86400):
        url = ("https://api.kucoin.com/api/v1/market/candles?type=1min&symbol=%s&startAt=%d&endAt=%d"
               % (sym, int(since), int(since) + span))
        j = _get_json(url)
        rows = (j or {}).get("data") or []
        if rows:
            return min(int(r[0]) for r in rows)
    return None


def _first_bitget(sym, since):
    for span in (86400, 7 * 86400):
        url = ("https://api.bitget.com/api/v2/spot/market/candles?symbol=%s&granularity=1min"
               "&startTime=%d&endTime=%d&limit=1000" % (sym, int(since) * 1000,
                                                        (int(since) + span) * 1000))
        j = _get_json(url)
        rows = (j or {}).get("data") or []
        if rows:
            return min(int(r[0]) for r in rows) // 1000
    return None


def _first_htx(sym, since):
    """HTX history returns the newest `size` candles and caps size at 2000, so a full page
    means the series starts before the window we can see. Ask for the coarsest resolution
    that still returns a short page: then the oldest candle is the listing candle, and its
    open time is within one period of the first trade (1h at 60min)."""
    low = sym.lower()
    for period, slack in (("1min", 60), ("60min", 3600), ("1day", 86400)):
        url = ("https://api.huobi.pro/market/history/kline?symbol=%s&period=%s&size=2000"
               % (low, period))
        j = _get_json(url)
        rows = (j or {}).get("data") or []
        if not rows:
            continue
        oldest = min(int(r["id"]) for r in rows)
        if len(rows) < 2000 and oldest >= since - slack:
            return oldest
        if len(rows) < 2000:
            # full history is shorter than a page and starts before the announcement:
            # the pair traded earlier, so the window for this venue is zero
            return since
    return None


FIRST_TRADE = {"binance": _first_binance, "kucoin": _first_kucoin,
               "bitget": _first_bitget, "htx": _first_htx}


def first_trade_ts(venue, sym, since):
    """First trade on `venue` for `sym` at or after `since`, or None."""
    fn = FIRST_TRADE.get(venue)
    if not fn or not sym or not since:
        return None
    try:
        return fn(sym, since)
    except Exception:  # noqa: BLE001
        return None


def refresh(state, now=None, out_path=None, verbose=True):
    """Fill `first_trade` and `window_min` on every event, then write windows.json.

    Only the announcement venues that publish before trading opens are measured.
    Kraken is skipped on purpose.
    """
    now = now or time.time()
    pairs = state.get("pairs") or {}
    rows = []
    filled = 0
    for tk, ev in (state.get("events") or {}).items():
        ann_ts = float(ev.get("ann_ts") or 0)
        if not ann_ts or now - ann_ts > LOOKBACK_S:
            continue
        for a in ev.get("anns") or []:
            venue = a.get("venue")
            if venue not in VENUES:
                continue
            ats = float(a.get("ts") or 0)
            if not ats:
                continue
            sym = (pairs.get(venue) or {}).get(tk)
            ft_map = ev.setdefault("first_trade", {})
            key = "%s@%d" % (venue, int(ats))
            if key not in ft_map:
                ft = first_trade_ts(venue, sym, ats)
                if ft is None:
                    continue
                ft_map[key] = ft
                filled += 1
            ft = ft_map[key]
            win_min = round((ft - ats) / 60.0, 1)
            win_map = ev.setdefault("window_min", {})
            win_map[key] = win_min
            rows.append({"ticker": tk, "venue": venue, "symbol": sym,
                         "ann_ts": iso(ats), "first_trade": iso(ft),
                         "window_min": win_min,
                         "measurable": win_min > MIN_WINDOW_S / 60.0})
    counts = {}
    for v in VENUES:
        mine = [r for r in rows if r["venue"] == v]
        counts[v] = {"rows": len(mine),
                     "measurable": sum(1 for r in mine if r["measurable"]),
                     "tickers_measurable": sorted({r["ticker"] for r in mine if r["measurable"]})}
    doc = {"updated": iso(now),
           "rule": ("window = first trade on the announcing venue minus that venue's "
                    "announcement time; measurable when longer than 5 minutes; "
                    "kraken excluded (it announces at trading time)"),
           "counts": counts,
           "total_measurable": sum(1 for r in rows if r["measurable"]),
           "windows": sorted(rows, key=lambda r: (r["venue"], r["ann_ts"]))}
    if out_path:
        tmp = out_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, ensure_ascii=False, indent=1)
            fh.write("\n")
        os.replace(tmp, out_path)
    if verbose:
        print("windows: %d new first-trade lookups, %d measurable of %d rows"
              % (filled, doc["total_measurable"], len(rows)), flush=True)
    return doc

def symbols_for(venue, ticker):
    """The venue's spot symbol for a ticker, for the standalone run that has no live
    instrument map. The recorder keeps its own exact map; these are the formats the four
    measured venues use."""
    if venue == "binance":
        return ticker + "USDT"
    if venue == "kucoin":
        return ticker + "-USDT"
    if venue == "bitget":
        return ticker + "USDT"
    if venue == "htx":
        return ticker.lower() + "usdt"
    return None


def main():
    """Standalone refresh: read data/events.json, measure, write data/windows.json.

    Run from the workflow after the recorder step so events created in this run are
    measured in the same run.
    """
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--events", default="data/events.json")
    ap.add_argument("--out", default="data/windows.json")
    args = ap.parse_args()
    with open(args.events, encoding="utf-8") as fh:
        state = json.load(fh)
    state.setdefault("events", {})
    state["pairs"] = {v: {tk: symbols_for(v, tk) for tk in state["events"]} for v in VENUES}
    doc = refresh(state, out_path=args.out)
    print(json.dumps(doc["counts"], ensure_ascii=False))


if __name__ == "__main__":
    main()
