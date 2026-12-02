"""Options-implied probability for BTC/ETH price-target markets, from Deribit's public option book summary.

COPIED MODULE (pre-hackathon code, see README "What was built during the hackathon"). Changes made during the
hackathon: comments translated to English; the Polymarket Gamma/CLOB discovery (`cross_section`, `dated_slugs`,
`best`, `walk_bids`, `tier_fill`) and the file-writing `measure()` were removed; `parse_market` was generalised from
bitcoin-only slugs to `bitcoin-` and `ethereum-` families; `walk_asks` was dropped (Jupiter's fee and book walk live in
fairvalue.py). The model functions (Surface, black_call, p_above, p_touch, deribit_surface, model_prob) are unchanged.

Market kinds (classified from the market rules text):
  terminal_above  "Will the price of <asset> be above $K on <date>?": Binance <ASSET>/USDT 1-minute candle closing at
                  12:00 ET has Close > K. Settles at expiry: P = P(S_T > K).
  terminal_range  "<Asset> price on <date>" ranges: the same close falls in [K1, K2) ("<K" / ">K" are the two ends).
                  P = P(S_T > K1) - P(S_T > K2).
  touch_up / touch_down  "reach $K" / "dip to $K": any 1-minute candle High >= K (Low <= K) inside the window.

Implied probability:
  1. Deribit public get_book_summary_by_currency(<ASSET>, option): per expiry, underlying_price (that expiry's forward)
     and each strike's mark_iv.
  2. Surface: per expiry, mark_iv linear in x = ln(K/F) (flat beyond the ends); a target time T between two expiries
     interpolates total variance sigma^2 t linearly at the same x, and the forward linearly in time; T before the first
     expiry uses the first expiry's sigma, after the last uses the last one's.
  3. Terminal: digital probability = -dC/dK, central difference (h = 0.5% K) of Black forward prices with the smile, so
     skew is included; undiscounted (days to expiry).
  4. Touch: zero-drift GBM first-passage probability with sigma at the barrier and T (continuous monitoring approximates
     1-minute candles; no jumps, no vol-of-vol).
  5. Basis: markets settle on Binance <ASSET>/USDT, Deribit uses its <asset>_usd index. Thresholds are converted with
     ratio = Deribit index / Binance spot.
This is a risk-neutral probability and includes the volatility risk premium; it is not a real-world probability.
"""
from __future__ import annotations

import datetime as dt
import math
import re

DERIBIT = "https://www.deribit.com/api/v2/public"
YEAR = 365.0 * 86400


def ncdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


# ---------------------------------------------------------------- volatility surface

