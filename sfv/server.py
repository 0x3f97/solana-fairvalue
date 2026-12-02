"""Server: serves the writer's snapshot file as JSON plus the static page. Never calls an upstream API.

    python -m sfv.server --snapshot data/fair_value.json --static static --host 127.0.0.1 --port 8080

GET /v1/solana/fair-value?asset=BTC|ETH&min_edge=0.01
    200  rows from the snapshot. Each row is checked at request time: if any of its three source reads (Jupiter,
         Deribit, Phoenix) is older than 20 minutes the row is marked stale and its edges, sides and hedge are removed.
         min_edge (probability units; 0.01 = 1 cent per contract) filters on the best after-fee edge at top of book
         measured against the model band (edge_top_band; positive = called).
    422  bad parameter.
    503  snapshot missing, unreadable or older than 20 minutes (Retry-After: 120).
GET /healthz   snapshot age, 200 or 503.
Anything else: a file under --static (index.html for /), or 404.
"""
from __future__ import annotations

import argparse
import json
import mimetypes
import os
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from .snapshot import STALE_AFTER_S, load
from . import fairvalue as FV
from .writer import rank_key

PATH = "/v1/solana/fair-value"
ASSETS = ("BTC", "ETH")
RETRY_AFTER_S = 120
HIDDEN_WHEN_STALE = ("sides", "best", "hedge", "hedge_capped", "spot_hedge", "hedge_choice", "funding_compare", "book")


def parse_params(q: dict) -> tuple[dict | None, str | None]:
    out = {"asset": None, "min_edge": None}
    a = (q.get("asset") or "").strip().upper()
    if a:
        if a not in ASSETS:
            return None, f"asset must be one of {', '.join(ASSETS)}"
        out["asset"] = a
    m = (q.get("min_edge") or "").strip()
    if m:
        try:
            v = float(m)
        except ValueError:
            return None, "min_edge must be a number (probability units: 0.01 = 1 cent per contract)"
        if v != v or not -1.0 <= v <= 1.0:
            return None, "min_edge must be between -1 and 1"
        out["min_edge"] = v
    return out, None


def row_view(r: dict, now: float, stale_after: float = STALE_AFTER_S) -> dict:
    ages = {k: (None if v is None else int(now - v)) for k, v in (r.get("read_at") or {}).items()}
    stale_src = sorted(k for k in ("jupiter", "deribit", "phoenix") if ages.get(k) is None or ages[k] > stale_after)
    out = dict(r, source_age_s=ages, stale=bool(stale_src), stale_sources=stale_src)
    out["hours_to_close"] = round((r["close_ts"] - now) / 3600, 2)
    if stale_src:
        for k in HIDDEN_WHEN_STALE:
            out[k] = None
    elif "coingecko" in ages and (ages["coingecko"] is None or ages["coingecko"] > stale_after):
        out["spot_hedge"] = None  # CoinGecko read too old: spot route withdrawn, perp route stays
        out["hedge_choice"] = "perp" if out.get("hedge") else None
    return out


def build(snap: dict, params: dict, now: float) -> dict:
    rows = []
    views = [row_view(r, now, float(snap.get("stale_after_s") or STALE_AFTER_S)) for r in snap["rows"]
             if r.get("close_ts", 0) > now]
    summary = FV.sanity(views)
    for v in views:
        r = v
        if params["asset"] and r.get("asset") != params["asset"]:
            continue
        if params["min_edge"] is not None:
            e = (v.get("best") or {}).get("edge_top_band")
            if e is None or e < params["min_edge"]:
                continue
        rows.append(v)
    rows.sort(key=lambda x: (x["stale"],) + rank_key(x))
    keep = ("generated_at", "duration_s", "stale_after_s", "read_only", "n_markets", "n_with_book", "excluded",
            "underlying_move_bps", "move_warn_bps", "noise_floor",
            "sources", "method", "data_sources")
    body = {k: snap.get(k) for k in keep}
    body.update(age_seconds=max(0, int(now - float(snap["generated_at"]))), served_at=int(now),
                filters=params, n_returned=len(rows), sanity=summary,
                labels={"edge": "after-fee gap vs the model band exceeds the noise floor (this refresh's median "
                                "abs(model - mid) over near-money markets)",
                        "fatter_tails": "outside the band, but the market overprices a low-probability tail and the gap "
                                        "does not survive the hedge: market prices fatter tails than options",
                        "inside_band": "gap shown, no edge: after fees the price is inside the model band or within "
                                       "the noise floor"},
                disclaimer="Read-only model estimate (risk-neutral, interpolated between Deribit expiries). Not advice.",
                rows=rows)
    return body


