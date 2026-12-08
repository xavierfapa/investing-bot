"""Getting candles into the local store.

Kraken's OHLC endpoint only returns the latest 720 candles (~120 days at 4h),
so a multi-year backtest needs another source. Three paths, combinable:

1. `fetch_recent`      OHLC endpoint: fast, last 720 candles. Also what the
                       live paper bot uses.
2. `import_kraken_csv` Kraken's downloadable OHLCVT CSV files: fastest way to
                       get years of history (manual download).
3. `backfill_trades`   Rebuild candles from the paginated public Trades
                       endpoint: fully automatic but slow (hours for 4 years
                       of BTC/EUR). Resumable: progress is checkpointed.
"""

from __future__ import annotations

import csv
import logging
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

from investbot.data.kraken_public import KrakenPublicClient
from investbot.data.markets import PairInfo
from investbot.data.store import Candle, CandleStore

log = logging.getLogger(__name__)

TRADES_JOB = "trades_backfill"
TRADES_ORIGIN = "trades_backfill_origin"


def bucket_start(ts: float, timeframe: int) -> int:
    step = timeframe * 60
    return int(ts // step) * step


def parse_ohlc_rows(rows: Iterable[list], timeframe: int, now: float) -> list[Candle]:
    """Convert Kraken OHLC rows to candles, dropping any candle not yet closed."""
    step = timeframe * 60
    out = []
    for r in rows:
        ts = int(r[0])
        if ts + step > now:
            continue
        out.append(Candle(ts, float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[6]), int(r[7])))
    return out


def fetch_recent(client: KrakenPublicClient, store: CandleStore, pair: PairInfo, timeframe: int) -> int:
    rows, _ = client.ohlc(pair.altname, timeframe)
    candles = parse_ohlc_rows(rows, timeframe, now=client.server_time())
    return store.upsert(pair.symbol, timeframe, candles, source="ohlc")


# -- CSV import -----------------------------------------------------------

def read_kraken_csv(path: str | Path) -> list[Candle]:
    """Read a Kraken OHLCVT file: no header; timestamp,open,high,low,close,volume,trades."""
    out = []
    with Path(path).open(newline="", encoding="utf-8") as fh:
        for row in csv.reader(fh):
            if not row or not row[0].strip().isdigit():
                continue  # skip blanks / a header if someone added one
            ts, o, h, l, c, v = row[:6]
            trades = int(row[6]) if len(row) > 6 and row[6] else None
            out.append(Candle(int(ts), float(o), float(h), float(l), float(c), float(v), trades))
    return out


def import_kraken_csv(
    path: str | Path, store: CandleStore, symbol: str, timeframe: int, start_ts: int | None = None
) -> int:
    candles = read_kraken_csv(path)
    step = timeframe * 60
    bad = [c.ts for c in candles if c.ts % step]
    if bad:
        raise ValueError(
            f"{path}: timestamps not aligned to {timeframe}m candles (e.g. {bad[0]}). "
            "Is this the right file for this timeframe?"
        )
    if start_ts is not None:
        candles = [c for c in candles if c.ts >= start_ts]
    return store.upsert(symbol, timeframe, candles, source="csv")


# -- Trades backfill -------------------------------------------------------

@dataclass
class _Bucket:
    ts: int
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0
    trades: int = 0

    def add(self, price: float, volume: float) -> None:
        self.high = max(self.high, price)
        self.low = min(self.low, price)
        self.close = price
        self.volume += volume
        self.trades += 1

    def to_candle(self) -> Candle:
        return Candle(self.ts, self.open, self.high, self.low, self.close, self.volume, self.trades)


