import json
import threading
import urllib.error
import urllib.request

import pytest
from conftest import FakeClient, fx, make_cg

from sfv import server as S
from sfv.snapshot import atomic_write
from sfv.writer import Writer

NOW = float(fx("meta.json")["now"])


@pytest.fixture(scope="module")
def snap_path(tmp_path_factory):
    w = Writer(jup=FakeClient(), other=FakeClient(), clock=lambda: NOW, cg=make_cg(clock=lambda: NOW))
    p = tmp_path_factory.mktemp("snap") / "fv.json"
    atomic_write(str(p), w.refresh())
    return str(p)


def test_200_filters_asset_and_min_edge(snap_path):
    st, body, hdr = S.fair_value(snap_path, "asset=eth&min_edge=0.001", now=NOW + 60)
    assert st == 200 and body["n_returned"] > 0 and body["age_seconds"] == 60
    assert all(r["asset"] == "ETH" and r["best"]["edge_top_band"] >= 0.001 for r in body["rows"])
    assert "Not advice" in body["disclaimer"] and body["read_only"] is True
    edges = [r["best"]["edge_top_band"] for r in body["rows"]]
    assert edges == sorted(edges, reverse=True)


def test_422_on_bad_params(snap_path):
    assert S.fair_value(snap_path, "asset=SOL", now=NOW)[0] == 422
    assert S.fair_value(snap_path, "min_edge=abc", now=NOW)[0] == 422
    assert S.fair_value(snap_path, "min_edge=5", now=NOW)[0] == 422


def test_503_when_snapshot_stale_or_missing(snap_path, tmp_path):
    st, body, hdr = S.fair_value(snap_path, "", now=NOW + 1201)
    assert st == 503 and hdr["Retry-After"]
    assert S.fair_value(str(tmp_path / "nope.json"), "", now=NOW)[0] == 503


def test_row_with_old_source_is_greyed_not_priced(snap_path):
    snap = json.load(open(snap_path))
    r = next(r for r in snap["rows"] if r["best"])
    r = dict(r, read_at=dict(r["read_at"], phoenix=NOW - 1300))
    v = S.row_view(r, NOW)
    assert v["stale"] and v["stale_sources"] == ["phoenix"]
    assert v["best"] is None and v["hedge"] is None and v["sides"] is None and v["book"] is None
    assert v["p_model"] == r["p_model"]


def test_real_http_server(snap_path, tmp_path):
    static = tmp_path / "static"
    static.mkdir()
    (static / "index.html").write_text("<html>page</html>")
    srv = S.ThreadingHTTPServer(("127.0.0.1", 0), S.make_handler(snap_path, str(static)))
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        assert urllib.request.urlopen(base + "/").read() == b"<html>page</html>"
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(base + "/../../etc/passwd")
        assert e.value.code == 404
        # The fixture snapshot is from 2026-12-02 07:57 UTC; against wall-clock time it is either fresh (200) or stale (503).
        try:
            r = urllib.request.urlopen(base + S.PATH + "?asset=BTC")
            assert r.status == 200 and json.loads(r.read())["rows"]
        except urllib.error.HTTPError as err:
            assert err.code == 503 and err.headers["Retry-After"] == str(S.RETRY_AFTER_S)
    finally:
        srv.shutdown()


def test_sanity_summary_and_labels(snap_path):
    st, body, _ = S.fair_value(snap_path, "", now=NOW + 60)
    s = body["sanity"]
    assert st == 200 and s["n"] > 0 and 0 <= s["median"] <= s["p90"] < 0.5
    assert set(body["labels"]) == {"edge", "fatter_tails", "inside_band"}
    labels = [r["best"]["label"] for r in body["rows"] if r.get("best")]
    order = {"edge": 0, "fatter_tails": 1, "inside_band": 2}
    assert [order[x] for x in labels] == sorted(order[x] for x in labels)


def test_old_coingecko_read_withdraws_spot_route_only(snap_path):
    snap = json.load(open(snap_path))
    r = next(r for r in snap["rows"] if r.get("spot_hedge"))
    r = dict(r, read_at=dict(r["read_at"], coingecko=NOW - 1300))
    v = S.row_view(r, NOW)
    assert not v["stale"] and v["spot_hedge"] is None and v["hedge"] is not None and v["hedge_choice"] == "perp"
