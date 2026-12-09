"""Perps Rail: routing math, Jupiter quote handling, split search, policy gate and the HTTP layer. No network."""
from __future__ import annotations

import json
import os

import pytest

from rail import router as R
from rail import server as S
from rail import venues as V

NOW = 1_800_000_000.0


def jq(entry: float, fee_usd: float, size: float) -> dict:
    return {"entryPriceUsd": str(entry), "openFeeUsd": str(fee_usd), "positionSizeUsd": str(size),
            "priceImpactFeeBps": "0", "priceImpactFeeUsd": "0"}


def snapshot(jup_price: float = 100.0, jup_fee_bps=lambda n: 6 + n / 100_000) -> dict:
    """Ref 100. Phoenix: tight top, thin book. Hyperliquid: deep. Jupiter: oracle price, fee grows with size."""
    phoenix = {"venue": "phoenix", "read_at": NOW - 5,
               "bids": [[99.99, 100.0], [99.9, 1000.0], [99.0, 100000.0]],
               "asks": [[100.01, 100.0], [100.1, 1000.0], [101.0, 100000.0]]}
    hl = {"venue": "hyperliquid", "read_at": NOW - 5,
          "bids": [[99.995, 100000.0]], "asks": [[100.005, 100000.0]]}
    quotes = {f"{s}:{n}": jq(jup_price, jup_fee_bps(n) / 1e4 * n, n) for s in V.SIDES for n in V.SIZES}
    jup = {"venue": "jupiter", "read_at": NOW - 5, "price": jup_price, "raw_quotes": quotes}
    return {"generated_at": NOW - 5, "rows": [],
            "markets": {"SOL": {"symbol": "SOL", "ref": 100.0, "mids": {}, "errors": {},
                                "venues": {"phoenix": phoenix, "hyperliquid": hl, "jupiter": jup}}}}


# ---------------------------------------------------------------- venue math

def test_walk_buys_through_levels_and_reports_partial_fill():
    book = V.book_from_levels([["99", "1"]], [["100", "1"], ["101", "1"]])
    w = V.walk(book, "long", 150.5)
    assert w["full"] and w["vwap"] == pytest.approx(150.5 / (1 + 50.5 / 101))
    w = V.walk(book, "long", 1000)
    assert not w["full"] and w["filled_usd"] == pytest.approx(201)


def test_book_cost_is_against_the_common_reference_and_adds_taker_fee():
    book = {"bids": [(100.2, 10.0)], "asks": [(100.3, 10.0)]}
    c = V.book_cost(book, "short", 100, ref=100.0, taker=0.00035)
    # selling at 100.2 when the reference is 100 is a 20 bps price improvement, minus the 3.5 bps fee
    assert c["impact_bps"] == pytest.approx(-20) and c["cost_bps"] == pytest.approx(-16.5)


def test_book_cost_falls_back_to_deep_book_then_reports_depth():
    book = {"bids": [(99.9, 1.0)], "asks": [(100.1, 1.0)], "deep": {"bids": [(99.0, 1e6)], "asks": [(101.0, 1e6)]}}
    c = V.book_cost(book, "long", 10_000, 100.0, 0)
    assert c["ok"] and c["note"] == "priced on the aggregated book" and c["impact_bps"] == pytest.approx(100)
    c = V.book_cost({"bids": [(99.9, 1.0)], "asks": [(100.1, 1.0)]}, "long", 10_000, 100.0, 0)
    assert not c["ok"] and "depth" in c["reason"]


def test_jupiter_quote_body_never_asks_for_a_transaction():
    b = V.jupiter_quote_body("SOL", "long", 10_000)
    assert b["includeSerializedTx"] is False and "walletAddress" not in b
    assert b["collateralMint"] == V.MARKETS["SOL"][0]  # longs post the market token
    assert V.jupiter_quote_body("BTC", "short", 10_000)["collateralMint"] == V.USDC
    assert b["sizeUsdDelta"] == str(10_000 * 10**6)


def test_jupiter_quote_with_a_transaction_is_rejected():
    with pytest.raises(ValueError):
        V.parse_jupiter_quote({"quote": jq(100, 6, 1000), "serializedTxBase64": "AAAA"}, "long", 1000, 100.0)


def test_jupiter_cost_uses_oracle_basis_plus_fees():
    c = V.parse_jupiter_quote({"quote": jq(100.5, 6, 10_000)}, "long", 10_000, ref=100.0, price=99.9)
    # price read with the reference (99.9) wins over the later quote entry (100.5): -10 bps basis + 6 bps fee
    assert c["impact_bps"] == pytest.approx(-10) and c["cost_bps"] == pytest.approx(-4)


# ---------------------------------------------------------------- router

def test_jupiter_cost_interpolates_between_quoted_sizes_and_refuses_above_largest():
    s = snapshot()
    m = s["markets"]["SOL"]
    lo, hi = R.jupiter_cost(m, "long", 10_000)["fee_bps"], R.jupiter_cost(m, "long", 100_000)["fee_bps"]
    mid = R.jupiter_cost(m, "long", 55_000)["fee_bps"]
    assert lo < mid < hi and mid == pytest.approx((lo + hi) / 2)
    assert not R.jupiter_cost(m, "long", 2_000_000)["ok"]


def test_small_order_goes_to_phoenix_top_of_book():
    r = R.route(snapshot(), "SOL", "long", 5_000, builder_bps=5, now=NOW)
    assert r["ok"] and r["plan"] == {"type": "single", "venue": "phoenix", "label": "Phoenix",
                                     "cost_bps": pytest.approx(r["plan"]["cost_bps"]), "cost_usd": r["plan"]["cost_usd"]}
    assert r["fees"]["builder_usd"] == pytest.approx(2.5) and r["fees"]["protocol_usd"] == pytest.approx(0.5)
    assert r["all_in_bps"] == pytest.approx(r["plan"]["cost_bps"] + 5 + R.PROTOCOL_FEE_BPS, abs=1e-3)


