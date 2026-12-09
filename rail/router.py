"""Routing, builder fees and the agent policy gate. Pure functions over a writer snapshot; no network.

A route answers: for this market, side and USD size, what does each Solana venue cost all-in (price vs the common
reference + venue fees), what does the best single venue or the best two-venue split cost, and what does the
builder (the wallet, app or agent that sent the order) earn on top.
"""
from __future__ import annotations

import time

from . import venues as V

PROTOCOL_FEE_BPS = 1.0       # Perps Rail protocol fee on routed notional
MAX_BUILDER_BPS = 10.0       # same ceiling Hyperliquid uses for perps builder codes
MAX_NOTIONAL = 1_000_000     # largest size the demo quotes
STALE_AFTER_S = 180          # a venue price older than 3 minutes is not routed to (writer refreshes every 20 s)
QUOTES_STALE_AFTER_S = 900   # Jupiter per-size fee quotes (refreshed every 2 min) older than 15 minutes are not used
SPLIT_STEPS = 10             # two-venue split searched in 10% steps
ROUTABLE = ("phoenix", "jupiter")
BUILDER_FEE_STATUS = ("simulated: all_in_* includes the builder fee (paid to whoever sends the order; builder_bps=0 "
                      "removes it) and the 1 bp protocol fee as they would be charged on a live fill. Nothing is charged "
                      "today: no order is executed, and Rail's Phoenix builder code and Jupiter fee splitter are not "
                      "live on mainnet yet")
VENUE_LABEL = {"phoenix": "Phoenix", "jupiter": "Jupiter Perps", "hyperliquid": "Hyperliquid"}


def _fresh(v: dict | None, now: float) -> bool:
    if not v or now - float(v.get("read_at") or 0) > STALE_AFTER_S:
        return False
    if v.get("venue") == "jupiter" and v.get("quotes_read_at") is not None:
        return now - float(v["quotes_read_at"]) <= QUOTES_STALE_AFTER_S
    return True


def jupiter_cost(m: dict, side: str, notional: float) -> dict:
    """Linear interpolation between Jupiter's own quotes (its price-impact fee is linear in size)."""
    jv = m["venues"].get("jupiter") or {}
    pts = []
    for n in V.SIZES:
        raw = (jv.get("raw_quotes") or {}).get(f"{side}:{n}")
        if not raw or raw.get("entryPriceUsd") is None:
            continue
        pts.append((n, V.parse_jupiter_quote({"quote": raw}, side, n, m["ref"], jv.get("price"))))
    if not pts:
        return {"ok": False, "reason": "no Jupiter quote"}
    if notional > pts[-1][0] * 1.0001:
        return {"ok": False, "reason": f"above the largest quoted size (${pts[-1][0]:,.0f})"}
    lo = pts[0]
    for hi in pts:
        if hi[0] >= notional:
            break
        lo = hi
    if hi[0] == lo[0] or notional <= lo[0]:
        c = dict(hi[1] if notional > lo[0] else lo[1])
    else:
        w = (notional - lo[0]) / (hi[0] - lo[0])
        c = {k: lo[1][k] + w * (hi[1][k] - lo[1][k]) for k in ("impact_bps", "fee_bps", "cost_bps", "exec_price")}
        c["ok"] = True
    c["filled_usd"] = notional
    return c


def venue_cost(m: dict, venue: str, side: str, notional: float, now: float) -> dict:
    v = m["venues"].get(venue)
    if not _fresh(v, now) or not m.get("ref"):
        return {"ok": False, "reason": "no fresh data"}
    if venue == "jupiter":
        return jupiter_cost(m, side, notional)
    taker = v.get("taker_fee") or (V.PHOENIX_TAKER if venue == "phoenix" else V.HYPERLIQUID_TAKER)
    return V.book_cost(v, side, notional, m["ref"], taker)


def _usd(bps: float, notional: float) -> float:
    return round(bps / 1e4 * notional, 2)


