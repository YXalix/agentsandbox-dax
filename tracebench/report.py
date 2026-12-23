"""Paper-style self-contained HTML + SVG + 2x PNG report generator."""

from __future__ import annotations

import argparse
import html
import json
import math
from pathlib import Path
import re
import shutil
import statistics
import subprocess

PALETTE = ["#0072B2", "#D55E00", "#009E73", "#CC79A7", "#E69F00", "#56B4E9", "#6B7280", "#8B5CF6"]
INK = "#1f2937"
MUTED = "#6b7280"
GRID = "#e5e7eb"
GREEN = "#00876c"
RED = "#c81e1e"
BLUE = "#0072B2"


def esc(s):
    return html.escape(str(s), quote=True)


def geomean(vals):
    vals = [v for v in vals if v is not None and v > 0]
    return math.exp(sum(math.log(v) for v in vals) / len(vals)) if vals else None


def short_stem(stem: str, max_len: int = 22):
    s = str(stem)
    return s if len(s) <= max_len else s[: max_len - 1] + "…"


def wrap_lines(s: str, max_chars: int = 14, max_lines: int = 3):
    s = str(s).strip()
    if len(s) <= max_chars:
        return [s]
    tokens = s.split("-")
    lines, cur = [], ""
    for t in tokens:
        cand = f"{cur}-{t}" if cur else t
        if cur and len(cand) > max_chars:
            lines.append(cur)
            cur = t
        else:
            cur = cand
    if cur:
        lines.append(cur)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        last = lines[-1]
        lines[-1] = (last[: max(1, max_chars - 2)] + "..") if len(last) > max_chars else last
    return lines or [""]


def nice_ticks(lo_raw, hi_raw, target=5):
    if not math.isfinite(lo_raw) or not math.isfinite(hi_raw):
        lo_raw, hi_raw = 0.0, 1.0
    if hi_raw < lo_raw:
        lo_raw, hi_raw = hi_raw, lo_raw
    span = (hi_raw - lo_raw) or 1.0
    raw_step = span / max(1, target)
    mag = 10 ** math.floor(math.log10(raw_step))
    norm = raw_step / mag
    step = mag * (1 if norm <= 1 else 2 if norm <= 2 else 5 if norm <= 5 else 10)
    lo = math.floor(lo_raw / step) * step
    hi = math.ceil(hi_raw / step) * step
    if lo_raw >= 0:
        lo = max(0.0, lo)
    if abs(hi - lo) < 1e-12:
        hi = lo + step
    ticks = []
    t = lo
    for _ in range(200):
        if t > hi + step * 1e-6:
            break
        ticks.append(0.0 if abs(t) < step * 1e-9 else t)
        t += step
    decimals = 2 if step < 0.1 else (1 if step < 1 else 0)
    return lo, (ticks[-1] if ticks else hi), ticks, decimals


def compact_num(v):
    if v is None:
        return "-"
    a = abs(v)
    if a >= 10000:
        return f"{v / 1000:.1f}k"
    if a >= 100:
        return f"{v:.0f}"
    if a >= 10:
        return f"{v:.1f}"
    return f"{v:.2f}"


class Svg:
    def __init__(self, w: float, h: float):
        self.w = w
        self.h = h
        self.parts = []

    def _attrs(self, **kw):
        out = []
        for k, v in kw.items():
            if v is None:
                continue
            k = k.replace("_", "-")
            out.append(f'{k}="{esc(v)}"')
        return " ".join(out)

    def rect(self, x, y, w, h, fill, stroke=None, sw=1, rx=0, opacity=None, dash=None):
        self.parts.append(
            f'<rect {self._attrs(x=f"{x:.2f}", y=f"{y:.2f}", width=f"{max(0,w):.2f}", height=f"{max(0,h):.2f}", fill=fill, stroke=stroke, stroke_width=sw if stroke else None, rx=rx or None, opacity=opacity, stroke_dasharray=dash)}/>'
        )

    def line(self, x1, y1, x2, y2, stroke=GRID, sw=1, dash=None, opacity=None):
        self.parts.append(f'<line {self._attrs(x1=f"{x1:.2f}", y1=f"{y1:.2f}", x2=f"{x2:.2f}", y2=f"{y2:.2f}", stroke=stroke, stroke_width=sw, stroke_dasharray=dash, opacity=opacity)}/>')

    def path(self, d, stroke=BLUE, sw=2, fill="none", dash=None, opacity=None):
        self.parts.append(f'<path {self._attrs(d=d, fill=fill, stroke=stroke, stroke_width=sw, stroke_dasharray=dash, opacity=opacity, stroke_linejoin="round", stroke_linecap="round")}/>')

    def polygon(self, points, fill, opacity=0.2):
        pts = " ".join(f"{x:.2f},{y:.2f}" for x, y in points)
        self.parts.append(f'<polygon {self._attrs(points=pts, fill=fill, opacity=opacity, stroke="none")}/>')

    def text(self, x, y, s, size=11, fill=INK, weight=None, anchor="middle", rotate=None):
        tr = f"rotate({rotate:.1f} {x:.2f} {y:.2f})" if rotate is not None else None
        self.parts.append(f'<text {self._attrs(x=f"{x:.2f}", y=f"{y:.2f}", font_size=size, fill=fill, font_weight=weight, text_anchor=anchor, transform=tr)}>{esc(s)}</text>')

    def render(self):
        return (
            f'<?xml version="1.0" encoding="UTF-8"?>\n'
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{self.w:.0f}" height="{self.h:.0f}" viewBox="0 0 {self.w:.0f} {self.h:.0f}" '
            f'font-family="DejaVu Sans, Helvetica Neue, Arial, sans-serif">\n'
            f'<rect width="100%" height="100%" fill="#ffffff"/>\n'
            + "\n".join(self.parts)
            + "\n</svg>\n"
        )


def draw_legend_flow(svg: Svg, x0, y0, max_w, items, size=10.5, line_h=19):
    x, y = x0, y0
    for text, col, dash in items:
        w_est = len(str(text)) * (size * 0.62) + 36
        if x > x0 and x + w_est > x0 + max_w:
            x = x0
            y += line_h
        svg.line(x, y - 3.5, x + 24, y - 3.5, stroke=col, sw=2.6, dash=dash)
        svg.text(x + 29, y, text, size=size, fill=INK, anchor="start")
        x += w_est + 8
    return y + line_h


