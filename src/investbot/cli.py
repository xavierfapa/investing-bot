"""Command line: `investbot --help`."""

from __future__ import annotations

from datetime import date, datetime, timezone
from pathlib import Path
from typing import Annotated, Optional

import typer

from investbot.config import AppConfig, load_config
from investbot.data import history
from investbot.data.kraken_public import KrakenPublicClient
from investbot.data.markets import resolve_pairs
from investbot.data.store import CandleStore
from investbot.logging_setup import setup_logging
from investbot.risk import RiskManager, RiskStateFile
from investbot.strategy import registry

app = typer.Typer(no_args_is_help=True, add_completion=False, help="Kraken paper-trading bot (no API keys).")

ConfigOpt = Annotated[Optional[Path], typer.Option("--config", "-c", help="YAML config (default: config/config.yaml or $INVESTBOT_CONFIG)")]


def _fmt_ts(ts: int | None) -> str:
    return "-" if ts is None else datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")


def _to_ts(d: date) -> int:
    return int(datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp())


def _setup(config: Path | None) -> AppConfig:
    try:
        cfg = load_config(config)
    except Exception as exc:  # show config errors without a traceback
        typer.secho(f"Config error: {exc}", fg="red", err=True)
        raise typer.Exit(2) from exc
    setup_logging(cfg.storage.log_dir)
    return cfg


def _client(cfg: AppConfig) -> KrakenPublicClient:
    e = cfg.exchange
    return KrakenPublicClient(e.base_url, e.timeout_s, e.max_retries, e.min_request_interval_s)


def _pairs_arg(cfg: AppConfig, pair: str | None) -> list[str]:
    if pair is None:
        return cfg.market.pairs
    p = pair.upper()
    if p not in cfg.market.pairs:
        typer.secho(f"{p} is not in market.pairs {cfg.market.pairs}", fg="red", err=True)
        raise typer.Exit(2)
    return [p]


@app.command("check-config")
def check_config(config: ConfigOpt = None) -> None:
    """Validate the YAML and print the effective configuration."""
    cfg = _setup(config)
    typer.echo(cfg.model_dump_json(indent=2))
    typer.secho("Config OK", fg="green")


@app.command()
def strategies() -> None:
    """List registered strategies and their parameters."""
    for name in registry.available():
        cls = registry.get_class(name)
        typer.secho(name, bold=True)
        for fname, f in cls.Params.model_fields.items():
            typer.echo(f"  {fname} = {f.default!r}  {f.description or ''}")


@app.command()
def pairs(config: ConfigOpt = None) -> None:
    """Show and store Kraken metadata (min order, precision) for the configured pairs."""
    cfg = _setup(config)
    with _client(cfg) as client, CandleStore(cfg.storage.market_db) as store:
        infos = resolve_pairs(client, cfg.market.pairs)
        store.save_pairs(infos.values())
        for info in infos.values():
            typer.echo(
                f"{info.symbol:10} altname={info.altname:8} ordermin={info.ordermin} "
                f"costmin={info.costmin} price_dec={info.pair_decimals} lot_dec={info.lot_decimals}"
            )


@app.command("fetch-recent")
def fetch_recent(config: ConfigOpt = None, pair: Annotated[Optional[str], typer.Option()] = None) -> None:
    """Download the latest closed candles (up to 720) from Kraken's OHLC endpoint."""
    cfg = _setup(config)
    tf = cfg.market.timeframe_minutes
    with _client(cfg) as client, CandleStore(cfg.storage.market_db) as store:
        infos = resolve_pairs(client, _pairs_arg(cfg, pair))
        store.save_pairs(infos.values())
        for info in infos.values():
            n = history.fetch_recent(client, store, info, tf)
            typer.echo(f"{info.symbol}: {n} closed candles stored")


