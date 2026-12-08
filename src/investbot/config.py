"""Configuration: one YAML file, validated with pydantic.

Percentages are written as percents (10 = 10 %). Secrets (Telegram token,
dashboard password) never go in the YAML: they come from environment variables.
"""

from __future__ import annotations

import os
from datetime import date
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from investbot.strategy import registry

DEFAULT_CONFIG_PATH = Path("config/config.yaml")
CONFIG_ENV_VAR = "INVESTBOT_CONFIG"

# Kraken OHLC intervals, in minutes.
TIMEFRAMES: dict[str, int] = {
    "1m": 1, "5m": 5, "15m": 15, "30m": 30,
    "1h": 60, "4h": 240, "1d": 1440, "1w": 10080, "15d": 21600,
}


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ExchangeConfig(_Strict):
    base_url: str = "https://api.kraken.com"
    timeout_s: float = Field(10.0, gt=0)
    max_retries: int = Field(5, ge=0)
    # Minimum seconds between public API calls (Kraken throttles per IP).
    min_request_interval_s: float = Field(1.0, ge=0)


class MarketConfig(_Strict):
    pairs: list[str] = Field(min_length=1)
    timeframe: str = "4h"

    @field_validator("pairs")
    @classmethod
    def _normalize_pairs(cls, v: list[str]) -> list[str]:
        out = []
        for p in v:
            p = p.strip().upper()
            if p.count("/") != 1 or not all(p.split("/")):
                raise ValueError(f"pair {p!r} must look like BASE/QUOTE, e.g. BTC/EUR")
            out.append(p)
        if len(set(out)) != len(out):
            raise ValueError("duplicate pairs")
        return out

    @field_validator("timeframe")
    @classmethod
    def _check_timeframe(cls, v: str) -> str:
        if v not in TIMEFRAMES:
            raise ValueError(f"timeframe must be one of {', '.join(TIMEFRAMES)}")
        return v

    @property
    def timeframe_minutes(self) -> int:
        return TIMEFRAMES[self.timeframe]


class StrategyConfig(_Strict):
    name: str
    params: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_with_registry(self) -> "StrategyConfig":
        registry.validate_params(self.name, self.params)
        return self


class PortfolioConfig(_Strict):
    initial_capital: float = Field(gt=0)
    quote_currency: str = "EUR"

    @field_validator("quote_currency")
    @classmethod
    def _upper(cls, v: str) -> str:
        return v.strip().upper()


class FeesConfig(_Strict):
    taker_pct: float = Field(0.40, ge=0, lt=10)
    maker_pct: float = Field(0.25, ge=0, lt=10)
    slippage_bps: float = Field(5.0, ge=0, lt=1000)
    order_type: Literal["market"] = "market"  # phase 1 simulates market (taker) orders


class RiskConfig(_Strict):
    max_position_pct: float = Field(gt=0, le=100, description="Max % of equity per trade")
    stop_loss_pct: float | None = Field(None, gt=0, lt=100)
    daily_loss_limit_pct: float = Field(gt=0, le=100)
    max_drawdown_pct: float = Field(gt=0, le=100)
    max_open_positions: int = Field(2, ge=1)
    # What the kill switch does with open positions when max drawdown is hit.
    kill_switch_action: Literal["close_positions", "hold_positions"] = "close_positions"


class LiveConfig(_Strict):
    # How often the paper bot wakes up: checks stops against the current
    # price and looks for newly closed candles.
    poll_interval_s: float = Field(60, ge=5)
    # Wait this long after a candle's close before fetching it from Kraken.
    candle_close_delay_s: float = Field(15, ge=0)
    # Send an "error" notification after this many consecutive failed cycles.
    error_alert_after: int = Field(5, ge=1)


class BacktestConfig(_Strict):
    start: date
    end: date | None = None

    @model_validator(mode="after")
    def _order(self) -> "BacktestConfig":
        if self.end is not None and self.end <= self.start:
            raise ValueError("backtest.end must be after backtest.start")
        return self


class StorageConfig(_Strict):
    data_dir: Path = Path("data")

    @property
    def market_db(self) -> Path:
        return self.data_dir / "market.sqlite"

    @property
    def ledger_db(self) -> Path:
        return self.data_dir / "ledger.sqlite"

    @property
    def risk_state(self) -> Path:
        return self.data_dir / "risk_state.json"

    @property
    def log_dir(self) -> Path:
        return self.data_dir / "logs"


class TelegramConfig(_Strict):
    enabled: bool = False
    # Which events are sent. Trades are deliberately not notified (see dashboard).
    notify_on: list[Literal["risk_limit", "bot_stopped", "error"]] = Field(
        default_factory=lambda: ["risk_limit", "bot_stopped", "error"]
    )

    @property
    def token(self) -> str | None:
        return os.environ.get("TELEGRAM_BOT_TOKEN")

    @property
    def chat_id(self) -> str | None:
        return os.environ.get("TELEGRAM_CHAT_ID")


class NotificationsConfig(_Strict):
    telegram: TelegramConfig = TelegramConfig()


class AppConfig(_Strict):
    mode: Literal["paper"] = "paper"  # phase 1: paper only, no other mode exists
    exchange: ExchangeConfig = ExchangeConfig()
    market: MarketConfig
    strategy: StrategyConfig
    portfolio: PortfolioConfig
    fees: FeesConfig = FeesConfig()
    risk: RiskConfig
    backtest: BacktestConfig
    live: LiveConfig = LiveConfig()
    storage: StorageConfig = StorageConfig()
    notifications: NotificationsConfig = NotificationsConfig()

    @model_validator(mode="after")
    def _quote_matches_pairs(self) -> "AppConfig":
        quote = self.portfolio.quote_currency
        wrong = [p for p in self.market.pairs if p.split("/")[1] != quote]
        if wrong:
            raise ValueError(
                f"pairs {wrong} are not quoted in portfolio.quote_currency={quote}"
            )
        return self


def resolve_config_path(path: str | Path | None = None) -> Path:
    if path:
        return Path(path)
    env = os.environ.get(CONFIG_ENV_VAR)
    return Path(env) if env else DEFAULT_CONFIG_PATH


def load_config(path: str | Path | None = None) -> AppConfig:
    p = resolve_config_path(path)
    if not p.exists():
        raise FileNotFoundError(
            f"Config file {p} not found. Copy config/config.example.yaml to {p} and edit it."
        )
    with p.open(encoding="utf-8") as fh:
        raw = yaml.safe_load(fh) or {}
    return AppConfig.model_validate(raw)
