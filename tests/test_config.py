from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from investbot.config import AppConfig, load_config
from investbot.strategy.registry import StrategyConfigError

EXAMPLE = Path(__file__).parent.parent / "config" / "config.example.yaml"


def raw() -> dict:
    return yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))


def test_example_config_loads():
    cfg = load_config(EXAMPLE)
    assert cfg.market.pairs == ["BTC/EUR", "ETH/EUR"]
    assert cfg.market.timeframe_minutes == 240
    assert cfg.strategy.name == "ma_cross"
    assert cfg.risk.max_position_pct == 10
    assert cfg.portfolio.initial_capital == 1000


def test_unknown_key_is_rejected():
    data = raw()
    data["risk"]["max_positon_pct"] = 5  # typo
    with pytest.raises(ValidationError):
        AppConfig.model_validate(data)


def test_unknown_strategy_is_rejected():
    data = raw()
    data["strategy"] = {"name": "does_not_exist", "params": {}}
    with pytest.raises((ValidationError, StrategyConfigError)):
        AppConfig.model_validate(data)


def test_invalid_strategy_params_are_rejected():
    data = raw()
    data["strategy"]["params"] = {"fast": 50, "slow": 20}
    with pytest.raises((ValidationError, StrategyConfigError)):
        AppConfig.model_validate(data)


@pytest.mark.parametrize(
    "section,key,value",
    [
        ("market", "timeframe", "3h"),
        ("risk", "max_position_pct", 0),
        ("risk", "max_drawdown_pct", 150),
        ("portfolio", "initial_capital", -1),
    ],
)
def test_invalid_values(section, key, value):
    data = raw()
    data[section][key] = value
    with pytest.raises(ValidationError):
        AppConfig.model_validate(data)


def test_pair_quote_must_match_portfolio_currency():
    data = raw()
    data["market"]["pairs"] = ["BTC/USD"]
    with pytest.raises(ValidationError):
        AppConfig.model_validate(data)


def test_only_paper_mode_exists():
    data = raw()
    data["mode"] = "live"
    with pytest.raises(ValidationError):
        AppConfig.model_validate(data)
