"""Small server-drawn charts: plain SVG, coloured through CSS classes, no script."""

from __future__ import annotations

from typing import Any, Sequence

from markupsafe import Markup, escape

SERIES = 8  # CSS has .series-0 .. .series-7


def sim_class(value: float | None) -> str:
    """CSS class for a similarity cell: sim-0 (unrelated) .. sim-9 (identical)."""
    if value is None:
        return "sim-none"
    return f"sim-{max(0, min(9, int(float(value) * 10)))}"


def bar(value: float, maximum: float, cls: str = "bar-fill", width: int = 120) -> Markup:
    """A horizontal bar, `value` of `maximum`."""
    share = 0.0 if maximum <= 0 else max(0.0, min(1.0, value / maximum))
    return Markup(
        f'<svg class="bar" viewBox="0 0 {width} 10" width="{width}" height="10" role="img" '
        f'aria-label="{share:.0%}"><rect class="bar-track" width="{width}" height="10" rx="2"/>'
        f'<rect class="{escape(cls)}" width="{share * width:.1f}" height="10" rx="2"/></svg>')


def drift_chart(history: Sequence[dict[str, Any]], width: int = 720, height: int = 220) -> Markup:
    """Drift per model over runs: one line per model, x = run order, y = drift."""
    points = sorted((h for h in history if h.get("drift") is not None),
                    key=lambda h: (h.get("created_at") or "", h.get("run_id") or 0))
    if not points:
        return Markup("")
    runs = list(dict.fromkeys(p["run_id"] for p in points))
    models = list(dict.fromkeys(p["model"] for p in points))
    top = max(max(float(p["drift"]) for p in points), 0.05)
    left, right, upper, lower = 44, 12, 10, 26
    span_x, span_y = width - left - right, height - upper - lower

    def x(run: Any) -> float:
        return left + (span_x / 2 if len(runs) == 1 else span_x * runs.index(run) / (len(runs) - 1))

    def y(value: float) -> float:
        return upper + span_y * (1 - float(value) / top)

    out = [f'<svg class="chart" viewBox="0 0 {width} {height}" role="img" '
           f'aria-label="Drift per model over {len(runs)} runs">']
    for step in range(5):
        value = top * step / 4
        out.append(f'<line class="grid" x1="{left}" x2="{width - right}" y1="{y(value):.1f}" '
                   f'y2="{y(value):.1f}"/><text class="tick" x="{left - 6}" y="{y(value) + 4:.1f}" '
                   f'text-anchor="end">{value:.2f}</text>')
    out.append(f'<text class="tick" x="{left}" y="{height - 6}">run {escape(runs[0])}</text>')
    if len(runs) > 1:
        out.append(f'<text class="tick" x="{width - right}" y="{height - 6}" text-anchor="end">'
                   f'run {escape(runs[-1])}</text>')
    for index, model in enumerate(models):
        mine = [p for p in points if p["model"] == model]
        coords = " ".join(f"{x(p['run_id']):.1f},{y(p['drift']):.1f}" for p in mine)
        cls = f"series-{index % SERIES}"
        if len(mine) > 1:
            out.append(f'<polyline class="line {cls}" points="{coords}"/>')
        for p in mine:
            out.append(f'<circle class="dot {cls}" cx="{x(p["run_id"]):.1f}" cy="{y(p["drift"]):.1f}" '
                       f'r="3"><title>{escape(model)}, run {escape(p["run_id"])}: '
                       f'{float(p["drift"]):.4f}</title></circle>')
    out.append("</svg>")
    return Markup("".join(out))