@app.command("backfill-trades")
def backfill_trades(
    config: ConfigOpt = None,
    pair: Annotated[Optional[str], typer.Option()] = None,
    since: Annotated[Optional[datetime], typer.Option(formats=["%Y-%m-%d"], help="Default: backtest.start")] = None,
    max_requests: Annotated[Optional[int], typer.Option(help="Stop after N API calls (resume later)")] = None,
) -> None:
    """Rebuild historical candles from public trades. Slow but resumable."""
    cfg = _setup(config)
    tf = cfg.market.timeframe_minutes
    start_ts = _to_ts((since.date() if since else cfg.backtest.start))

    def report(p: history.BackfillProgress) -> None:
        if p.requests % 25 == 0 or p.done:
            typer.echo(f"  requests={p.requests} trades={p.trades} candles={p.candles_written} reached={_fmt_ts(p.reached_ts)}")

    with _client(cfg) as client, CandleStore(cfg.storage.market_db) as store:
        for info in resolve_pairs(client, _pairs_arg(cfg, pair)).values():
            typer.secho(f"{info.symbol}: backfilling from {_fmt_ts(start_ts)}", bold=True)
            res = history.backfill_trades(
                client, store, info, tf, start_ts, max_requests=max_requests, on_progress=report
            )
            state = "done" if res.done else "paused (run again to resume)"
            typer.echo(f"{info.symbol}: {state}, {res.candles_written} candles written")


@app.command("import-csv")
def import_csv(
    file: Annotated[Path, typer.Argument(exists=True, dir_okay=False, help="Kraken OHLCVT file, e.g. XBTEUR_240.csv")],
    pair: Annotated[str, typer.Option(help="Pair symbol, e.g. BTC/EUR")],
    config: ConfigOpt = None,
) -> None:
    """Import a Kraken OHLCVT CSV file for the configured timeframe."""
    cfg = _setup(config)
    tf = cfg.market.timeframe_minutes
    symbol = _pairs_arg(cfg, pair)[0]
    with CandleStore(cfg.storage.market_db) as store:
        n = history.import_kraken_csv(file, store, symbol, tf, start_ts=_to_ts(cfg.backtest.start))
    typer.echo(f"{symbol}: {n} candles imported from {file.name}")


@app.command("data-status")
def data_status(config: ConfigOpt = None, show_gaps: Annotated[bool, typer.Option("--gaps")] = False) -> None:
    """Show stored candle coverage and gaps per pair."""
    cfg = _setup(config)
    tf = cfg.market.timeframe_minutes
    with CandleStore(cfg.storage.market_db) as store:
        for symbol in cfg.market.pairs:
            c = store.coverage(symbol, tf)
            typer.echo(
                f"{symbol:10} {cfg.market.timeframe}: {c.count} candles  "
                f"{_fmt_ts(c.first_ts)} -> {_fmt_ts(c.last_ts)}  missing={c.missing}"
            )
            if show_gaps:
                for first_missing, n in store.gaps(symbol, tf)[:50]:
                    typer.echo(f"    gap at {_fmt_ts(first_missing)}: {n} candles")


@app.command("risk-status")
def risk_status(config: ConfigOpt = None) -> None:
    """Show the persisted risk state (kill switch, daily block, stops)."""
    cfg = _setup(config)
    st = RiskStateFile(cfg.storage.risk_state).load()
    if st.halted:
        typer.secho(f"HALTED since {_fmt_ts(st.halted_ts)}: {st.halted_reason}", fg="red", bold=True)
    else:
        typer.secho("Running (kill switch not triggered)", fg="green")
    typer.echo(f"daily block: {'yes' if st.daily_blocked else 'no'} (day {st.day or '-'}, start equity {st.day_start_equity})")
    typer.echo(f"peak equity: {st.peak_equity}")
    for pair, stop in sorted(st.stops.items()):
        typer.echo(f"stop {pair}: {stop:.2f}")