def fair_value(snapshot_path: str, query: str, now: float | None = None) -> tuple[int, dict, dict]:
    """(status, body, extra headers) for GET /v1/solana/fair-value?query."""
    q = {k: v[-1] for k, v in parse_qs(query, keep_blank_values=True).items()}
    params, err = parse_params(q)
    if err:
        return 422, {"error": err}, {}
    now = now or time.time()
    snap = load(snapshot_path)
    if snap is None:
        return 503, {"error": "snapshot not available"}, {"Retry-After": str(RETRY_AFTER_S)}
    age = now - float(snap["generated_at"])
    limit = float(snap.get("stale_after_s") or STALE_AFTER_S)
    if age > limit:
        return 503, {"error": f"snapshot older than {int(limit)} s", "generated_at": int(snap["generated_at"]),
                     "age_seconds": int(age)}, {"Retry-After": str(RETRY_AFTER_S)}
    body = build(snap, params, now)
    return 200, body, {"X-Snapshot-Age-Seconds": str(body["age_seconds"])}


def make_handler(snapshot_path: str, static_dir: str):
    static_root = os.path.realpath(static_dir)

    class H(BaseHTTPRequestHandler):
        server_version = "sfv/0.1"

        def _send(self, status: int, body: bytes, ctype: str, headers: dict | None = None, head: bool = False):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store" if ctype.startswith("application/json") else "public, max-age=60")
            self.send_header("X-Content-Type-Options", "nosniff")
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if not head:
                self.wfile.write(body)

        def _json(self, status, obj, headers=None, head=False):
            self._send(status, json.dumps(obj, separators=(",", ":")).encode(), "application/json; charset=utf-8",
                       dict(headers or {}, **{"Access-Control-Allow-Origin": "*"}), head)

        def do_HEAD(self):
            self.do_GET(head=True)

        def do_GET(self, head: bool = False):
            u = urlparse(self.path)
            if u.path in (PATH, PATH + "/"):
                st, body, hdr = fair_value(snapshot_path, u.query)
                return self._json(st, body, hdr, head)
            if u.path == "/healthz":
                snap = load(snapshot_path)
                if snap is None:
                    return self._json(503, {"ok": False, "error": "snapshot not available"}, head=head)
                age = int(time.time() - float(snap["generated_at"]))
                ok = age <= float(snap.get("stale_after_s") or STALE_AFTER_S)
                return self._json(200 if ok else 503, {"ok": ok, "age_seconds": age}, head=head)
            rel = "index.html" if u.path in ("", "/") else u.path.lstrip("/")
            full = os.path.realpath(os.path.join(static_root, rel))
            if not full.startswith(static_root + os.sep) or not os.path.isfile(full):
                return self._json(404, {"error": "not found"}, head=head)
            with open(full, "rb") as f:
                data = f.read()
            ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
            if ctype.startswith("text/"):
                ctype += "; charset=utf-8"
            return self._send(200, data, ctype, head=head)

        def log_message(self, fmt, *args):  # one line per request on stderr
            super().log_message(fmt, *args)

    return H


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m sfv.server", description="Serve the fair-value snapshot and the page.")
    ap.add_argument("--snapshot", default="data/fair_value.json")
    ap.add_argument("--static", default=os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "static"))
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8080)
    a = ap.parse_args(argv)
    srv = ThreadingHTTPServer((a.host, a.port), make_handler(a.snapshot, a.static))
    print(f"serving {a.snapshot} at http://{a.host}:{a.port}{PATH} (static: {a.static})", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
