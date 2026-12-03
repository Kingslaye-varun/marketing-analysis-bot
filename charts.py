"""Chart generator for Marketing Analysis Bot (headless Agg backend)."""
from __future__ import annotations

import os
import re
import tempfile
import threading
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
_PLOT_LOCK = threading.Lock()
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


def _is_id_col(col: str) -> bool:
    low = col.strip().lower()
    return low == "id" or low.endswith("_id")


def _unique_count(col: str, rows: list[dict]) -> int:
    return len({str(r.get(col)).strip() for r in rows if r.get(col) is not None})


def _pick_columns(rows: list[dict], hint: dict | None) -> tuple[str | None, str | None, bool]:
    """Select (x_col, y_col, x_overridden) ensuring categorical labels don't collide."""
    cols = list(rows[0].keys())
    num_cols = [
        c
        for c in cols
        if all(_is_numeric(r.get(c)) for r in rows if r.get(c) is not None)
        and any(r.get(c) is not None for r in rows)
    ]
    if not num_cols:
        return None, None, False

    real_num = [c for c in num_cols if not _is_id_col(c)]
    usable_num = real_num or num_cols

    x_hint = hint.get("x") if isinstance(hint, dict) else None
    y_hint = hint.get("y") if isinstance(hint, dict) else None

    y_col = y_hint if isinstance(y_hint, str) and y_hint in usable_num else usable_num[0]
    non_num = [c for c in cols if c not in num_cols and not _is_id_col(c)]
    if not non_num:
        non_num = [c for c in cols if c != y_col]
    if not non_num:
        return None, None, False

    date_cols = [c for c in non_num if _is_date_col(c, rows)]
    x_overridden = False
    if isinstance(x_hint, str) and x_hint in non_num and x_hint != y_col:
        x_col = x_hint
    elif date_cols:
        x_col = date_cols[0]
    else:
        x_col = non_num[0]

    # If chosen x_col collapses rows (e.g. 'platform' has 2 values for 10 campaign rows),
    # prefer a finer-grained label column like campaign_name or ad_set_name.
    cur_uniq = _unique_count(x_col, rows)
    if cur_uniq < len(rows):
        preferred_names = ("campaign_name", "ad_set_name", "ad_name", "name")
        candidates = [c for c in non_num if c != x_col and _unique_count(c, rows) > cur_uniq]
        if candidates:
            def _rank(c: str) -> tuple[int, int]:
                low = c.lower()
                pref = 2 if low in preferred_names else (1 if _is_date_col(c, rows) else 0)
                return (_unique_count(c, rows), pref)

            best = max(candidates, key=_rank)
            if isinstance(x_hint, str) and best != x_hint:
                x_overridden = True
            x_col = best

    return x_col, y_col, x_overridden


def _pick_secondary_metric(
    rows: list[dict],
    y_col: str,
) -> str | None:
    cols = list(rows[0].keys())
    real_num = [
        c
        for c in cols
        if not _is_id_col(c)
        and c != y_col
        and all(_is_numeric(r.get(c)) for r in rows if r.get(c) is not None)
        and any(r.get(c) is not None for r in rows)
    ]
    return real_num[0] if real_num else None


def _choose_chart_type(
    rows: list[dict],
    x_col: str,
    y_col: str,
    hint: dict | None,
    has_second_metric: bool = False,
) -> str:
    hint_type = (hint.get("type") if isinstance(hint, dict) else "") or ""
    hint_type = str(hint_type).strip().lower()

    if _is_date_col(x_col, rows):
        return hint_type if hint_type in {"column", "bar"} and len(rows) <= 7 else "line"

    vals = [float(r[y_col]) for r in rows if r.get(y_col) is not None]
    n = len(rows)
    max_lbl_len = max((len(str(r.get(x_col, ""))) for r in rows), default=0)

    if hint_type == "grouped" and has_second_metric:
        return "grouped"
    if hint_type == "donut":
        return "donut"
    if hint_type == "column":
        return "column"
    if hint_type == "line":
        return "line"

    # Auto-pick varied, high-readability chart types instead of always horizontal bar
    if 2 <= n <= 4 and all(v >= 0 for v in vals) and sum(vals) > 0:
        if x_col.lower() in {"platform", "status", "objective", "channel"} or n == 2:
            return "donut"

    if 2 <= n <= 5 and has_second_metric and hint_type != "bar":
        return "grouped"

    if 2 <= n <= 5 and max_lbl_len <= 24:
        return "column"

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


def _aggregate_by_x(rows: list[dict], x_col: str, y_cols: list[str]) -> list[dict]:
    """Collapse duplicate x_col rows cleanly so bars/points never overlap on one tick."""
    buckets: dict[str, list[dict]] = {}
    for r in rows:
        k = str(r.get(x_col, "")).strip()
        buckets.setdefault(k, []).append(r)
    if len(buckets) == len(rows):
        return rows

    aggregated: list[dict] = []
    for k, grp in buckets.items():
        merged: dict[str, Any] = {x_col: k}
        for yc in y_cols:
            vals = [float(g[yc]) for g in grp if _is_numeric(g.get(yc))]
            if not vals:
                continue
            is_rate = bool(PCT_COL_RE.search(yc) or re.search(r"(cpc|cpa|cpm|roas|avg)", yc, re.I))
            merged[yc] = (sum(vals) / len(vals)) if is_rate else sum(vals)
        aggregated.append(merged)
    return aggregated