def route(snap: dict, symbol: str, side: str, notional: float, builder_bps: float, now: float | None = None) -> dict:
    now = now or time.time()
    m = (snap.get("markets") or {}).get(symbol)
    if not m or not m.get("ref"):
        return {"ok": False, "error": f"no data for {symbol}"}
    rows = []
    for venue in ROUTABLE + ("hyperliquid",):
        c = venue_cost(m, venue, side, notional, now)
        c = {k: (round(x, 3) if isinstance(x, float) else x) for k, x in c.items()}
        c.update(venue=venue, label=VENUE_LABEL[venue], routable=venue in ROUTABLE)
        if c.get("ok"):
            c["cost_usd"] = _usd(c["cost_bps"], notional)
        rows.append(c)

    best_single = min((r for r in rows if r["routable"] and r.get("ok")), key=lambda r: r["cost_bps"], default=None)

    # Two-venue split (Phoenix + Jupiter) in 10% steps: often cheaper on size, because Phoenix's book is cheap at the
    # top and Jupiter's pool cost grows linearly.
    split = None
    if best_single:
        best = None
        for k in range(SPLIT_STEPS + 1):
            a = notional * k / SPLIT_STEPS
            b = notional - a
            ca = venue_cost(m, "phoenix", side, a, now) if a > 0 else {"ok": True, "cost_bps": 0.0}
            cb = venue_cost(m, "jupiter", side, b, now) if b > 0 else {"ok": True, "cost_bps": 0.0}
            if not (ca.get("ok") and cb.get("ok")):
                continue
            total_bps = (ca["cost_bps"] * a + cb["cost_bps"] * b) / notional
            if best is None or total_bps < best[0] - 1e-9:
                best = (total_bps, a, b)
        split_note = "no Phoenix + Jupiter split was cheaper than the best single venue by 0.05 bps or more"
        if best is None:
            split_note = "split not possible: one venue cannot take part of this order right now"
        if best and 0 < best[1] < notional and best[0] < best_single["cost_bps"] - 0.05:
            split = {"cost_bps": round(best[0], 3), "cost_usd": _usd(best[0], notional),
                     "legs": [{"venue": "phoenix", "label": "Phoenix", "usd": round(best[1], 2)},
                              {"venue": "jupiter", "label": "Jupiter Perps", "usd": round(best[2], 2)}],
                     "saves_bps_vs_single": round(best_single["cost_bps"] - best[0], 3)}
            split_note = None

    if not best_single:
        return {"ok": False, "error": "no routable Solana venue for this size right now", "venues": rows,
                "ref": m["ref"], "symbol": symbol, "side": side, "notional": notional}

    exec_bps = split["cost_bps"] if split else best_single["cost_bps"]
    worst = max((r for r in rows if r["routable"] and r.get("ok")), key=lambda r: r["cost_bps"])
    hl = next(r for r in rows if r["venue"] == "hyperliquid")
    all_in_bps = exec_bps + builder_bps + PROTOCOL_FEE_BPS
    out = {
        "ok": True, "symbol": symbol, "side": side, "notional": notional, "ref": round(m["ref"], 6),
        "venues": rows,
        "plan": ({"type": "split", **split} if split else
                 {"type": "single", "venue": best_single["venue"], "label": best_single["label"],
                  "cost_bps": best_single["cost_bps"], "cost_usd": best_single["cost_usd"],
                  "why_not_split": split_note}),
        "saves_vs_worst_venue_usd": _usd(worst["cost_bps"] - exec_bps, notional),
        "fees": {"builder_bps": builder_bps, "builder_usd": _usd(builder_bps, notional),
                 "protocol_bps": PROTOCOL_FEE_BPS, "protocol_usd": _usd(PROTOCOL_FEE_BPS, notional),
                 "venue_fees_included_in_plan": True,
                 "status": BUILDER_FEE_STATUS},
        "all_in_bps": round(all_in_bps, 3), "all_in_usd": _usd(all_in_bps, notional),
    }
    if hl.get("ok"):
        hl_wallet_bps = hl["cost_bps"] + V.HL_WALLET_BUILDER_FEE * 1e4
        out["vs_hyperliquid_wallet"] = {"bps": round(hl_wallet_bps, 3), "usd": _usd(hl_wallet_bps, notional),
                                        "venue_cost_bps": hl["cost_bps"],
                                        "wallet_fee_bps": V.HL_WALLET_BUILDER_FEE * 1e4,
                                        "delta_usd": _usd(hl_wallet_bps - all_in_bps, notional)}
    return out


# ---------------------------------------------------------------- agent policy gate

def check_policy(intent: dict, policy: dict) -> list[str]:
    """Reasons to refuse (empty = allowed). Runs before routing, so an agent cannot talk its way past it."""
    why = []
    allowed = [s.upper() for s in policy.get("markets") or []]
    if allowed and intent["symbol"] not in allowed:
        why.append(f"market {intent['symbol']} not in allowlist {','.join(allowed)}")
    if policy.get("max_notional") is not None and intent["notional"] > policy["max_notional"]:
        why.append(f"notional ${intent['notional']:,.0f} above cap ${policy['max_notional']:,.0f}")
    if policy.get("max_leverage") is not None and intent.get("leverage", 1) > policy["max_leverage"]:
        why.append(f"leverage {intent['leverage']}x above cap {policy['max_leverage']}x")
    if policy.get("max_cost_bps") is not None:
        why.append("__cost_check__")  # resolved after routing
    return why


def gate(snap: dict, intent: dict, policy: dict, now: float | None = None) -> dict:
    reasons = check_policy(intent, policy)
    cost_check = "__cost_check__" in reasons
    reasons = [r for r in reasons if r != "__cost_check__"]
    if reasons:
        return {"decision": "deny", "reasons": reasons, "intent": intent, "policy": policy, "route": None}
    r = route(snap, intent["symbol"], intent["side"], intent["notional"], intent["builder_bps"], now)
    if not r.get("ok"):
        return {"decision": "deny", "reasons": [r.get("error", "no route")], "intent": intent, "policy": policy,
                "route": r}
    if cost_check and r["all_in_bps"] > policy["max_cost_bps"]:
        return {"decision": "deny", "intent": intent, "policy": policy, "route": r,
                "reasons": [f"all-in cost {r['all_in_bps']:.2f} bps above cap {policy['max_cost_bps']} bps"]}
    return {"decision": "allow", "reasons": [], "intent": intent, "policy": policy, "route": r,
            "ticket": {"mode": "simulated", "note": "Simulated: no transaction is built, signed or sent.",
                       "legs": (r["plan"]["legs"] if r["plan"]["type"] == "split" else
                                [{"venue": r["plan"]["venue"], "label": r["plan"]["label"], "usd": intent["notional"]}]),
                       "builder_fee_usd": r["fees"]["builder_usd"], "protocol_fee_usd": r["fees"]["protocol_usd"]}}


def board(snap: dict, builder_bps: float = 5.0, now: float | None = None) -> list[dict]:
    """Every market x side x standard size, routed. Drives the live table on the page."""
    out = []
    for sym in V.MARKETS:
        for side in V.SIDES:
            for n in V.SIZES:
                r = route(snap, sym, side, n, builder_bps, now)
                out.append(r)
    return out
