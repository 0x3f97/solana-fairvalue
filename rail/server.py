"""Server: routes against the writer's snapshot and serves the page. Never calls an upstream API; never signs.

    python -m rail.server --snapshot data/rail.json --static rail_static --host 127.0.0.1 --port 8084

GET /v1/rail/route?market=SOL&side=long&notional=25000&builder_bps=5
    Per-venue all-in entry cost (bps vs the common reference price), the cheapest single venue or two-venue split,
    the builder and protocol fee, and the same order through a Hyperliquid wallet for comparison.
GET /v1/rail/intent?market=SOL&side=long&notional=25000&leverage=5&builder_bps=5
                   &max_notional=10000&max_leverage=10&markets=SOL,BTC&max_cost_bps=15
    Agent gate: the policy is checked before routing; returns allow/deny, reasons and a SIMULATED ticket.
GET /v1/rail/board?builder_bps=5   every market x side x standard size.
POST /mcp   MCP (Streamable HTTP, stateless, JSON responses): tools rail.route and rail.intent. See rail/mcp.py.
GET /healthz
    422 bad parameter, 503 snapshot missing or older than 10 minutes.
"""
from __future__ import annotations

import argparse
import json
import mimetypes
import os
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from sfv.snapshot import load

from . import mcp as M
from . import router as R
from . import venues as V

RETRY_AFTER_S = 60
MAX_MCP_BODY = 64 * 1024


def _num(q: dict, key: str, lo: float, hi: float, default=None, required=False):
    raw = (q.get(key) or "").strip()
    if not raw:
        if required:
            raise ValueError(f"{key} is required")
        return default
    try:
        v = float(raw)
    except ValueError:
        raise ValueError(f"{key} must be a number") from None
    if v != v or not lo <= v <= hi:
        raise ValueError(f"{key} must be between {lo:g} and {hi:g}")
    return v


def parse_order(q: dict) -> dict:
    sym = (q.get("market") or "SOL").strip().upper()
    if sym not in V.MARKETS:
        raise ValueError(f"market must be one of {', '.join(V.MARKETS)}")
    side = (q.get("side") or "long").strip().lower()
    if side not in V.SIDES:
        raise ValueError("side must be long or short")
    return {"symbol": sym, "side": side,
            "notional": _num(q, "notional", 10, R.MAX_NOTIONAL, required=True),
            "leverage": _num(q, "leverage", 1, 250, default=1.0),
            "builder_bps": _num(q, "builder_bps", 0, R.MAX_BUILDER_BPS, default=5.0)}


def parse_policy(q: dict) -> dict:
    mk = [s.strip().upper() for s in (q.get("markets") or "").split(",") if s.strip()]
    bad = [s for s in mk if s not in V.MARKETS]
    if bad:
        raise ValueError(f"unknown market in markets: {','.join(bad)}")
    return {"markets": mk, "max_notional": _num(q, "max_notional", 0, 1e9),
            "max_leverage": _num(q, "max_leverage", 1, 250), "max_cost_bps": _num(q, "max_cost_bps", -100, 1000)}


def fresh_snapshot(path: str, now: float):
    snap = load(path)
    if snap is None:
        return None, (503, {"error": "snapshot not available"})
    age = now - float(snap["generated_at"])
    if age > R.STALE_AFTER_S:
        return None, (503, {"error": f"snapshot older than {R.STALE_AFTER_S} s", "age_seconds": int(age)})
    return snap, None


def meta(snap: dict, now: float) -> dict:
    out = {"generated_at": int(snap["generated_at"]), "age_seconds": int(now - float(snap["generated_at"])),
           "read_only": True, "protocol_fee_bps": R.PROTOCOL_FEE_BPS, "max_builder_bps": R.MAX_BUILDER_BPS,
           "markets": {}}
    for sym, m in (snap.get("markets") or {}).items():
        out["markets"][sym] = {
            "ref": m.get("ref"), "mids": m.get("mids"), "errors": m.get("errors"),
            "day_volume_usd": {k: v.get("day_volume_usd") for k, v in m["venues"].items()}}
    return out


