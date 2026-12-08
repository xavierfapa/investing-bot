"""Live paper trading: real Kraken prices, simulated fills, no API keys.

Every `live.poll_interval_s` the bot:
1. reads the current price of each pair (public Ticker endpoint);
2. checks stop-losses against that price, and risk limits against the
   portfolio valued at it (so the kill switch does not wait for a close);
3. when a candle has closed, reads it (public OHLC endpoint) and runs the
   same engine steps as the backtest. If the bot was down, missed candles
   are replayed in order with backtest semantics;
4. executes the orders decided at the close at the current price;
5. saves pending orders, the last processed candle and the risk state.

On start-up the portfolio is rebuilt from the fills in the ledger. On the very
first start the bot only records the latest closed candle and starts trading
from the next one, so it never acts on a stale signal.
"""

from __future__ import annotations

import logging
import signal
import threading
import time
from collections.abc import Callable
from datetime import datetime, timezone

import pandas as pd

from investbot.config import AppConfig
from investbot.data import history
from investbot.data.kraken_public import KrakenPublicClient
from investbot.data.markets import PairInfo, resolve_pairs
from investbot.data.store import CandleStore
from investbot.engine.core import Engine
from investbot.ledger import Ledger
from investbot.notify import Notifier
from investbot.portfolio import FeeModel, SimBroker, Side
from investbot.risk import RiskEvent, RiskManager, RiskStateFile
from investbot.strategy import registry

log = logging.getLogger(__name__)

LAST_CLOSE_KEY = "last_candle_close"


