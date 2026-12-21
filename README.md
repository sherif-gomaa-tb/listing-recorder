# listing-recorder

Read-only recorder for new-listing announcements and the prices that follow them.

It reads the public listing-announcement feeds of OKX, KuCoin, Bitget, Binance and Upbit,
reads HTX and Kraken listing notices through a free public compilation of the exchanges'
own announcements, and diffs the public spot instrument lists of Gate, MEXC and Coinbase
(which have no readable announcement feed).

Bybit is not read. Its API answers 403 "the Amazon CloudFront distribution is configured to
block access from your country" from GitHub's US runners, so it can never be reached from
this workflow. Reading it only wrote a failure into `data/gaps.jsonl` every ten minutes
(2,082 rows, zero coverage between 17 Dec 08:53Z and 18 Dec 17:58Z). Coverage comes back the
day Bybit stops blocking these runners or the recorder runs somewhere it does not block. For every coin it learns about that way, it then samples once
a minute, on every venue where the coin trades on spot, the best bid, the best ask, the
spread, and the resting depth within 1% of the mid.

It places no orders, holds no funds, uses no account and no API key. Everything here is
public market data and public announcements.

## Where the first tradable price comes from

Nothing is parsed out of announcement text. For each venue the recorder waits for the
symbol to appear in that venue's public instrument list and for its order book to come
back with both a bid and an ask. The first sample that succeeds is recorded as
`first_tradable[venue]` on the event. That is the first price a person could actually have
traded at on that venue, with no assumption about the listing time.

## What it writes

- `data/events.json` — one record per ticker: the announcements that named it (each with
  its class, see below), the first tradable timestamp per venue, and its state. A `counts`
  block totals the announcements in each class.
- `data/samples/YYYY-MM.jsonl` — one row per venue per sample:
  `t` time, `tk` ticker, `v` venue, `s` symbol, `b` bid, `a` ask, `m` mid,
  `sb` bid depth in USDT within 1%, `sa` ask depth in USDT within 1%, `sp` spread in bps.
- `data/gaps.jsonl` — every source that failed to answer, with the error. A venue that
  cannot be read shows up here instead of being dropped silently.

## Schedule and gaps

`.github/workflows/recorder.yml` starts a run every 6 hours; each run records for 5h50m,
so coverage is continuous apart from roughly a 10-minute window between runs. GitHub
runners are the host: if a run dies early, the next scheduled run restarts the recording,
and any announcement published during the gap is still picked up by the next announcement
poll (announcements are re-read in full each time, so they are never lost — only the
per-minute price ticks inside the gap are).

## Sampling cadence

Every minute for the first 8 hours after a coin first trades on a venue, then every 5
minutes, up to 7 days after the announcement. Events older than 60 days are dropped.

## Upbit

Upbit is not read here. Its announcements host (`api-manager.upbit.com`) answers HTTP 403
Forbidden to GitHub's runner addresses on every poll and every query, while the same request
from outside GitHub answers 200: that is a block on the host, not on the query, and it began on
20 Dec 2026 at 00:48Z. The parameter bug that preceded it (the endpoint rejects `per_page=50`
with HTTP 400) is fixed, but a correct query still gets the 403 from these runners.

Upbit's instrument list (`api.upbit.com/v1/market/all`) is **not** blocked, so Upbit prices are
still sampled for coins that other venues announce; only its announcements are unreachable.

Because the block is permanent, no upbit announcement row is written and no gap row is written
either: a fact that never changes belongs in this file, not in `data/gaps.jsonl` every ten
minutes. The `new_market` class exists for Upbit's market-addition notices and is currently fed
by nothing.

## Measurable windows

A listing is only measurable when the announcement has a known time and the first trade comes
measurably later. For each event and each venue that announced it:

```
window = first_trade_ts(venue) - ann_ts(venue)
```

`first_trade_ts` comes from the venue's own public 1-minute kline series: the open time of the
earliest candle at or after that venue's announcement (`windows.py`). It is deliberately not
`first_tradable` in `events.json`, which records when *this recorder* first saw a book: that
one moves with our own start date and once turned a 13 December HTX listing into a 6.5-day
"window" when HTX coverage was added on 19 December.

