"use strict";
(() => {
  const $ = (s) => document.querySelector(s);
  const usd = (v, d = 0) => (v == null ? "–" : (v < 0 ? "−$" : "$") + Math.abs(v).toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d }));
  const bps = (v) => (v == null ? "–" : (v < 0 ? "−" : "") + Math.abs(v).toFixed(2) + " bps");
  const size = (n) => (n >= 1e6 ? "$" + n / 1e6 + "M" : "$" + n / 1e3 + "k");
  const esc = (s) => String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
  const getJSON = (u) => fetch(u, { headers: { accept: "application/json" } }).then(async (r) => ({ status: r.status, body: await r.json() }));

  // ---------------- hero live card: SOL long $25k
  function planText(p) {
    if (!p) return "–";
    if (p.type === "split") return p.legs.map((l) => `${l.label} ${usd(l.usd)}`).join(" + ");
    return p.label;
  }
  async function hero() {
    try {
      const { status, body } = await getJSON("/v1/rail/route?market=SOL&side=long&notional=25000&builder_bps=5");
      if (status !== 200 || !body.route.ok) throw new Error(body.error || (body.route && body.route.error) || "unavailable");
      const r = body.route;
      $("#hdot").className = "dot ok";
      $("#htitle").textContent = `Live · Long SOL $25,000 · ${body.age_seconds}s ago`;
      const rows = r.venues.filter((v) => v.ok);
      const max = Math.max(...rows.map((v) => Math.max(v.cost_bps, 0)), 1);
      const best = r.plan.type === "single" ? r.plan.venue : null;
      $("#hbars").innerHTML = rows.map((v) => {
        const w = Math.max(2, (Math.max(v.cost_bps, 0) / max) * 100);
        const lbl = v.routable ? esc(v.label) : `${esc(v.label)} <span class="ref">ref</span>`;
        return `<div class="barrow"><span class="lbl">${lbl}</span><span class="track"><span class="fill${v.venue === best ? " best" : ""}" style="width:${w}%"></span></span><span class="val">${bps(v.cost_bps)}</span></div>`;
      }).join("");
      const hl = r.vs_hyperliquid_wallet;
      $("#hkv").innerHTML = [
        ["Route", esc(planText(r.plan))],
        ["Builder earns (5 bps)", usd(r.fees.builder_usd, 2)],
        ["All-in for the user", `${usd(r.all_in_usd, 2)} · ${bps(r.all_in_bps)}`],
        hl ? ["Same order via a Hyperliquid wallet", `${usd(hl.usd, 2)}`] : null,
      ].filter(Boolean).map(([k, v], i) => `<dt>${k}</dt><dd${i === 1 ? ' class="pos"' : ""}>${v}</dd>`).join("");
    } catch (e) {
      $("#hdot").className = "dot bad";
      $("#htitle").textContent = "Live data unavailable: " + e.message;
    }
  }

  // ---------------- board
  let boardData = null;
  let side = "long";
  function renderBoard() {
    if (!boardData) return;
    const rows = boardData.board.filter((r) => r.side === side);
    $("#boardbody").innerHTML = rows.map((r) => {
      const grp = r.notional === 1000 ? " grp" : "";
      const first = `<b>${esc(r.symbol)}</b>`;
      if (!r.ok) return `<tr class="${grp}"><td data-l="Market">${first}</td><td class="r" data-l="Size">${size(r.notional)}</td><td colspan="5" class="na wide">${esc(r.error || "no route")}</td></tr>`;
      const v = Object.fromEntries(r.venues.map((x) => [x.venue, x]));
      const cell = (x) => {
        if (!x || !x.ok) return `<td class="r na" data-l="${esc(x ? x.label : "")}">${esc((x && x.reason) || "–")}</td>`;
        const isBest = r.plan.type === "single" && r.plan.venue === x.venue;
        return `<td class="r${isBest ? " best" : ""}" data-l="${esc(x.label)}">${bps(x.cost_bps)}</td>`;
      };
      const route = r.plan.type === "split"
        ? `<span class="tag split">Split</span> ${r.plan.legs.map((l) => `${esc(l.label)} ${Math.round((l.usd / r.notional) * 100)}%`).join(" · ")}`
        : `<span class="tag">${esc(r.plan.label)}</span>`;
      const hl = r.vs_hyperliquid_wallet;
      const d = hl ? hl.bps - r.all_in_bps : null;
      const hlCell = hl ? `${bps(hl.bps)}<span class="sub2 ${d >= 0 ? "cheaper" : "dearer"}">Rail ${d >= 0 ? "cheaper by" : "dearer by"} ${Math.abs(d).toFixed(2)}</span>` : "–";
      return `<tr class="${grp}"><td data-l="Market">${first}</td><td class="r" data-l="Size">${size(r.notional)}</td>${cell(v.phoenix)}${cell(v.jupiter)}<td class="wide" data-l="Rail route">${route}</td><td class="r" data-l="All-in, 5 bps builder"><b>${bps(r.all_in_bps)}</b><span class="sub2">builder ${usd(r.fees.builder_usd)}</span></td><td class="r" data-l="Hyperliquid + 5 bps wallet">${hlCell}</td></tr>`;
    }).join("");
  }
  async function board() {
    try {
      const { status, body } = await getJSON("/v1/rail/board?builder_bps=5");
      if (status !== 200) throw new Error(body.error || "unavailable");
      boardData = body;
      const vols = Object.entries(body.markets).map(([s, m]) => `${s} ref ${m.ref ? "$" + m.ref.toLocaleString("en-US", { maximumFractionDigits: 2 }) : "–"}`).join(" · ");
      $("#boardmeta").textContent = `Snapshot ${body.age_seconds}s old · ${vols} · Hyperliquid shown for comparison only, not routed.`;
      renderBoard();
    } catch (e) {
      $("#boardbody").innerHTML = `<tr><td colspan="7" class="na">Live data unavailable: ${esc(e.message)}</td></tr>`;
    }
  }
  document.querySelectorAll(".seg button").forEach((b) => b.addEventListener("click", () => {
    side = b.dataset.side;
    document.querySelectorAll(".seg button").forEach((x) => { x.classList.toggle("on", x === b); x.setAttribute("aria-pressed", String(x === b)); });
    renderBoard();
  }));

  // ---------------- try it
  $("#f").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const fd = new FormData(ev.target);
    const q = new URLSearchParams();
    for (const [k, v] of fd.entries()) if (String(v).trim() !== "") q.set(k, String(v).trim());
    const out = $("#out");
    out.innerHTML = '<p class="muted">Checking…</p>';
    try {
      const { status, body } = await getJSON("/v1/rail/intent?" + q.toString());
      if (status !== 200) throw new Error(body.error || "request failed");
      const g = body.gate;
      const i = g.intent;
      const head = `<span class="verdict ${g.decision}">${g.decision === "allow" ? "Allowed" : "Refused"}</span><h3>${i.side === "long" ? "Long" : "Short"} ${esc(i.symbol)} ${usd(i.notional)} at ${i.leverage}x</h3>`;
      if (g.decision === "deny") {
        out.innerHTML = head + `<p class="muted">Refused before routing. Nothing was sent.</p><ul class="reasons">${g.reasons.map((r) => `<li>${esc(r)}</li>`).join("")}</ul>`;
        return;
      }
      const r = g.route;
      const t = g.ticket;
      const hl = r.vs_hyperliquid_wallet;
      out.innerHTML = head +
        `<div class="legs">${t.legs.map((l) => `<div class="leg"><span>${esc(l.label)}</span><span>${usd(l.usd)}</span></div>`).join("")}</div>` +
        `<dl class="kv">
          <dt>Execution cost</dt><dd>${bps(r.plan.cost_bps)} · ${usd(r.plan.cost_usd, 2)}</dd>
          <dt>Builder fee (${i.builder_bps} bps)</dt><dd class="pos">${usd(r.fees.builder_usd, 2)}</dd>
          <dt>Protocol fee (1 bp)</dt><dd>${usd(r.fees.protocol_usd, 2)}</dd>
          <dt>All-in for the user</dt><dd>${bps(r.all_in_bps)} · ${usd(r.all_in_usd, 2)}</dd>
          <dt>Saved vs the dearest Solana venue</dt><dd>${usd(r.saves_vs_worst_venue_usd, 2)}</dd>
          ${hl ? `<dt>Same order via a Hyperliquid wallet</dt><dd>${bps(hl.bps)} · ${usd(hl.usd, 2)}</dd>` : ""}
        </dl><p class="fine">${esc(t.note)}</p>`;
    } catch (e) {
      out.innerHTML = `<p class="dearer">${esc(e.message)}</p>`;
    }
  });

  // ---------------- revenue calculator
  function rev() {
    const vol = Number($("#vol").value) * 1e6;
    const b = Number($("#bps").value);
    $("#volv").textContent = "$" + $("#vol").value + "M";
    $("#bpsv").textContent = b + " bps";
    $("#rev").textContent = usd((vol * b) / 1e4);
    $("#prot").textContent = usd(vol / 1e4);
  }
  $("#vol").addEventListener("input", rev);
  $("#bps").addEventListener("input", rev);
  rev();

  hero();
  board();
  setInterval(() => { hero(); board(); }, 60000);
})();
