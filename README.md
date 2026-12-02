# solana-fairvalue

**Live:** https://fairvalue.ftkai.io · JSON: https://fairvalue.ftkai.io/v1/solana/fair-value?asset=BTC

A read-only fair-value checker for **Jupiter Prediction** BTC/ETH price-target markets on Solana. Each market is
priced against the **Deribit** options market, and a hedge panel shows what it would cost to delta-hedge on **Phoenix**
perps or on a Solana DEX spot pool.

- **Read-only.** No wallet, no keys, no orders.
- **Model estimate.** The probability is risk-neutral, interpolated between Deribit expiries, and includes the
  volatility risk premium.
- **Not advice.**

![page](docs/screenshot-page.png)

## What it shows

**Markets covered.** BTC and ETH terminal markets on Jupiter: "above $K on <date>" and "price on <date>" ranges.
- Both settle on the Binance 1-minute close at 12:00 ET.
- **Touch markets are excluded in v1.** "What price will X hit" markets need the high/low since their window opened,
  which v1 does not track.

**Model probability and band:**
- Each Deribit expiry's smile is read at the same *standardised* moneyness, d = ln(K/F) / (ATM vol · √T).
  Total variance is then interpolated in time between the two expiries around the market's close.
- Expiries with less than 2 h left are dropped.
- The band is p from each bracketing expiry alone.
- **Short-horizon rows.** A close before the nearest usable expiry is marked "short horizon". That expiry's smile is
  scaled to the horizon, and the band also scales implied variance by ×⅔ and ×1.5, because intraday variance is not
  uniform.

**Jupiter fee and edges:**
- Fee = 0.07·p·(1−p) per contract, rounded up to the cent per order, shown on its own line.
- Gaps are never taken at mid.
  - *Top of book* uses the best ask for the size resting there.
  - *At size* walks down the book while the price stays outside the band after fees.

**Call labels:**
- **edge**: the price is outside the model band after fees.
- **gap**: inside the band. The gap is shown with no edge wording.
- **fatter tails**: the market prices a low-probability outcome above the options, and the gap does not survive the
  cheapest hedge. Short-dated option smiles may understate jump risk, and prediction markets carry a longshot premium,
  so this is a known pattern, not free money.

**Hedge panel:**
- **Delta.** Digital delta by finite difference.
- **Perp route (Phoenix).** One market order walked on the Phoenix book, closed at expiry.
  - Cost = 2 × (slippage vs mid + 3.5 bps taker) + funding to expiry.
  - If that order is larger than the Phoenix depth within 5 bps of mid, the row also shows the net edge at a capped
    size whose hedge fits.
- **Spot route (Solana DEX).** A read-only **Jupiter swap quote** (`api.jup.ag/swap/v1/quote`, keyless) for the hedge
  size, cbBTC (BTC) or WETH (ETH) against USDC.
  - Cost = 2 × the quoted price impact (open now, close at expiry), shown with the quote's read time.
  - One quote serves every row in the same asset, direction and power-of-two size bucket; the bucket's upper size is
    quoted, which is conservative.
  - Only rows with a called edge are quoted (at most 12 per refresh), on the same rate-limited Jupiter client as the
    books.
  - Without a quote the row shows the basis only, never a reserve-based estimate.
  - A sell hedge on spot assumes you already hold the token.
- **Basis.** Phoenix mark vs Solana spot, in bps.
- **Funding comparison.** Phoenix vs Drift funding to expiry. Phoenix uses its own perp-api rate. CoinGecko's
  derivatives `funding_rate` is in **% per hour** (rounded to 0.001): each refresh checks it against Phoenix's own
  hourly rate, and another venue's CoinGecko figure is used only when that check passes. Drift is currently not listed
  on keyless CoinGecko (HTTP 404) and shows as unavailable.
- **Route choice.** The cheaper route is chosen per row.

**Freshness:**
- Every row carries the read time of each source. If the Jupiter, Deribit or Phoenix read is older than 20 minutes, the
  row is greyed out and its edge withheld.
- A CoinGecko read older than 20 minutes withdraws only the spot route.

**Sanity line.** The top of the page shows |model − Jupiter mid| over near-money markets (mid 0.05–0.95, spread ≤ 5¢):
median, 90th percentile and count, computed live from the current snapshot.

## Architecture: the writer and the server are separate

```
 writer (any non-US / non-KR host)                         server (anywhere)
 Jupiter + Deribit + Binance + Phoenix + CoinGecko ──► fair_value.json ──► /v1/solana/fair-value + static page
           (every 10 min, one atomic write)          (rsync push, or pull)  (never calls an upstream API)
```

**Rate limits and geoblocking:**
- **Jupiter.** The Prediction API blocks US and South Korea IPs and allows 0.5 req/s without a key. The writer spaces
  Jupiter calls at least 2.5 s apart and honours `Retry-After` on 429.
- **Refresh cost.** About 6 minutes: 5 event pages plus up to 160 order books, nearest-to-0.5 first.
- **Crawl order.** Near-the-money, soon-to-close markets are read first, and the 20 highest-priority books are re-read
  at the end of the crawl while time is left.
