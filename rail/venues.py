"""Venue adapters. Each read is keyless and public; nothing here signs or sends a transaction.

Solana venues (routable):
  phoenix   on-chain CLOB. Cost = walk the live order book + taker fee.
  jupiter   oracle-priced pool (JLP). Cost = Jupiter's own quote (open fee incl. price-impact fee + entry vs reference).
              The quote comes from POST /v1/positions/increase with no wallet: it returns a quote and no transaction.
Reference (not routable, shown for comparison):
  hyperliquid  where most wallet perps flow goes today via builder codes. Cost = walk l2Book + taker fee.

Every cost is measured against one reference price per market (median of the three venues' mids), so a venue that fills
"at oracle" but whose oracle sits above the others is not flattered. Jupiter's "mid" is the entry price of a live quote.
"""
from __future__ import annotations

import json
import statistics
import time
import urllib.error
import urllib.request

USER_AGENT = "perps-rail/0.1 (read-only, public data)"

PHOENIX = "https://perp-api.phoenix.trade"
HYPERLIQUID = "https://api.hyperliquid.xyz/info"
JUPITER = "https://perps-api.jup.ag/v1"

# Taker fees (fraction of notional). Phoenix: read live from /v1/view/markets (takerFeeMicro, 350 on 2026-12-09); this is
# the fallback. Hyperliquid: base tier taker (0.045%).
PHOENIX_TAKER = 0.00035
HYPERLIQUID_TAKER = 0.00045
# What a typical wallet adds on Hyperliquid today (Phantom 5 bps; MetaMask / Trust Wallet 10 bps).
HL_WALLET_BUILDER_FEE = 0.0005

USDC = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
MARKETS = {
    # symbol: (Jupiter market mint, mint decimals)
    "SOL": ("So11111111111111111111111111111111111111112", 9),
    "BTC": ("3NZ9JMVBmGAqocybic2c7LQCJScmgsAZ6vQqTDzcqmJh", 8),
    "ETH": ("7vfCXTUXx5WJV5JADk17DUJ4ksgau7utNKj4b963voxs", 8),
}
SIZES = (1_000, 10_000, 100_000, 1_000_000)  # USD notionals quoted every refresh
SIDES = ("long", "short")
QUOTE_LEVERAGE = 5.0  # collateral = notional / 5 for the Jupiter quote (cost does not depend on it to first order)


class Http:
    """Minimal JSON GET/POST with spacing between calls and a couple of retries. Never logs bodies or headers."""

    def __init__(self, spacing: float = 0.25, timeout: float = 20.0, retries: int = 2, sleep=time.sleep):
        self.spacing, self.timeout, self.retries, self.sleep = spacing, timeout, retries, sleep
        self._last = 0.0
        self.calls = 0
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _req(self, url: str, body: dict | None):
        last = None
        for attempt in range(self.retries + 1):
            gap = time.monotonic() - self._last
            if gap < self.spacing:
                self.sleep(self.spacing - gap)
            self._last = time.monotonic()
            self.calls += 1
            data = None if body is None else json.dumps(body).encode()
            req = urllib.request.Request(url, data=data, method="GET" if body is None else "POST",
                                         headers={"user-agent": USER_AGENT, "accept": "application/json",
                                                  "content-type": "application/json"})
            try:
                with self.opener.open(req, timeout=self.timeout) as r:
                    return json.loads(r.read().decode())
            except urllib.error.HTTPError as e:
                msg = e.read().decode(errors="replace")[:200] if e.fp else ""
                last = RuntimeError(f"{url} -> {e.code} {msg}")
                if e.code != 429 and e.code < 500:
                    raise last from None
            except (urllib.error.URLError, TimeoutError, ConnectionError, ValueError) as e:
                last = RuntimeError(f"{url} -> {e}")
            if attempt < self.retries:
                self.sleep(1.5 * (attempt + 1))
        raise last or RuntimeError(url)

    def get(self, url: str):
        return self._req(url, None)

    def post(self, url: str, body: dict):
        return self._req(url, body)


