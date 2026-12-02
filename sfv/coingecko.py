"""CoinGecko adapter: Solana spot pools (onchain API) and Phoenix / Drift perp tickers (derivatives API).

Key handling: the CoinGecko Demo key is read ONLY from the environment variable COINGECKO_API_KEY and sent as the
x-cg-demo-api-key header on https://api.coingecko.com/api/v3. It is never written to the snapshot, a log line or an
error message. Without the variable the adapter falls back to keyless public endpoints:
  onchain pools -> GeckoTerminal public API (https://api.geckoterminal.com/api/v2, same JSON:API data);
  derivatives   -> CoinGecko public API without a key.
Every read records which path served it (`source`), and the page shows that field.

Calls per refresh: 1 pools/multi (all four pools) + 1 derivatives call per exchange (phoenix, drift_protocol) = 3.
Pool discovery (/tokens/{mint}/pools) runs only from `python -m sfv.coingecko discover`, not on every refresh.
"""
from __future__ import annotations

import json
import os
import sys
import time

from .http import Client

CG_BASE = "https://api.coingecko.com/api/v3"
GT_BASE = "https://api.geckoterminal.com/api/v2"
KEY_ENV = "COINGECKO_API_KEY"
KEY_HEADER = "x-cg-demo-api-key"
SPACING_S = 2.5  # Demo and GeckoTerminal keyless are both ~30 calls/min

MINTS = {"BTC": "cbbtcf3aa214zXHbiAZQwf4122FBYbraNdFqgw4iMij",  # cbBTC
         "ETH": "7vfCXTUXx5WJV5JADk17DUJ4ksgau7utNKj4b963voxs"}  # WETH (Wormhole)
# USDC pools on Orca and Meteora (found with `python -m sfv.coingecko discover`, 2026-12-02)
POOLS = {
    "BTC": [("orca", "HxA6SKW5qA4o12fjVgTpXdq2YnZ5Zv1s7SB4FFomsyLM"), ("meteora", "7ubS3GccjhQY99AYNKXjNJqnXjaokEdfdV915xnCb96r")],
    "ETH": [("orca", "AU971DrPyhhrpRnmEBp5pDTWL2ny7nofb5vYBjDJkR2E"), ("meteora", "4tN1E9jWftNPv2eFeTbGTDRFYCPH8Sauo3q5N2AJnQXn")],
}
EXCHANGES = ("phoenix", "drift_protocol")


class CoinGecko:
    def __init__(self, env=None, client_factory=Client, clock=time.time):
        env = os.environ if env is None else env
        self._key = (env.get(KEY_ENV) or "").strip() or None
        hdr = {KEY_HEADER: self._key} if self._key else {}
        self.http = client_factory(spacing=SPACING_S, headers=hdr)
        self.clock = clock

    @property
    def keyed(self) -> bool:
        return self._key is not None

    def scrub(self, text: str) -> str:
        return text.replace(self._key, "***") if self._key else text

    # ------------------------------------------------------------ onchain
    def pools_url(self, addresses: list[str]) -> tuple[str, str]:
        joined = ",".join(addresses)
        if self.keyed:
            return f"{CG_BASE}/onchain/networks/solana/pools/multi/{joined}", "coingecko-demo (api.coingecko.com, key)"
        return f"{GT_BASE}/networks/solana/pools/multi/{joined}", "geckoterminal-keyless (no COINGECKO_API_KEY)"

    def token_pools_url(self, mint: str) -> tuple[str, str]:
        if self.keyed:
            return f"{CG_BASE}/onchain/networks/solana/tokens/{mint}/pools", "coingecko-demo (api.coingecko.com, key)"
        return f"{GT_BASE}/networks/solana/tokens/{mint}/pools", "geckoterminal-keyless (no COINGECKO_API_KEY)"

    def read_pools(self) -> dict:
        """{source, read_at, pools: {asset: [pool]}} for the four configured pools, one call."""
        addr = [a for ps in POOLS.values() for _, a in ps]
        url, source = self.pools_url(addr)
        raw = self.http.get(url)
        return dict(source=source, read_at=self.clock(), pools=parse_pools(raw), raw=raw)

    # ------------------------------------------------------------ derivatives
    def deriv_url(self, exchange: str) -> tuple[str, str]:
        src = "coingecko-demo (api.coingecko.com, key)" if self.keyed else "coingecko-public-keyless (no COINGECKO_API_KEY)"
        return f"{CG_BASE}/derivatives/exchanges/{exchange}", src

    def read_derivatives(self) -> dict:
        """{exchange: {source, read_at, tickers: {BTC: {...}, ETH: {...}}} or {error}}, one call per exchange."""
        out = {}
        for ex in EXCHANGES:
            url, source = self.deriv_url(ex)
            try:
                raw = self.http.get(url, dict(include_tickers="unexpired"))
                out[ex] = dict(source=source, read_at=self.clock(), tickers=parse_tickers(raw), raw=raw)
            except Exception as e:  # noqa: BLE001  one exchange missing must not drop the other
                status = getattr(e, "status", None)
                short = f"not available from CoinGecko (HTTP {status})" if status else f"read failed ({type(e).__name__})"
                out[ex] = dict(source=source, read_at=self.clock(), error=short, detail=self.scrub(repr(e))[:200], tickers={})
        return out


