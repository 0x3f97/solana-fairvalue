"""Tiny stdlib HTTP client: GET JSON with a minimum spacing per host and 429 back-off that honours Retry-After."""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request

USER_AGENT = "solana-fairvalue/0.1 (read-only, public data)"


class HttpError(RuntimeError):
    def __init__(self, url: str, status: int, body: str = ""):
        super().__init__(f"GET {url} -> {status} {body[:200]}")
        self.status = status


class Client:
    """GET-only JSON client. `spacing` = minimum seconds between two requests sent through this client."""

    def __init__(self, spacing: float = 0.0, timeout: float = 30.0, max_retries: int = 4,
                 sleep=time.sleep, clock=time.monotonic, opener=None, headers: dict | None = None):
        self.spacing, self.timeout, self.max_retries = spacing, timeout, max_retries
        self.sleep, self.clock = sleep, clock
        self.opener = opener or urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self._last = None
        self._headers = dict(headers or {})  # may hold an API key: never logged, never in errors or repr
        self.calls = 0
        self.waited_429_s = 0.0

    def __repr__(self) -> str:
        return f"Client(spacing={self.spacing}, headers={sorted(self._headers)})"

    def _pace(self) -> None:
        if self._last is not None and self.spacing > 0:
            gap = self.clock() - self._last
            if gap < self.spacing:
                self.sleep(self.spacing - gap)
        self._last = self.clock()

    def get(self, url: str, params: dict | None = None):
        if params:
            url = url + ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
        last_err: Exception | None = None
        for attempt in range(self.max_retries + 1):
            self._pace()
            self.calls += 1
            req = urllib.request.Request(url, headers={"user-agent": USER_AGENT, "accept": "application/json",
                                                       **self._headers})
            try:
                with self.opener.open(req, timeout=self.timeout) as r:
                    return json.loads(r.read().decode())
            except urllib.error.HTTPError as e:
                body = e.read().decode(errors="replace") if e.fp else ""
                if e.code == 429 or e.code >= 500:
                    wait = retry_after(e.headers.get("Retry-After") if e.headers else None, default=10.0 * (attempt + 1))
                    if e.code == 429:
                        self.waited_429_s += wait
                    last_err = HttpError(url, e.code, body)
                    if attempt < self.max_retries:
                        self.sleep(wait)
                    continue
                raise HttpError(url, e.code, body) from None
            except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                last_err = e
                if attempt < self.max_retries:
                    self.sleep(2.0 * (attempt + 1))
        raise last_err if last_err else RuntimeError(url)


def retry_after(value: str | None, default: float) -> float:
    """Seconds from a Retry-After header (delta-seconds or HTTP date); capped at 300 s."""
    if not value:
        return default
    try:
        return min(max(float(value), 0.0), 300.0)
    except ValueError:
        pass
    try:
        from email.utils import parsedate_to_datetime

        return min(max(parsedate_to_datetime(value).timestamp() - time.time(), 0.0), 300.0)
    except (TypeError, ValueError):
        return default