@app.command()
def reactivate(
    config: ConfigOpt = None,
    yes: Annotated[bool, typer.Option("--yes", help="Confirm the reactivation")] = False,
) -> None:
    """Clear the kill switch after a max-drawdown halt (manual action)."""
    cfg = _setup(config)
    f = RiskStateFile(cfg.storage.risk_state)
    st = f.load()
    if not st.halted:
        typer.echo("The bot is not halted; nothing to do.")
        return
    typer.secho(f"Halted since {_fmt_ts(st.halted_ts)}: {st.halted_reason}", fg="yellow")
    if not yes:
        typer.echo("Run again with --yes to reactivate. The drawdown peak will restart from current equity.")
        raise typer.Exit(1)
    rm = RiskManager(cfg.risk, st)
    event = rm.reactivate(int(datetime.now(tz=timezone.utc).timestamp()))
    f.save(rm.state)
    typer.secho(f"Reactivated. {event.detail}", fg="green")


@app.command()
def backtest(
    config: ConfigOpt = None,
    start: Annotated[Optional[datetime], typer.Option(formats=["%Y-%m-%d"], help="Default: backtest.start")] = None,
    end: Annotated[Optional[datetime], typer.Option(formats=["%Y-%m-%d"], help="Default: backtest.end or latest data")] = None,
    out: Annotated[Optional[Path], typer.Option(help="Report folder (default: data/reports/<time>_<strategy>)")] = None,
) -> None:
    """Run the configured strategy over stored candles and write a report."""
    from investbot.engine.backtest import HISTORY_WINDOW, run_backtest, to_ts
    from investbot.reporting.report import build_summary, write_report

    cfg = _setup(config)
    tf = cfg.market.timeframe_minutes
    start_d = start.date() if start else cfg.backtest.start
    load_from = to_ts(start_d) - HISTORY_WINDOW * tf * 60  # warmup history before the start
    with CandleStore(cfg.storage.market_db) as store:
        try:
            pairs_info = store.load_pairs(cfg.market.pairs)
        except KeyError as exc:
            typer.secho(str(exc), fg="red", err=True)
            raise typer.Exit(2) from exc
        candles = {p: store.load(p, tf, start_ts=load_from) for p in cfg.market.pairs}
    for p, df in candles.items():
        if df.empty:
            typer.secho(f"No candles for {p}: run fetch-recent / backfill-trades / import-csv first", fg="red", err=True)
            raise typer.Exit(2)
        first = int(df.index[0].timestamp())
        if first > to_ts(start_d):
            typer.secho(f"Warning: {p} data starts at {_fmt_ts(first)}, after the requested start", fg="yellow")

    res = run_backtest(cfg, candles, pairs_info, start=start_d, end=end.date() if end else None)
    summary, _ = build_summary(res)
    s, b, t = summary["strategy_metrics"], summary["buy_and_hold_metrics"], summary["trade_metrics"]

    def f(v, suf=" %"):
        return "-" if v is None else f"{v:,.2f}{suf}"

    typer.secho(f"{cfg.strategy.name} {cfg.strategy.params}  {summary['period']['start']} -> {summary['period']['end']}", bold=True)
    typer.echo(f"{'':24}{'strategy':>14}{'buy & hold':>14}")
    for label, key, suf in [("total return", "total_return_pct", " %"), ("CAGR", "cagr_pct", " %"),
                            ("max drawdown", "max_drawdown_pct", " %"), ("sharpe", "sharpe", ""),
                            ("final equity", "end_equity", "")]:
        typer.echo(f"{label:24}{f(s[key], suf):>14}{f(b[key], suf):>14}")
    typer.echo(f"trades {t.get('trades', 0)}, win rate {f(t.get('win_rate_pct'))}, "
               f"profit factor {f(t.get('profit_factor'), '')}, fees {summary['fees_paid']:.2f}, "
               f"exposure {summary['exposure_pct']:.1f} %, risk events {summary['risk_events'] or '-'}")
    if res.halted:
        typer.secho("Kill switch triggered during the backtest", fg="red")

    out_dir = out or cfg.storage.data_dir / "reports" / (
        datetime.now(tz=timezone.utc).strftime("%Y%m%d_%H%M%S") + f"_{cfg.strategy.name}")
    report = write_report(res, out_dir)
    typer.echo(f"Report: {report}")


