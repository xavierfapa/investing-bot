"""Backtest report: summary.json, CSV exports and a self-contained report.html."""

from __future__ import annotations

import dataclasses
import html
import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pandas as pd

from investbot.engine.backtest import BacktestResult
from investbot.portfolio.fees import FeeModel
from investbot.reporting import metrics
from investbot.reporting.charts import line_chart, num


def _iso(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")


def build_summary(res: BacktestResult) -> tuple[dict[str, Any], pd.DataFrame]:
    cfg = res.config
    tf = cfg.market.timeframe_minutes
    equity = metrics.with_start(res.equity, res.start_ts, cfg.portfolio.initial_capital)
    bench = metrics.buy_and_hold(
        res.candles, res.start_ts, equity.index, cfg.portfolio.initial_capital,
        FeeModel.from_config(cfg.fees), tf,
    )
    curve = pd.DataFrame({
        "equity": equity,
        "buy_and_hold": bench,
        "drawdown_pct": metrics.drawdown(equity),
        "buy_and_hold_drawdown_pct": metrics.drawdown(bench),
    })
    rec = res.recorder
    summary = {
        "strategy": {"name": cfg.strategy.name, "params": cfg.strategy.params},
        "pairs": cfg.market.pairs,
        "timeframe": cfg.market.timeframe,
        "period": {"start": _iso(res.start_ts), "end": _iso(res.end_ts)},
        "initial_capital": cfg.portfolio.initial_capital,
        "quote_currency": cfg.portfolio.quote_currency,
        "fees": cfg.fees.model_dump(),
        "risk": cfg.risk.model_dump(),
        "strategy_metrics": metrics.curve_metrics(equity, tf),
        "buy_and_hold_metrics": metrics.curve_metrics(bench, tf),
        "trade_metrics": metrics.trade_metrics(rec.trades),
        "fees_paid": res.portfolio.fees_paid,
        "exposure_pct": sum(1 for s in rec.equity_curve if s.positions_value > 0) / max(len(rec.equity_curve), 1) * 100,
        "open_positions_at_end": sorted(res.portfolio.positions),
        "halted_by_kill_switch": res.halted,
        "risk_events": dict(Counter(e.kind.value for e in rec.risk_events)),
        "rejected_orders": len(rec.rejections),
    }
    return summary, curve


def _records(items: list[Any], ts_fields: tuple[str, ...]) -> pd.DataFrame:
    rows = []
    for it in items:
        d = {k: (v.value if hasattr(v, "value") else v) for k, v in dataclasses.asdict(it).items()}
        for f in ts_fields:
            if d.get(f) is not None:
                d[f] = _iso(d[f])
        rows.append(d)
    return pd.DataFrame(rows)


def write_report(res: BacktestResult, out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    summary, curve = build_summary(res)
    rec = res.recorder

    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")
    curve.to_csv(out_dir / "equity.csv", index_label="time")
    _records(rec.trades, ("entry_ts", "exit_ts")).to_csv(out_dir / "trades.csv", index=False)
    _records(rec.fills, ("ts",)).to_csv(out_dir / "fills.csv", index=False)
    _records(rec.risk_events, ("ts",)).to_csv(out_dir / "risk_events.csv", index=False)
    _records(rec.signals, ("ts",)).to_csv(out_dir / "signals.csv", index=False)

    (out_dir / "report.html").write_text(render_html(summary, curve, rec.trades), encoding="utf-8")
    return out_dir / "report.html"


# -- HTML -------------------------------------------------------------------

def _fmt(v: Any, suffix: str = "", digits: int = 2) -> str:
    if v is None:
        return "–"
    if isinstance(v, float):
        return f"{num(v, digits)}{suffix}"
    return f"{v}{suffix}"


def render_html(summary: dict[str, Any], curve: pd.DataFrame, trades: list) -> str:
    s, b, t = summary["strategy_metrics"], summary["buy_and_hold_metrics"], summary["trade_metrics"]
    cur = summary["quote_currency"]
    daily = curve.resample("1D").last().dropna(how="all")

    eq_chart = line_chart(
        daily, [("equity", "Estratègia", "series-1"), ("buy_and_hold", "Buy & hold", "series-2")],
        title=f"Valor de la cartera ({cur})", value_fmt="eur", chart_id="eq",
    )
    dd_chart = line_chart(
        daily, [("drawdown_pct", "Estratègia", "series-1"), ("buy_and_hold_drawdown_pct", "Buy & hold", "series-2")],
        title="Caiguda des del màxim (%)", value_fmt="pct", chart_id="dd",
    )

    rows = [
        ("Rendiment total", _fmt(s["total_return_pct"], " %"), _fmt(b["total_return_pct"], " %")),
        ("Rendiment anualitzat (CAGR)", _fmt(s["cagr_pct"], " %"), _fmt(b["cagr_pct"], " %")),
        ("Caiguda màxima", _fmt(s["max_drawdown_pct"], " %"), _fmt(b["max_drawdown_pct"], " %")),
        ("Caiguda més llarga (dies)", _fmt(s["longest_drawdown_days"]), _fmt(b["longest_drawdown_days"])),
        ("Volatilitat anualitzada", _fmt(s["volatility_ann_pct"], " %"), _fmt(b["volatility_ann_pct"], " %")),
        ("Sharpe", _fmt(s["sharpe"]), _fmt(b["sharpe"])),
        ("Sortino", _fmt(s["sortino"]), _fmt(b["sortino"])),
        (f"Valor final ({cur})", _fmt(s["end_equity"]), _fmt(b["end_equity"])),
    ]
    compare = "".join(f"<tr><th>{html.escape(a)}</th><td>{x}</td><td>{y}</td></tr>" for a, x, y in rows)

    trade_rows = [
        ("Operacions tancades", _fmt(t.get("trades"))),
        ("% guanyadores", _fmt(t.get("win_rate_pct"), " %")),
        ("Profit factor", _fmt(t.get("profit_factor"))),
        ("Resultat mitjà per operació", _fmt(t.get("avg_trade_pct"), " %")),
        ("Guany mitjà / pèrdua mitjana", f"{_fmt(t.get('avg_win_pct'), ' %')} / {_fmt(t.get('avg_loss_pct'), ' %')}"),
        ("Millor / pitjor operació", f"{_fmt(t.get('best_trade_pct'), ' %')} / {_fmt(t.get('worst_trade_pct'), ' %')}"),
        ("Durada mitjana (hores)", _fmt(t.get("avg_holding_hours"), digits=1)),
        ("Sortides", html.escape(", ".join(f"{k}: {v}" for k, v in (t.get("exits_by_reason") or {}).items()) or "–")),
        (f"Comissions pagades ({cur})", _fmt(summary["fees_paid"])),
        ("Temps invertit", _fmt(summary["exposure_pct"], " %", 1)),
        ("Esdeveniments de risc", html.escape(", ".join(f"{k}: {v}" for k, v in summary["risk_events"].items()) or "–")),
        ("Aturat pel kill switch", "sí" if summary["halted_by_kill_switch"] else "no"),
    ]
    trade_tbl = "".join(f"<tr><th>{html.escape(a)}</th><td>{v}</td></tr>" for a, v in trade_rows)

    last = sorted(trades, key=lambda x: x.exit_ts, reverse=True)[:50]
    tr_html = "".join(
        f"<tr><td>{_iso(x.entry_ts)}</td><td>{_iso(x.exit_ts)}</td><td>{html.escape(x.pair)}</td>"
        f"<td>{html.escape(x.strategy)}</td><td class=n>{num(x.entry_price)}</td><td class=n>{num(x.exit_price)}</td>"
        f"<td class=n>{num(x.pnl)}</td><td class=n>{num(x.pnl_pct)} %</td><td>{html.escape(x.exit_reason)}</td></tr>"
        for x in last
    )
    params = ", ".join(f"{k}={v}" for k, v in summary["strategy"]["params"].items())
    r = summary["risk"]

    return f"""<!DOCTYPE html>
<html lang="ca"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Backtest {html.escape(summary['strategy']['name'])}</title>
<style>
.viz-root {{ color-scheme: light; --surface-1:#ffffff; --surface-2:#f5f5f4; --text-primary:#191919; --text-secondary:#666666;
  --grid:#e6e6e6; --axis:#bdbdbd; --series-1:#257de0; --series-2:#f47230; }}
@media (prefers-color-scheme: dark) {{ :root:where(:not([data-theme="light"])) .viz-root {{ color-scheme: dark;
  --surface-1:#191919; --surface-2:#222222; --text-primary:#efefef; --text-secondary:#9c9c9c; --grid:#2e2e2e; --axis:#555555;
  --series-1:#338ced; --series-2:#e76624; }} }}
:root[data-theme="dark"] .viz-root {{ color-scheme: dark; --surface-1:#191919; --surface-2:#222222; --text-primary:#efefef;
  --text-secondary:#9c9c9c; --grid:#2e2e2e; --axis:#555555; --series-1:#338ced; --series-2:#e76624; }}
body {{ margin:0; }}
.viz-root {{ background:var(--surface-1); color:var(--text-primary); font:14px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif;
  padding:24px; min-height:100vh; box-sizing:border-box; }}
main {{ max-width:1000px; margin:0 auto; }}
h1 {{ font-size:22px; margin:0 0 4px; }} h2 {{ font-size:16px; margin:28px 0 8px; }}
.sub {{ color:var(--text-secondary); margin:0 0 16px; }}
.note {{ color:var(--text-secondary); font-size:12px; }}
table {{ border-collapse:collapse; width:100%; font-variant-numeric:tabular-nums; }}
th, td {{ text-align:left; padding:6px 8px; border-bottom:1px solid var(--grid); }}
td.n, .cmp td {{ text-align:right; }}
.cmp thead th {{ text-align:right; color:var(--text-secondary); font-weight:500; }}
.cmp thead th:first-child {{ text-align:left; }}
.grid2 {{ display:grid; grid-template-columns:1fr 1fr; gap:24px; }}
@media (max-width:760px) {{ .grid2 {{ grid-template-columns:1fr; }} }}
.chart {{ position:relative; margin-top:8px; }}
.chart svg {{ width:100%; height:auto; display:block; }}
.legend {{ display:flex; gap:16px; font-size:12px; color:var(--text-secondary); margin:4px 0; }}
.legend i {{ display:inline-block; width:14px; height:2px; vertical-align:middle; margin-right:6px; }}
.tip {{ position:absolute; pointer-events:none; background:var(--surface-2); border:1px solid var(--grid); border-radius:6px;
  padding:6px 8px; font-size:12px; white-space:nowrap; display:none; box-shadow:0 2px 8px rgba(0,0,0,.12); }}
.scroll {{ overflow-x:auto; }}
</style></head>
<body><div class="viz-root"><main>
<h1>Backtest · {html.escape(summary['strategy']['name'])} ({html.escape(params)})</h1>
<p class="sub">{html.escape(', '.join(summary['pairs']))} · espelmes {html.escape(summary['timeframe'])} ·
{summary['period']['start']} → {summary['period']['end']} UTC · capital inicial {num(summary['initial_capital'], 0)} {cur}</p>
<p class="note">Risc: {r['max_position_pct']} % per operació, stop-loss {r['stop_loss_pct']} %, límit diari {r['daily_loss_limit_pct']} %,
drawdown màxim {r['max_drawdown_pct']} %. Comissió taker {summary['fees']['taker_pct']} % + lliscament {summary['fees']['slippage_bps']} pb.
Buy & hold: mateix capital repartit a parts iguals entre els parells, comprat a l'inici amb les mateixes comissions.
Simulació amb dades històriques: no garanteix resultats futurs.</p>

{eq_chart}
{dd_chart}

<div class="grid2">
<section><h2>Estratègia vs buy & hold</h2>
<table class="cmp"><thead><tr><th></th><th>Estratègia</th><th>Buy & hold</th></tr></thead><tbody>{compare}</tbody></table></section>
<section><h2>Operacions</h2><table>{trade_tbl}</table></section>
</div>

<h2>Últimes operacions tancades</h2>
<div class="scroll"><table><thead><tr><th>Entrada</th><th>Sortida</th><th>Parell</th><th>Estratègia</th>
<th class=n>Preu entrada</th><th class=n>Preu sortida</th><th class=n>PnL ({cur})</th><th class=n>PnL %</th><th>Motiu</th></tr></thead>
<tbody>{tr_html or '<tr><td colspan=9>Cap operació</td></tr>'}</tbody></table></div>
<p class="note">Dades completes: summary.json, equity.csv, trades.csv, fills.csv, risk_events.csv i signals.csv a la mateixa carpeta.
El preu d'entrada inclou la comissió de compra.</p>
</main></div></body></html>
"""
