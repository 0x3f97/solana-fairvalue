"""Fair value per Jupiter market: model probability, Jupiter fee, edge at top of book and walked depth, Phoenix hedge.

Conventions
- Prices and probabilities are USD per contract (a contract pays $1).
- Jupiter fee per order: 0.07 * p * (1 - p) per contract, rounded UP to the cent on the order total. A walk across
  several price levels sums the unrounded per-level fee and rounds once (one order).
- Edge for a side = model probability of that side - (price + fee per contract). Never measured at mid.
  top:   the best ask level only, for the full size resting there.
  depth: walk the asks while each level's own after-fee edge (p - price - 0.07 p (1-p)) is positive; the size available
         at a positive edge, its average price and the edge after the rounded fee.
- Hedge (Phoenix perp): digital delta dP/dS by central finite difference of the model (sticky moneyness: spot x (1 +/- h)
  is the same as strikes / (1 +/- h)). The position's delta for N contracts is hedged with one market order on
  Phoenix and closed at expiry; cost = 2 x (walk slippage vs mid + taker fee) + funding to expiry (positive funding:
  longs pay shorts). A static delta hedge of a digital is only a first-order hedge; gamma near the strike is unhedged.
"""
from __future__ import annotations

import math

from . import deribit as D
from . import phoenix as P

JUP_FEE_RATE = 0.07
DELTA_BUMP = 0.01


def ceil_cent(x: float) -> float:
    return math.ceil(round(x * 100, 9)) / 100.0


def jup_fee(levels: list[tuple[float, float]]) -> float:
    """Fee in USD for one order filling `levels` = [(price, contracts)]."""
    raw = sum(JUP_FEE_RATE * p * (1 - p) * q for p, q in levels)
    return ceil_cent(raw) if raw > 0 else 0.0


def top_of_book(asks: list[tuple[float, float]], p_side: float) -> dict | None:
    if not asks:
        return None
    price, size = asks[0]
    fee = jup_fee([(price, size)])
    per = fee / size
    return dict(price=round(price, 4), size=round(size, 2), fee=fee, fee_per_contract=round(per, 6),
                cost_per_contract=round(price + per, 6), edge=round(p_side - price - per, 6))


def walk_depth(asks: list[tuple[float, float]], p_side: float) -> dict:
    used = []
    for price, size in asks:
        if p_side - price - JUP_FEE_RATE * price * (1 - price) <= 0:
            break
        used.append((price, size))
    n = sum(q for _, q in used)
    if n <= 0:
        return dict(contracts=0.0, usd=0.0, avg_price=None, fee=0.0, fee_per_contract=None, edge=None, levels=[])
    usd = sum(p * q for p, q in used)
    fee = jup_fee(used)
    avg = usd / n
    return dict(contracts=round(n, 2), usd=round(usd, 2), avg_price=round(avg, 6), fee=fee,
                fee_per_contract=round(fee / n, 6), edge=round(p_side - avg - fee / n, 6),
                levels=[[round(p, 4), round(q, 2)] for p, q in used])


def digital_delta(info: dict, surf: D.Surface, S_index: float, t: float, ratio: float, spot: float,
                  h: float = DELTA_BUMP) -> float:
    """dP/dS per $1 of the settlement price (Binance). Bumping spot by (1+h) = dividing thresholds by (1+h)."""
    up, _ = D.model_prob(info, surf, S_index * (1 + h), t, ratio / (1 + h))
    dn, _ = D.model_prob(info, surf, S_index * (1 - h), t, ratio / (1 - h))
    return (up - dn) / (2 * h * spot)


