from datetime import datetime, timezone

import pytest
from typer.testing import CliRunner

from investbot.config import RiskConfig
from investbot.data.markets import PairInfo
from investbot.portfolio import FeeModel, Fill, OrderRequest, Portfolio, SimBroker, Side
from investbot.risk import RiskEvent, RiskEventKind, RiskManager, RiskState, RiskStateFile

ETH = PairInfo("ETH/EUR", "ETHEUR", "XETHZEUR", "ETH/EUR", 0.002, 0.45, 2, 8)
BTC = PairInfo("BTC/EUR", "XBTEUR", "XXBTZEUR", "XBT/EUR", 0.00006, 0.45, 1, 8)
CFG = RiskConfig(max_position_pct=10, stop_loss_pct=8, daily_loss_limit_pct=3, max_drawdown_pct=20, max_open_positions=2)
S = "ma_cross"


def ts(day, hour=0):
    return int(datetime(2025, 1, day, hour, tzinfo=timezone.utc).timestamp())


def setup(cfg=CFG):
    pf = Portfolio(1000)
    return RiskManager(cfg), pf, SimBroker(FeeModel(0.4, 0.25, 5), {"ETH/EUR": ETH, "BTC/EUR": BTC})


def kinds(events):
    return [e.kind for e in events]


def enter(rm, pf, br, pair, price, t=0):
    order = rm.review_entry(pair, t, pf.cash if not pf.positions else pf.equity({p: price for p in pf.positions}), pf, S, "signal")
    assert isinstance(order, OrderRequest)
    fill = br.execute(order, price, t, pf)
    assert isinstance(fill, Fill)
    rm.on_fill(fill, pf)
    return fill


# -- sizing and entry filters ---------------------------------------------

def test_entry_is_sized_at_max_position_pct_of_equity():
    rm, pf, _ = setup()
    order = rm.review_entry("ETH/EUR", 0, 1234.0, pf, S, "cross up")
    assert order.side is Side.BUY and order.quote_amount == pytest.approx(123.4)
    assert order.strategy == S and order.reason == "cross up"


def test_no_second_position_in_same_pair_and_max_open_positions():
    rm, pf, br = setup(CFG.model_copy(update={"max_open_positions": 1}))
    enter(rm, pf, br, "ETH/EUR", 2000)
    again = rm.review_entry("ETH/EUR", 0, 1000, pf, S, "x")
    assert isinstance(again, RiskEvent) and "already open" in again.detail
    other = rm.review_entry("BTC/EUR", 0, 1000, pf, S, "x")
    assert isinstance(other, RiskEvent) and "max_open_positions" in other.detail


def test_exit_closes_position_and_is_none_when_flat():
    rm, pf, br = setup()
    assert rm.review_exit("ETH/EUR", 0, pf, S, "cross down") is None
    enter(rm, pf, br, "ETH/EUR", 2000)
    order = rm.review_exit("ETH/EUR", 1, pf, S, "cross down")
    assert order.side is Side.SELL and order.quantity is None


# -- stop-loss -------------------------------------------------------------

def test_stop_is_set_from_executed_entry_price_and_cleared_on_exit():
    rm, pf, br = setup()
    fill = enter(rm, pf, br, "ETH/EUR", 2000)
    assert rm.state.stops["ETH/EUR"] == pytest.approx(fill.price * 0.92)
    sell = br.execute(rm.review_exit("ETH/EUR", 1, pf, S, "x"), 2000, 1, pf)
    rm.on_fill(sell, pf)
    assert "ETH/EUR" not in rm.state.stops


def test_stop_triggers_at_stop_level_or_open_on_gap():
    rm, pf, br = setup()
    fill = enter(rm, pf, br, "ETH/EUR", 2000)
    stop = fill.price * 0.92
    assert rm.check_stop("ETH/EUR", 1990, stop + 0.01, 5, S) is None
    order, ref, event = rm.check_stop("ETH/EUR", 1990, stop - 1, 5, S)
    assert ref == pytest.approx(stop) and order.reason == "stop_loss" and order.strategy == S
    assert event.kind is RiskEventKind.STOP_LOSS and event.pair == "ETH/EUR"
    _, ref_gap, ev = rm.check_stop("ETH/EUR", stop - 50, stop - 80, 5, S)
    assert ref_gap == pytest.approx(stop - 50) and "gap" in ev.detail


def test_stop_loss_round_trip_loses_about_8_pct_plus_costs():
    rm, pf, br = setup()
    fill = enter(rm, pf, br, "ETH/EUR", 2000)
    order, ref, _ = rm.check_stop("ETH/EUR", 1950, 1500, 5, S)
    sell = br.execute(order, ref, 5, pf)
    (trade,) = pf.closed_trades
    assert trade.exit_reason == "stop_loss" and trade.strategy == S
    assert trade.pnl_pct == pytest.approx(-8.8, abs=0.15)  # 8% + ~0.8% fees + ~0.05% slip


def test_no_stops_when_stop_loss_disabled():
    rm, pf, br = setup(CFG.model_copy(update={"stop_loss_pct": None}))
    enter(rm, pf, br, "ETH/EUR", 2000)
    assert rm.check_stop("ETH/EUR", 100, 1, 5, S) is None


# -- daily loss limit -------------------------------------------------------

