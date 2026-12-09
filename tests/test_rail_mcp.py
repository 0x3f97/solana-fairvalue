"""MCP endpoint: JSON-RPC shape, tool results equal the HTTP API, read-only, bad input handled."""
from __future__ import annotations

import functools
import json
import re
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
    assert names == ["rail_route", "rail_intent"]
    # Claude / OpenAI tool APIs and several MCP clients reject dots in tool names
    assert all(re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", n) for n in names)
    for t in r["result"]["tools"]:
        assert t["outputSchema"]["type"] == "object" and "summary" in t["outputSchema"]["required"]
        assert t["inputSchema"]["examples"] and "Example arguments" in t["description"]
        assert "USD" in t["inputSchema"]["properties"]["notional"]["description"]
        assert "basis points" in t["inputSchema"]["properties"]["builder_bps"]["description"]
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
        assert st == 200 and json.loads(body)["result"]["tools"][0]["name"] == "rail_route"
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


def call(snap_path, name, args, now=NOW):
    h = functools.partial(S.handle, now=now)
    return M.handle_mcp(h, snap_path, json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                                  "params": {"name": name, "arguments": args}}).encode())[1]["result"]


def test_dotted_names_still_work_and_results_are_idempotent(snap_path):
    a = call(snap_path, "rail.route", {"market": "SOL", "side": "long", "notional": 25000})
    b = call(snap_path, "rail_route", {"market": "SOL", "side": "long", "notional": 25000})
    assert not a.get("isError") and a == b
    assert a["structuredContent"]["quote_id"].startswith("rq_")
    c = call(snap_path, "rail_route", {"market": "SOL", "side": "long", "notional": 25001})
    assert c["structuredContent"]["quote_id"] != a["structuredContent"]["quote_id"]


def test_result_leads_with_a_plain_summary_and_matches_output_schema(snap_path):
    r = call(snap_path, "rail_route", {"market": "SOL", "side": "long", "notional": 25000, "builder_bps": 5})
    out = r["structuredContent"]
    assert r["content"][0]["text"].startswith('{"summary":')
    assert "all-in" in out["summary"] and "Simulated" in out["summary"] and "$" in out["summary"]
    props = M.TOOLS[0]["outputSchema"]["properties"]
    assert set(M.TOOLS[0]["outputSchema"]["required"]) <= set(out) and set(out) <= set(props)
    assert out["snapshot_generated_at"].endswith("Z") and out["fees"]["status"].startswith("simulated")
    i = call(snap_path, "rail_intent", {"market": "SOL", "side": "long", "notional": 80000, "max_notional": 50000})
    assert i["structuredContent"]["summary"].startswith("DENY") and set(i["structuredContent"]) <= set(
        M.TOOLS[1]["outputSchema"]["properties"])


@pytest.mark.parametrize("args,needles", [
    ({"market": "SOL", "side": "long"}, ["notional is required", "USD", "Example"]),
    ({"market": "SOL", "side": "long", "notional": "25k"}, ["plain number", "Example"]),
    ({"market": "SOL", "side": "long", "size": 3}, ["unknown argument", "notional (USD)"]),
    ({"market": "DOGE", "side": "long", "notional": 100}, ["'DOGE' is not supported", "SOL, BTC, ETH"]),
])
def test_errors_tell_the_agent_what_to_send(snap_path, args, needles):
    r = call(snap_path, "rail_route", args)
    assert r["isError"] and all(n in r["content"][0]["text"] for n in needles), r


def test_side_and_market_aliases(snap_path):
    a = call(snap_path, "rail_route", {"market": "sol-perp", "side": "buy", "notional": 25000})
    b = call(snap_path, "rail_route", {"market": "SOL", "side": "long", "notional": 25000})
    assert a["structuredContent"]["plan"] == b["structuredContent"]["plan"]


def test_stale_snapshot_error_says_when_to_retry(snap_path):
    r = call(snap_path, "rail_route", {"market": "SOL", "side": "long", "notional": 100}, now=NOW + 10_000)
    assert r["isError"] and "retry in" in r["content"][0]["text"]


def test_rate_limiter_bucket():
    t = [0.0]
    rl = S.RateLimiter(burst=3, per_s=1.0, clock=lambda: t[0])
    assert [rl.take("a") for _ in range(3)] == [0, 0, 0]
    assert rl.take("a") == pytest.approx(1.0) and rl.take("b") == 0
    t[0] = 1.0
    assert rl.take("a") == 0


def test_http_rate_limit_logs_and_healthz(snap_path, tmp_path):
    logs = []
    srv = ThreadingHTTPServer(("127.0.0.1", 0), S.make_handler(snap_path, str(tmp_path),
                                                              S.RateLimiter(burst=2, per_s=0.001), logs.append))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "rail_route", "arguments": {"market": "SOL", "side": "long", "notional": 100}}}).encode()
    try:
        codes = []
        for _ in range(3):
            req = urllib.request.Request(base + "/mcp", data=body, method="POST",
                                         headers={"Content-Type": "application/json", "CF-Connecting-IP": "203.0.113.9"})
            try:
                with urllib.request.urlopen(req) as r:
                    codes.append(r.status)
            except urllib.error.HTTPError as e:
                codes.append(e.code)
                assert int(e.headers["Retry-After"]) >= 1 and "rate limited" in json.loads(e.read())["error"]["message"]
        assert codes == [200, 200, 429]
        assert [l["status"] for l in logs] == [200, 200, 429] and logs[0]["tools"] == ["rail_route"]
        assert "203.0.113.9" not in json.dumps(logs) and "127.0.0.1" not in json.dumps(logs)
        with urllib.request.urlopen(base + "/healthz") as r:  # health is never rate limited
            h = json.loads(r.read())
        assert h["ok"] and h["version"] == S.VERSION and "SOL" in h["markets"]
    finally:
        srv.shutdown()


def test_uptime_probe_and_ring(tmp_path):
    from rail import uptime as U
    ok_route = {"result": {"structuredContent": {"ok": True}}}

    def fake(answers):
        it = iter(answers)
        return lambda url, body, timeout: next(it)
    state = str(tmp_path / "rail_uptime.json")
    r = U.probe("https://x", req=fake([(200, {"ok": True}, 50.0), (200, ok_route, 120.0)]))
    assert r["ok"] and r["mcp_ms"] == 120.0
    U.record(state, r)
    bad = U.probe("https://x", req=fake([(503, {"ok": False}, 5.0)]))
    assert not bad["ok"] and bad["why"] == "healthz 503"
    st = U.record(state, {**bad, "ts": r["ts"] + 60})
    assert st["uptime_24h"] == 0.5 and st["fail_streak"] == 1 and st["mcp_ms_p50_24h"] == 120.0
    err = U.probe("https://x", req=fake([(200, {"ok": True}, 1.0),
                                         (200, {"result": {"isError": True, "content": [{"text": "stale"}]}}, 1.0)]))
    assert not err["ok"] and "stale" in err["why"]
    assert U.summary(state)["checks_24h"] == 2
