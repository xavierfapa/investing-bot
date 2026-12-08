import logging
from pathlib import Path
from typing import ClassVar

import httpx
import pytest
import yaml

from investbot.config import AppConfig, TelegramConfig
from investbot.engine.live import LAST_CLOSE_KEY, LiveTrader
from investbot.ledger import Ledger
from investbot.notify import Notifier, TelegramNotifier, build_notifier
from investbot.data.store import CandleStore
from investbot.portfolio import Side
from investbot.risk import RiskEventKind, RiskStateFile
from investbot.strategy import Action, Signal, Strategy, StrategyParams, register

EXAMPLE = Path(__file__).parent.parent / "config" / "config.example.yaml"
STEP = 4 * 3600
T0 = 1_735_689_600  # 2025-01-01 00:00 UTC (aligned to 4h)

ASSET_PAIRS = {
    "XETHZEUR": {"altname": "ETHEUR", "wsname": "ETH/EUR", "ordermin": "0.002", "costmin": "0.45",
                 "pair_decimals": 2, "lot_decimals": 8},
    "XXBTZEUR": {"altname": "XBTEUR", "wsname": "XBT/EUR", "ordermin": "0.00006", "costmin": "0.45",
                 "pair_decimals": 1, "lot_decimals": 8},
}
KEYS = {"ETH/EUR": ("ETHEUR", "XETHZEUR"), "BTC/EUR": ("XBTEUR", "XXBTZEUR")}


class LiveParams(StrategyParams):
    pass


@register
class LiveScripted(Strategy):
    name = "test_live_scripted"
    Params = LiveParams
    script: ClassVar[dict[tuple[str, int], Action]] = {}

    @property
    def warmup(self) -> int:
        return 1

    def on_candle(self, pair, candles):
        act = LiveScripted.script.get((pair, int(candles.index[-1].timestamp())))
        return Signal(act, f"scripted {act.value}") if act else Signal.hold()


class FakeKraken:
    """Kraken public API double: candles per pair, a ticker price and a clock."""

    def __init__(self, clock):
        self.clock = clock
        self.candles: dict[str, dict[int, tuple]] = {"ETH/EUR": {}, "BTC/EUR": {}}
        self.price = {"ETH/EUR": 2000.0, "BTC/EUR": 50_000.0}
        self.fail = False

    def set_flat(self, pair, start, n, price):
        for i in range(n):
            self.candles[pair][start + i * STEP] = (price, price, price, price)

    def asset_pairs(self):
        return ASSET_PAIRS

    def server_time(self):
        return int(self.clock.now)

    def ticker(self, altnames):
        if self.fail:
            raise httpx.ConnectError("down")
        return {KEYS[p][1]: v for p, v in self.price.items() if KEYS[p][0] in altnames}

    def ohlc(self, altname, interval, since=None):
        pair = next(p for p, k in KEYS.items() if k[0] == altname)
        rows = [[ts, str(o), str(h), str(l), str(c), str(c), "1", 1]
                for ts, (o, h, l, c) in sorted(self.candles[pair].items()) if ts <= self.clock.now]
        return rows[-720:], rows[-1][0] if rows else 0


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


class Recorder(Notifier):
    def __init__(self):
        self.sent = []

    def send(self, category, text):
        self.sent.append((category, text))
        return True


def make_cfg(tmp_path, **risk) -> AppConfig:
    data = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    data["strategy"] = {"name": "test_live_scripted", "params": {}}
    data["storage"]["data_dir"] = str(tmp_path)
    data["live"]["candle_close_delay_s"] = 0
    data["risk"].update(risk)
    return AppConfig.model_validate(data)


@pytest.fixture(autouse=True)
def reset_script():
    LiveScripted.script = {}


class Env:
    def __init__(self, tmp_path, **risk):
        self.tmp = tmp_path
        self.cfg = make_cfg(tmp_path, **risk)
        self.clock = Clock(T0 + 10 * STEP + 60)  # just after the close of candle #9
        self.kraken = FakeKraken(self.clock)
        for pair in self.kraken.candles:
            self.kraken.set_flat(pair, T0, 30, self.kraken.price[pair])
        self.store = CandleStore(":memory:")
        self.notes = Recorder()
        self.ledger = Ledger(tmp_path / "ledger.sqlite")

    def trader(self) -> LiveTrader:
        t = LiveTrader(self.cfg, self.kraken, self.store, self.ledger, RiskStateFile(self.tmp / "risk_state.json"),
                       self.notes, clock=self.clock)
        t.start()
        return t

    def restart(self) -> LiveTrader:
        self.ledger.close()
        self.ledger = Ledger(self.tmp / "ledger.sqlite")
        return self.trader()

    def advance_to_close_of(self, i):
        self.clock.now = T0 + (i + 1) * STEP + 30


