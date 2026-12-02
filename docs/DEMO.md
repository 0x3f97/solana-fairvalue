# Demo scripts

Before recording:
1. Set `COINGECKO_API_KEY` in the writer's environment.
2. Run one fresh refresh: `python -m sfv.writer --once --out data/fair_value.json`.
3. Start the server: `python -m sfv.server --snapshot data/fair_value.json --port 8080`.
4. On the page, check that the "Solana spot & funding source" chip reads `coingecko-demo (api.coingecko.com, key)`
   (green). It must not read `geckoterminal-keyless`.

Numbers in quotes are placeholders. Read the real ones off the page on the day.

## 60-second version (main track)

| Time | Shot | Words |
|---|---|---|
| 0–8 s | Page top: title and the read-only banner. | "Solana traders buy BTC and ETH price-target contracts on Jupiter. Are those prices fair? This page checks every live one against the options market." |
| 8–20 s | Summary line, then the first **edge** row: model p and band, Jupiter bid/ask, the fee column. | "For each market we compute the probability implied by Deribit options, with a band from the expiries on either side. Jupiter's fee is its own line. We call an edge only when the price is outside the band after fees, at the top of the book and at the size actually available." |
| 20–35 s | Click the row to open the hedge panel: perp route, then spot route, then the funding box. | "To hedge it: the delta in BTC, and the cost on Phoenix perps, including spread, the 3.5 basis-point taker fee and funding to expiry. Next to that is the Solana spot route, costed by a live Jupiter swap quote, with CoinGecko's pool price and the Phoenix-versus-spot basis. The cheaper route wins. What's left is the net edge after the hedge." |
| 35–45 s | Scroll to a **fatter tails** row and a **gap** row. | "Not every gap is an edge. Here the market prices a tail above the options. That's a known longshot pattern, so we label it, not sell it." |
| 45–55 s | Terminal: `curl '/v1/solana/fair-value?asset=ETH&min_edge=0.01'` | "The same rows come back as JSON for bots. It's read-only: no wallet, no keys, no orders." |
| 55–60 s | Back to the page: the read-age column and the CoinGecko source chip. | "Refreshed every ten minutes from Jupiter, Deribit, Phoenix and CoinGecko. Stale rows grey out. It's open source." |

## Three-minute version (Long Tail, co-hosted by CoinGecko)

| Time | Shot | Words |
|---|---|---|
| 0:00–0:15 | Page top. | "Jupiter Prediction lets anyone on Solana buy BTC and ETH price targets, like Bitcoin above 62k on Friday. The question a trader can't easily answer is whether that price is fair. This tool answers it, read-only, for every live market." |
| 0:15–0:40 | Summary line: market count, edges, sanity numbers, touch exclusion. | "This snapshot has 'N' markets. We compare each one to the probability the Deribit options market implies. Up here is an honesty check: across near-money markets, the median gap between model and market is 'X' cents. Touch markets are left out in v1, because they need the price history since their window opened." |
| 0:40–1:10 | Hover the model band on a bracketed row, then on a short-horizon row. | "The model reads each option expiry's smile at the same standardised distance from the money, then interpolates in time to Jupiter's noon close. The band is what each neighbouring expiry says on its own. Same-day markets close before the next option expiry, so they get a mark and a wider band." |
| 1:10–1:35 | Top edge row: ask × size, the fee line, gap vs point and vs band, at-size. | "Jupiter charges 7 percent of p times 1 minus p, rounded up to the cent. We show it as its own line. The gap is measured at the ask, never at mid: first for the size at the best price, then walking down the book while it stays outside the band. That's the size you could actually do." |
| 1:35–2:10 | Open the hedge panel: perp route, the capped-size note if present, spot route, basis, and the Phoenix vs Drift funding box. | "A digital contract has delta, so we price the hedge. On Phoenix perps: walk their book, 3.5 bps taker each way, funding to expiry. If the hedge is bigger than Phoenix's depth near mid, we show the size that fits. For a spot hedge on Solana itself we take a read-only Jupiter swap quote for that size. CoinGecko's onchain API gives the Orca and Meteora cbBTC and WETH pool prices, so we can show the perp-versus-spot basis, and its derivatives data lines up Phoenix and Drift funding. The cheaper route is picked per row, and the result is the net edge after hedging." |
| 2:10–2:30 | Scroll to a fatter-tails row. | "Some gaps are a pattern, not free money. Prediction markets price longshots above options. Unless the gap survives the hedge, we label it 'fatter tails' instead of an edge." |
| 2:30–2:45 | Terminal: curl with `asset` and `min_edge`, then the `sources.coingecko.pools.source` field. | "Bots get the same rows as JSON. Each snapshot records its data path. Here it's the CoinGecko Demo API." |
| 2:45–3:00 | Page footer: data sources and the not-advice note. | "Refreshed every ten minutes. Rows grey out when any source is older than twenty minutes. Read-only, a model estimate, not advice. Built on Solana data from Jupiter, Phoenix and CoinGecko, priced against Deribit. Open source." |