def hedge(ph: dict, side: str, contracts: float, delta_per_contract: float, hours: float, edge_per_contract: float | None,
          taker_fee: float = P.TAKER_FEE) -> dict | None:
    """Delta hedge of `contracts` of `side` (YES/NO) on Phoenix, held to expiry. All costs in USD."""
    if not ph or not ph.get("bids") or not ph.get("asks") or contracts <= 0:
        return None
    pos_delta = contracts * delta_per_contract * (1 if side == "YES" else -1)  # in units of the asset
    qty = abs(pos_delta)
    direction = "sell" if pos_delta > 0 else "buy"
    w = P.walk(ph, direction, qty)
    if not w["filled"]:
        return dict(direction=direction, qty=qty, full=False)
    m = P.mid(ph)
    notional = qty * m
    fee = taker_fee * w["vwap"] * w["filled"]
    # Sign convention (snapshot, round trip and page): funding_usd > 0 = the hedge PAYS funding (a cost),
    # < 0 = the hedge RECEIVES it. Positive funding rate: longs pay shorts.
    funding = ph["funding_rate_per_hour"] * hours * notional * (1 if direction == "buy" else -1)
    total = 2 * (w["slippage_usd"] + fee) + funding
    per = total / contracts
    return dict(direction=direction, qty=round(qty, 6), notional_usd=round(notional, 2), mid=m,
                spread_bps=round(P.spread_bps(ph), 3), vwap=round(w["vwap"], 4), slippage_usd=round(w["slippage_usd"], 4),
                taker_fee_bps=taker_fee * 1e4, taker_fee_usd=round(fee, 4),
                funding_rate_per_hour=ph["funding_rate_per_hour"], hours=round(hours, 2), funding_usd=round(funding, 4),
                funding_direction="paid" if funding > 0 else "received",
                funding_basis="estimate: current hourly rate held to expiry",
                round_trip_usd=round(total, 4), cost_per_contract=round(per, 6), full=w["full"],
                levels=[[p, q] for p, q in w["levels"]],
                delta_per_contract=delta_per_contract,
                net_edge=None if edge_per_contract is None else round(edge_per_contract - per, 6))


# Short-horizon rows (target before the nearest usable option expiry) have no bracket: the nearest smile is scaled to T
# at the same standardised moneyness. Intraday variance is not uniform (the 08:00-17:00 UTC window holds the European
# and US sessions), so their band also scales implied variance by these factors.
SHORT_VAR_MULT = (2 / 3, 1.5)
HEDGE_CAP_BPS = 5.0  # hedge size cap: Phoenix depth within this distance of mid


def model_band(info: dict, surf: D.Surface, S_index: float, t: float, ratio: float) -> dict:
    """Point probability plus a band. Bracketed: p from each bracketing expiry's smile alone (scaled to T at the same
    standardised moneyness) and the interpolated p. Short horizon: nearest (and next) expiry, implied variance x 2/3
    and x 1.5."""
    p, sig = D.model_prob(info, surf, S_index, t, ratio)
    ps = [p]
    short = surf.short_horizon(t)
    if short:
        for m in SHORT_VAR_MULT:
            ps.append(D.model_prob(info, surf.scaled(m), S_index, t, ratio)[0])
        if len(surf.ex) > 1:
            ps.append(D.model_prob(info, surf.single(1), S_index, t, ratio)[0])
    else:
        for i in surf.bracket_idx(t):
            ps.append(D.model_prob(info, surf.single(i), S_index, t, ratio)[0])
    return dict(p=p, lo=min(ps), hi=max(ps), sigma=sig, basis="short_horizon" if short else "bracketed")


def walk_n(asks: list[tuple[float, float]], n: float) -> tuple[float, float] | None:
    """(average price, fee per contract) for the first n contracts of the ladder, or None if n is not there."""
    left, usd, used = n, 0.0, []
    for p, q in asks:
        if left <= 1e-9:
            break
        take = min(q, left)
        usd += p * take
        used.append((p, take))
        left -= take
    if n <= 0 or left > 1e-6:
        return None
    return usd / n, jup_fee(used) / n


def phoenix_depth(ph: dict, direction: str, bps: float = HEDGE_CAP_BPS) -> float:
    m = P.mid(ph)
    levels = ph["asks"] if direction == "buy" else ph["bids"]
    return sum(q for p, q in levels if abs(p - m) / m * 1e4 <= bps)


def spot_basis(pools: list[dict] | None, ph: dict | None) -> dict | None:
    """Spot reference from CoinGecko/GeckoTerminal pools: the deepest pool's price and the basis Phoenix mark vs pool.
    No cost here: the spot hedge cost comes only from a Jupiter swap quote (apply_spot_quote)."""
    pools = [p for p in (pools or []) if p.get("price") and p.get("reserve_usd")]
    if not pools:
        return None
    pl = max(pools, key=lambda p: p["reserve_usd"])
    mark = (ph or {}).get("mark")
    return dict(route="spot", pool=pl["address"], dex=pl["dex"], name=pl.get("name"), pool_price=pl["price"],
                reserve_usd=pl["reserve_usd"], basis_bps=round((mark - pl["price"]) / pl["price"] * 1e4, 2) if mark else None,
                cost_source=None, round_trip_usd=None, net_edge=None)


def hedge_need(side: str, contracts: float, delta_per_contract: float) -> dict:
    pos_delta = contracts * delta_per_contract * (1 if side == "YES" else -1)
    return dict(direction="sell" if pos_delta > 0 else "buy", qty=abs(pos_delta))


