import pytest
from conftest import fx

from sfv import phoenix as P


def test_parse_probe_fixture_units():
    ph = P.parse(fx("probe_phoenix_orderbook_BTC.json"), fx("probe_phoenix_stats_BTC.json"), 1.0)
    assert ph["bids"][0][0] < ph["asks"][0][0]
    assert ph["mark"] == 59831.0
    # current_funding_rate is %/hour: x 8760 = annualized_funding_rate (%)
    assert ph["funding_rate_per_hour"] * 100 * 8760 == pytest.approx(fx("probe_phoenix_stats_BTC.json")["annualized_funding_rate"], rel=1e-6)
    assert 0 < P.spread_bps(ph) < 10


def test_walk_buy_and_partial():
    ph = dict(bids=[(99.0, 1.0)], asks=[(101.0, 1.0), (103.0, 1.0)], funding_rate_per_hour=0)
    w = P.walk(ph, "buy", 1.5)
    assert w["vwap"] == pytest.approx((101 + 0.5 * 103) / 1.5) and w["full"]
    assert w["slippage_usd"] == pytest.approx(101 + 0.5 * 103 - 1.5 * 100)
    assert not P.walk(ph, "sell", 5)["full"]
