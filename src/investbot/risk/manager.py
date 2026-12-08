"""Risk manager: the only path from a strategy signal to an order.

Rules (all from `risk:` in the YAML):
- Entries are sized at `max_position_pct` of current equity, one position per
  pair, at most `max_open_positions` at once.
- Each position gets a stop at `stop_loss_pct` below its executed entry price.
  A stop triggers when a candle's low touches it; it fills at the stop level,
  or at the open if the candle gapped below it.
- Daily loss limit: if equity falls `daily_loss_limit_pct` below the equity at
  the start of the UTC day, no new entries until the next UTC day.
- Max drawdown (kill switch): if equity falls `max_drawdown_pct` below its peak,
  the bot halts (optionally closing every position) until manual reactivation.
Exits are never blocked: a halted bot can still sell.
"""

from __future__ import annotations

from datetime import datetime, timezone

from investbot.config import RiskConfig
from investbot.portfolio.models import Fill, OrderRequest, Side
from investbot.portfolio.portfolio import Portfolio
from investbot.risk.state import RiskEvent, RiskEventKind, RiskState


def utc_day(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")


class RiskManager:
    def __init__(self, cfg: RiskConfig, state: RiskState | None = None):
        self.cfg = cfg
        self.state = state or RiskState()

    # -- status -----------------------------------------------------------

    @property
    def halted(self) -> bool:
        return self.state.halted

    @property
    def entries_allowed(self) -> bool:
        return not (self.state.halted or self.state.daily_blocked)

    def drawdown_pct(self, equity: float) -> float:
        peak = self.state.peak_equity
        return 0.0 if not peak else max(0.0, (1 - equity / peak) * 100)

    # -- equity updates ---------------------------------------------------

    def on_equity(self, ts: int, equity: float) -> list[RiskEvent]:
        """Feed mark-to-market equity after each candle close and after fills.

        Returns the events raised (daily limit hit/reset, kill switch).
        """
        s = self.state
        events: list[RiskEvent] = []

        day = utc_day(ts)
        # Only move forward: the live bot may replay an older candle after a
        # newer poll, and that must not reopen a past day.
        if s.day is None or day > s.day:
            s.day = day
            s.day_start_equity = equity
            if s.daily_blocked:
                s.daily_blocked = False
                events.append(RiskEvent(ts, RiskEventKind.DAILY_LIMIT_RESET, f"new UTC day {day}"))

        if s.peak_equity is None or equity > s.peak_equity:
            s.peak_equity = equity

        if not s.halted:
            dd = self.drawdown_pct(equity)
            if dd >= self.cfg.max_drawdown_pct:
                s.halted = True
                s.halted_ts = ts
                s.halted_reason = (
                    f"drawdown {dd:.2f}% >= {self.cfg.max_drawdown_pct}% "
                    f"(equity {equity:.2f}, peak {s.peak_equity:.2f})"
                )
                events.append(RiskEvent(ts, RiskEventKind.KILL_SWITCH, s.halted_reason))

        if not s.daily_blocked and s.day_start_equity:
            day_loss = (1 - equity / s.day_start_equity) * 100
            if day_loss >= self.cfg.daily_loss_limit_pct:
                s.daily_blocked = True
                events.append(RiskEvent(
                    ts, RiskEventKind.DAILY_LIMIT_HIT,
                    f"daily loss {day_loss:.2f}% >= {self.cfg.daily_loss_limit_pct}% "
                    f"(equity {equity:.2f}, day start {s.day_start_equity:.2f})",
                ))
        return events

    # -- entries and exits ------------------------------------------------

    def review_entry(
        self, pair: str, ts: int, equity: float, portfolio: Portfolio, strategy: str, reason: str,
        pending_entries: int = 0,
    ) -> OrderRequest | RiskEvent:
        """Turn a BUY signal into a sized order, or explain why not.

        `pending_entries`: entries already approved but not yet executed, which
        count towards `max_open_positions`.
        """

        def reject(why: str) -> RiskEvent:
            return RiskEvent(ts, RiskEventKind.ENTRY_REJECTED, why, pair)

        if self.state.halted:
            return reject(f"bot halted: {self.state.halted_reason}")
        if self.state.daily_blocked:
            return reject("daily loss limit reached")
        if portfolio.position(pair) is not None:
            return reject("position already open for this pair")
        if len(portfolio.positions) + pending_entries >= self.cfg.max_open_positions:
            return reject(f"max_open_positions ({self.cfg.max_open_positions}) reached")
        if equity <= 0:
            return reject("no equity")
        amount = equity * self.cfg.max_position_pct / 100
        return OrderRequest(pair, Side.BUY, strategy, reason, ts, quote_amount=amount)

    def review_exit(self, pair: str, ts: int, portfolio: Portfolio, strategy: str, reason: str) -> OrderRequest | None:
        """Turn a SELL signal into an order closing the position (None if flat)."""
        if portfolio.position(pair) is None:
            return None
        return OrderRequest(pair, Side.SELL, strategy, reason, ts)

    def on_fill(self, fill: Fill, portfolio: Portfolio) -> None:
        """Keep stop levels in sync with positions."""
        if fill.side is Side.BUY:
            if self.cfg.stop_loss_pct is not None:
                self.state.stops[fill.pair] = fill.price * (1 - self.cfg.stop_loss_pct / 100)
        elif portfolio.position(fill.pair) is None:
            self.state.stops.pop(fill.pair, None)

    def check_stop(
        self, pair: str, candle_open: float, candle_low: float, ts: int, strategy: str
    ) -> tuple[OrderRequest, float, RiskEvent] | None:
        """If the candle touched the stop, return (order, ref_price, event)."""
        stop = self.state.stops.get(pair)
        if stop is None or candle_low > stop:
            return None
        ref = min(candle_open, stop)  # gapped below the stop: fill at the open
        gap = " (gap: filled at open)" if candle_open < stop else ""
        detail = f"stop {stop:.2f} touched (low {candle_low:.2f}){gap}"
        order = OrderRequest(pair, Side.SELL, strategy, "stop_loss", ts)
        return order, ref, RiskEvent(ts, RiskEventKind.STOP_LOSS, detail, pair)

    def liquidation_orders(self, portfolio: Portfolio, ts: int, strategy: str) -> list[OrderRequest]:
        """Orders the kill switch sends when `kill_switch_action` is close_positions."""
        if self.cfg.kill_switch_action != "close_positions":
            return []
        return [OrderRequest(p, Side.SELL, strategy, "kill_switch", ts) for p in sorted(portfolio.positions)]

    # -- manual control ---------------------------------------------------

    def reactivate(self, ts: int) -> RiskEvent:
        """Clear the kill switch. The drawdown peak restarts from the next equity update."""
        was = self.state.halted_reason or "not halted"
        s = self.state
        s.halted = False
        s.halted_reason = None
        s.halted_ts = None
        s.peak_equity = None
        return RiskEvent(ts, RiskEventKind.REACTIVATED, f"manual reactivation (was: {was})")
