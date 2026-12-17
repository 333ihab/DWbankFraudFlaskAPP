"""Plotly chart builders using a shared dark-blue theme.

Charts are returned as HTML fragments. plotly.js itself is served once by
the app (see /vendor/plotly.min.js in app.py), so it works offline.

Mark specs: 2px lines with a ~8% area wash, bars capped at ~22px with 4px
rounded data-ends, solid hairline gridlines, text in grey/black text inks,
crosshair + unified tooltip on time series, per-bar tooltips on bars.
"""
import pandas as pd
import plotly.graph_objects as go
import plotly.io as pio

INK = "#1e40af"            # data marks (dark blue)
INK_MUTED = "#7d93b5"      # de-emphasised marks (blue-grey, >= 3:1 on white)
TEXT_PRIMARY = "#0f1b2d"   # value labels, category ticks
TEXT_SECONDARY = "#5a6a82" # axis ticks, labels
GRID = "#e4eaf3"
SURFACE = "#ffffff"
AREA_WASH = "rgba(30,64,175,0.10)"
FONT = "Inter, Segoe UI, Arial, sans-serif"

PLOTLY_CONFIG = {"displaylogo": False, "responsive": True,
                 "modeBarButtonsToRemove": ["select2d", "lasso2d", "autoScale2d"]}

pio.templates["portal_blue"] = go.layout.Template(
    layout=go.Layout(
        font=dict(family=FONT, color=TEXT_SECONDARY, size=12),
        paper_bgcolor=SURFACE,
        plot_bgcolor=SURFACE,
        colorway=[INK],
        xaxis=dict(showgrid=False, linecolor=GRID, linewidth=1, ticks="",
                   zeroline=False, automargin=True),
        yaxis=dict(gridcolor=GRID, gridwidth=1, zeroline=False, linecolor=GRID,
                   ticks="", automargin=True),
        margin=dict(l=8, r=16, t=8, b=8),
        hoverlabel=dict(bgcolor=SURFACE, bordercolor=GRID,
                        font=dict(family=FONT, color=TEXT_PRIMARY, size=12)),
        showlegend=False,
    )
)
pio.templates.default = "portal_blue"


def to_html(fig, div_id=None):
    """Render a figure as an embeddable <div> without bundling plotly.js."""
    return fig.to_html(full_html=False, include_plotlyjs=False, config=PLOTLY_CONFIG,
                       div_id=div_id)


def compact_number(value):
    """Three significant figures: 133,712 -> 134K, 5,456,073 -> 5.46M, 812 -> 812."""
    if value is None or pd.isna(value):
        return "-"
    value = float(value)
    units = ((1e9, "B"), (1e6, "M"), (1e3, "K"))
    for i, (limit, suffix) in enumerate(units):
        if abs(value) >= limit:
            scaled = value / limit
            if i > 0 and round(abs(scaled)) >= 1000:   # 999,999 -> 1.00M, not 1000K
                limit, suffix = units[i - 1]
                scaled = value / limit
            decimals = 0 if abs(scaled) >= 100 else 1 if abs(scaled) >= 10 else 2
            return f"{scaled:,.{decimals}f}{suffix}"
    return f"{value:,.0f}"


def _value_axis(values, **extra):
    """Axis ticks: SI-compact for large values, plain numbers below 1,000.

    Plotly's '~s' format writes 0.5 as '500m', which reads wrongly for small
    counts (a handful of cases per day) and for rates (0.5 %). Small whole
    counts get whole-number steps.
    """
    v = pd.to_numeric(pd.Series(values), errors="coerce").dropna()
    axis = dict(tickformat="~s", rangemode="tozero", **extra)
    if not v.empty and v.max() < 10 and (v == v.round()).all():
        axis.update(tickformat="d", tick0=0, dtick=1)
    elif not v.empty and v.max() < 1000:
        axis.update(tickformat="~g")
    return axis


# --------------------------------------------------------------------------
# Dashboard charts
# --------------------------------------------------------------------------
PERIOD_FORMATS = {"date": ("%d %b %Y", "%d %b"), "year_month": ("%b %Y", "%b %Y"),
                  "year": ("%Y", "%Y")}   # grain -> (hover format, tick format)


