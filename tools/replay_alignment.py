"""Replay one saved refresh with and without time alignment.

    python tools/replay_alignment.py <raw dir written by `python -m sfv.writer --save-raw`> <snapshot json of that run>

Rebuilds every row from the raw responses (Jupiter books, Deribit, Phoenix, CoinGecko pools, Binance 1 s klines) using
the per-row Jupiter read times and the Deribit read time recorded in the snapshot. 'before' = no alignment (all rows
priced at the Deribit-read spot), 'after' = each row priced at the spot of its own Jupiter read. Labels use the perp
route only (swap quotes are not replayed). Prints |model - mid| over near-money markets and the label counts.
"""
import collections
import json
import os
import statistics
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from sfv import coingecko as CG  # noqa: E402
from sfv import deribit as D  # noqa: E402
from sfv import fairvalue as FV  # noqa: E402
from sfv import jupiter as J  # noqa: E402
from sfv import phoenix as P  # noqa: E402
from sfv.writer import spot_shift  # noqa: E402

MAX_SPREAD = 0.05


def load(raw, name):
    with open(os.path.join(raw, name)) as f:
        return json.load(f)


def replay(raw, snap, align):
    now = snap["generated_at"]
    read = {r["market_id"]: r["read_at"]["jupiter"] for r in snap["rows"]}
    books = load(raw, "jupiter_books.json")
    pools = CG.parse_pools(load(raw, "coingecko_pools.json")) if os.path.exists(os.path.join(raw, "coingecko_pools.json")) else {}
    rows = []
    for a in ("BTC", "ETH"):
        ix = load(raw, f"deribit_index_{a}.json")
        surf, _ = D.deribit_surface(load(raw, f"deribit_summary_{a}.json"), now)
        ph = P.parse(load(raw, f"phoenix_orderbook_{a}.json"), load(raw, f"phoenix_stats_{a}.json"), now)
        kl = [[int(x[0]) // 1000, float(x[4])] if isinstance(x[0], (int, float)) and x[0] > 1e11 else x
              for x in load(raw, f"binance_klines_1s_{a}.json")]
        t_der = snap["sources"]["deribit"][a]["read_at"]
        ms, _ = J.terminal_markets(load(raw, f"jupiter_events_{a}.json"), a, now)
        for m in ms:
            if m["market_id"] not in books or m["market_id"] not in read:
                continue
            shift = spot_shift(kl, read[m["market_id"]], t_der) if align else None
            r = FV.price_row(m, J.asks(books[m["market_id"]]), surf, ix["index_price"], ix["binance"],
                             ix["index_price"] / ix["binance"], ph, now, {}, pools=pools.get(a), shift=shift or 1.0)
            rows.append(r)
    return rows


def summary(rows):
    gaps = []
    for r in rows:
        b = r["book"]
        if not b or b["yes_bid"] is None or b["yes_ask"] is None:
            continue
        mid = (b["yes_bid"] + b["yes_ask"]) / 2
        if 0.05 <= mid <= 0.95 and b["yes_ask"] - b["yes_bid"] <= MAX_SPREAD:
            gaps.append(abs(r["p_model"] - mid))
    gaps.sort()
    labels = collections.Counter((r.get("best") or {}).get("label") for r in rows if r.get("best"))
    return dict(n=len(gaps), median=statistics.median(gaps), p90=gaps[min(len(gaps) - 1, int(0.9 * len(gaps)))], labels=labels)


if __name__ == "__main__":
    raw, snap = sys.argv[1], json.load(open(sys.argv[2]))
    b, a = summary(replay(raw, snap, False)), summary(replay(raw, snap, True))
    shifts = [r["underlying_shift_bps"] for r in replay(raw, snap, True)]
    print(f"snapshot {snap['generated_at']}; per-row underlying shift (bps): min {min(shifts):.1f}, "
          f"median {statistics.median(shifts):.1f}, max {max(shifts):.1f}")
    print("| | near-money n | median abs(model-mid) | p90 | edge | fatter tails | inside band |")
    print("|---|---|---|---|---|---|---|")
    for name, s in (("before (no alignment)", b), ("after (aligned to Jupiter read time)", a)):
        print(f"| {name} | {s['n']} | {s['median'] * 100:.2f}c | {s['p90'] * 100:.2f}c | {s['labels']['edge']} | "
              f"{s['labels']['fatter_tails']} | {s['labels']['inside_band']} |")