# ---------------------------------------------------------------- order-book venues

def book_from_levels(bids, asks) -> dict:
    b = sorted(((float(p), float(q)) for p, q in bids if float(q) > 0), key=lambda x: -x[0])
    a = sorted(((float(p), float(q)) for p, q in asks if float(q) > 0), key=lambda x: x[0])
    return {"bids": b, "asks": a}


def parse_phoenix(book: dict, stats: dict, read_at: float) -> dict:
    out = book_from_levels(book.get("bids") or [], book.get("asks") or [])
    out.update(venue="phoenix", read_at=read_at, mark=float(stats.get("mark_price") or 0) or None,
               day_volume_usd=float(stats.get("day_volume_usd") or 0) or None,
               funding_per_hour=float(stats.get("current_funding_rate") or 0) / 100.0)
    return out


def parse_hyperliquid(book: dict, ctx: dict | None, read_at: float, coarse: dict | None = None) -> dict:
    lv = book.get("levels") or [[], []]
    out = book_from_levels([[x["px"], x["sz"]] for x in lv[0]], [[x["px"], x["sz"]] for x in lv[1]])
    if coarse:
        cl = coarse.get("levels") or [[], []]
        cb = book_from_levels([[x["px"], x["sz"]] for x in cl[0]], [[x["px"], x["sz"]] for x in cl[1]])
        out["deep"] = cb  # aggregated book: coarser prices, far more depth; used only when the fine book runs out
    ctx = ctx or {}
    out.update(venue="hyperliquid", read_at=read_at,
               day_volume_usd=float(ctx.get("dayNtlVlm") or 0) or None,
               funding_per_hour=float(ctx.get("funding") or 0))
    return out


def mid(book: dict) -> float | None:
    if not book.get("bids") or not book.get("asks"):
        return None
    return (book["bids"][0][0] + book["asks"][0][0]) / 2


def walk(book: dict, side: str, notional: float) -> dict:
    """Market order for `notional` USD. long lifts asks, short hits bids. vwap, filled USD, full flag."""
    levels = book["asks"] if side == "long" else book["bids"]
    left, base, spent = notional, 0.0, 0.0
    for p, q in levels:
        if left <= 1e-9:
            break
        take_usd = min(p * q, left)
        base += take_usd / p
        spent += take_usd
        left -= take_usd
    if base <= 0:
        return {"vwap": None, "filled_usd": 0.0, "full": False}
    return {"vwap": spent / base, "filled_usd": spent, "full": left <= 1e-6}


def book_cost(book: dict, side: str, notional: float, ref: float, taker: float) -> dict:
    w = walk(book, side, notional)
    if not w["full"] and book.get("deep"):
        w = walk(book["deep"], side, notional)
        w["used_deep_book"] = True
    if not w["vwap"]:
        return {"ok": False, "reason": "empty book"}
    sign = 1 if side == "long" else -1
    impact_bps = sign * (w["vwap"] - ref) / ref * 1e4
    out = {"ok": w["full"], "exec_price": w["vwap"], "impact_bps": impact_bps, "fee_bps": taker * 1e4,
           "cost_bps": impact_bps + taker * 1e4, "filled_usd": w["filled_usd"]}
    if not w["full"]:
        out["reason"] = f"book depth only ${w['filled_usd']:,.0f}"
    if w.get("used_deep_book"):
        out["note"] = "priced on the aggregated book"
    return out


# ---------------------------------------------------------------- Jupiter Perps (pool, quoted)

def jupiter_quote_body(symbol: str, side: str, notional: float) -> dict:
    mint, dec = MARKETS[symbol]
    collateral_usd = notional / QUOTE_LEVERAGE
    # Longs must post the market token as collateral; the input is USDC either way (Jupiter swaps it in its quote).
    return {"marketMint": mint, "collateralMint": mint if side == "long" else USDC, "inputMint": USDC,
            "collateralTokenDelta": str(int(collateral_usd * 1e6)), "sizeUsdDelta": str(int(notional * 1e6)),
            "maxSlippageBps": "100", "side": side, "includeSerializedTx": False}