def test_large_order_is_split_when_split_is_cheaper():
    r = R.route(snapshot(), "SOL", "long", 200_000, builder_bps=0, now=NOW)
    assert r["plan"]["type"] == "split"
    legs = {l["venue"]: l["usd"] for l in r["plan"]["legs"]}
    assert sum(legs.values()) == pytest.approx(200_000) and legs["phoenix"] > 0 and legs["jupiter"] > 0
    singles = [v["cost_bps"] for v in r["venues"] if v["routable"] and v.get("ok")]
    assert r["plan"]["cost_bps"] < min(singles)


def test_hyperliquid_is_reference_only_never_routed():
    s = snapshot(jup_price=101.0)  # make Jupiter terrible for longs; HL is cheapest overall
    r = R.route(s, "SOL", "long", 1_000_000, 5, now=NOW)
    venues_in_plan = {r["plan"].get("venue")} | {l["venue"] for l in r["plan"].get("legs", [])}
    assert "hyperliquid" not in venues_in_plan
    assert r["vs_hyperliquid_wallet"]["wallet_fee_bps"] == pytest.approx(5)


def test_stale_venue_is_not_routed():
    s = snapshot()
    s["markets"]["SOL"]["venues"]["phoenix"]["read_at"] = NOW - R.STALE_AFTER_S - 1
    r = R.route(s, "SOL", "long", 5_000, 5, now=NOW)
    assert r["plan"]["venue"] == "jupiter"
    assert next(v for v in r["venues"] if v["venue"] == "phoenix")["reason"] == "no fresh data"


# ---------------------------------------------------------------- policy gate

def intent(**kw):
    base = {"symbol": "SOL", "side": "long", "notional": 20_000.0, "leverage": 5.0, "builder_bps": 5.0}
    base.update(kw)
    return base


def test_gate_refuses_before_routing():
    g = R.gate(snapshot(), intent(symbol="SOL", notional=80_000, leverage=20),
               {"markets": ["BTC"], "max_notional": 50_000, "max_leverage": 10}, now=NOW)
    assert g["decision"] == "deny" and g["route"] is None and len(g["reasons"]) == 3


def test_gate_cost_cap_is_checked_after_routing():
    g = R.gate(snapshot(), intent(), {"max_cost_bps": 1.0}, now=NOW)
    assert g["decision"] == "deny" and "all-in cost" in g["reasons"][0] and g["route"]["ok"]


def test_gate_allow_returns_a_simulated_ticket_only():
    g = R.gate(snapshot(), intent(), {"markets": ["SOL"], "max_notional": 50_000, "max_leverage": 10,
                                      "max_cost_bps": 50}, now=NOW)
    assert g["decision"] == "allow" and g["ticket"]["mode"] == "simulated"
    assert sum(l["usd"] for l in g["ticket"]["legs"]) == pytest.approx(20_000)
    assert "transaction" not in json.dumps(g["ticket"]).replace("no transaction", "")


# ---------------------------------------------------------------- HTTP layer

@pytest.fixture()
def snap_path(tmp_path):
    p = tmp_path / "rail.json"
    p.write_text(json.dumps(snapshot()))
    return str(p)


def test_route_endpoint_and_validation(snap_path):
    st, body = S.handle(snap_path, "/v1/rail/route", "market=sol&side=long&notional=5000&builder_bps=5", now=NOW)
    assert st == 200 and body["route"]["ok"] and body["read_only"] is True
    for q, msg in (("market=DOGE&notional=10", "market"), ("notional=5", "notional"),
                   ("notional=100&builder_bps=11", "builder_bps"), ("notional=nan", "notional"),
                   ("side=up&notional=100", "side"), ("market=SOL", "notional")):
        st, body = S.handle(snap_path, "/v1/rail/route", q, now=NOW)
        assert st == 422 and msg in body["error"], q


def test_intent_and_board_endpoints(snap_path):
    st, body = S.handle(snap_path, "/v1/rail/intent", "market=SOL&notional=80000&max_notional=50000", now=NOW)
    assert st == 200 and body["gate"]["decision"] == "deny"
    st, body = S.handle(snap_path, "/v1/rail/intent", "market=SOL&notional=100&markets=SOL,XYZ", now=NOW)
    assert st == 422
    st, body = S.handle(snap_path, "/v1/rail/board", "builder_bps=5", now=NOW)
    assert st == 200 and len(body["board"]) == len(V.MARKETS) * len(V.SIDES) * len(V.SIZES)


def test_stale_or_missing_snapshot_is_503(snap_path, tmp_path):
    st, _ = S.handle(snap_path, "/healthz", "", now=NOW)
    assert st == 200
    st, body = S.handle(snap_path, "/v1/rail/route", "notional=100", now=NOW + R.STALE_AFTER_S + 10)
    assert st == 503
    st, _ = S.handle(str(tmp_path / "missing.json"), "/healthz", "", now=NOW)
    assert st == 503


def test_static_page_has_no_external_runtime_and_no_secrets():
    root = os.path.join(os.path.dirname(os.path.dirname(__file__)), "rail_static")
    for name in ("index.html", "app.js", "style.css"):
        text = open(os.path.join(root, name)).read()
        assert "<script src=\"http" not in text and "fonts.googleapis" not in text
        assert "PRIVATE" not in text.upper().replace("PRIVATE KEYS", "")