def draw_bar_panel(svg: Svg, px, py, pw, ph, labels, series, y_label, subcaption,
                   baseline_idx=0, badge_mode=None):
    """series: list of (name, color, [values]); badges compare baseline vs the other bar when len==2."""
    all_vals = [v for _, _, vals in series for v in vals if v is not None and math.isfinite(v)]
    lo_raw = min(all_vals + [0.0])
    hi_raw = max(all_vals + [0.0])
    span = (hi_raw - lo_raw) or 1.0
    n_s = max(1, len(series))
    pad_top = span * (0.34 if (badge_mode and n_s == 2) or n_s >= 4 else 0.18)
    y_lo_raw = min(0.0, lo_raw - span * 0.1) if lo_raw < 0 else 0.0
    y_lo, y_hi, ticks, dec = nice_ticks(y_lo_raw, hi_raw + pad_top, 5)
    if y_lo_raw >= 0:
        y_lo = 0.0
        ticks = [t for t in ticks if t >= 0] or [0.0, y_hi]
        y_hi = max(ticks)

    def ymap(v):
        return py + ph - (v - y_lo) / ((y_hi - y_lo) or 1.0) * ph

    for t in ticks:
        yy = ymap(t)
        if yy < py - 1 or yy > py + ph + 1:
            continue
        svg.line(px, yy, px + pw, yy, stroke=GRID if abs(t) > 1e-9 else "#9ca3af", sw=0.9 if abs(t) > 1e-9 else 1.2)
        lab = f"{t:.{dec}f}" if dec else f"{t:.0f}"
        svg.text(px - 9, yy + 4, lab, size=10, fill=MUTED, anchor="end")
    svg.text(px - 54, py + ph / 2, y_label, size=11, fill=INK, weight="bold", rotate=-90)
    svg.line(px, py, px, py + ph, stroke="#9ca3af", sw=1)
    svg.line(px, py + ph, px + pw, py + ph, stroke="#9ca3af", sw=1)

    n_cat = max(1, len(labels))
    gw = pw / n_cat
    group_w = min(gw * 0.84, n_s * 36.0)
    slot = group_w / n_s
    bar_w = max(3.0, slot * 0.84)
    base_y = ymap(0.0)
    non_idx = (1 if baseline_idx == 0 else 0) if n_s >= 2 else 0

    for i, lab in enumerate(labels):
        cx = px + gw * (i + 0.5)
        gx0 = cx - group_w / 2
        tops = []
        for s_idx, (_, col, vals) in enumerate(series):
            v = vals[i] if i < len(vals) and vals[i] is not None else None
            if v is None:
                continue
            bx = gx0 + s_idx * slot + (slot - bar_w) / 2
            vy = ymap(v)
            top = min(vy, base_y)
            hh = max(1.0, abs(base_y - vy))
            svg.rect(bx, top, bar_w, hh, col, rx=1.5)
            if n_s >= 4:
                svg.text(bx + bar_w / 2 + 3, top - 4, compact_num(v), size=9, fill=INK, anchor="start", rotate=-90)
            else:
                svg.text(bx + bar_w / 2, top - 4 if v >= 0 else top + hh + 11, compact_num(v), size=9.2, fill=INK)
            if v >= 0:
                tops.append(top)

        if badge_mode and n_s == 2 and gw >= 100 and tops:
            bv = series[baseline_idx][2][i] if i < len(series[baseline_idx][2]) else None
            cv = series[non_idx][2][i] if i < len(series[non_idx][2]) else None
            if bv and cv and bv > 0 and cv > 0:
                if badge_mode == "ratio":
                    ratio = bv / cv
                    txt = f"{ratio:.2f}x"
                    col = GREEN if ratio >= 1.0 else RED
                else:
                    save = (bv - cv) / bv * 100.0
                    txt = f"save {save:.0f}%" if save >= 0 else f"+{-save:.0f}%"
                    col = GREEN if save >= 0 else RED
                svg.text(cx, max(py + 10, min(tops) - 26), txt, size=10.5, weight="bold", fill=col)

        max_chars = max(10, int(gw / 6.2))
        for k, ln in enumerate(wrap_lines(lab, max_chars=max_chars, max_lines=3)):
            svg.text(cx, py + ph + 16 + k * 12, ln, size=9.6, fill=INK)
    svg.text(px + pw / 2, py + ph + 58, subcaption, size=11, weight="bold", fill="#374151")


def draw_xy_panel(svg: Svg, px, py, pw, ph, xmax, ymax, x_label, y_label, label_ticks=True):
    x_lo, x_hi, xticks, _ = nice_ticks(0.0, max(xmax, 1e-6), 6)
    x_hi = max(x_hi, xmax * 1.001, 1e-6)
    y_lo, y_hi, yticks, ydec = nice_ticks(0.0, max(ymax, 1e-6), 5)

    def xmap(v):
        return px + max(0.0, min(1.0, v / x_hi)) * pw

    def ymap(v):
        return py + ph - max(0.0, min(y_hi, v)) / (y_hi or 1.0) * ph

    for t in yticks:
        yy = ymap(t)
        svg.line(px, yy, px + pw, yy, stroke=GRID, sw=0.9)
        if label_ticks:
            svg.text(px - 9, yy + 4, f"{t:.{ydec}f}" if ydec else f"{t:.0f}", size=9.8, fill=MUTED, anchor="end")
    if label_ticks:
        for t in xticks:
            if t < -1e-9 or t > x_hi * 1.02:
                continue
            xx = xmap(t)
            svg.line(xx, py, xx, py + ph, stroke="#f3f4f6", sw=0.8)
            svg.text(xx, py + ph + 15, f"{t:.0f}", size=10, fill=MUTED)
    if y_label:
        svg.text(px - 54, py + ph / 2, y_label, size=10.5, fill=INK, weight="bold", rotate=-90)
    if x_label:
        svg.text(px + pw / 2, py + ph + 33, x_label, size=10.5, fill=MUTED)
    svg.line(px, py, px, py + ph, stroke="#9ca3af", sw=1)
    svg.line(px, py + ph, px + pw, py + ph, stroke="#9ca3af", sw=1)
    return xmap, ymap, y_hi, x_hi, yticks, ydec


def load_jsonl(path):
    rows = []
    p = Path(path)
    if p.is_file():
        with open(p) as f:
            for line in f:
                if line.strip():
                    try:
                        rows.append(json.loads(line))
                    except json.JSONDecodeError:
                        pass
    return rows


def render_svg_png(svg: Svg, name: str, fig_dir: Path, rsvg: str | None):
    svg_path = fig_dir / f"{name}.svg"
    svg_path.write_text(svg.render(), encoding="utf-8")
    png_name = None
    if rsvg:
        png_path = fig_dir / f"{name}.png"
        try:
            p = subprocess.run([rsvg, "-z", "2", "-b", "white", "-o", str(png_path), str(svg_path)],
                               capture_output=True, text=True, timeout=120)
            if p.returncode == 0 and png_path.is_file():
                png_name = png_path.name
        except Exception:
            png_name = None
    return svg_path.name, png_name


def slugify(stem, used):
    base = re.sub(r"[^A-Za-z0-9_.-]+", "-", stem)[:90] or "trace"
    c = base
    k = 2
    while c in used:
        c = f"{base}-{k}"
        k += 1
    used.add(c)
    return c


def compute_aggregate(comparisons, labels, baseline):
    valid = [c for c in comparisons if c.get("aggregate_valid")]
    excluded = []
    for c in comparisons:
        if c.get("aggregate_valid"):
            continue
        reasons = list(c.get("work_divergence") or [])
        if not c.get("completed_ok", True):
            reasons.append("有后端未全部完成并发副本")
        if any(b.get("host_mem_guard_triggered") for b in (c.get("backends") or {}).values()):
            reasons.append("触发宿主内存保护阈值")
        excluded.append({"stem": c["stem"], "reasons": reasons or ["不可比"]})

    per_backend = {}
    for l in labels:
        if l == baseline:
            continue
        w_ratios, c_ratios, rss_sv, pss_sv, mpss_sv, rcm = [], [], [], [], [], []
        for c in valid:
            vb = (c.get("vs_baseline") or {}).get(l) or {}
            if vb.get("wall_speedup"):
                w_ratios.append(vb["wall_speedup"])
            if vb.get("cpu_ratio"):
                c_ratios.append(vb["cpu_ratio"])
            if vb.get("peak_rss_save_pct") is not None:
                rss_sv.append(vb["peak_rss_save_pct"])
            if vb.get("peak_pss_save_pct") is not None:
                pss_sv.append(vb["peak_pss_save_pct"])
            if vb.get("mean_pss_save_pct") is not None:
                mpss_sv.append(vb["mean_pss_save_pct"])
            if vb.get("rc_match_pct") is not None:
                rcm.append(vb["rc_match_pct"])
        per_backend[l] = {
            "traces_used": len(w_ratios),
            "wall_speedup_gm": geomean(w_ratios),
            "cpu_ratio_gm": geomean(c_ratios),
            "peak_rss_save_mean_pct": statistics.fmean(rss_sv) if rss_sv else None,
            "peak_pss_save_mean_pct": statistics.fmean(pss_sv) if pss_sv else None,
            "mean_pss_save_mean_pct": statistics.fmean(mpss_sv) if mpss_sv else None,
            "rc_match_min_pct": min(rcm) if rcm else None,
        }

    return {
        "valid_count": len(valid),
        "total_count": len(comparisons),
        "excluded": excluded,
        "vs_baseline": per_backend,
    }


