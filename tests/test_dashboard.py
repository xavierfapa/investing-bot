import json
from pathlib import Path

import pytest
import yaml

from investbot.config import AppConfig
from investbot.dashboard import auth
from investbot.dashboard import data as dash
from investbot.dashboard.data import BotStatus
from investbot.data.store import Candle, CandleStore
from investbot.ledger import Ledger
from investbot.portfolio import Side
from investbot.portfolio.models import ClosedTrade, EquitySnapshot, Fill

EXAMPLE = Path(__file__).parent.parent / "config" / "config.example.yaml"
STEP = 4 * 3600
T0 = 1_735_689_600  # 2025-01-01 00:00 UTC


def make_cfg(tmp_path) -> AppConfig:
    data = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    data["storage"]["data_dir"] = str(tmp_path / "data")
    return AppConfig.model_validate(data)


def seed(cfg: AppConfig, hb_ts: int, **hb) -> None:
    """Ledger with one closed ETH trade, one open BTC position and an equity curve;
    market data with flat-then-rising candles for both pairs."""
    led = Ledger(cfg.storage.ledger_db)
    led.ensure_account(1000.0, "EUR", T0)
    led.start_session(T0, "ma_cross", {"fast": 20, "slow": 50}, {})
    led.fill(Fill(1, "ETH/EUR", Side.BUY, 0.05, 2000, 2001, 100.05, 0.4, T0 + STEP, "ma_cross", "cross up"))
    led.fill(Fill(2, "ETH/EUR", Side.SELL, 0.05, 2200, 2199, 109.95, 0.44, T0 + 3 * STEP, "ma_cross",
                  "cross down", realized_pnl=9.06))
    led.trade(ClosedTrade("ETH/EUR", "ma_cross", T0 + STEP, T0 + 3 * STEP, 0.05, 2009, 2199, 0.84, 9.06,
                          9.05, "cross down"))
    led.fill(Fill(3, "BTC/EUR", Side.BUY, 0.002, 50_000, 50_025, 100.05, 0.4, T0 + 4 * STEP, "ma_cross",
                  "cross up"))
    for i, eq in enumerate([1000, 999.6, 1004, 1009.06, 1008.6, 1012]):
        led.equity(EquitySnapshot(T0 + (i + 1) * STEP, eq, 0.0))
    led.heartbeat(hb_ts, equity=1015.0, prices={"BTC/EUR": 52_000.0}, stops={"BTC/EUR": 46_000.0}, **hb)
    led.close()

    store = CandleStore(cfg.storage.market_db)
    for pair, base in (("ETH/EUR", 2000.0), ("BTC/EUR", 50_000.0)):
        store.upsert(pair, 240, [Candle(T0 + i * STEP, base * (1 + i / 100), base * (1 + i / 100),
                                        base * (1 + i / 100), base * (1 + i / 100), 1.0) for i in range(8)],
                     source="test")
    store.close()


def test_no_ledger_means_no_data(tmp_path):
    cfg = make_cfg(tmp_path)
    assert dash.load(cfg).status is BotStatus.NO_DATA
    Ledger(cfg.storage.ledger_db).close()  # ledger without account
    assert dash.load(cfg).status is BotStatus.NO_DATA


@pytest.mark.parametrize("hb,age,expected", [
    ({}, None, BotStatus.NO_DATA),
    ({"ts": 1}, 10_000, BotStatus.STALE),
    ({"ts": 1, "halted": True}, 30, BotStatus.HALTED),
    ({"ts": 1, "halted": True, "daily_blocked": True}, 30, BotStatus.HALTED),
    ({"ts": 1, "daily_blocked": True}, 30, BotStatus.DAILY_BLOCKED),
    ({"ts": 1}, 30, BotStatus.RUNNING),
])
def test_status_of(hb, age, expected):
    assert dash.status_of(hb, age, stale_after_s=420) is expected


