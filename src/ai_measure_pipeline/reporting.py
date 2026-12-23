from __future__ import annotations

import csv
import html
import math
from collections import defaultdict
from pathlib import Path
from typing import Any

from ai_measure_pipeline.io_utils import write_csv_atomic, write_json_atomic, write_text_atomic


SUMMARY_VARIABLES: tuple[tuple[str, str], ...] = (
    ("ai_any", "AI Disclosure Indicator (0/1)"),
    ("ai_sent_count", "Validated AI Sentences"),
    ("ai_sent_per_1k", "AI Sentences per 1,000 Sentences"),
    ("log_ai_sent", "log(1 + AI Sentences)"),
    ("ai_sent_business_mda", "AI Sentences in Item 1 & Item 7 (MD&A)"),
    ("ai_sent_risk", "AI Sentences in Item 1A (Risk Factors)"),
    ("ai_sent_actual_use", "Actual Use Sentences"),
    ("ai_sent_plan", "Plan / Investment Sentences"),
    ("ai_sent_risk_gov", "Risk & Governance Sentences"),
    ("ai_sent_generic", "Generic Boilerplate Sentences"),
    ("ai_actual_use_any", "Actual Use Indicator (0/1)"),
    ("ai_spec_mean", "Mean Specificity (0-2, cond. on AI)"),
    ("ai_spec_high_count", "High-Specificity Sentences (spec = 2)"),
    ("ai_spec_weighted_per_1k", "Specificity-Weighted AI per 1,000 Sent."),
    ("cheap_talk_ratio", "Cheap-Talk Ratio (cond. on AI)"),
    ("raw_ai_any", "Raw Keyword AI Indicator (0/1)"),
)

SUBCAT_SERIES: tuple[tuple[str, str, str], ...] = (
    ("ai_any_generalai", "General AI", "#1d4ed8"),
    ("ai_any_genai", "Generative AI", "#dc2626"),
    ("ai_any_ml", "Machine Learning", "#059669"),
    ("ai_any_agent", "Agentic AI", "#7c3aed"),
    ("ai_any_nlp", "NLP", "#d97706"),
    ("ai_any_other", "Other (AI/ML)", "#475569"),
)


def _to_float(val: str | None) -> float | None:
    if val is None:
        return None
    s = val.strip()
    if not s:
        return None
    try:
        v = float(s)
    except ValueError:
        return None
    return v if math.isfinite(v) else None


