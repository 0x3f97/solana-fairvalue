import json

import pytest
from conftest import FakeClient, fx, make_cg

from sfv import coingecko as CG
from sfv import fairvalue as FV
from sfv.snapshot import atomic_write
from sfv.writer import Writer

META = fx("meta.json")
NOW = float(META["now"])
FAKE_KEY = "CG-test-not-a-real-key-123"


def test_no_key_path_uses_geckoterminal_and_public_derivatives():
    cg = make_cg(env={})
    assert not cg.keyed and cg.http.headers == {}
    p = cg.read_pools()
    assert cg.http.urls[0].startswith("https://api.geckoterminal.com/api/v2/networks/solana/pools/multi/")
    assert p["source"].startswith("geckoterminal-keyless")
    d = cg.read_derivatives()
    assert d["phoenix"]["source"].startswith("coingecko-public-keyless")
    assert cg.http.urls[1] == "https://api.coingecko.com/api/v3/derivatives/exchanges/phoenix?include_tickers=unexpired"
    assert cg.http.calls == 3  # pools/multi + phoenix + drift_protocol


def test_key_path_uses_demo_header_and_coingecko_base():
    cg = make_cg(env={CG.KEY_ENV: FAKE_KEY})
    assert cg.keyed and cg.http.headers == {"x-cg-demo-api-key": FAKE_KEY}
    p = cg.read_pools()
    assert cg.http.urls[0].startswith("https://api.coingecko.com/api/v3/onchain/networks/solana/pools/multi/")
    assert p["source"].startswith("coingecko-demo")
    d = cg.read_derivatives()
    assert d["phoenix"]["source"].startswith("coingecko-demo")


def test_pools_and_tickers_parse():
    pools = CG.parse_pools(fx("coingecko_pools.json"))
    assert [p["dex"] for p in pools["BTC"]] == ["orca", "meteora"] and [p["dex"] for p in pools["ETH"]] == ["orca", "meteora"]
    assert all(p["price"] > 0 and p["reserve_usd"] > 0 for ps in pools.values() for p in ps)
    t = CG.parse_tickers(fx("coingecko_derivatives_phoenix.json"))
    assert set(t) == {"BTC", "ETH"} and t["BTC"]["funding_rate_pct"] == 0.001


def test_drift_missing_is_reported_not_fatal():
    d = make_cg().read_derivatives()
    assert d["drift_protocol"]["error"] == "not available from CoinGecko (HTTP 404)" and d["phoenix"]["tickers"]
    f = CG.funding_compare(d, "BTC", hours=10, notional_usd=100_000, direction="sell", native={"phoenix": 0.00125},
                           cg_unit_ok=True)
    # Phoenix from its own API (precise), not CoinGecko's rounded 0.001
    assert f["phoenix"]["available"] and f["phoenix"]["funding_usd"] == pytest.approx(-0.00125 / 100 * 10 * 100_000)
    assert f["phoenix"]["source"].startswith("venue API")
    assert not f["drift_protocol"]["available"] and f["drift_protocol"]["reason"] == "not available (keyless)"


def test_coingecko_funding_used_only_when_unit_confirmed():
    d = {"drift_protocol": {"source": "cg", "tickers": {"BTC": {"funding_rate_pct": 0.002}}}}
    assert not CG.funding_compare(d, "BTC", 10, 1e5, "buy")["drift_protocol"]["available"]
    f = CG.funding_compare(d, "BTC", 10, 1e5, "buy", cg_unit_ok=True)["drift_protocol"]
    assert f["available"] and f["funding_usd"] == pytest.approx(0.002 / 100 * 10 * 1e5)


def test_funding_unit_check_against_phoenix_api():
    from sfv.writer import funding_unit_check

    cg = {"phoenix": {"tickers": {"BTC": {"funding_rate_pct": 0.001}, "ETH": {"funding_rate_pct": 0.001}}}}
    # 2026-12-02 07:59Z: Phoenix perp-api current_funding_rate 0.0012483 (BTC), 0.0012474 (ETH) % per hour
    ph = {"BTC": {"funding_rate_per_hour": 0.0012483355526 / 100}, "ETH": {"funding_rate_per_hour": 0.00124737069109 / 100}}
    chk = funding_unit_check(cg, ph)
    assert all(v["agrees_with_pct_per_hour"] for v in chk.values())
    assert not funding_unit_check({"phoenix": {"tickers": {"BTC": {"funding_rate_pct": 0.01}}}}, ph)["BTC"]["agrees_with_pct_per_hour"]


@pytest.mark.parametrize("env", [{}, {CG.KEY_ENV: FAKE_KEY}])
def test_snapshot_records_path_and_never_contains_the_key(env, tmp_path):
    w = Writer(jup=FakeClient(), other=FakeClient(), clock=lambda: NOW, cg=make_cg(env=env, clock=lambda: NOW),
               save_raw=str(tmp_path / "raw"))
    snap = w.refresh()
    out = tmp_path / "fv.json"
    atomic_write(str(out), snap)
    src = snap["sources"]["coingecko"]
    assert src["keyed"] == bool(env)
    assert src["pools"]["source"].startswith("coingecko-demo" if env else "geckoterminal-keyless")
    assert src["pools"]["by_asset"]["BTC"][0]["basis_bps"] is not None
    for p in [out, *(tmp_path / "raw").iterdir()]:
        assert FAKE_KEY not in p.read_text()
    assert FAKE_KEY not in repr(w.cg.http) and FAKE_KEY not in json.dumps(snap)


def test_error_messages_are_scrubbed():
    cg = make_cg(env={CG.KEY_ENV: FAKE_KEY})
    assert cg.scrub(f"boom {FAKE_KEY} boom") == "boom *** boom"


def test_spot_cost_from_jupiter_quote_and_fallback():
    from sfv import jupiter as J

    q = J.swap_quote(FakeClient(), "BTC", "sell", 1.8514, 60000.0, clock=lambda: 123.0)
    assert q["exec_price"] == pytest.approx(111571.24778 / 1.8514) and q["impact_pct"] == pytest.approx(0.000490901, rel=1e-6)
    row = {"best": {"side": "NO", "called": True}, "sides": {"YES": {"p": 0.4}, "NO": {"p": 0.6}},
           "hedge": {"route": "perp", "round_trip_usd": 500.0},
           "spot_hedge": {"route": "spot", "pool_price": 60000.0, "basis_bps": 3.0, "cost_source": None},
           "hedge_need": {"direction": "sell", "qty": 1.8514, "contracts": 10000, "edge": 0.02, "asset": "BTC"}}
    FV.apply_spot_quote(row, q)
    sp = row["spot_hedge"]
    notional = 1.8514 * q["exec_price"]
    assert sp["cost_source"] == "Jupiter swap quote" and sp["quote_read_at"] == 123
    assert sp["round_trip_usd"] == pytest.approx(2 * 0.000490901 * notional, rel=1e-5)  # ~ $110, not the $13,858 reserve estimate
    assert sp["needs_inventory"] and row["hedge_choice"] == "spot"
    row2 = {"best": {"side": "NO", "called": True}, "sides": row["sides"], "hedge": {"route": "perp", "round_trip_usd": 5.0},
            "spot_hedge": {"route": "spot", "pool_price": 60000.0, "basis_bps": 3.0, "cost_source": None},
            "hedge_need": row["hedge_need"]}
    FV.apply_spot_quote(row2, None)
    assert row2["spot_hedge"].get("round_trip_usd") is None and "basis only" in row2["spot_hedge"]["cost_source"]
    assert row2["spot_hedge"]["basis_bps"] == 3.0
