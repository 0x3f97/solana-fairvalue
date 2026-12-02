"""Sanity table: |model - Jupiter mid| across near-money markets, old strike-mapped smile vs standardised moneyness.

    python tools/sanity_table.py <raw dir written by `python -m sfv.writer --save-raw`> <snapshot json of that run>
"""
import json
import os
import statistics
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from sfv import deribit as D  # noqa: E402
from sfv import fairvalue as FV  # noqa: E402
from sfv import jupiter as J  # noqa: E402


MAX_SPREAD = 0.05  # a wider Jupiter spread makes the mid meaningless


def rows(raw, snap, mode):
    now = snap["generated_at"]
    books = json.load(open(os.path.join(raw, "jupiter_books.json")))
    out = []
    for a in ("BTC", "ETH"):
        summ = json.load(open(os.path.join(raw, f"deribit_summary_{a}.json")))
        ix = json.load(open(os.path.join(raw, f"deribit_index_{a}.json")))
        idx, spot = ix["index_price"], ix["binance"]
        if mode == "before":
            surf, _ = D.deribit_surface(summ, now, min_left_s=0)
            surf.iv = surf.iv_fixed_strike
        else:
            surf, _ = D.deribit_surface(summ, now)
        ms, _ = J.terminal_markets(json.load(open(os.path.join(raw, f"jupiter_events_{a}.json"))), a, now)
        for m in ms:
            if m["market_id"] not in books:
                continue
            bk = J.asks(books[m["market_id"]])
            if not bk["YES"] or not bk["yes_bid"]:
                continue
            mid = (bk["yes_bid"] + bk["YES"][0][0]) / 2
            spread = bk["YES"][0][0] - bk["yes_bid"]
            if not 0.05 <= mid <= 0.95 or spread > MAX_SPREAD:
                continue
            t = (m["close_ts"] - now) / D.YEAR
            if mode == "before":
                p = D.model_prob(m["info"], surf, idx, t, idx / spot)[0]
                lo = hi = p
                short = False
            else:
                b = FV.model_band(m["info"], surf, idx, t, idx / spot)
                p, lo, hi, short = b["p"], b["lo"], b["hi"], b["basis"] == "short_horizon"
            out.append(dict(id=m["market_id"], name=f"{m['event_title']} | {m['market_title']}", mid=mid, p=p, lo=lo, hi=hi,
                            gap=abs(p - mid), spread=spread, short=short, hours=t * 8760))
    return out


def pct(xs, q):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(q * len(xs)))]


if __name__ == "__main__":
    raw, snap = sys.argv[1], json.load(open(sys.argv[2]))
    b, a = rows(raw, snap, "before"), rows(raw, snap, "after")
    print(f"near-money markets (Jupiter mid 0.05-0.95, spread <= {MAX_SPREAD:.2f}, book read): {len(a)}")
    print("| set | n | median abs(model-mid) | p90 abs(model-mid) |")
    print("|---|---|---|---|")
    for label, rs in (("before (strike-mapped, 0-day expiry kept)", b), ("after (standardised moneyness, <2 h dropped)", a),
                      ("after, bracketed rows", [r for r in a if not r["short"]]),
                      ("after, short-horizon rows", [r for r in a if r["short"]])):
        if rs:
            print(f"| {label} | {len(rs)} | {statistics.median(r['gap'] for r in rs) * 100:.2f}c | {pct([r['gap'] for r in rs], 0.9) * 100:.2f}c |")
    inside = sum(1 for r in a if r["lo"] <= r["mid"] <= r["hi"])
    print(f"\nafter: Jupiter mid inside the model band for {inside}/{len(a)} markets")
    print("\nlargest abs(model-mid) after the fix:")
    for r in sorted(a, key=lambda r: -r["gap"])[:10]:
        print(f"  {r['id']} {r['name']} ({r['hours']:.0f} h{', short horizon' if r['short'] else ''}): mid {r['mid']:.3f} "
              f"spread {r['spread']:.3f} model {r['p']:.3f} band [{r['lo']:.3f}, {r['hi']:.3f}]")
