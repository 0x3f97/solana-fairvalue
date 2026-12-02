import pytest

from sfv import fairvalue as FV

# Jupiter docs fee table (developers.jup.ag, Prediction > Fees): price -> (fee for 1 contract, fee for 100 contracts)
DOC_TABLE = [(0.01, 0.01, 0.07), (0.05, 0.01, 0.34), (0.10, 0.01, 0.63), (0.15, 0.01, 0.90), (0.20, 0.02, 1.12),
             (0.25, 0.02, 1.32), (0.30, 0.02, 1.47), (0.35, 0.02, 1.60), (0.40, 0.02, 1.68)]


@pytest.mark.parametrize("p,one,hundred", DOC_TABLE)
def test_fee_matches_jupiter_doc_table(p, one, hundred):
    assert FV.jup_fee([(p, 1)]) == one
    assert FV.jup_fee([(p, 100)]) == hundred


def test_fee_rounds_once_per_order_across_levels():
    # 0.07*.4*.6*10 = 0.168, 0.07*.41*.59*10 = 0.16933 -> 0.33733 -> 0.34 (not 0.17 + 0.17)
    assert FV.jup_fee([(0.40, 10), (0.41, 10)]) == 0.34


def test_top_of_book_uses_best_level_and_its_full_size():
    t = FV.top_of_book([(0.45, 100), (0.46, 1000)], p_side=0.50)
    assert t["price"] == 0.45 and t["size"] == 100
    assert t["fee"] == 1.74  # 0.07*.45*.55*100 = 1.7325 -> 1.74
    assert t["edge"] == pytest.approx(0.50 - 0.45 - 0.0174)


def test_walk_stops_at_first_level_without_after_fee_edge():
    asks = [(0.40, 100), (0.44, 200), (0.47, 300), (0.50, 1000)]
    w = FV.walk_depth(asks, p_side=0.48)
    # 0.47: 0.48 - 0.47 - 0.07*.47*.53 = -0.0074 -> stop
    assert w["contracts"] == 300 and w["levels"] == [[0.40, 100], [0.44, 200]]
    avg = (0.40 * 100 + 0.44 * 200) / 300
    fee = FV.ceil_cent(0.07 * (0.40 * 0.60 * 100 + 0.44 * 0.56 * 200))
    assert w["fee"] == fee and w["edge"] == pytest.approx(0.48 - avg - fee / 300, abs=1e-6)


def test_walk_with_no_positive_level_is_empty():
    w = FV.walk_depth([(0.50, 10)], p_side=0.50)
    assert w["contracts"] == 0 and w["edge"] is None


def _ph():
    return dict(bids=[(99.0, 1.0), (98.0, 10.0)], asks=[(101.0, 1.0), (102.0, 10.0)], funding_rate_per_hour=0.0001)


def test_hedge_direction_cost_and_funding_sign():
    # YES on an "above" market has positive delta -> sell perp; positive funding: the short receives.
    h = FV.hedge(_ph(), "YES", contracts=100, delta_per_contract=0.02, hours=10, edge_per_contract=0.05)
    assert h["direction"] == "sell" and h["qty"] == pytest.approx(2.0)
    # sell 2: 1 @ 99 + 1 @ 98 -> vwap 98.5, mid 100 -> slippage 3.0; fee 3.5bps * 197 = 0.06895
    assert h["slippage_usd"] == pytest.approx(3.0) and h["taker_fee_usd"] == pytest.approx(0.06895, abs=1e-4)
    assert h["funding_usd"] == pytest.approx(-0.0001 * 10 * 200)
    assert h["round_trip_usd"] == pytest.approx(2 * (3.0 + 0.06895) - 0.2, abs=1e-3)
    assert h["net_edge"] == pytest.approx(0.05 - h["round_trip_usd"] / 100, abs=1e-6)
    h2 = FV.hedge(_ph(), "NO", contracts=100, delta_per_contract=0.02, hours=10, edge_per_contract=0.05)
    assert h2["direction"] == "buy" and h2["funding_usd"] > 0