def test_first_start_records_last_close_without_trading(tmp_path):
    env = Env(tmp_path)
    LiveScripted.script = {("ETH/EUR", T0 + 9 * STEP): Action.BUY}  # stale signal on the last closed candle
    t = env.trader()
    t.cycle()
    assert env.ledger.get(LAST_CLOSE_KEY) == T0 + 10 * STEP
    assert env.ledger.fills() == []
    hb = env.ledger.get("heartbeat")
    assert hb["equity"] == 1000 and hb["strategy"] == "test_live_scripted"


def test_signal_at_close_executes_at_current_price_and_is_recorded(tmp_path):
    env = Env(tmp_path)
    t = env.trader()
    t.cycle()
    LiveScripted.script = {("ETH/EUR", T0 + 10 * STEP): Action.BUY}
    env.advance_to_close_of(10)
    env.kraken.price["ETH/EUR"] = 2010.0  # current price after the close
    t.cycle()
    (fill,) = env.ledger.fills()
    assert fill.side is Side.BUY and fill.ref_price == 2010.0 and fill.strategy == "test_live_scripted"
    assert fill.reason == "scripted BUY"
    assert env.ledger.load_pending() == {}
    assert env.ledger.get(LAST_CLOSE_KEY) == T0 + 11 * STEP
    # Equity snapshot at the close and a signal row are in the ledger.
    assert env.ledger._db.execute("SELECT COUNT(*) FROM equity").fetchone()[0] == 1
    assert env.ledger._db.execute("SELECT strategy, action FROM signals").fetchall() == [("test_live_scripted", "BUY")]


def test_no_candle_fetch_before_close(tmp_path):
    env = Env(tmp_path)
    t = env.trader()
    t.cycle()
    calls = []
    orig = env.kraken.ohlc
    env.kraken.ohlc = lambda *a, **k: calls.append(1) or orig(*a, **k)
    env.clock.now += 600  # mid-candle
    t.cycle()
    assert calls == []


def _open_eth(env, t):
    t.cycle()
    LiveScripted.script = {("ETH/EUR", T0 + 10 * STEP): Action.BUY}
    env.advance_to_close_of(10)
    t.cycle()
    return env.ledger.fills()[0]


def test_stop_loss_on_live_price_between_closes(tmp_path):
    env = Env(tmp_path)
    t = env.trader()
    buy = _open_eth(env, t)
    env.clock.now += 300
    env.kraken.price["ETH/EUR"] = buy.price * 0.91
    events = t.cycle()
    assert RiskEventKind.STOP_LOSS in [e.kind for e in events]
    sell = env.ledger.fills()[-1]
    assert sell.reason == "stop_loss" and sell.ref_price == pytest.approx(buy.price * 0.91)
    assert env.ledger._db.execute("SELECT exit_reason, strategy FROM trades").fetchall() == [("stop_loss", "test_live_scripted")]
    assert env.notes.sent == []  # stop-losses are not notified (dashboard only)


def test_restart_rebuilds_portfolio_and_continues_order_ids(tmp_path):
    env = Env(tmp_path)
    t = env.trader()
    buy = _open_eth(env, t)
    cash = t.engine.portfolio.cash
    stop = t.engine.risk.state.stops["ETH/EUR"]

    t2 = env.restart()
    assert t2.engine.portfolio.cash == pytest.approx(cash)
    assert t2.engine.portfolio.position("ETH/EUR").quantity == buy.quantity
    assert t2.engine.risk.state.stops["ETH/EUR"] == pytest.approx(stop)
    assert t2.engine.broker._next_id == buy.order_id + 1
    assert t2.last_close == T0 + 11 * STEP


def test_lost_risk_file_restores_stops_from_fills(tmp_path):
    env = Env(tmp_path)
    t = env.trader()
    buy = _open_eth(env, t)
    (tmp_path / "risk_state.json").unlink()
    t2 = env.restart()
    assert t2.engine.risk.state.stops["ETH/EUR"] == pytest.approx(buy.price * 0.92)


def test_catch_up_replays_missed_candles_in_order(tmp_path):
    env = Env(tmp_path)
    t = env.trader()
    t.cycle()
    LiveScripted.script = {("ETH/EUR", T0 + 11 * STEP): Action.BUY, ("ETH/EUR", T0 + 12 * STEP): Action.SELL}
    env.kraken.candles["ETH/EUR"][T0 + 12 * STEP] = (2100, 2100, 2100, 2100)  # open of the candle after the BUY
    env.kraken.candles["ETH/EUR"][T0 + 13 * STEP] = (2200, 2200, 2200, 2200)
    env.advance_to_close_of(13)  # down for 3 candles
    t.cycle()
    buy, sell = env.ledger.fills()
    assert buy.ref_price == 2100 and buy.ts == T0 + 12 * STEP   # executed at the next candle's open
    assert sell.ref_price == 2200 and sell.ts == T0 + 13 * STEP
    assert env.ledger.get(LAST_CLOSE_KEY) == T0 + 14 * STEP


