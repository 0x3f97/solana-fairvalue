from conftest import fx

from sfv import deribit as D
from sfv import jupiter as J

NOW = fx("meta.json")["now"]


def test_asks_are_complements_of_the_other_sides_bids():
    raw = {"yes": [[44, 136], [45, 7685.24], [46, 5700]], "no": [[52, 1381], [53, 1026]]}
    a = J.asks(raw)
    assert a["YES"][0] == (0.47, 1026) and a["YES"][1] == (0.48, 1381)
    assert a["NO"][0] == (0.54, 5700)
    assert a["yes_bid"] == 0.46 and a["no_bid"] == 0.53


def test_asks_prefers_dollar_ladder():
    raw = {"yes": [[46, 5]], "no": [[53, 1]], "yes_dollars": [["0.4650", 5]], "no_dollars": [["0.5300", 1]]}
    assert J.asks(raw)["NO"][0] == (0.535, 5)


def test_terminal_markets_from_fixture_btc_and_eth():
    for a, word in (("BTC", "bitcoin"), ("ETH", "ethereum")):
        rows, skipped = J.terminal_markets(fx(f"jupiter_events_{a}.json"), a, NOW)
        assert rows and all(r["info"]["kind"] in ("terminal_above", "terminal_range") for r in rows)
        assert all(r["event_slug"].startswith((f"{word}-above-on-", f"{word}-price-on-")) for r in rows)
        assert skipped["touch"] > 0 and skipped["unparsed"] == 0
        # noon ET = 17:00 UTC close
        assert all(int(r["close_ts"]) % 86400 == 17 * 3600 for r in rows)


def test_parse_eth_range_and_ends():
    assert D.parse_market("ethereum-price-on-december-6-2026", "", {"groupItemTitle": "1,500-1,600"}) == \
        dict(kind="terminal_range", K1=1500.0, K2=1600.0)
    assert D.parse_market("ethereum-price-on-december-6-2026", "", {"groupItemTitle": ">2,100"})["K2"] is None
    assert D.parse_market("ethereum-above-on-december-6-2026", "", {"groupItemTitle": "1,700"})["K"] == 1700.0
    assert D.parse_market("solana-above-on-december-6-2026", "", {"groupItemTitle": "100"}) is None


def test_fetch_books_band_order_and_cap():
    class C:
        def __init__(self):
            self.ids = []

        def get(self, url, params=None):
            self.ids.append(url.rsplit("/", 1)[1])
            return {"yes": [], "no": []}

    ms = [dict(market_id=str(i), listed=dict(buy_yes=p, sell_yes=p), close_ts=3600 * h)
          for i, (p, h) in enumerate([(0.01, 1), (0.5, 100), (0.3, 1), (0.9, 1), (0.99, 1), (0.5, 2)])]
    c = C()
    got = J.fetch_books(c, ms, (0.02, 0.98), max_books=3, clock=lambda: 1.0, now=0.0)
    # near-money AND soon-to-close first: 0.5 closing in 2 h, then 0.3 in 1 h, then 0.5 in 100 h; 0.01/0.99 out of band
    assert c.ids == ["5", "2", "1"] and set(got) == {"5", "2", "1"}


def test_fetch_books_rereads_top_priority_within_budget():
    class C:
        def __init__(self):
            self.ids = []

        def get(self, url, params=None):
            self.ids.append(url.rsplit("/", 1)[1])
            return {"yes": [], "no": []}

    t = [0.0]

    def clock():
        t[0] += 1.0
        return t[0]

    ms = [dict(market_id=str(i), listed=dict(buy_yes=0.5, sell_yes=0.5), close_ts=3600 * (i + 1)) for i in range(5)]
    c = C()
    got = J.fetch_books(c, ms, (0.02, 0.98), max_books=5, reread=2, clock=clock, now=0.0)
    assert c.ids == ["0", "1", "2", "3", "4", "0", "1"]
    assert got["0"]["reads"] == 2 and got["4"]["reads"] == 1 and got["0"]["read_at"] > got["4"]["read_at"]
    c2 = C()
    J.fetch_books(c2, ms, (0.02, 0.98), max_books=5, reread=2, clock=clock, deadline=t[0] + 3, now=0.0)
    assert len(c2.ids) <= 3  # the deadline stops the crawl
