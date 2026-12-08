"""Simulated spot portfolio, long-only, single quote currency.

The portfolio only books fills. Deciding whether an order is acceptable
(cash, minimum sizes, risk) happens before, in the broker and risk manager.
"""

from __future__ import annotations

from collections.abc import Mapping

from investbot.portfolio.models import ClosedTrade, EquitySnapshot, Fill, Position, Side

# Quantities below this are float noise left after closing a position.
_DUST = 1e-12


class PortfolioError(RuntimeError):
    pass


class Portfolio:
    def __init__(self, initial_cash: float, quote_currency: str = "EUR"):
        if initial_cash <= 0:
            raise ValueError("initial_cash must be positive")
        self.initial_cash = float(initial_cash)
        self.quote_currency = quote_currency
        self.cash = float(initial_cash)
        self.positions: dict[str, Position] = {}
        self.closed_trades: list[ClosedTrade] = []
        self.fees_paid = 0.0
        self.realized_pnl = 0.0

    # -- booking ----------------------------------------------------------

    def apply_fill(self, fill: Fill) -> ClosedTrade | None:
        if fill.side is Side.BUY:
            self._apply_buy(fill)
            return None
        return self._apply_sell(fill)

    def _apply_buy(self, fill: Fill) -> None:
        cost = fill.notional + fill.fee
        if cost > self.cash + 1e-9:
            raise PortfolioError(f"BUY {fill.pair} costs {cost:.2f} but cash is {self.cash:.2f}")
        self.cash -= cost
        self.fees_paid += fill.fee
        pos = self.positions.get(fill.pair)
        if pos is None:
            self.positions[fill.pair] = Position(
                fill.pair, fill.quantity, cost, fill.fee, fill.ts, fill.strategy
            )
        else:
            pos.quantity += fill.quantity
            pos.cost_basis += cost
            pos.entry_fees += fill.fee

    def _apply_sell(self, fill: Fill) -> ClosedTrade:
        pos = self.positions.get(fill.pair)
        if pos is None:
            raise PortfolioError(f"SELL {fill.pair} without an open position (long-only)")
        if fill.quantity > pos.quantity * (1 + 1e-9):
            raise PortfolioError(f"SELL {fill.quantity} {fill.pair} exceeds position {pos.quantity}")

        share = min(fill.quantity / pos.quantity, 1.0)
        basis = pos.cost_basis * share
        entry_fees = pos.entry_fees * share
        proceeds = fill.notional - fill.fee
        pnl = proceeds - basis

        self.cash += proceeds
        self.fees_paid += fill.fee
        self.realized_pnl += pnl

        trade = ClosedTrade(
            pair=fill.pair,
            strategy=pos.strategy,
            entry_ts=pos.opened_ts,
            exit_ts=fill.ts,
            quantity=fill.quantity,
            entry_price=pos.avg_entry_price,
            exit_price=fill.price,
            fees=entry_fees + fill.fee,
            pnl=pnl,
            pnl_pct=pnl / basis * 100,
            exit_reason=fill.reason,
        )
        self.closed_trades.append(trade)

        pos.quantity -= fill.quantity
        pos.cost_basis -= basis
        pos.entry_fees -= entry_fees
        if pos.quantity <= _DUST:
            del self.positions[fill.pair]
        return trade

    # -- valuation --------------------------------------------------------

    def position(self, pair: str) -> Position | None:
        return self.positions.get(pair)

    def positions_value(self, prices: Mapping[str, float]) -> float:
        missing = [p for p in self.positions if p not in prices]
        if missing:
            raise PortfolioError(f"no price to value positions in {missing}")
        return sum(pos.market_value(prices[p]) for p, pos in self.positions.items())

    def equity(self, prices: Mapping[str, float]) -> float:
        """Mark-to-market equity (no exit fees deducted)."""
        return self.cash + self.positions_value(prices)

    def unrealized_pnl(self, prices: Mapping[str, float]) -> float:
        return sum(pos.market_value(prices[p]) - pos.cost_basis for p, pos in self.positions.items())

    def snapshot(self, ts: int, prices: Mapping[str, float]) -> EquitySnapshot:
        return EquitySnapshot(ts, self.cash, self.positions_value(prices))