- **Time alignment.** Deribit, Phoenix and CoinGecko are read after the books. Each row is then priced against the
  Binance settlement spot (1 s klines) at the second its Jupiter book was read: the forward is shifted by that spot vs
  the spot at the Deribit read. Each row records `spot_used` and `underlying_shift_bps` and shows its Jupiter read age.
  The snapshot records how far the underlying moved during the refresh, and the page warns above 25 bps.

### Run each role

Python 3.11+, standard library only.

```sh
# Writer: loop every 600 s, atomic replace of one JSON file
python -m sfv.writer --out data/fair_value.json

# Writer: one refresh, then push the file to the server host
# (rsync over your existing ssh config; no credentials in this repo)
python -m sfv.writer --out data/fair_value.json --once --push user@host:/srv/sfv/fair_value.json

# Optional: use the CoinGecko Demo API (else GeckoTerminal's keyless API is used).
# The key is read only from this env var and never written anywhere.
COINGECKO_API_KEY=... python -m sfv.writer --out data/fair_value.json

# Server: serves the snapshot and static/; 503 if the snapshot is older than 20 min
python -m sfv.server --snapshot data/fair_value.json --static static --host 127.0.0.1 --port 8080

curl 'http://127.0.0.1:8080/v1/solana/fair-value?asset=ETH&min_edge=0.01'
```

Endpoint `GET /v1/solana/fair-value`:
- `asset`: `BTC` or `ETH`.
- `min_edge`: probability units, so 0.01 = 1¢ per contract. It filters on the after-fee edge at top of book measured
  against the model band (`best.edge_top_band`).
- 422 for a bad parameter; 503 with `Retry-After` when the snapshot is missing or stale.
- Rows are ranked: edge, then fatter tails, then inside the band. Within each group the largest band edge comes first.
  On an equal gap, a short-horizon row sorts below a bracketed one.

Other tools:
- `python -m sfv.coingecko discover` lists the Solana pools for cbBTC and WETH.
- `python tools/sanity_table.py <raw dir> <snapshot>` compares the old and new smile mapping on a saved run.
- `python tools/replay_alignment.py <raw dir> <snapshot>` replays a saved run with and without time alignment.

### Tests

```sh
python -m pip install pytest && python -m pytest -q
```

The fixtures in `tests/fixtures/` were captured from the live APIs on 2026-12-02 with
`python -m sfv.writer --once --save-raw` and then trimmed. CoinGecko is tested on both paths: with a fake key, and
without a key (GeckoTerminal).

## Data sources

- **Jupiter Prediction API** (`api.jup.ag/prediction/v1`, keyless): events, markets, order books.
- **Deribit public API**: option book summary (mark IV, per-expiry forward) and index price.
- **Binance public ticker**: converts Binance USDT settlement to the Deribit index.
- **Phoenix perps REST** (`perp-api.phoenix.trade`): order book, mark price, funding.
- **Jupiter swap quote** (`api.jup.ag/swap/v1/quote`, keyless, read-only): spot hedge cost.
- **Binance 1 s klines**: settlement spot at each Jupiter read time.
- **CoinGecko API.** The onchain API gives Solana DEX pool prices and reserves (Orca and Meteora cbBTC/WETH–USDC pools)
  for the spot hedge and the basis. The derivatives API gives Phoenix and Drift perp funding. Without
  `COINGECKO_API_KEY`, the same pool data comes from GeckoTerminal's keyless API. The page shows which path served the
  data.

This project is not affiliated with any of these providers.

## What was built during the hackathon

Everything in this directory was written during the hackathon, except two pieces of model code copied from the
author's earlier Polymarket-vs-Deribit research code.

**`sfv/deribit.py`** (copied):
- Kept: `Surface`, `black_call`, `p_above`, `p_touch`, `deribit_surface` and `model_prob`.
- Removed: the Polymarket discovery and the file-writing `measure()`.
- Changed during the hackathon:
  - comments translated to English;
  - `parse_market` generalised from BTC to BTC and ETH;
  - **the smile is now mapped by standardised moneyness instead of by strike** (the old mapping is kept as
    `iv_fixed_strike` for comparison);
  - expiries with less than 2 h left are dropped;
  - added `atm_iv`, `bracket`, `bracket_idx`, `single`, `scaled` and `short_horizon`.

**`sfv/snapshot.py`** (copied from the earlier `btc_edge` writer/reader): `atomic_write`, `file_age`, and the
20-minute stale rule.

New during the hackathon:
- `sfv/jupiter.py`, `sfv/phoenix.py`, `sfv/coingecko.py`
- `sfv/fairvalue.py`: Jupiter fee, book walk, model band, labels, perp and spot hedges, hedge cap, time alignment
- `sfv/writer.py`, `sfv/server.py`, `sfv/http.py`
- `static/`, `tools/`, the tests, `docs/` and this README

## Next

- **Calibration table.** Use settled markets from the same daily BTC/ETH above/range series over the past 7–14 days.
  By price bucket, show how often YES settled next to what the options model said at a fixed time before close. This
  needs historical Deribit option prices (e.g. history.deribit.com public trades).
- **Touch markets.** Price them using the window-to-date high/low.

## Licence

MIT, see [LICENSE](LICENSE).
