"use strict";
// Renders /v1/solana/fair-value. Read-only: it only GETs the snapshot endpoint served by the same origin.
const API = "/v1/solana/fair-value";
const STALE_S = 1200;
let DATA = null, ASSET = "", SHOW = "all";
const open = new Set((location.hash.match(/open=([\w,-]+)/) || [, ""])[1].split(",").filter(Boolean));

const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const c = (x, d = 1) => (x == null ? "–" : (x * 100).toFixed(d) + "¢");
const sc = (x, d = 1) => (x == null ? "–" : (x > 0 ? "+" : "") + (x * 100).toFixed(d) + "¢");
const pct = (x, d = 1) => (x == null ? "–" : (x * 100).toFixed(d) + "%");
const usd = (x, d = 0) => (x == null ? "–" : (x < 0 ? "−$" : "$") + Math.abs(x).toLocaleString(undefined, { minimumFractionDigits: d, maximumFractionDigits: d }));
const num = (x, d = 2) => (x == null ? "–" : Number(x).toLocaleString(undefined, { maximumFractionDigits: d }));
const cls = (x) => (x == null ? "" : x > 0 ? "pos" : "neg");
const age = (s) => (s == null ? "–" : s < 90 ? s + "s" : Math.round(s / 60) + "m");
const utc = (t) => new Date(t * 1000).toISOString().slice(0, 16).replace("T", " ") + "Z";

function labelTag(b) {
  if (!b) return '<span class="dim">no book</span>';
  if (b.label === "edge") return '<span class="tag edge" title="price outside the model band after fees">edge</span>';
  if (b.label === "fatter_tails") return '<span class="tag tail" title="market prices fatter tails than options">fatter tails</span>';
  return '<span class="tag in" title="inside the model band after fees">gap</span>';
}

function routeOf(r) {
  if (!r.hedge_choice) return null;
  return r.hedge_choice === "spot" ? r.spot_hedge : r.hedge;
}

async function load() {
  const st = document.getElementById("status");
  try {
    const res = await fetch(API, { cache: "no-store" });
    const body = await res.json();
    if (!res.ok) {
      st.className = "status bad";
      st.textContent = res.status === 503 ? `Snapshot unavailable or older than 20 minutes (${body.error || ""}). Retrying.` : `Error ${res.status}`;
      DATA = null;
      render();
      return;
    }
    DATA = body;
    render();
  } catch (e) {
    st.className = "status bad";
    st.textContent = "Could not load the snapshot.";
  }
}