def time_series_chart(df, y, value_label, grain, value_format=",.0f", height=280,
                      value_suffix=""):
    """Single-series line + area wash over time, with a labelled end point.

    df must contain a datetime 'period' column. grain: 'date', 'year_month'
    or 'year'. value_suffix (e.g. '%') is added to the tooltip, the end
    label and the axis ticks.
    """
    x = df["period"]
    values = df[y]
    hover_fmt, tick_fmt = PERIOD_FORMATS[grain]
    last = values.iloc[-1]
    end_label = (f"{last:{value_format}}" if value_suffix and pd.notna(last)
                 else compact_number(last)) + (value_suffix if pd.notna(last) else "")

    fig = go.Figure()
    fig.add_trace(go.Scatter(
        x=x, y=values, mode="lines+markers" if grain == "year" else "lines", name=value_label,
        line=dict(color=INK, width=2, shape="linear"),
        marker=dict(size=6, color=INK),
        fill="tozeroy", fillcolor=AREA_WASH,
        hovertemplate=f"<b>%{{y:{value_format}}}{value_suffix}</b>  {value_label}<extra></extra>",
    ))
    # End point: dot with a surface ring + one direct label (the latest value).
    fig.add_trace(go.Scatter(
        x=[x.iloc[-1]], y=[last], mode="markers+text",
        marker=dict(size=9, color=INK, line=dict(color=SURFACE, width=2)),
        text=[end_label], textposition="top left",
        textfont=dict(color=TEXT_PRIMARY, size=12), hoverinfo="skip", cliponaxis=False,
    ))
    xaxis = dict(hoverformat=hover_fmt, showspikes=True, spikemode="across",
                 spikethickness=1, spikecolor=TEXT_SECONDARY, spikedash="solid",
                 spikesnap="data", tickformat=tick_fmt, ticklabelstandoff=10)
    if grain == "year":
        xaxis["dtick"] = "M12"
    fig.update_layout(
        height=height, hovermode="x unified", xaxis=xaxis,
        yaxis=_value_axis(values, nticks=6, ticksuffix=value_suffix),
        margin=dict(l=48, r=28, t=24, b=36),
    )
    return to_html(fig)


def ranked_bar_chart(df, label_col, value_col, value_label, hover_lines, customdata_cols,
                     row_height=44, selected_col="selected"):
    """Ranked horizontal bars, largest on top.

    Rows whose `selected_col` is False are drawn muted, the rest in ink
    (emphasis, not identity). Each bar carries one end label (its value);
    `hover_lines` are extra tooltip lines that may use %{customdata[i]}
    for the columns in `customdata_cols`.
    """
    df = df.iloc[::-1]  # Plotly draws bottom-up; keep the largest on top
    selected = df[selected_col] if selected_col in df.columns else [True] * len(df)
    colors = [INK if sel else INK_MUTED for sel in selected]
    customdata = list(zip(*(df[c].fillna(0) for c in customdata_cols))) if customdata_cols else None
    fig = go.Figure(go.Bar(
        x=df[value_col], y=df[label_col], orientation="h",
        marker=dict(color=colors, cornerradius=4, line=dict(width=0)),
        text=[f"{v:,.0f}" for v in df[value_col]], textposition="outside",
        textfont=dict(color=TEXT_PRIMARY, size=12), cliponaxis=False,
        customdata=customdata,
        hovertemplate="<br>".join([f"<b>%{{x:,.0f}}</b> {value_label}", "%{y}"]
                                  + list(hover_lines))
                      + "<extra></extra>",
    ))
    n = len(df)
    fig.update_layout(
        height=max(160, row_height * n + 40), bargap=0.5 if row_height >= 40 else 0.35,
        xaxis=_value_axis(df[value_col], showgrid=True, gridcolor=GRID, nticks=5,
                          automargin=True),
        yaxis=dict(showgrid=False, tickfont=dict(color=TEXT_PRIMARY, size=12), automargin=True,
                   ticksuffix="  ", type="category"),
        margin=dict(l=110, r=56, t=8, b=32),
        hovermode="closest",
    )
    return to_html(fig)


