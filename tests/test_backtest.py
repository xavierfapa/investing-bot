from datetime import date
from pathlib import Path
from typing import ClassVar

import pandas as pd
import pytest
import yaml

from investbot.config import AppConfig
from investbot.data.markets import PairInfo
from investbot.engine.backtest import run_backtest
from investbot.portfolio import FeeModel, Side
from investbot.reporting import metrics
from investbot.reporting.report import build_summary, write_report
from investbot.risk import RiskEventKind
from investbot.strategy import Action, Signal, Strategy, StrategyParams, register

EXAMPLE = Path(__file__).parent.parent / "config" / "config.example.yaml"
ETH = PairInfo("ETH/EUR", "ETHEUR", "XETHZEUR", "ETH/EUR", 0.002, 0.45, 2, 8)
BTC = PairInfo("BTC/EUR", "XBTEUR", "XXBTZEUR", "XBT/EUR", 0.00006, 0.45, 1, 8)
PAIRS = {"ETH/EUR": ETH, "BTC/EUR": BTC}
START = pd.Timestamp("2024-01-01", tz="UTC")
STEP = pd.Timedelta(hours=4)


class ScriptedParams(StrategyParams):
    pass


@register
class Scripted(Strategy):
    """Test strategy: acts on given candle indexes (position in the full series)."""

    name = "test_scripted"
    Params = ScriptedParams
    script: ClassVar[dict[tuple[str, pd.Timestamp], Action]] = {}
    seen_lengths: ClassVar[list[int]] = []

    @property
    def warmup(self) -> int:
        return 1

    def on_candle(self, pair, candles):
        Scripted.seen_lengths.append(len(candles))
        act = Scripted.script.get((pair, candles.index[-1]))
        return Signal(act, f"scripted {act.value}") if act else Signal.hold()


def make_cfg(**risk) -> AppConfig:
    data = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    data["strategy"] = {"name": "test_scripted", "params": {}}
    data["backtest"] = {"start": "2024-01-01", "end": None}
    data["risk"].update(risk)
    return AppConfig.model_validate(data)


def frame(bars) -> pd.DataFrame:
    """bars: list of (open, high, low, close) or a single close price."""
    rows = [(b, b, b, b) if not isinstance(b, tuple) else b for b in bars]
    idx = pd.date_range(START, periods=len(rows), freq="4h", tz="UTC")
    df = pd.DataFrame(rows, columns=["open", "high", "low", "close"], index=idx)
    df["volume"] = 1.0
    df["trades"] = 1
    return df


def at(i: int) -> pd.Timestamp:
    return START + i * STEP


@pytest.fixture(autouse=True)
def reset_script():
    Scripted.script = {}
    Scripted.seen_lengths = []


def run(cfg, candles, **kw):
    return run_backtest(cfg, candles, {p: PAIRS[p] for p in candles}, **kw)


# -- engine behaviour -------------------------------------------------------

def test_signal_executes_at_next_candle_open_no_lookahead():
    eth = frame([(100, 100, 100, 100), (100, 101, 99, 100), (110, 111, 109, 110), (120, 121, 119, 120), (120, 121, 119, 120)])
    Scripted.script = {("ETH/EUR", at(1)): Action.BUY, ("ETH/EUR", at(2)): Action.SELL}
    res = run(make_cfg(), {"ETH/EUR": eth})
    buy, sell = res.recorder.fills
    assert buy.side is Side.BUY and buy.ts == int(at(2).timestamp()) and buy.ref_price == 110
    assert buy.price == pytest.approx(110 * 1.0005)
    assert sell.ts == int(at(3).timestamp()) and sell.ref_price == 120
    assert buy.strategy == sell.strategy == "test_scripted"
    (trade,) = res.recorder.trades
    assert trade.exit_reason == "scripted SELL" and trade.pnl > 0


def test_stop_loss_fills_at_stop_level():
    eth = frame([100, 100, (100, 100, 100, 100), (99, 99, 80, 85), 85])
    Scripted.script = {("ETH/EUR", at(1)): Action.BUY}
    res = run(make_cfg(), {"ETH/EUR": eth})
    buy, stop = res.recorder.fills
    assert stop.reason == "stop_loss" and stop.ref_price == pytest.approx(buy.price * 0.92)
    assert stop.ts == int(at(3).timestamp())
    assert [e.kind for e in res.recorder.risk_events][:1] == [RiskEventKind.STOP_LOSS]
    assert not res.portfolio.positions


def test_stop_loss_gap_fills_at_open():
    eth = frame([100, 100, 100, (70, 72, 65, 70), 70])
    Scripted.script = {("ETH/EUR", at(1)): Action.BUY}
    res = run(make_cfg(), {"ETH/EUR": eth})
    assert res.recorder.fills[-1].ref_price == 70


def test_kill_switch_liquidates_and_blocks_new_entries():
    # 100% sizing so a 25% crash is a 25% portfolio drawdown; no stop.
    eth = frame([100, 100, 100, (100, 100, 75, 75), 75, 80, 80, 80])
    Scripted.script = {("ETH/EUR", at(1)): Action.BUY, ("ETH/EUR", at(5)): Action.BUY}
    res = run(make_cfg(max_position_pct=100, stop_loss_pct=None, daily_loss_limit_pct=50), {"ETH/EUR": eth})
    kinds = [e.kind for e in res.recorder.risk_events]
    assert RiskEventKind.KILL_SWITCH in kinds and res.halted
    assert res.recorder.fills[-1].reason == "kill_switch"
    assert not res.portfolio.positions
    rejected = [e for e in res.recorder.risk_events if e.kind is RiskEventKind.ENTRY_REJECTED]
    assert rejected and "halted" in rejected[0].detail
    assert len([f for f in res.recorder.fills if f.side is Side.BUY]) == 1