def breakdown_series_for(kind: str):
    if kind == "picobox":
        return [
            ("guest RAM RSS", "guest_ram_rss_sum_bytes", "#0072B2", None, 2.0),
            ("file region RSS", "file_region_rss_sum_bytes", "#009E73", None, 2.0),
            ("file region PSS", "file_region_pss_sum_bytes", "#009E73", "6,4", 1.8),
            ("guest RAM alloc", "guest_ram_alloc_sum_bytes", "#1e3a8a", "3,3", 1.5),
        ]
    if kind == "agentenv":
        return [
            ("total RSS (guest RAM)", "rss_total_sum_bytes", "#0072B2", None, 2.0),
        ]
    return [
        ("guest RAM RSS", "guest_ram_rss_sum_bytes", "#0072B2", None, 2.0),
        ("shared file/pmem RSS", "file_region_rss_sum_bytes", "#009E73", None, 1.9),
        ("shared file/pmem PSS", "file_region_pss_sum_bytes", "#009E73", "6,4", 1.7),
    ]


def build_trace_ts_svg(stem, conc, labels, label_kinds, label_colors, groups_by_label, series_rows):
    svg = Svg(1240, 100)
    y = 24.0
    svg.text(620, y, f"{conc}-sandbox concurrent replay: {stem}", size=16, weight="bold")
    y += 26

    # Panel (a): sum RSS and sum PSS
    leg_a = []
    for l in labels:
        col = label_colors[l]
        leg_a.append((f"{l} ΣRSS", col, None))
        if label_kinds.get(l) != "agentenv":
            leg_a.append((f"{l} ΣPSS", col, "6,4"))
    y = draw_legend_flow(svg, 92, y, 1100, leg_a, size=10.5)
    y += 12
    pa_h = 220
    windows = {}
    xmax = 1.0
    ymax_a = 1.0
    for l in labels:
        g = groups_by_label.get(l)
        if not g:
            continue
        rows = [r for r in series_rows.get(l, []) if 0 <= r.get("t_rel_sec", -1) <= g["group_wall_sec"] + 0.5]
        windows[l] = rows
        xmax = max(xmax, g["group_wall_sec"])
        for r in rows:
            ymax_a = max(ymax_a, (r.get("rss_total_sum_bytes") or 0) / 2**20)
            if label_kinds.get(l) != "agentenv":
                ymax_a = max(ymax_a, (r.get("pss_total_sum_bytes") or 0) / 2**20)
    xmax *= 1.03
    xmap_a, ymap_a, _, x_hi_a, _, _ = draw_xy_panel(svg, 92, y, 1080, pa_h, xmax, ymax_a * 1.12,
                                                    "Time since common release (s)", "Group sum (MiB)")

    for l in labels:
        rows = windows.get(l, [])
        col = label_colors[l]
        pts = [(xmap_a(r["t_rel_sec"]), ymap_a((r.get("rss_total_sum_bytes") or 0) / 2**20)) for r in rows]
        if len(pts) >= 2:
            svg.path("M " + " L ".join(f"{px:.2f} {py:.2f}" for px, py in pts), col, sw=2.1)
        if label_kinds.get(l) != "agentenv":
            pts2 = [(xmap_a(r["t_rel_sec"]), ymap_a((r.get("pss_total_sum_bytes") or 0) / 2**20)) for r in rows]
            if len(pts2) >= 2:
                svg.path("M " + " L ".join(f"{px:.2f} {py:.2f}" for px, py in pts2), col, sw=1.7, dash="6,4")
    svg.text(632, y + pa_h + 52, f"(a) VMM sum RSS (solid) and sum PSS (dashed) across {conc} sandboxes; each curve ends at its group makespan",
             size=11.2, weight="bold", fill="#374151")
    y += pa_h + 78

    # Panel (b): per-backend memory breakdown small multiples with exact shared grid ticks
    n_b = max(1, len(labels))
    gap = 24
    sub_x0 = 92
    total_w = 1080
    sub_w = (total_w - gap * (n_b - 1)) / n_b
    b_series = {}
    max_b_val = 1.0
    for l in labels:
        kind = label_kinds.get(l, "asdax")
        defs = breakdown_series_for(kind)
        rows = windows.get(l, [])
        if kind == "asdax" and any((r.get("pmem_private_rss_sum_bytes") or 0) > 0 for r in rows):
            defs = list(defs) + [("writable pmem RSS", "pmem_private_rss_sum_bytes", "#D55E00", None, 1.7)]
        cur = []
        for title, key, col, dash, sw in defs:
            pts = [(r["t_rel_sec"], (r.get(key) or 0) / 2**20) for r in rows if r.get(key) is not None]
            if pts:
                max_b_val = max(max_b_val, max(v for _, v in pts))
                cur.append((title, col, dash, sw, pts))
        b_series[l] = cur

    for i, l in enumerate(labels):
        lx = sub_x0 + i * (sub_w + gap)
        svg.text(lx + sub_w / 2, y, l, size=11, weight="bold", fill=label_colors[l])
    leg_y0 = y + 18
    max_leg_end = leg_y0
    for i, l in enumerate(labels):
        lx = sub_x0 + i * (sub_w + gap)
        leg = [(t, c, d) for t, c, d, _, _ in b_series[l]]
        ly = draw_legend_flow(svg, lx + 4, leg_y0, sub_w - 8, leg, size=9.2, line_h=14.5)
        max_leg_end = max(max_leg_end, ly)

    pb_top = max_leg_end + 10
    pb_h = 200
    _, y_hi_b, yticks_b, ydec_b = nice_ticks(0.0, max_b_val * 1.12, 4)

    def ymap_b(v):
        return pb_top + pb_h - max(0.0, min(y_hi_b, v)) / (y_hi_b or 1.0) * pb_h

    for i, l in enumerate(labels):
        lx = sub_x0 + i * (sub_w + gap)
        for t in yticks_b:
            yy = ymap_b(t)
            svg.line(lx, yy, lx + sub_w, yy, stroke=GRID, sw=0.8)
            if i == 0:
                svg.text(lx - 8, yy + 4, f"{t:.{ydec_b}f}" if ydec_b else f"{t:.0f}", size=9.2, fill=MUTED, anchor="end")
        for xv in (0.0, x_hi_a * 0.5):
            xx = lx + (xv / x_hi_a) * sub_w
            svg.line(xx, pb_top, xx, pb_top + pb_h, stroke="#f3f4f6", sw=0.8)
        svg.line(lx, pb_top, lx, pb_top + pb_h, stroke="#9ca3af", sw=1)
        svg.line(lx, pb_top + pb_h, lx + sub_w, pb_top + pb_h, stroke="#9ca3af", sw=1)
        for title, col, dash, sw, pts in b_series[l]:
            mapped = [(lx + max(0.0, min(1.0, x / x_hi_a)) * sub_w, ymap_b(v)) for x, v in pts]
            if len(mapped) >= 2:
                svg.path("M " + " L ".join(f"{px:.2f} {py:.2f}" for px, py in mapped), col, sw=sw, dash=dash)
    svg.text(sub_x0 - 50, pb_top + pb_h / 2, "Sum (MiB)", size=10, fill=INK, weight="bold", rotate=-90)
    svg.text(632, pb_top + pb_h + 33, f"(b) Per-backend internal memory split across {conc} sandboxes (subplots share one y-axis, MiB)",
             size=11.2, weight="bold", fill="#374151")
    y = pb_top + pb_h + 62

    # Panel (c): cumulative VMM CPU sum
    leg_c = [(f"{l} VMM CPU sum", label_colors[l], None) for l in labels]
    y = draw_legend_flow(svg, 92, y, 1100, leg_c, size=10.5)
    y += 12
    pc_h = 220
    c_pts_by = {}
    cmax = 1.0
    for l in labels:
        rows = windows.get(l, [])
        base_c = next((r["cpu_total_sec_sum"] for r in rows if r.get("cpu_total_sec_sum") is not None), 0.0)
        pts = [(r["t_rel_sec"], max(0.0, (r.get("cpu_total_sec_sum") or base_c) - base_c)) for r in rows if r.get("cpu_total_sec_sum") is not None]
        if pts:
            pts = [(0.0, 0.0)] + pts
            cmax = max(cmax, max(v for _, v in pts))
        c_pts_by[l] = pts
    _, ymap_c, y_hi_c, x_hi_c, _, _ = draw_xy_panel(svg, 92, y, 1080, pc_h, xmax, cmax * 1.12,
                                                    "Time since common release (s)", "Cumulative CPU (CPU·s)")
    for l in labels:
        pts = [
            (92 + max(0.0, min(1.0, x / x_hi_c)) * 1080, ymap_c(v))
            for x, v in c_pts_by[l]
        ]
        if len(pts) >= 2:
            svg.path("M " + " L ".join(f"{px:.2f} {py:.2f}" for px, py in pts), label_colors[l], sw=2.1)
    svg.text(632, y + pc_h + 52, f"(c) Cumulative VMM CPU time summed over {conc} replicas (flat segments = idle think-time; slopes = active execution)",
             size=11.2, weight="bold", fill="#374151")
    svg.h = y + pc_h + 76
    return svg