def channel_bar_chart(df, value_col="fraud_transactions", value_label="Fraudulent transactions"):
    """Fraudulent transactions per channel (dashboard)."""
    df = df.assign(fraud_share_pct=df["fraud_share"].fillna(0) * 100,
                   fraud_rate_pct=df["fraud_rate"].fillna(0) * 100)
    return ranked_bar_chart(
        df, "channel", value_col, value_label,
        hover_lines=["Share of fraud: %{customdata[0]:.1f}%",
                     "Fraud rate: %{customdata[1]:.2f}% of %{customdata[3]:,.0f}",
                     "Fraud amount: %{customdata[2]:,.2f}"],
        customdata_cols=["fraud_share_pct", "fraud_rate_pct", "fraud_amount", "transactions"],
    )


def case_bar_chart(df, label_col, row_height=44, extra_hover=None, extra_cols=None):
    """Fraud cases per group (fraud-case page): count, share, amount, avg days."""
    df = df.assign(case_share_pct=df["case_share"].fillna(0) * 100)
    cols = ["case_share_pct", "case_amount", "avg_days_to_detection"] + list(extra_cols or [])
    lines = ["Share of cases: %{customdata[0]:.1f}%",
             "Case amount: %{customdata[1]:,.2f}",
             "Avg days to detection: %{customdata[2]:.1f}"] + list(extra_hover or [])
    return ranked_bar_chart(df, label_col, "cases", "fraud cases", lines, cols,
                            row_height=row_height)


def year_bar_chart(df, value_col="case_amount", value_label="case amount",
                   value_format=",.2f"):
    """One vertical bar per year, each labelled with its value (few bars)."""
    years = df["year"].astype(int).astype(str)
    fig = go.Figure(go.Bar(
        x=years, y=df[value_col],
        marker=dict(color=INK, cornerradius=4, line=dict(width=0)),
        text=[compact_number(v) for v in df[value_col]], textposition="outside",
        textfont=dict(color=TEXT_PRIMARY, size=12), cliponaxis=False,
        customdata=list(zip(df["cases"])),
        hovertemplate=(f"<b>%{{y:{value_format}}}</b> {value_label}<br>%{{x}}<br>"
                       "%{customdata[0]:,.0f} fraud cases<extra></extra>"),
    ))
    fig.update_layout(
        height=280, bargap=0.55,
        xaxis=dict(type="category", tickfont=dict(color=TEXT_PRIMARY, size=12),
                   ticklabelstandoff=6),
        yaxis=_value_axis(df[value_col], nticks=6),
        margin=dict(l=48, r=28, t=24, b=36),
        hovermode="closest",
    )
    return to_html(fig)


def sequence_bar_chart(labels, values, value_label, hover_text=None, height=240,
                       highlight=None):
    """Vertical bars in a fixed order (e.g. steps of a run, runs over time).

    `values` are seconds; the axis shows seconds and each tooltip names the
    item. `highlight` (a label) is drawn in ink, the rest muted; without it
    every bar is ink.
    """
    labels = [str(l) for l in labels]
    colors = [INK if highlight is None or l == str(highlight) else INK_MUTED for l in labels]
    fig = go.Figure(go.Bar(
        x=labels, y=list(values),
        marker=dict(color=colors, cornerradius=3, line=dict(width=0)),
        hovertext=hover_text, cliponaxis=False,
        hovertemplate=(f"<b>%{{y:,.1f}} s</b> {value_label}<br>"
                       + ("%{hovertext}" if hover_text is not None else "%{x}")
                       + "<extra></extra>"),
    ))
    fig.update_layout(
        height=height, bargap=0.35,
        xaxis=dict(type="category", tickfont=dict(size=11), ticklabelstandoff=6,
                   nticks=16),
        yaxis=_value_axis(values, nticks=5, ticksuffix=" s"),
        margin=dict(l=48, r=16, t=16, b=36),
        hovermode="closest",
    )
    return to_html(fig)
