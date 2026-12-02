"""Jupiter Prediction (Solana) adapter: BTC/ETH price-target events and per-market order books. Keyless, read-only.

Keyless limit is 0.5 requests/s and US / South Korea IPs are blocked, so the writer must run elsewhere. All calls go
through one Client with >= 2.5 s spacing (0.4 req/s) and Retry-After back-off on 429.
"""
from __future__ import annotations

import time

from . import deribit as D

BASE = "https://api.jup.ag/prediction/v1"
SPACING_S = 2.5
SUBCATEGORY = {"BTC": "btc", "ETH": "eth"}
PAGE = 50
MAX_PAGES = 20


def list_events(http, asset: str) -> list[dict]:
    """Every open Polymarket-backed crypto event of the asset's subcategory, with markets inline."""
    out, start = [], 0
    for _ in range(MAX_PAGES):
        d = http.get(f"{BASE}/events", dict(provider="polymarket", category="crypto", subcategory=SUBCATEGORY[asset],
                                            includeMarkets="true", start=start, end=start + PAGE))
        data = d.get("data") or []
        out += data
        pg = d.get("pagination") or {}
        if not data or not pg.get("hasNext", len(data) == PAGE):
            break
        start += PAGE
    return out


def terminal_markets(events: list[dict], asset: str, now: float) -> tuple[list[dict], dict]:
    """(model-ready terminal markets, counts of what was skipped and why). Touch markets are counted, not priced."""
    word = D.WORDS[asset]
    rows, skipped = [], {"touch": 0, "not_open": 0, "closed_or_past": 0, "unparsed": 0}
    for e in events:
        slug = (e.get("metadata") or {}).get("slug") or ""
        title = (e.get("metadata") or {}).get("title") or ""
        if not slug.startswith((f"{word}-above-on-", f"{word}-price-on-", f"what-price-will-{word}-hit-",
                                f"when-will-{word}-hit-")):
            continue
        for m in e.get("markets") or []:
            if m.get("status") != "open":
                skipped["not_open"] += 1
                continue
            try:
                info = D.parse_market(slug, title, dict(groupItemTitle=m.get("title")))
            except (ValueError, AttributeError):
                info = None
            if not info:
                skipped["unparsed"] += 1
                continue
            if info["kind"].startswith("touch"):
                skipped["touch"] += 1
                continue
            close = float(m.get("closeTime") or 0)
            if close <= now:
                skipped["closed_or_past"] += 1
                continue
            pr = m.get("pricing") or {}
            rows.append(dict(asset=asset, event_id=e.get("eventId"), event_slug=slug, event_title=title,
                             market_id=m["marketId"], market_title=m.get("title"), info=info, close_ts=close,
                             condition_id=m.get("conditionId"),
                             listed=dict(buy_yes=_usd(pr.get("buyYesPriceUsd")), sell_yes=_usd(pr.get("sellYesPriceUsd")),
                                         buy_no=_usd(pr.get("buyNoPriceUsd")), sell_no=_usd(pr.get("sellNoPriceUsd")))))
    return rows, skipped


def _usd(micro) -> float | None:
    return None if micro is None else float(micro) / 1e6


def orderbook(http, market_id: str) -> dict:
    """Raw /orderbook/{marketId}: bid ladders per side, {"yes": [[cents, contracts]], "no": [...], "yes_dollars": ...}."""
    return http.get(f"{BASE}/orderbook/{market_id}")


def _ladder(raw: dict, side: str) -> list[tuple[float, float]]:
    """Bids for one side as [(price in USD, contracts)], best (highest) first. Prefers the *_dollars ladder."""
    lv = raw.get(f"{side}_dollars")
    if lv:
        out = [(float(p), float(q)) for p, q in lv]
    else:
        out = [(float(p) / 100.0, float(q)) for p, q in raw.get(side) or []]
    return sorted((x for x in out if x[1] > 0), key=lambda x: -x[0])


def asks(raw: dict) -> dict:
    """Buyable ladders. Buying YES at a lifts a NO bid at 1 - a (and vice versa). Best (cheapest) first."""
    yes_bids, no_bids = _ladder(raw, "yes"), _ladder(raw, "no")
    return dict(
        YES=[(round(1.0 - p, 6), q) for p, q in no_bids],
        NO=[(round(1.0 - p, 6), q) for p, q in yes_bids],
        yes_bid=yes_bids[0][0] if yes_bids else None,
        no_bid=no_bids[0][0] if no_bids else None,
    )


