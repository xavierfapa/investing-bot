"""Backtest: replay stored candles through the engine.

Per candle t (all pairs aligned on the same open times):
  1. queued orders execute at t's open (plus slippage)
  2. stop-losses are checked against t's open/low
  3. at t's close: mark equity, risk limits, strategy signals -> queue orders
The strategy sees at most `history_window` candles, the same as the live bot
gets from Kraken's OHLC endpoint, so both modes compute identical signals.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone

import pandas as pd

from investbot.config import AppConfig
from investbot.data.markets import PairInfo
from investbot.engine.core import Engine
from investbot.engine.recorder import MemoryRecorder
from investbot.portfolio import FeeModel, Portfolio, SimBroker
from investbot.risk import RiskManager
from investbot.strategy import registry

HISTORY_WINDOW = 720  # Kraken OHLC returns at most 720 candles


def unix_seconds(index: pd.DatetimeIndex) -> list[int]:
    """Unix seconds, whatever the index resolution (ns, us, s)."""
    epoch = pd.Timestamp(0, tz="UTC")
    return [int(x) for x in (index - epoch) // pd.Timedelta(seconds=1)]


def to_ts(d: date) -> int:
    return int(datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp())


@dataclass
class BacktestResult:
    config: AppConfig
    candles: dict[str, pd.DataFrame]   # full data used (warmup included)
    start_ts: int                      # first traded candle (open time)
    end_ts: int                        # last processed candle close time
    recorder: MemoryRecorder
    portfolio: Portfolio
    halted: bool

    @property
    def equity(self) -> pd.Series:
        curve = self.recorder.equity_curve
        idx = pd.to_datetime([s.ts for s in curve], unit="s", utc=True)
        return pd.Series([s.equity for s in curve], index=idx, name="equity")


def run_backtest(
    cfg: AppConfig,
    candles: dict[str, pd.DataFrame],
    pairs: dict[str, PairInfo],
    start: date | None = None,
    end: date | None = None,
    history_window: int = HISTORY_WINDOW,
) -> BacktestResult:
    """Run a backtest over `candles` (one DataFrame per pair, as CandleStore.load returns)."""
    start_ts = to_ts(start or cfg.backtest.start)
    end_d = end or cfg.backtest.end
    end_ts = to_ts(end_d) if end_d else None
    step = cfg.market.timeframe_minutes * 60

    strategy = registry.build(cfg.strategy.name, cfg.strategy.params)
    if history_window < strategy.warmup:
        raise ValueError(f"history_window {history_window} < strategy warmup {strategy.warmup}")
    portfolio = Portfolio(cfg.portfolio.initial_capital, cfg.portfolio.quote_currency)
    recorder = MemoryRecorder()
    engine = Engine(
        strategy,
        RiskManager(cfg.risk),
        SimBroker(FeeModel.from_config(cfg.fees), pairs),
        portfolio,
        recorder,
    )

    # Integer positions for fast slicing; timestamps in unix seconds.
    data = {}
    for pair, df in candles.items():
        if df.empty:
            raise ValueError(f"no candles for {pair}")
        ts = unix_seconds(df.index)
        data[pair] = (df, ts, {int(t): i for i, t in enumerate(ts)})

    all_ts = sorted({int(t) for _, ts, _ in data.values() for t in ts})
    traded = [t for t in all_ts if t >= start_ts and (end_ts is None or t + step <= end_ts)]
    if not traded:
        raise ValueError("no candles inside the backtest period")

    for t in traded:
        bars = {}
        for pair, (df, _, pos) in data.items():
            i = pos.get(t)
            if i is not None:
                bars[pair] = (df, i)

        engine.execute_pending(t, {p: float(df["open"].iat[i]) for p, (df, i) in bars.items()})
        for pair, (df, i) in sorted(bars.items()):
            engine.check_stops(t, pair, float(df["open"].iat[i]), float(df["low"].iat[i]))
        windows = {p: df.iloc[max(0, i - history_window + 1): i + 1] for p, (df, i) in bars.items()}
        engine.close_candle(t + step, windows)

    return BacktestResult(cfg, candles, traded[0], traded[-1] + step, recorder, portfolio, engine.risk.halted)
