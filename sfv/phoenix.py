"""Phoenix perps (Solana) adapter: order book, mark price and funding. Keyless REST, read-only."""
from __future__ import annotations

BASE = "https://perp-api.phoenix.trade"
TAKER_FEE = 0.00035  # 3.5 bps, Phoenix docs fee schedule


def read(http, symbol: str, clock) -> dict:
    """{symbol, bids, asks, mark, funding_rate_per_hour (fraction), read_at}. Books are [[price, base size]]."""
    book = http.get(f"{BASE}/v1/view/orderbook/{symbol}")
    stats = http.get(f"{BASE}/v1/market/{symbol}/stats/latest")
    return parse(book, stats, clock())


def parse(book: dict, stats: dict, read_at: float) -> dict:
    bids = sorted(((float(p), float(q)) for p, q in book.get("bids") or [] if float(q) > 0), key=lambda x: -x[0])
    asks = sorted(((float(p), float(q)) for p, q in book.get("asks") or [] if float(q) > 0), key=lambda x: x[0])
    # current_funding_rate is in percent per hour (x 8760 = annualized_funding_rate, also percent).
    # Positive funding: longs pay shorts.
    rate_pct_h = float(stats.get("current_funding_rate") or 0.0)
    return dict(symbol=book.get("symbol") or stats.get("symbol"), slot=book.get("slot"), bids=bids, asks=asks,
                mark=float(stats.get("mark_price")), oracle=float(stats.get("oracle_price") or 0) or None,
                funding_rate_per_hour=rate_pct_h / 100.0, read_at=read_at)


def mid(ph: dict) -> float:
    return (ph["bids"][0][0] + ph["asks"][0][0]) / 2


def spread_bps(ph: dict) -> float:
    return (ph["asks"][0][0] - ph["bids"][0][0]) / mid(ph) * 1e4


def walk(ph: dict, side: str, qty: float) -> dict:
    """Market order for qty base units. side 'buy' lifts asks, 'sell' hits bids.
    Returns vwap, slippage vs mid in USD (always >= 0 cost), filled qty, levels used and full flag."""
    levels = ph["asks"] if side == "buy" else ph["bids"]
    m = mid(ph)
    left, notional, used = qty, 0.0, []
    for p, q in levels:
        if left <= 1e-12:
            break
        take = min(q, left)
        notional += take * p
        left -= take
        used.append([p, q])
    filled = qty - left
    if filled <= 0:
        return dict(vwap=None, slippage_usd=None, filled=0.0, full=False, levels=[])
    vwap = notional / filled
    slip = (vwap - m) * filled if side == "buy" else (m - vwap) * filled
    return dict(vwap=vwap, slippage_usd=slip, filled=filled, full=left <= 1e-9, levels=used)