def _f(x):
    try:
        return None if x is None else float(x)
    except (TypeError, ValueError):
        return None


def parse_pools(raw: dict) -> dict:
    """JSON:API pools -> {asset: [{address, dex, name, price (quote per base), price_usd, reserve_usd, fee_pct}]}."""
    by_addr = {}
    for p in raw.get("data") or []:
        a = p.get("attributes") or {}
        dex = (((p.get("relationships") or {}).get("dex") or {}).get("data") or {}).get("id")
        by_addr[a.get("address")] = dict(address=a.get("address"), dex=dex, name=a.get("name"),
                                         price=_f(a.get("base_token_price_quote_token")),
                                         price_usd=_f(a.get("base_token_price_usd")),
                                         reserve_usd=_f(a.get("reserve_in_usd")),
                                         fee_pct=_f(a.get("pool_fee_percentage")),
                                         volume_h24_usd=_f((a.get("volume_usd") or {}).get("h24")))
    return {asset: [by_addr[a] for _, a in ps if a in by_addr] for asset, ps in POOLS.items()}


def parse_tickers(raw: dict) -> dict:
    """BTC and ETH perpetual tickers. CoinGecko's funding_rate for these hourly-funded venues is % per hour."""
    out = {}
    for t in raw.get("tickers") or []:
        base = (t.get("base") or "").upper()
        if base in ("BTC", "ETH") and (t.get("contract_type") or "perpetual") == "perpetual" and base not in out:
            out[base] = dict(symbol=t.get("symbol"), target=t.get("target"), last=_f(t.get("last")),
                             index=_f(t.get("index")), funding_rate_pct=_f(t.get("funding_rate")),
                             open_interest_usd=_f(t.get("open_interest_usd")), last_traded=t.get("last_traded"))
    return out


def funding_compare(derivs: dict, asset: str, hours: float, notional_usd: float, direction: str,
                    native: dict | None = None, cg_unit_ok: bool = False) -> dict:
    """Funding to expiry on each venue for a hedge of notional_usd. funding_usd > 0 = the hedge pays (cost),
    < 0 = it receives; same convention as the perp hedge's funding_usd and round trip. Each venue's own figure
    where reachable (native = {exchange: % per hour}, e.g. Phoenix perp-api). CoinGecko's funding_rate (% per hour,
    rounded to 0.001) is used for a venue without a native figure only when cg_unit_ok (it matched Phoenix's own
    hourly rate in the same refresh); otherwise 'unavailable'."""
    sign = 1 if direction == "buy" else -1  # positive funding: longs pay shorts
    native = native or {}
    out = {}
    for ex in sorted(set(EXCHANGES) | set(native)):
        if ex in native:
            r, src = native[ex], "venue API (% per hour)"
        else:
            d = derivs.get(ex) or {}
            t = (d.get("tickers") or {}).get(asset)
            if not t or t.get("funding_rate_pct") is None:
                out[ex] = dict(available=False, reason="not available (keyless)" if not d.get("tickers") else f"no {asset} perp ticker")
                continue
            if not cg_unit_ok:
                out[ex] = dict(available=False, reason="CoinGecko funding unit not confirmed this refresh")
                continue
            r, src = t["funding_rate_pct"], d.get("source")
        f = sign * r / 100.0 * hours * notional_usd
        out[ex] = dict(available=True, funding_rate_pct_per_hour=r, funding_usd=round(f, 4),
                       funding_direction="paid" if f > 0 else "received",
                       funding_basis="estimate: current hourly rate held to expiry", source=src)
    return out


def discover(argv=None) -> int:
    """Print the top Solana pools for cbBTC and WETH (one call per token)."""
    cg = CoinGecko()
    for asset, mint in MINTS.items():
        url, source = cg.token_pools_url(mint)
        raw = cg.http.get(url)
        print(f"{asset} ({source}):")
        for p in (raw.get("data") or [])[:10]:
            a = p["attributes"]
            dex = p["relationships"]["dex"]["data"]["id"]
            print(f"  {a['address']}  {a['name']:<16} {dex:<12} reserve ${float(a['reserve_in_usd']):,.0f}")
    return 0


if __name__ == "__main__":
    if sys.argv[1:2] == ["discover"]:
        sys.exit(discover(sys.argv[2:]))
    cg = CoinGecko()
    p = cg.read_pools()
    d = cg.read_derivatives()
    print(json.dumps(dict(pools_source=p["source"], pools=p["pools"],
                          derivatives={k: {kk: vv for kk, vv in v.items() if kk != "raw"} for k, v in d.items()}), indent=1))
