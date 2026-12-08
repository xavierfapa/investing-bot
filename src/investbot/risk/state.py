"""Risk state and events.

The state survives restarts (see `RiskStateFile`): a bot stopped by the kill
switch stays stopped until someone runs `investbot reactivate`.
"""

from __future__ import annotations

import dataclasses
import json
import os
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any


class RiskEventKind(str, Enum):
    ENTRY_REJECTED = "entry_rejected"          # an entry signal was not allowed
    STOP_LOSS = "stop_loss"                    # a stop-loss was triggered
    DAILY_LIMIT_HIT = "daily_limit_hit"        # no new entries until next UTC day
    DAILY_LIMIT_RESET = "daily_limit_reset"
    KILL_SWITCH = "kill_switch"                # max drawdown hit: bot halted
    REACTIVATED = "reactivated"                # manual restart after kill switch

    @property
    def notify_category(self) -> str | None:
        """Telegram category (see notifications.telegram.notify_on), or None.

        Stop-losses and rejected entries are trades, shown on the dashboard only.
        """
        return {
            RiskEventKind.DAILY_LIMIT_HIT: "risk_limit",
            RiskEventKind.KILL_SWITCH: "bot_stopped",
        }.get(self)


@dataclass(frozen=True)
class RiskEvent:
    ts: int
    kind: RiskEventKind
    detail: str
    pair: str | None = None


@dataclass
class RiskState:
    peak_equity: float | None = None
    day: str | None = None                 # current UTC day, YYYY-MM-DD
    day_start_equity: float | None = None
    daily_blocked: bool = False
    halted: bool = False
    halted_reason: str | None = None
    halted_ts: int | None = None
    stops: dict[str, float] = field(default_factory=dict)  # pair -> stop price

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "RiskState":
        known = {f.name for f in dataclasses.fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in known})


class RiskStateFile:
    """JSON file written atomically, so a crash never leaves it half-written."""

    def __init__(self, path: str | Path):
        self.path = Path(path)

    def load(self) -> RiskState:
        if not self.path.exists():
            return RiskState()
        return RiskState.from_dict(json.loads(self.path.read_text(encoding="utf-8")))

    def save(self, state: RiskState) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(state.to_dict(), indent=2), encoding="utf-8")
        os.replace(tmp, self.path)
