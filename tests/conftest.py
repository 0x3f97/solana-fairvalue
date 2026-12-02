import json
import os
import sys
from urllib.parse import urlencode

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

FX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")


def fx(name):
    with open(os.path.join(FX, name)) as f:
        return json.load(f)


class FakeClient:
    """Answers the writer's GETs from tests/fixtures (captured from the live APIs on 2026-12-02)."""

    def __init__(self, headers=None, **_):
        self.calls = 0
        self.urls = []
        self.headers = dict(headers or {})

    def get(self, url, params=None):
        self.calls += 1
        self.urls.append(url + ("?" + urlencode(params) if params else ""))
        p = params or {}
        if "/pools/multi/" in url:
            return fx("coingecko_pools.json")
        if "/derivatives/exchanges/" in url:
            ex = url.rsplit("/", 1)[1]
            if ex == "phoenix":
                return fx("coingecko_derivatives_phoenix.json")
            from sfv.http import HttpError

            raise HttpError(url, 404, '{"error":"market not found"}')  # what keyless returned for drift_protocol on 2026-12-02
        if "get_book_summary_by_currency" in url:
            return {"result": fx(f"deribit_summary_{p['currency']}.json")}
        if "get_index_price" in url:
            a = p["index_name"].split("_")[0].upper()
            return {"result": {"index_price": fx(f"deribit_index_{a}.json")["index_price"]}}
        if "api/v3/klines" in url:
            k = fx(f"binance_klines_1s_{p['symbol'].replace('USDT', '')}.json")
            return [x for x in k if p["startTime"] <= x[0] <= p["endTime"]][: int(p.get("limit", 1000))]
        if "/swap/v1/quote" in url:
            weth = "7vfCXTUXx5WJV5JADk17DUJ4ksgau7utNKj4b963voxs"
            if p["inputMint"].startswith("EPjF"):  # buy
                return fx("jupiter_quote_usdc_to_weth.json" if p["outputMint"] == weth else
                          "jupiter_quote_usdc_to_cbbtc_synthetic.json")
            if p["inputMint"] == weth:
                raise RuntimeError("no WETH->USDC quote fixture")  # exercises the basis-only fallback
            return fx("jupiter_quote_cbbtc_to_usdc.json")
        if "binance" in url:
            a = p["symbol"].replace("USDT", "")
            return {"price": str(fx(f"deribit_index_{a}.json")["binance"])}
        if "/v1/view/orderbook/" in url:
            return fx(f"phoenix_orderbook_{url.rsplit('/', 1)[1]}.json")
        if "/stats/latest" in url:
            return fx(f"phoenix_stats_{url.split('/v1/market/')[1].split('/')[0]}.json")
        if url.endswith("/events"):
            a = {"btc": "BTC", "eth": "ETH"}[p["subcategory"]]
            evs = fx(f"jupiter_events_{a}.json")
            s, e = int(p["start"]), int(p["end"])
            return {"data": evs[s:e], "pagination": {"start": s, "end": e, "hasNext": e < len(evs)}}
        if "/orderbook/" in url:
            books = fx("jupiter_books.json")
            mid = url.rsplit("/", 1)[1]
            if mid not in books:
                raise RuntimeError(f"no fixture book for {mid}")
            return books[mid]
        raise AssertionError(f"unexpected url {url}")


def make_cg(env=None, clock=None):
    """CoinGecko adapter wired to FakeClient. env={} -> keyless path; env={"COINGECKO_API_KEY": ...} -> Demo-key path."""
    from sfv.coingecko import CoinGecko

    kw = {} if clock is None else {"clock": clock}
    return CoinGecko(env={} if env is None else env, client_factory=lambda **k: FakeClient(**k), **kw)
