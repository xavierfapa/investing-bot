"""investbot dashboard (Streamlit). Run with `investbot dashboard`.

Read-only view of the paper account: status, equity vs buy & hold, drawdown,
metrics, open positions, trade history, risk events, signals and backtests.
"""

from __future__ import annotations

import altair as alt
import pandas as pd
import streamlit as st
import streamlit.components.v1 as components

from investbot.config import load_config
from investbot.dashboard import auth
from investbot.dashboard.data import BotStatus, DashboardData, backtest_reports, load, report_html

st.set_page_config(page_title="investbot · paper trading", page_icon="📈", layout="wide",
                   initial_sidebar_state="collapsed")

# Validated categorical slots 1-2 (blue, orange), light and dark steps.
SERIES = {
    "light": {"Estratègia": "#257de0", "Buy & hold": "#f47230"},
    "dark": {"Estratègia": "#338ced", "Buy & hold": "#e76624"},
}
STATUS = {
    BotStatus.RUNNING: ("Actiu", ":material/check_circle:", "green"),
    BotStatus.DAILY_BLOCKED: ("Límit diari: sense noves entrades fins demà", ":material/pause_circle:", "orange"),
    BotStatus.HALTED: ("ATURAT pel kill switch: cal reactivar-lo", ":material/block:", "red"),
    BotStatus.STALE: ("Sense senyal de vida recent", ":material/warning:", "red"),
    BotStatus.NO_DATA: ("Encara no hi ha dades", ":material/hourglass_empty:", "gray"),
}
EXIT_LABELS = {"stop_loss": "Stop-loss", "kill_switch": "Kill switch"}
EVENT_LABELS = {
    "stop_loss": "Stop-loss",
    "entry_rejected": "Entrada rebutjada",
    "daily_limit_hit": "Límit diari assolit",
    "daily_limit_reset": "Límit diari reiniciat",
    "kill_switch": "Kill switch",
    "reactivated": "Reactivació manual",
}


@st.cache_resource
def get_config():
    return load_config()


# -- password gate -----------------------------------------------------------

def require_login() -> None:
    expected = auth.configured_password()
    problem = auth.password_problem(expected)
    if problem:
        st.error(problem, icon=":material/lock:")
        st.stop()
    if st.session_state.get("authenticated"):
        return
    st.title("investbot · paper trading")
    with st.form("login"):
        pw = st.text_input("Contrasenya", type="password")
        if st.form_submit_button("Entra", type="primary"):
            if auth.check(pw, expected):
                st.session_state.authenticated = True
                st.rerun()
            st.error("Contrasenya incorrecta.")
    st.stop()


# -- formatting --------------------------------------------------------------

def eur(v: float | None, signed: bool = False) -> str:
    if v is None:
        return "–"
    s = f"{v:+,.2f}" if signed else f"{v:,.2f}"
    return s.translate(str.maketrans(",.", ".,")) + " €"


def pct(v: float | None, signed: bool = True) -> str:
    if v is None:
        return "–"
    s = f"{v:+,.2f}" if signed else f"{v:,.2f}"
    return s.translate(str.maketrans(",.", ".,")) + " %"


def ago(seconds: int | None) -> str:
    if seconds is None:
        return "mai"
    if seconds < 120:
        return f"fa {seconds} s"
    if seconds < 7200:
        return f"fa {seconds // 60} min"
    return f"fa {seconds // 3600} h"


def theme() -> str:
    try:
        return "dark" if st.context.theme.type == "dark" else "light"
    except Exception:
        return "light"


# -- charts -------------------------------------------------------------------

def line_chart(wide: pd.DataFrame, y_title: str, value_format: str) -> alt.Chart:
    """Two-series line chart with legend, hover crosshair and tooltip."""
    colors = SERIES[theme()]
    series = [c for c in colors if c in wide.columns]
    wide = wide[series].reset_index().rename(columns={"index": "Data", "time": "Data"})
    wide.columns = ["Data", *series]
    long = wide.melt("Data", var_name="Sèrie", value_name="Valor").dropna()

    color = alt.Color(
        "Sèrie:N",
        scale=alt.Scale(domain=series, range=[colors[s] for s in series]),
        legend=alt.Legend(orient="top", title=None),
    )
    span_days = (wide["Data"].max() - wide["Data"].min()).days
    x_format = "%d/%m" if span_days <= 200 else "%m/%Y"  # numeric dates: no English month names
    base = alt.Chart(long).encode(x=alt.X("Data:T", title=None, axis=alt.Axis(format=x_format, labelOverlap=True)))
    lines = base.mark_line(strokeWidth=2, interpolate="linear").encode(
        y=alt.Y("Valor:Q", title=y_title, scale=alt.Scale(zero=False), axis=alt.Axis(format=".0f")), color=color
    )
    hover = alt.selection_point(nearest=True, on="pointerover", fields=["Data"], empty=False)
    rule = (
        alt.Chart(wide)
        .mark_rule(strokeDash=[3, 3], color="gray")
        .encode(
            x="Data:T",
            opacity=alt.condition(hover, alt.value(0.6), alt.value(0)),
            tooltip=[alt.Tooltip("Data:T", format="%Y-%m-%d %H:%M")]
            + [alt.Tooltip(f"{s}:Q", format=value_format) for s in series],
        )
        .add_params(hover)
    )
    points = lines.mark_point(filled=True, size=60).encode(
        opacity=alt.condition(hover, alt.value(1), alt.value(0))
    )
    return (lines + rule + points).properties(height=320)