function render() {
  const st = document.getElementById("status"), stats = document.getElementById("stats"), src = document.getElementById("sources");
  const tb = document.getElementById("rows");
  if (!DATA) { tb.innerHTML = ""; stats.textContent = ""; src.textContent = ""; return; }
  const d = DATA;
  st.className = "status";
  st.textContent = `Snapshot ${utc(d.generated_at)} · ${age(d.age_seconds)} old · refreshes every 10 minutes`;
  const counts = { edge: 0, fatter_tails: 0, inside_band: 0 };
  d.rows.forEach((r) => r.best && (counts[r.best.label] = (counts[r.best.label] || 0) + 1));
  const s = d.sanity || {};
  stats.innerHTML =
    `<b>${d.n_markets}</b> markets (${d.n_with_book} with order book) · <b>${counts.edge}</b> edges, <b>${counts.fatter_tails}</b> fatter-tail rows, <b>${counts.inside_band}</b> inside the band · ` +
    `model vs market over <b>${s.n ?? 0}</b> near-money markets: median <b>${c(s.median, 2)}</b>, 90th percentile <b>${c(s.p90, 2)}</b>` +
    ` · touch markets excluded: ${(d.excluded?.BTC?.touch ?? 0) + (d.excluded?.ETH?.touch ?? 0)}` +
    ` · edge = after-fee gap vs band above the noise floor <b>${c(d.noise_floor?.value, 2)}</b> (this refresh's median |model − mid|)` +
    (counts.edge <= 2 ? ` · <b>No material edges right now:</b> after fees, no Jupiter price clears the options-implied band by more than the noise floor.` : "") +
    Object.entries(d.underlying_move_bps || {}).filter(([, v]) => Math.abs(v) > (d.move_warn_bps || 25)).map(([a, v]) =>
      ` · <span class="neg">${esc(a)} moved ${num(v, 0)} bps while the Jupiter books were read: their prices may lag</span>`).join("");
  const S = d.sources || {}, cg = S.coingecko || {};
  const ph = (a) => S.phoenix?.[a] ? `${a} mark ${num(S.phoenix[a].mark, 1)} (${age(d.served_at - S.phoenix[a].read_at)})` : "";
  const der = (a) => S.deribit?.[a] ? `${a} ${age(d.served_at - S.deribit[a].read_at)}` : "";
  const cgSrc = cg.pools?.source || "not read";
  const keyed = cgSrc.startsWith("coingecko-demo");
  const deriv = Object.entries(cg.derivatives || {}).map(([ex, v]) => `${esc(ex)}: ${v.error ? "unavailable" : "ok"}`).join(", ");
  src.innerHTML =
    `Deribit: ${der("BTC")}, ${der("ETH")} · Phoenix: ${ph("BTC")}, ${ph("ETH")} · ` +
    `Solana spot &amp; funding source: <span class="cgpath ${keyed ? "key" : ""}" id="cg-source">${esc(cgSrc)}</span>` +
    (cg.pools ? ` (${age(d.served_at - cg.pools.read_at)})` : "") + (deriv ? ` · derivatives ${deriv}` : "");

  const rows = d.rows.filter((r) => (!ASSET || r.asset === ASSET) && (SHOW === "all" || r.best?.label === "edge"));
  tb.innerHTML = rows.map(rowHtml).join("") || `<tr><td colspan="11" class="dim">No rows for this filter.</td></tr>`;
  tb.querySelectorAll("tr.main").forEach((tr) => tr.addEventListener("click", () => {
    const id = tr.dataset.id;
    open.has(id) ? open.delete(id) : open.add(id);
    render();
  }));
}

function rowHtml(r) {
  const b = r.best, side = b ? r.sides[b.side] : null, top = side?.top, dep = side?.depth;
  const k = r.strike.K != null ? "" : "";
  const sa = r.source_age_s || {};
  const ages = ["jupiter", "deribit", "phoenix"].map((x) => {
    const a = sa[x]; const old = a == null || a > STALE_S;
    return `<span class="${old ? "neg" : ""}">${age(a)}</span>`;
  }).join(" · ");
  const route = routeOf(r);
  const bk = r.book;
  const main = `<tr class="main ${r.stale ? "stale" : ""}" data-id="${esc(r.market_id)}">
    <td data-label="Market"><span class="mk">${esc(r.asset)}</span> ${esc(r.event_title)} <b>${esc(r.title)}</b>${k}
      <div class="dim">${esc(r.market_id)} · closes ${utc(r.close_ts)} (${num(r.hours_to_close, 1)} h)
      ${r.short_horizon ? ' <span class="tag sh" title="closes before the nearest usable option expiry">short horizon</span>' : ""}
      ${r.stale ? ` <span class="tag st">stale: ${esc(r.stale_sources.join(", "))}</span>` : ""}</div></td>
    <td data-label="Model p · band" class="num">${pct(r.p_model)}<div class="dim">${pct(r.p_band[0])}–${pct(r.p_band[1])}</div></td>
    <td data-label="Jupiter YES bid / ask" class="num">${bk ? `${c(bk.yes_bid)} / ${c(bk.yes_ask)}` : '<span class="dim">' + (r.stale ? "withheld" : "not read") + "</span>"}</td>
    <td data-label="Buy">${b ? esc(b.side) : "–"}</td>
    <td data-label="Top of book" class="num">${top ? `${c(top.price)} × ${num(top.size, 0)}` : "–"}</td>
    <td data-label="Fee" class="num">${top ? `${usd(top.fee, 2)}<div class="dim">${c(top.fee_per_contract, 2)}/contract</div>` : "–"}</td>
    <td data-label="Gap at top · vs band" class="num">${top ? `${sc(top.edge)} · <span class="${cls(top.edge_band)}">${sc(top.edge_band)}</span>` : "–"}</td>
    <td data-label="At size" class="num">${dep && dep.contracts ? `${num(dep.contracts, 0)} · <span class="${cls(dep.edge)}">${sc(dep.edge)}</span><div class="dim">${usd(dep.usd)} at avg ${c(dep.avg_price)}</div>` : '<span class="dim">none outside band</span>'}</td>
    <td data-label="After hedge" class="num">${route ? `${esc(route.route)} · <span class="${cls(route.net_edge)}">${sc(route.net_edge)}</span>${r.hedge?.large ? '<div class="dim">large perp order</div>' : ""}` : "–"}</td>
    <td data-label="Call">${labelTag(b)}</td>
    <td data-label="Read age Jup · Der · Phx" class="num">${ages}</td></tr>`;
  if (!open.has(r.market_id) || r.stale || !b) return main;
  return main + `<tr class="detail"><td colspan="11">${detailHtml(r)}</td></tr>`;
}

