"""Persistent record of the live paper account (data/ledger.sqlite).

Everything the bot does is written here: signals, fills, closed trades,
rejected orders, risk events and equity snapshots, each with the strategy
name. The dashboard reads this file. The portfolio itself is not stored: it
is rebuilt on start-up by replaying the fills, so it can never drift from
the record.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from investbot.engine.recorder import Recorder, SignalRecord
from investbot.portfolio.models import ClosedTrade, EquitySnapshot, Fill, OrderRequest, Rejection, Side
from investbot.portfolio.portfolio import Portfolio
from investbot.risk.state import RiskEvent

_SCHEMA = """
CREATE TABLE IF NOT EXISTS account (
    id              INTEGER PRIMARY KEY CHECK (id = 1),
    created_ts      INTEGER NOT NULL,
    initial_capital REAL    NOT NULL,
    quote_currency  TEXT    NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    started_ts INTEGER NOT NULL,
    stopped_ts INTEGER,
    strategy   TEXT    NOT NULL,
    params     TEXT    NOT NULL,
    config     TEXT    NOT NULL,
    stop_reason TEXT
);
CREATE TABLE IF NOT EXISTS signals (
    id INTEGER PRIMARY KEY AUTOINCREMENT, session_id INTEGER, ts INTEGER NOT NULL,
    pair TEXT NOT NULL, strategy TEXT NOT NULL, action TEXT NOT NULL, reason TEXT
);
CREATE TABLE IF NOT EXISTS fills (
    order_id INTEGER PRIMARY KEY, session_id INTEGER, ts INTEGER NOT NULL, pair TEXT NOT NULL,
    side TEXT NOT NULL, quantity REAL NOT NULL, ref_price REAL NOT NULL, price REAL NOT NULL,
    notional REAL NOT NULL, fee REAL NOT NULL, strategy TEXT NOT NULL, reason TEXT,
    realized_pnl REAL
);
CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT, session_id INTEGER, pair TEXT NOT NULL,
    strategy TEXT NOT NULL, entry_ts INTEGER NOT NULL, exit_ts INTEGER NOT NULL,
    quantity REAL NOT NULL, entry_price REAL NOT NULL, exit_price REAL NOT NULL,
    fees REAL NOT NULL, pnl REAL NOT NULL, pnl_pct REAL NOT NULL, exit_reason TEXT
);
CREATE TABLE IF NOT EXISTS rejections (
    id INTEGER PRIMARY KEY AUTOINCREMENT, session_id INTEGER, ts INTEGER NOT NULL,
    pair TEXT NOT NULL, side TEXT NOT NULL, strategy TEXT NOT NULL, order_reason TEXT, reason TEXT
);
CREATE TABLE IF NOT EXISTS risk_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, session_id INTEGER, ts INTEGER NOT NULL,
    kind TEXT NOT NULL, detail TEXT, pair TEXT
);
CREATE TABLE IF NOT EXISTS equity (
    ts INTEGER PRIMARY KEY, session_id INTEGER, cash REAL NOT NULL,
    positions_value REAL NOT NULL, equity REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY, value TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_fills_ts ON fills(ts);
CREATE INDEX IF NOT EXISTS idx_trades_exit ON trades(exit_ts);
CREATE INDEX IF NOT EXISTS idx_risk_ts ON risk_events(ts);
"""


class LedgerError(RuntimeError):
    pass


class Ledger(Recorder):
    def __init__(self, path: str | Path, readonly: bool = False):
        """`readonly=True` (dashboard) never writes: no schema creation, SQLite read-only mode."""
        self.path = Path(path)
        self.session_id: int | None = None
        if readonly:
            if not self.path.exists():
                raise FileNotFoundError(self.path)
            self._db = sqlite3.connect(f"{self.path.resolve().as_uri()}?mode=ro", uri=True)
            return
        if str(path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path))
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(_SCHEMA)

    def close(self) -> None:
        self._db.close()

    # -- account and sessions -----------------------------------------------

    def ensure_account(self, initial_capital: float, quote: str, now: int) -> tuple[float, str]:
        """Create the account on first use; afterwards the stored capital wins."""
        row = self._db.execute("SELECT initial_capital, quote_currency FROM account").fetchone()
        if row is None:
            with self._db:
                self._db.execute("INSERT INTO account VALUES (1, ?, ?, ?)", (now, initial_capital, quote))
            return initial_capital, quote
        return float(row[0]), row[1]

    def account(self) -> dict[str, Any] | None:
        row = self._db.execute("SELECT created_ts, initial_capital, quote_currency FROM account").fetchone()
        return None if row is None else {"created_ts": row[0], "initial_capital": row[1], "quote_currency": row[2]}

    def start_session(self, now: int, strategy: str, params: dict, config: dict) -> int:
        with self._db:
            cur = self._db.execute(
                "INSERT INTO sessions (started_ts, strategy, params, config) VALUES (?,?,?,?)",
                (now, strategy, json.dumps(params), json.dumps(config, default=str)),
            )
        self.session_id = cur.lastrowid
        return self.session_id

    def stop_session(self, now: int, reason: str) -> None:
        if self.session_id is None:
            return
        with self._db:
            self._db.execute(
                "UPDATE sessions SET stopped_ts=?, stop_reason=? WHERE id=?", (now, reason, self.session_id)
            )

    # -- Recorder interface ---------------------------------------------------

    def signal(self, rec: SignalRecord) -> None:
        with self._db:
            self._db.execute(
                "INSERT INTO signals (session_id, ts, pair, strategy, action, reason) VALUES (?,?,?,?,?,?)",
                (self.session_id, rec.ts, rec.pair, rec.strategy, rec.action, rec.reason),
            )

    def fill(self, f: Fill) -> None:
        with self._db:
            self._db.execute(
                "INSERT INTO fills VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (f.order_id, self.session_id, f.ts, f.pair, f.side.value, f.quantity, f.ref_price, f.price,
                 f.notional, f.fee, f.strategy, f.reason, f.realized_pnl),
            )

    def trade(self, t: ClosedTrade) -> None:
        with self._db:
            self._db.execute(
                "INSERT INTO trades (session_id, pair, strategy, entry_ts, exit_ts, quantity, entry_price,"
                " exit_price, fees, pnl, pnl_pct, exit_reason) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (self.session_id, t.pair, t.strategy, t.entry_ts, t.exit_ts, t.quantity, t.entry_price,
                 t.exit_price, t.fees, t.pnl, t.pnl_pct, t.exit_reason),
            )

    def rejection(self, ts: int, rej: Rejection) -> None:
        o = rej.order
        with self._db:
            self._db.execute(
                "INSERT INTO rejections (session_id, ts, pair, side, strategy, order_reason, reason)"
                " VALUES (?,?,?,?,?,?,?)",
                (self.session_id, ts, o.pair, o.side.value, o.strategy, o.reason, rej.reason),
            )

    def risk_event(self, e: RiskEvent) -> None:
        with self._db:
            self._db.execute(
                "INSERT INTO risk_events (session_id, ts, kind, detail, pair) VALUES (?,?,?,?,?)",
                (self.session_id, e.ts, e.kind.value, e.detail, e.pair),
            )

    def equity(self, s: EquitySnapshot) -> None:
        with self._db:
            self._db.execute(
                "INSERT OR REPLACE INTO equity VALUES (?,?,?,?,?)",
                (s.ts, self.session_id, s.cash, s.positions_value, s.equity),
            )

    # -- recovery -------------------------------------------------------------

    def fills(self) -> list[Fill]:
        rows = self._db.execute(
            "SELECT order_id, pair, side, quantity, ref_price, price, notional, fee, ts, strategy, reason,"
            " realized_pnl FROM fills ORDER BY order_id"
        ).fetchall()
        return [Fill(r[0], r[1], Side(r[2]), r[3], r[4], r[5], r[6], r[7], r[8], r[9], r[10], r[11]) for r in rows]

    def rebuild_portfolio(self) -> Portfolio:
        acc = self.account()
        if acc is None:
            raise LedgerError("ledger has no account yet")
        pf = Portfolio(acc["initial_capital"], acc["quote_currency"])
        for f in self.fills():
            pf.apply_fill(f)
        return pf

    def next_order_id(self) -> int:
        (m,) = self._db.execute("SELECT COALESCE(MAX(order_id), 0) FROM fills").fetchone()
        return int(m) + 1

    # -- key/value state ------------------------------------------------------

    def get(self, key: str, default: Any = None) -> Any:
        row = self._db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return default if row is None else json.loads(row[0])

    def set(self, key: str, value: Any) -> None:
        with self._db:
            self._db.execute("INSERT OR REPLACE INTO kv VALUES (?,?)", (key, json.dumps(value)))

    def save_pending(self, pending: dict[str, OrderRequest]) -> None:
        self.set("pending_orders", [
            {"pair": o.pair, "side": o.side.value, "strategy": o.strategy, "reason": o.reason,
             "ts": o.ts, "quote_amount": o.quote_amount, "quantity": o.quantity}
            for o in pending.values()
        ])

    def load_pending(self) -> dict[str, OrderRequest]:
        out = {}
        for d in self.get("pending_orders", []):
            o = OrderRequest(d["pair"], Side(d["side"]), d["strategy"], d["reason"], d["ts"],
                             quote_amount=d["quote_amount"], quantity=d["quantity"])
            out[o.pair] = o
        return out

    def heartbeat(self, now: int, **info: Any) -> None:
        self.set("heartbeat", {"ts": now, **info})
