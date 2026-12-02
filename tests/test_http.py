import io
import urllib.error

from sfv.http import Client, retry_after


class Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class Opener:
    def __init__(self, script):
        self.script = list(script)
        self.n = 0

    def open(self, req, timeout=None):
        self.n += 1
        item = self.script.pop(0)
        if isinstance(item, int):
            raise urllib.error.HTTPError(req.full_url, item, "x", {"Retry-After": "7"}, io.BytesIO(b"slow down"))
        return Resp(item)


def test_429_honours_retry_after_then_succeeds():
    slept = []
    t = [0.0]
    c = Client(spacing=2.5, sleep=lambda s: (slept.append(s), t.__setitem__(0, t[0] + s)), clock=lambda: t[0],
               opener=Opener([429, b'{"ok": 1}']))
    assert c.get("https://example.invalid/x") == {"ok": 1}
    assert 7.0 in slept and c.waited_429_s == 7.0


def test_spacing_between_calls():
    slept = []
    t = [100.0]
    c = Client(spacing=2.5, sleep=lambda s: (slept.append(s), t.__setitem__(0, t[0] + s)), clock=lambda: t[0],
               opener=Opener([b"{}", b"{}", b"{}"]))
    for _ in range(3):
        c.get("https://example.invalid/x")
    assert slept == [2.5, 2.5]


def test_retry_after_parsing():
    assert retry_after("12", 3) == 12 and retry_after(None, 3) == 3 and retry_after("9999", 3) == 300
    assert retry_after("garbage", 3) == 3