def _percentile(sorted_vals: list[float], p: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    pos = p * (len(sorted_vals) - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return sorted_vals[lo]
    frac = pos - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


def _describe(values: list[float]) -> dict[str, Any]:
    n = len(values)
    if n == 0:
        return {
            "n": 0,
            "mean": None,
            "sd": None,
            "p25": None,
            "median": None,
            "p75": None,
            "p95": None,
            "max": None,
        }
    sv = sorted(values)
    mean = sum(sv) / n
    var = sum((x - mean) ** 2 for x in sv) / (n - 1) if n > 1 else 0.0
    return {
        "n": n,
        "mean": mean,
        "sd": math.sqrt(var),
        "p25": _percentile(sv, 0.25),
        "median": _percentile(sv, 0.50),
        "p75": _percentile(sv, 0.75),
        "p95": _percentile(sv, 0.95),
        "max": sv[-1],
    }


def _fmt(v: float | None, digits: int = 3) -> str:
    if v is None:
        return ""
    return f"{v:.{digits}f}"


def _load_panel_rows(csv_path: Path, *, start_year: int, end_year: int) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            fy_raw = (row.get("fiscal_year") or "").strip()
            if not fy_raw.isdigit():
                continue
            fy = int(fy_raw)
            if start_year <= fy <= end_year:
                rows.append(row)
    return rows


def _compute_yearly_metrics(rows: list[dict[str, str]]) -> dict[int, dict[str, Any]]:
    by_year: dict[int, list[dict[str, str]]] = defaultdict(list)
    for row in rows:
        by_year[int(row["fiscal_year"])].append(row)

    out: dict[int, dict[str, Any]] = {}
    for fy in sorted(by_year):
        bucket = by_year[fy]
        n = len(bucket)
        ai_any_n = sum(1 for r in bucket if int(r.get("ai_any") or 0) == 1)
        raw_any_n = sum(1 for r in bucket if int(r.get("raw_ai_any") or 0) == 1)
        actual_any_n = sum(1 for r in bucket if int(r.get("ai_actual_use_any") or 0) == 1)
        sent_actual = sum(int(r.get("ai_sent_actual_use") or 0) for r in bucket)
        sent_plan = sum(int(r.get("ai_sent_plan") or 0) for r in bucket)
        sent_risk_gov = sum(int(r.get("ai_sent_risk_gov") or 0) for r in bucket)
        sent_generic = sum(int(r.get("ai_sent_generic") or 0) for r in bucket)
        sent_bus_mda = sum(int(r.get("ai_sent_business_mda") or 0) for r in bucket)
        sent_risk_sec = sum(int(r.get("ai_sent_risk") or 0) for r in bucket)
        per_1k_vals = [v for r in bucket if (v := _to_float(r.get("ai_sent_per_1k"))) is not None]

        rec: dict[str, Any] = {
            "fiscal_year": fy,
            "n_filings": n,
            "ai_any_count": ai_any_n,
            "ai_any_pct": 100.0 * ai_any_n / n if n else 0.0,
            "raw_ai_any_pct": 100.0 * raw_any_n / n if n else 0.0,
            "actual_use_any_pct": 100.0 * actual_any_n / n if n else 0.0,
            "mean_ai_sent_per_1k": (sum(per_1k_vals) / len(per_1k_vals)) if per_1k_vals else 0.0,
            "sent_actual_use": sent_actual,
            "sent_plan": sent_plan,
            "sent_risk_gov": sent_risk_gov,
            "sent_generic": sent_generic,
            "sent_business_mda": sent_bus_mda,
            "sent_risk_section": sent_risk_sec,
        }
        for col, _, _ in SUBCAT_SERIES:
            cnt = sum(1 for r in bucket if int(r.get(col) or 0) == 1)
            rec[f"{col}_pct"] = 100.0 * cnt / n if n else 0.0
        out[fy] = rec
    return out


def _svg_line_chart(
    *,
    title: str,
    subtitle: str,
    years: list[int],
    series: list[dict[str, Any]],
    y_label: str,
    y_max: float | None = None,
    highlight_year: int | None = 2023,
    width: int = 860,
    height: int = 440,
) -> str:
    """Render a clean publication-style vector SVG line chart with zero external deps."""
    ml, mr, mt, mb = 68, 76, 72, 76
    pw = width - ml - mr
    ph = height - mt - mb

    all_y = [v for s in series for v in s["values"]]
    max_val = y_max if y_max is not None else max([10.0, *all_y])
    if y_max is None:
        # Nice rounded upper bound
        step = 10.0 if max_val <= 100 else 25.0
        max_val = math.ceil(max_val / step) * step

    n_pts = max(1, len(years))

    def x_pos(idx: int) -> float:
        if n_pts == 1:
            return ml + pw / 2.0
        return ml + (idx / (n_pts - 1)) * pw

    def y_pos(val: float) -> float:
        clamped = max(0.0, min(max_val, val))
        return mt + ph - (clamped / max_val) * ph

    parts: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" '
        f'width="{width}" height="{height}" style="font-family: -apple-system, BlinkMacSystemFont, \'Segoe UI\', Roboto, sans-serif; background:#ffffff;">',
        f'<text x="{ml}" y="28" font-size="16" font-weight="700" fill="#0f172a">{html.escape(title)}</text>',
        f'<text x="{ml}" y="48" font-size="12" fill="#475569">{html.escape(subtitle)}</text>',
    ]

    # Gridlines & Y ticks (5 ticks)
    n_ticks = 5
    for i in range(n_ticks + 1):
        val = max_val * i / n_ticks
        yp = y_pos(val)
        parts.append(
            f'<line x1="{ml}" y1="{yp:.1f}" x2="{ml + pw}" y2="{yp:.1f}" '
            f'stroke="#e2e8f0" stroke-width="1" />'
        )
        parts.append(
            f'<text x="{ml - 10}" y="{yp + 4:.1f}" text-anchor="end" font-size="11" fill="#475569">'
            f'{val:.0f}%</text>'
        )

    # Vertical reference line (e.g., Post-ChatGPT FY 2023)
    if highlight_year is not None and highlight_year in years:
        hx = x_pos(years.index(highlight_year))
        parts.append(
            f'<line x1="{hx:.1f}" y1="{mt}" x2="{hx:.1f}" y2="{mt + ph}" '
            f'stroke="#94a3b8" stroke-width="1.2" stroke-dasharray="4,4" />'
        )
        parts.append(
            f'<text x="{hx - 6:.1f}" y="{mt + 14}" text-anchor="end" font-size="10.5" fill="#64748b">Post-ChatGPT (FY {highlight_year})</text>'
        )

    # X axis baseline & labels
    parts.append(
        f'<line x1="{ml}" y1="{mt + ph}" x2="{ml + pw}" y2="{mt + ph}" stroke="#94a3b8" stroke-width="1.2" />'
    )
    step_x = 1 if len(years) <= 10 else 2
    for idx, yr in enumerate(years):
        xp = x_pos(idx)
        if idx % step_x == 0 or idx == len(years) - 1:
            parts.append(
                f'<text x="{xp:.1f}" y="{mt + ph + 20}" text-anchor="middle" font-size="11" fill="#475569">{yr}</text>'
            )

    # Y axis label
    parts.append(
        f'<text x="18" y="{mt + ph / 2:.1f}" text-anchor="middle" font-size="11.5" fill="#334155" '
        f'transform="rotate(-90 18 {mt + ph / 2:.1f})">{html.escape(y_label)}</text>'
    )

    # Series polylines and points
    end_labels: list[dict[str, Any]] = []
    for s in series:
        color = s["color"]
        dash = s.get("dash", "")
        dash_attr = f' stroke-dasharray="{dash}"' if dash else ""
        pts = " ".join(f"{x_pos(i):.1f},{y_pos(v):.1f}" for i, v in enumerate(s["values"]))
        parts.append(
            f'<polyline fill="none" stroke="{color}" stroke-width="2.5"{dash_attr} points="{pts}" />'
        )
        for i, v in enumerate(s["values"]):
            parts.append(
                f'<circle cx="{x_pos(i):.1f}" cy="{y_pos(v):.1f}" r="3.2" fill="{color}" />'
            )
        if s["values"]:
            last_v = s["values"][-1]
            lx = x_pos(len(s["values"]) - 1)
            ly = y_pos(last_v)
            end_labels.append({"x": lx, "y": ly, "adj_y": ly, "val": last_v, "color": color})

    # De-overlap end labels vertically inside the right margin (min 14px gap)
    min_gap = 14.0
    end_labels.sort(key=lambda item: item["y"])
    for idx in range(1, len(end_labels)):
        prev_y = end_labels[idx - 1]["adj_y"]
        if end_labels[idx]["adj_y"] < prev_y + min_gap:
            end_labels[idx]["adj_y"] = prev_y + min_gap
    # Push back up from bottom if overflowed below plot baseline
    bottom_limit = mt + ph + 4.0
    if end_labels and end_labels[-1]["adj_y"] > bottom_limit:
        shift = end_labels[-1]["adj_y"] - bottom_limit
        for item in end_labels:
            item["adj_y"] -= shift
        for idx in range(len(end_labels) - 2, -1, -1):
            if end_labels[idx]["adj_y"] > end_labels[idx + 1]["adj_y"] - min_gap:
                end_labels[idx]["adj_y"] = end_labels[idx + 1]["adj_y"] - min_gap

    for item in end_labels:
        lx = item["x"]
        ly = item["y"]
        ay = item["adj_y"]
        if abs(ay - ly) > 1.5:
            parts.append(
                f'<line x1="{lx + 4:.1f}" y1="{ly:.1f}" x2="{lx + 11:.1f}" y2="{ay:.1f}" '
                f'stroke="{item["color"]}" stroke-width="1" stroke-opacity="0.6" />'
            )
        parts.append(
            f'<text x="{lx + 14:.1f}" y="{ay + 4:.1f}" text-anchor="start" font-size="11" '
            f'font-weight="700" fill="{item["color"]}">{item["val"]:.1f}%</text>'
        )

    # Legend at bottom
    leg_x = ml
    leg_y = height - 22
    for s in series:
        color = s["color"]
        label = s["label"]
        dash = s.get("dash", "")
        dash_attr = f' stroke-dasharray="{dash}"' if dash else ""
        parts.append(
            f'<line x1="{leg_x}" y1="{leg_y - 4}" x2="{leg_x + 20}" y2="{leg_y - 4}" '
            f'stroke="{color}" stroke-width="2.8"{dash_attr} />'
        )
        parts.append(
            f'<text x="{leg_x + 26}" y="{leg_y}" font-size="11.5" fill="#1e293b">{html.escape(label)}</text>'
        )
        leg_x += 34 + max(65, len(label) * 7)

    parts.append("</svg>")
    return "\n".join(parts) + "\n"


def _svg_stacked_bar_chart(
    *,
    title: str,
    subtitle: str,
    years: list[int],
    categories: list[dict[str, Any]],
    y_label: str,
    width: int = 860,
    height: int = 440,
) -> str:
    """Render a clean stacked bar chart (e.g. bank AI sentences by content type)."""
    ml, mr, mt, mb = 68, 28, 72, 76
    pw = width - ml - mr
    ph = height - mt - mb

    totals = [sum(c["values"][i] for c in categories) for i in range(len(years))]
    max_total = max([10, *totals])
    # Nice rounded ceiling
    mag = 10 ** max(0, int(math.floor(math.log10(max_total))))
    step = max(1, mag // 2)
    max_val = math.ceil(max_total / step) * step

    n_bars = max(1, len(years))
    slot_w = pw / n_bars
    bar_w = max(10.0, min(42.0, slot_w * 0.64))

    def y_pos(val: float) -> float:
        return mt + ph - (val / max_val) * ph

    parts: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" '
        f'width="{width}" height="{height}" style="font-family: -apple-system, BlinkMacSystemFont, \'Segoe UI\', Roboto, sans-serif; background:#ffffff;">',
        f'<text x="{ml}" y="28" font-size="16" font-weight="700" fill="#0f172a">{html.escape(title)}</text>',
        f'<text x="{ml}" y="48" font-size="12" fill="#475569">{html.escape(subtitle)}</text>',
    ]

    for i in range(6):
        val = max_val * i / 5.0
        yp = y_pos(val)
        parts.append(
            f'<line x1="{ml}" y1="{yp:.1f}" x2="{ml + pw}" y2="{yp:.1f}" stroke="#e2e8f0" stroke-width="1" />'
        )
        parts.append(
            f'<text x="{ml - 10}" y="{yp + 4:.1f}" text-anchor="end" font-size="11" fill="#475569">'
            f'{int(round(val)):,}</text>'
        )

    parts.append(
        f'<line x1="{ml}" y1="{mt + ph}" x2="{ml + pw}" y2="{mt + ph}" stroke="#94a3b8" stroke-width="1.2" />'
    )
    parts.append(
        f'<text x="18" y="{mt + ph / 2:.1f}" text-anchor="middle" font-size="11.5" fill="#334155" '
        f'transform="rotate(-90 18 {mt + ph / 2:.1f})">{html.escape(y_label)}</text>'
    )

    for idx, yr in enumerate(years):
        cx = ml + (idx + 0.5) * slot_w
        bx = cx - bar_w / 2.0
        cum = 0.0
        for cat in categories:
            v = cat["values"][idx]
            if v <= 0:
                continue
            y_top = y_pos(cum + v)
            y_bot = y_pos(cum)
            h = max(0.5, y_bot - y_top)
            parts.append(
                f'<rect x="{bx:.1f}" y="{y_top:.1f}" width="{bar_w:.1f}" height="{h:.1f}" fill="{cat["color"]}" />'
            )
            cum += v
        if totals[idx] > 0:
            parts.append(
                f'<text x="{cx:.1f}" y="{y_pos(totals[idx]) - 5:.1f}" text-anchor="middle" '
                f'font-size="10" fill="#334155">{totals[idx]:,}</text>'
            )
        parts.append(
            f'<text x="{cx:.1f}" y="{mt + ph + 20}" text-anchor="middle" font-size="11" fill="#475569">{yr}</text>'
        )

    leg_x = ml
    leg_y = height - 22
    for cat in categories:
        parts.append(
            f'<rect x="{leg_x}" y="{leg_y - 10}" width="12" height="12" rx="2" fill="{cat["color"]}" />'
        )
        parts.append(
            f'<text x="{leg_x + 17}" y="{leg_y}" font-size="11.5" fill="#1e293b">{html.escape(cat["label"])}</text>'
        )
        leg_x += 28 + max(75, len(cat["label"]) * 7)

    parts.append("</svg>")
    return "\n".join(parts) + "\n"


def _render_summary_markdown(
    bank_stats: list[dict[str, Any]],
    all_stats: list[dict[str, Any]] | None,
    top_banks: list[dict[str, Any]],
    *,
    start_year: int,
    end_year: int,
    n_banks: int,
    n_all: int,
) -> str:
    lines = [
        f"# AI Disclosure Summary Statistics (FY {start_year}–{end_year})",
        "",
        f"## Table 1A: U.S. Banks Sample (N = {n_banks:,} bank-years)",
        "",
        "| Variable | Label | N | Mean | SD | P25 | Median | P75 | P95 | Max |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in bank_stats:
        lines.append(
            f"| `{r['variable']}` | {r['label']} | {r['n']:,} | {r['mean']} | {r['sd']} | "
            f"{r['p25']} | {r['median']} | {r['p75']} | {r['p95']} | {r['max']} |"
        )

    if all_stats:
        lines.extend(
            [
                "",
                f"## Table 1B: All SEC 10-K Filers Benchmark (N = {n_all:,} firm-years)",
                "",
                "| Variable | Label | N | Mean | SD | P25 | Median | P75 | P95 | Max |",
                "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
            ]
        )
        for r in all_stats:
            lines.append(
                f"| `{r['variable']}` | {r['label']} | {r['n']:,} | {r['mean']} | {r['sd']} | "
                f"{r['p25']} | {r['median']} | {r['p75']} | {r['p95']} | {r['max']} |"
            )

    if top_banks:
        lines.extend(
            [
                "",
                f"## Table 2: Top {len(top_banks)} AI-Disclosing Banks (FY {end_year})",
                "",
                "| Rank | Company | CIK | AI Sent. | Per 1k | Actual Use | Plan | Risk/Gov | Spec. Mean | Cheap Talk |",
                "|---:|---|---|---:|---:|---:|---:|---:|---:|---:|",
            ]
        )
        for idx, b in enumerate(top_banks, start=1):
            lines.append(
                f"| {idx} | {b['company_name']} | `{b['cik']}` | {b['ai_sent_count']} | "
                f"{b['ai_sent_per_1k']} | {b['ai_sent_actual_use']} | {b['ai_sent_plan']} | "
                f"{b['ai_sent_risk_gov']} | {b['ai_spec_mean']} | {b['cheap_talk_ratio']} |"
            )

    return "\n".join(lines).rstrip() + "\n"


def _render_summary_latex(
    bank_stats: list[dict[str, Any]], *, start_year: int, end_year: int, n_banks: int
) -> str:
    def esc(s: str) -> str:
        return s.replace("_", r"\_").replace("&", r"\&").replace("%", r"\%")

    lines = [
        r"\begin{table}[htbp]",
        r"\centering",
        rf"\caption{{Descriptive Statistics: Bank AI Disclosure Variables (FY {start_year}--{end_year}, $N = {n_banks:,}$)}}",
        r"\label{tab:ai_summary_stats}",
        r"\small",
        r"\begin{tabular}{lrrrrrrrr}",
        r"\toprule",
        r"Variable & $N$ & Mean & SD & P25 & Median & P75 & P95 & Max \\",
        r"\midrule",
    ]
    for r in bank_stats:
        lines.append(
            f"{esc(r['label'])} & {r['n']:,} & {r['mean']} & {r['sd']} & "
            f"{r['p25']} & {r['median']} & {r['p75']} & {r['p95']} & {r['max']} \\\\"
        )
    lines.extend(
        [
            r"\bottomrule",
            r"\end{tabular}",
            r"\end{table}",
        ]
    )
    return "\n".join(lines) + "\n"


def _render_html_report(
    *,
    start_year: int,
    end_year: int,
    n_banks: int,
    unique_bank_ciks: int,
    n_all: int,
    unique_all_ciks: int,
    fig1_svg: str,
    fig2_svg: str,
    fig3_svg: str,
    bank_stats: list[dict[str, Any]],
    top_banks: list[dict[str, Any]],
    bank_fy_end: dict[str, Any] | None,
    all_fy_end: dict[str, Any] | None,
) -> str:
    bank_pct = f"{bank_fy_end['ai_any_pct']:.1f}%" if bank_fy_end else "N/A"
    all_pct = f"{all_fy_end['ai_any_pct']:.1f}%" if all_fy_end else "N/A"

    stat_rows_html = "\n".join(
        f"<tr><td><code>{html.escape(r['variable'])}</code></td><td>{html.escape(r['label'])}</td>"
        f"<td class='num'>{r['n']:,}</td><td class='num'>{r['mean']}</td><td class='num'>{r['sd']}</td>"
        f"<td class='num'>{r['p25']}</td><td class='num'>{r['median']}</td><td class='num'>{r['p75']}</td>"
        f"<td class='num'>{r['p95']}</td><td class='num'>{r['max']}</td></tr>"
        for r in bank_stats
    )
    top_rows_html = "\n".join(
        f"<tr><td class='num'>{idx}</td><td>{html.escape(b['company_name'])}</td>"
        f"<td><code>{html.escape(b['cik'])}</code></td><td class='num'>{b['ai_sent_count']}</td>"
        f"<td class='num'>{b['ai_sent_per_1k']}</td><td class='num'>{b['ai_sent_actual_use']}</td>"
        f"<td class='num'>{b['ai_sent_plan']}</td><td class='num'>{b['ai_sent_risk_gov']}</td>"
        f"<td class='num'>{b['ai_spec_mean']}</td><td class='num'>{b['cheap_talk_ratio']}</td></tr>"
        for idx, b in enumerate(top_banks, start=1)
    )

    all_kpi = (
        f"<div class='kpi'><div class='kpi-label'>All-Sector Benchmark</div>"
        f"<div class='kpi-val'>{n_all:,}</div><div class='kpi-sub'>{unique_all_ciks:,} unique CIKs · FY {end_year}: {all_pct}</div></div>"
        if n_all > 0
        else ""
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<title>SEC 10-K Bank AI Disclosure Summary Report (FY {start_year}–{end_year})</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; color: #0f172a; background: #f8fafc; margin: 0; padding: 28px; line-height: 1.5; }}
  .container {{ max-width: 980px; margin: 0 auto; background: #ffffff; padding: 36px 40px; border-radius: 12px; box-shadow: 0 2px 14px rgba(15,23,42,0.06); }}
  h1 {{ margin-top: 0; font-size: 24px; color: #0f172a; }}
  h2 {{ margin-top: 32px; font-size: 18px; color: #1e293b; border-bottom: 1px solid #e2e8f0; padding-bottom: 6px; }}
  .subtitle {{ color: #475569; margin-bottom: 24px; font-size: 14px; }}
  .kpis {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(210px, 1fr)); gap: 14px; margin-bottom: 28px; }}
  .kpi {{ background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 8px; padding: 14px 16px; }}
  .kpi-label {{ font-size: 11.5px; text-transform: uppercase; letter-spacing: 0.04em; color: #64748b; font-weight: 600; }}
  .kpi-val {{ font-size: 26px; font-weight: 700; color: #1d4ed8; margin: 4px 0; }}
  .kpi-sub {{ font-size: 12px; color: #475569; }}
  .chart-card {{ border: 1px solid #e2e8f0; border-radius: 8px; padding: 14px; margin: 18px 0; background: #ffffff; overflow-x: auto; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 12.5px; margin-top: 12px; }}
  th, td {{ padding: 7px 8px; border-bottom: 1px solid #e2e8f0; text-align: left; }}
  th {{ background: #f1f5f9; font-weight: 600; color: #334155; }}
  td.num, th.num {{ text-align: right; font-variant-numeric: tabular-nums; }}
  code {{ background: #f1f5f9; padding: 1px 4px; border-radius: 4px; font-size: 11.5px; }}
  @media print {{ body {{ background: #ffffff; padding: 0; }} .container {{ box-shadow: none; padding: 0; }} }}
</style>
</head>
<body>
<div class="container">
  <h1>U.S. Bank AI Disclosure Summary Report (FY {start_year}–{end_year})</h1>
  <div class="subtitle">LLM-validated SEC Form 10-K AI disclosure measures (Qwen2.5-14B-Instruct-AWQ, prompt v2, zero-leakage).</div>

  <div class="kpis">
    <div class="kpi">
      <div class="kpi-label">Bank Sample</div>
      <div class="kpi-val">{n_banks:,}</div>
      <div class="kpi-sub">{unique_bank_ciks:,} unique bank CIKs (FY {start_year}–{end_year})</div>
    </div>
    <div class="kpi">
      <div class="kpi-label">Banks Disclosing AI (FY {end_year})</div>
      <div class="kpi-val">{bank_pct}</div>
      <div class="kpi-sub">Validated AI disclosure (<code>ai_any = 1</code>)</div>
    </div>
    {all_kpi}
  </div>

  <h2>Figure 1. AI Disclosure Prevalence: U.S. Banks vs. All SEC 10-K Filers</h2>
  <div class="chart-card">{fig1_svg}</div>

  <h2>Figure 2. Bank AI Disclosure Composition by Content Type</h2>
  <div class="chart-card">{fig2_svg}</div>

  <h2>Figure 3. Bank AI Disclosure by Technology Subcategory</h2>
  <div class="chart-card">{fig3_svg}</div>

  <h2>Table 1. Bank AI Variable Descriptive Statistics (FY {start_year}–{end_year})</h2>
  <table>
    <thead>
      <tr><th>Variable</th><th>Label</th><th class="num">N</th><th class="num">Mean</th><th class="num">SD</th><th class="num">P25</th><th class="num">Median</th><th class="num">P75</th><th class="num">P95</th><th class="num">Max</th></tr>
    </thead>
    <tbody>{stat_rows_html}</tbody>
  </table>

  <h2>Table 2. Top {len(top_banks)} AI-Disclosing Banks (FY {end_year})</h2>
  <table>
    <thead>
      <tr><th class="num">#</th><th>Company</th><th>CIK</th><th class="num">AI Sent.</th><th class="num">Per 1k</th><th class="num">Actual Use</th><th class="num">Plan</th><th class="num">Risk/Gov</th><th class="num">Spec. Mean</th><th class="num">Cheap Talk</th></tr>
    </thead>
    <tbody>{top_rows_html}</tbody>
  </table>
</div>
</body>
</html>
"""


def generate_summary_report(
    *,
    banks_csv: Path,
    output_dir: Path,
    all_csv: Path | None = None,
    start_year: int = 2009,
    end_year: int = 2025,
    top_n: int = 15,
) -> dict[str, Any]:
    """Build publication-ready SVG charts, CSV/Markdown/LaTeX tables, and HTML summary report."""
    if not banks_csv.exists():
        raise FileNotFoundError(f"Bank panel CSV not found: {banks_csv}")

    output_dir.mkdir(parents=True, exist_ok=True)
    bank_rows = _load_panel_rows(banks_csv, start_year=start_year, end_year=end_year)
    if not bank_rows:
        raise ValueError(f"No rows found in {banks_csv} for FY {start_year}-{end_year}")

    all_rows: list[dict[str, str]] = []
    if all_csv is not None and all_csv.exists() and all_csv.resolve() != banks_csv.resolve():
        all_rows = _load_panel_rows(all_csv, start_year=start_year, end_year=end_year)

    bank_yearly = _compute_yearly_metrics(bank_rows)
    all_yearly = _compute_yearly_metrics(all_rows) if all_rows else {}
    years = sorted(bank_yearly)

    # 1. Yearly trends CSV
    trend_rows: list[dict[str, Any]] = []
    for fy in years:
        b = bank_yearly[fy]
        a = all_yearly.get(fy)
        tr: dict[str, Any] = {
            "fiscal_year": fy,
            "banks_n": b["n_filings"],
            "banks_ai_any_pct": f"{b['ai_any_pct']:.2f}",
            "banks_raw_ai_any_pct": f"{b['raw_ai_any_pct']:.2f}",
            "banks_actual_use_any_pct": f"{b['actual_use_any_pct']:.2f}",
            "banks_mean_ai_sent_per_1k": f"{b['mean_ai_sent_per_1k']:.4f}",
            "banks_sent_actual_use": b["sent_actual_use"],
            "banks_sent_plan": b["sent_plan"],
            "banks_sent_risk_gov": b["sent_risk_gov"],
            "banks_sent_generic": b["sent_generic"],
            "banks_sent_business_mda": b["sent_business_mda"],
            "banks_sent_risk_section": b["sent_risk_section"],
            "all_n": a["n_filings"] if a else "",
            "all_ai_any_pct": f"{a['ai_any_pct']:.2f}" if a else "",
            "all_actual_use_any_pct": f"{a['actual_use_any_pct']:.2f}" if a else "",
        }
        for col, _, _ in SUBCAT_SERIES:
            tr[f"banks_{col}_pct"] = f"{b[f'{col}_pct']:.2f}"
        trend_rows.append(tr)
    write_csv_atomic(output_dir / "yearly_trends.csv", list(trend_rows[0].keys()), trend_rows)

    # 2. Summary stats (Banks + optional All Sectors)
    def build_stats(sample_rows: list[dict[str, str]], sample_name: str) -> list[dict[str, Any]]:
        res: list[dict[str, Any]] = []
        for var, label in SUMMARY_VARIABLES:
            vals = [v for r in sample_rows if (v := _to_float(r.get(var))) is not None]
            d = _describe(vals)
            res.append(
                {
                    "sample": sample_name,
                    "variable": var,
                    "label": label,
                    "n": d["n"],
                    "mean": _fmt(d["mean"], 3),
                    "sd": _fmt(d["sd"], 3),
                    "p25": _fmt(d["p25"], 3),
                    "median": _fmt(d["median"], 3),
                    "p75": _fmt(d["p75"], 3),
                    "p95": _fmt(d["p95"], 3),
                    "max": _fmt(d["max"], 3),
                }
            )
        return res

    bank_stats = build_stats(bank_rows, "banks")
    all_stats = build_stats(all_rows, "all_sectors") if all_rows else None
    combined_stats = bank_stats + (all_stats or [])
    write_csv_atomic(
        output_dir / "summary_stats.csv",
        ["sample", "variable", "label", "n", "mean", "sd", "p25", "median", "p75", "p95", "max"],
        combined_stats,
    )

    # 3. Top AI-disclosing banks in end_year
    end_rows = [r for r in bank_rows if int(r["fiscal_year"]) == end_year and int(r.get("ai_sent_count") or 0) > 0]
    end_rows.sort(
        key=lambda r: (
            -int(r.get("ai_sent_count") or 0),
            -(_to_float(r.get("ai_sent_per_1k")) or 0.0),
            r.get("company_name") or "",
        )
    )
    top_banks = [
        {
            "cik": r["cik"],
            "company_name": r.get("company_name") or "",
            "sic": r.get("sic") or "",
            "ai_sent_count": int(r.get("ai_sent_count") or 0),
            "ai_sent_per_1k": _fmt(_to_float(r.get("ai_sent_per_1k")), 2),
            "ai_sent_actual_use": int(r.get("ai_sent_actual_use") or 0),
            "ai_sent_plan": int(r.get("ai_sent_plan") or 0),
            "ai_sent_risk_gov": int(r.get("ai_sent_risk_gov") or 0),
            "ai_sent_generic": int(r.get("ai_sent_generic") or 0),
            "ai_spec_mean": _fmt(_to_float(r.get("ai_spec_mean")), 2),
            "cheap_talk_ratio": _fmt(_to_float(r.get("cheap_talk_ratio")), 2),
        }
        for r in end_rows[:top_n]
    ]
    if top_banks:
        write_csv_atomic(output_dir / f"top_banks_{end_year}.csv", list(top_banks[0].keys()), top_banks)

    # 4. Charts (vector SVG, zero dependencies)
    fig1_series: list[dict[str, Any]] = [
        {
            "label": "U.S. Banks (Validated AI)",
            "color": "#1d4ed8",
            "values": [bank_yearly[y]["ai_any_pct"] for y in years],
            "end_label_dy": -10,
        },
        {
            "label": "U.S. Banks (Actual Use)",
            "color": "#059669",
            "dash": "5,4",
            "values": [bank_yearly[y]["actual_use_any_pct"] for y in years],
            "end_label_dy": -8,
        },
    ]
    if all_yearly:
        fig1_series.insert(
            1,
            {
                "label": "All SEC 10-K Filers (Validated AI)",
                "color": "#dc2626",
                "values": [all_yearly.get(y, {}).get("ai_any_pct", 0.0) for y in years],
                "end_label_dy": 14,
            },
        )
    fig1_svg = _svg_line_chart(
        title=f"Share of SEC 10-K Filings Disclosing AI (FY {start_year}–{end_year})",
        subtitle="LLM-validated AI disclosure (ai_any = 1) vs. concrete Actual Use; banks overtake all sectors in FY 2024–2025.",
        years=years,
        series=fig1_series,
        y_label="Share of Filings (%)",
        y_max=90.0,
    )
    write_text_atomic(output_dir / "fig1_ai_adoption_banks_vs_all.svg", fig1_svg)

    recent_years = [y for y in years if y >= max(start_year, 2016)]
    fig2_svg = _svg_stacked_bar_chart(
        title=f"U.S. Bank AI Disclosure Sentences by Content Type (FY {recent_years[0]}–{recent_years[-1]})",
        subtitle="Total validated AI sentences per fiscal year across Risk & Governance, Generic Boilerplate, Plan/Investment, and Actual Use.",
        years=recent_years,
        categories=[
            {
                "label": "Risk & Governance",
                "color": "#3b82f6",
                "values": [bank_yearly[y]["sent_risk_gov"] for y in recent_years],
            },
            {
                "label": "Generic Boilerplate",
                "color": "#94a3b8",
                "values": [bank_yearly[y]["sent_generic"] for y in recent_years],
            },
            {
                "label": "Plan / Investment",
                "color": "#f59e0b",
                "values": [bank_yearly[y]["sent_plan"] for y in recent_years],
            },
            {
                "label": "Actual Use",
                "color": "#10b981",
                "values": [bank_yearly[y]["sent_actual_use"] for y in recent_years],
            },
        ],
        y_label="Validated AI Sentences",
    )
    write_text_atomic(output_dir / "fig2_bank_content_composition.svg", fig2_svg)

    fig3_svg = _svg_line_chart(
        title=f"U.S. Bank AI Disclosure by Technology Subcategory (FY {recent_years[0]}–{recent_years[-1]})",
        subtitle="Share of bank 10-Ks with at least one validated AI sentence in each keyword subcategory.",
        years=recent_years,
        series=[
            {
                "label": label,
                "color": color,
                "values": [bank_yearly[y][f"{col}_pct"] for y in recent_years],
                "end_label_dy": -7 if idx % 2 == 0 else 12,
            }
            for idx, (col, label, color) in enumerate(SUBCAT_SERIES)
        ],
        y_label="Share of Bank Filings (%)",
        y_max=90.0,
    )
    write_text_atomic(output_dir / "fig3_bank_subcategories.svg", fig3_svg)

    # 5. Markdown, LaTeX, and self-contained HTML report
    unique_bank_ciks = len({r["cik"] for r in bank_rows})
    unique_all_ciks = len({r["cik"] for r in all_rows})
    summary_md = _render_summary_markdown(
        bank_stats,
        all_stats,
        top_banks,
        start_year=start_year,
        end_year=end_year,
        n_banks=len(bank_rows),
        n_all=len(all_rows),
    )
    write_text_atomic(output_dir / "summary_stats.md", summary_md)
    write_text_atomic(
        output_dir / "summary_stats.tex",
        _render_summary_latex(bank_stats, start_year=start_year, end_year=end_year, n_banks=len(bank_rows)),
    )
    html_report = _render_html_report(
        start_year=start_year,
        end_year=end_year,
        n_banks=len(bank_rows),
        unique_bank_ciks=unique_bank_ciks,
        n_all=len(all_rows),
        unique_all_ciks=unique_all_ciks,
        fig1_svg=fig1_svg,
        fig2_svg=fig2_svg,
        fig3_svg=fig3_svg,
        bank_stats=bank_stats,
        top_banks=top_banks,
        bank_fy_end=bank_yearly.get(end_year),
        all_fy_end=all_yearly.get(end_year),
    )
    write_text_atomic(output_dir / "ai_disclosure_summary_report.html", html_report)

    summary_json = {
        "banks_csv": str(banks_csv),
        "all_csv": str(all_csv) if all_rows else None,
        "output_dir": str(output_dir),
        "fiscal_year_range": [start_year, end_year],
        "banks_rows": len(bank_rows),
        "banks_unique_ciks": unique_bank_ciks,
        "all_rows": len(all_rows),
        "all_unique_ciks": unique_all_ciks,
        "top_banks_count": len(top_banks),
        "outputs": {
            "html_report": str(output_dir / "ai_disclosure_summary_report.html"),
            "summary_stats_csv": str(output_dir / "summary_stats.csv"),
            "summary_stats_md": str(output_dir / "summary_stats.md"),
            "summary_stats_tex": str(output_dir / "summary_stats.tex"),
            "yearly_trends_csv": str(output_dir / "yearly_trends.csv"),
            "fig1_svg": str(output_dir / "fig1_ai_adoption_banks_vs_all.svg"),
            "fig2_svg": str(output_dir / "fig2_bank_content_composition.svg"),
            "fig3_svg": str(output_dir / "fig3_bank_subcategories.svg"),
        },
    }
    write_json_atomic(output_dir / "report_manifest.json", summary_json)
    return summary_json