def apply_spot_quote(row: dict, q: dict | None) -> dict:
    """Spot hedge cost from a Jupiter swap quote for this row's hedge (or a larger bucket of it, which is conservative).
    q = {impact_pct, exec_price, read_at, qty_quoted, direction, route}. Cost = 2 x impact x notional (open now,
    close at expiry), no funding. Without a quote the row keeps the basis only. Re-chooses the route and the label."""
    sp, need = row.get("spot_hedge"), row.get("hedge_need")
    if sp is None or need is None or not row.get("best"):
        return row
    if q is None:
        sp.update(cost_source="unavailable (no Jupiter swap quote; basis only)")
        return row
    contracts = need["contracts"]
    notional = need["qty"] * q["exec_price"]
    one_way = abs(q["impact_pct"]) * notional
    total = 2 * one_way
    sp.update(cost_source="Jupiter swap quote", quote_read_at=int(q["read_at"]), direction=need["direction"],
              qty=round(need["qty"], 6), qty_quoted=round(q["qty_quoted"], 6), notional_usd=round(notional, 2),
              exec_price=round(q["exec_price"], 4), impact_pct=q["impact_pct"], quote_route=q.get("route"),
              impact_usd=round(one_way, 4), round_trip_usd=round(total, 4), cost_per_contract=round(total / contracts, 6),
              needs_inventory=need["direction"] == "sell",
              net_edge=None if need["edge"] is None else round(need["edge"] - total / contracts, 6))
    sp["synthetic"] = bool(q.get("synthetic"))
    sp["caveat"] = "quote impact may exclude route fees"
    # A synthetic (mirrored, not market) quote is shown but never decides the route.
    routes = [r for r in (row.get("hedge"), None if sp["synthetic"] else sp) if r and r.get("round_trip_usd") is not None]
    chosen = min(routes, key=lambda r: r["round_trip_usd"]) if routes else None
    row["hedge_choice"] = chosen["route"] if chosen else None
    side = row["best"]["side"]
    row["best"]["label"] = label(row["best"], row["sides"], side, chosen)
    return row


def price_row(mkt: dict, book: dict | None, surf: D.Surface, S_index: float, spot: float, ratio: float, ph: dict | None,
              now: float, read_at: dict, pools: list[dict] | None = None, shift: float = 1.0) -> dict:
    """One output row. `book` = jupiter.asks(raw) or None (book not read this run). `pools` = Solana spot pools.
    `shift` = settlement spot at this row's Jupiter read / spot at the Deribit read: the forward is moved by it (sticky
    moneyness), i.e. the row is priced against the underlying at the time its Jupiter book was read."""
    S_index, spot, ratio = S_index * shift, spot * shift, ratio / shift
    info = mkt["info"]
    t = (mkt["close_ts"] - now) / D.YEAR
    band = model_band(info, surf, S_index, t, ratio)
    p = band["p"]
    hours = (mkt["close_ts"] - now) / 3600
    strike = {"K": info["K"]} if "K" in info else {"K1": info.get("K1"), "K2": info.get("K2")}
    row = dict(asset=mkt["asset"], market_id=mkt["market_id"], event_id=mkt.get("event_id"), event_slug=mkt["event_slug"],
               event_title=mkt["event_title"], title=mkt["market_title"], kind=info["kind"], strike=strike,
               close_ts=int(mkt["close_ts"]), hours_to_close=round(hours, 2), p_model=round(p, 4),
               p_band=[round(band["lo"], 4), round(band["hi"], 4)], model_basis=band["basis"],
               spot_used=round(spot, 4), underlying_shift_bps=round((shift - 1) * 1e4, 2),
               short_horizon=band["basis"] == "short_horizon",
               deribit_expiries=surf.bracket(t), listed=mkt.get("listed"), read_at=dict(read_at),
               book=None, sides=None, best=None, hedge=None, hedge_capped=None, spot_hedge=None, hedge_choice=None)
    if book is None:
        return row
    row["book"] = dict(yes_bid=book["yes_bid"], yes_ask=book["YES"][0][0] if book["YES"] else None,
                       no_bid=book["no_bid"], no_ask=book["NO"][0][0] if book["NO"] else None)
    sides = {}
    for side, ps, pc in (("YES", p, band["lo"]), ("NO", 1 - p, 1 - band["hi"])):
        top = top_of_book(book[side], ps)
        if top:
            top["edge_band"] = round(pc - top["cost_per_contract"], 6)
        depth = walk_depth(book[side], pc)  # size available while the price stays outside the band after fees
        if depth["contracts"]:
            depth["edge_point"] = round(ps - depth["avg_price"] - depth["fee_per_contract"], 6)
        sides[side] = dict(p=round(ps, 4), p_conservative=round(pc, 4), top=top, depth=depth)
    row["sides"] = sides
    cands = [(s["top"]["edge_band"], s["top"]["edge"], k) for k, s in sides.items() if s["top"]]
    if not cands:
        return row
    e_band, e_top, side = max(cands)
    s = sides[side]
    called = e_band > 0
    row["best"] = dict(side=side, called=called, edge_top=e_top, edge_top_band=e_band,
                       edge_depth=s["depth"]["edge"], contracts=s["depth"]["contracts"], usd=s["depth"]["usd"])
    size = s["depth"]["contracts"] or s["top"]["size"]
    edge_for_hedge = s["depth"]["edge"] if s["depth"]["contracts"] else s["top"]["edge_band"]
    delta = digital_delta(info, surf, S_index, t, ratio, spot)
    h = hedge(ph, side, size, delta, hours, edge_for_hedge)
    if h is not None:
        h["contracts"] = size
        h["route"] = "perp"
        avail = phoenix_depth(ph, h["direction"])
        h["depth_within_cap"] = round(avail, 6)
        h["cap_bps"] = HEDGE_CAP_BPS
        h["large"] = h["qty"] > avail
        if h["large"] and abs(delta) > 0:
            n_cap = int(avail / abs(delta))
            wn = walk_n(book[side], n_cap) if n_cap > 0 else None
            if wn:
                e_cap = (band["lo"] if side == "YES" else 1 - band["hi"]) - wn[0] - wn[1]
                hc = hedge(ph, side, n_cap, delta, hours, e_cap)
                if hc:
                    hc["contracts"] = n_cap
                    row["hedge_capped"] = hc
    row["hedge"] = h
    row["spot_hedge"] = spot_basis(pools, ph)
    row["hedge_need"] = dict(hedge_need(side, size, delta), contracts=size, edge=edge_for_hedge, asset=mkt["asset"])
    chosen = h if h and h.get("round_trip_usd") is not None else None
    if chosen:
        row["hedge_choice"] = "perp"
    row["best"]["label"] = label(row["best"], sides, side, chosen)
    return row


