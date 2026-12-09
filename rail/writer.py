"""Writer: reads every venue for every market and writes one snapshot file atomically. Loops or runs once.

    python -m rail.writer --out data/rail.json            # loop, every --every seconds
    python -m rail.writer --out data/rail.json --once
"""
from __future__ import annotations

import argparse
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


def collect(http: V.Http, clock=time.time) -> dict:
    t0 = clock()
    markets = {s: compact(V.read_market(http, s, clock)) for s in V.MARKETS}
    return {"generated_at": clock(), "duration_s": round(clock() - t0, 2), "read_only": True,
            "markets": markets, "rows": [],  # rows: kept for the shared snapshot shape check
            "sizes": list(V.SIZES), "calls": http.calls}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m rail.writer")
    ap.add_argument("--out", default="data/rail.json")
    ap.add_argument("--every", type=float, default=120.0)
    ap.add_argument("--once", action="store_true")
    a = ap.parse_args(argv)
    while True:
        started = time.time()
        try:
            snap = collect(V.Http())
            atomic_write(a.out, snap)
            errs = {s: m["errors"] for s, m in snap["markets"].items() if m["errors"]}
            print(f"wrote {a.out} in {snap['duration_s']}s calls={snap['calls']} errors={errs or 'none'}", flush=True)
        except Exception as e:  # noqa: BLE001  keep looping; the server marks the snapshot stale on its own
            print(f"refresh failed: {e}", file=sys.stderr, flush=True)
        if a.once:
            return 0
        time.sleep(max(5.0, a.every - (time.time() - started)))


if __name__ == "__main__":
    raise SystemExit(main())