class Surface:
    def __init__(self, expiries: list[dict]):
        """expiries: [{t: years, F: forward, pts: [(x=ln(K/F), iv as decimal)] sorted by x}], sorted by t."""
        self.ex = sorted(expiries, key=lambda e: e["t"])

    @staticmethod
    def _iv_at(e: dict, x: float) -> float:
        pts = e["pts"]
        if x <= pts[0][0]:
            return pts[0][1]
        if x >= pts[-1][0]:
            return pts[-1][1]
        for (x0, v0), (x1, v1) in zip(pts, pts[1:]):
            if x0 <= x <= x1:
                return v0 + (v1 - v0) * (x - x0) / (x1 - x0) if x1 > x0 else v0
        return pts[-1][1]

    def forward(self, t: float) -> float:
        ex = self.ex
        if t <= ex[0]["t"]:
            return ex[0]["F"]
        if t >= ex[-1]["t"]:
            return ex[-1]["F"]
        for a, b in zip(ex, ex[1:]):
            if a["t"] <= t <= b["t"]:
                return a["F"] + (b["F"] - a["F"]) * (t - a["t"]) / (b["t"] - a["t"])
        return ex[-1]["F"]

    def iv_fixed_strike(self, K: float, t: float) -> float:
        """Pre-hackathon mapping, kept for comparison only: every expiry's smile read at the same x = ln(K/F)."""
        F = self.forward(t)
        x = math.log(K / F)
        ex = self.ex
        if t <= ex[0]["t"]:
            return self._iv_at(ex[0], x)
        if t >= ex[-1]["t"]:
            return self._iv_at(ex[-1], x)
        for a, b in zip(ex, ex[1:]):
            if a["t"] <= t <= b["t"]:
                wa = self._iv_at(a, x) ** 2 * a["t"]
                wb = self._iv_at(b, x) ** 2 * b["t"]
                w = wa + (wb - wa) * (t - a["t"]) / (b["t"] - a["t"])
                return math.sqrt(max(w, 1e-12) / t)
        return self._iv_at(ex[-1], x)

    def atm_iv(self, t: float) -> float:
        """At-the-money vol at horizon t: ATM total variance interpolated linearly in time, flat vol outside."""
        ex = self.ex
        if t <= ex[0]["t"]:
            return self._iv_at(ex[0], 0.0)
        if t >= ex[-1]["t"]:
            return self._iv_at(ex[-1], 0.0)
        for a, b in zip(ex, ex[1:]):
            if a["t"] <= t <= b["t"]:
                wa = self._iv_at(a, 0.0) ** 2 * a["t"]
                wb = self._iv_at(b, 0.0) ** 2 * b["t"]
                return math.sqrt(max(wa + (wb - wa) * (t - a["t"]) / (b["t"] - a["t"]), 1e-12) / t)
        return self._iv_at(ex[-1], 0.0)

    def _iv_std(self, e: dict, d: float) -> float:
        """Expiry e's smile read at standardised moneyness d = ln(K/F) / (sigma_atm * sqrt(t))."""
        return self._iv_at(e, d * self._iv_at(e, 0.0) * math.sqrt(e["t"]))

    def iv(self, K: float, t: float) -> float:
        """Hackathon fix: map the smile by standardised moneyness, not by strike. d = ln(K/F_T) / (sigma_atm(T) sqrt(T));
        each expiry's smile is read at its own strike with the same d, then total variance is interpolated in time.
        Before the first expiry (or after the last) that expiry's smile is used at the same d, i.e. scaled to T."""
        F = self.forward(t)
        d = math.log(K / F) / (self.atm_iv(t) * math.sqrt(t))
        ex = self.ex
        if t <= ex[0]["t"]:
            return self._iv_std(ex[0], d)
        if t >= ex[-1]["t"]:
            return self._iv_std(ex[-1], d)
        for a, b in zip(ex, ex[1:]):
            if a["t"] <= t <= b["t"]:
                wa = self._iv_std(a, d) ** 2 * a["t"]
                wb = self._iv_std(b, d) ** 2 * b["t"]
                w = wa + (wb - wa) * (t - a["t"]) / (b["t"] - a["t"])
                return math.sqrt(max(w, 1e-12) / t)
        return self._iv_std(ex[-1], d)

    def short_horizon(self, t: float) -> bool:
        """True when t is shorter than the nearest usable expiry (no bracket; smile scaled from that expiry)."""
        return t < self.ex[0]["t"]

    def single(self, i: int) -> "Surface":
        """A surface made of expiry i alone (for the per-expiry model band)."""
        return Surface([self.ex[i]])

    def bracket_idx(self, t: float) -> list[int]:
        ex = self.ex
        if t <= ex[0]["t"]:
            return [0]
        if t >= ex[-1]["t"]:
            return [len(ex) - 1]
        for i in range(len(ex) - 1):
            if ex[i]["t"] <= t <= ex[i + 1]["t"]:
                return [i, i + 1]
        return [len(ex) - 1]

    def scaled(self, var_mult: float) -> "Surface":
        """Every implied variance multiplied by var_mult (for the short-horizon uncertainty band)."""
        k = math.sqrt(var_mult)
        return Surface([dict(e, pts=[(x, v * k) for x, v in e["pts"]]) for e in self.ex])

    def bracket(self, t: float) -> list[str]:
        """Names of the listed expiries used for time t (one or two). Added during the hackathon (display only)."""
        ex = self.ex
        if t <= ex[0]["t"]:
            return [ex[0].get("exp", "")]
        if t >= ex[-1]["t"]:
            return [ex[-1].get("exp", "")]
        for a, b in zip(ex, ex[1:]):
            if a["t"] <= t <= b["t"]:
                return [a.get("exp", ""), b.get("exp", "")]
        return [ex[-1].get("exp", "")]


def black_call(F: float, K: float, sig: float, t: float) -> float:
    if t <= 0 or sig <= 0:
        return max(F - K, 0.0)
    s = sig * math.sqrt(t)
    d1 = (math.log(F / K) + 0.5 * s * s) / s
    return F * ncdf(d1) - K * ncdf(d1 - s)


def p_above(surf: Surface, K: float, t: float) -> float:
    """P(S_T > K) = -dC/dK, central difference with the smile."""
    F = surf.forward(t)
    h = 0.005 * K
    c1 = black_call(F, K - h, surf.iv(K - h, t), t)
    c2 = black_call(F, K + h, surf.iv(K + h, t), t)
    return min(max(-(c2 - c1) / (2 * h), 0.0), 1.0)


