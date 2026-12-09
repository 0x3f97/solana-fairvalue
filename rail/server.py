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
GET /healthz   snapshot age, per-market venue errors, deployed commit. 503 when the snapshot is missing or stale.
GET /quickstart, /skill.md   onboarding for people and agents.
    422 bad parameter (message says what to send), 429 rate limited (Retry-After), 503 snapshot missing or older than
    STALE_AFTER_S (Retry-After).

Every API/MCP request is logged as one JSON line on stdout (journald): path, tool, status, ms, MCP client name and a
salted hash of the client address. No raw IPs, no request bodies.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import mimetypes
import os
import secrets
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from sfv.snapshot import load

from . import mcp as M
from . import router as R
from . import uptime as U
from . import venues as V

RETRY_AFTER_S = 30
MAX_MCP_BODY = 64 * 1024
SOCKET_TIMEOUT_S = 15          # a client that stalls mid-request is dropped
RATE_BURST = 60                # per client: 60 requests at once, refilled at RATE_PER_S
RATE_PER_S = 2.0               # = 120 requests / minute sustained
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VERSION = "0.3.0"
mimetypes.add_type("text/markdown", ".md")
mimetypes.add_type("text/plain", ".txt")


def deployed_commit() -> str | None:
    try:
        with open(os.path.join(_ROOT, "DEPLOYED_COMMIT")) as f:
            return f.read().strip()[:12] or None
    except OSError:
        return None


class RateLimiter:
    """Token bucket per client key. Thread-safe; forgets idle clients so memory stays bounded."""

    def __init__(self, burst: float = RATE_BURST, per_s: float = RATE_PER_S, clock=time.monotonic):
        self.burst, self.per_s, self.clock = burst, per_s, clock
        self.b: dict[str, tuple[float, float]] = {}
        self.lock = threading.Lock()

    def take(self, key: str) -> float:
        """0 = allowed; otherwise seconds until the next request would be allowed."""
        now = self.clock()
        with self.lock:
            if len(self.b) > 50_000:
                self.b = {k: v for k, v in self.b.items() if now - v[1] < 120}
            tokens, last = self.b.get(key, (self.burst, now))
            tokens = min(self.burst, tokens + (now - last) * self.per_s)
            if tokens < 1:
                self.b[key] = (tokens, now)
                return (1 - tokens) / self.per_s
            self.b[key] = (tokens - 1, now)
            return 0.0


def _num(q: dict, key: str, lo: float, hi: float, default=None, required=False):
    raw = (q.get(key) or "").strip()
    unit = UNITS.get(key, "")
    if not raw:
        if required:
            raise ValueError(f"{key} is required: {unit}, between {lo:,.0f} and {hi:,.0f}")
        return default
    try:
        v = float(raw.replace(",", "").replace("_", ""))
    except ValueError:
        raise ValueError(f"{key} must be a plain number ({unit}), got '{raw[:20]}'") from None
    if v != v or not lo <= v <= hi:
        raise ValueError(f"{key} must be between {lo:,.0f} and {hi:,.0f} ({unit}), got {raw[:20]}")
    return v


UNITS = {"notional": "position size in USD", "builder_bps": "basis points of notional, 5 = 0.05%",
         "leverage": "x", "max_notional": "USD", "max_leverage": "x", "max_cost_bps": "basis points of notional"}


SIDE_ALIASES = {"buy": "long", "sell": "short", "l": "long", "s": "short"}


def parse_order(q: dict) -> dict:
    sym = (q.get("market") or "SOL").strip().upper().removesuffix("-PERP").removesuffix("USD").removesuffix("-")
    if sym not in V.MARKETS:
        raise ValueError(f"market '{q.get('market')}' is not supported: market must be one of {', '.join(V.MARKETS)}")
    side = (q.get("side") or "long").strip().lower()
    side = SIDE_ALIASES.get(side, side)
    if side not in V.SIDES:
        raise ValueError(f"side must be long or short (got '{q.get('side')}')")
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
        return None, (503, {"error": "venue data not available yet", "retry_after_seconds": RETRY_AFTER_S})
    age = now - float(snap["generated_at"])
    if age > R.STALE_AFTER_S:
        return None, (503, {"error": f"venue data is {int(age)} s old, older than the {R.STALE_AFTER_S} s limit",
                            "age_seconds": int(age), "retry_after_seconds": RETRY_AFTER_S})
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
        mk = snap.get("markets") or {}
        jq = [float((m.get("venues", {}).get("jupiter") or {}).get("quotes_read_at") or 0) for m in mk.values()]
        return 200, {"ok": True, "version": VERSION, "commit": deployed_commit(),
                     "age_seconds": int(now - float(snap["generated_at"])), "stale_after_seconds": R.STALE_AFTER_S,
                     "jupiter_quotes_age_seconds": int(now - min(jq)) if jq and min(jq) else None,
                     "markets": {s: {"ref": m.get("ref"), "venues": sorted((m.get("venues") or {}).keys()),
                                     "errors": m.get("errors") or {}} for s, m in mk.items()},
                     "uptime": U.summary(os.path.join(os.path.dirname(snapshot_path) or ".", "rail_uptime.json"))}
    try:
        if path == "/v1/rail/route":
            order = parse_order(q)
        elif path == "/v1/rail/intent":
            order, policy = parse_order(q), parse_policy(q)
        elif path == "/v1/rail/board":
            bps = _num(q, "builder_bps", 0, R.MAX_BUILDER_BPS, default=5.0)
        else:
            return 404, {"error": "not found. Endpoints: /v1/rail/route, /v1/rail/intent, /v1/rail/board, /mcp, /healthz"}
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


