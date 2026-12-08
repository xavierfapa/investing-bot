"""Performance metrics for an equity curve and its closed trades.

Crypto trades 24/7, so annualisation uses 365 days. Sharpe uses a zero
risk-free rate and per-candle returns.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Mapping, Sequence

import numpy as np
import pandas as pd

from investbot.portfolio.fees import FeeModel
from investbot.portfolio.models import ClosedTrade, Side

YEAR_SECONDS = 365 * 24 * 3600


def with_start(equity: pd.Series, start_ts: int, initial: float) -> pd.Series:
    """Prepend the initial capital at the start time, so returns count from day one."""
    start = pd.Timestamp(start_ts, unit="s", tz="UTC")
    if len(equity) and equity.index[0] <= start:
        return equity
    head = pd.Series([initial], index=pd.DatetimeIndex([start]), name=equity.name)
    return pd.concat([head, equity])


def drawdown(equity: pd.Series) -> pd.Series:
    """Drawdown in % (<= 0) from the running peak."""
    return (equity / equity.cummax() - 1) * 100


def curve_metrics(equity: pd.Series, timeframe_minutes: int) -> dict[str, float | str | None]:
    start_v, end_v = float(equity.iloc[0]), float(equity.iloc[-1])
    seconds = (equity.index[-1] - equity.index[0]).total_seconds()
    years = seconds / YEAR_SECONDS if seconds > 0 else 0.0
    total = (end_v / start_v - 1) * 100
    cagr = ((end_v / start_v) ** (1 / years) - 1) * 100 if years > 0 and end_v > 0 else None

    rets = equity.pct_change().dropna()
    periods_per_year = 365 * 24 * 60 / timeframe_minutes
    vol = float(rets.std(ddof=1)) if len(rets) > 1 else 0.0
    sharpe = float(rets.mean()) / vol * math.sqrt(periods_per_year) if vol > 0 else None
    downside = rets[rets < 0]
    dvol = float(np.sqrt((downside**2).mean())) if len(downside) else 0.0
    sortino = float(rets.mean()) / dvol * math.sqrt(periods_per_year) if dvol > 0 else None

    dd = drawdown(equity)
    max_dd = float(dd.min())
    trough = dd.idxmin()
    # Longest time from a peak until equity got back to it (or to the end).
    longest = pd.Timedelta(0)
    peak_t = equity.index[0]
    for t, v in dd.items():
        if v >= 0:
            longest = max(longest, t - peak_t)
            peak_t = t
    longest = max(longest, equity.index[-1] - peak_t)

    return {
        "start_equity": start_v,
        "end_equity": end_v,
        "total_return_pct": total,
        "cagr_pct": cagr,
        "volatility_ann_pct": vol * math.sqrt(periods_per_year) * 100,
        "sharpe": sharpe,
        "sortino": sortino,
        "max_drawdown_pct": max_dd,
        "max_drawdown_date": trough.strftime("%Y-%m-%d") if max_dd < 0 else None,
        "longest_drawdown_days": round(longest.total_seconds() / 86400, 1),
        "years": round(years, 2),
    }


def trade_metrics(trades: Sequence[ClosedTrade]) -> dict[str, float | int | dict | None]:
    n = len(trades)
    if n == 0:
        return {"trades": 0}
    pnls = [t.pnl for t in trades]
    wins = [t for t in trades if t.pnl > 0]
    losses = [t for t in trades if t.pnl <= 0]
    gross_win = sum(t.pnl for t in wins)
    gross_loss = -sum(t.pnl for t in losses)
    hold_h = [(t.exit_ts - t.entry_ts) / 3600 for t in trades]
    by_pair: dict[str, dict[str, float]] = {}
    for t in trades:
        d = by_pair.setdefault(t.pair, {"trades": 0, "pnl": 0.0, "fees": 0.0})
        d["trades"] += 1
        d["pnl"] += t.pnl
        d["fees"] += t.fees
    return {
        "trades": n,
        "win_rate_pct": len(wins) / n * 100,
        "profit_factor": gross_win / gross_loss if gross_loss > 0 else None,
        "net_pnl": sum(pnls),
        "avg_trade_pct": sum(t.pnl_pct for t in trades) / n,
        "avg_win_pct": sum(t.pnl_pct for t in wins) / len(wins) if wins else None,
        "avg_loss_pct": sum(t.pnl_pct for t in losses) / len(losses) if losses else None,
        "best_trade_pct": max(t.pnl_pct for t in trades),
        "worst_trade_pct": min(t.pnl_pct for t in trades),
        "avg_holding_hours": sum(hold_h) / n,
        "trade_fees": sum(t.fees for t in trades),
        "exits_by_reason": dict(Counter(t.exit_reason if t.exit_reason in ("stop_loss", "kill_switch") else "signal" for t in trades)),
        "by_pair": by_pair,
    }


def buy_and_hold(
    candles: Mapping[str, pd.DataFrame],
    start_ts: int,
    index: pd.DatetimeIndex,
    initial: float,
    fees: FeeModel,
    timeframe_minutes: int,
) -> pd.Series:
    """Equal-weight buy & hold of every pair, bought at the first open after
    `start_ts` (same fees and slippage as the bot), marked at each close."""
    step = pd.Timedelta(minutes=timeframe_minutes)
    start = pd.Timestamp(start_ts, unit="s", tz="UTC")
    budget = initial / len(candles)
    cash = 0.0
    value = pd.Series(0.0, index=index)
    for pair, df in candles.items():
        df = df[df.index >= start]
        if df.empty:
            cash += budget
            continue
        price = fees.fill_price(Side.BUY, float(df["open"].iloc[0]))
        qty = budget / (1 + fees.taker_rate) / price
        closes = df["close"].copy()
        closes.index = closes.index + step  # value known at candle close
        marked = closes.reindex(index.union(closes.index)).ffill().reindex(index)
        value += (qty * marked).fillna(budget)
    return (value + cash).rename("buy_and_hold")
