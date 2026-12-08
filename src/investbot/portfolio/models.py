"""Value objects shared by the broker, the portfolio and (later) the ledger.

Every order, fill and closed trade carries the name of the strategy that
generated it and a human-readable reason (signal text, "stop_loss", ...).
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class Side(str, Enum):
    BUY = "BUY"
    SELL = "SELL"


@dataclass(frozen=True)
class OrderRequest:
    """What the engine asks the broker to do.

    BUY:  give `quote_amount` (notional in quote currency, fees excluded).
    SELL: give `quantity` in base currency, or neither to close the position.
    """

    pair: str
    side: Side
    strategy: str
    reason: str
    ts: int  # decision time, unix seconds UTC
    quote_amount: float | None = None
    quantity: float | None = None

    def __post_init__(self) -> None:
        if self.side is Side.BUY:
            if self.quote_amount is None or self.quantity is not None:
                raise ValueError("BUY orders take quote_amount only")
            if self.quote_amount <= 0:
                raise ValueError("quote_amount must be positive")
        else:
            if self.quote_amount is not None:
                raise ValueError("SELL orders take quantity (or nothing to close the position)")
            if self.quantity is not None and self.quantity <= 0:
                raise ValueError("quantity must be positive")


@dataclass(frozen=True)
class Fill:
    order_id: int
    pair: str
    side: Side
    quantity: float        # base currency
    ref_price: float       # price before slippage (e.g. next candle open, stop level)
    price: float           # executed price, slippage included
    notional: float        # quantity * price, quote currency
    fee: float             # quote currency
    ts: int
    strategy: str
    reason: str
    realized_pnl: float | None = None  # SELL only: net of entry and exit fees


@dataclass(frozen=True)
class Rejection:
    order: OrderRequest
    reason: str


@dataclass
class Position:
    pair: str
    quantity: float
    cost_basis: float      # quote spent, entry fees included
    entry_fees: float
    opened_ts: int
    strategy: str

    @property
    def avg_entry_price(self) -> float:
        """Break-even price per unit (entry fees included)."""
        return self.cost_basis / self.quantity

    def market_value(self, price: float) -> float:
        return self.quantity * price


@dataclass(frozen=True)
class ClosedTrade:
    """A (possibly partial) round trip, produced by every SELL fill."""

    pair: str
    strategy: str
    entry_ts: int
    exit_ts: int
    quantity: float
    entry_price: float     # break-even entry price (fees included)
    exit_price: float
    fees: float            # entry share + exit fee
    pnl: float             # net, quote currency
    pnl_pct: float         # pnl / cost basis * 100
    exit_reason: str


@dataclass(frozen=True)
class EquitySnapshot:
    ts: int
    cash: float
    positions_value: float

    @property
    def equity(self) -> float:
        return self.cash + self.positions_value
