"""Dependency-free SVG line charts with a hover crosshair, for report.html."""

from __future__ import annotations

import html
import json
import math

import pandas as pd

W, H = 960, 300
M_LEFT, M_RIGHT, M_TOP, M_BOTTOM = 64, 96, 12, 28


def _nice_ticks(lo: float, hi: float, n: int = 5) -> list[float]:
    if hi <= lo:
        hi = lo + 1
    raw = (hi - lo) / n
    mag = 10 ** math.floor(math.log10(raw))
    step = next(m * mag for m in (1, 2, 2.5, 5, 10) if m * mag >= raw)
    start = math.floor(lo / step) * step
    ticks, v = [start], start
    while v < hi - 1e-9:  # the last tick must cover the maximum
        v += step
        ticks.append(round(v, 10))
    return ticks


_CA = str.maketrans(",.", ".,")


def num(v: float, digits: int = 2) -> str:
    """Catalan number format: 1.234,56"""
    return f"{v:,.{digits}f}".translate(_CA)


def _fmt(v: float, kind: str) -> str:
    return f"{num(v, 0)} €" if kind == "eur" else f"{num(v, 1)} %"


def line_chart(
    df: pd.DataFrame,
    series: list[tuple[str, str, str]],  # (column, label, css color var)
    *,
    title: str,
    value_fmt: str,
    chart_id: str,
) -> str:
    cols = [c for c, _, _ in series]
    data = df[cols].dropna(how="all")
    lo = float(data.min().min())
    hi = float(data.max().max())
    if value_fmt == "pct":
        hi = max(hi, 0.0)
    ticks = _nice_ticks(lo, hi)
    lo, hi = ticks[0], ticks[-1]
    pw, ph = W - M_LEFT - M_RIGHT, H - M_TOP - M_BOTTOM
    t0, t1 = data.index[0].value, data.index[-1].value
    span = max(t1 - t0, 1)

    def x(ts: pd.Timestamp) -> float:
        return M_LEFT + (ts.value - t0) / span * pw

    def y(v: float) -> float:
        return M_TOP + (hi - v) / (hi - lo) * ph

    parts = [f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="{html.escape(title)}">']
    for tv in ticks:
        parts.append(f'<line x1="{M_LEFT}" x2="{W - M_RIGHT}" y1="{y(tv):.1f}" y2="{y(tv):.1f}" stroke="var(--grid)" stroke-width="1"/>')
        parts.append(f'<text x="{M_LEFT - 8}" y="{y(tv) + 4:.1f}" text-anchor="end" font-size="11" fill="var(--text-secondary)">{html.escape(_fmt(tv, value_fmt))}</text>')
    # x axis: years for long periods, months for short ones.
    first, last = data.index[0], data.index[-1]
    if (last - first).days > 540:
        marks = [(pd.Timestamp(year=yr, month=1, day=1, tz="UTC"), str(yr)) for yr in range(first.year + 1, last.year + 1)]
    else:
        months = pd.date_range(first.normalize().replace(day=1), last, freq="MS", tz="UTC")
        marks = [(m, m.strftime("%Y-%m")) for m in months if m > first]
    for ts, label in marks:
        parts.append(f'<line x1="{x(ts):.1f}" x2="{x(ts):.1f}" y1="{H - M_BOTTOM}" y2="{H - M_BOTTOM + 4}" stroke="var(--axis)"/>')
        parts.append(f'<text x="{x(ts):.1f}" y="{H - 8}" text-anchor="middle" font-size="11" fill="var(--text-secondary)">{label}</text>')
    parts.append(f'<line x1="{M_LEFT}" x2="{W - M_RIGHT}" y1="{H - M_BOTTOM}" y2="{H - M_BOTTOM}" stroke="var(--axis)"/>')

    # Draw buy & hold first so the strategy line sits on top.
    for col, label, color in reversed(series):
        s = data[col].dropna()
        pts = " ".join(f"{x(t):.1f},{y(v):.1f}" for t, v in s.items())
        parts.append(f'<polyline points="{pts}" fill="none" stroke="var(--{color})" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>')
    # Direct end labels (text in text color, colored mark carries identity).
    ends = sorted(((float(data[c].dropna().iloc[-1]), lbl, color) for c, lbl, color in series), key=lambda e: e[0], reverse=True)
    last_y = -1e9
    for v, lbl, color in ends:
        ly = max(y(v), last_y + 14)
        last_y = ly
        parts.append(f'<circle cx="{W - M_RIGHT}" cy="{y(v):.1f}" r="4" fill="var(--{color})" stroke="var(--surface-1)" stroke-width="2"/>')
        parts.append(f'<text x="{W - M_RIGHT + 8}" y="{ly + 4:.1f}" font-size="11" fill="var(--text-primary)">{html.escape(lbl)}</text>')

    parts.append(f'<line class="xh" x1="0" x2="0" y1="{M_TOP}" y2="{H - M_BOTTOM}" stroke="var(--axis)" stroke-dasharray="3 3" visibility="hidden"/>')
    parts.append(f'<rect class="hit" x="{M_LEFT}" y="{M_TOP}" width="{pw}" height="{ph}" fill="transparent"/>')
    parts.append("</svg>")

    payload = {
        "t": [t.strftime("%Y-%m-%d") for t in data.index],
        "x": [round(x(t), 1) for t in data.index],
        "series": [{"label": lbl, "color": color, "v": [None if pd.isna(v) else round(float(v), 2) for v in data[c]]}
                   for c, lbl, color in series],
        "fmt": value_fmt,
        "w": W,
    }
    legend = "".join(f'<span><i style="background:var(--{c})"></i>{html.escape(l)}</span>' for _, l, c in series)
    return f"""<section class="chart" id="{chart_id}">
<h2>{html.escape(title)}</h2>
<div class="legend">{legend}</div>
{''.join(parts)}
<div class="tip"></div>
<script>(function(){{
const d={json.dumps(payload)};
const root=document.getElementById({json.dumps(chart_id)});
const svg=root.querySelector('svg'), hit=root.querySelector('.hit'), xh=root.querySelector('.xh'), tip=root.querySelector('.tip');
const f=v=>v==null?'–':(d.fmt==='eur'?v.toLocaleString('ca-ES',{{maximumFractionDigits:0}})+' €':v.toLocaleString('ca-ES',{{maximumFractionDigits:1}})+' %');
function show(ev){{
  const r=svg.getBoundingClientRect(); const sx=(ev.clientX-r.left)*d.w/r.width;
  let lo=0,hi=d.x.length-1; while(hi-lo>1){{const m=(lo+hi)>>1; if(d.x[m]<sx) lo=m; else hi=m;}}
  const i=Math.abs(d.x[lo]-sx)<Math.abs(d.x[hi]-sx)?lo:hi;
  xh.setAttribute('x1',d.x[i]); xh.setAttribute('x2',d.x[i]); xh.setAttribute('visibility','visible');
  tip.innerHTML='<b>'+d.t[i]+'</b>'+d.series.map(s=>'<div><span style="display:inline-block;width:8px;height:8px;border-radius:50%;background:var(--'+s.color+');margin-right:6px"></span>'+s.label+': '+f(s.v[i])+'</div>').join('');
  tip.style.display='block';
  const rr=root.getBoundingClientRect(); const px=r.left-rr.left+d.x[i]*r.width/d.w;
  const left=px+12+tip.offsetWidth>root.clientWidth?px-tip.offsetWidth-12:px+12;
  tip.style.left=left+'px'; tip.style.top=(r.top-rr.top+8)+'px';
}}
hit.addEventListener('mousemove',show);
hit.addEventListener('mouseleave',()=>{{tip.style.display='none'; xh.setAttribute('visibility','hidden');}});
}})();</script>
</section>"""
