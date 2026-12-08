"""Strategy interface.

A strategy only sees *closed* candles and only answers "what do you want to do
with this pair now?". It never touches money, sizing or risk: that is the job
of the risk manager and the portfolio, so strategies can be swapped freely.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import Enum
from typing import ClassVar

import pandas as pd
from pydantic import BaseModel, ConfigDict


class Action(str, Enum):
    BUY = "BUY"
    SELL = "SELL"
    HOLD = "HOLD"


@dataclass(frozen=True)
class Signal:
    action: Action
    reason: str = ""

    @classmethod
    def hold(cls, reason: str = "") -> "Signal":
        return cls(Action.HOLD, reason)


class StrategyParams(BaseModel):
    """Base class for strategy parameters. Unknown keys are rejected."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class Strategy(ABC):
    #: Unique name used in the YAML (`strategy.name`) and stored with every trade.
    name: ClassVar[str]
    #: Pydantic model that validates `strategy.params`.
    Params: ClassVar[type[StrategyParams]]

    def __init__(self, params: StrategyParams):
        self.params = params

    @property
    @abstractmethod
    def warmup(self) -> int:
        """Number of closed candles needed before signals are meaningful."""

    @abstractmethod
    def on_candle(self, pair: str, candles: pd.DataFrame) -> Signal:
        """Decide after a candle closes.

        `candles` holds closed candles for `pair`, oldest first, indexed by the
        candle open time (UTC) with columns open, high, low, close, volume.
        The last row is the candle that has just closed.
        """