- A window longer than 5 minutes counts as measurable and goes into the sample.
- `data/windows.json` carries every measured window and the count per venue. The workflow runs
  `python windows.py` after the recorder step, so events created in a run are measured in the
  same run, and commits the refreshed file.
- Venues measured this way: **kucoin, bitget, binance, htx** — they publish the listing notice
  before the market opens.
- **Kraken is excluded on purpose.** It publishes only "available for trading" notices at the
  trading time itself, so its window is zero by construction; it stays in `events.json` for
  completeness and is kept out of the window counts.
- The instrument-list diff venues (gate, mexc, coinbase) are not measurable for the same
  reason: the symbol appears in the list at the moment it becomes tradable.

Binance's main API answers HTTP 451 from restricted locations (GitHub's US runners included),
so the kline lookup falls back to the public market-data mirror `data-api.binance.vision`,
which serves the same candles with no key.

### Three classes, counted apart

Announcements carry a class, and the classes are never added into one number. Merging them
would quietly change what "a listing" means and make one day's count incomparable with the
next.

| class | what it is | where it comes from |
| --- | --- | --- |
| `new_listing` | a coin newly listed on a venue | OKX, KuCoin, Bitget and Binance own feeds, Upbit `신규 거래지원` notices, HTX and Kraken through the compilation |
| `new_market` | a new pair on Upbit for a coin that already trades elsewhere | Upbit `마켓 디지털 자산 추가` notices |
| `new_pair` | a symbol that appears in a venue's instrument list with no announcement to read | the Gate, MEXC and Coinbase instrument-list diffs |

Each class keeps its own measurable-window count and, once a few days of samples are in, its
own spread and depth stats. `new_market` is measurable on the same rule as `new_listing`,
because Upbit posts that notice before the market opens too; it is counted on its own so the
listing series stays clean. `new_pair` is not measurable by construction: the symbol appears
in the instrument list at the moment it becomes tradable, so its window is zero.

`data/events.json` carries the class on every announcement, and a `counts` block gives the
total per class. A notice that ends trading support for a coin (`거래지원 종료`) is skipped
before any class is assigned, so a delisting can never be counted as a listing.

## HTX and Kraken announcements

HTX and Kraken have no public JSON announcement feed we can read directly, and Bitget's own
feed now puts copy-trading notices on its first page so listings fall off it, so their
notices come from the free compilation at https://cexready.com/new-listings/ (JSON at
`/new-listings/data.json`, no key, refreshed about every 30 minutes). It republishes each
exchange's own notice with the exchange's own timestamp and a link to the original page.
Only rows marked `method=announcement` and `type=Spot` are used; rows marked
`api-start-time` or `first-seen` describe the trading start or a pair appearing, not an
announcement, so they are skipped. Prices still come from the exchanges themselves
(api.huobi.pro for HTX), never from the compilation.

The compilation's timestamp is checked against the exchange's own page, because a window
measured from a scraped-at time instead of the published time would be wrong. First check,
18 Dec 2026, the first five HTX spot notices: every one matched the exchange page to under a
second.

| notice | exchange page (UTC) | compilation | difference |
| --- | --- | --- | --- |
| PHELIX open trading | 2026-12-13 09:08:16 | 09:08:16.787Z | 0.8s |
| PHELIX will list | 2026-12-13 05:56:49 | 05:56:49.550Z | 0.6s |
| PREDICT open trading | 2026-12-11 09:51:50 | 09:51:50.636Z | 0.6s |
| GNOT open trading | 2026-12-11 03:06:41 | 03:06:41.301Z | 0.3s |
| GNOT will list | 2026-12-11 02:40:05 | 02:40:05.529Z | 0.5s |

The same check was run on Bitget's four spot listing notices in the compilation: all four
matched Bitget's own article timestamp exactly (GEN 2026-12-15 09:00, STRN 2026-12-09 08:30,
MTX 2026-11-10 04:00, KOR 2026-11-04 02:00).