CSS = """
body { font-family: 'DejaVu Sans', 'Helvetica Neue', Arial, sans-serif; background: #f8fafc; color: #1f2937; margin: 0; }
.container { max-width: 1400px; margin: 0 auto; padding: 26px 24px 64px; }
h1 { margin: 0 0 8px; font-size: 25px; } h2 { margin: 0 0 10px; font-size: 19px; } h3 { margin: 16px 0 8px; font-size: 15px; }
.card { background: #fff; border: 1px solid #e5e7eb; border-radius: 10px; padding: 18px 22px; margin: 18px 0; box-shadow: 0 1px 2px rgba(0,0,0,0.03); }
.stats { display: grid; grid-template-columns: repeat(auto-fit, minmax(250px, 1fr)); gap: 14px; margin: 18px 0; }
.stat { background: #fff; border: 1px solid #e5e7eb; border-radius: 10px; padding: 16px 18px; }
.stat-val { font-size: 24px; font-weight: 700; color: #0072B2; }
.stat-title { font-weight: 600; margin-top: 5px; font-size: 13.5px; }
.muted { color: #6b7280; } .small { font-size: 12px; }
.table-wrap { width: 100%; overflow-x: auto; max-height: 76vh; overflow-y: auto; }
table { border-collapse: separate; border-spacing: 0; width: 100%; font-size: 12px; }
th, td { border-bottom: 1px solid #eef0f3; padding: 6px 8px; text-align: center; white-space: nowrap; }
th { background: #f9fafb; font-weight: 600; position: sticky; top: 0; z-index: 1; }
td.left { text-align: left; }
tr:hover td { background: #f3f8fc; }
.mono { font-family: 'DejaVu Sans Mono', monospace; font-size: 11px; }
.svg-wrap { overflow-x: auto; background: #fff; padding: 4px 0; }
.svg-wrap img { display: block; margin: 0 auto; }
.caption { color: #4b5563; font-size: 13px; margin: 8px 4px 0; line-height: 1.55; }
.fig-tools { font-size: 13px; margin-bottom: 6px; } a { color: #0072B2; text-decoration: none; } a:hover { text-decoration: underline; }
.pos { color: #00876c; font-weight: 600; } .neg { color: #c81e1e; font-weight: 600; }
.warn-banner { background: #fffbeb; border: 1px solid #f59e0b; color: #92400e; border-radius: 8px; padding: 12px 16px; margin: 12px 0; font-size: 13px; }
.badge { display: inline-block; padding: 1px 7px; border-radius: 6px; background: #eef6ff; color: #0072B2; font-size: 11px; margin-right: 4px; }
details summary { cursor: pointer; font-size: 14.5px; font-weight: 600; margin: 8px 0; }
input.search { padding: 7px 10px; border: 1px solid #d1d5db; border-radius: 6px; font-size: 13px; width: 320px; margin-bottom: 8px; }
ul.tight li { margin: 5px 0; font-size: 13.5px; line-height: 1.5; }
"""

JS_FILTER = """
function filterTraceRows() {
  var q = document.getElementById('traceFilter').value.toLowerCase();
  var rows = document.querySelectorAll('#traceSummaryBody tr');
  rows.forEach(function(r) { r.style.display = r.textContent.toLowerCase().indexOf(q) >= 0 ? '' : 'none'; });
}
"""


def html_table(headers, rows):
    th = "".join(f"<th>{esc(h)}</th>" for h in headers)
    return f'<div class="table-wrap"><table><thead><tr>{th}</tr></thead><tbody>{"".join(rows)}</tbody></table></div>'


def fmt(v, digits=1, signed=False):
    if v is None:
        return "-"
    return f"{v:+,.{digits}f}" if signed else f"{v:,.{digits}f}"


def badge_ratio(v):
    if v is None:
        return "-"
    return f'<span class="{"pos" if v >= 1.0 else "neg"}">{v:.2f}x</span>'


def badge_save(v):
    if v is None:
        return "-"
    return f'<span class="{"pos" if v >= 0 else "neg"}">{v:+.1f}%</span>'


