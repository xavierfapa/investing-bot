"""Trading engine shared by the backtest and the live paper bot.

The engine is driven in three steps per candle, so the same code serves both
modes:

1. `execute_pending(ts, prices)`  run orders decided at the previous close.
   Backtest: at the next candle's open. Live: at the current ticker price.
2. `check_stops(ts, pair, open, low)`  stop-losses against a candle's range.
3. `close_candle(ts_close, windows)`  mark equity, apply risk limits, ask the
   strategy for signals, and queue approved orders for step 1.

Decisions are only made on closed candles and only executed afterwards, so the
engine can never trade on information it would not have had.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping

import pandas as pd

from investbot.engine.recorder import Recorder, signal_record
from investbot.portfolio.broker import SimBroker
from investbot.portfolio.models import Fill, OrderRequest, Rejection, Side
from investbot.portfolio.portfolio import Portfolio
from investbot.risk.manager import RiskManager
from investbot.risk.state import RiskEvent, RiskEventKind
from investbot.strategy.base import Action, Strategy

log = logging.getLogger(__name__)


class Engine:
    def __init__(
        self,
        strategy: Strategy,
        risk: RiskManager,
        broker: SimBroker,
        portfolio: Portfolio,
        recorder: Recorder | None = None,
    ):
        self.strategy = strategy
        self.risk = risk
        self.broker = broker
        self.portfolio = portfolio
        self.recorder = recorder or Recorder()
        self.pending: dict[str, OrderRequest] = {}
        self.last_prices: dict[str, float] = {}

    @property
    def strategy_name(self) -> str:
        return self.strategy.name

    # -- execution --------------------------------------------------------

    def _execute(self, order: OrderRequest, ref_price: float, ts: int) -> Fill | None:
        res = self.broker.execute(order, ref_price, ts, self.portfolio)
        if isinstance(res, Rejection):
            log.info("order rejected %s %s: %s", order.side.value, order.pair, res.reason)
            self.recorder.rejection(ts, res)
            return None
        self.risk.on_fill(res, self.portfolio)
        self.recorder.fill(res)
        if res.side is Side.SELL:
            self.recorder.trade(self.portfolio.closed_trades[-1])
        return res

    def execute_pending(self, ts: int, prices: Mapping[str, float]) -> list[Fill]:
        """Execute queued orders at `prices` (sells first, to free cash)."""
        fills = []
        orders = sorted(self.pending.values(), key=lambda o: (o.side is Side.BUY, o.pair))
        for order in orders:
            price = prices.get(order.pair)
            if price is None:
                continue  # no price for this pair yet: keep it queued
            del self.pending[order.pair]
            if order.side is Side.SELL and self.portfolio.position(order.pair) is None:
                continue  # already closed (e.g. by a stop) since the decision
            if order.side is Side.BUY and not self.risk.entries_allowed:
                self._record_entry_rejection(ts, order.pair, "entries blocked since decision")
                continue
            if (fill := self._execute(order, price, ts)) is not None:
                fills.append(fill)
        return fills

    def check_stops(self, ts: int, pair: str, candle_open: float, candle_low: float) -> RiskEvent | None:
        """Sell `pair` if its stop was touched. Returns the stop-loss event, if any."""
        hit = self.risk.check_stop(pair, candle_open, candle_low, ts, self.strategy_name)
        if hit is None:
            return None
        order, ref, event = hit
        self.recorder.risk_event(event)
        self.pending.pop(pair, None)  # a queued exit is now moot
        self._execute(order, ref, ts)
        return event

    # -- decisions --------------------------------------------------------

    def _record_entry_rejection(self, ts: int, pair: str, why: str) -> None:
        self.recorder.risk_event(RiskEvent(ts, RiskEventKind.ENTRY_REJECTED, why, pair))

    def _mark(self, ts: int) -> float:
        snap = self.portfolio.snapshot(ts, self.last_prices)
        self.recorder.equity(snap)
        return snap.equity

    def apply_risk(self, ts: int) -> list[RiskEvent]:
        """Mark equity at `last_prices`, update risk limits, run the kill switch.

        Called at every candle close; the live bot also calls it on every poll.
        """
        equity = self.portfolio.equity(self.last_prices)
        events = self.risk.on_equity(ts, equity)
        for ev in events:
            self.recorder.risk_event(ev)
        if any(ev.kind is RiskEventKind.KILL_SWITCH for ev in events):
            self.pending = {p: o for p, o in self.pending.items() if o.side is Side.SELL}
            for order in self.risk.liquidation_orders(self.portfolio, ts, self.strategy_name):
                self.pending.pop(order.pair, None)
                self._execute(order, self.last_prices[order.pair], ts)
        return events

    def close_candle(self, ts_close: int, windows: Mapping[str, pd.DataFrame]) -> list[RiskEvent]:
        """Process the candle(s) that just closed at `ts_close`.

        `windows[pair]` holds the recent closed candles for that pair, the last
        row being the one that just closed. Pairs without a new candle are
        simply absent.
        """
        for pair, df in windows.items():
            self.last_prices[pair] = float(df["close"].iloc[-1])

        events = self.apply_risk(ts_close)
        equity = self.portfolio.equity(self.last_prices)

        for pair in sorted(windows):
            sig = self.strategy.on_candle(pair, windows[pair])
            if sig.action is Action.HOLD:
                continue
            self.recorder.signal(signal_record(ts_close, pair, self.strategy_name, sig))
            if sig.action is Action.SELL:
                order = self.risk.review_exit(pair, ts_close, self.portfolio, self.strategy_name, sig.reason)
                if order is not None:
                    self.pending[pair] = order
                else:
                    self.pending.pop(pair, None)
                continue
            pending_entries = sum(
                1 for p, o in self.pending.items() if o.side is Side.BUY and p != pair
            )
            decision = self.risk.review_entry(
                pair, ts_close, equity, self.portfolio, self.strategy_name, sig.reason, pending_entries
            )
            if isinstance(decision, RiskEvent):
                self.recorder.risk_event(decision)
            else:
                self.pending[pair] = decision

        self._mark(ts_close)
        return events