# -- sections -------------------------------------------------------------------

def header(d: DashboardData) -> None:
    label, icon, color = STATUS[d.status]
    hb = d.heartbeat
    st.title("investbot · paper trading")
    st.badge(label, icon=icon, color=color)
    parts = [f"Estratègia **{hb.get('strategy', '–')}**", f"últim senyal de vida {ago(d.heartbeat_age_s)}"]
    if hb.get("last_candle_close"):
        parts.append(f"última espelma {pd.Timestamp(hb['last_candle_close'], unit='s', tz='UTC'):%Y-%m-%d %H:%M} UTC")
    if d.account:
        parts.append(f"compte des de {pd.Timestamp(d.account['created_ts'], unit='s', tz='UTC'):%Y-%m-%d}")
    st.caption(" · ".join(parts) + " · dades simulades (paper trading), sense ordres reals")


def kpis(d: DashboardData) -> None:
    acc, pf, sm, tm = d.account, d.portfolio, d.strategy_metrics, d.trade_metrics
    equity = float(d.equity.iloc[-1]) if d.equity is not None and len(d.equity) else acc["initial_capital"]
    ret = (equity / acc["initial_capital"] - 1) * 100
    bh = d.benchmark_metrics.get("total_return_pct")
    top = st.columns(3)
    top[0].metric("Valor de la cartera", eur(equity), pct(ret), border=True)
    top[1].metric("Buy & hold (mateix període)", pct(bh) if bh is not None else "–",
                  help="Mateix capital repartit a parts iguals entre els parells des de la creació del compte, "
                       "amb les mateixes comissions",
                  border=True)
    top[2].metric("Caiguda màxima", pct(sm.get("max_drawdown_pct"), signed=False) if sm else "–", border=True)
    bottom = st.columns(3)
    bottom[0].metric("PnL realitzat", eur(pf.realized_pnl, signed=True),
                     f"comissions {eur(pf.fees_paid)}", delta_color="off", delta_arrow="off", border=True)
    bottom[1].metric("PnL no realitzat", eur(d.unrealized_pnl, signed=True),
                     f"{len(pf.positions)} {'posició oberta' if len(pf.positions) == 1 else 'posicions obertes'}", delta_color="off", delta_arrow="off", border=True)
    trades = tm.get("trades", 0)
    win = f"{tm['win_rate_pct']:.0f} % guanyadores" if trades else None
    bottom[2].metric("Operacions tancades", str(trades), win, delta_color="off", delta_arrow="off", border=True)


def charts(d: DashboardData) -> None:
    if d.equity is None or len(d.equity) < 2:
        st.info("El gràfic apareixerà quan el bot hagi processat la primera espelma.", icon=":material/info:")
        return
    wide = pd.DataFrame({"Estratègia": d.equity})
    if d.benchmark is not None:
        wide["Buy & hold"] = d.benchmark
    left, right = st.columns(2)
    with left:
        st.subheader("Valor de la cartera (€)")
        st.altair_chart(line_chart(wide, "€", ".2f"), use_container_width=True)
    with right:
        st.subheader("Caiguda des del màxim (%)")
        dd = wide.apply(lambda s: (s / s.cummax() - 1) * 100)
        st.altair_chart(line_chart(dd, "%", ".2f"), use_container_width=True)


def positions_tab(d: DashboardData) -> None:
    if d.positions.empty:
        st.write("Cap posició oberta.")
        return
    st.dataframe(
        d.positions,
        hide_index=True,
        use_container_width=True,
        column_config={
            "pair": "Parell", "strategy": "Estratègia",
            "opened": st.column_config.DatetimeColumn("Oberta", format="YYYY-MM-DD HH:mm"),
            "quantity": st.column_config.NumberColumn("Quantitat", format="%.8f"),
            "entry_price": st.column_config.NumberColumn("Preu d'entrada", format="%.2f €",
                                                         help="Inclou la comissió de compra"),
            "price": st.column_config.NumberColumn("Preu actual", format="%.2f €"),
            "value": st.column_config.NumberColumn("Valor", format="%.2f €"),
            "unrealized_pnl": st.column_config.NumberColumn("PnL", format="%+.2f €"),
            "unrealized_pct": st.column_config.NumberColumn("PnL %", format="%+.2f %%"),
            "stop": st.column_config.NumberColumn("Stop-loss", format="%.2f €"),
            "to_stop_pct": st.column_config.NumberColumn("Distància a l'stop", format="%+.2f %%"),
        },
    )


