"""Simulated market-order execution with Kraken's order constraints.

The engine decides the reference price (next candle open for signals, the
stop level for stop-losses); the broker adds slippage and fees, enforces
Kraken's minimum order size/cost and volume precision, and books the fill.
"""

from __future__ import annotations

import dataclasses
import logging
from collections.abc import Mapping
from decimal import ROUND_DOWN, Decimal

from investbot.data.markets import PairInfo
from investbot.portfolio.fees import FeeModel
from investbot.portfolio.models import Fill, OrderRequest, Rejection, Side
from investbot.portfolio.portfolio import Portfolio

log = logging.getLogger(__name__)


def round_down(value: float, decimals: int) -> float:
    q = Decimal(1).scaleb(-decimals)
    return float(Decimal(repr(value)).quantize(q, rounding=ROUND_DOWN))


class SimBroker:
    def __init__(self, fees: FeeModel, pairs: Mapping[str, PairInfo], next_order_id: int = 1):
        self.fees = fees
        self.pairs = dict(pairs)
        self._next_id = next_order_id

    def _new_id(self) -> int:
        oid = self._next_id
        self._next_id += 1
        return oid

    def execute(self, order: OrderRequest, ref_price: float, ts: int, portfolio: Portfolio) -> Fill | Rejection:
        if ref_price <= 0:
            return Rejection(order, f"invalid reference price {ref_price}")
        info = self.pairs.get(order.pair)
        if info is None:
            return Rejection(order, f"no Kraken metadata for {order.pair}")
        if order.side is Side.BUY:
            return self._buy(order, info, ref_price, ts, portfolio)
        return self._sell(order, info, ref_price, ts, portfolio)

    def _check_minimums(self, order: OrderRequest, info: PairInfo, qty: float, notional: float) -> Rejection | None:
        if qty < info.ordermin:
            return Rejection(order, f"quantity {qty} below Kraken ordermin {info.ordermin}")
        if info.costmin is not None and notional < info.costmin:
            return Rejection(order, f"cost {notional:.2f} below Kraken costmin {info.costmin}")
        return None

    def _buy(self, order: OrderRequest, info: PairInfo, ref_price: float, ts: int, pf: Portfolio) -> Fill | Rejection:
        price = self.fees.fill_price(Side.BUY, ref_price)
        affordable = pf.cash / (1 + self.fees.taker_rate)
        notional_target = order.quote_amount or 0.0
        if notional_target > affordable:
            log.info("BUY %s capped from %.2f to %.2f by available cash", order.pair, notional_target, affordable)
            notional_target = affordable
        qty = round_down(notional_target / price, info.lot_decimals)
        notional = qty * price
        if (rej := self._check_minimums(order, info, qty, notional)) is not None:
            return rej
        fill = Fill(self._new_id(), order.pair, Side.BUY, qty, ref_price, price, notional,
                    self.fees.fee(notional), ts, order.strategy, order.reason)
        pf.apply_fill(fill)
        return fill

    def _sell(self, order: OrderRequest, info: PairInfo, ref_price: float, ts: int, pf: Portfolio) -> Fill | Rejection:
        pos = pf.position(order.pair)
        if pos is None:
            return Rejection(order, "no open position to sell (long-only)")
        qty = pos.quantity if order.quantity is None else min(order.quantity, pos.quantity)
        qty = round_down(qty, info.lot_decimals)
        if pos.quantity - qty < info.ordermin:
            qty = pos.quantity  # don't leave unsellable dust behind
        price = self.fees.fill_price(Side.SELL, ref_price)
        notional = qty * price
        if (rej := self._check_minimums(order, info, qty, notional)) is not None:
            return rej
        fill = Fill(self._new_id(), order.pair, Side.SELL, qty, ref_price, price, notional,
                    self.fees.fee(notional), ts, order.strategy, order.reason)
        trade = pf.apply_fill(fill)
        return dataclasses.replace(fill, realized_pnl=trade.pnl if trade else None)