@app.command()
def paper(
    config: ConfigOpt = None,
    cycles: Annotated[Optional[int], typer.Option(help="Stop after N polls (default: run forever)")] = None,
) -> None:
    """Run the live paper-trading bot (real Kraken prices, simulated orders)."""
    from investbot.engine.live import LiveTrader, install_signal_handlers
    from investbot.ledger import Ledger
    from investbot.notify import build_notifier

    cfg = _setup(config)
    with _client(cfg) as client, CandleStore(cfg.storage.market_db) as store:
        ledger = Ledger(cfg.storage.ledger_db)
        try:
            trader = LiveTrader(cfg, client, store, ledger, RiskStateFile(cfg.storage.risk_state),
                                build_notifier(cfg.notifications.telegram))
            install_signal_handlers(trader)
            trader.run(max_cycles=cycles)
        finally:
            ledger.close()


@app.command()
def status(config: ConfigOpt = None, trades: Annotated[int, typer.Option(help="Last N closed trades")] = 10) -> None:
    """Show the paper account: equity, positions, stops and recent trades."""
    from investbot.ledger import Ledger

    cfg = _setup(config)
    if not cfg.storage.ledger_db.exists():
        typer.echo("No paper account yet: run `investbot paper` first.")
        raise typer.Exit(1)
    ledger = Ledger(cfg.storage.ledger_db)
    try:
        acc = ledger.account()
        hb = ledger.get("heartbeat") or {}
        pf = ledger.rebuild_portfolio()
        cur = acc["quote_currency"]
        typer.secho(f"Paper account since {_fmt_ts(acc['created_ts'])}, initial {acc['initial_capital']:.2f} {cur}", bold=True)
        if hb:
            age = int(datetime.now(tz=timezone.utc).timestamp()) - hb["ts"]
            eq = hb["equity"]
            typer.echo(f"equity {eq:.2f} {cur} ({(eq / acc['initial_capital'] - 1) * 100:+.2f} %), cash {pf.cash:.2f}, "
                       f"last heartbeat {_fmt_ts(hb['ts'])} ({age}s ago), strategy {hb.get('strategy')}")
            if hb.get("halted"):
                typer.secho("HALTED by kill switch: run `investbot reactivate --yes` to resume", fg="red")
            if hb.get("daily_blocked"):
                typer.secho("Daily loss limit reached: no new entries today", fg="yellow")
        for pair, pos in sorted(pf.positions.items()):
            price = (hb.get("prices") or {}).get(pair)
            stop = (hb.get("stops") or {}).get(pair)
            pnl = f"{(price * pos.quantity - pos.cost_basis):+.2f}" if price else "?"
            typer.echo(f"  {pair}: {pos.quantity} @ {pos.avg_entry_price:.2f} (now {price}, stop {stop and round(stop, 2)}, "
                       f"PnL {pnl}) [{pos.strategy}]")
        typer.echo(f"realized PnL {pf.realized_pnl:+.2f}, fees {pf.fees_paid:.2f}, closed trades {len(pf.closed_trades)}")
        for t in pf.closed_trades[-trades:]:
            typer.echo(f"  {_fmt_ts(t.exit_ts)} {t.pair} {t.pnl:+.2f} ({t.pnl_pct:+.2f} %) {t.exit_reason} [{t.strategy}]")
    finally:
        ledger.close()


@app.command()
def healthcheck(config: ConfigOpt = None) -> None:
    """Exit 0 if the paper bot wrote a heartbeat recently (for Docker)."""
    import time as _time

    from investbot.config import load_config
    from investbot.ledger import Ledger

    try:
        cfg = load_config(config)  # no logging setup: this runs every minute
        if not cfg.storage.ledger_db.exists():
            raise RuntimeError("no ledger yet")
        ledger = Ledger(cfg.storage.ledger_db)
        try:
            hb = ledger.get("heartbeat")
        finally:
            ledger.close()
        if not hb:
            raise RuntimeError("no heartbeat yet")
        age = int(_time.time()) - int(hb["ts"])
        limit = 5 * cfg.live.poll_interval_s + 120
        if age > limit:
            raise RuntimeError(f"heartbeat is {age}s old (limit {limit:.0f}s)")
    except Exception as exc:
        typer.echo(f"unhealthy: {exc}")
        raise typer.Exit(1) from None
    typer.echo(f"healthy: heartbeat {age}s ago{' (HALTED by kill switch)' if hb.get('halted') else ''}")


