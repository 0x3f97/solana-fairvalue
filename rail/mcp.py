"""MCP (Model Context Protocol) endpoint for the Rail: Streamable HTTP, stateless, JSON responses only.

    POST https://rail.ftkai.io/mcp     JSON-RPC 2.0 (single message or batch)

Tools (read-only; nothing is built, signed or sent):
    rail_route   cheapest Solana venue or Phoenix + Jupiter split for a perp order, builder + protocol fee, and the
                 same order through a Hyperliquid wallet for comparison.
    rail_intent  the agent gate: spend policy checked first, then the route; allow/deny with reasons and a
                 SIMULATED ticket.

Tool names use underscores because several MCP clients and the Claude / OpenAI tool APIs only accept
^[a-zA-Z0-9_-]{1,64}$. The original dotted names (rail.route, rail.intent) are still accepted by tools/call.

Both tools wrap exactly the same code as GET /v1/rail/route and /v1/rail/intent, so the numbers match the page.
Same arguments within one snapshot give the same result and the same quote_id (idempotent, safe to retry).
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone

PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
SERVER_INFO = {"name": "perps-rail", "title": "Perps Rail", "version": "0.3.0",
               "websiteUrl": "https://rail.ftkai.io/quickstart",
               "icons": [{"src": "https://rail.ftkai.io/icon.svg", "mimeType": "image/svg+xml", "sizes": ["any"]}]}
QUICKSTART = "https://rail.ftkai.io/quickstart"
INSTRUCTIONS = (
    "Perps Rail prices a perpetual-futures order on Solana venues (Phoenix order book, Jupiter Perps pool, or a split "
    "of the two) and adds a builder fee for the wallet, app or agent that sends the order. Use rail_route to answer "
    "'where is it cheapest and what does it cost all-in'; use rail_intent when the order must first pass a spend "
    "policy (market allowlist, size cap, leverage cap, cost cap). Units: notional and *_usd are US dollars of position "
    "size; *_bps are basis points of notional (1 bp = 0.01%); positive cost = worse than the reference price. Quote "
    "all_in_usd / all_in_bps to the user. Read-only simulation on venue data refreshed every 20 s: nothing is built, "
    "signed or sent, and no wallet is needed.")

_MARKETS = ["SOL", "BTC", "ETH"]
_ORDER = {
    "market": {"type": "string", "enum": _MARKETS, "description": "Perp market (base asset). Case-insensitive.",
               "examples": ["SOL"]},
    "side": {"type": "string", "enum": ["long", "short"],
             "description": "long = buy the perp, short = sell it. 'buy'/'sell' are accepted too.",
             "examples": ["long"]},
    "notional": {"type": "number", "minimum": 10, "maximum": 1_000_000,
                 "description": "Position size in USD (notional, not collateral, not coins). 10 to 1,000,000.",
                 "examples": [25000]},
    "builder_bps": {"type": "number", "minimum": 0, "maximum": 10, "default": 5,
                    "description": ("Builder fee in basis points of notional (0-10; 5 = 0.05%) paid to whoever sends "
                                    "the order. Included in all_in_*. Pass 0 to see the raw venue cost."),
                    "examples": [5]},
    "leverage": {"type": "number", "minimum": 1, "maximum": 250, "default": 1,
                 "description": "Leverage (x). Does not change entry cost; rail_intent checks it against max_leverage."},
}
_POLICY = {
    "markets": {"type": "array", "items": {"type": "string", "enum": _MARKETS},
                "description": "Market allowlist, e.g. [\"SOL\",\"ETH\"]. Omit or [] = any market."},
    "max_notional": {"type": "number", "minimum": 0, "description": "Largest allowed order, USD notional."},
    "max_leverage": {"type": "number", "minimum": 1, "maximum": 250, "description": "Largest allowed leverage (x)."},
    "max_cost_bps": {"type": "number", "minimum": -100, "maximum": 1000,
                     "description": "Cap on all_in_bps (venue cost + builder + protocol fee), basis points."},
}
_BPS = "basis points of notional; positive = cost vs the reference price, negative = better than it"
_ROUTE_OUT = {
    "summary": {"type": "string", "description": "One-line answer in plain English."},
    "mode": {"type": "string", "const": "simulated"},
    "quote_id": {"type": "string", "description": "Same arguments + same snapshot = same id."},
    "snapshot_generated_at": {"type": "string", "description": "UTC time the venue data was read."},
    "snapshot_age_seconds": {"type": "integer"},
    "ok": {"type": "boolean", "description": "false = no Solana venue can take this order now (see error)."},
    "error": {"type": "string"},
    "symbol": {"type": "string"}, "side": {"type": "string"},
    "notional": {"type": "number", "description": "USD."},
    "ref": {"type": "number", "description": "Reference price, USD per coin: median mid of Phoenix, Hyperliquid, Jupiter."},
    "plan": {"type": "object", "description": ("Chosen execution: type 'single' (venue) or 'split' (legs with USD per "
                                               "venue). cost_bps / cost_usd = venue cost only (price vs ref + venue fee).")},
    "all_in_bps": {"type": "number", "description": f"Venue cost + builder fee + protocol fee, {_BPS}."},
    "all_in_usd": {"type": "number", "description": "all_in_bps in USD. The number to quote."},
    "fees": {"type": "object", "description": "builder_bps/usd, protocol_bps/usd (1 bp), status of the fee rails."},
    "venues": {"type": "array", "items": {"type": "object"},
               "description": (f"Per venue: exec_price (USD), impact_bps (exec price vs ref, incl. the venue's own "
                               f"price basis), fee_bps (taker/open fee), cost_bps = impact + fee ({_BPS}), cost_usd, "
                               f"routable (Hyperliquid is reference only).")},
    "saves_vs_worst_venue_usd": {"type": "number"},
    "vs_hyperliquid_wallet": {"type": "object", "description": ("Same order via a Hyperliquid wallet: venue_cost_bps "
                                                                "+ wallet_fee_bps (5) = bps; delta_usd > 0 means the "
                                                                "Rail is cheaper.")},
}
TOOLS = [
    {
        "name": "rail_route",
        "title": "Price a Solana perp order across venues",
        "description": (
            "Find the cheapest way to open a perpetual-futures position on Solana for a USD order size: Phoenix order "
            "book, Jupiter Perps pool, or a split of the two. Returns each venue's entry cost, the chosen plan, the "
            "builder and 1 bp protocol fee, and the same order through a Hyperliquid wallet for comparison.\n"
            "Units: notional and *_usd are US dollars of position size; *_bps are basis points of notional "
            "(1 bp = 0.01%); positive cost = you pay vs the reference price (ref, USD per coin: median mid of "
            "Phoenix, Hyperliquid and Jupiter), negative = you fill better than it.\n"
            "Quote all_in_usd / all_in_bps (venue cost + builder fee + protocol fee); plan.cost_* is venue cost only. "
            "builder_bps defaults to 5; pass 0 for the raw venue cost.\n"
            "Read-only simulation on public venue data refreshed every 20 s (see snapshot_age_seconds); nothing is "
            "built, signed or sent. Safe to retry. Accuracy vs live executable: venue cost within ~2 bps (median), "
            "~5 bps (p90).\n"
            "Example arguments: {\"market\": \"SOL\", \"side\": \"long\", \"notional\": 25000}"),
        "inputSchema": {"type": "object", "properties": _ORDER, "required": ["market", "side", "notional"],
                        "additionalProperties": False,
                        "examples": [{"market": "SOL", "side": "long", "notional": 25000},
                                     {"market": "BTC", "side": "short", "notional": 250000, "builder_bps": 0}]},
        "outputSchema": {"type": "object", "properties": _ROUTE_OUT, "required": ["summary", "mode", "ok"]},
        "annotations": {"title": "Price a Solana perp order", "readOnlyHint": True, "destructiveHint": False,
                        "idempotentHint": True, "openWorldHint": False},
    },
    {
        "name": "rail_intent",
        "title": "Check an order against a spend policy, then route it",
        "description": (
            "Agent spend gate for a Solana perp order. The policy (market allowlist, max notional, max leverage, max "
            "all-in cost) is checked BEFORE routing; returns decision 'allow' or 'deny' with reasons, the route (same "
            "fields as rail_route) and, on allow, a SIMULATED ticket with the legs and fees.\n"
            "Units as in rail_route: USD notional, basis points of notional. Omitted policy fields are not checked.\n"
            "Read-only: nothing is built, signed or sent. Safe to retry.\n"
            "Example arguments: {\"market\": \"SOL\", \"side\": \"long\", \"notional\": 25000, \"leverage\": 5, "
            "\"markets\": [\"SOL\", \"ETH\"], \"max_notional\": 50000, \"max_leverage\": 10, \"max_cost_bps\": 15}"),
        "inputSchema": {"type": "object", "additionalProperties": False, "required": ["market", "side", "notional"],
                        "properties": {**_ORDER, **_POLICY},
                        "examples": [{"market": "SOL", "side": "long", "notional": 25000, "leverage": 5,
                                      "markets": ["SOL", "ETH"], "max_notional": 50000, "max_leverage": 10,
                                      "max_cost_bps": 15}]},
        "outputSchema": {"type": "object", "required": ["summary", "mode", "decision"], "properties": {
            "summary": _ROUTE_OUT["summary"], "mode": _ROUTE_OUT["mode"], "quote_id": _ROUTE_OUT["quote_id"],
            "snapshot_generated_at": _ROUTE_OUT["snapshot_generated_at"],
            "snapshot_age_seconds": _ROUTE_OUT["snapshot_age_seconds"],
            "decision": {"type": "string", "enum": ["allow", "deny"]},
            "reasons": {"type": "array", "items": {"type": "string"}, "description": "Why it was denied (empty on allow)."},
            "intent": {"type": "object"}, "policy": {"type": "object"},
            "route": {"type": ["object", "null"], "description": "rail_route result; null when denied before routing."},
            "ticket": {"type": "object", "description": "On allow: simulated legs (USD per venue) and fees."}}},
        "annotations": {"title": "Policy-gated perp route", "readOnlyHint": True, "destructiveHint": False,
                        "idempotentHint": True, "openWorldHint": False},
    },
]
ALIASES = {"rail.route": "rail_route", "rail.intent": "rail_intent", "route": "rail_route", "intent": "rail_intent"}
_PATH = {"rail_route": "/v1/rail/route", "rail_intent": "/v1/rail/intent"}
_KEYS = {"rail_route": set(_ORDER), "rail_intent": set(_ORDER) | set(_POLICY)}


def _err(mid, code: int, message: str, data: dict | None = None) -> dict:
    e = {"code": code, "message": message}
    if data:
        e["data"] = data
    return {"jsonrpc": "2.0", "id": mid, "error": e}


def _to_query(name: str, args: dict) -> dict:
    """Tool arguments -> the query dict the HTTP handler already validates."""
    extra = set(args) - _KEYS[name]
    if extra:
        hint = " Order size goes in notional (USD)." if extra & {"size", "amount", "qty", "quantity", "usd"} else ""
        raise ValueError(f"unknown argument(s): {', '.join(sorted(extra))}. {name} takes: "
                         f"{', '.join(sorted(_KEYS[name]))}.{hint}")
    q = {}
    for k, v in args.items():
        if v is None:
            continue
        if k == "markets":
            if isinstance(v, str):
                v = [s for s in v.split(",")]
            if not isinstance(v, list) or not all(isinstance(s, str) for s in v):
                raise ValueError('markets must be an array of market names, e.g. ["SOL", "ETH"]')
            v = ",".join(v)
        elif isinstance(v, bool) or not isinstance(v, (str, int, float)):
            want = "a string" if k in ("market", "side") else "a number"
            raise ValueError(f"{k} has the wrong type: expected {want}, got {type(v).__name__}")
        q[k] = str(v)
    return q


def _iso(ts) -> str | None:
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError):
        return None


def quote_id(name: str, q: dict, generated_at) -> str:
    key = json.dumps([name, sorted(q.items()), generated_at], separators=(",", ":"))
    return "rq_" + hashlib.sha256(key.encode()).hexdigest()[:16]


def _usd(x) -> str:
    return f"${x:,.2f}"


def summarize(name: str, out: dict) -> str:
    r = out if name == "rail_route" else out.get("route")
    if name == "rail_intent" and out.get("decision") == "deny":
        return "DENY: " + "; ".join(out.get("reasons") or ["policy"]) + ". Nothing was routed or sent."
    if not r or not r.get("ok"):
        return ("No Solana venue can take this order right now" + (f": {r.get('error')}" if r else "") +
                ". Try a smaller notional or another market.")
    p = r["plan"]
    where = (" + ".join(f"{l['label']} {_usd(l['usd'])}" for l in p["legs"]) if p["type"] == "split"
             else f"{p['label']} (single venue)")
    side = "long" if r["side"] == "long" else "short"
    s = (f"{r['symbol']} {side} {_usd(r['notional'])}: best = {where}, venue cost {p['cost_bps']:.2f} bps "
         f"({_usd(p['cost_usd'])}); + builder {r['fees']['builder_bps']:g} bps + protocol "
         f"{r['fees']['protocol_bps']:g} bp = all-in {r['all_in_bps']:.2f} bps ({_usd(r['all_in_usd'])}).")
    hl = r.get("vs_hyperliquid_wallet")
    if hl:
        s += (f" For comparison only (not routable from Solana), the same order through a Hyperliquid wallet would cost "
              f"{hl['bps']:.2f} bps ({_usd(hl['usd'])}), "
              f"{'more' if hl['delta_usd'] > 0 else 'less'} than this route.")
    if name == "rail_intent":
        s = "ALLOW. " + s
    return s + " Simulated; nothing sent."


def call_tool(handle, snapshot_path: str, name: str, args: dict) -> dict:
    """Run a tool through the shared HTTP handler. Errors come back as tool results with isError (per MCP)."""
    from urllib.parse import urlencode
    name = ALIASES.get(name, name)
    if name not in _PATH:
        raise KeyError(name)
    try:
        q = _to_query(name, args or {})
    except ValueError as e:
        return _tool_error(str(e) + f" Example: {json.dumps(TOOLS[0 if name == 'rail_route' else 1]['inputSchema']['examples'][0])}")
    status, body = handle(snapshot_path, _PATH[name], urlencode(q))
    if status != 200:
        msg = body.get("error") or f"HTTP {status}"
        if status == 503:
            msg += f". Venue data is refreshing; retry in {body.get('retry_after_seconds', 30)} s."
        elif status == 422 and "Example" not in msg:
            msg += f" Example: {json.dumps(TOOLS[0 if name == 'rail_route' else 1]['inputSchema']['examples'][0])}"
        return _tool_error(msg, body)
    inner = body["route"] if name == "rail_route" else body["gate"]
    out = {"summary": "", "mode": "simulated", "quote_id": quote_id(name, q, body.get("generated_at")),
           "snapshot_generated_at": _iso(body.get("generated_at")), "snapshot_age_seconds": body.get("age_seconds"),
           **inner}
    out["summary"] = summarize(name, out)
    return {"content": [{"type": "text", "text": json.dumps(out, separators=(",", ":"))}],
            "structuredContent": out}


def _tool_error(msg: str, body: dict | None = None) -> dict:
    return {"isError": True, "content": [{"type": "text", "text": msg}]}


def _one(handle, snapshot_path: str, msg, ctx: dict | None = None) -> dict | None:
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
        if isinstance(msg, dict) and ("result" in msg or "error" in msg):
            return None  # a response from the client; nothing to answer
        return _err(msg.get("id") if isinstance(msg, dict) else None, -32600,
                    'invalid request: send a JSON-RPC 2.0 object with "jsonrpc": "2.0", "method" and "id"')
    mid, method, params = msg.get("id"), msg["method"], msg.get("params") or {}
    if ctx is not None:
        ctx.setdefault("methods", []).append(method)
    is_notification = "id" not in msg
    if is_notification:
        return None
    if not isinstance(params, dict):
        return _err(mid, -32602, "params must be an object")
    if method == "initialize":
        want = params.get("protocolVersion")
        ver = want if want in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
        if ctx is not None:
            ci = params.get("clientInfo") or {}
            ctx["client"] = f"{ci.get('name', '?')}/{ci.get('version', '?')}"[:80]
        return {"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": ver, "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": SERVER_INFO, "instructions": INSTRUCTIONS}}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": mid, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": mid, "result": {"tools": TOOLS}}
    if method == "tools/call":
        name, args = params.get("name"), params.get("arguments") or {}
        if ctx is not None:
            ctx.setdefault("tools", []).append(str(name)[:40])
        if not isinstance(args, dict):
            return _err(mid, -32602, "arguments must be an object, e.g. {\"market\": \"SOL\", \"side\": \"long\", "
                                     "\"notional\": 25000}")
        try:
            return {"jsonrpc": "2.0", "id": mid, "result": call_tool(handle, snapshot_path, name, args)}
        except KeyError:
            return _err(mid, -32602, f"unknown tool: {name}. Tools: rail_route, rail_intent (see tools/list).")
    if method in ("resources/list", "prompts/list"):
        return {"jsonrpc": "2.0", "id": mid, "result": {method.split("/")[0]: []}}
    return _err(mid, -32601, f"method not found: {method}. Supported: initialize, ping, tools/list, tools/call.")


def handle_mcp(handle, snapshot_path: str, raw: bytes, ctx: dict | None = None) -> tuple[int, dict | list | None]:
    """Returns (status, body). 202 with no body when the POST held only notifications/responses."""
    try:
        msg = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return 400, _err(None, -32700, "parse error: body must be UTF-8 JSON (a JSON-RPC 2.0 message)")
    if isinstance(msg, list):
        if not msg:
            return 400, _err(None, -32600, "empty batch")
        out = [r for r in (_one(handle, snapshot_path, m, ctx) for m in msg) if r is not None]
        return (200, out) if out else (202, None)
    r = _one(handle, snapshot_path, msg, ctx)
    return (200, r) if r is not None else (202, None)
