# Perps Rail: builder codes for all of Solana perps

**One endpoint for any Solana wallet, app or AI agent. It finds the cheapest Solana perps venue for each order, adds the
builder's fee to every fill, and checks the agent's spend policy before anything is routed.**

Live demo: **https://rail.ftkai.io** · API: `https://rail.ftkai.io/v1/rail/...` · Previous entry, now the
prediction-market module: [Solana Fair Value](docs/FAIRVALUE.md) (https://fairvalue.ftkai.io)

![Perps Rail](docs/rail-hero.png)

## The problem, in numbers

Data from 2026-12-09 unless noted.

| | |
|---|---|
| **$30.6M** | 30-day fees earned by the 280 Hyperliquid frontends DefiLlama tracks in its "Interface" category, **+47%** month on month ([DefiLlama](https://defillama.com/protocols/interface)) |
| **$90M+** | Paid to 1,411 builders through Hyperliquid builder codes since launch ([Totalis](https://www.totalis.trade/blogs/hyperliquid/hyperliquid-builder-codes), [CoinGecko](https://www.coingecko.com/research/publications/top-hyperliquid-builders)) |
| **$20.6M+** | Earned by **Phantom, a Solana wallet**, by sending its users' perps to Hyperliquid ([CoinGecko Research](https://www.coingecko.com/research/publications/top-hyperliquid-builders)) |
| **$15.6M, +87%** | Jupiter Perps 30-day fees. Its perps API has **no builder or integrator fee** on opening a position ([Jupiter Perps API](https://perps-api.jup.ag/v1/docs)) |
| **$5** | 30-day fees of the only Solana perps builder DefiLlama tracks (Ryntra, on Phoenix Flight) |

Solana has perps demand, but no venue-neutral builder layer. Phoenix Flight builder codes cover one venue and Jupiter
Perps has none. So the wallets with Solana users earn their perps revenue on another chain.

## What Perps Rail does

1. **One integration.** A wallet, app or agent sends an intent: market, side, size, its builder fee (0–10 bps, the same
   ceiling Hyperliquid uses) and, for agents, a policy.
2. **Policy gate first.** Size cap, leverage cap, market allowlist and an all-in cost cap are checked **before**
   routing. A failed check refuses the order; it is not a warning. A prompt-injected agent cannot raise its own limits
   through the Rail. (The Grok/Bankr wallet lost about $150k–$200k this way in May 2026.)
3. **Best execution across Solana venues.**
   - Phoenix (on-chain CLOB): the live order book is walked, and the taker fee added.
   - Jupiter Perps (JLP pool): Jupiter's own quote is used. It fills at the oracle price plus open and price-impact
     fees.
   - Every venue is priced against **one reference price per market** (the median of the venue mids, read together),
     so an oracle that sits above the books is not flattered.
   - Large orders are **split** across Phoenix and Jupiter when that is cheaper.
4. **Fee split.** The builder fee goes to the builder and 1 bp goes to the protocol. Phoenix Flight carries a builder
   code natively. For Jupiter fills, the split needs a small fee-splitter program, which is the next step.
5. **Honest comparison.** Each route is shown next to the same order on Hyperliquid through a wallet that charges
   5 bps. Hyperliquid is reference only and is never routed to. On deep BTC and ETH books Hyperliquid is often cheaper
   today, and the board shows that.

## Demo

https://rail.ftkai.io

- **Live routes.** SOL, BTC and ETH, long and short, at $1k / $10k / $100k / $1M. Shows each venue's all-in cost, the
  Rail's route, the all-in price with a 5 bps builder fee, and the Hyperliquid-wallet equivalent.
- **Route an order as an agent.** Set an order and a policy, and get back allow or refuse with reasons, the legs, and
  the fee split.
- **Builder revenue calculator.**

It is a demo on live public data. **No order, transaction or signature is ever created.** The Jupiter quote is
requested without a wallet and with `includeSerializedTx: false`, and any response that carries a transaction is
rejected (tested).

![phone](docs/rail-phone.png)

## API

```bash
# Route one order: per-venue cost, best single venue or split, builder + protocol fee, Hyperliquid comparison
curl 'https://rail.ftkai.io/v1/rail/route?market=SOL&side=long&notional=25000&builder_bps=5'

# Agent intent: policy first, then route; returns allow/deny, reasons and a simulated ticket
curl 'https://rail.ftkai.io/v1/rail/intent?market=BTC&side=short&notional=80000&leverage=5&builder_bps=5&max_notional=50000&max_leverage=10&markets=SOL,BTC&max_cost_bps=20'

# Everything at once: 3 markets x 2 sides x 4 sizes
curl 'https://rail.ftkai.io/v1/rail/board?builder_bps=5'
```

Responses return `422` for a bad parameter, and `503` with `Retry-After` when the snapshot is older than 10 minutes.

### MCP: `rail.route` for agents

`https://rail.ftkai.io/mcp` is a [Model Context Protocol](https://modelcontextprotocol.io) server (Streamable HTTP,
stateless, plain JSON responses). It exposes two read-only tools that run the same code as the HTTP API:

| Tool | What it returns |
|---|---|
| `rail.route` | `{market, side, notional, builder_bps?}` → per-venue all-in cost, best venue or Phoenix + Jupiter split, builder + protocol fee, Hyperliquid-wallet comparison |
| `rail.intent` | the same plus a spend policy `{markets?, max_notional?, leverage?, max_leverage?, max_cost_bps?}` → allow/deny with reasons and a **simulated** ticket |

Nothing is built, signed or sent; every result carries `"mode": "simulated"`.

```bash
# Claude Code
claude mcp add --transport http perps-rail https://rail.ftkai.io/mcp

# Raw JSON-RPC
curl -s https://rail.ftkai.io/mcp -H 'Content-Type: application/json' -d '{"jsonrpc":"2.0","id":1,"method":"tools/call",
  "params":{"name":"rail.route","arguments":{"market":"SOL","side":"long","notional":25000,"builder_bps":5}}}'
```

Other MCP clients (Cursor, Claude Desktop through `mcp-remote`, any Streamable-HTTP client) take the same URL.

## On-chain pieces

### Fee splitter for the Jupiter leg (`programs/rail-fee-splitter`)

Jupiter Perps has no integrator fee on opens, so a Rail-routed Jupiter leg pays the builder through a small native
Solana program in the same transaction: `PayFees{notional, builder_bps, route_id}` moves
`notional × builder_bps / 10⁴` from the trader's USDC account to the builder's, and `notional × protocol_bps / 10⁴` to
the Rail treasury fixed in a config PDA, then logs `rail-fee route=… builder=… protocol=…`. The program never holds
funds; the trader signs both SPL transfers. Ceilings of 10 bps (builder) and 10 bps (protocol) are compiled in; the
treasury, mint and bps live in the config PDA and only its admin can change the bps.

```bash
cd programs/rail-fee-splitter
cargo build-sbf --arch v0 && cargo test     # 12 tests: 2 unit, 10 running the compiled .so in LiteSVM with SPL Token
```

The tests cover the split ($25,000 at 5 + 1 bps → $12.50 builder, $2.50 treasury, one transaction), 0-bps builders,
and refusals: builder bps above the cap, a spoofed treasury, a wrong-mint account, an unsigned or foreign trader, a
config the program does not own, a non-admin parameter change, and a second init. Devnet deployment status is in
[docs/RAIL_ONCHAIN.md](docs/RAIL_ONCHAIN.md).

### Phoenix Flight builder code (`flight_sim/`)

Phoenix's builder-code layer, Flight, is mainnet-only (no devnet deployment). `flight_sim/` runs the live mainnet Phoenix
Eternal, Ember, Hawkeye and Flight programs (dumped with `solana program dump`, hashes in the report) inside LiteSVM
through Phoenix's own Rise SDK test harness. The suite registers the Rail as a Flight builder at 5 bps, sends the same
10 SOL market buy once directly and once wrapped by Flight, and checks that the wrapped order is a Flight instruction,
that the builder's trader account gains 5.005 bps of the filled notional, that the routed trader pays exactly that
much more, that a 2 bps per-order override works, and that a 101 bps override is rejected on chain.

```bash
cd flight_sim && npm ci && npm run fetch-programs && npm test   # writes out/flight-e2e.json
```

## Architecture

```
 wallet / app / agent ──intent──▶ rail.server ── policy gate ──▶ router ──▶ plan + fees (+ simulated ticket)
                                       ▲                                      (no network at request time)
                                       │ snapshot (atomic file, every 2 min)
                                  rail.writer ──▶ Phoenix book + stats · Hyperliquid l2Book (+aggregated) · Jupiter
                                                  market-stats, pool-info, 24 position quotes (keyless, no wallet)
```

- Python standard library only. One writer process and one server process (systemd on a small VPS).
- `rail/venues.py` holds the venue adapters and cost math, `rail/router.py` holds routing, splits, fees and the policy
  gate (pure functions), `rail/writer.py` and `rail/server.py` are the processes, and `rail_static/` is the page.
- `rail/mcp.py` is the MCP endpoint (`POST /mcp`) over the same handler.
- Tests: `uv run --with pytest python -m pytest -q tests` (100 tests: 31 for the Rail and its MCP endpoint, 69 for the
  fair-value module), plus the program and Flight suites above.

Run it locally:

```bash
python3 -m rail.writer --out data/rail.json --once
python3 -m rail.server --snapshot data/rail.json --port 8084   # http://127.0.0.1:8084
```

## Business model

- **Protocol fee:** 1 bp on routed notional.
- **Builders keep their own fee**, up to 10 bps.
- At $50M a month routed by one wallet with a 5 bps builder fee, the wallet earns $25k a month and the protocol $5k.
- Hyperliquid's builder layer already pays more than $30M a month. Solana perps volume is large (Jupiter Perps alone
  handles tens of millions of dollars a day), and today almost none of it is monetised by the apps that bring the
  users.

## Next 48 hours

- Deploy the fee splitter to devnet (built and tested; the devnet faucet rate-limited the deploy, see
  [docs/RAIL_ONCHAIN.md](docs/RAIL_ONCHAIN.md)) and wire `PayFees` into the Jupiter leg's unsigned transaction.
- Register the Rail's own Flight builder authority on mainnet (fresh wallet, as Phoenix recommends) once a first
  integrator commits.
- GMTrade (GMX Solana) and Drift adapters.
- A TypeScript SDK: `rail.route(intent)` returns an unsigned transaction for the user's wallet to sign. The Rail never
  holds keys.
- Event contracts: route Jupiter Prediction orders through the same gate. The fair-value check
  ([docs/FAIRVALUE.md](docs/FAIRVALUE.md)) becomes the pricing guard for those orders.

## Built by

FTK, a small team that runs multi-venue trading engines and an agent payment guard (pre-trade policy checks for
agents) in production. Venue data is public and used read-only; this project is not affiliated with Phoenix, Jupiter or
Hyperliquid. Not an offer or advice.

MIT, see [LICENSE](LICENSE).