def parse_jupiter_quote(q: dict, side: str, notional: float, ref: float, price: float | None = None) -> dict:
    """Jupiter fills at its oracle price and charges open + price-impact fees. `price` is the oracle price read together
    with the reference; when given it is used instead of the quote's entry price, which was read a few seconds later."""
    quote = q.get("quote") or {}
    if q.get("serializedTxBase64"):
        raise ValueError("Jupiter returned a transaction; the rail only accepts quotes")
    entry = float(price if price else quote["entryPriceUsd"])
    size = float(quote.get("positionSizeUsd") or notional)
    fee_usd = float(quote.get("openFeeUsd") or 0)
    sign = 1 if side == "long" else -1
    impact_bps = sign * (entry - ref) / ref * 1e4
    fee_bps = fee_usd / size * 1e4
    return {"ok": True, "exec_price": entry, "impact_bps": impact_bps, "fee_bps": fee_bps,
            "cost_bps": impact_bps + fee_bps, "filled_usd": size,
            "price_impact_fee_bps": float(quote.get("priceImpactFeeBps") or 0)}


# ---------------------------------------------------------------- collection

def phoenix_taker_fees(http: Http) -> dict:
    """Taker fee per market from Phoenix's own market list (takerFeeMicro is a fraction in millionths: 350 = 3.5 bps)."""
    out = {}
    for m in (http.get(f"{PHOENIX}/v1/view/markets") or {}).get("markets") or []:
        micro = (m.get("fees") or {}).get("takerFeeMicro")
        if m.get("symbol") in MARKETS and micro is not None:
            out[m["symbol"]] = float(micro) / 1e6
    return out


