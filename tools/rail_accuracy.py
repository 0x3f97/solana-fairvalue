"""Rail quotes vs live executable prices, written independently of rail/ (own book walk, own Jupiter quote call).

    python3 tools/rail_accuracy.py https://rail.ftkai.io 2 /tmp/rail_accuracy.json

For 3 markets x 2 sides x 4 sizes ($1k, $5k, $25k, $250k; $5k and $25k are interpolated by the Rail) it asks the
Rail for a route with builder_bps=0, then immediately walks the live Phoenix and Hyperliquid books and asks Jupiter for
a quote at that exact size. Reports, per venue, the error of the Rail's execution price and of its cost in bps vs the
reference (same median-of-mids method), and how often the Rail's venue choice matches the live cheapest venue.
Read-only public endpoints; Jupiter quotes are walletless with includeSerializedTx=false.
"""
import json, sys, time, statistics, urllib.request
BASE = sys.argv[1]; ROUNDS = int(sys.argv[2]); OUT = sys.argv[3]
MINTS = {"SOL": ("So11111111111111111111111111111111111111112", 9), "BTC": ("3NZ9JMVBmGAqocybic2c7LQCJScmgsAZ6vQqTDzcqmJh", 8),
         "ETH": ("7vfCXTUXx5WJV5JADk17DUJ4ksgau7utNKj4b963voxs", 8)}
USDC = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
SIZES = [1000, 5000, 25000, 250000]
def req(url, body=None):
    r = urllib.request.Request(url, data=None if body is None else json.dumps(body).encode(), method="GET" if body is None else "POST",
                               headers={"content-type": "application/json", "user-agent": "rail-correctness/1"})
    with urllib.request.urlopen(r, timeout=20) as f: return json.loads(f.read())
def walk(levels, usd):
    left, base, spent = usd, 0.0, 0.0
    for p, q in levels:
        if left <= 1e-9: break
        t = min(p*q, left); base += t/p; spent += t; left -= t
    return (spent/base if base else None), left <= 1e-6
def live_books(sym):
    ph = req(f"https://perp-api.phoenix.trade/v1/view/orderbook/{sym}")
    hl = req("https://api.hyperliquid.xyz/info", {"type": "l2Book", "coin": sym})
    hlc = req("https://api.hyperliquid.xyz/info", {"type": "l2Book", "coin": sym, "nSigFigs": 3})
    st = req(f"https://perps-api.jup.ag/v1/market-stats?mint={MINTS[sym][0]}")
    f = lambda lv: [(float(p), float(q)) for p, q in lv if float(q) > 0]
    pb = {"bids": sorted(f(ph["bids"]), key=lambda x: -x[0]), "asks": sorted(f(ph["asks"]), key=lambda x: x[0])}
    h = lambda L: [(float(x["px"]), float(x["sz"])) for x in L]
    hb = {"bids": h(hl["levels"][0]), "asks": h(hl["levels"][1])}
    hc = {"bids": h(hlc["levels"][0]), "asks": h(hlc["levels"][1])}
    mids = [(pb["bids"][0][0]+pb["asks"][0][0])/2, (hb["bids"][0][0]+hb["asks"][0][0])/2, float(st["price"])]
    return pb, hb, hc, statistics.median(mids), float(st["price"])
def jup_quote(sym, side, n):
    mint = MINTS[sym][0]
    q = req("https://perps-api.jup.ag/v1/positions/increase", {"marketMint": mint, "collateralMint": mint if side == "long" else USDC,
        "inputMint": USDC, "collateralTokenDelta": str(int(n/5*1e6)), "sizeUsdDelta": str(int(n*1e6)), "maxSlippageBps": "100",
        "side": side, "includeSerializedTx": False})
    assert not q.get("serializedTxBase64")
    qq = q["quote"]; return float(qq["entryPriceUsd"]), float(qq["openFeeUsd"]) / float(qq["positionSizeUsd"]) * 1e4
rows = []
for rnd in range(ROUNDS):
    for sym in MINTS:
        for side in ("long", "short"):
            for n in SIZES:
                r = req(f"{BASE}/v1/rail/route?market={sym}&side={side}&notional={n}&builder_bps=0")
                rt = r["route"]; age = r["age_seconds"]
                pb, hb, hc, ref, jpx = live_books(sym)
                sg = 1 if side == "long" else -1
                lv = lambda b: b["asks"] if side == "long" else b["bids"]
                live = {}
                vw, full = walk(lv(pb), n); live["phoenix"] = (vw, full, 3.5)
                vw, full = walk(lv(hb), n)
                if not full: vw, full = walk(lv(hc), n)
                live["hyperliquid"] = (vw, full, 4.5)
                je, jf = jup_quote(sym, side, n); live["jupiter"] = (je, True, jf)
                for v in rt["venues"]:
                    L = live[v["venue"]]
                    if not v.get("ok") or not L[0] or not L[1]:
                        rows.append({"sym": sym, "side": side, "n": n, "venue": v["venue"], "skip": v.get("reason") or "live not full"}); continue
                    live_cost = sg * (L[0] - ref) / ref * 1e4 + L[2]
                    rows.append({"sym": sym, "side": side, "n": n, "venue": v["venue"], "age": age,
                                 "rail_px": v["exec_price"], "live_px": L[0], "px_err_bps": round(sg*(L[0]-v["exec_price"])/v["exec_price"]*1e4, 3),
                                 "rail_cost": v["cost_bps"], "live_cost": round(live_cost, 3), "cost_err_bps": round(live_cost - v["cost_bps"], 3),
                                 "rail_fee": v["fee_bps"], "live_fee": round(L[2], 3)})
                # routing decision check
                ok = [x for x in rows[-3:] if "cost_err_bps" in x and x["venue"] != "hyperliquid"]
                if len(ok) == 2:
                    rail_best = min(ok, key=lambda x: x["rail_cost"])["venue"]; live_best = min(ok, key=lambda x: x["live_cost"])["venue"]
                    rows[-1]["decision"] = {"rail": rail_best, "live": live_best, "regret_bps": round(min(ok, key=lambda x: x["rail_cost"])["live_cost"] - min(x["live_cost"] for x in ok), 3)}
    if rnd < ROUNDS - 1: time.sleep(45)
json.dump(rows, open(OUT, "w"), indent=1)
def summ(key, filt):
    xs = sorted(abs(x[key]) for x in rows if key in x and filt(x))
    if not xs: return None
    return {"n": len(xs), "p50": round(xs[len(xs)//2], 2), "p90": round(xs[int(len(xs)*.9)], 2), "max": round(xs[-1], 2)}
for v in ("phoenix", "jupiter", "hyperliquid"):
    print(v, "px_err", summ("px_err_bps", lambda x: x["venue"] == v), "cost_err", summ("cost_err_bps", lambda x: x["venue"] == v),
          "fee_err", summ("live_fee", lambda x: False))
fe = [abs(x["live_fee"]-x["rail_fee"]) for x in rows if "live_fee" in x and x["venue"] == "jupiter"]
print("jupiter fee abs err bps p50/max", round(sorted(fe)[len(fe)//2], 3), round(max(fe), 3))
d = [x["decision"] for x in rows if "decision" in x]
print("decisions", len(d), "agree", sum(x["rail"] == x["live"] for x in d), "max regret bps", max((x["regret_bps"] for x in d), default=0))
print("skips", [ (x["sym"],x["side"],x["n"],x["venue"],x["skip"]) for x in rows if "skip" in x])
print("ages", sorted({x["age"] for x in rows if "age" in x}))