def trades_tab(d: DashboardData) -> None:
    t = d.trades
    if t.empty:
        st.write("Encara no hi ha operacions tancades.")
        return
    c1, c2 = st.columns(2)
    pairs = c1.multiselect("Parell", sorted(t["pair"].unique()), placeholder="Tots")
    strategies = c2.multiselect("Estratègia", sorted(t["strategy"].unique()), placeholder="Totes")
    if pairs:
        t = t[t["pair"].isin(pairs)]
    if strategies:
        t = t[t["strategy"].isin(strategies)]
    view = t.assign(exit_reason=t["exit_reason"].map(lambda r: EXIT_LABELS.get(r, f"Senyal: {r}")))
    view = view[["exit_ts", "entry_ts", "pair", "strategy", "quantity", "entry_price", "exit_price",
                 "fees", "pnl", "pnl_pct", "exit_reason"]]
    st.dataframe(
        view,
        hide_index=True,
        use_container_width=True,
        column_config={
            "exit_ts": st.column_config.DatetimeColumn("Sortida", format="YYYY-MM-DD HH:mm"),
            "entry_ts": st.column_config.DatetimeColumn("Entrada", format="YYYY-MM-DD HH:mm"),
            "pair": "Parell", "strategy": "Estratègia",
            "quantity": st.column_config.NumberColumn("Quantitat", format="%.8f"),
            "entry_price": st.column_config.NumberColumn("Preu entrada", format="%.2f €"),
            "exit_price": st.column_config.NumberColumn("Preu sortida", format="%.2f €"),
            "fees": st.column_config.NumberColumn("Comissions", format="%.2f €"),
            "pnl": st.column_config.NumberColumn("PnL", format="%+.2f €"),
            "pnl_pct": st.column_config.NumberColumn("PnL %", format="%+.2f %%"),
            "exit_reason": "Motiu de sortida",
        },
    )
    st.caption(f"{len(view)} operacions · PnL total {eur(view['pnl'].sum(), signed=True)} · "
               f"comissions {eur(view['fees'].sum())}")
    st.download_button("Descarrega CSV", t.to_csv(index=False).encode("utf-8"), "operacions.csv", "text/csv",
                       icon=":material/download:")


def metrics_tab(d: DashboardData) -> None:
    sm, bm, tm = d.strategy_metrics, d.benchmark_metrics, d.trade_metrics
    if not sm:
        st.write("Les mètriques apareixeran quan hi hagi prou historial.")
        return
    rows = [
        ("Rendiment total", pct(sm.get("total_return_pct")), pct(bm.get("total_return_pct"))),
        ("Rendiment anualitzat (CAGR)", pct(sm.get("cagr_pct")), pct(bm.get("cagr_pct"))),
        ("Caiguda màxima", pct(sm.get("max_drawdown_pct"), False), pct(bm.get("max_drawdown_pct"), False)),
        ("Volatilitat anualitzada", pct(sm.get("volatility_ann_pct"), False), pct(bm.get("volatility_ann_pct"), False)),
        ("Sharpe", f"{sm['sharpe']:.2f}" if sm.get("sharpe") is not None else "–",
         f"{bm['sharpe']:.2f}" if bm.get("sharpe") is not None else "–"),
    ]
    left, right = st.columns(2)
    with left:
        st.subheader("Estratègia vs buy & hold")
        st.dataframe(pd.DataFrame(rows, columns=["", "Estratègia", "Buy & hold"]), hide_index=True,
                     use_container_width=True)
        if sm.get("years", 0) < 0.25:
            st.caption("Amb menys de 3 mesos d'historial, el rendiment anualitzat i el Sharpe són poc fiables.")
    with right:
        st.subheader("Operacions")
        if not tm.get("trades"):
            st.write("Encara no n'hi ha.")
            return
        pf = tm.get("profit_factor")
        trows = [
            ("Operacions tancades", str(tm["trades"])),
            ("% guanyadores", pct(tm["win_rate_pct"], False)),
            ("Profit factor", f"{pf:.2f}" if pf is not None else "–"),
            ("Resultat mitjà", pct(tm["avg_trade_pct"])),
            ("Millor / pitjor", f"{pct(tm['best_trade_pct'])} / {pct(tm['worst_trade_pct'])}"),
            ("Comissions pagades", eur(d.portfolio.fees_paid)),
            ("Sortides", ", ".join(f"{EXIT_LABELS.get(k, 'Senyal')}: {v}" for k, v in tm["exits_by_reason"].items())),
        ]
        st.dataframe(pd.DataFrame(trows, columns=["", "Valor"]), hide_index=True, use_container_width=True)