def p_touch(S: float, B: float, sig: float, t: float) -> float:
    """Probability that zero-drift GBM touches B within [0, t]."""
    if B == S:
        return 1.0
    if t <= 0:
        return 0.0
    s = sig * math.sqrt(t)
    b = math.log(B / S)
    if B >= S:
        return min(ncdf((-b - 0.5 * s * s) / s) + (S / B) * ncdf((-b + 0.5 * s * s) / s), 1.0)
    return min(ncdf((b + 0.5 * s * s) / s) + (S / B) * ncdf((b - 0.5 * s * s) / s), 1.0)


MIN_EXPIRY_S = 2 * 3600  # hackathon fix: an expiry with less than 2 h left is dropped (its IV is noise)


def deribit_surface(summary: list[dict], now: float, min_left_s: float = MIN_EXPIRY_S) -> tuple[Surface, dict]:
    by: dict[str, dict] = {}
    for r in summary:
        name = r["instrument_name"]
        _, exp, strike, cp = name.split("-")
        iv = r.get("mark_iv")
        if not iv:
            continue
        e = by.setdefault(exp, dict(exp=exp, F=r["underlying_price"], strikes={}))
        e["strikes"].setdefault(float(strike), []).append(iv / 100.0)
    out = []
    for exp, e in by.items():
        t_exp = dt.datetime.strptime(exp, "%d%b%y").replace(hour=8, tzinfo=dt.UTC).timestamp()
        t = (t_exp - now) / YEAR
        if t * YEAR < min_left_s:
            continue
        pts = sorted((math.log(K / e["F"]), sum(v) / len(v)) for K, v in e["strikes"].items())
        out.append(dict(exp=exp, t=t, F=e["F"], pts=pts))
    return Surface(out), {e["exp"]: dict(t_days=e["t"] * 365, F=e["F"], n=len(e["pts"])) for e in out}


# ---------------------------------------------------------------- market parsing

WORDS = {"BTC": "bitcoin", "ETH": "ethereum"}


def parse_market(ev_slug: str, ev_title: str, m: dict) -> dict | None:
    """Kind and threshold (Binance terms) from the event family and groupItemTitle (Jupiter: the market title)."""
    g = (m.get("groupItemTitle") or "").replace(",", "").replace("$", "").strip()
    num = lambda s: float(s.lower().replace("k", "")) * (1000 if s.lower().endswith("k") else 1)  # noqa: E731
    w = next((w for w in WORDS.values() if ev_slug.startswith((f"{w}-", f"what-price-will-{w}-", f"when-will-{w}-"))), None)
    if w is None:
        return None
    if ev_slug.startswith(f"{w}-above-on-"):
        return dict(kind="terminal_above", K=num(g))
    if ev_slug.startswith(f"{w}-price-on-"):
        if g.startswith("<"):
            return dict(kind="terminal_range", K1=None, K2=num(g[1:]))
        if g.startswith(">"):
            return dict(kind="terminal_range", K1=num(g[1:]), K2=None)
        a, b = g.split("-")
        return dict(kind="terminal_range", K1=num(a), K2=num(b))
    if ev_slug.startswith(f"what-price-will-{w}-hit-"):
        mm = re.match(r"([↑↓])\s*([\d.]+k?)", g)
        if not mm:
            return None
        return dict(kind="touch_up" if mm.group(1) == "↑" else "touch_down", K=num(mm.group(2)))
    if ev_slug.startswith(f"when-will-{w}-hit-"):
        mm = re.search(r"\$([\d.,]+k?)", ev_title.replace(",", ""))
        return dict(kind="touch_up", K=num(mm.group(1))) if mm else None
    return None


def model_prob(info: dict, surf: Surface, S: float, t: float, ratio: float) -> tuple[float, float]:
    """(probability, sigma used). Thresholds are first converted to the Deribit index by ratio."""
    k = info["kind"]
    if k == "terminal_above":
        K = info["K"] * ratio
        return p_above(surf, K, t), surf.iv(K, t)
    if k == "terminal_range":
        lo = p_above(surf, info["K1"] * ratio, t) if info["K1"] else 1.0
        hi = p_above(surf, info["K2"] * ratio, t) if info["K2"] else 0.0
        Kref = (info["K1"] or info["K2"]) * ratio
        return max(lo - hi, 0.0), surf.iv(Kref, t)
    B = info["K"] * ratio
    sig = surf.iv(B, t)
    if (k == "touch_up" and B <= S) or (k == "touch_down" and B >= S):
        return 1.0, sig
    return p_touch(S, B, sig, t), sig
