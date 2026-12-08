"""Where the engine reports what happened.

The backtest keeps everything in memory; the live paper bot (milestone 5)
will plug in a SQLite ledger implementing the same interface.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from investbot.portfolio.models import ClosedTrade, EquitySnapshot, Fill, Rejection
from investbot.risk.state import RiskEvent
from investbot.strategy.base import Signal


@dataclass(frozen=True)
class SignalRecord:
    ts: int
    pair: str
    strategy: str
    action: str
    reason: str


class Recorder:
    """No-op base class: override what you need."""

    def signal(self, rec: SignalRecord) -> None: ...
    def fill(self, fill: Fill) -> None: ...
    def trade(self, trade: ClosedTrade) -> None: ...
    def rejection(self, ts: int, rej: Rejection) -> None: ...
    def risk_event(self, event: RiskEvent) -> None: ...
    def equity(self, snap: EquitySnapshot) -> None: ...


@dataclass
class MemoryRecorder(Recorder):
    signals: list[SignalRecord] = field(default_factory=list)
    fills: list[Fill] = field(default_factory=list)
    trades: list[ClosedTrade] = field(default_factory=list)
    rejections: list[tuple[int, Rejection]] = field(default_factory=list)
    risk_events: list[RiskEvent] = field(default_factory=list)
    equity_curve: list[EquitySnapshot] = field(default_factory=list)

    def signal(self, rec: SignalRecord) -> None:
        self.signals.append(rec)

    def fill(self, fill: Fill) -> None:
        self.fills.append(fill)

    def trade(self, trade: ClosedTrade) -> None:
        self.trades.append(trade)

    def rejection(self, ts: int, rej: Rejection) -> None:
        self.rejections.append((ts, rej))

    def risk_event(self, event: RiskEvent) -> None:
        self.risk_events.append(event)

    def equity(self, snap: EquitySnapshot) -> None:
        self.equity_curve.append(snap)


def signal_record(ts: int, pair: str, strategy: str, sig: Signal) -> SignalRecord:
    return SignalRecord(ts, pair, strategy, sig.action.value, sig.reason)