def _wrap_label(lbl: str, width: int = 16) -> str:
    s = lbl.strip()
    if len(s) <= width:
        return s
    words = s.split()
    if len(words) >= 2:
        lines: list[str] = []
        cur = ""
        for w in words:
            cand = f"{cur} {w}".strip()
            if len(cand) <= width:
                cur = cand
            else:
                if cur:
                    lines.append(cur)
                cur = w
        if cur:
            lines.append(cur)
        joined = "\n".join(lines[:2])
        if len(lines) > 2:
            joined = joined[: max(1, width * 2 - 2)] + "..."
        return joined
    return s[: width - 3] + "..."


def make_chart(
    rows: list[dict],
    hint: dict | None = None,
    title: str = "",
    subtitle: str = "",
    footer: str = "Marketing Analysis Bot • data: Jun–Dec 2026",
    out_path: str | None = None,
) -> str | None:
    """Render a clean 1000x600 PNG chart from SQL result rows, or return None if skipped."""
    if not rows or len(rows) < 2:
        return None
    if isinstance(hint, dict) and str(hint.get("type", "")).lower() == "none":
        return None

    x_col, y_col, x_overridden = _pick_columns(rows, hint)
    if not x_col or not y_col:
        return None

    y2_col = _pick_secondary_metric(rows, y_col)
    agg_cols = [y_col] + ([y2_col] if y2_col else [])
    clean_rows = [r for r in rows if r.get(x_col) is not None and _is_numeric(r.get(y_col))]
    clean_rows = _aggregate_by_x(clean_rows, x_col, agg_cols)
    if len(clean_rows) < 2:
        return None

    chart_type = _choose_chart_type(clean_rows, x_col, y_col, hint, has_second_metric=bool(y2_col))
    hint_title = hint.get("title") if isinstance(hint, dict) else None
    if x_overridden and isinstance(hint_title, str):
        x_hint_pretty = _pretty_col(str(hint.get("x", "")))
        if x_hint_pretty and x_hint_pretty.lower() in hint_title.lower():
            hint_title = None
    chart_title = hint_title or title or f"{_pretty_col(y_col)} by {_pretty_col(x_col)}"

    if chart_type == "line":
        clean_rows = sorted(clean_rows, key=lambda r: str(r[x_col]))
    elif chart_type in {"bar", "column", "grouped"}:
        limit = 6 if chart_type == "grouped" else (5 if chart_type == "column" else 10)
        clean_rows = sorted(clean_rows, key=lambda r: float(r[y_col]), reverse=True)[:limit]
    elif chart_type == "donut":
        clean_rows = sorted(clean_rows, key=lambda r: float(r[y_col]), reverse=True)[:6]
        if sum(max(0.0, float(r[y_col])) for r in clean_rows) <= 0:
            chart_type = "bar"

    labels = [str(r[x_col]) for r in clean_rows]
    values = [float(r[y_col]) for r in clean_rows]
    values2 = [float(r[y2_col]) if _is_numeric(r.get(y2_col)) else 0.0 for r in clean_rows] if y2_col else None

    with _PLOT_LOCK:
        return _render_chart(
            chart_type,
            chart_title,
            x_col,
            y_col,
            labels,
            values,
            subtitle,
            footer,
            out_path,
            y2_col=y2_col,
            values2=values2,
        )