def risk_tab(d: DashboardData) -> None:
    st.subheader("Esdeveniments de risc")
    if d.risk_events.empty:
        st.write("Cap esdeveniment.")
    else:
        events = d.risk_events.head(200).assign(kind=lambda df: df["kind"].map(lambda k: EVENT_LABELS.get(k, k)))
        st.dataframe(events, hide_index=True, use_container_width=True, column_config={
            "ts": st.column_config.DatetimeColumn("Data", format="YYYY-MM-DD HH:mm"),
            "kind": "Tipus", "pair": "Parell", "detail": "Detall"})
    st.subheader("Senyals de l'estratègia")
    if d.signals.empty:
        st.write("Cap senyal encara.")
    else:
        st.dataframe(d.signals.head(200), hide_index=True, use_container_width=True, column_config={
            "ts": st.column_config.DatetimeColumn("Data", format="YYYY-MM-DD HH:mm"),
            "pair": "Parell", "strategy": "Estratègia", "action": "Acció", "reason": "Motiu"})
    if not d.rejections.empty:
        st.subheader("Ordres rebutjades")
        st.dataframe(d.rejections.head(100), hide_index=True, use_container_width=True, column_config={
            "ts": st.column_config.DatetimeColumn("Data", format="YYYY-MM-DD HH:mm"),
            "pair": "Parell", "side": "Costat", "strategy": "Estratègia", "reason": "Motiu"})


def sessions_tab(d: DashboardData) -> None:
    if d.sessions.empty:
        st.write("Cap sessió.")
        return
    st.dataframe(d.sessions, hide_index=True, use_container_width=True, column_config={
        "id": "Sessió",
        "started_ts": st.column_config.DatetimeColumn("Inici", format="YYYY-MM-DD HH:mm"),
        "stopped_ts": st.column_config.DatetimeColumn("Aturada", format="YYYY-MM-DD HH:mm"),
        "strategy": "Estratègia", "params": "Paràmetres", "stop_reason": "Motiu de l'aturada"})


def backtests_tab(cfg) -> None:
    reports = backtest_reports(cfg)
    if reports.empty:
        st.write("Cap backtest encara. Executa `investbot backtest` i apareixerà aquí.")
        return
    st.dataframe(reports.drop(columns=["path"]), hide_index=True, use_container_width=True, column_config={
        "report": "Informe", "strategy": "Estratègia", "params": "Paràmetres", "period": "Període",
        "return_pct": st.column_config.NumberColumn("Rendiment", format="%+.2f %%"),
        "bh_return_pct": st.column_config.NumberColumn("Buy & hold", format="%+.2f %%"),
        "max_dd_pct": st.column_config.NumberColumn("Caiguda màx.", format="%.2f %%"),
        "sharpe": st.column_config.NumberColumn("Sharpe", format="%.2f"),
        "trades": "Operacions"})
    choice = st.selectbox("Obre un informe", reports["report"], index=None, placeholder="Tria un backtest")
    if choice:
        html = report_html(cfg, choice)
        if html:
            components.html(html, height=1600, scrolling=True)


# -- page -------------------------------------------------------------------------

def main() -> None:
    require_login()
    cfg = get_config()
    with st.sidebar:
        st.caption(f"Parells: {', '.join(cfg.market.pairs)} · espelmes {cfg.market.timeframe}")
        st.caption("Les dades s'actualitzen cada minut.")
        if st.button("Tanca la sessió", icon=":material/logout:"):
            st.session_state.authenticated = False
            st.rerun()

    @st.fragment(run_every="60s")
    def live_view() -> None:
        d = load(cfg)
        header(d)
        if d.status is BotStatus.NO_DATA:
            st.info("El bot de paper trading encara no ha arrencat (`investbot paper`).", icon=":material/info:")
            return
        kpis(d)
        charts(d)
        tabs = st.tabs(["Posicions obertes", "Historial d'operacions", "Mètriques", "Risc i senyals", "Sessions"])
        with tabs[0]:
            positions_tab(d)
        with tabs[1]:
            trades_tab(d)
        with tabs[2]:
            metrics_tab(d)
        with tabs[3]:
            risk_tab(d)
        with tabs[4]:
            sessions_tab(d)

    live_view()
    with st.expander("Backtests", icon=":material/history:"):
        backtests_tab(cfg)


main()