def test_load_full_ledger(tmp_path):
    cfg = make_cfg(tmp_path)
    hb_ts = T0 + 7 * STEP + 60
    seed(cfg, hb_ts)
    d = dash.load(cfg, now=hb_ts + 30)

    assert d.status is BotStatus.RUNNING and d.heartbeat_age_s == 30
    # open position marked at the heartbeat price, with distance to the stop
    assert list(d.positions["pair"]) == ["BTC/EUR"]
    pos = d.positions.iloc[0]
    assert pos["value"] == pytest.approx(0.002 * 52_000)
    assert pos["unrealized_pnl"] == pytest.approx(104 - 100.45)
    assert pos["to_stop_pct"] == pytest.approx((46_000 / 52_000 - 1) * 100)
    assert d.unrealized_pnl == pytest.approx(104 - 100.45)
    # history and metrics
    assert list(d.trades["pair"]) == ["ETH/EUR"] and d.trade_metrics["trades"] == 1
    assert str(d.trades["exit_ts"].dtype).startswith("datetime64")
    assert len(d.sessions) == 1 and d.sessions["strategy"].iloc[0] == "ma_cross"
    # equity: starts at the initial capital, ends at the heartbeat equity
    assert d.equity.iloc[0] == 1000 and d.equity.iloc[-1] == 1015
    assert d.strategy_metrics["total_return_pct"] == pytest.approx(1.5)
    # benchmark shares the equity index and starts near the capital (fees only)
    assert d.benchmark is not None and d.benchmark.index.equals(d.equity.index)
    assert 990 < d.benchmark.iloc[1] < 1000
    assert d.benchmark.iloc[-1] > d.benchmark.iloc[1]  # prices rose
    assert d.benchmark_metrics


def test_load_flags_halt_and_staleness(tmp_path):
    cfg = make_cfg(tmp_path)
    hb_ts = T0 + 7 * STEP
    seed(cfg, hb_ts, halted=True)
    assert dash.load(cfg, now=hb_ts + 30).status is BotStatus.HALTED
    assert dash.load(cfg, now=hb_ts + 3600).status is BotStatus.STALE


def test_load_is_read_only(tmp_path):
    cfg = make_cfg(tmp_path)
    seed(cfg, T0 + 7 * STEP)
    before = cfg.storage.ledger_db.read_bytes()
    dash.load(cfg, now=T0 + 7 * STEP)
    led = Ledger(cfg.storage.ledger_db, readonly=True)
    with pytest.raises(Exception):
        led.set("x", 1)
    led.close()
    assert cfg.storage.ledger_db.read_bytes() == before


def test_no_benchmark_without_market_data(tmp_path):
    cfg = make_cfg(tmp_path)
    seed(cfg, T0 + 7 * STEP)
    cfg.storage.market_db.unlink()
    d = dash.load(cfg, now=T0 + 7 * STEP)
    assert d.benchmark is None and d.strategy_metrics


def write_report(cfg, name, ret):
    folder = cfg.storage.data_dir / "reports" / name
    folder.mkdir(parents=True)
    (folder / "summary.json").write_text(json.dumps({
        "strategy": {"name": "ma_cross", "params": {"fast": 20}},
        "period": {"start": "2022-12-01T00:00:00+00:00", "end": "2026-12-01T00:00:00+00:00"},
        "strategy_metrics": {"total_return_pct": ret, "max_drawdown_pct": -10, "sharpe": 0.5},
        "buy_and_hold_metrics": {"total_return_pct": 40},
        "trade_metrics": {"trades": 12},
    }), encoding="utf-8")
    (folder / "report.html").write_text(f"<html>{name}</html>", encoding="utf-8")


def test_backtest_reports_and_report_html(tmp_path):
    cfg = make_cfg(tmp_path)
    assert dash.backtest_reports(cfg).empty
    write_report(cfg, "20261201_ma_cross", 5.0)
    write_report(cfg, "20261205_ma_cross", 7.0)
    bad = cfg.storage.data_dir / "reports" / "broken"
    bad.mkdir()
    (bad / "summary.json").write_text("{not json", encoding="utf-8")

    df = dash.backtest_reports(cfg)
    assert list(df["report"]) == ["20261205_ma_cross", "20261201_ma_cross"]
    assert df["return_pct"].iloc[0] == 7.0 and df["period"].iloc[0] == "2022-12-01 → 2026-12-01"

    assert dash.report_html(cfg, "20261201_ma_cross") == "<html>20261201_ma_cross</html>"
    assert dash.report_html(cfg, "missing") is None


