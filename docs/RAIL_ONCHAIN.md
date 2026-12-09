# Perps Rail on-chain status (2026-12-09)

## Fee splitter (`programs/rail-fee-splitter`)

| | |
|---|---|
| Build | `cargo build-sbf --arch v0` (Agave 4.4.2 toolchain, platform-tools v1.57). sBPF v0 loads on every cluster. |
| Tests | `cargo test`: 12 pass (2 unit, 10 run the compiled `.so` in LiteSVM 0.7 with the real SPL Token program) |
| Devnet | **Not deployed yet.** The RPC faucet is closed on devnet (`requestAirdrop` → `410 The RPC faucet is closed on this cluster. Request test SOL at https://faucet.solana.com`); the CLI airdrop is rate-limited too. The web faucet needs a GitHub sign-in. |
| Mainnet | Not planned until an integrator commits and the program is audited. |

Deploy once a throwaway devnet deployer holds about 1 devnet SOL. The deployer is a fresh devnet-only key with no
value; it never touches a company signer:

```bash
solana-keygen new -o /tmp/rail-devnet-deployer.json --no-bip39-passphrase   # devnet only, never funded on mainnet
# fund it at https://faucet.solana.com (devnet, 1 SOL)
cargo build-sbf --arch v0
solana program deploy -u devnet -k /tmp/rail-devnet-deployer.json target/deploy/rail_fee_splitter.so
```

Then `Init{protocol_bps: 1, max_builder_bps: 10}` with the devnet USDC mint and a treasury token account, and one
`PayFees` call to put a `rail-fee` log on devnet.

## Phoenix Flight builder code (`flight_sim/`)

Flight (`F1ightu9cujFYo34k9CabifLrJT8qzfDVM2Q7BqhJn2W`) has no devnet deployment, so the end-to-end check runs the live
mainnet binaries in LiteSVM through Phoenix's Rise SDK harness (`@ellipsis-labs/rise` 0.14.1). Result
(`flight_sim/out/flight-e2e.json`, 2026-12-09 10:29 UTC):

- The wrapped order's program is Flight (`F1ight…n2W`).
- Builder registered at 5 bps. A 10 SOL market buy ($1,500 at the fixture mark) credited **0.750822 USDC = 5.005 bps**
  to the builder trader account. The routed trader paid exactly 0.750822 USDC more than the identical direct order.
- A 2 bps per-order override credited 0.149848 USDC on a 5 SOL sell. A 101 bps override was rejected on chain.
- Program hashes (sha256): eternal `de072ffb…4698`, ember `cbf33bb0…ded0`, hawkeye `20ce7b35…dd84`, flight `4346e812…7b08`.

Live mainnet registration is a builder-authority wallet plus one transaction on flight.phoenix.trade. Phoenix
recommends a fresh, empty wallet for it. It is not done: it needs a new key and a signer-policy decision, which
this iteration did not make.
