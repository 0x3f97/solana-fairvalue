import json

import pytest
from conftest import FakeClient, fx, make_cg

from sfv import deribit as D
from sfv import fairvalue as FV
from sfv.snapshot import load
from sfv.writer import Writer, main, run_once

META = fx("meta.json")


def make_writer():
    return Writer(jup=FakeClient(), other=FakeClient(), clock=lambda: float(META["now"]),
                  cg=make_cg(clock=lambda: float(META["now"])))


def test_fixture_snapshot_regression(tmp_path):
    w = make_writer()
    out = tmp_path / "fv.json"
    st = run_once(w, str(out), None, None)
    snap = load(str(out))
    assert st["ok"] and snap["read_only"] is True and snap["generated_at"] == META["now"]
    by = {r["market_id"]: r for r in snap["rows"]}
    for mid, exp in META["expected"].items():
        r = by[mid]
        assert r["p_model"] == exp["p_model"] and r["p_band"] == exp["p_band"]
        assert r["short_horizon"] == exp["short_horizon"]
        assert r["best"]["side"] == exp["best"]["side"]
        assert r["best"]["edge_top"] == pytest.approx(exp["best"]["edge_top"], abs=1e-5)
        assert r["best"]["called"] == (r["best"]["edge_top_band"] > snap["noise_floor"]["value"])
        assert r["best"]["edge_depth"] == pytest.approx(exp["best"]["edge_depth"], abs=1e-5)
        assert r["hedge"]["net_edge"] == pytest.approx(exp["net_edge"], abs=1e-5)


def test_every_row_has_three_read_times_and_no_touch(tmp_path):
    snap = make_writer().refresh()
    assert snap["rows"]
    for r in snap["rows"]:
        assert {"jupiter", "deribit", "phoenix"} <= set(r["read_at"]) and all(r["read_at"].values())
        assert r["kind"] in ("terminal_above", "terminal_range")
    assert snap["excluded"]["BTC"]["touch"] > 0 and snap["excluded"]["ETH"]["touch"] > 0
    assert "Touch" in snap["method"] and "not advice" in snap["method"]


def test_rows_with_book_carry_fee_line_and_edges(tmp_path):
    snap = make_writer().refresh()
    booked = [r for r in snap["rows"] if r["book"]]
    assert len(booked) == len(META["expected"])
    for r in booked:
        for side in ("YES", "NO"):
            t = r["sides"][side]["top"]
            assert t["fee"] == FV.jup_fee([(t["price"], t["size"])])
            assert t["edge"] == pytest.approx(r["sides"][side]["p"] - t["price"] - t["fee"] / t["size"], abs=1e-4)  # p is rounded to 4 dp


def test_failed_source_keeps_last_read_time():
    w = make_writer()
    w.refresh()
    first = w.deribit["BTC"]["read_at"]

    class Down:
        calls = 0

        def get(self, *a, **k):
            raise RuntimeError("deribit down")

    w.other = Down()
    w.clock = lambda: float(META["now"]) + 1500
    snap = w.refresh()
    assert any("deribit BTC" in e for e in snap["errors"])
    btc = [r for r in snap["rows"] if r["asset"] == "BTC"]
    assert btc and all(r["read_at"]["deribit"] == int(first) for r in btc)


def test_digital_delta_signs():
    surf, _ = D.deribit_surface(fx("deribit_summary_BTC.json"), META["now"])
    idx = fx("deribit_index_BTC.json")
    ratio = idx["index_price"] / idx["binance"]
    t = 2 / 365
    up = FV.digital_delta(dict(kind="terminal_above", K=60000.0), surf, idx["index_price"], t, ratio, idx["binance"])
    hi = FV.digital_delta(dict(kind="terminal_range", K1=60000.0, K2=None), surf, idx["index_price"], t, ratio, idx["binance"])
    below = FV.digital_delta(dict(kind="terminal_range", K1=None, K2=56000.0), surf, idx["index_price"], t, ratio, idx["binance"])
    assert up > 0 and hi == pytest.approx(up, rel=1e-9) and below < 0


def test_cli_once_writes_one_file(tmp_path, monkeypatch, capsys):
    import sfv.writer as W

    monkeypatch.setattr(W, "Writer", lambda **k: make_writer())
    out = tmp_path / "x" / "fv.json"
    assert main(["--out", str(out), "--once"]) == 0
    st = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert st["ok"] and out.exists()
    assert sorted(p.name for p in out.parent.iterdir()) == ["fv.json", "fv.json.lock"]
