"""Chart generator for AdPulse WhatsApp ads-analytics bot (headless Agg backend)."""
from __future__ import annotations

import os
import re
import tempfile
from typing import Any

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.ticker import FuncFormatter

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MONEY_COL_RE = re.compile(r"(spend|amount|cost|budget|cpc|cpa|cpm|revenue|price)", re.I)
PCT_COL_RE = re.compile(r"(ctr|rate|pct|percent|share)", re.I)

META_BLUE = "#1877F2"
GOOGLE_COLOR = "#EA4335"
PALETTE = [
    "#1877F2",
    "#0EA5E9",
    "#10B981",
    "#F59E0B",
    "#8B5CF6",
    "#EC4899",
    "#14B8A6",
    "#6366F1",
    "#F97316",
    "#64748B",
]


def format_indian_number(val: float, decimals: int = 0) -> str:
    """Format a number using Indian digit grouping (e.g. 1,54,665)."""
    sign = "-" if val < 0 else ""
    v = abs(val)
    if decimals > 0:
        s = f"{v:.{decimals}f}"
        int_part, dec_part = s.split(".")
        dec_str = f".{dec_part}"
    else:
        int_part = str(int(round(v)))
        dec_str = ""
    if len(int_part) <= 3:
        grouped = int_part
    else:
        last3 = int_part[-3:]
        rest = int_part[:-3]
        groups = []
        while len(rest) > 2:
            groups.append(rest[-2:])
            rest = rest[:-2]
        if rest:
            groups.append(rest)
        grouped = ",".join(reversed(groups)) + "," + last3
    return f"{sign}{grouped}{dec_str}"


def format_metric(val: float, col_name: str) -> str:
    """Format a value based on whether its column represents money, percentage, or count."""
    if MONEY_COL_RE.search(col_name):
        dec = 2 if abs(val) < 100 and val % 1 != 0 else 0
        return f"₹{format_indian_number(val, decimals=dec)}"
    if PCT_COL_RE.search(col_name):
        pct = val * 100 if abs(val) <= 1 else val
        return f"{pct:.2f}%"
    if float(val).is_integer():
        return format_indian_number(val, decimals=0)
    return format_indian_number(val, decimals=2)


def _is_numeric(v: Any) -> bool:
    if isinstance(v, bool) or v is None:
        return False
    if isinstance(v, (int, float)):
        return True
    try:
        float(str(v))
        return True
    except (TypeError, ValueError):
        return False


def _is_date_col(col: str, rows: list[dict]) -> bool:
    if "date" in col.lower() or col.lower() in {"day", "month", "week"}:
        return True
    sample = [str(r.get(col, "")).strip() for r in rows[:5] if r.get(col) is not None]
    return bool(sample) and all(DATE_RE.match(s) for s in sample)


def _pick_columns(rows: list[dict], hint: dict | None) -> tuple[str | None, str | None]:
    cols = list(rows[0].keys())
    num_cols = [c for c in cols if all(_is_numeric(r.get(c)) for r in rows if r.get(c) is not None) and any(r.get(c) is not None for r in rows)]
    if not num_cols:
        return None, None

    x_hint = hint.get("x") if isinstance(hint, dict) else None
    y_hint = hint.get("y") if isinstance(hint, dict) else None

    y_col = y_hint if isinstance(y_hint, str) and y_hint in num_cols else num_cols[0]
    non_num = [c for c in cols if c != y_col]
    if isinstance(x_hint, str) and x_hint in cols and x_hint != y_col:
        x_col = x_hint
    else:
        date_cols = [c for c in non_num if _is_date_col(c, rows)]
        if date_cols:
            x_col = date_cols[0]
        elif non_num:
            x_col = non_num[0]
        else:
            return None, None
    return x_col, y_col


def _choose_chart_type(rows: list[dict], x_col: str, y_col: str, hint: dict | None) -> str:
    hint_type = (hint.get("type") if isinstance(hint, dict) else "") or ""
    hint_type = str(hint_type).strip().lower()
    if hint_type in {"line", "bar", "donut"}:
        return hint_type

    if _is_date_col(x_col, rows):
        return "line"

    vals = [float(r[y_col]) for r in rows if r.get(y_col) is not None]
    if 2 <= len(rows) <= 3 and all(v >= 0 for v in vals) and sum(vals) > 0:
        if x_col.lower() in {"platform", "status", "objective", "channel"}:
            return "donut"
    return "bar"


def _color_for_label(label: str, idx: int) -> str:
    low = label.strip().lower()
    if low == "meta":
        return META_BLUE
    if low == "google":
        return GOOGLE_COLOR
    return PALETTE[idx % len(PALETTE)]


def _pretty_col(col: str) -> str:
    return col.replace("_", " ").strip().title()