def _render_chart(
    chart_type: str,
    chart_title: str,
    x_col: str,
    y_col: str,
    labels: list[str],
    values: list[float],
    subtitle: str,
    footer: str,
    out_path: str | None,
    y2_col: str | None = None,
    values2: list[float] | None = None,
) -> str:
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
            f"{lbl[:22]}: {format_metric(val, y_col)} ({val / total * 100:.1f}%)"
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
        ax.text(0, 0.05, format_metric(total, y_col), ha="center", va="center", fontsize=11.5, fontweight="bold", color="#0F172A")
        ax.text(0, -0.14, "Total", ha="center", va="center", fontsize=8.5, color="#64748B")
        ax.set_aspect("equal")

    elif chart_type == "grouped" and y2_col and values2 is not None:
        x_idx = list(range(len(labels)))
        width = 0.36
        c1, c2 = META_BLUE, "#10B981"
        max1 = max(values) if values else 1.0
        max2 = max(values2) if values2 else 1.0
        ratio = max(max1 / (max2 or 1.0), max2 / (max1 or 1.0))
        use_dual_axis = ratio > 4.0

        bars1 = ax.bar([x - width / 2 for x in x_idx], values, width=width, color=c1, label=_pretty_col(y_col), zorder=3)
        ax.yaxis.set_major_formatter(FuncFormatter(tick_fmt))
        ax.set_ylim(0, (max1 * 1.24) if max1 > 0 else 1.0)
        ax.grid(axis="y", linestyle="--", alpha=0.35, color="#CBD5E1", zorder=0)
        ax.spines["top"].set_visible(False)
        ax.spines["left"].set_color("#CBD5E1")
        ax.spines["bottom"].set_color("#CBD5E1")
        ax.tick_params(axis="y", labelsize=8.5, colors=c1)

        if use_dual_axis:
            ax2 = ax.twinx()
            bars2 = ax2.bar([x + width / 2 for x in x_idx], values2, width=width, color=c2, label=_pretty_col(y2_col), zorder=3)
            ax2.yaxis.set_major_formatter(FuncFormatter(lambda v, _p: format_metric(v, y2_col)))
            ax2.set_ylim(0, (max2 * 1.24) if max2 > 0 else 1.0)
            ax2.spines["top"].set_visible(False)
            ax2.spines["left"].set_visible(False)
            ax2.spines["right"].set_color("#CBD5E1")
            ax2.tick_params(axis="y", labelsize=8.5, colors=c2)
            ax.spines["right"].set_visible(False)
            handles = [bars1, bars2]
            leg_labels = [_pretty_col(y_col), _pretty_col(y2_col)]
            ax.legend(handles, leg_labels, loc="upper right", frameon=False, ncol=2, fontsize=8.5)
        else:
            ax.spines["right"].set_visible(False)
            bars2 = ax.bar([x + width / 2 for x in x_idx], values2, width=width, color=c2, label=_pretty_col(y2_col), zorder=3)
            ax.set_ylim(0, (max(max1, max2) * 1.24) or 1.0)
            ax.legend(loc="upper right", frameon=False, ncol=2, fontsize=8.5)

        ax.set_xticks(x_idx)
        ax.set_xticklabels([_wrap_label(lbl, 15) for lbl in labels], fontsize=8.5, color="#334155")
        if len(x_idx) <= 5:
            for b, v in zip(bars1, values):
                ax.text(b.get_x() + b.get_width() / 2, b.get_height() + max1 * 0.02, format_metric(v, y_col), ha="center", va="bottom", fontsize=7.5, fontweight="bold", color=c1)
            target_ax = ax2 if use_dual_axis else ax
            pad2 = max2 * 0.02 if use_dual_axis else max(max1, max2) * 0.02
            for b, v in zip(bars2, values2):
                target_ax.text(b.get_x() + b.get_width() / 2, b.get_height() + pad2, format_metric(v, y2_col), ha="center", va="bottom", fontsize=7.5, fontweight="bold", color=c2)

    elif chart_type == "column":
        x_idx = list(range(len(labels)))
        colors = [_color_for_label(lbl, i) for i, lbl in enumerate(labels)]
        bars = ax.bar(x_idx, values, color=colors, width=0.52, zorder=3)
        ax.set_xticks(x_idx)
        ax.set_xticklabels([_wrap_label(lbl, 16) for lbl in labels], fontsize=8.5, color="#334155")
        ax.yaxis.set_major_formatter(FuncFormatter(tick_fmt))
        ax.grid(axis="y", linestyle="--", alpha=0.35, color="#CBD5E1", zorder=0)
        ax.spines["top"].set_visible(False)
        ax.spines["right"].set_visible(False)
        ax.spines["left"].set_color("#CBD5E1")
        ax.spines["bottom"].set_color("#CBD5E1")
        ax.tick_params(axis="y", labelsize=8.5, colors="#334155")
        max_v = max(values) if values else 1.0
        ax.set_ylim(0, max_v * 1.18 if max_v > 0 else 1.0)
        for bar, val in zip(bars, values):
            ax.text(
                bar.get_x() + bar.get_width() / 2,
                bar.get_height() + max_v * 0.02,
                format_metric(val, y_col),
                ha="center",
                va="bottom",
                fontsize=8.5,
                fontweight="bold",
                color="#0F172A",
            )

    else:  # bar (horizontal for 6+ items or long campaign names)
        disp_labels = [lbl if len(lbl) <= 28 else lbl[:25] + "..." for lbl in labels][::-1]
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

    fig.suptitle(chart_title[:72], x=0.04, y=0.96, ha="left", fontsize=12.5, fontweight="bold", color="#0F172A")
    if subtitle:
        fig.text(0.04, 0.885, subtitle, ha="left", fontsize=9, color="#64748B")
    fig.text(0.96, 0.02, footer, ha="right", fontsize=7.5, color="#94A3B8")

    top_rect = 0.81 if subtitle else 0.87
    fig.tight_layout(rect=[0.02, 0.05, 0.98, top_rect])

    if out_path:
        os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
        path = out_path
    else:
        fd, path = tempfile.mkstemp(prefix="mktbot_", suffix=".png")
        os.close(fd)

    try:
        fig.savefig(path, dpi=150, facecolor="white")
    finally:
        plt.close(fig)

    return path
