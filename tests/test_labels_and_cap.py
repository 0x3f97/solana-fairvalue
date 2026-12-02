from conftest import FakeClient, fx, make_cg

from sfv import fairvalue as FV
from sfv.writer import Writer, rank_key

NOW = float(fx("meta.json")["now"])


def sides(p_yes):
    return {"YES": {"p": p_yes}, "NO": {"p": 1 - p_yes}}


def test_label_rules():
    assert FV.label({"called": False}, sides(0.5), "YES", None) == "inside_band"
    # buying NO because the market overprices a 3% YES tail: fatter tails unless the gap survives the hedge
    assert FV.label({"called": True}, sides(0.03), "NO", {"net_edge": -0.001}) == "fatter_tails"
    assert FV.label({"called": True}, sides(0.03), "NO", None) == "fatter_tails"
    assert FV.label({"called": True}, sides(0.03), "NO", {"net_edge": 0.004}) == "edge"
    # the overpriced side is not a tail
    assert FV.label({"called": True}, sides(0.55), "NO", None) == "edge"


def test_rank_order_and_short_horizon_tiebreak():
    rows = [dict(best=dict(label="inside_band", edge_top_band=-0.01)),
            dict(best=dict(label="fatter_tails", edge_top_band=0.05)),
            dict(best=dict(label="edge", edge_top_band=0.01), short_horizon=True),
            dict(best=dict(label="edge", edge_top_band=0.01), short_horizon=False),
            dict(best=dict(label="edge", edge_top_band=0.02), short_horizon=True)]
    out = sorted(rows, key=rank_key)
    assert [(r["best"]["label"], r["best"]["edge_top_band"], r.get("short_horizon")) for r in out] == [
        ("edge", 0.02, True), ("edge", 0.01, False), ("edge", 0.01, True), ("fatter_tails", 0.05, None),
        ("inside_band", -0.01, None)]


def test_hedge_cap_when_walked_size_exceeds_phoenix_depth():
    """Milestone-1 case #3: hedging the whole walked size needed ~100 ETH on Phoenix. With a thin perp book the row
    also carries a capped size whose hedge fits in the Phoenix depth within HEDGE_CAP_BPS of mid."""
    import json

    from sfv import deribit as D
    from sfv import jupiter as J

    s = D.deribit_surface(fx("deribit_summary_ETH.json"), NOW)[0]
    ix = fx("deribit_index_ETH.json")
    m = next(x for x in J.terminal_markets(fx("jupiter_events_ETH.json"), "ETH", NOW)[0] if x["market_id"] == "POLY-7350057")
    book = J.asks(fx("jupiter_books.json")["POLY-7350057"])
    thin = {"bids": [(1669.9, 0.2), (1660.0, 500.0)], "asks": [(1670.1, 0.2), (1680.0, 500.0)], "mark": 1670.0,
            "funding_rate_per_hour": 0.0}
    r = FV.price_row(m, book, s, ix["index_price"], ix["binance"], ix["index_price"] / ix["binance"], thin, NOW, {})
    h, hc = r["hedge"], r["hedge_capped"]
    assert h["large"] and h["qty"] > h["depth_within_cap"] == 0.2
    assert hc["qty"] <= 0.2 + 1e-9 and hc["contracts"] < h["contracts"]
    assert hc["cost_per_contract"] < h["cost_per_contract"]
    json.dumps(r)


def test_every_priced_row_has_label_and_route_choice():
    snap = Writer(jup=FakeClient(), other=FakeClient(), clock=lambda: NOW, cg=make_cg(clock=lambda: NOW)).refresh()
    priced = [r for r in snap["rows"] if r.get("best")]
    assert priced and all(r["best"]["label"] in ("edge", "fatter_tails", "inside_band") for r in priced)
    assert all(r["hedge_choice"] in ("perp", "spot") for r in priced if r.get("hedge"))
    assert any(r["spot_hedge"] and r["spot_hedge"]["basis_bps"] is not None for r in priced)
    assert any(r.get("funding_compare", {}).get("phoenix", {}).get("available") for r in priced)


def test_swap_quotes_only_for_called_rows_deduplicated_and_budgeted():
    jup = FakeClient()
    w = Writer(jup=jup, other=FakeClient(), clock=lambda: NOW, cg=make_cg(clock=lambda: NOW), max_quotes=3,
               floor_override=0.0)
    snap = w.refresh()
    quotes = [u for u in jup.urls if "/swap/v1/quote" in u]
    assert 0 < len(quotes) <= 3 and len(set(quotes)) == len(quotes)
    assert snap["sources"]["swap_quotes"]["calls"] == len(quotes)
    sources = {r["spot_hedge"]["cost_source"] for r in snap["rows"] if r.get("spot_hedge")}
    assert "Jupiter swap quote" in sources and "not quoted (no called edge)" in sources
    for r in snap["rows"]:
        sp = r.get("spot_hedge")
        if sp and sp["cost_source"] != "Jupiter swap quote":
            assert sp.get("round_trip_usd") is None and r["hedge_choice"] in ("perp", None)  # basis only, never an estimate
        assert "hedge_need" not in r