@dataclass
class TradeAggregator:
    """Folds trades (in time order) into fixed-size candles."""

    timeframe: int
    _buckets: dict[int, _Bucket] = field(default_factory=dict)

    def add(self, price: float, volume: float, ts: float) -> None:
        b = bucket_start(ts, self.timeframe)
        bucket = self._buckets.get(b)
        if bucket is None:
            self._buckets[b] = _Bucket(b, price, price, price, price, volume, 1)
        else:
            bucket.add(price, volume)

    def pop_closed(self, before_ts: int) -> list[Candle]:
        """Remove and return buckets that start before `before_ts`."""
        done = sorted(k for k in self._buckets if k < before_ts)
        return [self._buckets.pop(k).to_candle() for k in done]

    @property
    def open_buckets(self) -> list[int]:
        return sorted(self._buckets)


@dataclass
class BackfillProgress:
    requests: int
    trades: int
    candles_written: int
    reached_ts: int
    done: bool


def backfill_trades(
    client: KrakenPublicClient,
    store: CandleStore,
    pair: PairInfo,
    timeframe: int,
    start_ts: int,
    end_ts: int | None = None,
    *,
    max_requests: int | None = None,
    on_progress: Callable[[BackfillProgress], None] | None = None,
    now: Callable[[], float] = time.time,
) -> BackfillProgress:
    """Build candles from public trades, from `start_ts` up to `end_ts` (or now).

    Resumes from the checkpoint stored by a previous run if it is past
    `start_ts`. Only complete candles are written; the checkpoint is the start
    of the first incomplete candle, so a resumed run rebuilds it from scratch.
    """
    start = bucket_start(start_ts, timeframe)
    # A checkpoint only means "everything from origin up to cursor is done".
    # Resume from it only if that earlier run started at or before our start;
    # otherwise the range [start, origin) was never downloaded.
    cursor = store.get_cursor(pair.symbol, timeframe, TRADES_JOB)
    origin = store.get_cursor(pair.symbol, timeframe, TRADES_ORIGIN)
    if cursor is not None and origin is not None and origin <= start < cursor:
        log.info("%s: resuming trades backfill from %s", pair.symbol, cursor)
        start = cursor
    else:
        store.set_cursor(pair.symbol, timeframe, TRADES_ORIGIN, start)

    agg = TradeAggregator(timeframe)
    since_ns = start * 1_000_000_000 - 1
    requests = trades_seen = written = 0
    reached = start
    done = False
    last_trade_id: int | None = None

    while True:
        if max_requests is not None and requests >= max_requests:
            break
        fetched_at = now()
        rows, last_ns = client.trades(pair.altname, since_ns=since_ns)
        requests += 1

        stop_at_end = False
        for r in rows:
            # Kraken repeats the last trade of the previous page at the start of
            # the next one. Trade ids increase monotonically, so skip seen ones.
            trade_id = int(r[6])
            if last_trade_id is not None and trade_id <= last_trade_id:
                continue
            last_trade_id = trade_id
            ts = float(r[2])
            if ts < start:
                continue
            if end_ts is not None and ts >= end_ts:
                stop_at_end = True
                break
            agg.add(float(r[0]), float(r[1]), ts)
            trades_seen += 1
            reached = int(ts)

        # A short page is not trusted as "the end": we only stop on an empty page.
        caught_up = not rows or last_ns <= since_ns or stop_at_end
        if caught_up:
            # Every candle that ended before `now` (or before end_ts) is complete.
            limit = bucket_start(min(end_ts or fetched_at, fetched_at), timeframe)
        else:
            # More pages to come: the newest bucket may still be receiving trades.
            open_b = agg.open_buckets
            limit = open_b[-1] if open_b else start

        closed = agg.pop_closed(limit)
        if closed:
            written += store.upsert(pair.symbol, timeframe, closed, source="trades")
        checkpoint = max(limit, start) if caught_up else (agg.open_buckets[0] if agg.open_buckets else limit)
        store.set_cursor(pair.symbol, timeframe, TRADES_JOB, checkpoint)

        progress = BackfillProgress(requests, trades_seen, written, reached, caught_up)
        if on_progress:
            on_progress(progress)
        if caught_up:
            done = True
            break
        since_ns = last_ns

    return BackfillProgress(requests, trades_seen, written, reached, done)