def test_daily_limit_blocks_entries_until_next_utc_day():
    rm, pf, _ = setup()
    assert rm.on_equity(ts(1, 0), 1000) == []
    assert rm.on_equity(ts(1, 4), 975) == []                     # -2.5%
    ev = rm.on_equity(ts(1, 8), 969)                            # -3.1%
    assert kinds(ev) == [RiskEventKind.DAILY_LIMIT_HIT]
    assert ev[0].kind.notify_category == "risk_limit"
    assert not rm.entries_allowed
    blocked = rm.review_entry("ETH/EUR", ts(1, 8), 969, pf, S, "x")
    assert isinstance(blocked, RiskEvent) and "daily" in blocked.detail
    assert rm.on_equity(ts(1, 12), 960) == []                   # not raised twice
    ev = rm.on_equity(ts(2, 0), 960)
    assert kinds(ev) == [RiskEventKind.DAILY_LIMIT_RESET]
    assert rm.entries_allowed and rm.state.day_start_equity == 960


def test_daily_limit_is_measured_from_day_start_not_peak():
    rm, _, _ = setup()
    rm.on_equity(ts(1, 0), 1000)
    rm.on_equity(ts(1, 4), 900)       # day 1: -10% (daily hit)
    rm.on_equity(ts(2, 0), 900)       # day 2 starts at 900
    assert rm.on_equity(ts(2, 4), 880) == []  # -2.2% vs 900
    assert rm.entries_allowed


# -- kill switch ------------------------------------------------------------

def test_kill_switch_on_max_drawdown_from_peak():
    rm, pf, br = setup()
    for d, eq in [(1, 1000), (2, 1200), (3, 1100), (4, 1000)]:
        rm.on_equity(ts(d), eq)
    assert not rm.halted and rm.drawdown_pct(1000) == pytest.approx(16.67, abs=0.01)
    ev = rm.on_equity(ts(5), 959)                               # -20.08% from 1200
    assert RiskEventKind.KILL_SWITCH in kinds(ev)
    kill = next(e for e in ev if e.kind is RiskEventKind.KILL_SWITCH)
    assert kill.kind.notify_category == "bot_stopped"
    assert rm.halted and "1200.00" in rm.state.halted_reason
    assert isinstance(rm.review_entry("ETH/EUR", ts(5), 959, pf, S, "x"), RiskEvent)
    # Stays halted through new days and recoveries.
    rm.on_equity(ts(6), 1300)
    assert rm.halted and not rm.entries_allowed


def test_kill_switch_liquidation_orders():
    rm, pf, br = setup()
    enter(rm, pf, br, "ETH/EUR", 2000)
    enter(rm, pf, br, "BTC/EUR", 50_000)
    orders = rm.liquidation_orders(pf, 9, S)
    assert [(o.pair, o.side, o.reason) for o in orders] == [
        ("BTC/EUR", Side.SELL, "kill_switch"), ("ETH/EUR", Side.SELL, "kill_switch")]
    hold = RiskManager(CFG.model_copy(update={"kill_switch_action": "hold_positions"}))
    assert hold.liquidation_orders(pf, 9, S) == []


def test_exits_still_allowed_when_halted():
    rm, pf, br = setup()
    enter(rm, pf, br, "ETH/EUR", 2000)
    rm.on_equity(ts(1), 1000)
    rm.on_equity(ts(2), 700)
    assert rm.halted
    assert rm.review_exit("ETH/EUR", ts(2), pf, S, "x") is not None
    assert rm.check_stop("ETH/EUR", 1000, 900, ts(2), S) is not None


def test_reactivate_resets_peak():
    rm, _, _ = setup()
    rm.on_equity(ts(1), 1000)
    rm.on_equity(ts(2), 790)
    assert rm.halted
    ev = rm.reactivate(ts(3))
    assert ev.kind is RiskEventKind.REACTIVATED and not rm.halted
    assert rm.on_equity(ts(3), 790) == [] and rm.state.peak_equity == 790


# -- persistence and CLI -----------------------------------------------------

def test_state_file_round_trip_and_atomic_write(tmp_path):
    f = RiskStateFile(tmp_path / "risk_state.json")
    assert f.load() == RiskState()
    st = RiskState(peak_equity=1200, day="2025-01-05", day_start_equity=1000, halted=True,
                   halted_reason="dd", halted_ts=5, stops={"ETH/EUR": 1840.0})
    f.save(st)
    assert f.load() == st
    assert not (tmp_path / "risk_state.json.tmp").exists()


def test_halt_survives_restart(tmp_path):
    f = RiskStateFile(tmp_path / "risk_state.json")
    rm = RiskManager(CFG, f.load())
    rm.on_equity(ts(1), 1000)
    rm.on_equity(ts(2), 780)
    f.save(rm.state)
    restarted = RiskManager(CFG, f.load())
    assert restarted.halted and not restarted.entries_allowed


def test_cli_reactivate_requires_yes(tmp_path):
    from pathlib import Path

    import yaml

    from investbot.cli import app

    example = Path(__file__).parent.parent / "config" / "config.example.yaml"
    data = yaml.safe_load(example.read_text(encoding="utf-8"))
    data["storage"]["data_dir"] = str(tmp_path)
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(yaml.safe_dump(data), encoding="utf-8")
    RiskStateFile(tmp_path / "risk_state.json").save(RiskState(halted=True, halted_reason="dd 21%", halted_ts=1))

    runner = CliRunner()
    r = runner.invoke(app, ["risk-status", "-c", str(cfg_path)])
    assert r.exit_code == 0 and "HALTED" in r.output
    r = runner.invoke(app, ["reactivate", "-c", str(cfg_path)])
    assert r.exit_code == 1 and RiskStateFile(tmp_path / "risk_state.json").load().halted
    r = runner.invoke(app, ["reactivate", "-c", str(cfg_path), "--yes"])
    assert r.exit_code == 0 and not RiskStateFile(tmp_path / "risk_state.json").load().halted
