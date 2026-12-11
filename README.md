# listing-recorder

Read-only recorder for new-listing announcements and the prices that follow them.

It reads the public listing-announcement feeds of OKX, KuCoin, Bitget, Binance and Bybit,
and diffs the public spot instrument lists of Gate, MEXC and Coinbase (which have no
readable announcement feed). For every coin it learns about that way, it then samples once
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

- `data/events.json` — one record per ticker: the announcements that named it, the first
  tradable timestamp per venue, and its state.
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
