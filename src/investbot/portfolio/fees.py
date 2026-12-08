"""Fees and slippage. Kraken spot charges fees in the quote currency (EUR)."""

from __future__ import annotations

from dataclasses import dataclass

from investbot.config import FeesConfig
from investbot.portfolio.models import Side


@dataclass(frozen=True)
class FeeModel:
    taker_pct: float = 0.40
    maker_pct: float = 0.25
    slippage_bps: float = 5.0

    @classmethod
    def from_config(cls, cfg: FeesConfig) -> "FeeModel":
        return cls(cfg.taker_pct, cfg.maker_pct, cfg.slippage_bps)

    @property
    def taker_rate(self) -> float:
        return self.taker_pct / 100

    def fill_price(self, side: Side, ref_price: float) -> float:
        """Market orders pay the spread: buys fill higher, sells lower."""
        slip = self.slippage_bps / 10_000
        return ref_price * (1 + slip) if side is Side.BUY else ref_price * (1 - slip)

    def fee(self, notional: float) -> float:
        # Phase 1 only simulates market orders, which are always taker.
        return notional * self.taker_rate
