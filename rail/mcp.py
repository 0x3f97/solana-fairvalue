"""MCP (Model Context Protocol) endpoint for the Rail: Streamable HTTP, stateless, JSON responses only.

    POST https://rail.ftkai.io/mcp     JSON-RPC 2.0 (single message or batch)

Tools (read-only; nothing is built, signed or sent):
    rail.route   cheapest Solana venue or Phoenix + Jupiter split for a perp order, builder + protocol fee, and the
                 same order through a Hyperliquid wallet for comparison.
    rail.intent  the agent gate: spend policy checked first, then the route; allow/deny with reasons and a
                 SIMULATED ticket.

Both tools wrap exactly the same code as GET /v1/rail/route and /v1/rail/intent, so the numbers match the page.
"""
from __future__ import annotations

import json

PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
SERVER_INFO = {"name": "perps-rail", "title": "Perps Rail", "version": "0.2.0"}
INSTRUCTIONS = ("Perps Rail routes Solana perp orders to the cheapest venue (Phoenix order book or Jupiter Perps "
                "pool, or a split) and adds a builder fee for the wallet, app or agent that sent the order. Read-only: "
                "every result is a simulation against a live snapshot of the venues; no transaction is built, signed "
                "or sent.")

_ORDER = {
    "market": {"type": "string", "enum": ["SOL", "BTC", "ETH"], "description": "Perp market."},
    "side": {"type": "string", "enum": ["long", "short"]},
    "notional": {"type": "number", "minimum": 10, "maximum": 1_000_000, "description": "Order size in USD."},
    "builder_bps": {"type": "number", "minimum": 0, "maximum": 10, "default": 5,
                    "description": "Builder fee for the sender, in basis points (0-10)."},
}
TOOLS = [
    {
        "name": "rail.route",
        "title": "Route a Solana perp order",
        "description": ("All-in entry cost of a Solana perp order on Phoenix and Jupiter Perps (price impact + venue "
                        "fees, in bps vs a common reference), the cheapest single venue or two-venue split, the "
                        "builder and 1 bp protocol fee, and the same order through a Hyperliquid wallet. Simulated."),
        "inputSchema": {"type": "object", "properties": _ORDER, "required": ["market", "side", "notional"],
                        "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True,
                        "openWorldHint": False},
    },
    {
        "name": "rail.intent",
        "title": "Check an agent's order against its spend policy, then route it",
        "description": ("Agent gate. The policy (market allowlist, notional cap, leverage cap, all-in cost cap) is "
                        "checked before routing; returns allow or deny with reasons, the route, and a SIMULATED "
                        "ticket. Nothing is signed or sent."),
        "inputSchema": {"type": "object", "additionalProperties": False, "required": ["market", "side", "notional"],
                        "properties": {
                            **_ORDER,
                            "leverage": {"type": "number", "minimum": 1, "maximum": 250, "default": 1},
                            "markets": {"type": "array", "items": {"type": "string", "enum": ["SOL", "BTC", "ETH"]},
                                        "description": "Allowlist; empty = any."},
                            "max_notional": {"type": "number", "minimum": 0},
                            "max_leverage": {"type": "number", "minimum": 1, "maximum": 250},
                            "max_cost_bps": {"type": "number", "minimum": -100, "maximum": 1000,
                                             "description": "Cap on all-in cost incl. builder + protocol fee."},
                        }},
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True,
                        "openWorldHint": False},
    },
]
_PATH = {"rail.route": "/v1/rail/route", "rail.intent": "/v1/rail/intent"}
_KEYS = {"rail.route": set(_ORDER),
         "rail.intent": set(_ORDER) | {"leverage", "markets", "max_notional", "max_leverage", "max_cost_bps"}}


def _err(mid, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}


def _to_query(name: str, args: dict) -> dict:
    """Tool arguments -> the query dict the HTTP handler already validates."""
    extra = set(args) - _KEYS[name]
    if extra:
        raise ValueError(f"unknown argument(s): {', '.join(sorted(extra))}")
    q = {}
    for k, v in args.items():
        if v is None:
            continue
        if k == "markets":
            if not isinstance(v, list):
                raise ValueError("markets must be an array of strings")
            v = ",".join(str(s) for s in v)
        elif isinstance(v, bool) or not isinstance(v, (str, int, float)):
            raise ValueError(f"{k} has the wrong type")
        q[k] = str(v)
    return q


def call_tool(handle, snapshot_path: str, name: str, args: dict) -> dict:
    """Run a tool through the shared HTTP handler. Errors come back as tool results with isError (per MCP)."""
    from urllib.parse import urlencode
    if name not in _PATH:
        raise KeyError(name)
    try:
        q = _to_query(name, args or {})
    except ValueError as e:
        return {"isError": True, "content": [{"type": "text", "text": str(e)}]}
    status, body = handle(snapshot_path, _PATH[name], urlencode(q))
    if status != 200:
        return {"isError": True, "content": [{"type": "text", "text": body.get("error") or f"HTTP {status}"}],
                "structuredContent": body}
    out = body["route"] if name == "rail.route" else body["gate"]
    out = {"mode": "simulated", "snapshot_age_seconds": body.get("age_seconds"), **out}
    return {"content": [{"type": "text", "text": json.dumps(out, separators=(",", ":"))}],
            "structuredContent": out}


def _one(handle, snapshot_path: str, msg) -> dict | None:
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
        if isinstance(msg, dict) and ("result" in msg or "error" in msg):
            return None  # a response from the client; nothing to answer
        return _err(msg.get("id") if isinstance(msg, dict) else None, -32600, "invalid request")
    mid, method, params = msg.get("id"), msg["method"], msg.get("params") or {}
    is_notification = "id" not in msg
    if is_notification:
        return None
    if not isinstance(params, dict):
        return _err(mid, -32602, "params must be an object")
    if method == "initialize":
        want = params.get("protocolVersion")
        ver = want if want in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
        return {"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": ver, "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": SERVER_INFO, "instructions": INSTRUCTIONS}}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": mid, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": mid, "result": {"tools": TOOLS}}
    if method == "tools/call":
        name, args = params.get("name"), params.get("arguments") or {}
        if not isinstance(args, dict):
            return _err(mid, -32602, "arguments must be an object")
        try:
            return {"jsonrpc": "2.0", "id": mid, "result": call_tool(handle, snapshot_path, name, args)}
        except KeyError:
            return _err(mid, -32602, f"unknown tool: {name}")
    return _err(mid, -32601, f"method not found: {method}")


def handle_mcp(handle, snapshot_path: str, raw: bytes) -> tuple[int, dict | list | None]:
    """Returns (status, body). 202 with no body when the POST held only notifications/responses."""
    try:
        msg = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return 400, _err(None, -32700, "parse error")
    if isinstance(msg, list):
        if not msg:
            return 400, _err(None, -32600, "empty batch")
        out = [r for r in (_one(handle, snapshot_path, m) for m in msg) if r is not None]
        return (200, out) if out else (202, None)
    r = _one(handle, snapshot_path, msg)
    return (200, r) if r is not None else (202, None)