def test_daily_limit_blocks_entries_same_day():
    # 50% in ETH, ETH -10% -> portfolio -5% on the day; a later BUY the same day is rejected.
    eth = frame([100, 100, (100, 100, 100, 100), (100, 100, 90, 90), 90, 90, 90])
    btc = frame([50_000] * 7)
    Scripted.script = {("ETH/EUR", at(1)): Action.BUY, ("BTC/EUR", at(4)): Action.BUY}
    res = run(make_cfg(max_position_pct=50, stop_loss_pct=None), {"ETH/EUR": eth, "BTC/EUR": btc})
    kinds = [e.kind for e in res.recorder.risk_events]
    assert RiskEventKind.DAILY_LIMIT_HIT in kinds
    assert not any(f.pair == "BTC/EUR" for f in res.recorder.fills)


def test_pending_entries_count_towards_max_open_positions():
    eth, btc = frame([100] * 4), frame([50_000] * 4)
    Scripted.script = {("ETH/EUR", at(1)): Action.BUY, ("BTC/EUR", at(1)): Action.BUY}
    res = run(make_cfg(max_open_positions=1), {"ETH/EUR": eth, "BTC/EUR": btc})
    assert len(res.recorder.fills) == 1
    assert any("max_open_positions" in e.detail for e in res.recorder.risk_events)


def test_strategy_sees_at_most_history_window_and_warmup_before_start():
    eth = frame([100] * 30)
    cfg = make_cfg()
    res = run(cfg, {"ETH/EUR": eth}, start=date(2024, 1, 3), history_window=10)
    assert max(Scripted.seen_lengths) == 10
    assert min(Scripted.seen_lengths) > 1  # candles before start feed the history
    assert res.start_ts == int(pd.Timestamp("2024-01-03", tz="UTC").timestamp())


def test_backtest_is_deterministic():
    eth = frame([100 + (i % 7) * 3 for i in range(40)])
    Scripted.script = {("ETH/EUR", at(i)): (Action.BUY if i % 6 == 0 else Action.SELL) for i in range(1, 39, 3)}
    a = run(make_cfg(), {"ETH/EUR": eth})
    b = run(make_cfg(), {"ETH/EUR": eth})
    assert a.recorder.fills == b.recorder.fills
    assert a.equity.equals(b.equity)


def test_end_date_limits_period():
    eth = frame([100] * 24)  # 4 days
    res = run(make_cfg(), {"ETH/EUR": eth}, end=date(2024, 1, 3))
    assert res.end_ts == int(pd.Timestamp("2024-01-03", tz="UTC").timestamp())


# -- metrics ----------------------------------------------------------------

def test_curve_metrics_known_values():
    idx = pd.date_range("2023-01-01", periods=366, freq="1D", tz="UTC")
    eq = pd.Series(1000 * 2 ** (pd.RangeIndex(366) / 365), index=idx)
    m = metrics.curve_metrics(eq, 1440)
    assert m["total_return_pct"] == pytest.approx(100, rel=1e-6)
    assert m["cagr_pct"] == pytest.approx(100, rel=1e-3)
    assert m["max_drawdown_pct"] == 0


def test_drawdown_and_duration():
    idx = pd.date_range("2024-01-01", periods=6, freq="1D", tz="UTC")
    eq = pd.Series([100, 120, 90, 100, 130, 125], index=idx)
    m = metrics.curve_metrics(eq, 1440)
    assert m["max_drawdown_pct"] == pytest.approx(-25)
    assert m["max_drawdown_date"] == "2024-01-03"
    assert m["longest_drawdown_days"] == 3.0


def test_buy_and_hold_pays_entry_costs():
    eth = frame([100, 100, 110])
    idx = pd.DatetimeIndex([START, at(1), at(2), at(3)])
    bh = metrics.buy_and_hold({"ETH/EUR": eth}, int(START.timestamp()), idx, 1000, FeeModel(0.4, 0.25, 5), 240)
    qty = 1000 / 1.004 / 100.05
    assert bh.iloc[0] == 1000  # before the first close
    assert bh.iloc[1] == pytest.approx(qty * 100)
    assert bh.iloc[-1] == pytest.approx(qty * 110)


# -- report -----------------------------------------------------------------

def test_report_files_and_summary(tmp_path):
    eth = frame([100, 100, 110, 120, 120, 120])
    Scripted.script = {("ETH/EUR", at(1)): Action.BUY, ("ETH/EUR", at(3)): Action.SELL}
    res = run(make_cfg(), {"ETH/EUR": eth})
    summary, curve = build_summary(res)
    assert summary["strategy"]["name"] == "test_scripted"
    assert summary["trade_metrics"]["trades"] == 1
    assert curve["equity"].iloc[0] == 1000
    path = write_report(res, tmp_path / "rep")
    for f in ("summary.json", "equity.csv", "trades.csv", "fills.csv", "risk_events.csv", "signals.csv"):
        assert (tmp_path / "rep" / f).exists()
    trades = pd.read_csv(tmp_path / "rep" / "trades.csv")
    assert trades.loc[0, "strategy"] == "test_scripted"
    html = path.read_text(encoding="utf-8")
    assert "Buy &amp; hold" in html or "Buy & hold" in html
    assert "<svg" in html and "test_scripted" in html