def handle(snapshot_path: str, path: str, query: str, now: float | None = None) -> tuple[int, dict]:
    now = now or time.time()
    q = {k: v[-1] for k, v in parse_qs(query, keep_blank_values=True).items()}
    if path == "/healthz":
        snap, err = fresh_snapshot(snapshot_path, now)
        if err:
            return err[0], {"ok": False, **err[1]}
        return 200, {"ok": True, "age_seconds": int(now - float(snap["generated_at"]))}
    try:
        if path == "/v1/rail/route":
            order = parse_order(q)
        elif path == "/v1/rail/intent":
            order, policy = parse_order(q), parse_policy(q)
        elif path == "/v1/rail/board":
            bps = _num(q, "builder_bps", 0, R.MAX_BUILDER_BPS, default=5.0)
        else:
            return 404, {"error": "not found"}
    except ValueError as e:
        return 422, {"error": str(e)}
    snap, err = fresh_snapshot(snapshot_path, now)
    if err:
        return err
    base = meta(snap, now)
    if path == "/v1/rail/route":
        return 200, {**base, "route": R.route(snap, order["symbol"], order["side"], order["notional"],
                                               order["builder_bps"], now)}
    if path == "/v1/rail/intent":
        return 200, {**base, "gate": R.gate(snap, order, policy, now)}
    return 200, {**base, "builder_bps": bps, "board": R.board(snap, bps, now)}


def make_handler(snapshot_path: str, static_dir: str):
    root = os.path.realpath(static_dir)

    class H(BaseHTTPRequestHandler):
        server_version = "perps-rail/0.1"

        def _send(self, status, body: bytes, ctype: str, extra=None, head=False):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store" if ctype.startswith("application/json") else "public, max-age=60")
            self.send_header("X-Content-Type-Options", "nosniff")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if not head:
                self.wfile.write(body)

        def do_POST(self):
            p = urlparse(self.path).path.rstrip("/")
            if p != "/mcp":
                return self._send(404, b'{"error":"not found"}', "application/json; charset=utf-8")
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype != "application/json":
                return self._send(415, b'{"error":"Content-Type must be application/json"}',
                                  "application/json; charset=utf-8")
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = -1
            if not 0 < n <= MAX_MCP_BODY:
                return self._send(413 if n > MAX_MCP_BODY else 400, b'{"error":"bad Content-Length"}',
                                  "application/json; charset=utf-8")
            st, body = M.handle_mcp(handle, snapshot_path, self.rfile.read(n))
            cors = {"Access-Control-Allow-Origin": "*"}
            if body is None:
                return self._send(st, b"", "application/json; charset=utf-8", cors)
            return self._send(st, json.dumps(body, separators=(",", ":")).encode(),
                              "application/json; charset=utf-8", cors)

        def do_OPTIONS(self):
            self._send(204, b"", "text/plain", {
                "Access-Control-Allow-Origin": "*", "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
                "Access-Control-Allow-Headers": "Content-Type, Accept, Mcp-Protocol-Version, Mcp-Session-Id"})

        def do_HEAD(self):
            self.do_GET(head=True)

        def do_GET(self, head=False):
            u = urlparse(self.path)
            p = u.path.rstrip("/") or "/"
            if p == "/mcp":
                return self._send(405, b'{"error":"POST JSON-RPC to /mcp; no SSE stream is offered"}',
                                  "application/json; charset=utf-8", {"Allow": "POST, OPTIONS"}, head)
            if p.startswith("/v1/") or p == "/healthz":
                st, body = handle(snapshot_path, p, u.query)
                extra = {"Access-Control-Allow-Origin": "*"}
                if st == 503:
                    extra["Retry-After"] = str(RETRY_AFTER_S)
                return self._send(st, json.dumps(body, separators=(",", ":")).encode(),
                                  "application/json; charset=utf-8", extra, head)
            rel = "index.html" if p == "/" else p.lstrip("/")
            full = os.path.realpath(os.path.join(root, rel))
            if not full.startswith(root + os.sep) or not os.path.isfile(full):
                return self._send(404, b'{"error":"not found"}', "application/json; charset=utf-8", head=head)
            with open(full, "rb") as f:
                data = f.read()
            ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
            if ctype.startswith("text/") or ctype in ("application/javascript", "image/svg+xml"):
                ctype += "; charset=utf-8"
            return self._send(200, data, ctype, head=head)

    return H


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m rail.server")
    ap.add_argument("--snapshot", default="data/rail.json")
    ap.add_argument("--static", default=os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                                     "rail_static"))
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8084)
    a = ap.parse_args(argv)
    srv = ThreadingHTTPServer((a.host, a.port), make_handler(a.snapshot, a.static))
    print(f"perps-rail on http://{a.host}:{a.port} (snapshot {a.snapshot})", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