def _fmt_ts(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def candles_frame(candles: list[history.Candle]) -> pd.DataFrame:
    df = pd.DataFrame(
        [(c.ts, c.open, c.high, c.low, c.close, c.volume, c.trades) for c in candles],
        columns=["ts", "open", "high", "low", "close", "volume", "trades"],
    )
    df.index = pd.to_datetime(df.pop("ts"), unit="s", utc=True)
    df.index.name = "time"
    return df


class LiveTrader:
    def __init__(
        self,
        cfg: AppConfig,
        client: KrakenPublicClient,
        store: CandleStore,
        ledger: Ledger,
        risk_file: RiskStateFile,
        notifier: Notifier | None = None,
        clock: Callable[[], float] = time.time,
    ):
        self.cfg = cfg
        self.client = client
        self.store = store
        self.ledger = ledger
        self.risk_file = risk_file
        self.notifier = notifier or Notifier()
        self.clock = clock
        self.step = cfg.market.timeframe_minutes * 60
        self.engine: Engine | None = None
        self.pairs: dict[str, PairInfo] = {}
        self.last_close: int | None = None
        self.consecutive_errors = 0
        self._error_alerted = False
        self._stop = threading.Event()

    # -- start-up -----------------------------------------------------------

    def start(self) -> None:
        cfg = self.cfg
        now = int(self.clock())
        self.pairs = resolve_pairs(self.client, cfg.market.pairs)
        self.store.save_pairs(self.pairs.values())

        initial, quote = self.ledger.ensure_account(cfg.portfolio.initial_capital, cfg.portfolio.quote_currency, now)
        if initial != cfg.portfolio.initial_capital or quote != cfg.portfolio.quote_currency:
            log.warning(
                "Ledger account has %.2f %s; config says %.2f %s. Keeping the ledger's values "
                "(delete %s to start a new account).",
                initial, quote, cfg.portfolio.initial_capital, cfg.portfolio.quote_currency, self.ledger.path,
            )
        portfolio = self.ledger.rebuild_portfolio()
        unknown = set(portfolio.positions) - set(self.pairs)
        if unknown:
            raise RuntimeError(f"Open positions in {sorted(unknown)} are not in market.pairs; add them back to close them")

        risk = RiskManager(cfg.risk, self.risk_file.load())
        self._sync_stops(risk, portfolio)

        strategy = registry.build(cfg.strategy.name, cfg.strategy.params)
        broker = SimBroker(FeeModel.from_config(cfg.fees), self.pairs, next_order_id=self.ledger.next_order_id())
        self.engine = Engine(strategy, risk, broker, portfolio, self.ledger)
        self.engine.pending = self.ledger.load_pending()
        self.last_close = self.ledger.get(LAST_CLOSE_KEY)

        self.ledger.start_session(now, strategy.name, cfg.strategy.params, cfg.model_dump(mode="json"))
        self.risk_file.save(risk.state)
        log.info(
            "Paper bot started: strategy=%s pairs=%s cash=%.2f positions=%s halted=%s last candle=%s",
            strategy.name, ",".join(self.pairs), portfolio.cash, sorted(portfolio.positions), risk.halted,
            _fmt_ts(self.last_close) if self.last_close else "none (first start)",
        )

    def _sync_stops(self, risk: RiskManager, portfolio) -> None:
        """Repair stops if the risk file was lost: rebuild them from the entry fills."""
        for pair in list(risk.state.stops):
            if pair not in portfolio.positions:
                del risk.state.stops[pair]
        if self.cfg.risk.stop_loss_pct is None:
            return
        for pair in portfolio.positions:
            if pair not in risk.state.stops:
                buys = [f for f in self.ledger.fills() if f.pair == pair and f.side is Side.BUY]
                risk.state.stops[pair] = buys[-1].price * (1 - self.cfg.risk.stop_loss_pct / 100)
                log.warning("Restored missing stop for %s at %.2f", pair, risk.state.stops[pair])

    # -- one cycle ------------------------------------------------------------

    def _ticker(self) -> dict[str, float]:
        raw = self.client.ticker([p.altname for p in self.pairs.values()])
        by_key = {p.rest_key: sym for sym, p in self.pairs.items()}
        return {by_key[k]: v for k, v in raw.items() if k in by_key}

    def _fetch_closed(self, server_now: int) -> dict[str, pd.DataFrame]:
        out = {}
        tf = self.cfg.market.timeframe_minutes
        for sym, info in self.pairs.items():
            rows, _ = self.client.ohlc(info.altname, tf)
            candles = history.parse_ohlc_rows(rows, tf, now=server_now)
            self.store.upsert(sym, tf, candles, source="ohlc")
            out[sym] = candles_frame(candles)
        return out

    def cycle(self) -> list[RiskEvent]:
        """One poll. Returns the risk events raised (for tests and notifications)."""
        assert self.engine is not None, "call start() first"
        eng = self.engine
        # Pick up a manual `investbot reactivate` made while running.
        eng.risk.state = self.risk_file.load()
        events: list[RiskEvent] = []

        now = int(self.clock())
        prices = self._ticker()
        eng.last_prices.update(prices)

        for pair in sorted(eng.portfolio.positions):
            if pair in prices and (ev := eng.check_stops(now, pair, prices[pair], prices[pair])):
                events.append(ev)
        events += eng.apply_risk(now)

        due = self.last_close is None or now >= self.last_close + self.step + self.cfg.live.candle_close_delay_s
        if due:
            frames = self._fetch_closed(now)
            events += self._process_closed(frames)
            eng.last_prices.update(prices)  # back to live prices after candle closes
            if eng.pending:
                eng.execute_pending(now, prices)
                events += eng.apply_risk(now)

        self._persist(now, prices)
        self._notify(events)
        return events

    def _process_closed(self, frames: dict[str, pd.DataFrame]) -> list[RiskEvent]:
        eng = self.engine
        events: list[RiskEvent] = []
        latest = max((int(df.index[-1].timestamp()) + self.step for df in frames.values() if not df.empty), default=None)
        if latest is None:
            return events
        if self.last_close is None:
            self.last_close = latest
            log.info("First start: last closed candle %s recorded; trading starts with the next one", _fmt_ts(latest))
            return events

        index = {
            pair: {int(t.timestamp()): i for i, t in enumerate(df.index)} for pair, df in frames.items()
        }
        opens = sorted({t for pos in index.values() for t in pos if t + self.step > self.last_close})
        if opens and min(opens) > self.last_close:
            log.warning("Candles missing between %s and %s (Kraken returns the latest 720 only)",
                        _fmt_ts(self.last_close), _fmt_ts(min(opens)))
        for t in opens:
            bars = {p: (frames[p], index[p][t]) for p in frames if t in index[p]}
            # Orders still queued (e.g. the bot was down) execute at this candle's open.
            eng.execute_pending(t, {p: float(df["open"].iat[i]) for p, (df, i) in bars.items()})
            close_ts = t + self.step
            for pair, (df, i) in sorted(bars.items()):
                if ev := eng.check_stops(close_ts, pair, float(df["open"].iat[i]), float(df["low"].iat[i])):
                    events.append(ev)
            windows = {p: df.iloc[max(0, i - 719): i + 1] for p, (df, i) in bars.items()}
            events += eng.close_candle(close_ts, windows)
            self.last_close = close_ts
            log.info("Processed candle closing %s: equity %.2f, positions %s, pending %s",
                     _fmt_ts(close_ts), eng.portfolio.equity(eng.last_prices),
                     sorted(eng.portfolio.positions), sorted(eng.pending))
        return events

    def _persist(self, now: int, prices: dict[str, float]) -> None:
        eng = self.engine
        self.ledger.save_pending(eng.pending)
        if self.last_close is not None:
            self.ledger.set(LAST_CLOSE_KEY, self.last_close)
        self.risk_file.save(eng.risk.state)
        self.ledger.heartbeat(
            now,
            prices=prices,
            cash=eng.portfolio.cash,
            equity=eng.portfolio.equity(eng.last_prices),
            positions={p: pos.quantity for p, pos in eng.portfolio.positions.items()},
            stops=eng.risk.state.stops,
            halted=eng.risk.halted,
            daily_blocked=eng.risk.state.daily_blocked,
            last_candle_close=self.last_close,
            strategy=eng.strategy_name,
        )

    # -- notifications ----------------------------------------------------------

    def _notify(self, events: list[RiskEvent]) -> None:
        for ev in events:
            cat = ev.kind.notify_category
            if cat == "risk_limit":
                self.notifier.send(cat, f"Límit de pèrdua diària: no s'obriran posicions fins demà (UTC). {ev.detail}")
            elif cat == "bot_stopped":
                action = ("s'han tancat les posicions" if self.cfg.risk.kill_switch_action == "close_positions"
                          else "es mantenen les posicions amb els seus stops")
                self.notifier.send(cat, f"KILL SWITCH: bot aturat per drawdown màxim; {action}. "
                                        f"Reactivació manual: investbot reactivate --yes. {ev.detail}")

    # -- main loop ----------------------------------------------------------------

    def request_stop(self, reason: str = "stop requested") -> None:
        self._stop_reason = reason
        self._stop.set()

    def run(self, max_cycles: int | None = None) -> None:
        self._stop_reason = "stopped"
        self.start()
        cycles = 0
        try:
            while not self._stop.is_set():
                started = time.monotonic()
                try:
                    self.cycle()
                    if self._error_alerted:
                        self.notifier.send("error", "Recuperat: el bot torna a funcionar amb normalitat.")
                    self.consecutive_errors = 0
                    self._error_alerted = False
                except Exception as exc:
                    self.consecutive_errors += 1
                    log.exception("Cycle failed (%d in a row)", self.consecutive_errors)
                    if self.consecutive_errors >= self.cfg.live.error_alert_after and not self._error_alerted:
                        self.notifier.send("error", f"{self.consecutive_errors} cicles seguits amb error: "
                                                    f"{type(exc).__name__}: {exc}")
                        self._error_alerted = True
                cycles += 1
                if max_cycles is not None and cycles >= max_cycles:
                    self._stop_reason = f"finished {cycles} cycle(s)"
                    break
                wait = max(0.0, self.cfg.live.poll_interval_s - (time.monotonic() - started))
                self._stop.wait(wait)
        except BaseException as exc:
            self._stop_reason = f"crash: {type(exc).__name__}: {exc}"
            raise
        finally:
            now = int(self.clock())
            self.ledger.stop_session(now, self._stop_reason)
            log.info("Paper bot stopped: %s", self._stop_reason)
            if max_cycles is None:  # a deliberate short test run is not a "bot stopped" event
                self.notifier.send("bot_stopped", f"El procés del bot s'ha aturat ({self._stop_reason}).")


def install_signal_handlers(trader: LiveTrader) -> None:
    def handler(signum, _frame):
        trader.request_stop(f"signal {signal.Signals(signum).name}")

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, handler)
        except (ValueError, OSError):  # not in main thread / unsupported on this OS
            pass
