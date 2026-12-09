// Perps Rail x Phoenix Flight, end to end on simulated fills.
// The exchange runs the real mainnet Phoenix Eternal, Ember, Hawkeye and Flight SBF programs inside LiteSVM
// (in-process VM: no validator, no devnet, no keys, no funds). Rail registers as a Flight builder, an agent
// sends a Rail-routed market order wrapped by Flight, and the builder fee lands on the builder's trader account.
import { createHash } from "node:crypto";
import { mkdirSync, readFileSync, writeFileSync } from "node:fs";
import path from "node:path";
import { describe, expect, it, beforeAll } from "vitest";
import { Side, flight } from "@ellipsis-labs/rise";
import { SdkLocalnetContext, resolveSdkLocalnetProgramPaths, LocalnetTransactionError } from "@ellipsis-labs/rise/litesvm";

const DIR = path.resolve(import.meta.dirname, "..");
const P = (n: string) => path.join(DIR, "phoenix-programs", n);
process.env.RISE_SDK_LOCALNET_ETERNAL_SO ??= P("phoenix_eternal.so");
process.env.RISE_SDK_LOCALNET_EMBER_SO ??= P("phoenix_ember_program.so");
process.env.RISE_SDK_LOCALNET_HAWKEYE_SO ??= P("phoenix_hawkeye.so");
process.env.RISE_SDK_LOCALNET_FLIGHT_SO ??= P("phoenix_flight.so");

const USDC = 1_000_000n;
const RAIL_BUILDER_BPS = 5n;   // Rail's default builder fee
const FLIGHT_CAP_BPS = 10n;    // Rail's own ceiling (MAX_BUILDER_BPS in rail/router.py)
const SOL_SIZE = 10;           // 10 SOL at the fixture's $150 mark = $1,500 notional
const LIMIT_USD = 160;

type Snap = { collateral: bigint };
let ctx: SdkLocalnetContext;
const report: Record<string, unknown> = { generated_at: new Date().toISOString(), programs: {} };

async function collateral(actor: any): Promise<bigint> {
  return (await ctx.margin(actor)).collateralQuoteLots;
}

beforeAll(async () => {
  const paths = resolveSdkLocalnetProgramPaths();
  for (const f of ["phoenix_eternal.so", "phoenix_ember_program.so", "phoenix_hawkeye.so", "phoenix_flight.so"])
    (report.programs as any)[f] = createHash("sha256").update(readFileSync(P(f))).digest("hex");
  ctx = await SdkLocalnetContext.builder(paths).flightMaxFeeCapBps(100n).build();
  await ctx.addActor("railBuilder", 1n * USDC);
  await ctx.addActor("agentRouted", 100_000n * USDC);
  await ctx.addActor("agentDirect", 100_000n * USDC);
});

describe("Phoenix Flight builder code (Perps Rail)", () => {
  let builder: any;

  it("registers Perps Rail as a Flight builder at 5 bps", async () => {
    builder = await ctx.setupFlightBuilder("railBuilder", 100n, RAIL_BUILDER_BPS);
    expect(builder.pubkey).toBeTruthy();
    report.builder_authority_fixture = builder.pubkey;
  });

  it("routes an agent market order through Flight and credits the builder fee", async () => {
    const routed = ctx.getActor("agentRouted");
    const direct = ctx.getActor("agentDirect");
    const b0 = await collateral(builder), r0 = await collateral(routed), d0 = await collateral(direct);

    // Control: identical order straight to Phoenix (no builder).
    const plain = await ctx.marketOrder(direct, "SOL", Side.Bid, SOL_SIZE, LIMIT_USD);
    const sentDirect = await ctx.trySend([plain], direct);

    // Rail: same order wrapped by Flight with Rail's builder code.
    const inner = await ctx.marketOrder(routed, "SOL", Side.Bid, SOL_SIZE, LIMIT_USD);
    const wrapped = await ctx.withBuilderFee(builder, inner);
    // The wrapper is a Flight instruction (program F1ight...), with the Phoenix order nested inside.
    const wrappedProgram = (wrapped as any).instruction?.programAddress ?? (wrapped as any).programAddress;
    expect(String(wrappedProgram)).toBe(String(flight.FLIGHT_PROGRAM_ADDRESS));
    report.wrapped_program = String(wrappedProgram);
    const sentRouted = await ctx.trySend([wrapped], routed);

    const posR = await ctx.position(routed, "SOL"), posD = await ctx.position(direct, "SOL");
    expect(posR.baseLots).toBe(BigInt(SOL_SIZE * 100));
    expect(posD.baseLots).toBe(BigInt(SOL_SIZE * 100));

    const b1 = await collateral(builder), r1 = await collateral(routed), d1 = await collateral(direct);
    const builderFee = b1 - b0;
    const notionalLots = posR.positionValueQuoteLots < 0n ? -posR.positionValueQuoteLots : posR.positionValueQuoteLots;
    const feeBps = Number(builderFee) / Number(notionalLots) * 1e4;

    expect(builderFee).toBeGreaterThan(0n);
    expect(feeBps).toBeGreaterThan(4.5);
    expect(feeBps).toBeLessThan(5.5);
    // The routed trader pays the builder fee on top of what the direct trader paid.
    const extraPaid = (r0 - r1) - (d0 - d1);
    expect(extraPaid).toBe(builderFee);

    report.order = { market: "SOL", side: "long", size_sol: SOL_SIZE, limit_usd: LIMIT_USD };
    report.fill = {
      routed_position_base_lots: posR.baseLots.toString(),
      position_value_quote_lots: notionalLots.toString(),
      routed_tx_events: sentRouted.events().instructions.length,
      direct_tx_events: sentDirect.events().instructions.length,
    };
    report.builder_fee = {
      quote_lots: builderFee.toString(),
      effective_bps: Number(feeBps.toFixed(3)),
      configured_bps: Number(RAIL_BUILDER_BPS),
      routed_trader_extra_paid_quote_lots: extraPaid.toString(),
      payment: "direct (market order: fee moves to the builder trader account in the fill transaction)",
    };
  });

  it("honours a per-order fee override up to the registered fee and rejects one above the Flight cap", async () => {
    const routed = ctx.getActor("agentRouted");
    const b0 = await collateral(builder);
    const inner = await ctx.marketOrder(routed, "SOL", Side.Ask, SOL_SIZE / 2, 140);
    const lower = await ctx.withBuilderFeeOverride(builder, inner, 2n);
    await ctx.trySend([lower], routed);
    const fee2 = (await collateral(builder)) - b0;
    expect(fee2).toBeGreaterThan(0n);

    const inner2 = await ctx.marketOrder(routed, "SOL", Side.Ask, 1, 140);
    const over = await ctx.withBuilderFeeOverride(builder, inner2, 101n);
    await expect(ctx.trySend([over], routed)).rejects.toBeInstanceOf(LocalnetTransactionError);
    report.override = { fee_2bps_quote_lots: fee2.toString(), over_cap_101bps: "rejected on chain" };
  });

  it("writes the evidence report", () => {
    report.flight_cap_bps_rail_policy = Number(FLIGHT_CAP_BPS);
    mkdirSync(path.join(DIR, "out"), { recursive: true });
    writeFileSync(path.join(DIR, "out", "flight-e2e.json"), JSON.stringify(report, null, 2));
  });
});
