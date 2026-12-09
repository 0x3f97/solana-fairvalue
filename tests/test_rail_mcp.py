"""MCP endpoint: JSON-RPC shape, tool results equal the HTTP API, read-only, bad input handled."""
from __future__ import annotations

import functools
import json
import threading
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from rail import mcp as M
from rail import server as S
from tests.test_rail import NOW, snapshot


@pytest.fixture()
def snap_path(tmp_path):
    p = tmp_path / "rail.json"
    p.write_text(json.dumps(snapshot()))
    return str(p)


def rpc(snap_path, msg):
    h = functools.partial(S.handle, now=NOW)
    return M.handle_mcp(h, snap_path, json.dumps(msg).encode())


def test_initialize_negotiates_version_and_advertises_tools(snap_path):
    st, r = rpc(snap_path, {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                            "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                                       "clientInfo": {"name": "t", "version": "0"}}})
    assert st == 200 and r["result"]["protocolVersion"] == "2025-03-26"
    assert "tools" in r["result"]["capabilities"] and r["result"]["serverInfo"]["name"] == "perps-rail"
    st, r = rpc(snap_path, {"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {"protocolVersion": "1999"}})
    assert r["result"]["protocolVersion"] == M.PROTOCOL_VERSIONS[0]


def test_notification_gets_202_and_no_body(snap_path):
    assert rpc(snap_path, {"jsonrpc": "2.0", "method": "notifications/initialized"}) == (202, None)


def test_tools_list_is_read_only(snap_path):
    st, r = rpc(snap_path, {"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
    names = [t["name"] for t in r["result"]["tools"]]
    assert names == ["rail.route", "rail.intent"]
    assert all(t["annotations"]["readOnlyHint"] and not t["annotations"]["destructiveHint"]
               for t in r["result"]["tools"])


def test_route_tool_matches_http_api(snap_path):
    st, r = rpc(snap_path, {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {
        "name": "rail.route", "arguments": {"market": "SOL", "side": "long", "notional": 25000, "builder_bps": 5}}})
    res = r["result"]
    assert not res.get("isError") and res["structuredContent"]["mode"] == "simulated"
    _, http = S.handle(snap_path, "/v1/rail/route", "market=SOL&side=long&notional=25000&builder_bps=5", now=NOW)
    for k in ("plan", "fees", "all_in_bps", "venues"):
        assert res["structuredContent"][k] == http["route"][k]
    assert json.loads(res["content"][0]["text"]) == res["structuredContent"]


def test_intent_tool_denies_over_policy_and_allows_within(snap_path):
    call = lambda args: rpc(snap_path, {"jsonrpc": "2.0", "id": 5, "method": "tools/call",
                                        "params": {"name": "rail.intent", "arguments": args}})[1]["result"]
    deny = call({"market": "SOL", "side": "long", "notional": 80000, "max_notional": 50000})
    assert deny["structuredContent"]["decision"] == "deny"
    assert "cap" in deny["structuredContent"]["reasons"][0]
    deny2 = call({"market": "BTC", "side": "long", "notional": 100, "markets": ["SOL"]})
    assert deny2["structuredContent"]["decision"] == "deny"
    ok = call({"market": "SOL", "side": "short", "notional": 20000, "leverage": 3, "max_leverage": 5,
               "markets": ["SOL", "ETH"]})
    assert ok["structuredContent"]["decision"] == "allow"
    assert ok["structuredContent"]["ticket"]["mode"] == "simulated"


@pytest.mark.parametrize("args,needle", [
    ({"market": "DOGE", "side": "long", "notional": 100}, "market must be one of"),
    ({"market": "SOL", "side": "long", "notional": 5}, "notional must be between"),
    ({"market": "SOL", "side": "long", "notional": 100, "builder_bps": 50}, "builder_bps"),
    ({"market": "SOL", "side": "long", "notional": 100, "sign": True}, "unknown argument"),
    ({"market": "SOL", "side": "long", "notional": {"x": 1}}, "wrong type"),
])
def test_bad_arguments_are_tool_errors(snap_path, args, needle):
    st, r = rpc(snap_path, {"jsonrpc": "2.0", "id": 6, "method": "tools/call",
                            "params": {"name": "rail.route", "arguments": args}})
    assert st == 200 and r["result"]["isError"] and needle in r["result"]["content"][0]["text"]


def test_protocol_errors(snap_path):
    h = functools.partial(S.handle, now=NOW)
    assert M.handle_mcp(h, snap_path, b"{not json")[1]["error"]["code"] == -32700
    assert rpc(snap_path, {"jsonrpc": "2.0", "id": 7, "method": "nope"})[1]["error"]["code"] == -32601
    assert rpc(snap_path, {"jsonrpc": "2.0", "id": 8, "method": "tools/call",
                           "params": {"name": "rail.sign"}})[1]["error"]["code"] == -32602
    assert rpc(snap_path, {"id": 9, "method": "ping"})[1]["error"]["code"] == -32600
    st, out = rpc(snap_path, [{"jsonrpc": "2.0", "id": 10, "method": "ping"},
                              {"jsonrpc": "2.0", "method": "notifications/initialized"}])
    assert st == 200 and out == [{"jsonrpc": "2.0", "id": 10, "result": {}}]


def test_stale_snapshot_is_a_tool_error_not_a_crash(snap_path):
    h = functools.partial(S.handle, now=NOW + 10_000)
    st, r = M.handle_mcp(h, snap_path, json.dumps({"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {
        "name": "rail.route", "arguments": {"market": "SOL", "side": "long", "notional": 100}}}).encode())
    assert r["result"]["isError"] and "older than" in r["result"]["content"][0]["text"]


def test_http_transport(snap_path, tmp_path):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), S.make_handler(snap_path, str(tmp_path)))
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{srv.server_address[1]}/mcp"
    try:
        def post(body: bytes, ctype="application/json"):
            req = urllib.request.Request(base, data=body, method="POST",
                                         headers={"Content-Type": ctype, "Accept": "application/json, text/event-stream"})
            try:
                with urllib.request.urlopen(req) as r:
                    return r.status, r.read()
            except urllib.error.HTTPError as e:
                return e.code, e.read()
        st, body = post(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode())
        assert st == 200 and json.loads(body)["result"]["tools"][0]["name"] == "rail.route"
        st, body = post(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}).encode())
        assert st == 202 and body == b""
        assert post(b"{}", "text/plain")[0] == 415
        assert post(b"x" * (S.MAX_MCP_BODY + 1))[0] == 413
        try:
            urllib.request.urlopen(base)
            raise AssertionError("GET should be 405")
        except urllib.error.HTTPError as e:
            assert e.code == 405
    finally:
        srv.shutdown()
