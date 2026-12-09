# Perps Rail quote accuracy (2026-12-09)

`tools/rail_accuracy.py` checks the Rail against live venues with its own code: its own book walk, its own Jupiter
quote at the exact size, and the same median-of-mids reference. For 3 markets × 2 sides × 4 sizes ($1k, $5k, $25k,
$250k; $5k and $25k fall between the sizes the Rail quotes, so they test its interpolation) it asks the Rail for a
route with `builder_bps=0`, then immediately reads the venues. Two rounds, 45 s apart, give 48 samples per venue.

The errors include the 1-3 s between the Rail answer and the live read, and the snapshot age (0-20 s after the fix,
up to 120 s before). They are upper bounds on the Rail's own error.

| Metric (abs, bps) | Before, live 0.2.0 | After, live 0.3.0 |
|---|---|---|
| Phoenix exec price error p50 / p90 / max | 4.7 / 16.0 / 17.6 | 3.0 / 6.0 / 6.4 |
| Phoenix cost error p50 / p90 / max | 2.9 / 5.2 / 13.7 | 1.8 / 4.6 / 6.2 |
| Jupiter exec price error p50 / p90 / max | 14.8 / 20.4 / 23.5 | 2.6 / 5.8 / 6.4 |
| Jupiter cost error p50 / p90 / max | 6.6 / 11.4 / 13.1 | 2.0 / 4.6 / 6.2 |
| Jupiter fee error | 0.0 | 0.0 |
| Hyperliquid (reference) cost error p50 / p90 / max | 3.5 / 5.8 / 21.9 | 2.3 / 4.3 / 4.6 |
| Venue choice equals the live cheapest venue | 32 / 48 | 45 / 48 |
| Worst extra cost from a wrong choice (regret) | 10.9 | 1.6 |
| Snapshot age when quoted | 0-119 s | 0-19 s |

## What was wrong

Jupiter's error was large even on a fresh snapshot (11.5 bps p50 at age < 10 s). The writer took Jupiter's price from
`GET /v1/market-stats`. That price is cached: it repeated across reads 2 s apart and sat 4-6 bps away from the entry
price in a live `POST /v1/positions/increase` quote, which is the price Jupiter fills at. Long and short quotes and
$1k and $250k quotes all used the same entry price, so one live quote gives Jupiter's price for every size.

## Fixes (commit 2982104)

- Jupiter's price is the entry price of a live $1k quote, read together with the Phoenix and Hyperliquid books, so
  all three prices describe the same moment. `market-stats` is now used only for volume.
- Prices refresh every 20 s (was 120 s). Jupiter's 24 per-size fee quotes refresh every 120 s, because its fee
  schedule moves slowly. Venue prices older than 180 s are not routed (was 600 s).
- Phoenix's taker fee comes from `GET /v1/view/markets` (`takerFeeMicro: 350`, which is 3.5 bps) instead of a
  constant. Hyperliquid uses the base-tier taker fee of 4.5 bps.

## Fees shown

- `fee_bps` per venue: Phoenix taker 3.5 bps, read live; Jupiter open fee plus price-impact fee from its own quote
  (6.0 bps on these samples); Hyperliquid base taker 4.5 bps.
- `fees.builder_*` is what the sender asks for (`builder_bps`, default 5). `fees.protocol_*` is 1 bp. Both are
  included in `all_in_*` and marked `simulated`: Rail's Phoenix builder code and Jupiter fee splitter are not live on
  mainnet yet, and no order is executed.
- `vs_hyperliquid_wallet` adds a 5 bps wallet fee to Hyperliquid's venue cost. That is what Phantom charges.
