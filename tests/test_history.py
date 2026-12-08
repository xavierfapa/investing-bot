import pytest

from investbot.data import history
from investbot.data.markets import PairInfo
from investbot.data.store import Candle, CandleStore

H4 = 240
STEP = H4 * 60
T0 = 1_700_006_400  # aligned to 4h (multiple of 14400)
PAIR = PairInfo("BTC/EUR", "XBTEUR", "XXBTZEUR", "XBT/EUR", 0.0001, 0.5, 1, 8)


def store() -> CandleStore:
    return CandleStore(":memory:")


def test_parse_ohlc_drops_unclosed_candle():
    rows = [[T0, "1", "2", "0.5", "1.5", "1", "10", 3], [T0 + STEP, "1.5", "2", "1", "1.8", "1", "5", 2]]
    candles = history.parse_ohlc_rows(rows, H4, now=T0 + STEP + 60)
    assert [c.ts for c in candles] == [T0]
    assert candles[0].close == 1.5 and candles[0].volume == 10.0


def test_store_upsert_is_idempotent_and_reports_gaps():
    s = store()
    c = [Candle(T0 + i * STEP, 1, 1, 1, 1, 1) for i in (0, 1, 4)]
    s.upsert("BTC/EUR", H4, c, "ohlc")
    s.upsert("BTC/EUR", H4, c, "ohlc")
    cov = s.coverage("BTC/EUR", H4)
    assert cov.count == 3 and cov.missing == 2
    assert s.gaps("BTC/EUR", H4) == [(T0 + 2 * STEP, 2)]
    df = s.load("BTC/EUR", H4)
    assert list(df.columns) == ["open", "high", "low", "close", "volume", "trades"]
    assert str(df.index.tz) == "UTC"


def test_trade_aggregator_builds_ohlcv():
    agg = history.TradeAggregator(H4)
    for price, vol, ts in [(10, 1, T0 + 1), (12, 2, T0 + 100), (9, 1, T0 + 200), (11, 1, T0 + 300), (20, 1, T0 + STEP)]:
        agg.add(price, vol, ts)
    (c,) = agg.pop_closed(T0 + STEP)
    assert (c.open, c.high, c.low, c.close, c.volume, c.trades) == (10, 12, 9, 11, 5, 4)
    assert agg.open_buckets == [T0 + STEP]


class FakeTradesClient:
    """Serves trades in pages of `page` size, like Kraken's paginated endpoint.

    Like the real API, `since` is inclusive: each page starts by repeating the
    last trade of the previous page.
    """

    def __init__(self, trades, page=3):
        self.data = [(p, v, ts, tid) for tid, (p, v, ts) in enumerate(trades, start=1000)]
        self.page = page
        self.calls = 0

    def trades_fn(self, pair, since_ns=None, count=1000):
        self.calls += 1
        rest = [t for t in self.data if int(t[2] * 1e9) >= since_ns]
        chunk = rest[: self.page]
        rows = [[str(p), str(v), ts, "b", "m", "", tid] for p, v, ts, tid in chunk]
        last = int(chunk[-1][2] * 1e9) if chunk else since_ns
        return rows, last


def make_trades():
    out = []
    for b in range(4):  # 4 candles, 3 trades each
        for k in range(3):
            out.append((100 + b * 10 + k, 1.0, T0 + b * STEP + k * 60))
    return out


def run(client, s, **kw):
    class C:
        trades = staticmethod(client.trades_fn)
    return history.backfill_trades(C, s, PAIR, H4, T0, now=lambda: T0 + 4 * STEP + 10, **kw)


def test_backfill_writes_only_closed_candles():
    s = store()
    res = run(FakeTradesClient(make_trades()), s)
    assert res.done
    df = s.load("BTC/EUR", H4)
    assert len(df) == 4
    assert df["open"].tolist() == [100, 110, 120, 130]
    assert df["close"].tolist() == [102, 112, 122, 132]
    # The repeated first trade of each page must not be counted twice.
    assert df["volume"].tolist() == [3.0] * 4 and df["trades"].tolist() == [3] * 4
    assert s.get_cursor("BTC/EUR", H4, history.TRADES_JOB) == T0 + 4 * STEP


def test_backfill_resumes_and_matches_single_run():
    trades = make_trades()
    s1 = store()
    run(FakeTradesClient(trades, page=2), s1)

    s2 = store()
    first = run(FakeTradesClient(trades, page=2), s2, max_requests=3)
    assert not first.done
    second = run(FakeTradesClient(trades, page=2), s2)
    assert second.done
    a, b = s1.load("BTC/EUR", H4), s2.load("BTC/EUR", H4)
    assert a[["open", "high", "low", "close", "volume", "trades"]].equals(b[["open", "high", "low", "close", "volume", "trades"]])


def test_backfill_stops_at_end_ts():
    s = store()
    client = FakeTradesClient(make_trades())

    class C:
        trades = staticmethod(client.trades_fn)

    res = history.backfill_trades(C, s, PAIR, H4, T0, end_ts=T0 + 2 * STEP, now=lambda: T0 + 10 * STEP)
    assert res.done
    assert len(s.load("BTC/EUR", H4)) == 2


def test_import_kraken_csv(tmp_path):
    f = tmp_path / "XBTEUR_240.csv"
    f.write_text(f"{T0},1,2,0.5,1.5,10,3\n{T0 + STEP},1.5,2,1,1.8,5,2\n", encoding="utf-8")
    s = store()
    assert history.import_kraken_csv(f, s, "BTC/EUR", H4) == 2
    assert history.import_kraken_csv(f, s, "BTC/EUR", H4, start_ts=T0 + STEP) == 1


def test_import_csv_rejects_wrong_timeframe(tmp_path):
    f = tmp_path / "XBTEUR_60.csv"
    f.write_text(f"{T0 + 3600},1,2,0.5,1.5,10,3\n", encoding="utf-8")
    with pytest.raises(ValueError, match="not aligned"):
        history.import_kraken_csv(f, store(), "BTC/EUR", H4)


def test_backfill_with_earlier_start_ignores_later_checkpoint():
    """A previous run starting later must not make an earlier start skip history."""
    trades = make_trades()
    s = store()
    client = FakeTradesClient(trades, page=2)

    class C:
        trades = staticmethod(client.trades_fn)

    history.backfill_trades(C, s, PAIR, H4, T0 + 2 * STEP, now=lambda: T0 + 4 * STEP + 10)
    assert len(s.load("BTC/EUR", H4)) == 2  # only the last two candles
    history.backfill_trades(C, s, PAIR, H4, T0, now=lambda: T0 + 4 * STEP + 10)
    assert s.load("BTC/EUR", H4)["open"].tolist() == [100, 110, 120, 130]