def _log(rec: dict) -> None:
    try:
        sys.stdout.write(json.dumps(rec, separators=(",", ":")) + "\n")
        sys.stdout.flush()
    except (OSError, ValueError):
        pass


def make_handler(snapshot_path: str, static_dir: str, limiter: RateLimiter | None = None, log=_log):
    root = os.path.realpath(static_dir)
    limiter = limiter or RateLimiter()
    salt = secrets.token_bytes(16)  # per process: client hashes cannot be joined across restarts or reversed

    class H(BaseHTTPRequestHandler):
        server_version = f"perps-rail/{VERSION}"
        sys_version = ""
        timeout = SOCKET_TIMEOUT_S

        def log_message(self, *a):  # the default writes raw client IPs to stderr; we log our own JSON line
            pass

        def _client(self) -> str:
            # Only cloudflared (on localhost) connects; it sets CF-Connecting-IP to the real client.
            ip = self.headers.get("CF-Connecting-IP") or self.client_address[0]
            return hashlib.sha256(salt + ip.encode()).hexdigest()[:12]

        def _limited(self, head=False) -> bool:
            wait = limiter.take(self._client())
            if not wait:
                return False
            secs = max(1, int(wait + 0.999))
            body = {"jsonrpc": "2.0", "id": None, "error": {"code": -32029, "message": (
                f"rate limited: {RATE_BURST} requests burst, {int(RATE_PER_S * 60)}/min per client. "
                f"Retry in {secs} s.")}}
            self._send(429, json.dumps(body).encode(), "application/json; charset=utf-8",
                       {"Retry-After": str(secs), "Access-Control-Allow-Origin": "*"}, head)
            self._rec["status"] = 429
            return True

        def _start(self, method):
            self._t0 = time.perf_counter()
            self._rec = {"ts": round(time.time(), 3), "m": method, "path": urlparse(self.path).path[:80],
                         "c": self._client(), "ua": (self.headers.get("User-Agent") or "")[:60]}

        def _finish(self, status=None):
            r = self._rec
            if status is not None:
                r.setdefault("status", status)
            r["ms"] = round((time.perf_counter() - self._t0) * 1000, 2)
            log(r)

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
            self._start("POST")
            try:
                self._post()
            finally:
                self._finish()

        def _post(self):
            p = urlparse(self.path).path.rstrip("/")
            if p != "/mcp":
                self._rec["status"] = 404
                return self._send(404, b'{"error":"not found: POST JSON-RPC to /mcp"}', "application/json; charset=utf-8")
            if self._limited():
                return
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype != "application/json":
                self._rec["status"] = 415
                return self._send(415, b'{"error":"Content-Type must be application/json"}',
                                  "application/json; charset=utf-8")
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = -1
            if not 0 < n <= MAX_MCP_BODY:
                self._rec["status"] = 413 if n > MAX_MCP_BODY else 400
                return self._send(413 if n > MAX_MCP_BODY else 400, b'{"error":"bad Content-Length"}',
                                  "application/json; charset=utf-8")
            ctx: dict = {}
            st, body = M.handle_mcp(handle, snapshot_path, self.rfile.read(n), ctx)
            self._rec.update(status=st, rpc=ctx.get("methods", [])[:5], tools=ctx.get("tools", [])[:5] or None,
                             client=ctx.get("client"))
            if isinstance(body, dict) and (body.get("result") or {}).get("isError"):
                self._rec["tool_error"] = body["result"]["content"][0]["text"][:120]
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
                return self._send(405, json.dumps({"error": (
                    "This is an MCP server (Streamable HTTP). POST JSON-RPC to this URL, or add it to your MCP client: "
                    f"{M.QUICKSTART}. No SSE stream is offered.")}).encode(),
                    "application/json; charset=utf-8", {"Allow": "POST, OPTIONS"}, head)
            if p.startswith("/v1/") or p == "/healthz":
                self._start("HEAD" if head else "GET")
                try:
                    if p != "/healthz" and self._limited(head):
                        return
                    st, body = handle(snapshot_path, p, u.query)
                    self._rec["status"] = st
                    extra = {"Access-Control-Allow-Origin": "*"}
                    if st == 503:
                        extra["Retry-After"] = str(RETRY_AFTER_S)
                    return self._send(st, json.dumps(body, separators=(",", ":")).encode(),
                                      "application/json; charset=utf-8", extra, head)
                finally:
                    if p != "/healthz":  # uptime probes would drown the log
                        self._finish()
            rel = "index.html" if p == "/" else p.lstrip("/")
            if "." not in os.path.basename(rel):
                rel += ".html"  # /quickstart -> quickstart.html
            full = os.path.realpath(os.path.join(root, rel))
            if not full.startswith(root + os.sep) or not os.path.isfile(full):
                return self._send(404, b'{"error":"not found"}', "application/json; charset=utf-8", head=head)
            with open(full, "rb") as f:
                data = f.read()
            ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
            if ctype.startswith("text/") or ctype in ("application/javascript", "image/svg+xml", "application/json"):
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
    srv.daemon_threads = True
    _log({"event": "start", "version": VERSION, "commit": deployed_commit(), "port": a.port})
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