def read_market(http: Http, symbol: str, clock=time.time, prev: dict | None = None, refresh_quotes: bool = True,
                shared: dict | None = None) -> dict:
    """One market's snapshot: books, Jupiter quotes for every size and side, reference price, per-venue errors.

    The three prices that define the reference (Phoenix book, Hyperliquid book, a live Jupiter quote) are read first
    and back to back, so the reference and every venue's basis to it describe one instant (about one second apart).
    Jupiter's price is the entry price of that live quote: /market-stats returns a cached price that sat 4-6 bps away
    from the price Jupiter actually fills at (measured 2026-12-09), so it is used for volume only.

    refresh_quotes=False reuses the per-size Jupiter quotes from `prev` (their fee structure moves slowly) and only
    re-reads prices; `shared` carries per-cycle reads every market uses (Hyperliquid meta, Phoenix fee schedule).
    """
    shared = shared if shared is not None else {}
    errors: dict[str, str] = {}
    out: dict = {"symbol": symbol, "venues": {}, "errors": errors}
    mint = MARKETS[symbol][0]
    raw: dict = {}
    for key, fn in (("phoenix_book", lambda: http.get(f"{PHOENIX}/v1/view/orderbook/{symbol}")),
                    ("hl_book", lambda: http.post(HYPERLIQUID, {"type": "l2Book", "coin": symbol})),
                    ("jup_quote", lambda: http.post(f"{JUPITER}/positions/increase",
                                                    jupiter_quote_body(symbol, "long", SIZES[0])))):
        try:
            raw[key] = (fn(), clock())
        except Exception as e:  # noqa: BLE001  one venue down must not take the market down
            errors[key.split("_")[0].replace("hl", "hyperliquid").replace("jup", "jupiter")] = str(e)[:200]

    mids = {}
    if "phoenix_book" in raw:
        try:
            ph = parse_phoenix(raw["phoenix_book"][0], http.get(f"{PHOENIX}/v1/market/{symbol}/stats/latest"),
                               raw["phoenix_book"][1])
            fees = shared.get("phoenix_taker") or {}
            ph["taker_fee"] = fees.get(symbol, PHOENIX_TAKER)
            ph["taker_fee_source"] = "phoenix /v1/view/markets" if symbol in fees else "default (fee list unavailable)"
            out["venues"]["phoenix"] = ph
            mids["phoenix"] = mid(ph)
        except Exception as e:  # noqa: BLE001
            errors["phoenix"] = str(e)[:200]
    if "hl_book" in raw:
        try:
            coarse = http.post(HYPERLIQUID, {"type": "l2Book", "coin": symbol, "nSigFigs": 3})
            if "hl_meta" not in shared:
                shared["hl_meta"] = http.post(HYPERLIQUID, {"type": "metaAndAssetCtxs"})
            meta = shared["hl_meta"]
            names = [a["name"] for a in meta[0]["universe"]]
            ctx = meta[1][names.index(symbol)] if symbol in names else None
            hl = parse_hyperliquid(raw["hl_book"][0], ctx, raw["hl_book"][1], coarse)
            hl["taker_fee"] = HYPERLIQUID_TAKER
            out["venues"]["hyperliquid"] = hl
            mids["hyperliquid"] = mid(hl)
        except Exception as e:  # noqa: BLE001
            errors["hyperliquid"] = str(e)[:200]
    if "jup_quote" in raw:
        try:
            q, t = raw["jup_quote"]
            if q.get("serializedTxBase64"):
                raise ValueError("Jupiter returned a transaction; the rail only accepts quotes")
            price = float(q["quote"]["entryPriceUsd"])
            pv = ((prev or {}).get("venues") or {}).get("jupiter") or {}
            jup = {"venue": "jupiter", "read_at": t, "price": price, "price_source": "live quote entry price",
                   "day_volume_usd": pv.get("day_volume_usd"), "open_fee_bps": pv.get("open_fee_bps"),
                   "borrow_per_hour": pv.get("borrow_per_hour"),
                   "raw_quotes": {} if refresh_quotes else dict(pv.get("raw_quotes") or {}),
                   "quotes_read_at": t if refresh_quotes else pv.get("quotes_read_at")}
            if refresh_quotes:
                st = http.get(f"{JUPITER}/market-stats?mint={mint}")
                pool = http.get(f"{JUPITER}/pool-info?mint={mint}")
                jup.update(day_volume_usd=float(st.get("volume") or 0) or None,
                           open_fee_bps=float(pool.get("openFeePercent") or 0) * 100,
                           borrow_per_hour={"long": float(pool.get("longBorrowRatePercent") or 0) / 100,
                                            "short": float(pool.get("shortBorrowRatePercent") or 0) / 100})
                jup["raw_quotes"][f"long:{SIZES[0]}"] = _keep_quote(q)
            out["venues"]["jupiter"] = jup
            mids["jupiter"] = price
        except Exception as e:  # noqa: BLE001
            errors["jupiter"] = str(e)[:200]

    good = [m for m in mids.values() if m]
    if not good:
        out["ref"] = None
        return out
    out["ref"] = statistics.median(good)
    out["mids"] = mids

    if "jupiter" in out["venues"] and refresh_quotes:
        for side in SIDES:
            for n in SIZES:
                if f"{side}:{n}" in out["venues"]["jupiter"]["raw_quotes"]:
                    continue
                try:
                    q = http.post(f"{JUPITER}/positions/increase", jupiter_quote_body(symbol, side, n))
                    if q.get("serializedTxBase64"):
                        raise ValueError("Jupiter returned a transaction; the rail only accepts quotes")
                    out["venues"]["jupiter"]["raw_quotes"][f"{side}:{n}"] = _keep_quote(q)
                except Exception as e:  # noqa: BLE001
                    errors[f"jupiter:{side}:{n}"] = str(e)[:200]
    return out


def _keep_quote(q: dict) -> dict:
    return {k: (q.get("quote") or {}).get(k) for k in
            ("entryPriceUsd", "openFeeUsd", "positionSizeUsd", "priceImpactFeeBps", "priceImpactFeeUsd")}
