"""Writer: read Jupiter Prediction, Deribit and Phoenix, compute fair value, write ONE JSON snapshot per refresh.

    python -m sfv.writer --out data/fair_value.json                 # loop, every 600 s
    python -m sfv.writer --out data/fair_value.json --once          # one refresh, then exit
    python -m sfv.writer --out data/fair_value.json --push user@host:/srv/sfv/fair_value.json

--push hands the finished file to `rsync` (which itself writes to a temp file and renames on the receiving side).
Credentials are whatever your ssh setup already has (ssh-agent / ~/.ssh/config); nothing is stored in this repo.
Without --push the file stays where it is for the server (same host) or for a pull.

Jupiter's Prediction API blocks US and South Korea IPs: run the writer from another region. Keyless Jupiter limit is
0.5 req/s; this writer spaces Jupiter calls >= 2.5 s apart and honours Retry-After on 429.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import subprocess
import sys
import time

from . import coingecko as CG
from . import deribit as D
from . import fairvalue as FV
from . import jupiter as J
from . import phoenix as P
from .http import Client
from .snapshot import STALE_AFTER_S, atomic_write

SCHEMA_VERSION = 1
ASSETS = ("BTC", "ETH")
BINANCE = "https://api.binance.com/api/v3/ticker/price"
METHOD = (
    "p_model is a model estimate: the risk-neutral probability implied by Deribit option prices. Each listed expiry's "
    "smile is read at the same standardised moneyness d = ln(K/F) / (ATM vol x sqrt(T)) and total variance is "
    "interpolated in time between the two expiries that bracket the market's close (Jupiter closes at noon ET, Deribit "
    "expires at 08:00 UTC). Expiries with less than 2 h left are dropped. A close before the nearest usable expiry is "
    "'short horizon': that smile is scaled to the horizon and the band also scales implied variance by 2/3 and 1.5 "
    "(intraday variance is not uniform). Band: p from each bracketing expiry alone (or the short-horizon variants); an "
    "edge is called only when the Jupiter price is outside the band after fees. Terminal markets only: above = -dC/dK "
    "from the smile; range = difference of two such probabilities. Thresholds are converted from Binance USDT settlement "
    "to the Deribit index by the current index/spot ratio. It includes the volatility risk premium and is not a "
    "real-world probability. Edge = probability of the side minus (ask + Jupiter fee per contract), at the best ask and "
    "walked down the book while the price stays outside the band after fees. Jupiter fee = 0.07 x p x (1-p) per "
    "contract, rounded up to the cent per order. Hedge: digital delta by finite difference; perp route = one Phoenix "
    "market order opened now and closed at expiry: 2 x (slippage vs mid + 3.5 bps taker) + funding to expiry; when that "
    "order is larger than the Phoenix depth within 5 bps of mid, the row also shows a capped size; spot route = a "
    "Jupiter swap quote (cbBTC/WETH vs USDC) for the hedge size, 2 x quoted price impact, basis only without a quote. "
    "Each row is priced at the Binance spot of the second its Jupiter book was read (forward shifted from the Deribit "
    "read). Touch ('hit') "
    "markets are excluded in v1: once their window has started they need the high/low to date. Read-only; not advice.")
SOURCES_NOTE = ("Jupiter Prediction API (api.jup.ag/prediction/v1, keyless), Deribit public API (option book summary, "
                "index), Binance public ticker (settlement-basis ratio), Phoenix perps REST (perp-api.phoenix.trade), "
                "CoinGecko API (Solana DEX pools via the onchain API, Phoenix/Drift funding via the derivatives API; "
                "GeckoTerminal keyless API when no CoinGecko key is set).")


MOVE_WARN_BPS = 25.0  # the page warns when the underlying moved more than this while the Jupiter books were read
LABEL_ORDER = {"edge": 0, "fatter_tails": 1, "inside_band": 2}


def rank_key(r: dict):
    """'edge' rows first, then 'fatter tails', then rows inside the band; within each by the band-adjusted edge at top of
    book (largest first); on an equal gap a short-horizon row sorts below a bracketed one."""
    b = r.get("best") or {}
    e = b.get("edge_top_band")
    return (LABEL_ORDER.get(b.get("label"), 3), -(round(e, 4) if e is not None else -9), bool(r.get("short_horizon")))


class Writer:
    """Holds the last good read of each source so a failed upstream call degrades to an older read time (rows grey
    out after 20 minutes) instead of a missing snapshot."""

    def __init__(self, jup=None, other=None, clock=time.time, save_raw: str | None = None, band=(0.02, 0.98),
                 max_books: int = 160, book_budget_s: float = 400.0, cg=None, reread: int = 20, align: bool = True,
                 max_quotes: int = 12, floor_override: float | None = None):
        self.jup = jup or Client(spacing=J.SPACING_S)
        self.other = other or Client(spacing=0.2)
        self.cg = cg if cg is not None else CG.CoinGecko(clock=clock)
        self.cg_pools: dict | None = None
        self.cg_derivs: dict = {}
        self.clock = clock
        self.save_raw = save_raw
        self.band, self.max_books, self.book_budget_s = band, max_books, book_budget_s
        self.reread, self.align, self.max_quotes = reread, align, max_quotes
        self.floor_override = floor_override  # tests only; None = this refresh's median abs(model - mid)
        self.quotes_used: dict = {}
        self.quote_calls = 0
        self.deribit: dict[str, dict] = {}
        self.phoenix: dict[str, dict] = {}
        self.events: dict[str, dict] = {}
        self.books: dict[str, dict] = {}
        self.errors: list[str] = []

    def _raw(self, name: str, obj) -> None:
        if self.save_raw:
            os.makedirs(self.save_raw, exist_ok=True)
            with open(os.path.join(self.save_raw, name), "w") as f:
                json.dump(obj, f)

    def _try(self, label: str, fn):
        try:
            return fn()
        except Exception as e:  # noqa: BLE001  one failed source must not kill the snapshot
            self.errors.append(f"{label}: {e!r}"[:300])
            return None

    def read_deribit(self, asset: str) -> None:
        def go():
            summ = self.other.get(f"{D.DERIBIT}/get_book_summary_by_currency", dict(currency=asset, kind="option"))["result"]
            idx = self.other.get(f"{D.DERIBIT}/get_index_price", dict(index_name=asset.lower() + "_usd"))["result"]["index_price"]
            spot = float(self.other.get(BINANCE, dict(symbol=f"{asset}USDT"))["price"])
            self._raw(f"deribit_summary_{asset}.json", summ)
            self._raw(f"deribit_index_{asset}.json", dict(index_price=idx, binance=spot))
            return dict(summary=summ, index=float(idx), spot=spot, read_at=self.clock())
        d = self._try(f"deribit {asset}", go)
        if d:
            self.deribit[asset] = d

    def read_phoenix(self, asset: str) -> None:
        def go():
            book = self.other.get(f"{P.BASE}/v1/view/orderbook/{asset}")
            stats = self.other.get(f"{P.BASE}/v1/market/{asset}/stats/latest")
            self._raw(f"phoenix_orderbook_{asset}.json", book)
            self._raw(f"phoenix_stats_{asset}.json", stats)
            return P.parse(book, stats, self.clock())
        d = self._try(f"phoenix {asset}", go)
        if d:
            self.phoenix[asset] = d

    def read_coingecko(self) -> None:
        """1 pools/multi call + 1 derivatives call per exchange. Never stores or logs the key."""
        if self.cg is False:
            return
        p = self._try("coingecko pools", self.cg.read_pools)
        if p:
            self._raw("coingecko_pools.json", p.pop("raw"))
            self.cg_pools = p
        d = self._try("coingecko derivatives", self.cg.read_derivatives)
        if d:
            for ex, v in d.items():
                raw = v.pop("raw", None)
                if raw is not None:
                    self._raw(f"coingecko_derivatives_{ex}.json", raw)
                if "error" in v:
                    self.errors.append(f"coingecko {ex}: {v.pop('detail', v['error'])}")
                    old = self.cg_derivs.get(ex)
                    if old and "error" not in old:
                        continue  # keep the last good read (with its time)
                self.cg_derivs[ex] = v

    def read_jupiter_events(self, asset: str) -> None:
        def go():
            evs = J.list_events(self.jup, asset)
            self._raw(f"jupiter_events_{asset}.json", evs)
            return dict(events=evs, read_at=self.clock())
        d = self._try(f"jupiter events {asset}", go)
        if d:
            self.events[asset] = d

    def refresh(self) -> dict:
        t0 = self.clock()
        self.errors = []
        # Underlying index before the Jupiter reads (which take minutes); the full Deribit/Phoenix/CoinGecko reads come
        # after the books so the model uses the latest underlying, and the move in between is recorded.
        idx_start = {}
        for a in ASSETS:
            v = self._try(f"deribit index {a}", lambda a=a: self.other.get(
                f"{D.DERIBIT}/get_index_price", dict(index_name=a.lower() + "_usd"))["result"]["index_price"])
            if v is not None:
                idx_start[a] = float(v)
        for a in ASSETS:
            self.read_jupiter_events(a)
        markets, excluded = [], {}
        for a in ASSETS:
            if a not in self.events:
                continue
            ms, sk = J.terminal_markets(self.events[a]["events"], a, t0)
            for m in ms:
                m["events_read_at"] = self.events[a]["read_at"]
            markets += ms
            excluded[a] = sk
        # Order books: nearest-to-0.5 first, within band and time budget; earlier reads are kept (with their time).
        deadline = self.clock() + self.book_budget_s
        got = self._try("jupiter books", lambda: J.fetch_books(self.jup, markets, self.band, self.max_books, deadline,
                                                              clock=self.clock, errors=self.errors,
                                                              reread=self.reread, now=t0)) or {}
        self.books.update(got)
        live = {m["market_id"] for m in markets}
        self.books = {k: v for k, v in self.books.items() if k in live}
        if self.save_raw:
            self._raw("jupiter_books.json", {k: v["raw"] for k, v in got.items()})
        for a in ASSETS:
            self.read_deribit(a)
            self.read_phoenix(a)
        self.read_coingecko()
        move = {a: round((self.deribit[a]["index"] / idx_start[a] - 1) * 1e4, 1)
                for a in ASSETS if a in idx_start and a in self.deribit}
        # Settlement-spot path (Binance 1 s klines) over the crawl: each row is priced at its own Jupiter read time.
        book_times = [v["read_at"] for v in self.books.values()] + [m["events_read_at"] for m in markets]
        paths = {}
        for a, d in self.deribit.items():
            if book_times:
                pth = self._try(f"binance klines {a}", lambda a=a, d=d: spot_path(
                    self.other, a, min(book_times) - 2, d["read_at"] + 2))
                if pth:
                    paths[a] = pth
                    self._raw(f"binance_klines_1s_{a}.json", pth)
        now = self.clock()
        rows, n_book = [], 0
        surfaces = {}
        for a, d in self.deribit.items():
            surf, exps = D.deribit_surface(d["summary"], now)
            if surf.ex:
                surfaces[a] = (surf, exps)
        for m in markets:
            a = m["asset"]
            if a not in surfaces:
                continue
            surf, _ = surfaces[a]
            der = self.deribit[a]
            ph = self.phoenix.get(a)
            b = self.books.get(m["market_id"])
            book = J.asks(b["raw"]) if b else None
            read_at = dict(jupiter=int(b["read_at"] if b else m["events_read_at"]), deribit=int(der["read_at"]),
                           phoenix=int(ph["read_at"]) if ph else None)
            pools = None
            if self.cg_pools and now - self.cg_pools["read_at"] <= STALE_AFTER_S:
                pools = self.cg_pools["pools"].get(a)
                read_at["coingecko"] = int(self.cg_pools["read_at"])
            t_read = b["read_at"] if b else m["events_read_at"]
            shift = spot_shift(paths.get(a), t_read, der["read_at"]) if self.align else None
            row = FV.price_row(m, book, surf, der["index"], der["spot"], der["index"] / der["spot"], ph, now, read_at,
                               pools=pools, shift=shift or 1.0)
            row["aligned"] = shift is not None
            if row.get("hedge") and row["hedge"].get("notional_usd"):
                fresh = {k: v for k, v in self.cg_derivs.items() if now - v["read_at"] <= STALE_AFTER_S}
                native = {"phoenix": ph["funding_rate_per_hour"] * 100} if ph else {}
                row["funding_compare"] = CG.funding_compare(fresh, a, row["hedge"]["hours"], row["hedge"]["notional_usd"],
                                                            row["hedge"]["direction"], native=native,
                                                            cg_unit_ok=self.unit_check_ok())
            row["jupiter_source"] = "orderbook" if b else "event listing (book not read: price outside band or budget)"
            n_book += bool(b)
            rows.append(row)
        floor = FV.sanity(rows)["median"] if self.floor_override is None else self.floor_override
        FV.apply_floor(rows, floor)
        self.quote_spot(rows)
        for r in rows:
            r.pop("hedge_need", None)
        rows.sort(key=rank_key)
        sources = dict(
            jupiter={a: dict(events_read_at=int(self.events[a]["read_at"]) if a in self.events else None,
                             books_read=sum(1 for m in markets if m["asset"] == a and m["market_id"] in got)) for a in ASSETS},
            deribit={a: dict(read_at=int(d["read_at"]), expiries=sorted(surfaces[a][1], key=lambda e: surfaces[a][1][e]["t_days"]))
                     for a, d in self.deribit.items() if a in surfaces},
            phoenix={a: dict(read_at=int(p["read_at"]), mark=p["mark"], mid=P.mid(p), spread_bps=round(P.spread_bps(p), 3),
                             funding_rate_per_hour=p["funding_rate_per_hour"], taker_fee_bps=P.TAKER_FEE * 1e4,
                             bid=list(p["bids"][0]), ask=list(p["asks"][0]))
                     for a, p in self.phoenix.items() if p["bids"] and p["asks"]},
            coingecko=self.coingecko_summary(),
            alignment=dict(method="Binance 1 s kline close at each row's Jupiter read time vs at the Deribit read; "
                                  "forward shifted by that ratio", assets=sorted(paths), enabled=self.align),
            swap_quotes=dict(n=len(self.quotes_used), calls=self.quote_calls, source="Jupiter swap quote (api.jup.ag/swap/v1/quote)"),
        )
        return dict(schema_version=SCHEMA_VERSION, generated_at=int(now), duration_s=round(now - t0, 1),
                    stale_after_s=STALE_AFTER_S, read_only=True, n_markets=len(rows), n_with_book=n_book,
                    underlying_move_bps=move, move_warn_bps=MOVE_WARN_BPS,
                    noise_floor=dict(value=floor, definition="edge called only when the after-fee gap vs the band at "
                                     "top of book exceeds this refresh's median abs(model - mid) over near-money markets"),
                    excluded=excluded, sources=sources, errors=self.errors, method=METHOD, data_sources=SOURCES_NOTE,
                    rows=rows)

    def unit_check_ok(self) -> bool:
        """CoinGecko's derivatives funding_rate is used for Drift only when, for Phoenix, it agrees with Phoenix's own
        perp-api hourly rate (in % per hour) read in the same refresh."""
        chk = funding_unit_check(self.cg_derivs, self.phoenix)
        return bool(chk) and all(v["agrees_with_pct_per_hour"] for v in chk.values())

    def quote_spot(self, rows: list[dict]) -> None:
        """Jupiter swap quotes for the spot hedge of rows with a called edge, one per (asset, direction, size bucket),
        largest band edge first, at most max_quotes, on the same rate-limited Jupiter client as the books."""
        self.quotes_used, self.quote_calls = {}, 0
        need = [r for r in rows if r.get("hedge_need") and r.get("spot_hedge") and (r.get("best") or {}).get("called")]
        need.sort(key=lambda r: -r["best"]["edge_top_band"])
        for r in need:
            n = r["hedge_need"]
            if n["qty"] <= 0:
                continue
            key = (n["asset"], n["direction"], J.qty_bucket(n["asset"], n["qty"]))
            if key not in self.quotes_used and self.quote_calls < self.max_quotes:
                self.quote_calls += 1
                self.quotes_used[key] = self._try(f"jupiter swap quote {key}", lambda k=key, r=r: J.swap_quote(
                    self.jup, k[0], k[1], k[2], r["spot_hedge"]["pool_price"], clock=self.clock))
            FV.apply_spot_quote(r, self.quotes_used.get(key))
        for r in rows:
            sp = r.get("spot_hedge")
            if sp and sp.get("cost_source") is None:
                sp["cost_source"] = "not quoted (no called edge)" if not (r.get("best") or {}).get("called") else \
                    "unavailable (quote budget)"

    def coingecko_summary(self) -> dict | None:
        """Which path served CoinGecko data, read times, pool prices and the basis Phoenix mark vs Solana spot."""
        if self.cg is False:
            return None
        out = dict(keyed=bool(getattr(self.cg, "keyed", False)), pools=None, derivatives={})
        if self.cg_pools:
            per = {}
            for a, pools in self.cg_pools["pools"].items():
                mark = (self.phoenix.get(a) or {}).get("mark")
                per[a] = [dict(p, basis_bps=round((mark - p["price"]) / p["price"] * 1e4, 2) if mark and p.get("price") else None)
                          for p in pools]
            out["pools"] = dict(source=self.cg_pools["source"], read_at=int(self.cg_pools["read_at"]), by_asset=per)
        for ex, v in self.cg_derivs.items():
            out["derivatives"][ex] = dict(source=v.get("source"), read_at=int(v["read_at"]), error=v.get("error"),
                                          tickers=v.get("tickers") or {})
        out["funding_unit_check"] = funding_unit_check(self.cg_derivs, self.phoenix)
        return out

    def inputs(self) -> dict:
        """Model inputs per asset (index, spot, ratio, per-expiry forward) for checking. Not served."""
        out = {}
        for a, d in self.deribit.items():
            surf, exps = D.deribit_surface(d["summary"], self.clock())
            out[a] = dict(index=d["index"], binance=d["spot"], ratio=d["index"] / d["spot"], expiries=exps)
        return out


BINANCE_KLINES = "https://api.binance.com/api/v3/klines"


def spot_path(http, asset: str, t0: float, t1: float) -> list[list[float]]:
    """[[second, close]] from Binance 1 s klines of <ASSET>USDT (the settlement pair) between t0 and t1."""
    out, start = [], int(t0)
    while start <= int(t1):
        k = http.get(BINANCE_KLINES, dict(symbol=f"{asset}USDT", interval="1s", startTime=start * 1000,
                                          endTime=int(t1) * 1000, limit=1000))
        if not k:
            break
        out += [[int(x[0]) // 1000, float(x[4])] for x in k]
        start = out[-1][0] + 1
        if len(k) < 1000:
            break
    return out


def spot_at(path: list | None, t: float) -> float | None:
    """Close of the last 1 s kline at or before t (None if t is outside the path)."""
    if not path or t < path[0][0] or t > path[-1][0] + 1:
        return None
    lo, hi = 0, len(path) - 1
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if path[mid][0] <= t:
            lo = mid
        else:
            hi = mid - 1
    return path[lo][1]


def spot_shift(path: list | None, t_row: float, t_deribit: float) -> float | None:
    a, b = spot_at(path, t_row), spot_at(path, t_deribit)
    return a / b if a and b else None


def funding_unit_check(cg_derivs: dict, phoenix: dict) -> dict:
    """CoinGecko Phoenix funding_rate vs Phoenix perp-api current_funding_rate (% per hour), same refresh.
    CoinGecko rounds to 0.001, so agreement = within 0.0006 %/h and closer to the hourly figure than to the 8 h one."""
    out = {}
    t = ((cg_derivs.get("phoenix") or {}).get("tickers") or {})
    for a, ph in phoenix.items():
        cg = (t.get(a) or {}).get("funding_rate_pct")
        if cg is None:
            continue
        native_h = ph["funding_rate_per_hour"] * 100
        out[a] = dict(coingecko=cg, phoenix_pct_per_hour=round(native_h, 6), phoenix_pct_per_8h=round(native_h * 8, 6),
                      agrees_with_pct_per_hour=abs(cg - native_h) <= 0.0006 and abs(cg - native_h) < abs(cg - native_h * 8))
    return out


def push(path: str, target: str) -> None:
    subprocess.run(["rsync", "-q", "--timeout=60", "--chmod=F644", path, target], check=True)


def run_once(w: Writer, out: str, target: str | None, inputs_out: str | None) -> dict:
    snap = w.refresh()
    if not snap["rows"]:
        raise RuntimeError(f"no rows (errors: {snap['errors']}); keeping the previous file")
    atomic_write(out, snap)
    if inputs_out:
        atomic_write(inputs_out, w.inputs())
    if target:
        push(out, target)
    return dict(ok=True, rows=snap["n_markets"], with_book=snap["n_with_book"], duration_s=snap["duration_s"],
                jupiter_calls=w.jup.calls, errors=snap["errors"], out=out, pushed=target)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m sfv.writer", description=__doc__.split("\n")[0])
    ap.add_argument("--out", default="data/fair_value.json", help="snapshot path (atomic replace)")
    ap.add_argument("--every", type=float, default=600.0, help="seconds between refresh starts (default 600)")
    ap.add_argument("--once", action="store_true", help="one refresh, then exit")
    ap.add_argument("--push", default=None, help="rsync target, e.g. user@host:/srv/sfv/fair_value.json")
    ap.add_argument("--max-books", type=int, default=160, help="max Jupiter order books per refresh")
    ap.add_argument("--save-raw", default=None, help="directory for raw upstream responses (debug / fixtures)")
    ap.add_argument("--inputs-out", default=None, help="also write model inputs (index, ratio, forwards) here; not served")
    a = ap.parse_args(argv)
    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    lock = open(a.out + ".lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print(json.dumps(dict(ok=False, error="another writer holds the lock")), flush=True)
        return 1
    w = Writer(save_raw=a.save_raw, max_books=a.max_books, book_budget_s=min(400.0, a.every * 0.65))
    while True:
        start = time.time()
        try:
            st = run_once(w, a.out, a.push, a.inputs_out)
            print(json.dumps(st), flush=True)
            rc = 0
        except Exception as e:  # noqa: BLE001  the old file stays and goes stale -> server answers 503
            print(json.dumps(dict(ok=False, error=repr(e)[:500])), flush=True)
            rc = 1
        if a.once:
            return rc
        time.sleep(max(5.0, a.every - (time.time() - start)))


if __name__ == "__main__":
    sys.exit(main())
