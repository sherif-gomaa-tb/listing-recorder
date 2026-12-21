#!/usr/bin/env python3
"""Offline tests for the measurable-window module. No network: every venue response is
a fixture handed to windows._get_json."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import windows  # noqa: E402


def _state(ticker="GEN", ann_ts=1797000000, venue="kucoin"):
    return {"events": {ticker: {"ticker": ticker, "ann_ts": ann_ts,
                                "anns": [{"venue": venue, "id": "x", "ts": ann_ts}],
                                "first_tradable": {}}},
            "pairs": {venue: {ticker: "GEN-USDT"}}}


class FirstTradePerVenue(unittest.TestCase):
    def setUp(self):
        self.calls = []

    def _patch(self, fn):
        self._orig = windows._get_json
        windows._get_json = fn
        self.addCleanup(setattr, windows, "_get_json", self._orig)

    def test_kucoin_returns_oldest_candle_in_the_range(self):
        def fake(url, timeout=20, tries=2):
            self.calls.append(url)
            return {"data": [["1797003600", "1", "1", "1", "1", "1", "1"],
                             ["1797000000", "1", "1", "1", "1", "1", "1"]]}
        self._patch(fake)
        self.assertEqual(windows.first_trade_ts("kucoin", "GEN-USDT", 1797000000), 1797000000)

    def test_binance_falls_back_to_the_public_mirror(self):
        seen = []

        def fake(url, timeout=20, tries=2):
            seen.append(url)
            if "api.binance.com" in url:
                raise OSError("HTTP Error 451")
            return [[1797000300000, "1", "1", "1", "1", "1"]]
        self._patch(fake)
        self.assertEqual(windows.first_trade_ts("binance", "GENUSDT", 1797000000), 1797000300)
        self.assertTrue(any("data-api.binance.vision" in u for u in seen))

    def test_htx_short_page_after_the_announcement_is_the_first_trade(self):
        def fake(url, timeout=20, tries=2):
            return {"data": [{"id": 1797840000}]}  # fewer than 2000: that is all there is
        self._patch(fake)
        self.assertEqual(windows.first_trade_ts("htx", "genusdt", 1797000000), 1797840000)

    def test_htx_falls_back_to_60min_when_the_1min_page_is_full(self):
        def fake(url, timeout=20, tries=2):
            if "period=1min" in url:
                return {"data": [{"id": 1797000000 + i * 60} for i in range(2000)]}
            return {"data": [{"id": 1797036000}, {"id": 1797072000}]}
        self._patch(fake)
        self.assertEqual(windows.first_trade_ts("htx", "genusdt", 1796900000), 1797036000)

    def test_htx_returns_the_announcement_when_the_pair_traded_before_it(self):
        def fake(url, timeout=20, tries=2):
            return {"data": [{"id": 1796000000}, {"id": 1797840000}]}
        self._patch(fake)
        self.assertEqual(windows.first_trade_ts("htx", "genusdt", 1797000000), 1797000000)

    def test_kraken_is_not_measured(self):
        self.assertIsNone(windows.first_trade_ts("kraken", "GENUSD", 1797000000))


class Refresh(unittest.TestCase):
    def test_window_and_measurable_flag(self):
        st = _state(ann_ts=1797000000)
        windows._orig = windows._get_json
        windows._get_json = lambda url, timeout=20, tries=2: {
            "data": [["1797000000", "1", "1", "1", "1", "1", "1"]]}
        try:
            doc = windows.refresh(st, now=1797000000 + 3600, out_path=None, verbose=False)
        finally:
            windows._get_json = windows._orig
        self.assertEqual(doc["total_measurable"], 0)  # zero-length window
        ev = st["events"]["GEN"]
        self.assertEqual(list(ev["window_min"].values()), [0.0])

    def test_six_minute_window_counts_as_measurable(self):
        st = _state(ann_ts=1797000000)
        windows._orig = windows._get_json
        windows._get_json = lambda url, timeout=20, tries=2: {
            "data": [["1797000360", "1", "1", "1", "1", "1", "1"]]}
        try:
            doc = windows.refresh(st, now=1797000000 + 3600, out_path=None, verbose=False)
        finally:
            windows._get_json = windows._orig
        self.assertEqual(doc["total_measurable"], 1)
        self.assertEqual(doc["counts"]["kucoin"]["measurable"], 1)
        self.assertEqual(doc["counts"]["kraken"] if "kraken" in doc["counts"] else {"measurable": 0},
                         {"measurable": 0})

    def test_writes_the_document(self):
        st = _state(ann_ts=1797000000)
        windows._orig = windows._get_json
        windows._get_json = lambda url, timeout=20, tries=2: {
            "data": [["1797000600", "1", "1", "1", "1", "1", "1"]]}
        import json
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "windows.json")
            try:
                windows.refresh(st, now=1797000000 + 3600, out_path=path, verbose=False)
            finally:
                windows._get_json = windows._orig
            doc = json.load(open(path, encoding="utf-8"))
        self.assertEqual(doc["total_measurable"], 1)
        self.assertEqual(doc["windows"][0]["ticker"], "GEN")


if __name__ == "__main__":
    unittest.main()