def priority(m: dict, now: float) -> float | None:
    """Crawl priority (lower = earlier and re-read more): near-the-money and soon-to-close first."""
    b, sl = m["listed"]["buy_yes"], m["listed"]["sell_yes"]
    vals = [v for v in (b, sl) if v is not None]
    if not vals:
        return None
    mid = sum(vals) / len(vals)
    hours = max(0.0, (m["close_ts"] - now) / 3600)
    return abs(mid - 0.5) * 2 + min(hours, 168.0) / 168.0


def fetch_books(http, markets: list[dict], band: tuple[float, float], max_books: int, deadline: float | None = None,
                clock=time.time, errors: list | None = None, reread: int = 0, now: float | None = None) -> dict:
    """Order books for markets whose listed YES price is inside `band`, in priority order (near-money, soon-to-close
    first), at most max_books; then, while time is left before `deadline`, the `reread` highest-priority books again
    (the later read replaces the earlier one). Returns {market_id: {"raw", "read_at", "reads"}}; markets left out (or
    failed, see `errors`) are missing."""
    lo, hi = band
    now = clock() if now is None else now

    def mid(m):
        b, s_ = m["listed"]["buy_yes"], m["listed"]["sell_yes"]
        vals = [v for v in (b, s_) if v is not None]
        return sum(vals) / len(vals) if vals else None

    cand = [m for m in markets if mid(m) is not None and lo <= mid(m) <= hi]
    cand.sort(key=lambda m: priority(m, now))
    order = cand[:max_books] + cand[:min(reread, len(cand))]
    out = {}
    for m in order:
        if deadline is not None and clock() > deadline:
            break
        try:
            raw = orderbook(http, m["market_id"])
        except Exception as e:  # noqa: BLE001  one bad book must not drop the others
            if errors is not None:
                errors.append(f"jupiter book {m['market_id']}: {e!r}"[:300])
            continue
        prev = out.get(m["market_id"])
        out[m["market_id"]] = dict(raw=raw, read_at=clock(), reads=(prev["reads"] + 1) if prev else 1)
    return out


# ---------------------------------------------------------------- swap quotes (spot hedge cost)

SWAP_QUOTE = "https://api.jup.ag/swap/v1/quote"
USDC = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
HEDGE_TOKENS = {"BTC": ("cbbtcf3aa214zXHbiAZQwf4122FBYbraNdFqgw4iMij", 8),   # cbBTC
                "ETH": ("7vfCXTUXx5WJV5JADk17DUJ4ksgau7utNKj4b963voxs", 8)}  # WETH (Wormhole)
MIN_BUCKET = {"BTC": 0.01, "ETH": 0.25}


def qty_bucket(asset: str, qty: float) -> float:
    """Round a hedge size UP to a power-of-two bucket so one quote serves several rows (conservative)."""
    b = MIN_BUCKET[asset]
    while b < qty:
        b *= 2
    return b


def swap_quote(http, asset: str, direction: str, qty: float, price_hint: float, clock=time.time) -> dict:
    """Keyless Jupiter swap quote for selling (token -> USDC) or buying (USDC -> token) qty of the hedge token.
    Returns {impact_pct, exec_price, qty_quoted, direction, read_at, route}. Read-only: a quote, never a swap."""
    mint, dec = HEDGE_TOKENS[asset]
    if direction == "sell":
        params = dict(inputMint=mint, outputMint=USDC, amount=int(round(qty * 10 ** dec)), slippageBps=50)
    else:
        params = dict(inputMint=USDC, outputMint=mint, amount=int(round(qty * price_hint * 1e6)), slippageBps=50)
    d = http.get(SWAP_QUOTE, params)
    ina, outa = float(d["inAmount"]), float(d["outAmount"])
    if direction == "sell":
        tok, usd = ina / 10 ** dec, outa / 1e6
    else:
        usd, tok = ina / 1e6, outa / 10 ** dec
    labels = sorted({(r.get("swapInfo") or {}).get("label") for r in d.get("routePlan") or []} - {None})
    return dict(impact_pct=float(d.get("priceImpactPct") or 0.0), exec_price=usd / tok, qty_quoted=tok,
                direction=direction, read_at=clock(), route=", ".join(labels),
                synthetic=bool(d.get("_synthetic")) or not d.get("routePlan"))