function detailHtml(r) {
  const b = r.best, s = r.sides[b.side], h = r.hedge, hc = r.hedge_capped, sp = r.spot_hedge, f = r.funding_compare || {};
  const perp = h ? `<div class="panel ${r.hedge_choice === "perp" ? "chosen" : ""}"><h3>Perp hedge · Phoenix ${esc(r.asset)}</h3><dl>
      <dt>Order</dt><dd>${esc(h.direction)} ${num(h.qty, 4)} ${esc(r.asset)} (${usd(h.notional_usd)})</dd>
      <dt>Delta per contract</dt><dd>${h.delta_per_contract.toExponential(2)} ${esc(r.asset)}</dd>
      <dt>Spread</dt><dd>${num(h.spread_bps, 2)} bps</dd>
      <dt>Slippage vs mid</dt><dd>${usd(h.slippage_usd, 2)}</dd>
      <dt>Taker fee (3.5 bps)</dt><dd>${usd(h.taker_fee_usd, 2)}</dd>
      <dt>Funding ${h.funding_usd > 0 ? "paid" : "received"} to expiry (${num(h.hours, 1)} h)</dt><dd>${usd(Math.abs(h.funding_usd), 2)}</dd>
      <dt>Round trip (cost${h.funding_usd > 0 ? " incl. funding paid" : " net of funding received"})</dt><dd>${usd(h.round_trip_usd, 2)} = ${c(h.cost_per_contract, 2)}/contract</dd>
      <dt>Net edge after hedge</dt><dd class="${cls(h.net_edge)}">${sc(h.net_edge, 2)}</dd></dl>
      <p class="note">Funding: estimate: current hourly rate held to expiry. Round trip = 2 × (slippage + taker fee) + funding paid − funding received.</p>
      ${h.large ? `<p class="note">This hedge is larger than the Phoenix depth within ${h.cap_bps} bps of mid (${num(h.depth_within_cap, 3)} ${esc(r.asset)}).` +
        (hc ? ` At ${num(hc.contracts, 0)} contracts the hedge fits: net edge <b class="${cls(hc.net_edge)}">${sc(hc.net_edge, 2)}</b>.` : " No size fits.") + "</p>" : ""}</div>` : "";
  const quoted = sp && sp.cost_source === "Jupiter swap quote";
  const spot = sp ? `<div class="panel ${r.hedge_choice === "spot" ? "chosen" : ""}"><h3>Spot hedge · Solana DEX</h3><dl>
      <dt>Pool price (${esc(sp.name)}, ${esc(sp.dex)})</dt><dd>${num(sp.pool_price, 2)} USDC</dd>
      <dt>Basis, Phoenix mark vs pool</dt><dd>${num(sp.basis_bps, 1)} bps</dd>
      ${quoted ? `<dt>Order</dt><dd>${esc(sp.direction)} ${num(sp.qty, 4)} (${usd(sp.notional_usd)})</dd>
      <dt>Jupiter swap quote</dt><dd>${num(sp.qty_quoted, 4)} quoted, read ${utc(sp.quote_read_at).slice(11)}</dd>
      <dt>Quoted price · impact</dt><dd>${num(sp.exec_price, 2)} · ${num(sp.impact_pct * 1e4, 1)} bps</dd>
      <dt>Round trip (2 × impact)</dt><dd>${usd(sp.round_trip_usd, 2)} = ${c(sp.cost_per_contract, 2)}/contract</dd>
      <dt>Net edge after hedge</dt><dd class="${cls(sp.net_edge)}">${sc(sp.net_edge, 2)}</dd>
      <dt class="full warn">Quote impact may exclude route fees.${sp.synthetic ? " Synthetic quote: shown, not used for the route." : ""}</dt>` :
      `<dt>Cost</dt><dd class="dim">${esc(sp.cost_source || "not quoted")}</dd>`}</dl>
      <p class="note">Cost from a Jupiter swap quote (read-only quote, no swap) for this size or the next larger size bucket. A sell hedge on spot assumes you already hold the token. Pool price and basis: CoinGecko / GeckoTerminal.</p></div>` : "";
  const venue = (ex) => ({ phoenix: "Phoenix", drift_protocol: "Drift" }[ex] || ex);
  const fund = Object.keys(f).length ? `<div class="panel"><h3>Funding to expiry · Phoenix vs Drift</h3><dl>${Object.entries(f).map(([ex, v]) =>
      v.available ? `<dt>${esc(venue(ex))}: funding ${v.funding_usd > 0 ? "paid" : "received"} (${num(v.funding_rate_pct_per_hour, 5)} %/h)</dt><dd>${usd(Math.abs(v.funding_usd), 2)}</dd>`
        : `<dt class="full dim">${esc(venue(ex))}: ${esc(v.reason === "not available (keyless)" ? "not available (keyless)" : (v.reason || "not available"))}</dt>`).join("")}</dl>
      <p class="note">Estimate: current hourly rate held to expiry, for the perp hedge's notional and direction. Phoenix from its own API; another venue from CoinGecko only when CoinGecko's Phoenix figure matched Phoenix's API in the same refresh (% per hour).</p></div>` : "";
  const fees = `<div class="panel"><h3>Jupiter · buy ${esc(b.side)}</h3><dl>
      <dt>Model p(${esc(b.side)})</dt><dd>${pct(s.p)} (conservative ${pct(s.p_conservative)})</dd>
      <dt>Top of book</dt><dd>${c(s.top.price)} × ${num(s.top.size, 2)}</dd>
      <dt>Fee on that size</dt><dd>${usd(s.top.fee, 2)} (${c(s.top.fee_per_contract, 3)}/contract)</dd>
      <dt>Gap at top · vs band</dt><dd>${sc(s.top.edge, 2)} · ${sc(s.top.edge_band, 2)}</dd>
      <dt>At size</dt><dd>${s.depth.contracts ? `${num(s.depth.contracts, 0)} at ${c(s.depth.avg_price, 2)}, fee ${usd(s.depth.fee, 2)}, ${sc(s.depth.edge, 2)}` : "none outside the band"}</dd>
      <dt>Deribit expiries</dt><dd>${esc((r.deribit_expiries || []).join(" → "))}</dd>
      <dt>Spot at Jupiter read</dt><dd>${num(r.spot_used, 2)} (${r.aligned ? `${num(r.underlying_shift_bps, 1)} bps vs Deribit read` : "not aligned"})</dd></dl></div>`;
  return `<div class="panels">${fees}${perp}${spot}${fund}</div>`;
}

document.querySelectorAll("[data-asset]").forEach((bt) => bt.addEventListener("click", () => {
  ASSET = bt.dataset.asset; document.querySelectorAll("[data-asset]").forEach((x) => x.classList.toggle("on", x === bt)); render();
}));
document.querySelectorAll("[data-show]").forEach((bt) => bt.addEventListener("click", () => {
  SHOW = bt.dataset.show; document.querySelectorAll("[data-show]").forEach((x) => x.classList.toggle("on", x === bt)); render();
}));
load();
setInterval(load, 60000);