SANITY_MAX_SPREAD = 0.05


def sanity(rows: list[dict]) -> dict:
    """|model - Jupiter mid| over near-money rows (mid 0.05-0.95, spread <= 5c, fresh book): median, p90, count."""
    gaps = []
    for r in rows:
        b = r.get("book") or {}
        if r.get("stale") or b.get("yes_bid") is None or b.get("yes_ask") is None:
            continue
        mid = (b["yes_bid"] + b["yes_ask"]) / 2
        if 0.05 <= mid <= 0.95 and b["yes_ask"] - b["yes_bid"] <= SANITY_MAX_SPREAD:
            gaps.append(abs(r["p_model"] - mid))
    if not gaps:
        return dict(n=0, median=None, p90=None)
    gaps.sort()
    n = len(gaps)
    med = gaps[n // 2] if n % 2 else (gaps[n // 2 - 1] + gaps[n // 2]) / 2
    return dict(n=n, median=round(med, 4), p90=round(gaps[min(n - 1, int(0.9 * n))], 4),
                definition="abs(model - Jupiter mid) over markets with mid 0.05-0.95 and spread <= 0.05")


def apply_floor(rows: list[dict], floor: float | None) -> None:
    """Noise floor: a row is called only when its after-fee gap vs the band at top of book EXCEEDS this refresh's
    median |model - mid| over near-money markets. Below it the row is a 'gap' (inside_band). Re-labels with the perp
    route (spot quotes, taken afterwards for called rows only, may re-label again)."""
    f = 0.0 if floor is None else floor
    for r in rows:
        b = r.get("best")
        if not b:
            continue
        b["noise_floor"] = f
        b["called"] = b["edge_top_band"] > f
        h = r.get("hedge")
        b["label"] = label(b, r["sides"], b["side"], h if h and h.get("round_trip_usd") is not None else None)


TAIL_P = 0.25  # the side the market overprices counts as a tail when the model gives it less than this


def label(best: dict, sides: dict, side: str, chosen_hedge: dict | None) -> str:
    """'edge' only when the price is outside the band after fees. 'fatter_tails' when the side the market overprices is a
    low-probability tail, unless the band-adjusted gap after fees also survives the cheapest hedge. Else 'inside_band'."""
    if not best["called"]:
        return "inside_band"
    other = "NO" if side == "YES" else "YES"
    if sides[other]["p"] < TAIL_P:
        net = (chosen_hedge or {}).get("net_edge")
        return "edge" if net is not None and net > 0 else "fatter_tails"
    return "edge"
