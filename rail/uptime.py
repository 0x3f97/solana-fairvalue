"""Uptime probe: calls the PUBLIC Rail URL the way an agent would and keeps a 24 h ring of results.

    python -m rail.uptime --url https://rail.ftkai.io --state /var/lib/sfv/rail_uptime.json --once

One probe = GET /healthz + one MCP tools/call rail_route. It passes when both answer 200, the snapshot is fresh and the
tool returns a non-error result. Runs from a systemd timer every minute; the server reads the state file to report
uptime_24h on /healthz. Every probe logs one JSON line; three failures in a row log "event": "rail_down".
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request

from sfv.snapshot import atomic_write

KEEP = 24 * 60  # one probe a minute for 24 h
UA = "perps-rail-uptime/1 (self-check)"


def _req(url: str, body: dict | None, timeout: float):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method="GET" if body is None else "POST",
                                 headers={"user-agent": UA, "content-type": "application/json",
                                          "accept": "application/json, text/event-stream"})
    t = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read()), (time.perf_counter() - t) * 1000
    except urllib.error.HTTPError as e:
        return e.code, None, (time.perf_counter() - t) * 1000


def probe(base: str, timeout: float = 10.0, req=_req) -> dict:
    out = {"ts": int(time.time()), "ok": False}
    try:
        st, h, ms = req(base + "/healthz", None, timeout)
        out.update(health_status=st, health_ms=round(ms, 1))
        if st != 200 or not (h or {}).get("ok"):
            out["why"] = f"healthz {st}"
            return out
        st, r, ms = req(base + "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "rail_route", "arguments": {"market": "SOL", "side": "long", "notional": 25000}}}, timeout)
        out.update(mcp_status=st, mcp_ms=round(ms, 1))
        res = (r or {}).get("result") or {}
        if st != 200 or res.get("isError") or not (res.get("structuredContent") or {}).get("ok"):
            out["why"] = f"mcp {st}" + (f": {res['content'][0]['text'][:100]}" if res.get("isError") else "")
            return out
        out["ok"] = True
    except Exception as e:  # noqa: BLE001  network down, TLS, timeout: all count as down
        out["why"] = str(e)[:120]
    return out


def record(state_path: str, result: dict) -> dict:
    try:
        with open(state_path) as f:
            st = json.load(f)
    except (OSError, ValueError):
        st = {"checks": []}
    checks = (st.get("checks") or [])[-(KEEP - 1):] + [result]
    cutoff = result["ts"] - 24 * 3600
    day = [c for c in checks if c["ts"] >= cutoff]
    streak = 0
    for c in reversed(checks):
        if c["ok"]:
            break
        streak += 1
    lat = sorted(c["mcp_ms"] for c in day if c.get("ok") and "mcp_ms" in c)
    st = {"checks": checks, "updated_at": result["ts"], "fail_streak": streak,
          "uptime_24h": round(sum(c["ok"] for c in day) / len(day), 5) if day else None, "checks_24h": len(day),
          "mcp_ms_p50_24h": lat[len(lat) // 2] if lat else None,
          "mcp_ms_p95_24h": lat[min(len(lat) - 1, int(len(lat) * 0.95))] if lat else None}
    atomic_write(state_path, st)
    return st


def summary(state_path: str) -> dict | None:
    try:
        with open(state_path) as f:
            st = json.load(f)
    except (OSError, ValueError):
        return None
    return {k: st.get(k) for k in ("uptime_24h", "checks_24h", "fail_streak", "updated_at", "mcp_ms_p50_24h",
                                   "mcp_ms_p95_24h")}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m rail.uptime")
    ap.add_argument("--url", default="https://rail.ftkai.io")
    ap.add_argument("--state", default="data/rail_uptime.json")
    ap.add_argument("--once", action="store_true", help="one probe (for a systemd timer)")
    a = ap.parse_args(argv)
    while True:
        r = probe(a.url.rstrip("/"))
        st = record(a.state, r)
        print(json.dumps({"event": "probe", **r, "fail_streak": st["fail_streak"], "uptime_24h": st["uptime_24h"]}),
              flush=True)
        if st["fail_streak"] >= 3:
            print(json.dumps({"event": "rail_down", "fail_streak": st["fail_streak"], "why": r.get("why")}),
                  file=sys.stderr, flush=True)
        if a.once:
            return 0 if r["ok"] else 1
        time.sleep(60)


if __name__ == "__main__":
    raise SystemExit(main())
