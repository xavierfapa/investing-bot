import pandas as pd
import pytest

from investbot.strategy import Action, Signal, Strategy, StrategyParams, available, build, register
from investbot.strategy.registry import StrategyConfigError


def candles(closes):
    idx = pd.date_range("2024-01-01", periods=len(closes), freq="4h", tz="UTC")
    return pd.DataFrame({"open": closes, "high": closes, "low": closes, "close": closes, "volume": 1.0}, index=idx)


def test_ma_cross_is_discovered_from_its_module():
    assert "ma_cross" in available()


def test_build_validates_params():
    with pytest.raises(StrategyConfigError):
        build("ma_cross", {"fast": 3, "slow": 2})
    with pytest.raises(StrategyConfigError):
        build("ma_cross", {"unknown": 1})


def test_ma_cross_signals_on_cross_only():
    s = build("ma_cross", {"fast": 2, "slow": 4})
    down = [10, 9, 8, 7, 6, 5]
    assert s.on_candle("BTC/EUR", candles(down[:3])).reason == "warmup"
    assert s.on_candle("BTC/EUR", candles(down)).action == Action.HOLD
    up = down + [9]
    assert s.on_candle("BTC/EUR", candles(up)).action == Action.BUY
    assert s.on_candle("BTC/EUR", candles(up + [13])).action == Action.HOLD
    assert s.on_candle("BTC/EUR", candles(up + [13, 4, 2])).action == Action.SELL


def test_ema_variant():
    s = build("ma_cross", {"fast": 2, "slow": 4, "ma_type": "ema"})
    series = [10, 9, 8, 7, 6, 5, 9]
    assert s.on_candle("X/EUR", candles(series)).action == Action.BUY
    assert s.on_candle("X/EUR", candles(series + [12])).action == Action.HOLD


def test_new_strategy_plugs_in_without_touching_anything_else():
    class P(StrategyParams):
        threshold: float = 1.0

    @register
    class AlwaysBuy(Strategy):
        name = "test_always_buy"
        Params = P
        warmup = 1

        def on_candle(self, pair, candles):
            return Signal(Action.BUY, "test")

    s = build("test_always_buy", {"threshold": 2})
    assert s.params.threshold == 2 and s.on_candle("X/EUR", candles([1])).action == Action.BUY


def test_duplicate_name_rejected():
    class P(StrategyParams):
        pass

    with pytest.raises(ValueError, match="already registered"):
        @register
        class Other(Strategy):
            name = "ma_cross"
            Params = P
            warmup = 1

            def on_candle(self, pair, candles):
                return Signal.hold()
