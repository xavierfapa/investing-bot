"""Local candle cache in SQLite (data/market.sqlite).

Only *closed* candles are stored. Timestamps are the candle open time in UTC
seconds. Writes are upserts, so every download can be safely repeated.
"""

from __future__ import annotations

import dataclasses
import json
import sqlite3
import time
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

import pandas as pd

from investbot.data.markets import PairInfo

_SCHEMA = """
CREATE TABLE IF NOT EXISTS candles (
    pair      TEXT    NOT NULL,
    timeframe INTEGER NOT NULL,      -- minutes
    ts        INTEGER NOT NULL,      -- open time, unix seconds UTC
    open      REAL    NOT NULL,
    high      REAL    NOT NULL,
    low       REAL    NOT NULL,
    close     REAL    NOT NULL,
    volume    REAL    NOT NULL,
    trades    INTEGER,
    source    TEXT    NOT NULL,      -- ohlc | trades | csv
    PRIMARY KEY (pair, timeframe, ts)
);
CREATE TABLE IF NOT EXISTS pairs (
    symbol    TEXT PRIMARY KEY,
    info      TEXT NOT NULL,         -- PairInfo as JSON
    updated   INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS fetch_state (
    pair      TEXT    NOT NULL,
    timeframe INTEGER NOT NULL,
    job       TEXT    NOT NULL,
    cursor    INTEGER NOT NULL,
    PRIMARY KEY (pair, timeframe, job)
);
"""


@dataclass(frozen=True)
class Candle:
    ts: int
    open: float
    high: float
    low: float
    close: float
    volume: float
    trades: int | None = None


@dataclass(frozen=True)
class CoverageInfo:
    pair: str
    timeframe: int
    count: int
    first_ts: int | None
    last_ts: int | None
    missing: int  # expected candles between first and last that are absent


class CandleStore:
    def __init__(self, path: str | Path, readonly: bool = False):
        self.path = Path(path)
        if readonly:
            if not self.path.exists():
                raise FileNotFoundError(self.path)
            self._db = sqlite3.connect(f"{self.path.resolve().as_uri()}?mode=ro", uri=True)
            return
        if str(path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path))
        self._db.executescript(_SCHEMA)
        self._db.execute("PRAGMA journal_mode=WAL")

    def close(self) -> None:
        self._db.close()

    def __enter__(self) -> "CandleStore":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def upsert(self, pair: str, timeframe: int, candles: Iterable[Candle], source: str) -> int:
        rows = [
            (pair, timeframe, c.ts, c.open, c.high, c.low, c.close, c.volume, c.trades, source)
            for c in candles
        ]
        with self._db:
            self._db.executemany(
                "INSERT OR REPLACE INTO candles VALUES (?,?,?,?,?,?,?,?,?,?)", rows
            )
        return len(rows)

    def load(self, pair: str, timeframe: int, start_ts: int | None = None, end_ts: int | None = None) -> pd.DataFrame:
        q = "SELECT ts, open, high, low, close, volume, trades FROM candles WHERE pair=? AND timeframe=?"
        args: list[object] = [pair, timeframe]
        if start_ts is not None:
            q += " AND ts >= ?"
            args.append(start_ts)
        if end_ts is not None:
            q += " AND ts < ?"
            args.append(end_ts)
        q += " ORDER BY ts"
        df = pd.read_sql_query(q, self._db, params=args)
        df.index = pd.to_datetime(df.pop("ts"), unit="s", utc=True)
        df.index.name = "time"
        return df

    def timestamps(self, pair: str, timeframe: int) -> list[int]:
        cur = self._db.execute(
            "SELECT ts FROM candles WHERE pair=? AND timeframe=? ORDER BY ts", (pair, timeframe)
        )
        return [r[0] for r in cur]

    def coverage(self, pair: str, timeframe: int) -> CoverageInfo:
        count, first, last = self._db.execute(
            "SELECT COUNT(*), MIN(ts), MAX(ts) FROM candles WHERE pair=? AND timeframe=?",
            (pair, timeframe),
        ).fetchone()
        missing = 0
        if count:
            expected = (last - first) // (timeframe * 60) + 1
            missing = expected - count
        return CoverageInfo(pair, timeframe, count, first, last, missing)

    def gaps(self, pair: str, timeframe: int) -> list[tuple[int, int]]:
        """Return (first_missing_ts, candles_missing) for each hole in the series."""
        step = timeframe * 60
        ts = self.timestamps(pair, timeframe)
        return [(a + step, (b - a) // step - 1) for a, b in zip(ts, ts[1:]) if b - a > step]

    def get_cursor(self, pair: str, timeframe: int, job: str) -> int | None:
        row = self._db.execute(
            "SELECT cursor FROM fetch_state WHERE pair=? AND timeframe=? AND job=?",
            (pair, timeframe, job),
        ).fetchone()
        return row[0] if row else None

    def set_cursor(self, pair: str, timeframe: int, job: str, cursor: int) -> None:
        with self._db:
            self._db.execute(
                "INSERT OR REPLACE INTO fetch_state VALUES (?,?,?,?)", (pair, timeframe, job, cursor)
            )

    def save_pairs(self, infos: Iterable[PairInfo]) -> None:
        now = int(time.time())
        with self._db:
            self._db.executemany(
                "INSERT OR REPLACE INTO pairs VALUES (?,?,?)",
                [(i.symbol, json.dumps(dataclasses.asdict(i)), now) for i in infos],
            )

    def load_pairs(self, symbols: Iterable[str]) -> dict[str, PairInfo]:
        """Kraken metadata saved by an earlier online command (for offline backtests)."""
        out: dict[str, PairInfo] = {}
        for sym in symbols:
            row = self._db.execute("SELECT info FROM pairs WHERE symbol=?", (sym,)).fetchone()
            if row is None:
                raise KeyError(f"No Kraken metadata stored for {sym}; run `investbot pairs` once online")
            out[sym] = PairInfo(**json.loads(row[0]))
        return out
