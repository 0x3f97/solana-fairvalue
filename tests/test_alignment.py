"""Time alignment: each row is priced against the settlement spot at its own Jupiter read time."""
import pytest
from conftest import FakeClient, fx, make_cg

from sfv import deribit as D
from sfv import fairvalue as FV
from sfv import jupiter as J
from sfv.writer import Writer, spot_at, spot_path, spot_shift

NOW = float(fx("meta.json")["now"])


def test_spot_at_uses_last_second_at_or_before():
    path = [[100, 1.0], [101, 2.0], [103, 3.0]]
    assert spot_at(path, 100.5) == 1.0 and spot_at(path, 102.9) == 2.0 and spot_at(path, 103) == 3.0
    assert spot_at(path, 99) is None and spot_at(path, 200) is None and spot_at(None, 100) is None
    assert spot_shift(path, 101, 103) == pytest.approx(2 / 3)


def test_spot_path_from_binance_1s_klines():
    p = spot_path(FakeClient(), "BTC", NOW - 300, NOW)
    assert len(p) == 301 and p[0][0] == NOW - 300 and p[-1][0] == NOW


def test_shift_moves_the_forward_like_spot():
    s = D.deribit_surface(fx("deribit_summary_BTC.json"), NOW)[0]
    ix = fx("deribit_index_BTC.json")
    m = next(x for x in J.terminal_markets(fx("jupiter_events_BTC.json"), "BTC", NOW)[0] if x["market_id"] == "POLY-7350110")
    book = J.asks(fx("jupiter_books.json")["POLY-7350110"])
    args = (m, book, s, ix["index_price"], ix["binance"], ix["index_price"] / ix["binance"], None, NOW, {})
    base, up = FV.price_row(*args), FV.price_row(*args, shift=1.005)
    assert up["p_model"] > base["p_model"]  # spot higher at the book's read -> BTC > 62k more likely
    assert up["underlying_shift_bps"] == pytest.approx(50.0) and up["spot_used"] == pytest.approx(ix["binance"] * 1.005)
    # identical to pricing with the index and thresholds re-based by the same ratio
    t = (m["close_ts"] - NOW) / D.YEAR
    ref = FV.model_band(m["info"], s, ix["index_price"] * 1.005, t, ix["index_price"] / ix["binance"] / 1.005)["p"]
    assert up["p_model"] == round(ref, 4)


def test_writer_prices_each_row_at_its_jupiter_read_time():
    tick = [NOW - 400.0]

    def clock():  # every read advances one second, so books are read minutes before Deribit
        tick[0] += 1.0
        return tick[0]

    w = Writer(jup=FakeClient(), other=FakeClient(), clock=clock, cg=make_cg(clock=clock))
    snap = w.refresh()
    path = spot_path(FakeClient(), "BTC", NOW - 420, NOW + 5)
    booked = [r for r in snap["rows"] if r["book"] and r["asset"] == "BTC"]
    assert booked and all(r["aligned"] for r in booked)
    der_t = snap["sources"]["deribit"]["BTC"]["read_at"]
    for r in booked:
        exp = spot_at(path, r["read_at"]["jupiter"]) / spot_at(path, der_t) - 1
        assert r["underlying_shift_bps"] == pytest.approx(exp * 1e4, abs=0.02)
    assert any(abs(r["underlying_shift_bps"]) > 1 for r in booked)
    assert snap["sources"]["alignment"]["assets"] == ["BTC", "ETH"]


def test_writer_without_klines_falls_back_to_unaligned():
    class NoKlines(FakeClient):
        def get(self, url, params=None):
            if "klines" in url:
                raise RuntimeError("binance down")
            return super().get(url, params)

    w = Writer(jup=FakeClient(), other=NoKlines(), clock=lambda: NOW, cg=make_cg(clock=lambda: NOW))
    snap = w.refresh()
    assert all(not r["aligned"] and r["underlying_shift_bps"] == 0 for r in snap["rows"])
    assert any("binance klines" in e for e in snap["errors"])
