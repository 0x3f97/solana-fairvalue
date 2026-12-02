"""The 2026-12-02 review fix: smile mapped by standardised moneyness, expiries with < 2 h left dropped, model band."""
import math

import pytest
from conftest import fx

from sfv import deribit as D
from sfv import fairvalue as FV
from sfv import jupiter as J

NOW = float(fx("meta.json")["now"])  # 2026-12-02 07:50:36 UTC, 9.4 min before 2DEC26 settles
IDX = fx("deribit_index_BTC.json")
RATIO = IDX["index_price"] / IDX["binance"]


def surf():
    return D.deribit_surface(fx("deribit_summary_BTC.json"), NOW)[0]


def test_expiry_with_less_than_two_hours_is_dropped():
    assert surf().ex[0]["exp"] == "3DEC26"
    assert D.deribit_surface(fx("deribit_summary_BTC.json"), NOW, min_left_s=0)[0].ex[0]["exp"] == "2DEC26"


def test_short_horizon_reads_nearest_smile_at_same_standardised_moneyness():
    s = surf()
    t = 9 / 8760
    K = 62000 * RATIO
    assert s.short_horizon(t)
    d = math.log(K / s.forward(t)) / (s.atm_iv(t) * math.sqrt(t))
    e = s.ex[0]
    x_e = d * s._iv_at(e, 0.0) * math.sqrt(e["t"])
    assert s.iv(K, t) == pytest.approx(s._iv_at(e, x_e))
    # 9 h is shorter than 1 day, so the same strike is further out in the wing: x_e > ln(K/F)
    assert x_e > math.log(K / s.forward(t)) * 1.5
    assert s.iv(K, t) > s.iv_fixed_strike(K, t)


def test_bracketed_horizon_interpolates_total_variance_at_same_d():
    s = surf()
    t = (s.ex[0]["t"] + s.ex[1]["t"]) / 2
    K = 63000.0
    a, b = s.ex[0], s.ex[1]
    d = math.log(K / s.forward(t)) / (s.atm_iv(t) * math.sqrt(t))
    wa, wb = s._iv_std(a, d) ** 2 * a["t"], s._iv_std(b, d) ** 2 * b["t"]
    assert s.iv(K, t) == pytest.approx(math.sqrt((wa + wb) / 2 / t))
    # ATM is unchanged by the remapping
    assert s.iv(s.forward(t), t) == pytest.approx(s.iv_fixed_strike(s.forward(t), t), rel=1e-9)


def test_band_contains_point_and_short_horizon_band_is_wider():
    s = surf()
    info = dict(kind="terminal_above", K=61000.0)
    short = FV.model_band(info, s, IDX["index_price"], 9 / 8760, RATIO)
    long = FV.model_band(info, s, IDX["index_price"], 57 / 8760, RATIO)
    for b in (short, long):
        assert b["lo"] <= b["p"] <= b["hi"]
    assert short["basis"] == "short_horizon" and long["basis"] == "bracketed"
    assert short["hi"] - short["lo"] > long["hi"] - long["lo"]


def test_poly_7350110_btc_above_62k_dec2():
    """Review case #1. Milestone 1 (strike-mapped, 0-day expiry kept): p 0.0147, +4.1c at top. After the fix the point
    estimate rises to ~2.0% and the short-horizon band reaches ~3.8%. The market mid (5.7c here) is still ~1.9c above the
    band, so the fix does NOT bring this row within 1.5c of the market; it shrinks the called edge from +3.2c (point) to
    +1.3c (band, after fee). The review's 5.4% used the 2DEC26 smile one minute before settlement (calls with no bid),
    which rule 2 drops."""
    evs = fx("jupiter_events_BTC.json")
    m = next(x for x in J.terminal_markets(evs, "BTC", NOW)[0] if x["market_id"] == "POLY-7350110")
    book = J.asks(fx("jupiter_books.json")["POLY-7350110"])
    ph = {"bids": [(60000.0, 10.0)], "asks": [(60001.0, 10.0)], "mark": 60000.0, "funding_rate_per_hour": 0.0}
    r = FV.price_row(m, book, surf(), IDX["index_price"], IDX["binance"], RATIO, ph, NOW, {})
    mid = (r["book"]["yes_bid"] + r["book"]["yes_ask"]) / 2
    assert r["short_horizon"] is True
    assert 0.015 < r["p_model"] < 0.025 and r["p_band"][1] > 0.035
    assert mid - r["p_band"][1] == pytest.approx(0.019, abs=0.003)
    assert r["best"]["side"] == "NO" and r["best"]["called"]
    assert r["best"]["edge_top_band"] == pytest.approx(0.013, abs=0.002)
    assert r["best"]["edge_top_band"] < r["best"]["edge_top"] < 0.041