def make_chart(
    rows: list[dict],
    hint: dict | None = None,
    title: str = "",
    subtitle: str = "",
    footer: str = "AdPulse • data: Jun–Dec 2026",
    out_path: str | None = None,
) -> str | None:
    """Render a clean 1000x600 PNG chart from SQL result rows, or return None if skipped."""
    if not rows or len(rows) < 2:
        return None
    if isinstance(hint, dict) and str(hint.get("type", "")).lower() == "none":
        return None

    x_col, y_col = _pick_columns(rows, hint)
    if not x_col or not y_col:
        return None

    chart_type = _choose_chart_type(rows, x_col, y_col, hint)
    chart_title = (
        (hint.get("title") if isinstance(hint, dict) else None)
        or title
        or f"{_pretty_col(y_col)} by {_pretty_col(x_col)}"
    )

    clean_rows = [r for r in rows if r.get(x_col) is not None and _is_numeric(r.get(y_col))]
    if len(clean_rows) < 2:
        return None

    if chart_type == "line":
        clean_rows = sorted(clean_rows, key=lambda r: str(r[x_col]))
    elif chart_type == "bar":
        clean_rows = sorted(clean_rows, key=lambda r: float(r[y_col]), reverse=True)[:10]
    elif chart_type == "donut":
        clean_rows = clean_rows[:6]
        if sum(max(0.0, float(r[y_col])) for r in clean_rows) <= 0:
            chart_type = "bar"

    labels = [str(r[x_col]) for r in clean_rows]
    values = [float(r[y_col]) for r in clean_rows]

    fig, ax = plt.subplots(figsize=(1000 / 150, 600 / 150), dpi=150)
    fig.patch.set_facecolor("white")
    ax.set_facecolor("white")

    def tick_fmt(val, _pos):
        return format_metric(val, y_col)

    if chart_type == "line":
        x_idx = list(range(len(labels)))
        ax.plot(x_idx, values, color=META_BLUE, marker="o", linewidth=2.4, markersize=5.5, zorder=3)
        ax.fill_between(x_idx, values, color=META_BLUE, alpha=0.12, zorder=2)
        ax.set_xticks(x_idx)
        short_labels = [lbl[5:] if DATE_RE.match(lbl) else lbl[:12] for lbl in labels]
        step = max(1, len(short_labels) // 8)
        ax.set_xticklabels(
            [lbl if i % step == 0 or i == len(short_labels) - 1 else "" for i, lbl in enumerate(short_labels)],
            fontsize=8.5,
            color="#334155",
        )
        ax.yaxis.set_major_formatter(FuncFormatter(tick_fmt))
        ax.grid(axis="y", linestyle="--", alpha=0.35, color="#CBD5E1")
        ax.spines["top"].set_visible(False)
        ax.spines["right"].set_visible(False)
        ax.spines["left"].set_color("#CBD5E1")
        ax.spines["bottom"].set_color("#CBD5E1")
        ax.tick_params(axis="y", labelsize=8.5, colors="#334155")
        if len(values) <= 10:
            y_span = (max(values) - min(values)) or max(values) or 1
            for xi, yi in zip(x_idx, values):
                ax.text(xi, yi + y_span * 0.03, format_metric(yi, y_col), ha="center", va="bottom", fontsize=7.5, color="#1E293B")

    elif chart_type == "donut":
        colors = [_color_for_label(lbl, i) for i, lbl in enumerate(labels)]
        total = sum(values) or 1.0
        wedges, _ = ax.pie(
            values,
            colors=colors,
            startangle=90,
            wedgeprops={"width": 0.42, "edgecolor": "white", "linewidth": 2},
        )
        legend_labels = [
            f"{lbl}: {format_metric(val, y_col)} ({val / total * 100:.1f}%)"
            for lbl, val in zip(labels, values)
        ]
        ax.legend(
            wedges,
            legend_labels,
            loc="center left",
            bbox_to_anchor=(0.95, 0.5),
            frameon=False,
            fontsize=9,
        )
        ax.text(0, 0.04, format_metric(total, y_col), ha="center", va="center", fontsize=11.5, fontweight="bold", color="#0F172A")
        ax.text(0, -0.14, "Total", ha="center", va="center", fontsize=8.5, color="#64748B")
        ax.set_aspect("equal")

    else:  # bar (horizontal for readability with campaign names)
        disp_labels = [lbl if len(lbl) <= 26 else lbl[:23] + "..." for lbl in labels][::-1]
        disp_vals = values[::-1]
        colors = [_color_for_label(lbl, i) for i, lbl in enumerate(labels)][::-1]
        bars = ax.barh(disp_labels, disp_vals, color=colors, height=0.62, zorder=3)
        ax.xaxis.set_major_formatter(FuncFormatter(tick_fmt))
        ax.grid(axis="x", linestyle="--", alpha=0.35, color="#CBD5E1", zorder=0)
        ax.spines["top"].set_visible(False)
        ax.spines["right"].set_visible(False)
        ax.spines["left"].set_color("#CBD5E1")
        ax.spines["bottom"].set_color("#CBD5E1")
        ax.tick_params(axis="both", labelsize=8.5, colors="#334155")
        max_v = max(disp_vals) if disp_vals else 1.0
        ax.set_xlim(0, max_v * 1.22 if max_v > 0 else 1.0)
        for bar, val in zip(bars, disp_vals):
            ax.text(
                bar.get_width() + max_v * 0.02,
                bar.get_y() + bar.get_height() / 2,
                format_metric(val, y_col),
                va="center",
                ha="left",
                fontsize=8.5,
                fontweight="bold",
                color="#0F172A",
            )

    fig.suptitle(chart_title[:72], x=0.04, y=0.95, ha="left", fontsize=12.5, fontweight="bold", color="#0F172A")
    if subtitle:
        fig.text(0.04, 0.89, subtitle, ha="left", fontsize=9, color="#64748B")
    fig.text(0.96, 0.02, footer, ha="right", fontsize=7.5, color="#94A3B8")

    top_rect = 0.84 if subtitle else 0.88
    fig.tight_layout(rect=[0.02, 0.05, 0.98, top_rect])

    if out_path:
        os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
        path = out_path
    else:
        fd, path = tempfile.mkstemp(prefix="adpulse_", suffix=".png")
        os.close(fd)

    try:
        fig.savefig(path, dpi=150, facecolor="white")
    finally:
        plt.close(fig)

    return path
