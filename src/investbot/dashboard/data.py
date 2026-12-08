"""Everything the dashboard shows, read-only from the ledger and market data.

Kept free of Streamlit so it can be unit-tested.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

import pandas as pd

from investbot.config import AppConfig
from investbot.data.store import CandleStore
from investbot.ledger import Ledger
from investbot.portfolio import FeeModel, Portfolio
from investbot.reporting import metrics


class BotStatus(str, Enum):
    RUNNING = "running"
    DAILY_BLOCKED = "daily_blocked"
    HALTED = "halted"
    STALE = "stale"          # no recent heartbeat: process down or stuck
    NO_DATA = "no_data"      # the paper bot never ran


@dataclass
class DashboardData:
    status: BotStatus
    account: dict[str, Any] | None = None
    heartbeat: dict[str, Any] = field(default_factory=dict)
    heartbeat_age_s: int | None = None
    portfolio: Portfolio | None = None
    equity: pd.Series | None = None          # strategy equity (initial capital first)
    benchmark: pd.Series | None = None       # buy & hold, same index
    positions: pd.DataFrame = field(default_factory=pd.DataFrame)
    trades: pd.DataFrame = field(default_factory=pd.DataFrame)
    risk_events: pd.DataFrame = field(default_factory=pd.DataFrame)
    signals: pd.DataFrame = field(default_factory=pd.DataFrame)
    rejections: pd.DataFrame = field(default_factory=pd.DataFrame)
    sessions: pd.DataFrame = field(default_factory=pd.DataFrame)
    strategy_metrics: dict[str, Any] = field(default_factory=dict)
    benchmark_metrics: dict[str, Any] = field(default_factory=dict)
    trade_metrics: dict[str, Any] = field(default_factory=dict)
    unrealized_pnl: float = 0.0


def _dt(s: pd.Series) -> pd.Series:
    return pd.to_datetime(s, unit="s", utc=True)


def _query(ledger: Ledger, sql: str, ts_cols: tuple[str, ...] = ("ts",)) -> pd.DataFrame:
    df = pd.read_sql_query(sql, ledger._db)
    for c in ts_cols:
        if c in df:
            df[c] = _dt(df[c])
    return df


def status_of(hb: dict[str, Any], age: int | None, stale_after_s: float) -> BotStatus:
    if not hb or age is None:
        return BotStatus.NO_DATA
    if age > stale_after_s:
        return BotStatus.STALE
    if hb.get("halted"):
        return BotStatus.HALTED
    if hb.get("daily_blocked"):
        return BotStatus.DAILY_BLOCKED
    return BotStatus.RUNNING


def load(cfg: AppConfig, now: float | None = None) -> DashboardData:
    now = time.time() if now is None else now
    path = cfg.storage.ledger_db
    if not path.exists():
        return DashboardData(BotStatus.NO_DATA)

    ledger = Ledger(path, readonly=True)
    try:
        account = ledger.account()
        if account is None:
            return DashboardData(BotStatus.NO_DATA)
        hb = ledger.get("heartbeat") or {}
        age = int(now - hb["ts"]) if hb else None
        stale_after = 5 * cfg.live.poll_interval_s + 120
        data = DashboardData(status_of(hb, age, stale_after), account, hb, age)

        pf = ledger.rebuild_portfolio()
        data.portfolio = pf
        prices: dict[str, float] = hb.get("prices") or {}
        stops: dict[str, float] = hb.get("stops") or {}

        rows = []
        for pair, pos in sorted(pf.positions.items()):
            price = prices.get(pair)
            value = pos.quantity * price if price else None
            upnl = value - pos.cost_basis if value is not None else None
            stop = stops.get(pair)
            rows.append({
                "pair": pair, "strategy": pos.strategy, "opened": pd.Timestamp(pos.opened_ts, unit="s", tz="UTC"),
                "quantity": pos.quantity, "entry_price": pos.avg_entry_price, "price": price, "value": value,
                "unrealized_pnl": upnl, "unrealized_pct": upnl / pos.cost_basis * 100 if upnl is not None else None,
                "stop": stop, "to_stop_pct": (stop / price - 1) * 100 if stop and price else None,
            })
            if upnl is not None:
                data.unrealized_pnl += upnl
        data.positions = pd.DataFrame(rows)

        data.trades = _query(ledger, "SELECT * FROM trades ORDER BY exit_ts DESC", ("entry_ts", "exit_ts"))
        data.risk_events = _query(ledger, "SELECT ts, kind, pair, detail FROM risk_events ORDER BY ts DESC")
        data.signals = _query(ledger, "SELECT ts, pair, strategy, action, reason FROM signals ORDER BY ts DESC")
        data.rejections = _query(ledger, "SELECT ts, pair, side, strategy, reason FROM rejections ORDER BY ts DESC")
        data.sessions = _query(
            ledger, "SELECT id, started_ts, stopped_ts, strategy, params, stop_reason FROM sessions ORDER BY id DESC",
            ("started_ts", "stopped_ts"),
        )

        eq = pd.read_sql_query("SELECT ts, equity FROM equity ORDER BY ts", ledger._db)
        series = pd.Series(eq["equity"].to_numpy(), index=_dt(eq["ts"]), name="equity", dtype=float)
        if hb.get("equity") is not None and (series.empty or hb["ts"] > series.index[-1].timestamp()):
            series.loc[pd.Timestamp(hb["ts"], unit="s", tz="UTC")] = float(hb["equity"])
        series = metrics.with_start(series.sort_index(), account["created_ts"], account["initial_capital"])
        data.equity = series

        data.benchmark = _benchmark(cfg, account, series)
        if len(series) > 1:
            data.strategy_metrics = metrics.curve_metrics(series, cfg.market.timeframe_minutes)
            if data.benchmark is not None:
                data.benchmark_metrics = metrics.curve_metrics(data.benchmark, cfg.market.timeframe_minutes)
        data.trade_metrics = metrics.trade_metrics(pf.closed_trades)
        return data
    finally:
        ledger.close()


def _benchmark(cfg: AppConfig, account: dict[str, Any], equity: pd.Series) -> pd.Series | None:
    """Equal-weight buy & hold of the configured pairs since the account was created."""
    if not cfg.storage.market_db.exists() or len(equity) < 2:
        return None
    tf = cfg.market.timeframe_minutes
    store = CandleStore(cfg.storage.market_db, readonly=True)
    try:
        start = account["created_ts"]
        candles = {p: store.load(p, tf, start_ts=start) for p in cfg.market.pairs}
    finally:
        store.close()
    if any(df.empty for df in candles.values()):
        return None
    return metrics.buy_and_hold(
        candles, start, equity.index, account["initial_capital"], FeeModel.from_config(cfg.fees), tf
    )


def backtest_reports(cfg: AppConfig) -> pd.DataFrame:
    """Summary of every backtest report under data/reports, newest first."""
    rows = []
    for summary in sorted((cfg.storage.data_dir / "reports").glob("*/summary.json"), reverse=True):
        try:
            s = json.loads(summary.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        sm, bm, tm = s.get("strategy_metrics", {}), s.get("buy_and_hold_metrics", {}), s.get("trade_metrics", {})
        rows.append({
            "report": summary.parent.name,
            "strategy": s.get("strategy", {}).get("name"),
            "params": json.dumps(s.get("strategy", {}).get("params", {})),
            "period": f"{s.get('period', {}).get('start', '')[:10]} → {s.get('period', {}).get('end', '')[:10]}",
            "return_pct": sm.get("total_return_pct"),
            "bh_return_pct": bm.get("total_return_pct"),
            "max_dd_pct": sm.get("max_drawdown_pct"),
            "sharpe": sm.get("sharpe"),
            "trades": tm.get("trades"),
            "path": str(summary.parent / "report.html"),
        })
    return pd.DataFrame(rows)


def report_html(cfg: AppConfig, name: str) -> str | None:
    """The report.html of one backtest, if `name` is a direct child of data/reports."""
    base = (cfg.storage.data_dir / "reports").resolve()
    target = (base / name / "report.html").resolve()
    if target.parent.parent != base or not target.exists():
        return None
    return target.read_text(encoding="utf-8")
