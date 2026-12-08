"""Moving-average crossover (long-only signals).

BUY  when the fast MA crosses above the slow MA on the candle that just closed.
SELL when the fast MA crosses below the slow MA.
Signals are crossover *events*: after a stop-loss exit the strategy does not
re-enter until the next bullish cross.
"""

from __future__ import annotations

from typing import Literal

import pandas as pd
from pydantic import Field, model_validator

from investbot.strategy.base import Action, Signal, Strategy, StrategyParams
from investbot.strategy.registry import register


class MACrossParams(StrategyParams):
    fast: int = Field(20, ge=1, description="Fast moving-average period (candles)")
    slow: int = Field(50, ge=2, description="Slow moving-average period (candles)")
    ma_type: Literal["sma", "ema"] = "sma"

    @model_validator(mode="after")
    def _fast_below_slow(self) -> "MACrossParams":
        if self.fast >= self.slow:
            raise ValueError(f"fast ({self.fast}) must be smaller than slow ({self.slow})")
        return self


@register
class MACross(Strategy):
    name = "ma_cross"
    Params = MACrossParams
    params: MACrossParams

    @property
    def warmup(self) -> int:
        # slow MA needs `slow` candles, plus one more to detect the cross.
        return self.params.slow + 1

    def _ma(self, close: pd.Series, period: int) -> pd.Series:
        if self.params.ma_type == "ema":
            return close.ewm(span=period, adjust=False, min_periods=period).mean()
        return close.rolling(period, min_periods=period).mean()

    def on_candle(self, pair: str, candles: pd.DataFrame) -> Signal:
        if len(candles) < self.warmup:
            return Signal.hold("warmup")
        close = candles["close"]
        fast = self._ma(close, self.params.fast)
        slow = self._ma(close, self.params.slow)
        prev_diff = fast.iloc[-2] - slow.iloc[-2]
        diff = fast.iloc[-1] - slow.iloc[-1]
        if pd.isna(prev_diff) or pd.isna(diff):
            return Signal.hold("warmup")
        p = self.params
        if prev_diff <= 0 < diff:
            return Signal(Action.BUY, f"{p.ma_type}{p.fast} crossed above {p.ma_type}{p.slow}")
        if prev_diff >= 0 > diff:
            return Signal(Action.SELL, f"{p.ma_type}{p.fast} crossed below {p.ma_type}{p.slow}")
        return Signal.hold()
