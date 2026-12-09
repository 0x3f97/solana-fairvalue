---
name: perps-rail
description: Price a perpetual-futures order on Solana (Phoenix order book, Jupiter Perps, or a split) and get the all-in cost in USD and basis points, optionally gated by a spend policy. Use when a user or agent asks where a SOL, BTC or ETH perp long/short is cheapest on Solana, what it costs all-in, how it compares with Hyperliquid, or whether an order fits a risk/spend policy. Read-only simulation; it never signs or sends anything.
---

# Perps Rail

Perps Rail is a read-only routing service for Solana perpetual futures. For one order it compares the Phoenix order
book and the Jupiter Perps pool (and a split of the two), adds a builder fee for the sender plus a 1 bp protocol fee,
and shows the same order through a Hyperliquid wallet for comparison. No wallet, key or account is needed.

- MCP server (Streamable HTTP, stateless): `https://rail.ftkai.io/mcp`, tools `rail_route` and `rail_intent`
- Plain HTTP GET: `https://rail.ftkai.io/v1/rail/route` and `/v1/rail/intent` (same arguments as query parameters)
- Health: `https://rail.ftkai.io/healthz`. Human quickstart: https://rail.ftkai.io/quickstart

## When to use which tool

| Question | Tool |
|---|---|
| "Where is a $25k SOL long cheapest on Solana, and what does it cost?" | `rail_route` |
| "Open at most $50k, only SOL/ETH, max 10x, max 15 bps all-in: is this order allowed?" | `rail_intent` |

## Arguments

| Name | Type | Meaning |
|---|---|---|
| `market` | `"SOL"` \| `"BTC"` \| `"ETH"` | Perp market. Required. |
| `side` | `"long"` \| `"short"` | Required. `buy`/`sell` are accepted. |
| `notional` | number | Position size in **USD** (not collateral, not coins), 10 to 1,000,000. Required. |
| `builder_bps` | number | Fee for whoever sends the order, basis points of notional, 0 to 10, default **5**. Pass `0` for the raw venue cost. |
| `leverage` | number | x, default 1. Does not change entry cost; checked by `rail_intent`. |
| `markets`, `max_notional`, `max_leverage`, `max_cost_bps` | policy | `rail_intent` only. Omitted fields are not checked. |

## Reading the result

Every result is JSON with a one-line `summary` first. Quote that, or these fields:

- `all_in_usd`, `all_in_bps`: venue cost + builder fee + protocol fee. **This is the number to tell the user.**
- `plan`: `type: "single"` with `venue`, or `type: "split"` with `legs` (USD per venue). `plan.cost_*` is the venue
  cost only. `plan.why_not_split` says why a single venue won.
- `venues[]`: per venue `exec_price` (USD), `impact_bps` (fill price vs the reference price, including the venue's own
  price basis), `fee_bps` (taker or open fee), `cost_bps = impact_bps + fee_bps`, `routable` (Hyperliquid is shown for
  comparison only and is never routed to).
- `ref`: reference price in USD, the median mid of Phoenix, Hyperliquid and Jupiter.
- `vs_hyperliquid_wallet`: the same order through a typical Hyperliquid wallet (venue cost + 5 bps wallet fee).
  `delta_usd > 0` means the Rail is cheaper.
- `quote_id`, `snapshot_generated_at`, `snapshot_age_seconds`: the same arguments within one snapshot return the same
  result and `quote_id`, so retries are safe.

Units: `*_usd` are US dollars; `*_bps` are basis points of notional (1 bp = 0.01%). Positive cost means paying more
than the reference price; negative means filling better than it.

`rail_intent` adds `decision` (`allow`/`deny`), `reasons`, and on allow a simulated `ticket` with the legs and fees.

## Accuracy and limits

- Venue prices are refreshed every 20 seconds; Jupiter's per-size fee quotes every 2 minutes. Data older than 3 minutes
  is not routed. Measured against live executable prices on 48 market/side/size samples (2026-12-09), the venue cost
  was within 2 bps (median) and 4.6 bps (p90) of the live executable cost. The chosen venue was the live cheapest in
  45 of 48 cases, and the worst extra cost was 1.6 bps. Treat quotes as ±5 bps estimates. Details:
  https://github.com/0x3f97/solana-fairvalue/blob/main/docs/RAIL_ACCURACY.md
- Phoenix taker fee is read from Phoenix's market list (3.5 bps on 2026-12-09); Jupiter's fee is Jupiter's own quote.
- The builder fee and protocol fee are **simulated**: Rail's Phoenix builder code and Jupiter fee splitter are not live
  on mainnet yet. Nothing is built, signed or sent.
- 120 requests per minute per client (burst 60). On HTTP 429 or a tool error that says "retry in N s", wait N seconds.

## Examples

MCP `tools/call`:

```json
{"jsonrpc": "2.0", "id": 1, "method": "tools/call",
 "params": {"name": "rail_route", "arguments": {"market": "SOL", "side": "long", "notional": 25000}}}
```

HTTP:

```bash
curl 'https://rail.ftkai.io/v1/rail/route?market=SOL&side=long&notional=25000&builder_bps=5'
curl 'https://rail.ftkai.io/v1/rail/intent?market=SOL&side=long&notional=25000&leverage=5&markets=SOL,ETH&max_notional=50000&max_leverage=10&max_cost_bps=15'
```

Errors are tool results with `isError: true` and a message that says what to send, for example
`notional is required: position size in USD, between 10 and 1,000,000 ... Example: {"market": "SOL", ...}`.