@app.command()
def backup(
    config: ConfigOpt = None,
    dest: Annotated[Optional[Path], typer.Option(help="Folder (default: data/backups)")] = None,
    keep: Annotated[int, typer.Option(help="Backups to keep per database")] = 14,
) -> None:
    """Consistent copy of the SQLite databases and risk state, safe while the bot runs."""
    import shutil
    import sqlite3

    cfg = _setup(config)
    out = dest or cfg.storage.data_dir / "backups"
    out.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(tz=timezone.utc).strftime("%Y%m%d_%H%M%S")
    for db in (cfg.storage.ledger_db, cfg.storage.market_db):
        if not db.exists():
            continue
        target = out / f"{db.stem}_{stamp}.sqlite"
        src, dst = sqlite3.connect(db), sqlite3.connect(target)
        try:
            src.backup(dst)  # online backup API: consistent even during writes
        finally:
            src.close()
            dst.close()
        typer.echo(f"{db.name} -> {target}")
        old = sorted(out.glob(f"{db.stem}_*.sqlite"))[:-keep] if keep > 0 else []
        for f in old:
            f.unlink()
    if cfg.storage.risk_state.exists():
        shutil.copy2(cfg.storage.risk_state, out / f"risk_state_{stamp}.json")
        for f in sorted(out.glob("risk_state_*.json"))[:-keep] if keep > 0 else []:
            f.unlink()


@app.command("notify-test")
def notify_test(config: ConfigOpt = None) -> None:
    """Send a test Telegram message using the configured token and chat id."""
    from investbot.notify import TelegramNotifier

    cfg = _setup(config)
    tg = cfg.notifications.telegram
    if not tg.token or not tg.chat_id:
        typer.secho("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must be set (see .env.example)", fg="red", err=True)
        raise typer.Exit(2)
    if not tg.enabled:
        typer.secho("Note: notifications.telegram.enabled is false; the bot will not send alerts", fg="yellow")
    ok = TelegramNotifier(tg.token, tg.chat_id, ["test"]).send("test", "Missatge de prova: les notificacions funcionen.")
    if not ok:
        typer.secho("Sending failed: check the token, the chat id, and that you have written to the bot first", fg="red")
        raise typer.Exit(1)
    typer.secho("Test message sent", fg="green")


@app.command()
def dashboard(
    config: ConfigOpt = None,
    port: Annotated[int, typer.Option(help="Port to listen on")] = 8501,
    address: Annotated[str, typer.Option(help="Interface: 127.0.0.1 locally, 0.0.0.0 inside Docker")] = "127.0.0.1",
) -> None:
    """Start the web dashboard (needs DASHBOARD_PASSWORD and the `dashboard` extra)."""
    import os
    import subprocess
    import sys

    from investbot.config import resolve_config_path
    from investbot.dashboard import auth

    try:
        import streamlit  # noqa: F401
    except ImportError:
        typer.secho('Streamlit is not installed: pip install -e ".[dashboard]"', fg="red", err=True)
        raise typer.Exit(2) from None
    problem = auth.password_problem(auth.configured_password())
    if problem:
        typer.secho(problem, fg="red", err=True)
        raise typer.Exit(2)
    cfg_path = resolve_config_path(config).resolve()
    _setup(cfg_path)  # validate before starting the server
    app_file = Path(__file__).parent / "dashboard" / "app.py"
    env = {**os.environ, "INVESTBOT_CONFIG": str(cfg_path)}
    cmd = [sys.executable, "-m", "streamlit", "run", str(app_file),
           "--server.port", str(port), "--server.address", address, "--server.headless", "true",
           "--browser.gatherUsageStats", "false", "--server.enableXsrfProtection", "true",
           "--client.toolbarMode", "minimal"]
    raise typer.Exit(subprocess.call(cmd, env=env))


if __name__ == "__main__":
    app()