def build_trace_page(out_dir: Path, stem, slug, labels, label_colors, groups_by_label,
                     comp, svg_name, png_name, conc):
    base_label = comp["baseline"]
    gs = [groups_by_label[l] for l in labels if l in groups_by_label]
    m = comp["backends"]

    cards = []
    for l in labels:
        vb = comp["vs_baseline"].get(l) or {}
        ml = m.get(l) or {}
        if l == base_label:
            val = f"{ml.get('group_wall_sec', 0):.2f}s · {ml.get('traj_cpu_total_sec_sum', 0):.1f} CPU·s"
            sub = f"基线：ΣRSS 峰值 {ml.get('peak_sum_rss_mib', 0):.0f} MiB / ΣPSS {ml.get('peak_sum_pss_mib', 0):.0f} MiB"
        else:
            val = f"wall {vb.get('wall_speedup') or 0:.3f}x · CPU {vb.get('cpu_ratio') or 0:.3f}x"
            sub = f"ΣPSS 峰值节省 {fmt(vb.get('peak_pss_save_pct'), 1, True)}% · ΣRSS 节省 {fmt(vb.get('peak_rss_save_pct'), 1, True)}%"
        cards.append(
            f'<div class="stat"><div class="stat-val" style="color:{label_colors[l]}">{esc(val)}</div>'
            f'<div class="stat-title">{esc(l)}</div><div class="muted small">{esc(sub)}</div></div>'
        )

    warns = []
    if comp.get("work_divergence"):
        warns.append("工作量分叉警告（已从顶部几何均值聚合排除）：" + "；".join(comp["work_divergence"]))
    for g in gs:
        if g["replicas_completed"] != g["concurrency"]:
            warns.append(f"{g['backend']} 副本完成数 {g['replicas_completed']}/{g['concurrency']} 不足")
        if g.get("host_mem_guard_triggered"):
            warns.append(f"{g['backend']} 触发了宿主最低 MemAvailable 保护阈值")

    rep_rows = []
    for i in range(conc):
        cells = [f"<td>#{i}</td>"]
        for g in gs:
            r = g["replicas"][i] if i < len(g["replicas"]) else {}
            cells.append(
                f"<td>{fmt(r.get('end_rel_sec'), 2)}</td><td>{fmt(r.get('traj_cpu_total_sec'), 2)}</td>"
                f"<td>{fmt((r.get('peak_rss_bytes') or 0)/2**20, 0)}</td><td>{fmt((r.get('peak_pss_bytes') or 0)/2**20, 0)}</td>"
                f"<td>{r.get('steps_recorded', 0)}{' / TO:' + str(r['timed_out_count']) if r.get('timed_out_count') else ''}</td>"
            )
        rep_rows.append("<tr>" + "".join(cells) + "</tr>")
    rep_head = (
        "<tr><th>副本</th>" + "".join(
            f'<th colspan="5" style="color:{label_colors[g["backend"]]}">{esc(g["backend"])}</th>' for g in gs
        ) + "</tr><tr>" + "<th>完成 s</th><th>CPU·s</th><th>峰RSS MiB</th><th>峰PSS MiB</th><th>步数/TO</th>" * len(gs) + "</tr>"
    )
    rep_table = f'<div class="table-wrap"><table><thead>{rep_head}</thead><tbody>{"".join(rep_rows)}</tbody></table></div>'

    n_steps = max((len(r["steps"]) for g in gs for r in g["replicas"]), default=0)
    step_rows = []
    for i in range(n_steps):
        per_l = []
        for l in labels:
            g = groups_by_label.get(l)
            s_i = [r["steps"][i] for r in (g["replicas"] if g else []) if i < len(r["steps"])]
            per_l.append(s_i)
        first_s = next((s[0] for s in per_l if s), None)
        cmd = first_s["action_preview"] if first_s else ""
        rcs_match = all(
            per_l[0][k]["rc"] == per_l[j][k]["rc"]
            for j in range(1, len(per_l)) for k in range(min(len(per_l[0]), len(per_l[j])))
        ) if all(per_l) else True
        be_vs = []
        if len(per_l) >= 2 and per_l[0]:
            for j in range(1, len(per_l)):
                pairs = min(len(per_l[0]), len(per_l[j]))
                n_be = sum(
                    1 for k in range(pairs)
                    if per_l[0][k].get("stdout_sha256") == per_l[j][k].get("stdout_sha256")
                    and per_l[0][k].get("stderr_sha256") == per_l[j][k].get("stderr_sha256")
                ) if pairs else 0
                be_vs.append(100.0 * n_be / pairs if pairs else None)
        row_cls = "" if rcs_match else ' style="background:#fef2f2"'
        row = [f"<td>{i}</td><td class='left mono'>{esc(cmd)}</td>"]
        for s_i in per_l:
            wmean = statistics.fmean(x["wall_sec"] for x in s_i) if s_i else None
            wmax = max((x["wall_sec"] for x in s_i), default=None)
            row.append(f"<td>{fmt(wmean, 2)} / {fmt(wmax, 2)}</td>")
        row.append(f"<td class='{'pos' if rcs_match else 'neg'}'>{'一致' if rcs_match else '不同'}</td>")
        row.append("<td>" + " / ".join(fmt(x, 0) + "%" for x in be_vs) + "</td>")
        step_rows.append(f"<tr{row_cls}>" + "".join(row) + "</tr>")

    step_head = (
        "<tr><th colspan='2'></th>" + "".join(f'<th style="color:{label_colors[l]}">{esc(l)} mean/max s</th>' for l in labels)
        + "<th colspan='2'></th></tr><tr><th>步</th><th>命令预览</th>"
        + "<th>mean/max s</th>" * len(labels) + "<th>rc 跨后端</th><th>字节全同(vs 第1后端)</th></tr>"
    )
    step_table = f'<div class="table-wrap"><table><thead>{step_head}</thead><tbody>{"".join(step_rows)}</tbody></table></div>'

    ref_notes = []
    for g in gs:
        ref_notes.append(
            f"<li><span class='badge' style='color:{label_colors[g['backend']]}'>{esc(g['backend'])}</span> "
            f"最低宿主 MemAvailable={fmt(g.get('host_mem_available_min_mib'))} MiB；宿主整机峰值内存增量(含 VMM 外 page cache)="
            f"{fmt(g.get('host_mem_used_peak_delta_mib'))} MiB；ublk daemon CPU 窗口增量={fmt(g.get('ublk_cpu_delta_sec'), 2)} CPU·s"
            + (f"，serve CPU 窗口增量={fmt(g.get('serve_cpu_delta_sec'), 2)} CPU·s" if g.get('serve_cpu_delta_sec') is not None else "")
            + (f"；ublk daemon 峰值 RSS={fmt(g.get('ublk_rss_max_mib'))} MiB" if g.get('ublk_rss_max_mib') is not None else "")
            + f"；N 沙箱并发就绪墙钟={fmt(g.get('prep_create_wall_sec'), 2)}s，销毁耗时={fmt(g.get('cleanup_sec'), 2)}s</li>"
        )

    page = f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>{esc(stem)} — tracebench detail</title><style>{CSS}</style></head>
<body><div class="container">
<p><a href="../report.html">← 返回总览报告</a></p>
<h1>{esc(stem)} <span class="muted">(x{conc} 并发)</span></h1>
<div class="muted">{esc(comp.get('workload_type') or '')} · 沙箱规格：{esc(gs[0].get('memory_limit') if gs else '')} RAM / {gs[0].get('vcpus') if gs else '-'} vCPU ·
延迟模式：{'跳过 delay_time' if gs and gs[0].get('skip_delays') else '保留 delay_time'} · 纯宿主机 /proc 采样（不在 guest 内执行任何采样命令）</div>
<div class="stats">{''.join(cards)}</div>
{''.join(f'<div class="warn-banner">{esc(w)}</div>' for w in warns)}
<div class="card">
  <h2>时间序列总览（跨后端）</h2>
  <div class="fig-tools"><a href="../figures/{esc(svg_name)}">SVG</a> · {f'<a href="../figures/{esc(png_name)}">PNG (2x)</a>' if png_name else 'PNG 未生成'}</div>
  <div class="svg-wrap"><img src="../figures/{esc(svg_name)}" alt="time series"></div>
</div>
<div class="card">
  <h2>共享辅助进程与宿主机内存参考</h2>
  <ul class="tight">{''.join(ref_notes)}</ul>
  <div class="caption">口径：ΣRSS/ΣPSS 为各 VMM 进程 RSS/PSS 对并发 N 个沙箱求和（PSS 对跨 VM 共享文件页按比例分摊，RSS 在每个映射者重复计入）；VMM 外的块设备 page cache 与 ublk daemon 内存不计入 VMM RSS，但会体现在宿主整机峰值内存增量与 ublk 参考行中。</div>
