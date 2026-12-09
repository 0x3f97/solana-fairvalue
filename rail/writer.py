"""Writer: reads every venue for every market and writes one snapshot file atomically. Loops or runs once.

    python -m rail.writer --out data/rail.json            # prices every --every s, Jupiter size quotes every --quotes-every s
    python -m rail.writer --out data/rail.json --once

Per cycle: 3 markets x (Phoenix book + stats, Hyperliquid book + aggregated book, one Jupiter quote) + 1 Hyperliquid meta
= 16 public reads. Every --quotes-every seconds it also re-reads the Phoenix fee list, Jupiter stats/pool and the 8
per-size Jupiter quotes per market (+31 reads).
"""
from __future__ import annotations

import argparse
import json
import sys
import time

from sfv.snapshot import atomic_write

from . import venues as V

KEEP_USD = 3_000_000  # book levels kept per side (cumulative notional), enough to route the largest demo size


def trim(levels: list, keep_usd: float = KEEP_USD) -> list:
    out, cum = [], 0.0
    for p, q in levels:
        out.append([p, q])
        cum += p * q
        if cum >= keep_usd:
            break
    return out


def compact(m: dict) -> dict:
    for v in m["venues"].values():
        for k in ("bids", "asks"):
            if k in v:
                v[k] = trim(v[k])
        if "deep" in v:
            v["deep"] = {k: trim(v["deep"][k]) for k in ("bids", "asks")}
    return m


def collect(http: V.Http, clock=time.time, prev: dict | None = None, refresh_quotes: bool = True) -> dict:
    t0 = clock()
    shared: dict = {}
    prev_markets = (prev or {}).get("markets") or {}
    if refresh_quotes or not prev:
        refresh_quotes = True
        try:
            shared["phoenix_taker"] = V.phoenix_taker_fees(http)
        except Exception:  # noqa: BLE001  fall back to the documented fee
            shared["phoenix_taker"] = {}
    else:
        shared["phoenix_taker"] = {s: (m.get("venues", {}).get("phoenix") or {}).get("taker_fee")
                                   for s, m in prev_markets.items()
                                   if (m.get("venues", {}).get("phoenix") or {}).get("taker_fee")}
    markets = {s: compact(V.read_market(http, s, clock, prev=prev_markets.get(s), refresh_quotes=refresh_quotes,
                                        shared=shared)) for s in V.MARKETS}
    return {"generated_at": clock(), "duration_s": round(clock() - t0, 2), "read_only": True,
            "markets": markets, "rows": [],  # rows: kept for the shared snapshot shape check
            "sizes": list(V.SIZES), "calls": http.calls, "quotes_refreshed": refresh_quotes}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m rail.writer")
    ap.add_argument("--out", default="data/rail.json")
    ap.add_argument("--every", type=float, default=20.0)
    ap.add_argument("--quotes-every", type=float, default=120.0)
    ap.add_argument("--once", action="store_true")
    a = ap.parse_args(argv)
    prev, quotes_at = None, 0.0
    while True:
        started = time.time()
        try:
            due = prev is None or started - quotes_at >= a.quotes_every
            snap = collect(V.Http(), prev=prev, refresh_quotes=due)
            atomic_write(a.out, snap)
            prev = snap
            if due:
                quotes_at = started
            errs = {s: m["errors"] for s, m in snap["markets"].items() if m["errors"]}
            print(json.dumps({"event": "snapshot", "duration_s": snap["duration_s"], "calls": snap["calls"],
                              "quotes_refreshed": due, "errors": errs or None}), flush=True)
        except Exception as e:  # noqa: BLE001  keep looping; the server marks the snapshot stale on its own
            print(json.dumps({"event": "refresh_failed", "error": str(e)[:300]}), file=sys.stderr, flush=True)
        if a.once:
            return 0
        time.sleep(max(5.0, a.every - (time.time() - started)))


if __name__ == "__main__":
    raise SystemExit(main())