def test_kill_switch_on_poll_notifies_and_persists_until_reactivated(tmp_path):
    env = Env(tmp_path, max_position_pct=100, stop_loss_pct=None, daily_loss_limit_pct=50)
    t = env.trader()
    _open_eth(env, t)
    env.clock.now += 300
    env.kraken.price["ETH/EUR"] = 1500.0  # -25% on a 100% position
    t.cycle()
    assert t.engine.risk.halted and not t.engine.portfolio.positions
    assert env.ledger.fills()[-1].reason == "kill_switch"
    cats = [c for c, _ in env.notes.sent]
    assert "bot_stopped" in cats and "KILL SWITCH" in env.notes.sent[-1][1]

    t2 = env.restart()
    assert t2.engine.risk.halted
    # Manual reactivation while running is picked up on the next cycle.
    rf = RiskStateFile(tmp_path / "risk_state.json")
    st = rf.load()
    st.halted, st.halted_reason, st.peak_equity = False, None, None
    rf.save(st)
    env.clock.now += 60
    t2.cycle()
    assert not t2.engine.risk.halted


def test_daily_limit_notification(tmp_path):
    env = Env(tmp_path, max_position_pct=50, stop_loss_pct=None)
    t = env.trader()
    _open_eth(env, t)
    env.clock.now += 300
    env.kraken.price["ETH/EUR"] = 1800.0  # -10% on 50% -> about -5% of equity
    t.cycle()
    assert [c for c, _ in env.notes.sent] == ["risk_limit"]
    assert t.engine.risk.state.daily_blocked


def test_run_records_session_and_error_alert(tmp_path):
    env = Env(tmp_path)
    t = LiveTrader(env.cfg, env.kraken, env.store, env.ledger, RiskStateFile(tmp_path / "rs.json"), env.notes, env.clock)
    t.run(max_cycles=1)
    row = env.ledger._db.execute("SELECT strategy, stop_reason, stopped_ts FROM sessions").fetchone()
    assert row[0] == "test_live_scripted" and "finished" in row[1] and row[2] is not None
    assert env.notes.sent == []  # short test runs don't announce a stop

    # Repeated failures raise a single "error" notification.
    t.consecutive_errors = 0
    env.kraken.fail = True
    cfg = env.cfg.model_copy(update={"live": env.cfg.live.model_copy(update={"error_alert_after": 2})})
    t2 = LiveTrader(cfg, env.kraken, env.store, env.ledger, RiskStateFile(tmp_path / "rs.json"), env.notes, env.clock)
    t2._stop.wait = lambda *_: None  # don't sleep between cycles
    t2.run(max_cycles=3)
    assert [c for c, _ in env.notes.sent] == ["error"]


# -- ledger ------------------------------------------------------------------

def test_ledger_keeps_first_account_capital(tmp_path):
    led = Ledger(tmp_path / "l.sqlite")
    assert led.ensure_account(1000, "EUR", 1) == (1000, "EUR")
    assert led.ensure_account(5000, "EUR", 2) == (1000, "EUR")
    assert led.rebuild_portfolio().cash == 1000


# -- telegram ----------------------------------------------------------------

def test_telegram_sends_only_enabled_categories_and_survives_failures(caplog):
    sent = []

    def ok(req):
        sent.append(req)
        return httpx.Response(200, json={"ok": True})

    n = TelegramNotifier("SECRET123", "42", ["risk_limit", "bot_stopped"], transport=httpx.MockTransport(ok))
    assert n.send("risk_limit", "hola") is True
    assert n.send("error", "x") is False
    assert len(sent) == 1 and b'"chat_id":"42"' in sent[0].content.replace(b" ", b"")

    bad = TelegramNotifier("SECRET123", "42", ["error"], transport=httpx.MockTransport(lambda r: httpx.Response(500)))
    with caplog.at_level(logging.WARNING):
        assert bad.send("error", "x") is False
    assert "SECRET123" not in caplog.text


def test_build_notifier_without_secrets_is_silent(monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    n = build_notifier(TelegramConfig(enabled=True))
    assert type(n) is Notifier
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "c")
    assert isinstance(build_notifier(TelegramConfig(enabled=True)), TelegramNotifier)