</div>
<div class="card"><h2>逐副本指标</h2>{rep_table}</div>
<div class="card"><details open><summary>逐步耗时与行为一致性（共 {n_steps} 步，点击折叠）</summary>{step_table}</details></div>
</div></body></html>"""
    (out_dir / f"{slug}.html").write_text(page, encoding="utf-8")


def generate_report(batch_dir: Path, baseline_override: str | None = None) -> dict:
    batch_dir = Path(batch_dir).resolve()
    meta_path = batch_dir / "batch_meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.is_file() else {}
    labels = [b["label"] for b in meta.get("backends", [])]
    label_kinds = {b["label"]: b.get("kind") for b in meta.get("backends", [])}
    conc = meta.get("concurrency", 8)

    groups_by_trace: dict[str, dict] = {}
    for p in sorted(batch_dir.glob("*/*/group_summary.json")):
        try:
            g = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        rel = p.parent.relative_to(batch_dir)
        g["group_dir_rel"] = str(rel)
        g["run_dir"] = str(p.parent)
        groups_by_trace.setdefault(g["stem"], {})[g["backend"]] = g
        if g["backend"] not in labels:
            labels.append(g["backend"])
        if label_kinds.get(g["backend"]) is None:
            label_kinds[g["backend"]] = g.get("backend_kind", "picobox")

    baseline = baseline_override or meta.get("baseline") or labels[0]
    if baseline not in labels and labels:
        baseline = labels[0]
    colors = {l: PALETTE[i % len(PALETTE)] for i, l in enumerate(labels)}

    from .runner import build_trace_comparison

    dataset_key = meta.get("dataset") or "swe-bench"
    is_osworld = dataset_key == "osworld"
    dataset_title = meta.get("dataset_title") or ("OSWorld" if is_osworld else "SWE-bench")
    meta_div = meta.get("work_divergence") or {}
    trace_stems = [t["stem"] for t in meta.get("traces", []) if t["stem"] in groups_by_trace]
    for s in groups_by_trace:
        if s not in trace_stems:
            trace_stems.append(s)

    comparisons = []
    for stem in trace_stems:
        g_by_l = groups_by_trace[stem]
        present = [l for l in labels if l in g_by_l]
        comparisons.append(build_trace_comparison(stem, present, g_by_l, baseline, meta_div, dataset=dataset_key))
    (batch_dir / "comparisons.json").write_text(json.dumps(comparisons, indent=2, ensure_ascii=False), encoding="utf-8")

    agg = compute_aggregate(comparisons, labels, baseline)
    fig_dir = batch_dir / "figures"
    fig_dir.mkdir(exist_ok=True)
    trace_dir = batch_dir / "traces"
    trace_dir.mkdir(exist_ok=True)
    rsvg = shutil.which("rsvg-convert")

    non_base = [l for l in labels if l != baseline]
    comp_by_stem = {c["stem"]: c for c in comparisons}

    # Figure 0: trace-count-independent aggregate summary
    fig0_paths = []
    if non_base:
        svg = Svg(1240, 445)
        svg.text(620, 26, f"Aggregate across {agg['valid_count']}/{agg['total_count']} comparable traces vs baseline {baseline}", size=14.5, weight="bold")

        def simple_bar_panel(px, title, items_vals, fmt_top, y_mode, ref_one=False):
            pw, py, ph = 340, 78, 265
            vals = [v for _, v in items_vals if v is not None]
            if y_mode == "ratio":
                lo, hi, ticks, dec = nice_ticks(0.0, max(vals + [1.0]) * 1.25, 5)
            else:
                lo, hi, ticks, dec = nice_ticks(min(vals + [0.0]) - 6, max(vals + [0.0]) + 8, 5)
            def ym(v):
                return py + ph - (v - lo) / ((hi - lo) or 1.0) * ph
            for t in ticks:
                yy = ym(t)
                svg.line(px, yy, px + pw, yy, stroke="#9ca3af" if abs(t) < 1e-9 else GRID)
                svg.text(px - 8, yy + 4, f"{t:.2f}" if y_mode == "ratio" else f"{t:.0f}%", size=9.5, fill=MUTED, anchor="end")
            if ref_one:
                y1 = ym(1.0)
                svg.line(px, y1, px + pw, y1, stroke="#374151", sw=1.3, dash="5,4")
                svg.text(px + pw, y1 - 5, "1.0x", size=9, fill="#374151", anchor="end")
            slot = pw / max(1, len(items_vals))
            bw = min(60, slot * 0.52)
            for i, (l, v) in enumerate(items_vals):
                cx = px + slot * (i + 0.5)
                if v is not None:
                    yy = ym(v)
                    top, hh = min(yy, ym(0)), max(1.0, abs(yy - ym(0)))
                    svg.rect(cx - bw / 2, top, bw, hh, colors[l], rx=3)
                    svg.text(cx, top - 6 if v >= 0 else top + hh + 12, fmt_top(v), size=11, weight="bold", fill=colors[l])
                for k, ln in enumerate(wrap_lines(l, max_chars=14, max_lines=2)):
                    svg.text(cx, py + ph + 18 + k * 13, ln, size=10)
            svg.text(px + pw / 2, py - 12, title, size=11, weight="bold")

        simple_bar_panel(55, "Wall speedup (baseline / backend)",
                         [(l, agg["vs_baseline"].get(l, {}).get("wall_speedup_gm")) for l in non_base],
                         lambda v: f"{v:.3f}x", "ratio", ref_one=True)
        simple_bar_panel(445, "CPU ratio (baseline / backend ΣCPU)",
                         [(l, agg["vs_baseline"].get(l, {}).get("cpu_ratio_gm")) for l in non_base],
                         lambda v: f"{v:.3f}x", "ratio", ref_one=True)
        simple_bar_panel(835, "Mean peak PSS saving vs baseline",
                         [(l, agg["vs_baseline"].get(l, {}).get("peak_pss_save_mean_pct")) for l in non_base],
                         lambda v: f"{v:+.1f}%", "save", ref_one=False)
        svg.text(620, 420, "Wall & CPU panels: bar > 1.0x = faster / less CPU than baseline. Memory panel: positive % = memory saved vs baseline.",
                 size=11, fill=MUTED)
        fig0_paths.append(render_svg_png(svg, "fig0_geomean_summary", fig_dir, rsvg))

    # Figures 1, 2, 3 paginated at 10 traces per page (never squish bars horizontally)
    page_size = 10
    chunks = [trace_stems[i:i + page_size] for i in range(0, len(trace_stems), page_size)] or [[]]
    fig1_files, fig2_files, fig3_files = [], [], []
    for page_i, stems in enumerate(chunks, 1):
        suffix = "" if len(chunks) == 1 else f"_part{page_i}"
        gw_px = max(115, 44 * len(labels) + 26)
        W = max(1120, 140 + len(stems) * gw_px)
        PW = W - 150
        short_labels = [short_stem(s, 24) for s in stems]
        base_idx = labels.index(baseline)

        svg = Svg(W, 765)
        svg.text(W / 2, 24, "Figure 1. Execution efficiency: group makespan wall time and trajectory VMM CPU sum",
                 size=14.5, weight="bold")
        draw_legend_flow(svg, 96, 48, W - 180, [(l, colors[l], None) for l in labels], size=11)
        wall_s = [(l, colors[l], [(groups_by_trace[s].get(l, {}).get("group_wall_sec")) for s in stems]) for l in labels]
        cpu_s = [(l, colors[l], [(groups_by_trace[s].get(l, {}).get("traj_cpu_total_sec_sum")) for s in stems]) for l in labels]
        draw_bar_panel(svg, 84, 82, PW, 250, short_labels, wall_s,
                       "Wall (s)", "(a) Group makespan wall time (lower is better; common barrier release)",
                       baseline_idx=base_idx, badge_mode="ratio")
        draw_bar_panel(svg, 84, 442, PW, 232, short_labels, cpu_s,
                       "ΣCPU (CPU·s)", "(b) Trajectory VMM CPU time summed over N sandboxes (lower is better; excludes idle gaps outside VMM CPU)",
                       baseline_idx=base_idx, badge_mode="ratio")
        fig1_files.append(render_svg_png(svg, f"fig1_wall_cpu{suffix}", fig_dir, rsvg))

        svg2 = Svg(W, 765)
        svg2.text(W / 2, 24, "Figure 2. Peak group memory footprint: ΣRSS vs ΣPSS across concurrent sandboxes",
                  size=14.5, weight="bold")
        draw_legend_flow(svg2, 96, 48, W - 180, [(l, colors[l], None) for l in labels], size=11)
        rss_s = [(l, colors[l], [(groups_by_trace[s].get(l, {}).get("peak_sum_rss_bytes") or 0) / 2**20 for s in stems]) for l in labels]
        pss_s = [(l, colors[l], [(groups_by_trace[s].get(l, {}).get("peak_sum_pss_bytes") or 0) / 2**20 for s in stems]) for l in labels]
        draw_bar_panel(svg2, 84, 82, PW, 250, short_labels, rss_s,
                       "Peak ΣRSS (MiB)", "(a) Peak sum of VMM process RSS (shared pages counted in every mapper)", badge_mode=None)
        draw_bar_panel(svg2, 84, 442, PW, 232, short_labels, pss_s,
                       "Peak ΣPSS (MiB)", "(b) Peak sum of VMM process PSS (shared pages weighted by 1/sharers)", badge_mode=None)
        fig2_files.append(render_svg_png(svg2, f"fig2_memory{suffix}", fig_dir, rsvg))

        svg3 = Svg(W, 765)
        svg3.text(W / 2, 24, "Figure 3. Host-wide memory impact and sustained group memory footprint", size=14.5, weight="bold")
        draw_legend_flow(svg3, 96, 48, W - 180, [(l, colors[l], None) for l in labels], size=11)
        hd_s = [(l, colors[l], [(groups_by_trace[s].get(l, {}).get("host_mem_used_peak_delta_mib")) for s in stems]) for l in labels]
        mp_s = [(l, colors[l], [(groups_by_trace[s].get(l, {}).get("mean_sum_pss_bytes") or 0) / 2**20 for s in stems]) for l in labels]
        draw_bar_panel(svg3, 84, 82, PW, 250, short_labels, hd_s,
                       "Host peak Δused (MiB)", "(a) Host MemTotal − MemAvailable peak increment (includes VMM-external page cache & daemons)", badge_mode=None)
        draw_bar_panel(svg3, 84, 442, PW, 232, short_labels, mp_s,
                       "Mean ΣPSS (MiB)", "(b) Time-averaged sum PSS over trajectory window (sustained footprint)", badge_mode=None)
        fig3_files.append(render_svg_png(svg3, f"fig3_host_sustained{suffix}", fig_dir, rsvg))

    used_slugs = set()
    trace_slugs = {}
    for stem in trace_stems:
        g_by_l = groups_by_trace[stem]
        series_rows = {l: load_jsonl(Path(g["run_dir"]) / "group_samples.jsonl") for l, g in g_by_l.items()}
        svg_ts = build_trace_ts_svg(stem, conc, labels, label_kinds, colors, g_by_l, series_rows)
        slug = slugify(stem, used_slugs)
        trace_slugs[stem] = slug
        svg_name, png_name = render_svg_png(svg_ts, f"trace_{slug}_timeseries", fig_dir, rsvg)
        comp = comp_by_stem.get(stem)
        if comp:
            build_trace_page(trace_dir, stem, slug, labels, colors, g_by_l, comp, svg_name, png_name, conc)

    govs = meta.get("governor_set_to") or {}
    gov_desc = ", ".join(sorted(set(govs.values()))) if govs else "未修改"
    stats_cards = [
        (f"{meta.get('concurrency', conc)} × {len(trace_stems)}", "并发沙箱数 × 轨迹数", f"{dataset_title} · 内存 {meta.get('memory_limit', '-')} / 目标 vCPU {meta.get('vcpus', '-')}"),
        ("跳过延迟" if meta.get("skip_delays", True) else f"保留延迟 ×{meta.get('delay_scale', 1.0)}", "delay_time 模式", f"CPU governor: {gov_desc}"),
        (f"{agg['valid_count']} / {agg['total_count']}", "纳入聚合的可比轨迹", f"排除 {len(agg['excluded'])} 条（分叉/未完成/触发内存保护）"),
    ]
    for l in non_base:
        a = agg["vs_baseline"].get(l, {})
        stats_cards.append((
            f"{a.get('wall_speedup_gm') or 0:.3f}x / {a.get('cpu_ratio_gm') or 0:.3f}x",
            f"{l} vs {baseline}：Wall 加速比 / CPU 时间比 (GM)",
            f"峰值 ΣPSS 平均节省 {fmt(a.get('peak_pss_save_mean_pct'), 1, True)}% · ΣRSS {fmt(a.get('peak_rss_save_mean_pct'), 1, True)}%",
        ))
    stat_html = "".join(
        f'<div class="stat"><div class="stat-val">{esc(v)}</div><div class="stat-title">{esc(t)}</div><div class="muted small">{esc(s)}</div></div>'
        for v, t, s in stats_cards
    )

    head1 = '<tr><th rowspan="2">轨迹</th><th rowspan="2">类型</th><th rowspan="2">可比性</th>'
    for l in labels:
        head1 += f'<th colspan="4" style="color:{colors[l]}">{esc(l)}</th>'
    head1 += "</tr>"
    sub_heads = "<tr>" + "<th>Wall s</th><th>ΣCPU·s</th><th>峰ΣRSS MiB</th><th>峰ΣPSS MiB</th>" * len(labels) + "</tr>"
    body_rows = []
    for stem in trace_stems:
        c = comp_by_stem.get(stem)
        if not c:
            continue
        ok = c.get("aggregate_valid")
        rcm_vals = [vb.get("rc_match_pct") for vb in c["vs_baseline"].values() if not vb.get("is_baseline") and vb.get("rc_match_pct") is not None]
        rcm_min = min(rcm_vals) if rcm_vals else None
        if ok:
            status = f'<span class="pos">可比</span><br><span class="muted small">rc {fmt(rcm_min, 1)}%</span>'
        else:
            reason = "工作量分叉" if c.get("work_divergence") else ("副本未完成" if not c.get("completed_ok") else "触发内存保护")
            status = f'<span class="neg">{reason}</span>'
        row = [
            f'<td class="left"><a href="traces/{esc(trace_slugs[stem])}.html">{esc(stem)}</a></td>',
            f'<td class="small">{esc(short_stem(c.get("workload_type") or "", 24))}</td>',
            f"<td>{status}</td>",
        ]
        for l in labels:
            m = (c.get("backends") or {}).get(l) or {}
            vb = c["vs_baseline"].get(l) or {}
            if l == baseline:
                row.append(f'<td>{fmt(m.get("group_wall_sec"), 2)}<div class="small muted">baseline</div></td>')
                row.append(f'<td>{fmt(m.get("traj_cpu_total_sec_sum"), 1)}</td>')
                row.append(f'<td>{fmt(m.get("peak_sum_rss_mib"), 0)}</td>')
                row.append(f'<td>{fmt(m.get("peak_sum_pss_mib"), 0)}</td>')
            else:
                row.append(f'<td>{fmt(m.get("group_wall_sec"), 2)}<div class="small">{badge_ratio(vb.get("wall_speedup"))}</div></td>')
                row.append(f'<td>{fmt(m.get("traj_cpu_total_sec_sum"), 1)}<div class="small">{badge_ratio(vb.get("cpu_ratio"))}</div></td>')
                row.append(f'<td>{fmt(m.get("peak_sum_rss_mib"), 0)}<div class="small">{badge_save(vb.get("peak_rss_save_pct"))}</div></td>')
                row.append(f'<td>{fmt(m.get("peak_sum_pss_mib"), 0)}<div class="small">{badge_save(vb.get("peak_pss_save_pct"))}</div></td>')
        body_rows.append("<tr>" + "".join(row) + "</tr>")

    matrix_table = (
        f'<input class="search" id="traceFilter" onkeyup="filterTraceRows()" placeholder="筛选轨迹名称或类型（如 Go / sucrase）…">'
        f'<div class="table-wrap"><table><thead>{head1}{sub_heads}</thead><tbody id="traceSummaryBody">{"".join(body_rows)}</tbody></table></div>'
    )

    def render_fig_block(title, caption, svg_png_pairs):
        blocks = []
        for svg_name, png_name in svg_png_pairs:
            png_link = f'<a href="figures/{esc(png_name)}">PNG (2x)</a>' if png_name else "PNG 未生成"
            blocks.append(
                f'<div class="fig-tools"><a href="figures/{esc(svg_name)}">SVG</a> · {png_link}</div>'
                f'<div class="svg-wrap"><img src="figures/{esc(svg_name)}" alt="{esc(title)}"></div>'
            )
        return f'<div class="card"><h2>{esc(title)}</h2>{"".join(blocks)}<div class="caption">{caption}</div></div>'

    fig_blocks = []
    if fig0_paths:
        fig_blocks.append(render_fig_block(
            "Figure 0. 跨轨迹总体聚合（与轨迹条数无关）",
            "几何平均 Wall 加速比与 CPU 时间比（&gt;1 表示比基线更快 / 更省 CPU）以及峰值 ΣPSS 平均节省（&gt;0 表示节省）。仅统计全部并发副本完成、未触发宿主内存保护且无工作量分叉的轨迹（" + ("所有副本 OSWorld prepare 通过且输出 OSWORLD_TASK_PREPARED）。" if is_osworld else "无 Maven Tests run 计数分叉）。"),
            fig0_paths,
        ))
    badge_note = "柱上方徽标为 <code>基线值 / 对比后端值</code>（&gt;1 绿=更快或更省 CPU）。" if len(labels) == 2 else "柱顶为各后端原始值（比值见上方汇总矩阵）。"
    fig_blocks.append(render_fig_block(
        "Figure 1. Execution efficiency（Wall 与轨迹 CPU 总和）",
        f"柱顶为各后端原始值；{badge_note}超过 10 条轨迹自动分成多张图，浏览器内不横向压缩图片，可横向滚动查看。",
        fig1_files,
    ))
    fig_blocks.append(render_fig_block(
        "Figure 2. Peak memory footprint（峰值 ΣRSS 与 ΣPSS）",
        "ΣRSS 将共享文件页在每个映射它的 VMM 进程里各计一份，反映 VMM 地址空间驻留量；ΣPSS 按共享者数量分摊，反映各 VMM 应承担的物理内存。块设备 page cache 不在 VMM 映射里的模式请看 Figure 3(a) 宿主整机增量。",
        fig2_files,
    ))
    fig_blocks.append(render_fig_block(
        "Figure 3. Host-wide memory and sustained PSS",
        "3(a) 统计整机 <code>MemTotal − MemAvailable</code> 相对组启动前的最大增量（含 VMM 映射外的 rootfs/块设备 page cache 与 ublk daemon）；3(b) 为窗口内平均 ΣPSS，避免单点瞬时峰值误导。",
        fig3_files,
    ))

    w_rows = [
        f"<tr><td class='left mono'>{esc(r['stem'])}</td><td>{r.get('steps')}</td>"
        f"<td class='left small'>{esc(short_stem(r.get('image') or '', 78))}</td></tr>"
        for r in meta.get("traces", [])
    ]

    excluded_html = ""
    if agg["excluded"]:
        ex_items = "".join(f"<li><b>{esc(e['stem'])}</b>：{esc('；'.join(e['reasons']))}</li>" for e in agg["excluded"])
        excluded_html = f'<div class="warn-banner"><b>以下轨迹未纳入聚合均值</b>（表内仍保留原始数据供查看）：<ul class="tight">{ex_items}</ul></div>'

    html_doc = f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>tracebench report — {esc(batch_dir.name)}</title>
<style>{CSS}</style><script>{JS_FILTER}</script></head>
<body><div class="container">
<h1>{esc(dataset_title)} 并发轨迹回放基准（纯宿主机采样）</h1>
<div class="muted">批次：<span class="mono">{esc(str(batch_dir))}</span> · 后端：{' '.join(f'<span class="badge" style="color:{colors[l]}">{esc(l)}</span>' for l in labels)} · 基线：<b>{esc(baseline)}</b></div>
<div class="stats">{stat_html}</div>
{excluded_html}
<div class="card">
  <h2>汇总矩阵（点击轨迹名进入单轨迹详情页与时间序列）</h2>
  <div class="caption">非基线单元格下方小字为相对基线的比值/节省：Wall 与 ΣCPU 显示 <code>基线值/该后端值</code>（&gt;1 绿=更快或更省 CPU），ΣRSS/ΣPSS 显示节省百分比（&gt;0 绿=节省）。ΣCPU 是各副本 VMM 进程从共同放行到各自轨迹结束的 utime+stime 差值之和；共享块守护进程 CPU 增量见各详情页参考行。</div>
  {matrix_table}
</div>
{''.join(fig_blocks)}
<div class="card">
  <h2>测试规格与轨迹池</h2>
  <ul class="tight">
    <li>并发度：每条轨迹同时启动 {conc} 个同规格沙箱（RAM {esc(meta.get('memory_limit'))}，目标 vCPU={meta.get('vcpus')}），全部就绪后用屏障同时放行；不同后端先后串行跑且按轨迹轮转先后次序。</li>
    <li>CPU 主口径：<code>traj_cpu_total_sec_sum</code> = 各副本 VMM 进程 utime+stime 首尾差值之和（picobox 固定 1 vCPU）。带 delay 时详情页图 (c) 累计 CPU 曲线直接显示空闲思考期是否仍有后台 CPU 消耗。</li>
    <li>内存口径：picobox 详情页拆 guest RAM RSS、文件区域 RSS/PSS（RSS−PSS 阴影带为跨 VM 共享页）与 alloc 虚线；AgentENV 只画总 RSS（不与 guest RAM RSS 重复拆分）；asdax 拆 guest RAM RSS、共享只读文件/pmem RSS 与 PSS、可写 pmem RSS（若有）。</li>
    {("<li>行为校验（OSWorld）：逐副本检查首个 <code>prepare.sh</code> 步骤必须 rc=0 且 stdout 含 <code>OSWORLD_TASK_PREPARED</code>（桌面就绪门槛），未通过的轨迹整组从聚合均值排除；同时展示跨后端逐步 rc 一致率与字节全同率（GUI 轨迹字节全同率仅供参考）。</li>" if is_osworld else "<li>行为校验（SWE-bench）：由于 <code>| tail</code> 等管道会掩盖内部失败退出码，报告对比跨后端 rc 一致率，并逐 replica_0 输出检查 Maven <code>Tests run: N</code> 计数是否分叉；字节全同率受 <code>find | head</code> 顺序、时间戳、测试耗时字符串影响，仅供参考不作门槛。</li>")}
  </ul>
  {f'<div class="table-wrap"><table><thead><tr><th>轨迹 stem</th><th>有效步数</th><th>OCI 镜像</th></tr></thead><tbody>{"".join(w_rows)}</tbody></table></div>' if w_rows else ''}
</div>
</div></body></html>"""
    (batch_dir / "report.html").write_text(html_doc, encoding="utf-8")
    return {
        "html": str(batch_dir / "report.html"),
        "svg_count": len(list(fig_dir.glob("*.svg"))),
        "png_count": len(list(fig_dir.glob("*.png"))),
        "valid_traces": agg["valid_count"],
        "excluded_traces": len(agg["excluded"]),
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("batch_dir")
    ap.add_argument("--baseline", default=None)
    args = ap.parse_args()
    print(json.dumps(generate_report(Path(args.batch_dir), args.baseline), indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