def test_report_html_blocks_path_traversal(tmp_path):
    cfg = make_cfg(tmp_path)
    write_report(cfg, "ok", 1.0)
    secret = cfg.storage.data_dir / "report.html"
    secret.write_text("secret", encoding="utf-8")
    (tmp_path / "report.html").write_text("outside", encoding="utf-8")
    for name in ("..", "../..", "ok/..", str(tmp_path), "ok/../..", "."):
        assert dash.report_html(cfg, name) is None, name


# --- auth -------------------------------------------------------------------

def test_password_problem(monkeypatch):
    monkeypatch.delenv(auth.ENV_VAR, raising=False)
    assert auth.configured_password() is None
    assert auth.password_problem(None)
    monkeypatch.setenv(auth.ENV_VAR, "")
    assert auth.configured_password() is None  # empty means unset: fail closed
    assert auth.password_problem("short")
    assert auth.password_problem("x" * 12) is None


def test_check_delays_only_on_failure():
    slept = []
    assert auth.check("correct horse battery", "correct horse battery", sleep=slept.append)
    assert slept == []
    assert not auth.check("wrong", "correct horse battery", sleep=slept.append)
    assert not auth.check("", "correct horse battery", sleep=slept.append)
    assert slept == [auth.FAIL_DELAY_S] * 2


# --- Streamlit login gate ---------------------------------------------------

APP = Path(__file__).parent.parent / "src" / "investbot" / "dashboard" / "app.py"


@pytest.fixture
def app_env(tmp_path, monkeypatch):
    streamlit_testing = pytest.importorskip("streamlit.testing.v1")
    cfg = make_cfg(tmp_path)
    p = tmp_path / "config.yaml"
    p.write_text(yaml.safe_dump(yaml.safe_load(EXAMPLE.read_text(encoding="utf-8")) | {
        "storage": {"data_dir": str(cfg.storage.data_dir)}}), encoding="utf-8")
    monkeypatch.setenv("INVESTBOT_CONFIG", str(p))
    monkeypatch.setattr(auth, "FAIL_DELAY_S", 0)
    import streamlit as st
    st.cache_resource.clear()  # the app caches its config per process
    st.cache_data.clear()
    return streamlit_testing.AppTest


def test_app_refuses_without_password(app_env, monkeypatch):
    monkeypatch.delenv(auth.ENV_VAR, raising=False)
    at = app_env.from_file(str(APP), default_timeout=30).run()
    assert not at.exception
    assert at.error and auth.ENV_VAR in at.error[0].value
    assert not at.text_input  # no login form, nothing else rendered


def test_app_login_gate(app_env, monkeypatch):
    monkeypatch.setenv(auth.ENV_VAR, "a-very-long-password")
    at = app_env.from_file(str(APP), default_timeout=30).run()
    assert not at.exception
    assert len(at.text_input) == 1 and not at.metric

    at.text_input[0].input("wrong password!")
    at.button[0].click().run()
    assert at.error and not at.metric

    at.text_input[0].input("a-very-long-password")
    at.button[0].click().run()
    assert not at.exception
    assert not at.text_input  # form gone once logged in


def test_app_renders_seeded_ledger(app_env, monkeypatch, tmp_path):
    import time
    monkeypatch.setenv(auth.ENV_VAR, "a-very-long-password")
    cfg = make_cfg(tmp_path)
    seed(cfg, int(time.time()) - 30)
    write_report(cfg, "20261205_ma_cross", 7.0)
    at = app_env.from_file(str(APP), default_timeout=60).run()
    at.text_input[0].input("a-very-long-password")
    at.button[0].click().run()
    assert not at.exception, at.exception
    assert len(at.metric) == 6
    assert len(at.tabs) >= 5
