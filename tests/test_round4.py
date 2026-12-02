"""Noise floor, funding sign convention, synthetic spot quote (review round 4)."""
import pytest
from conftest import FakeClient, fx, make_cg

from sfv import coingecko as CG
from sfv import fairvalue as FV
from sfv import jupiter as J
from sfv.writer import Writer

NOW = float(fx("meta.json")["now"])


def row(edge_band, p_yes=0.5, side="YES"):
    return {"best": {"side": side, "edge_top_band": edge_band, "called": edge_band > 0},
            "sides": {"YES": {"p": p_yes}, "NO": {"p": 1 - p_yes}}, "hedge": None}


def test_noise_floor_decides_edge_vs_gap():
    rows = [row(0.020), row(0.012), row(0.010), row(-0.01)]
    FV.apply_floor(rows, 0.012)
    assert [r["best"]["label"] for r in rows] == ["edge", "inside_band", "inside_band", "inside_band"]
    assert all(r["best"]["noise_floor"] == 0.012 for r in rows)
    FV.apply_floor(rows, None)  # no near-money markets -> floor 0
    assert [r["best"]["called"] for r in rows] == [True, True, True, False]


def test_writer_floor_is_this_refresh_median_and_printed_in_snapshot():
    snap = Writer(jup=FakeClient(), other=FakeClient(), clock=lambda: NOW, cg=make_cg(clock=lambda: NOW)).refresh()
    floor = snap["noise_floor"]["value"]
    assert floor == FV.sanity(snap["rows"])["median"] and floor > 0
    for r in snap["rows"]:
        if r["best"]:
            assert r["best"]["called"] == (r["best"]["edge_top_band"] > floor)
            if not r["best"]["called"]:
                assert r["best"]["label"] == "inside_band"


PH = {"bids": [(99.0, 100.0)], "asks": [(101.0, 100.0)], "funding_rate_per_hour": 0.0001}


@pytest.mark.parametrize("side,direction,paid", [("NO", "buy", True), ("YES", "sell", False)])
def test_funding_sign_consistent_in_round_trip_and_json(side, direction, paid):
    h = FV.hedge(PH, side, contracts=100, delta_per_contract=0.02, hours=10, edge_per_contract=0.05)
    assert h["direction"] == direction
    notional = 2.0 * 100.0
    assert h["funding_usd"] == pytest.approx((1 if paid else -1) * 0.0001 * 10 * notional)
    assert h["funding_direction"] == ("paid" if paid else "received")
    assert h["funding_basis"] == "estimate: current hourly rate held to expiry"
    # round trip = 2 x (slippage + taker) + funding paid - funding received
    assert h["round_trip_usd"] == pytest.approx(2 * (h["slippage_usd"] + h["taker_fee_usd"]) + h["funding_usd"], abs=1e-3)
    f = CG.funding_compare({}, "BTC", 10, notional, direction, native={"phoenix": 0.01})["phoenix"]
    assert f["funding_usd"] == pytest.approx(h["funding_usd"]) and f["funding_direction"] == h["funding_direction"]


def test_synthetic_quote_never_decides_the_route():
    q = J.swap_quote(FakeClient(), "BTC", "buy", 0.5, 60000.0, clock=lambda: 1.0)  # mirrored test fixture
    assert q["synthetic"]
    r = {"best": {"side": "NO", "called": True}, "sides": {"YES": {"p": 0.4}, "NO": {"p": 0.6}},
         "hedge": {"route": "perp", "round_trip_usd": 1e6, "net_edge": -1.0},
         "spot_hedge": {"route": "spot", "pool_price": 60000.0, "basis_bps": 3.0, "cost_source": None},
         "hedge_need": {"direction": "buy", "qty": 0.5, "contracts": 1000, "edge": 0.02, "asset": "BTC"}}
    FV.apply_spot_quote(r, q)
    assert r["spot_hedge"]["round_trip_usd"] < r["hedge"]["round_trip_usd"]  # cheaper, but synthetic
    assert r["hedge_choice"] == "perp" and r["spot_hedge"]["synthetic"]
    assert r["spot_hedge"]["caveat"] == "quote impact may exclude route fees"
    real = J.swap_quote(FakeClient(), "BTC", "sell", 0.5, 60000.0, clock=lambda: 1.0)
    assert not real["synthetic"]


def test_drift_unavailable_text_is_short():
    f = CG.funding_compare({"drift_protocol": {"error": "x", "tickers": {}}}, "BTC", 1, 1, "buy", native={"phoenix": 0.001})
    assert f["drift_protocol"] == {"available": False, "reason": "not available (keyless)"}
