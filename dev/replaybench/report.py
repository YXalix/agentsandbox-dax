"""Report generation: summaries, A/B comparison, charts, HTML.

Everything here only reads what earlier stages wrote (replay-result
json, summary.json, the metrics CSVs) and writes summary.json/md,
comparison.json/md/html and the SVG charts through the venv script in
AB_CHART_SCRIPT — no service, no root.  The methods live on
ReportMixin and reach run state through self; Smoke composes them
together with StageMixin, so a report can run long after the service
is gone.
"""
import csv
import json
import os
import platform
import shutil
import subprocess
import time
from datetime import datetime
from pathlib import Path

from .agent_sampler import guest_used_cache_bytes, parse_wall_ts, read_agent_rows
from .common import ROOT, StageError, now_iso


def read_developer_ratio_rows(bench_dir: Path) -> list[dict]:
    path = bench_dir / "ratio-summary.csv"
    if not path.is_file():
        return []
    with path.open("r", encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))

AB_CHART_SCRIPT = r'''
"""Render multi-mode A/B SVG charts from comparison.json (runs in the venv).

comparison.json schema 2.0: `modes` (baseline first), per-batch entries keyed
by mode name, `savings` keyed by experiment mode, and `run_dirs` pointing at
each mode's run directory.
"""

import csv
import json
import sys
from datetime import datetime
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt

BASE_COLOR = "#c0392b"
GOOD_COLOR = "#2e8b57"
BAD_COLOR = "#c0392b"

# Experiment-mode colors: baseline is always the dashed red, so each mode
# keeps a stable hue of its own even as the baseline changes.
MODE_COLORS = {
    "pmem": "#1f6fb2",
    "ublk": "#e67e22",
    "daxfs": "#2e8b57",
}
COLOR_CYCLE = ("#1f6fb2", "#2e8b57", "#8e44ad", "#e67e22", "#16a085")
SECONDARY_CYCLE = ("#e67e22", "#8e44ad", "#16a085", "#d35400", "#7f8c8d")
MARKERS = ("o", "s", "^", "D", "v")
LINESTYLES = ("-", "--", "-.", ":")


def mode_style(index, mode):
    """(color, linestyle, marker) for the mode at its position in `modes`."""
    if index == 0:
        return BASE_COLOR, "--", MARKERS[0]
    return (
        MODE_COLORS.get(mode) or COLOR_CYCLE[index % len(COLOR_CYCLE)],
        "-",
        MARKERS[index % len(MARKERS)],
    )


def series_by_concurrency(batches, mode, group, field, scale):
    grouped = {}
    for batch in batches:
        value = ((batch.get(mode) or {}).get(group) or {}).get(field)
        if isinstance(value, (int, float)):
            grouped.setdefault(int(batch["concurrency"]), []).append(value / scale)
    return {
        conc: sum(values) / len(values)
        for conc, values in sorted(grouped.items())
        if values
    }


def savings_series(batches, exp_mode, name, scale):
    grouped = {}
    for batch in batches:
        value = ((batch.get("savings") or {}).get(exp_mode) or {}).get(name)
        if isinstance(value, (int, float)):
            grouped.setdefault(int(batch["concurrency"]), []).append(value / scale)
    return {
        conc: sum(values) / len(values)
        for conc, values in sorted(grouped.items())
        if values
    }


def plot_modes(ax, series_by_mode, modes, title, ylabel, lower_is_better=True):
    """One line per mode (baseline dashed red, experiments solid)."""
    data_by_mode = {mode: series_by_mode.get(mode) or {} for mode in modes}
    xs = sorted(set().union(*(set(data) for data in data_by_mode.values())))
    if not xs:
        ax.set_visible(False)
        return
    base_mode = modes[0]
    base = data_by_mode[base_mode]
    plotted_y = []
    for index, mode in enumerate(modes):
        data = data_by_mode[mode]
        if not data:
            continue
        cx = [c for c in xs if c in data]
        cy = [data[c] for c in cx]
        plotted_y.extend(cy)
        color, linestyle, marker = mode_style(index, mode)
        ax.plot(
            cx,
            cy,
            color=color,
            linestyle=linestyle,
            marker=marker,
            linewidth=2,
            label=f"{mode} (baseline)" if index == 0 else mode,
        )
        offset = (0, 7) if index % 2 == 0 else (0, -13)
        for x, y in zip(cx, cy):
            ax.annotate(
                f"{y:.1f}",
                (x, y),
                textcoords="offset points",
                xytext=offset,
                ha="center",
                fontsize=8,
                color=color,
            )
    # The good/bad shading and the "saves X%" caption only stay readable for
    # a single pair; with 3+ lines the savings chart carries that message.
    exp = data_by_mode[modes[1]] if len(modes) == 2 else None
    if exp:
        common = [c for c in xs if c in base and c in exp]
        if common and lower_is_better:
            ax.fill_between(
                common,
                [base[c] for c in common],
                [exp[c] for c in common],
                where=[exp[c] <= base[c] for c in common],
                color=GOOD_COLOR,
                alpha=0.12,
                interpolate=True,
            )
            ax.fill_between(
                common,
                [base[c] for c in common],
                [exp[c] for c in common],
                where=[exp[c] > base[c] for c in common],
                color=BAD_COLOR,
                alpha=0.12,
                interpolate=True,
            )
    if plotted_y:
        span = max(plotted_y) - min(plotted_y)
        pad = span * 0.16 if span > 0 else max(abs(plotted_y[0]) * 0.16, 1.0)
        ax.set_ylim(min(plotted_y) - pad, max(plotted_y) + pad)
    xlabel = "Concurrency"
    if exp:
        common = [c for c in xs if c in base and c in exp]
        if common:
            last = common[-1]
            bval = base[last]
            if bval > 0 and exp[last] != bval:
                if lower_is_better:
                    saved_pct = (bval - exp[last]) / bval * 100
                    verb = "saves" if saved_pct >= 0 else "costs"
                    xlabel = f"Concurrency   (at conc {last}: {modes[1]} {verb} {abs(saved_pct):.1f}%)"
                else:
                    diff = exp[last] - bval
                    xlabel = f"Concurrency   (at conc {last}: {modes[1]} {diff:+.1f} pp vs {base_mode})"
    ax.set_xticks(xs)
    ax.set_xlabel(xlabel)
    ax.set_ylabel(ylabel)
    ax.set_title(title, fontsize=11)
    ax.grid(True, alpha=0.3)
    ax.legend(loc="best", fontsize=9)


def save_savings(batches, path, base_mode, exp_modes):
    metrics = (
        ("qemu_pss_peak_kib", "QEMU Total PSS Saved", 1024),
        ("qemu_ram_pss_peak_kib", "Guest RAM PSS Saved", 1024),
        ("host_mem_used_peak_kib", "Host Used Saved", 1024),
    )
    colors = ["#1f6fb2", "#2e8b57", "#8e44ad"]
    fig, (ax_mib, ax_pct) = plt.subplots(1, 2, figsize=(12, 4.6))
    xs = sorted({int(b["concurrency"]) for b in batches})
    for exp_index, exp_mode in enumerate(exp_modes):
        linestyle = LINESTYLES[exp_index % len(LINESTYLES)]
        for (field, label, scale), color in zip(metrics, colors):
            mib = savings_series(batches, exp_mode, field, scale)
            pct = savings_series(batches, exp_mode, f"{field}_percent", 1)
            offset = (0, -16) if field == "host_mem_used_peak_kib" else (0, 8)
            for ax, data, suffix in ((ax_mib, mib, ""), (ax_pct, pct, "%")):
                cx = [c for c in xs if c in data]
                cy = [data[c] for c in cx]
                if not cy:
                    continue
                ax.plot(
                    cx,
                    cy,
                    marker="o",
                    linewidth=2,
                    color=color,
                    linestyle=linestyle,
                    label=f"{exp_mode} {label}",
                )
                for x, y in zip(cx, cy):
                    ax.annotate(
                        f"{y:.1f}{suffix}", (x, y), textcoords="offset points",
                        xytext=offset, ha="center", fontsize=8, color=color,
                        bbox={"boxstyle": "square,pad=0.1", "fc": "white", "ec": "none", "alpha": 0.8},
                    )
    ax_mib.axhline(0, color="#888888", linewidth=0.8)
    ax_pct.axhline(0, color="#888888", linewidth=0.8)
    ax_mib.margins(y=0.22)
    ax_pct.margins(y=0.22)
    for ax, title, ylabel in (
        (ax_mib, f"Savings vs {base_mode} ({base_mode} - mode)", f"Saved MiB (positive = mode uses less)"),
        (ax_pct, f"Savings Percentage vs {base_mode}", "Saved %"),
    ):
        ax.set_title(title, fontsize=11)
        ax.set_xlabel("Concurrency")
        ax.set_ylabel(ylabel)
        ax.set_xticks(xs)
        ax.grid(True, alpha=0.3)
        ax.legend(fontsize=9)
    fig.tight_layout()
    fig.savefig(path, format="svg")
    plt.close(fig)


GUEST_CPU_PARTS = ("user", "nice", "system", "idle", "iowait", "irq", "softirq", "steal")


def guest_cpu_sweeps(rows):
    by_sandbox = {}
    for row in rows:
        try:
            float(row.get("guest_cpu_idle_jiffies") or "")
        except ValueError:
            continue
        by_sandbox.setdefault(row.get("sandbox_id") or "", []).append(row)
    sweeps = {}
    vm_mem = {}
    for sandbox_id, series in by_sandbox.items():
        series.sort(key=lambda r: float(r["timestamp"]))
        for row in series:
            try:
                used = (int(row["guest_memtotal_kib"]) - int(row["guest_memavailable_kib"])) / 1024.0
                cache = (int(row["guest_cached_kib"]) + int(row["guest_sreclaimable_kib"])) / 1024.0
            except (KeyError, ValueError):
                continue
            vm_mem.setdefault(float(row["timestamp"]), []).append((used, cache))
        for prev, cur in zip(series, series[1:]):
            dt = float(cur["timestamp"]) - float(prev["timestamp"])
            if dt <= 0 or dt > 5.0:
                continue
            try:
                parts = {
                    name: int(float(cur.get(f"guest_cpu_{name}_jiffies") or 0))
                    - int(float(prev.get(f"guest_cpu_{name}_jiffies") or 0))
                    for name in GUEST_CPU_PARTS
                }
            except ValueError:
                continue
            if any(v < 0 for v in parts.values()):
                continue
            busy = parts["user"] + parts["nice"] + parts["system"] + parts["irq"] + parts["softirq"]
            whole = busy + parts["idle"] + parts["iowait"] + parts["steal"]
            if whole <= 0:
                continue
            entry = sweeps.setdefault(float(cur["timestamp"]), [0, 0, 0, 0])
            entry[0] += busy
            entry[1] += whole
            entry[2] += parts["steal"]
            entry[3] += parts["iowait"]
    xs = sorted(sweeps)
    busy_pct = [100.0 * sweeps[x][0] / sweeps[x][1] for x in xs]
    steal_pct = [100.0 * sweeps[x][2] / sweeps[x][1] for x in xs]
    iowait_pct = [100.0 * sweeps[x][3] / sweeps[x][1] for x in xs]
    mem_xs = sorted(vm_mem)
    mem_used = [sum(v[0] for v in vm_mem[x]) / len(vm_mem[x]) for x in mem_xs]
    mem_cache = [sum(v[1] for v in vm_mem[x]) / len(vm_mem[x]) for x in mem_xs]
    return xs, busy_pct, steal_pct, iowait_pct, mem_xs, mem_used, mem_cache


def plot_multi(ax, series_list, title, ylabel):
    has = False
    seen = {}
    for xs, ys, color, ls, label in series_list:
        if not xs:
            continue
        repeat_idx = seen.get(label, 0)
        seen[label] = repeat_idx + 1
        alpha = 0.5 if repeat_idx > 0 else 0.95
        ax.plot(
            xs, ys, color=color, linestyle=ls, linewidth=1.5, alpha=alpha,
            label=label if repeat_idx == 0 else f"_{label}-rep{repeat_idx}",
        )
        has = True
    if not has:
        ax.set_visible(False)
        return
    ax.set_title(title, fontsize=10.5)
    ax.set_xlabel("Elapsed seconds in batch")
    ax.set_ylabel(ylabel)
    ax.grid(True, alpha=0.3)
    ax.legend(fontsize=8)


def save_timeseries(run_dirs, batches, out_dir, modes):
    base_mode = modes[0]
    generated = []
    run_batches = {}
    for mode, run_dir in run_dirs.items():
        summary_path = run_dir / "summary.json"
        if not summary_path.is_file():
            continue
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
        for item in (summary.get("benchmark") or {}).get("batches") or []:
            run_batches[(mode, int(item["ratio"]), int(item["repeat"]))] = item
    by_conc = {}
    for batch in batches:
        by_conc.setdefault(int(batch["concurrency"]), []).append(batch)
    for conc, items in sorted(by_conc.items()):
        fig, axes = plt.subplots(2, 3, figsize=(16, 8.2))
        has_data = False
        panels = {idx: [] for idx in range(6)}
        for index, mode in enumerate(modes):
            color, ls, _ = mode_style(index, mode)
            secondary = SECONDARY_CYCLE[index % len(SECONDARY_CYCLE)]
            csv_path = run_dirs[mode] / "benchmark-host-metrics.csv"
            agent_path = run_dirs[mode] / "benchmark-agent-guest-metrics.csv"
            if not csv_path.is_file():
                continue
            with csv_path.open(encoding="utf-8", newline="") as stream:
                rows = list(csv.DictReader(stream))
            with agent_path.open(encoding="utf-8", newline="") as stream:
                agent_rows = list(csv.DictReader(stream)) if agent_path.is_file() else []
            for batch in items:
                info = run_batches.get((mode, int(batch["ratio"]), int(batch["repeat"])))
                if not info or not info.get("started_at") or not info.get("completed_at"):
                    continue
                started = datetime.fromisoformat(info["started_at"]).timestamp()
                completed = datetime.fromisoformat(info["completed_at"]).timestamp()
                window = [r for r in rows if started <= float(r["timestamp"]) <= completed]
                awindow = [r for r in agent_rows if started <= float(r["timestamp"]) <= completed]
                if not window:
                    continue
                has_data = True
                t0 = float(window[0]["timestamp"])
                rel = [float(r["timestamp"]) - t0 for r in window]
                panels[0].append((rel, [float(r["qemu_pss_kib"]) / 1024 for r in window], color, ls, mode))
                panels[1].append((rel, [float(r["qemu_ram_pss_kib"]) / 1024 for r in window], color, ls, mode))
                panels[3].append((rel, [float(r.get("host_cpu_busy_pct") or 0) for r in window], color, ls, f"{mode} host"))
                panels[3].append((rel, [float(r.get("qemu_cpu_pct") or 0) for r in window], secondary, ls, f"{mode} qemu"))
                if any(float(r.get("ublk_cpu_pct") or 0) > 0 for r in window):
                    panels[3].append((rel, [float(r.get("ublk_cpu_pct") or 0) for r in window], "#16a085", ls, f"{mode} ublkd"))
                gx, gbusy, gsteal, giowait, mx, mused, mcache = guest_cpu_sweeps(awindow)
                if gx:
                    panels[4].append(([x - t0 for x in gx], gbusy, color, ls, f"{mode} busy"))
                    panels[4].append(([x - t0 for x in gx], gsteal, secondary, ":", f"{mode} steal"))
                    panels[5].append(([x - t0 for x in gx], giowait, color, ls, f"{mode} iowait"))
                if mx:
                    panels[2].append(([x - t0 for x in mx], mused, color, ls, f"{mode} mem_used"))
                    panels[2].append(([x - t0 for x in mx], mcache, "#7f8c8d", ":", f"{mode} mem_cache"))
        if not has_data:
            plt.close(fig)
            continue
        specs = (
            (f"Concurrency {conc}: QEMU Total PSS", "MiB"),
            (f"Concurrency {conc}: Guest RAM PSS", "MiB"),
            (f"Concurrency {conc}: Guest mem_used / mem_cache (per VM avg)", "MiB / VM"),
            (f"Concurrency {conc}: Host / QEMU / ublkd CPU", "% of host CPU"),
            (f"Concurrency {conc}: Guest Fleet CPU busy / steal", "% of guest vCPUs"),
            (f"Concurrency {conc}: Guest Fleet CPU iowait", "% of guest vCPUs"),
        )
        for ax, series_list, (title, ylabel) in zip(axes.flat, panels.values(), specs):
            plot_multi(ax, series_list, title, ylabel)
        fig.tight_layout()
        name = f"timeseries-conc{conc}.svg"
        fig.savefig(out_dir / name, format="svg")
        plt.close(fig)
        generated.append(name)
    return generated


def save_cpu(batches, path, modes):
    grids = (
        ("Host CPU Busy % (mean / peak)", "cpu", "host_cpu_busy_pct_mean", "host_cpu_busy_pct_peak"),
        ("QEMU CPU % of host (mean / peak)", "cpu", "qemu_cpu_pct_mean", "qemu_cpu_pct_peak"),
        ("ublk daemon CPU % of host (mean / peak)", "cpu", "ublk_cpu_pct_mean", "ublk_cpu_pct_peak"),
        ("Guest Fleet CPU Busy % (mean / peak)", "cpu", "guest_cpu_busy_pct_mean", "guest_cpu_busy_pct_peak"),
        ("Guest Fleet CPU Steal % (mean / peak)", "cpu", "guest_cpu_steal_pct_mean", "guest_cpu_steal_pct_peak"),
        ("Guest Fleet CPU iowait % (mean / peak)", "cpu", "guest_cpu_iowait_pct_mean", "guest_cpu_iowait_pct_peak"),
        ("Per-VM Guest CPU Busy % (agent mean)", "cpu", "guest_cpu_per_vm_busy_pct_mean", None),
        ("Per-VM Guest cpu_used_pct % (envd mean / p95)", "guest_metrics", "cpu_used_pct_mean", "cpu_used_pct_p95"),
    )
    fig, axes = plt.subplots(2, 4, figsize=(18, 8.2))
    for ax, (title, group, mean_field, peak_field) in zip(axes.flat, grids):
        plot_modes(
            ax,
            {
                mode: series_by_concurrency(batches, mode, group, mean_field, 1)
                for mode in modes
            },
            modes,
            title,
            "%",
            lower_is_better=False,
        )
        if peak_field and ax.get_visible():
            peak_vals = []
            for index, mode in enumerate(modes):
                color, _, _ = mode_style(index, mode)
                series = series_by_concurrency(batches, mode, group, peak_field, 1)
                xs = sorted(series)
                if xs:
                    peak_vals.extend(series[x] for x in xs)
                    ax.plot(xs, [series[x] for x in xs], color=color, linestyle=":", linewidth=1.2, alpha=0.8, label=f"{mode} peak/p95")
            if peak_vals:
                lo, hi = ax.get_ylim()
                ax.set_ylim(lo, max(hi, max(peak_vals) * 1.08))
            ax.legend(fontsize=8)
    fig.suptitle("Host & Guest CPU Scaling vs Concurrency", fontsize=13)
    fig.tight_layout(rect=(0, 0, 1, 0.96))
    fig.savefig(path, format="svg")
    plt.close(fig)


def main():
    comparison_path, out_dir = map(Path, sys.argv[1:3])
    comparison = json.loads(comparison_path.read_text(encoding="utf-8"))
    batches = comparison["batches"]
    modes = comparison["modes"]
    base_mode = comparison["baseline_mode"]
    exp_modes = comparison["experiment_modes"]
    run_dirs = {mode: Path(path) for mode, path in comparison["run_dirs"].items()}
    out_dir.mkdir(parents=True, exist_ok=True)
    generated = []

    save_savings(batches, out_dir / "savings.svg", base_mode, exp_modes)
    generated.append("savings.svg")

    grids = (
        (
            "host-qemu-memory.svg",
            "Host / QEMU Physical Memory (batch peak)",
            (
                ("QEMU Total PSS", "memory", "qemu_pss_peak_kib", 1024, "MiB"),
                ("Guest RAM PSS", "memory", "qemu_ram_pss_peak_kib", 1024, "MiB"),
                ("pmem Host PSS (all virtio-pmem VMAs)", "memory", "qemu_pmem_pss_peak_kib", 1024, "MiB"),
                ("Host Used (MemTotal - MemAvailable)", "memory", "host_mem_used_peak_kib", 1024, "MiB"),
            ),
        ),
        (
            "per-vm-memory.svg",
            "Per-VM Scaling and Private Memory (batch peak)",
            (
                ("QEMU Total PSS per VM", "memory", "qemu_pss_per_vm_peak_kib", 1024, "MiB / VM"),
                ("Guest RAM PSS per VM", "memory", "qemu_ram_pss_per_vm_peak_kib", 1024, "MiB / VM"),
                ("Guest RAM Private RSS (total)", "memory", "qemu_ram_private_peak_kib", 1024, "MiB"),
                ("QEMU Other PSS (total)", "memory", "qemu_other_pss_peak_kib", 1024, "MiB"),
            ),
        ),
        (
            "guest-memory.svg",
            "Guest envd Memory and Rootfs Pagecache (batch peak)",
            (
                ("Guest mem_used (Total - Available)", "guest_metrics", "mem_used_peak_bytes", 2**20, "MiB"),
                ("Guest mem_used Growth (peak - first)", "guest_metrics", "mem_used_growth_bytes", 2**20, "MiB"),
                ("Guest mem_cache (Cached + SReclaimable)", "guest_metrics", "mem_cache_peak_bytes", 2**20, "MiB"),
                ("Rootfs Shared Base fincore", "memory", "rootfs_lower_fincore_peak_bytes", 2**20, "MiB"),
            ),
        ),
    )
    for filename, suptitle, panels in grids:
        fig, axes = plt.subplots(2, 2, figsize=(12, 8.5))
        for ax, (title, group, field, scale, ylabel) in zip(axes.flat, panels):
            plot_modes(
                ax,
                {
                    mode: series_by_concurrency(batches, mode, group, field, scale)
                    for mode in modes
                },
                modes,
                title,
                ylabel,
            )
        fig.suptitle(suptitle, fontsize=13)
        fig.tight_layout(rect=(0, 0, 1, 0.96))
        fig.savefig(out_dir / filename, format="svg")
        plt.close(fig)
        generated.append(filename)

    save_cpu(batches, out_dir / "cpu.svg", modes)
    generated.append("cpu.svg")

    generated.extend(save_timeseries(run_dirs, batches, out_dir, modes))
    print(json.dumps(generated))


if __name__ == "__main__":
    main()
'''

GUEST_CPU_PARTS = ("user", "nice", "system", "idle", "iowait", "irq", "softirq", "steal")


def _float_or_none(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _percentile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round((q / 100.0) * (len(ordered) - 1)))))
    return ordered[index]


def summarize_host_cpu(rows: list[dict]) -> dict:
    """Jiffies-weighted host/QEMU/ublk-daemon CPU over CSV rows."""

    def total(name: str) -> int:
        return sum(int(float(row.get(name) or 0)) for row in rows)

    def peak(name: str) -> float | None:
        values = [
            parsed
            for row in rows
            if (parsed := _float_or_none(row.get(name))) is not None
        ]
        return max(values) if values else None

    whole = total("host_cpu_total_delta")
    if whole <= 0:
        return {"cpu_samples": 0}

    def mean_pct(delta_name: str) -> float:
        return round(100.0 * total(delta_name) / whole, 3)

    summary = {
        "cpu_samples": len(rows),
        "host_cpu_count": int(float(rows[-1].get("host_cpu_count") or 0)) or None,
        "host_cpu_busy_pct_mean": mean_pct("host_cpu_busy_delta"),
        "host_cpu_busy_pct_peak": peak("host_cpu_busy_pct"),
        "host_cpu_user_pct_mean": mean_pct("host_cpu_user_delta"),
        "host_cpu_system_pct_mean": mean_pct("host_cpu_system_delta"),
        "host_cpu_iowait_pct_mean": mean_pct("host_cpu_iowait_delta"),
        "host_cpu_iowait_pct_peak": peak("host_cpu_iowait_pct"),
        "qemu_cpu_pct_mean": mean_pct("qemu_cpu_jiffies_delta"),
        "qemu_cpu_pct_peak": peak("qemu_cpu_pct"),
        "ublk_cpu_pct_mean": mean_pct("ublk_cpu_jiffies_delta"),
        "ublk_cpu_pct_peak": peak("ublk_cpu_pct"),
    }
    return summary


def guest_cpu_intervals(rows: list[dict]) -> list[dict]:
    """Per-sandbox jiffies deltas between consecutive agent samples."""
    by_sandbox: dict[str, list[dict]] = {}
    for row in rows:
        if _float_or_none(row.get("guest_cpu_idle_jiffies")) is None:
            continue
        by_sandbox.setdefault(row.get("sandbox_id") or "", []).append(row)
    intervals = []
    for sandbox_id, series in by_sandbox.items():
        series.sort(key=lambda row: float(row["timestamp"]))
        for prev, cur in zip(series, series[1:]):
            dt = float(cur["timestamp"]) - float(prev["timestamp"])
            if dt <= 0 or dt > 5.0:
                continue
            parts = {}
            valid = True
            for name in GUEST_CPU_PARTS:
                key = f"guest_cpu_{name}_jiffies"
                delta = int(float(cur.get(key) or 0)) - int(float(prev.get(key) or 0))
                if delta < 0:
                    valid = False
                    break
                parts[name] = delta
            if not valid:
                continue
            busy = parts["user"] + parts["nice"] + parts["system"] + parts["irq"] + parts["softirq"]
            whole = busy + parts["idle"] + parts["iowait"] + parts["steal"]
            if whole <= 0:
                continue
            intervals.append(
                {
                    "timestamp": float(cur["timestamp"]),
                    "sandbox_id": sandbox_id,
                    "dt": dt,
                    "busy": busy,
                    "total": whole,
                    "iowait": parts["iowait"],
                    "steal": parts["steal"],
                    "user": parts["user"] + parts["nice"],
                    "system": parts["system"] + parts["irq"] + parts["softirq"],
                }
            )
    return intervals


def summarize_guest_cpu(rows: list[dict]) -> dict:
    intervals = guest_cpu_intervals(rows)
    if not intervals:
        return {"guest_cpu_samples": 0}
    whole = sum(item["total"] for item in intervals)
    busy = sum(item["busy"] for item in intervals)
    by_vm: dict[str, list[int]] = {}
    by_sweep: dict[float, list[int]] = {}
    for item in intervals:
        vm = by_vm.setdefault(item["sandbox_id"], [0, 0, 0, 0])
        vm[0] += item["busy"]
        vm[1] += item["total"]
        vm[2] += item["steal"]
        vm[3] += item["iowait"]
        sweep = by_sweep.setdefault(item["timestamp"], [0, 0, 0, 0])
        sweep[0] += item["busy"]
        sweep[1] += item["total"]
        sweep[2] += item["steal"]
        sweep[3] += item["iowait"]
    vm_busy = [100.0 * stats[0] / stats[1] for stats in by_vm.values() if stats[1] > 0]
    sweep_busy = [100.0 * stats[0] / stats[1] for stats in by_sweep.values() if stats[1] > 0]
    sweep_steal = [100.0 * stats[2] / stats[1] for stats in by_sweep.values() if stats[1] > 0]
    return {
        "guest_cpu_samples": len(intervals),
        "guest_cpu_busy_pct_mean": round(100.0 * busy / whole, 3),
        "guest_cpu_busy_pct_peak": round(max(sweep_busy), 3) if sweep_busy else None,
        "guest_cpu_busy_pct_p95": round(_percentile(sweep_busy, 95), 3),
        "guest_cpu_steal_pct_mean": round(100.0 * sum(i["steal"] for i in intervals) / whole, 3),
        "guest_cpu_steal_pct_peak": round(max(sweep_steal), 3) if sweep_steal else None,
        "guest_cpu_iowait_pct_mean": round(100.0 * sum(i["iowait"] for i in intervals) / whole, 3),
        "guest_cpu_user_pct_mean": round(100.0 * sum(i["user"] for i in intervals) / whole, 3),
        "guest_cpu_system_pct_mean": round(100.0 * sum(i["system"] for i in intervals) / whole, 3),
        "guest_cpu_per_vm_busy_pct_mean": round(sum(vm_busy) / len(vm_busy), 3) if vm_busy else None,
        "guest_cpu_per_vm_busy_pct_peak": round(max(vm_busy), 3) if vm_busy else None,
    }


class ReportMixin:
    """Reporting half of Smoke (see smoke.Smoke for the composition)."""

    def is_ab_report_root(self) -> bool:
        return self.requested_stage == "report" and all(
            (self.run_dir / mode / "summary.json").is_file()
            and (self.run_dir / mode / "run-config.json").is_file()
            for mode in self.ab_modes
        )

    @staticmethod
    def load_results(directory: Path) -> list[tuple[Path, dict]]:
        return [
            (path, json.loads(path.read_text(encoding="utf-8")))
            for path in sorted(directory.rglob("replay-result.json"))
        ]

    def generate_report(self, directory: Path, prefix: str) -> None:
        self.stage = "report"
        if not self.python.is_file():
            raise StageError(f"missing {self.python}; run --stage build first")
        self.run_command(
            f"{prefix}-command-timing",
            [str(self.python), "-m", "benchmark.agent_replay.report.command_timing", str(directory)],
            cwd=self.suite,
            env=self.runner_env(),
        )
        envd_rc = self.run_command(
            f"{prefix}-envd-metrics",
            [str(self.python), "-m", "benchmark.agent_replay.report.envd_metrics_csv", str(directory)],
            cwd=self.suite,
            env=self.runner_env(),
            check=False,
        )
        if envd_rc:
            self.log(f"{prefix}-envd-metrics exited {envd_rc} (no envd samples in this run)")
        report_rc = self.runner(
            f"{prefix}-metrics-report",
            ["metrics-report", str(directory)],
            check=False,
        )
        self.report_rcs[prefix] = report_rc
        if prefix == "replay":
            self.report_rc = report_rc
        if report_rc or not (directory / "index.html").is_file():
            raise StageError(f"metrics HTML report was not generated for {directory}")

    def host_summary(self, path: Path | None = None) -> dict:
        path = path or self.host_metrics
        if not path.is_file():
            return {"samples": 0}
        with path.open(encoding="utf-8", newline="") as stream:
            rows = list(csv.DictReader(stream))
        if not rows:
            return {"samples": 0}

        def series(name: str) -> list[int]:
            return [int(row.get(name) or 0) for row in rows]

        total = series("host_mem_total_kib")
        available = series("host_mem_available_kib")
        used = [max(0, whole - free) for whole, free in zip(total, available)]
        lower = series(self.lower_fincore_column())
        return {
            "samples": len(rows),
            **summarize_host_cpu(rows),
            "host_mem_used_first_kib": used[0],
            "host_mem_used_last_kib": used[-1],
            "host_mem_used_peak_kib": max(used),
            "host_mem_available_first_kib": available[0],
            "host_mem_available_last_kib": available[-1],
            "host_mem_available_min_kib": min(available),
            "host_mem_total_minus_free_peak_kib": max(
                whole - free
                for whole, free in zip(total, series("host_mem_free_kib"))
            ),
            "host_cached_peak_kib": max(series("host_cached_kib")),
            "qemu_count_peak": max(series("qemu_count")),
            "qemu_rss_peak_kib": max(series("qemu_rss_kib")),
            "qemu_pss_peak_kib": max(series("qemu_pss_kib")),
            "qemu_ram_rss_peak_kib": max(series("qemu_ram_rss_kib")),
            "qemu_ram_pss_peak_kib": max(series("qemu_ram_pss_kib")),
            "qemu_ram_private_peak_kib": max(series("qemu_ram_private_kib")),
            "qemu_ram_shared_peak_kib": max(series("qemu_ram_shared_kib")),
            "qemu_pmem_lower_rss_peak_kib": max(series("qemu_pmem_lower_rss_kib")),
            "qemu_pmem_lower_pss_peak_kib": max(series("qemu_pmem_lower_pss_kib")),
            "qemu_pmem_upper_rss_peak_kib": max(series("qemu_pmem_upper_rss_kib")),
            "qemu_pmem_upper_pss_peak_kib": max(series("qemu_pmem_upper_pss_kib")),
            "qemu_pmem_backing_rss_peak_kib": max(
                series("qemu_pmem_backing_rss_kib")
            ),
            "qemu_pmem_backing_pss_peak_kib": max(
                series("qemu_pmem_backing_pss_kib")
            ),
            "qemu_pmem_pss_peak_kib": max(series("qemu_pmem_pss_kib")),
            "qemu_other_pss_peak_kib": max(series("qemu_other_pss_kib")),
            "fincore_first_bytes": lower[0],
            "fincore_last_bytes": lower[-1],
            "fincore_peak_bytes": max(lower),
        }

    def pagecache_summary(self, path: Path | None = None) -> dict:
        path = path or self.pagecache_metrics
        if not path.is_file():
            return {}
        with path.open(encoding="utf-8", newline="") as stream:
            rows = list(csv.DictReader(stream))
        grouped = {}
        for kind in sorted({row["kind"] for row in rows}):
            selected = [row for row in rows if row["kind"] == kind]
            per_timestamp = {}
            for row in selected:
                per_timestamp[row["timestamp"]] = per_timestamp.get(
                    row["timestamp"], 0
                ) + int(row["fincore_bytes"])
            values = list(per_timestamp.values())
            grouped[kind] = {
                "samples": len(selected),
                "objects": len({row["path"] for row in selected}),
                "fincore_first_bytes": values[0],
                "fincore_last_bytes": values[-1],
                "fincore_peak_bytes": max(values),
            }
        return grouped

    def guest_summary(self, results: list[dict] | None = None) -> dict:
        documents = (
            results if results is not None else ([self.result] if self.result else [])
        )
        samples = [
            sample
            for document in documents
            for sample in document.get("envd_metrics") or []
        ]

        def values(name: str) -> list[int]:
            return [
                int(sample[name])
                for sample in samples
                if isinstance(sample.get(name), (int, float))
            ]

        def total_field(name: str) -> int | None:
            items = [
                document[name]
                for document in documents
                if isinstance(document.get(name), (int, float))
            ]
            return sum(items) if items else None

        def first_error(name: str) -> str | None:
            return next(
                (document[name] for document in documents if document.get(name)), None
            )

        used = values("mem_used")
        cache = values("mem_cache")
        total = values("mem_total")
        periodic_samples = [
            sample for sample in samples if sample.get("kind") == "periodic"
        ]
        cpu_pcts = [
            float(sample["cpu_used_pct"])
            for sample in (periodic_samples or samples)
            if isinstance(sample.get("cpu_used_pct"), (int, float))
        ]
        summary = {
            "tasks": len(documents),
            "tasks_with_periodic_samples": sum(
                any(
                    sample.get("kind") == "periodic"
                    for sample in document.get("envd_metrics") or []
                )
                for document in documents
            ),
            "samples": len(samples),
            "periodic_samples": len(periodic_samples),
            "periodic_ok": total_field("envd_metrics_periodic_ok"),
            "periodic_failed": total_field("envd_metrics_periodic_failed"),
            "periodic_error": first_error("envd_metrics_periodic_error"),
            "step_error": first_error("envd_metrics_step_error"),
            "mem_total_bytes": total[0] if total else None,
            "cpu_used_pct_mean": (
                round(sum(cpu_pcts) / len(cpu_pcts), 3) if cpu_pcts else None
            ),
            "cpu_used_pct_peak": max(cpu_pcts) if cpu_pcts else None,
            "cpu_used_pct_p95": _percentile(cpu_pcts, 95),
        }
        for name, items in (("mem_used", used), ("mem_cache", cache)):
            summary[f"{name}_first_bytes"] = items[0] if items else None
            summary[f"{name}_last_bytes"] = items[-1] if items else None
            summary[f"{name}_peak_bytes"] = max(items) if items else None
            summary[f"{name}_growth_bytes"] = (
                max(items) - items[0] if items else None
            )
        return summary

    def result_documents(self) -> list[dict]:
        """Every replay-result document this run dir can still offer."""
        if self.result is not None:
            return [self.result]
        documents = []
        for directory in (self.replay_dir, self.bench_dir):
            if directory.is_dir():
                documents.extend(
                    document for _, document in self.load_results(directory)
                )
        return documents

    def agent_guest_summary(self, results: list[dict] | None = None) -> dict:
        """Aggregate the agent-relay guest CSV and align it with envd.

        Purely additive reporting: a missing or empty CSV yields
        {"samples": 0} and never fails anything.
        """
        use_benchmark = self.requested_stage in {"bench", "ab"} or (
            self.benchmark_agent_guest_metrics.is_file()
            and not self.agent_guest_metrics.is_file()
        )
        path = self.benchmark_agent_guest_metrics if use_benchmark else self.agent_guest_metrics
        rows = read_agent_rows(path)
        if not rows:
            return {"samples": 0}
        used = []
        cache = []
        total = None
        for row in rows:
            row_used, row_cache = guest_used_cache_bytes(row)
            if row_used is not None:
                used.append(row_used)
            if row_cache is not None:
                cache.append(row_cache)
            if total is None and row.get("guest_memtotal_kib"):
                try:
                    total = int(row["guest_memtotal_kib"]) << 10
                except ValueError:
                    pass
        documents = results if results is not None else self.result_documents()
        return {
            "samples": len(rows),
            **summarize_guest_cpu(rows),
            "sandbox_ids": sorted({row.get("sandbox_id") or "" for row in rows}),
            "mem_total_bytes": total,
            "mem_used_first_bytes": used[0] if used else None,
            "mem_used_last_bytes": used[-1] if used else None,
            "mem_used_peak_bytes": max(used) if used else None,
            "mem_cache_peak_bytes": max(cache) if cache else None,
            "envd_comparison": self.agent_envd_comparison(documents, rows),
        }

    def agent_envd_comparison(
        self, documents: list[dict], rows: list[dict]
    ) -> dict:
        """Nearest-wall_ts alignment of agent rows against envd samples.

        envd mem_used is MemTotal - MemAvailable in bytes and mem_cache is
        Cached + SReclaimable; the agent CSV carries exactly those /proc
        fields in KiB, so equal readings confirm the two channels agree.
        """
        by_sandbox: dict[str, list[tuple[datetime, dict]]] = {}
        for row in rows:
            stamp = parse_wall_ts(row.get("wall_ts") or "")
            if stamp is None:
                continue
            by_sandbox.setdefault(row.get("sandbox_id") or "", []).append(
                (stamp, row)
            )
        for series in by_sandbox.values():
            series.sort(key=lambda item: item[0])
        single = len(by_sandbox) == 1
        pairs = []
        used_diffs = []
        rel_diffs = []
        cache_diffs = []
        gaps = []
        mismatched_totals = 0
        for document in documents:
            sandbox_id = str(document.get("sandbox_id") or "")
            series = by_sandbox.get(sandbox_id)
            if series is None and single:
                series = next(iter(by_sandbox.values()))
            if not series:
                continue
            stamps = [item[0] for item in series]

            def nearest(sample_ts: datetime) -> tuple[datetime, dict]:
                index = min(
                    range(len(stamps)),
                    key=lambda i: abs((stamps[i] - sample_ts).total_seconds()),
                )
                return series[index]

            for sample in document.get("envd_metrics") or []:
                sample_ts = parse_wall_ts(str(sample.get("wall_ts") or ""))
                if sample_ts is None:
                    continue
                stamp, row = nearest(sample_ts)
                gap = abs((stamp - sample_ts).total_seconds())
                gaps.append(gap)
                pairs.append(gap)
                row_used, row_cache = guest_used_cache_bytes(row)
                envd_used = sample.get("mem_used")
                if isinstance(envd_used, (int, float)) and row_used is not None:
                    used_diffs.append(abs(envd_used - row_used))
                    rel_diffs.append(abs(envd_used - row_used) / max(envd_used, 1))
                envd_cache = sample.get("mem_cache")
                if isinstance(envd_cache, (int, float)) and row_cache is not None:
                    cache_diffs.append(abs(envd_cache - row_cache))
                envd_total = sample.get("mem_total")
                row_total = row.get("guest_memtotal_kib")
                if (
                    isinstance(envd_total, (int, float))
                    and row_total
                    and int(envd_total) >> 10 != int(row_total)
                ):
                    mismatched_totals += 1
        return {
            "pairs": len(pairs),
            "max_gap_sec": max(gaps) if gaps else None,
            "mem_used_abs_diff_max_bytes": (
                round(max(used_diffs)) if used_diffs else None
            ),
            "mem_used_abs_diff_mean_bytes": (
                round(sum(used_diffs) / len(used_diffs)) if used_diffs else None
            ),
            "mem_used_rel_diff_max_pct": (
                round(100.0 * max(rel_diffs), 3) if rel_diffs else None
            ),
            "mem_cache_abs_diff_max_bytes": (
                round(max(cache_diffs)) if cache_diffs else None
            ),
            "mem_total_mismatch_pairs": mismatched_totals,
        }

    def lower_fincore_column(self) -> str:
        return {
            "pmem": "pmem_lower_fincore_bytes",
            "ublk": "ublk_rootfs_fincore_bytes",
            "daxfs": "daxfs_backing_fincore_bytes",
        }[self.mode]

    def batch_memory(self, batch: dict, window: tuple[float, float] | None = None) -> dict:
        if not self.benchmark_host_metrics.is_file():
            return {"samples": 0}
        if window is not None:
            started, completed = window
        else:
            started = datetime.fromisoformat(batch["started_at"]).timestamp()
            completed = datetime.fromisoformat(batch["completed_at"]).timestamp()
        with self.benchmark_host_metrics.open(encoding="utf-8", newline="") as stream:
            rows = [
                row
                for row in csv.DictReader(stream)
                if started <= float(row["timestamp"]) <= completed
            ]
        if not rows:
            return {"samples": 0}

        def peak(name: str) -> int:
            return max(int(row.get(name) or 0) for row in rows)

        per_vm_pss = [
            int(row["qemu_pss_kib"]) / int(row["qemu_count"])
            for row in rows
            if int(row["qemu_count"]) > 0
        ]
        per_vm_ram_pss = [
            int(row["qemu_ram_pss_kib"]) / int(row["qemu_count"])
            for row in rows
            if int(row["qemu_count"]) > 0
        ]
        lower_column = self.lower_fincore_column()
        agent_rows = [
            row
            for row in read_agent_rows(self.benchmark_agent_guest_metrics)
            if started <= float(row["timestamp"]) <= completed
        ]
        return {
            "samples": len(rows),
            **summarize_host_cpu(rows),
            **summarize_guest_cpu(agent_rows),
            "host_mem_used_peak_kib": max(
                int(row["host_mem_total_kib"]) - int(row["host_mem_available_kib"])
                for row in rows
            ),
            "host_mem_total_minus_free_peak_kib": max(
                int(row["host_mem_total_kib"]) - int(row["host_mem_free_kib"])
                for row in rows
            ),
            "qemu_count_peak": peak("qemu_count"),
            "qemu_rss_peak_kib": peak("qemu_rss_kib"),
            "qemu_pss_peak_kib": peak("qemu_pss_kib"),
            "qemu_pss_per_vm_peak_kib": max(per_vm_pss) if per_vm_pss else None,
            "qemu_ram_rss_peak_kib": peak("qemu_ram_rss_kib"),
            "qemu_ram_pss_peak_kib": peak("qemu_ram_pss_kib"),
            "qemu_ram_pss_per_vm_peak_kib": (
                max(per_vm_ram_pss) if per_vm_ram_pss else None
            ),
            "qemu_ram_private_peak_kib": peak("qemu_ram_private_kib"),
            "qemu_ram_shared_peak_kib": peak("qemu_ram_shared_kib"),
            "qemu_pmem_lower_rss_peak_kib": peak("qemu_pmem_lower_rss_kib"),
            "qemu_pmem_lower_pss_peak_kib": peak("qemu_pmem_lower_pss_kib"),
            "qemu_pmem_upper_rss_peak_kib": peak("qemu_pmem_upper_rss_kib"),
            "qemu_pmem_upper_pss_peak_kib": peak("qemu_pmem_upper_pss_kib"),
            "qemu_pmem_backing_rss_peak_kib": peak("qemu_pmem_backing_rss_kib"),
            "qemu_pmem_backing_pss_peak_kib": peak("qemu_pmem_backing_pss_kib"),
            "qemu_pmem_pss_peak_kib": peak("qemu_pmem_pss_kib"),
            "qemu_other_pss_peak_kib": peak("qemu_other_pss_kib"),
            "rootfs_lower_fincore_peak_bytes": peak(lower_column),
            "pmem_lower_fincore_peak_bytes": peak("pmem_lower_fincore_bytes"),
            "pmem_upper_fincore_peak_bytes": peak("pmem_upper_fincore_bytes"),
            "ublk_rootfs_fincore_peak_bytes": peak("ublk_rootfs_fincore_bytes"),
            "ublk_rootfs_cow_fincore_peak_bytes": peak(
                "ublk_rootfs_cow_fincore_bytes"
            ),
            "ublk_memory_base_fincore_peak_bytes": peak(
                "ublk_memory_base_fincore_bytes"
            ),
            "ublk_memory_cow_fincore_peak_bytes": peak("ublk_memory_cow_fincore_bytes"),
            "daxfs_backing_fincore_peak_bytes": peak("daxfs_backing_fincore_bytes"),
            "daxfs_region_cow_fincore_peak_bytes": peak(
                "daxfs_region_cow_fincore_bytes"
            ),
            "daxfs_region_base_fincore_peak_bytes": peak(
                "daxfs_region_base_fincore_bytes"
            ),
        }

    def agent_window_guest_summary(self, rows: list[dict]) -> dict:
        used = []
        cache = []
        total = None
        for row in rows:
            row_used, row_cache = guest_used_cache_bytes(row)
            if row_used is not None:
                used.append(row_used)
            if row_cache is not None:
                cache.append(row_cache)
            if total is None and row.get("guest_memtotal_kib"):
                try:
                    total = int(row["guest_memtotal_kib"]) << 10
                except ValueError:
                    pass
        summary = {
            "tasks": 0,
            "tasks_with_periodic_samples": 0,
            "samples": len(rows),
            "periodic_samples": 0,
            "periodic_ok": None,
            "periodic_failed": None,
            "periodic_error": None,
            "step_error": None,
            "mem_total_bytes": total,
            "cpu_used_pct_mean": None,
            "cpu_used_pct_peak": None,
            "cpu_used_pct_p95": None,
        }
        for name, items in (("mem_used", used), ("mem_cache", cache)):
            summary[f"{name}_first_bytes"] = items[0] if items else None
            summary[f"{name}_last_bytes"] = items[-1] if items else None
            summary[f"{name}_peak_bytes"] = max(items) if items else None
            summary[f"{name}_growth_bytes"] = (
                max(items) - items[0] if items else None
            )
        return summary

    def developer_window(self, trial_dir: Path, duration: float) -> tuple[float, float]:
        samples_path = trial_dir / "step-samples.csv"
        bounds = []
        if samples_path.is_file():
            with samples_path.open(encoding="utf-8-sig", newline="") as stream:
                for row in csv.DictReader(stream):
                    stamp = row.get("started_at")
                    if not stamp:
                        continue
                    try:
                        start = datetime.fromisoformat(stamp).timestamp()
                        elapsed = float(row.get("elapsed_sec") or 0)
                    except ValueError:
                        continue
                    bounds.append((start, start + max(0.0, elapsed)))
        if bounds:
            return min(item[0] for item in bounds), max(item[1] for item in bounds)
        mtime = trial_dir.stat().st_mtime if trial_dir.is_dir() else time.time()
        return mtime - duration, mtime

    def developer_benchmark_summary(self) -> dict | None:
        rows = read_developer_ratio_rows(self.bench_dir)
        if not rows:
            return None
        all_agent_rows = read_agent_rows(self.benchmark_agent_guest_metrics)
        batches = []
        for row in rows:
            ratio = int(float(row["ratio"]))
            repeat = int(float(row["repeat"]))
            concurrency = int(float(row["concurrency"]))
            trial_dir = self.bench_dir / f"ratio-{ratio:02d}" / f"repeat-{repeat:02d}"
            duration = float(row.get("requested_duration_sec") or row.get("actual_duration_sec") or 0)
            window = self.developer_window(trial_dir, duration)
            win_agent_rows = [
                agent_row
                for agent_row in all_agent_rows
                if window[0] <= float(agent_row["timestamp"]) <= window[1]
            ]
            completed = int(float(row.get("completed_tasks") or 0))
            interrupted = int(float(row.get("interrupted_tasks") or 0))
            failed_tasks = int(float(row.get("failed_tasks") or 0))
            sample_commands = int(float(row.get("sample_commands") or 0))
            batch = {
                "ratio": ratio,
                "repeat": repeat,
                "bench_kind": "developer",
                "concurrency": concurrency,
                "running_peak": int(float(row.get("running_concurrency") or concurrency)),
                "total": None,
                "succeeded": completed,
                "failed": failed_tasks,
                "prepare_failed": 0,
                "interrupted": interrupted,
                "sample_commands": sample_commands,
                "completed_tasks": completed,
                "interrupted_tasks": interrupted,
                "failed_tasks": failed_tasks,
                "error": None if row.get("error_status") == "ok" else row.get("error_status"),
                "elapsed_sec": duration,
                "throughput_tasks_per_sec": completed / duration if duration else None,
                "throughput_commands_per_sec": sample_commands / duration if duration else None,
                "started_at": datetime.fromtimestamp(window[0]).astimezone().isoformat(),
                "completed_at": datetime.fromtimestamp(window[1]).astimezone().isoformat(),
                "guest_metrics": self.agent_window_guest_summary(win_agent_rows),
                "memory": self.batch_memory({}, window=window),
            }
            batches.append(batch)
        bench_host_rows = []
        if self.benchmark_host_metrics.is_file():
            with self.benchmark_host_metrics.open(encoding="utf-8", newline="") as stream:
                bench_host_rows = list(csv.DictReader(stream))
        tasks = sum(b["succeeded"] + b["interrupted"] + b["failed"] for b in batches)
        return {
            "bench_kind": "developer",
            "base_count": self.base_count,
            "ratios": self.ratios,
            "repeats": self.repeats,
            "total_multiplier": self.total_multiplier,
            "tasks": tasks,
            "succeeded": sum(b["succeeded"] for b in batches),
            "failed": sum(b["failed"] for b in batches),
            "interrupted": sum(b["interrupted"] for b in batches),
            "prepare_failed": 0,
            "commands": sum(b["sample_commands"] for b in batches),
            "guest_metrics": self.agent_window_guest_summary(all_agent_rows),
            "cpu_metrics": {
                **summarize_host_cpu(bench_host_rows),
                **summarize_guest_cpu(all_agent_rows),
            },
            "host_metrics": self.host_summary(self.benchmark_host_metrics),
            "pagecache_metrics": self.pagecache_summary(
                self.benchmark_pagecache_metrics
            ),
            "batches": batches,
        }

    def benchmark_summary(self) -> dict | None:
        result_pairs = self.load_results(self.bench_dir)
        if not result_pairs:
            if read_developer_ratio_rows(self.bench_dir):
                return self.developer_benchmark_summary()
            return None
        documents = [document for _, document in result_pairs]
        batches = []
        for path in sorted(self.bench_dir.rglob("batch-summary.json")):
            batch = json.loads(path.read_text(encoding="utf-8"))
            batch_documents = [
                document for _, document in self.load_results(path.parent)
            ]
            guest_metrics = self.guest_summary(batch_documents)
            if not self.profile.requires_envd_samples and not guest_metrics.get("samples"):
                started = datetime.fromisoformat(batch["started_at"]).timestamp()
                completed = datetime.fromisoformat(batch["completed_at"]).timestamp()
                win_rows = [
                    r for r in read_agent_rows(self.benchmark_agent_guest_metrics)
                    if started <= float(r["timestamp"]) <= completed
                ]
                guest_metrics = self.agent_window_guest_summary(win_rows)
            batches.append(
                {
                    "ratio": int(path.parent.parent.name.split("-")[1]),
                    "repeat": int(path.parent.name.split("-")[1]),
                    "concurrency": batch.get("concurrency"),
                    "running_peak": (batch.get("running_slots") or {}).get(
                        "peak_active"
                    ),
                    "total": batch.get("total"),
                    "succeeded": batch.get("succeeded"),
                    "failed": batch.get("failed"),
                    "prepare_failed": sum(
                        self.profile.trajectory_error(self, document) is not None
                        for document in batch_documents
                    ),
                    "interrupted": batch.get("interrupted"),
                    "error": batch.get("error"),
                    "elapsed_sec": batch.get("elapsed_sec"),
                    "throughput_tasks_per_sec": (
                        batch.get("total") / batch["elapsed_sec"]
                        if batch.get("elapsed_sec")
                        else None
                    ),
                    "started_at": batch.get("started_at"),
                    "completed_at": batch.get("completed_at"),
                    "guest_metrics": guest_metrics,
                    "memory": self.batch_memory(batch),
                }
            )
        bench_host_rows = []
        if self.benchmark_host_metrics.is_file():
            with self.benchmark_host_metrics.open(encoding="utf-8", newline="") as stream:
                bench_host_rows = list(csv.DictReader(stream))
        return {
            "bench_kind": "batch",
            "base_count": self.base_count,
            "ratios": self.ratios,
            "repeats": self.repeats,
            "total_multiplier": self.total_multiplier,
            "tasks": len(documents),
            "succeeded": sum(bool(document.get("succeeded")) for document in documents),
            "failed": sum(not document.get("succeeded") for document in documents),
            "prepare_failed": sum(
                self.profile.trajectory_error(self, document) is not None
                for document in documents
            ),
            "commands": sum(document.get("commands") or 0 for document in documents),
            "guest_metrics": (
                self.guest_summary(documents)
                if self.profile.requires_envd_samples or self.guest_summary(documents).get("samples")
                else self.agent_window_guest_summary(read_agent_rows(self.benchmark_agent_guest_metrics))
            ),
            "cpu_metrics": {
                **summarize_host_cpu(bench_host_rows),
                **summarize_guest_cpu(
                    read_agent_rows(self.benchmark_agent_guest_metrics)
                ),
            },
            "host_metrics": self.host_summary(self.benchmark_host_metrics),
            "pagecache_metrics": self.pagecache_summary(
                self.benchmark_pagecache_metrics
            ),
            "batches": batches,
        }

    def _agent_metrics_line(self, agent_metrics: dict, bytes_mib) -> str:
        """The summary_md line for the agent-relay guest channel."""
        if not agent_metrics.get("samples"):
            return f"- Guest agent（vsock）：无样本（未运行或 {self.profile.env_prefix}_AGENT_SAMPLE=0）"
        parts = [
            f"- Guest agent（vsock）：{agent_metrics['samples']} 个样本"
            f"（沙箱 {len(agent_metrics.get('sandbox_ids') or [])} 个）"
        ]
        if agent_metrics.get("mem_used_peak_bytes") is not None:
            parts.append(
                f"used 峰值 {bytes_mib(agent_metrics['mem_used_peak_bytes'])} MiB"
            )
        comparison = agent_metrics.get("envd_comparison") or {}
        if comparison.get("pairs"):
            parts.append(
                f"与 envd 最近邻对齐 {comparison['pairs']} 对"
                f"（used 最大差 {bytes_mib(comparison['mem_used_abs_diff_max_bytes'])} MiB、"
                f"均值 {bytes_mib(comparison['mem_used_abs_diff_mean_bytes'])} MiB，"
                f"采样间隔最大 {comparison['max_gap_sec']:.1f} s）"
            )
        if comparison.get("mem_total_mismatch_pairs"):
            parts.append(f"MemTotal 不一致对 {comparison['mem_total_mismatch_pairs']}")
        return "；".join(parts)

    def write_summary(self, exit_code: int) -> None:
        if self.result is None:
            paths = sorted(self.replay_dir.rglob("replay-result.json"))
            if len(paths) == 1:
                self.result_path = paths[0]
                self.result = json.loads(paths[0].read_text(encoding="utf-8"))
        steps = self.result.get("steps", []) if self.result else []
        replay = None
        if self.result:
            replay = {
                key: self.result.get(key)
                for key in (
                    "succeeded",
                    "replay_completed",
                    "cleanup_succeeded",
                    "sandbox_id",
                    "commands",
                    "succeeded_commands",
                    "failed_commands",
                    "elapsed_sec",
                    "sandbox_create_sec",
                    "first_command_to_last_command_sec",
                )
            }
            replay["timed_out_commands"] = sum(
                bool(step.get("timed_out")) for step in steps
            )
            replay["prepare_error"] = self.profile.trajectory_error(self, self.result)
        guest_metrics = self.guest_summary()
        host_metrics = self.host_summary()
        pagecache_metrics = self.pagecache_summary()
        agent_metrics = self.agent_guest_summary()
        benchmark = self.benchmark_summary()
        template_parameters = {
            "mode": self.mode,
            "lower": self.lower_fs,
            "upper_pmem": self.mode == "pmem",
            "backing_pmem": self.mode == "daxfs",
            "memory": self.memory,
            "smp": self.smp,
            "disk": self.disk,
            "customize": str(self.customize) if self.customize else None,
        }
        if self.requested_stage == "ab":
            template_parameters["ab_modes"] = list(self.ab_modes)
        data = {
            "dataset": self.profile.key,
            "bench_kind": self.bench_kind,
            "schema_version": "1.0",
            "status": self.status,
            "requested_stage": self.requested_stage,
            "failed_stage": self.stage if self.status != "passed" else None,
            "error": self.error,
            "exit_code": exit_code,
            "started_at": self.started_at,
            "finished_at": now_iso(),
            "elapsed_sec": time.monotonic() - self.started_monotonic,
            "host": {"machine": platform.machine(), "accel": self.accel},
            "suite": str(self.suite),
            "image": self.image,
            "template": self.template,
            "mode": self.mode,
            "template_parameters": template_parameters,
            "api_url": self.api_url,
            "trajectory": str(self.trajectory) if self.trajectory else None,
            "trajectory_steps": self.trajectory_steps,
            "skip_delays": self.skip_delays,
            "request_timeout_sec": self.request_timeout,
            "command_timeout_sec": self.command_timeout,
            "guest_sample_interval_sec": self.guest_sample_interval,
            "host_sample_interval_sec": self.host_sample_interval,
            "replay_exit_code": self.replay_rc,
            "bench_exit_code": self.bench_rc,
            "report_exit_code": self.report_rc,
            "report_exit_codes": self.report_rcs,
            "replay": replay,
            "benchmark": benchmark,
            "comparison": self.comparison,
            "guest_metrics": guest_metrics,
            "host_metrics": host_metrics,
            "pagecache_metrics": pagecache_metrics,
            "agent_metrics": agent_metrics,
            "paths": {
                "run_dir": str(self.run_dir),
                "mock_dir": str(self.mock_dir),
                "replay_dir": str(self.replay_dir),
                "replay_result": str(self.result_path) if self.result_path else None,
                "html_report": str(self.replay_dir / "index.html"),
                "guest_metrics": str(self.replay_dir / "envd-metrics.csv"),
                "agent_guest_metrics": str(self.agent_guest_metrics),
                "host_metrics": str(self.host_metrics),
                "pagecache_metrics": str(self.pagecache_metrics),
                "benchmark_agent_guest_metrics": str(
                    self.benchmark_agent_guest_metrics
                ),
                "benchmark_dir": str(self.bench_dir),
                "benchmark_html_report": str(self.bench_dir / "index.html"),
                "benchmark_host_metrics": str(self.benchmark_host_metrics),
                "benchmark_pagecache_metrics": str(self.benchmark_pagecache_metrics),
                "benchmark_image_map": str(self.bench_image_map),
                "comparison_json": str(self.comparison_json),
                "comparison_md": str(self.comparison_md),
                "comparison_html": str(self.comparison_html),
                "comparison_charts_dir": str(self.comparison_charts_dir),
                "benchmark_serve_log": str(self.log_dir / "benchmark-serve.log"),
                "serve_log": str(self.log_dir / "serve.log"),
                "run_config": str(self.config_path),
                "stage_history": str(self.stage_history),
            },
        }
        self.summary_json.write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        lines = [
            f"# {self.profile.title} 轨迹回放与共享内存 summary",
            "",
            f"- 状态：**{self.status.upper()}**",
            f"- 请求阶段：`{self.requested_stage}`；结束位置：`{self.stage}`",
            f"- 总耗时：{data['elapsed_sec']:.1f} s",
        ]
        if self.image is not None:
            lines.append(f"- 镜像：`{self.image}`")
        else:
            lines.append(f"- 轨迹数：{len(self.selected_stems)}（逐轨迹镜像见 manifest.json）")
        lines.extend([
            (
                f"- 模板：{' vs '.join(self.ab_modes)}，{self.accel}"
                if self.requested_stage in {"ab", "report"} and self.is_ab_report_root()
                else f"- 模板：`{self.template}`（{self.mode_description()}，{self.accel}）"
            ),
            f"- 轨迹：`{self.trajectory}`（{self.trajectory_steps or '?'} 步）",
            f"- 跳过录制等待：{self.skip_delays}",
            "",
        ])
        if self.error:
            lines.extend([f"错误：{self.error}", ""])
        if replay:
            lines.extend(
                [
                    "## 回放结果",
                    "",
                    f"- succeeded：`{replay['succeeded']}`",
                    (
                        f"- 命令：{replay['commands']}，成功 {replay['succeeded_commands']}，"
                        f"非零/失败 {replay['failed_commands']}，超时 {replay['timed_out_commands']}"
                    ),
                    f"- 沙箱创建：{replay['sandbox_create_sec']} s",
                    f"- 首命令到末命令：{replay['first_command_to_last_command_sec']} s",
                    "",
                ]
            )

        def bytes_mib(value: int | None) -> str:
            return "n/a" if value is None else f"{value / 2**20:.1f}"

        def kib_mib(value: int | None) -> str:
            return "n/a" if value is None else f"{value / 1024:.1f}"

        if benchmark:
            lines.extend(
                [
                    "## 多轨迹并发",
                    "",
                    f"- 任务：{benchmark['tasks']}，成功 {benchmark['succeeded']}，失败 {benchmark['failed']}",
                    f"- base-count：{benchmark['base_count']}；ratios：{benchmark['ratios']}；repeats：{benchmark['repeats']}",
                    f"- Guest 样本：{benchmark['guest_metrics']['samples']}",
                    "",
                ]
            )
            for batch in benchmark["batches"]:
                memory = batch["memory"]
                lines.append(
                    f"- ratio={batch['ratio']} repeat={batch['repeat']} "
                    f"concurrency={batch['concurrency']} running_peak={batch['running_peak']}："
                    f"QEMU 总 PSS 峰值 {kib_mib(memory.get('qemu_pss_peak_kib'))} MiB；"
                    f"RAM PSS {kib_mib(memory.get('qemu_ram_pss_peak_kib'))} MiB"
                    f"（private {kib_mib(memory.get('qemu_ram_private_peak_kib'))} / "
                    f"shared RSS {kib_mib(memory.get('qemu_ram_shared_peak_kib'))}）；"
                    f"pmem host PSS {kib_mib(memory.get('qemu_pmem_pss_peak_kib'))} MiB；"
                    f"其他 PSS {kib_mib(memory.get('qemu_other_pss_peak_kib'))} MiB；"
                    f"每 VM RAM PSS 峰值 {kib_mib(memory.get('qemu_ram_pss_per_vm_peak_kib'))} MiB；"
                    f"{self.mode} lower fincore 峰值 {bytes_mib(memory.get('rootfs_lower_fincore_peak_bytes'))} MiB"
                )
            lines.append("")

        if self.comparison:
            base_mode = self.comparison["baseline_mode"]
            exp_modes = self.comparison["experiment_modes"]
            lines.extend(
                [
                    f"## {' vs '.join(self.comparison['modes'])} A/B",
                    "",
                    f"- 对比报告：`{self.comparison_md}`",
                    f"- 折线对比图报告：`{self.comparison_html}`",
                    f"- 节省 = {base_mode} − 实验组；正数表示实验组占用更少。",
                ]
            )
            for batch in self.comparison["batches"]:
                for exp_mode in exp_modes:
                    savings = batch["savings"][exp_mode]
                    lines.append(
                        f"- 并发 {batch['concurrency']}（{exp_mode} vs {base_mode}）：host used 节省 "
                        f"{kib_mib(savings.get('host_mem_used_peak_kib'))} MiB；"
                        f"RAM PSS 节省 {kib_mib(savings.get('qemu_ram_pss_peak_kib'))} MiB；"
                        f"pmem host PSS 节省 {kib_mib(savings.get('qemu_pmem_pss_peak_kib'))} MiB；"
                        f"其他 QEMU PSS 节省 {kib_mib(savings.get('qemu_other_pss_peak_kib'))} MiB；"
                        f"QEMU 总 PSS 节省 {kib_mib(savings.get('qemu_pss_peak_kib'))} MiB"
                    )
            lines.append("")

        pmem_upper = pagecache_metrics.get("pmem_upper", {})
        ublk_rootfs = pagecache_metrics.get("ublk_rootfs", {})
        ublk_rootfs_cow = pagecache_metrics.get("ublk_rootfs_cow", {})
        ublk_base = pagecache_metrics.get("ublk_memory_base", {})
        ublk_cow = pagecache_metrics.get("ublk_memory_cow", {})
        daxfs_backing = pagecache_metrics.get("daxfs_backing", {})
        daxfs_region_base = pagecache_metrics.get("daxfs_region_base", {})
        daxfs_region_cow = pagecache_metrics.get("daxfs_region_cow", {})
        lines.extend(
            [
                "## 内存采样（MiB）",
                "",
                (
                    f"- Guest envd：{guest_metrics['samples']} 个样本；used "
                    f"{bytes_mib(guest_metrics['mem_used_first_bytes'])} → "
                    f"{bytes_mib(guest_metrics['mem_used_last_bytes'])}，峰值 "
                    f"{bytes_mib(guest_metrics['mem_used_peak_bytes'])}；cache 峰值 "
                    f"{bytes_mib(guest_metrics['mem_cache_peak_bytes'])}"
                ),
                self._agent_metrics_line(agent_metrics, bytes_mib),
                (
                    f"- Host：used {kib_mib(host_metrics.get('host_mem_used_first_kib'))} → "
                    f"{kib_mib(host_metrics.get('host_mem_used_last_kib'))}，峰值 "
                    f"{kib_mib(host_metrics.get('host_mem_used_peak_kib'))}；Cached 峰值 "
                    f"{kib_mib(host_metrics.get('host_cached_peak_kib'))}"
                ),
                (
                    f"- QEMU：RSS 峰值 {kib_mib(host_metrics.get('qemu_rss_peak_kib'))}；"
                    f"总 PSS 峰值 {kib_mib(host_metrics.get('qemu_pss_peak_kib'))}；"
                    f"RAM PSS {kib_mib(host_metrics.get('qemu_ram_pss_peak_kib'))}；"
                    f"pmem host PSS {kib_mib(host_metrics.get('qemu_pmem_pss_peak_kib'))}；"
                    f"其他 PSS {kib_mib(host_metrics.get('qemu_other_pss_peak_kib'))}"
                ),
                (
                    f"- Guest RAM host 映射：private RSS 峰值 "
                    f"{kib_mib(host_metrics.get('qemu_ram_private_peak_kib'))}；shared RSS 峰值 "
                    f"{kib_mib(host_metrics.get('qemu_ram_shared_peak_kib'))}；"
                    "共享页的实际物理内存分摊以 RAM PSS 为准"
                ),
                (
                    f"- {self.mode} lower fincore 峰值：{bytes_mib(host_metrics.get('fincore_peak_bytes'))}；"
                    f"pmem upper：{bytes_mib(pmem_upper.get('fincore_peak_bytes'))}"
                ),
                (
                    f"- ublk rootfs fincore 峰值：{bytes_mib(ublk_rootfs.get('fincore_peak_bytes'))}；"
                    f"ublk rootfs cow：{bytes_mib(ublk_rootfs_cow.get('fincore_peak_bytes'))}"
                ),
                (
                    f"- ublk memory base fincore 峰值：{bytes_mib(ublk_base.get('fincore_peak_bytes'))}；"
                    f"memory COW：{bytes_mib(ublk_cow.get('fincore_peak_bytes'))}"
                ),
                (
                    f"- daxfs backing fincore 峰值：{bytes_mib(daxfs_backing.get('fincore_peak_bytes'))}；"
                    f"daxfs region base fincore 峰值：{bytes_mib(daxfs_region_base.get('fincore_peak_bytes'))}；"
                    f"daxfs region COW fincore 峰值：{bytes_mib(daxfs_region_cow.get('fincore_peak_bytes'))}"
                ),
                "",
            ]
        )
        if guest_metrics.get("periodic_error"):
            lines.extend([f"Guest 周期采样错误：{guest_metrics['periodic_error']}", ""])
        lines.extend(
            [
                "## 产物",
                "",
                f"- HTML 报告：`{self.replay_dir / 'index.html'}`",
                f"- 逐命令 CSV：`{self.replay_dir / 'command-timing.csv'}`",
                f"- guest envd 采样：`{self.replay_dir / 'envd-metrics.csv'}`",
                f"- guest agent（vsock）采样：`{self.agent_guest_metrics}`",
                f"- 宿主机/QEMU 采样：`{self.host_metrics}`",
                f"- pmem/ublk pagecache 采样：`{self.pagecache_metrics}`",
                f"- 服务日志：`{self.log_dir / 'serve.log'}`",
                f"- 机器可读汇总：`{self.summary_json}`",
                "",
                "注意：非零命令退出不必然意味着回放失败，以 replay-result.json 顶层 succeeded 为准。",
            ]
        )
        if self.comparison:
            lines.extend(
                [
                    "",
                    f"- A/B 机器可读对比：`{self.comparison_json}`",
                    f"- A/B Markdown 对比：`{self.comparison_md}`",
                ]
            )
        if benchmark:
            lines.extend(
                [
                    "",
                    f"- 多轨迹 HTML：`{self.bench_dir / 'index.html'}`",
                    f"- 多轨迹 host/QEMU：`{self.benchmark_host_metrics}`",
                    f"- 多轨迹 pagecache：`{self.benchmark_pagecache_metrics}`",
                ]
            )
        if self.accel == "tcg":
            lines.append("TCG 结果只用于功能验证，不能作为性能结论。")
        self.summary_md.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def mode_description(self) -> str:
        if self.mode == "pmem":
            return "pmem + erofs + pmem upper"
        if self.mode == "daxfs":
            return "daxfs split（pmem0 每沙箱 COW region + pmem1 共享只读 backing_phys=）"
        return "ublk + ext4 + 单层 COW rootfs"

    @staticmethod
    def compare_benchmarks(summary_by_mode: dict[str, dict]) -> dict:
        modes = list(summary_by_mode)
        base_mode = modes[0]
        exp_modes = modes[1:]
        benchmarks = {}
        for mode, document in summary_by_mode.items():
            benchmark = document.get("benchmark")
            if not benchmark:
                raise StageError(
                    "A/B comparison needs benchmark results in every run directory "
                    f"({mode} has none)"
                )
            benchmarks[mode] = benchmark

        def batches_by_key(benchmark: dict) -> dict[tuple[int, int], dict]:
            return {
                (int(batch["ratio"]), int(batch["repeat"])): batch
                for batch in benchmark["batches"]
            }

        batches_by_mode = {
            mode: batches_by_key(benchmark)
            for mode, benchmark in benchmarks.items()
        }
        batch_keys = batches_by_mode[base_mode].keys()
        for mode, batches in batches_by_mode.items():
            if batches.keys() != batch_keys:
                raise StageError(
                    "A/B benchmark ratio/repeat batches do not match "
                    f"({mode} differs from {base_mode})"
                )

        comparisons = []
        for key in sorted(batch_keys):
            batch_by_mode = {
                mode: batches[key] for mode, batches in batches_by_mode.items()
            }
            baseline = batch_by_mode[base_mode]
            compare_fields = (
                ("concurrency",) if baseline.get("bench_kind") == "developer" else ("concurrency", "total")
            )
            for mode, batch in batch_by_mode.items():
                for field in compare_fields:
                    if batch.get(field) != baseline.get(field):
                        raise StageError(
                            f"A/B batch {key} has different {field} in {mode}: "
                            f"{batch.get(field)} vs {baseline.get(field)}"
                        )
            savings = {mode: {} for mode in exp_modes}
            metrics = (
                ("host_mem_used_peak_kib", "memory", "host_mem_used_peak_kib"),
                (
                    "host_mem_total_minus_free_peak_kib",
                    "memory",
                    "host_mem_total_minus_free_peak_kib",
                ),
                ("qemu_rss_peak_kib", "memory", "qemu_rss_peak_kib"),
                ("qemu_pss_peak_kib", "memory", "qemu_pss_peak_kib"),
                (
                    "qemu_pss_per_vm_peak_kib",
                    "memory",
                    "qemu_pss_per_vm_peak_kib",
                ),
                ("qemu_ram_rss_peak_kib", "memory", "qemu_ram_rss_peak_kib"),
                ("qemu_ram_pss_peak_kib", "memory", "qemu_ram_pss_peak_kib"),
                (
                    "qemu_ram_pss_per_vm_peak_kib",
                    "memory",
                    "qemu_ram_pss_per_vm_peak_kib",
                ),
                (
                    "qemu_ram_private_peak_kib",
                    "memory",
                    "qemu_ram_private_peak_kib",
                ),
                (
                    "qemu_ram_shared_peak_kib",
                    "memory",
                    "qemu_ram_shared_peak_kib",
                ),
                (
                    "qemu_pmem_lower_rss_peak_kib",
                    "memory",
                    "qemu_pmem_lower_rss_peak_kib",
                ),
                (
                    "qemu_pmem_lower_pss_peak_kib",
                    "memory",
                    "qemu_pmem_lower_pss_peak_kib",
                ),
                (
                    "qemu_pmem_upper_rss_peak_kib",
                    "memory",
                    "qemu_pmem_upper_rss_peak_kib",
                ),
                (
                    "qemu_pmem_upper_pss_peak_kib",
                    "memory",
                    "qemu_pmem_upper_pss_peak_kib",
                ),
                (
                    "qemu_pmem_backing_rss_peak_kib",
                    "memory",
                    "qemu_pmem_backing_rss_peak_kib",
                ),
                (
                    "qemu_pmem_backing_pss_peak_kib",
                    "memory",
                    "qemu_pmem_backing_pss_peak_kib",
                ),
                ("qemu_pmem_pss_peak_kib", "memory", "qemu_pmem_pss_peak_kib"),
                ("qemu_other_pss_peak_kib", "memory", "qemu_other_pss_peak_kib"),
                (
                    "guest_mem_used_first_bytes",
                    "guest_metrics",
                    "mem_used_first_bytes",
                ),
                (
                    "guest_mem_used_peak_bytes",
                    "guest_metrics",
                    "mem_used_peak_bytes",
                ),
                (
                    "guest_mem_used_growth_bytes",
                    "guest_metrics",
                    "mem_used_growth_bytes",
                ),
                (
                    "guest_mem_cache_first_bytes",
                    "guest_metrics",
                    "mem_cache_first_bytes",
                ),
                (
                    "guest_mem_cache_peak_bytes",
                    "guest_metrics",
                    "mem_cache_peak_bytes",
                ),
                (
                    "guest_mem_cache_growth_bytes",
                    "guest_metrics",
                    "mem_cache_growth_bytes",
                ),
                ("host_cpu_busy_pct_mean", "memory", "host_cpu_busy_pct_mean"),
                ("host_cpu_busy_pct_peak", "memory", "host_cpu_busy_pct_peak"),
                ("host_cpu_iowait_pct_mean", "memory", "host_cpu_iowait_pct_mean"),
                ("qemu_cpu_pct_mean", "memory", "qemu_cpu_pct_mean"),
                ("ublk_cpu_pct_mean", "memory", "ublk_cpu_pct_mean"),
                ("guest_cpu_busy_pct_mean", "memory", "guest_cpu_busy_pct_mean"),
                ("guest_cpu_busy_pct_peak", "memory", "guest_cpu_busy_pct_peak"),
                ("guest_cpu_steal_pct_mean", "memory", "guest_cpu_steal_pct_mean"),
                ("guest_cpu_iowait_pct_mean", "memory", "guest_cpu_iowait_pct_mean"),
                (
                    "guest_cpu_per_vm_busy_pct_mean",
                    "memory",
                    "guest_cpu_per_vm_busy_pct_mean",
                ),
                ("guest_envd_cpu_used_pct_mean", "guest_metrics", "cpu_used_pct_mean"),
                ("guest_envd_cpu_used_pct_peak", "guest_metrics", "cpu_used_pct_peak"),
                ("elapsed_sec", "", "elapsed_sec"),
                ("throughput_tasks_per_sec", "", "throughput_tasks_per_sec"),
            )
            if baseline.get("bench_kind") == "developer":
                metrics += (
                    ("throughput_commands_per_sec", "", "throughput_commands_per_sec"),
                    ("sample_commands", "", "sample_commands"),
                )
            for exp_mode in exp_modes:
                experiment = batch_by_mode[exp_mode]
                mode_savings = savings[exp_mode]
                for output_name, section, field in metrics:
                    baseline_value = (
                        baseline.get(field)
                        if not section
                        else baseline.get(section, {}).get(field)
                    )
                    experiment_value = (
                        experiment.get(field)
                        if not section
                        else experiment.get(section, {}).get(field)
                    )
                    if not isinstance(baseline_value, (int, float)) or not isinstance(
                        experiment_value, (int, float)
                    ):
                        mode_savings[output_name] = None
                        mode_savings[f"{output_name}_percent"] = None
                        continue
                    difference = baseline_value - experiment_value
                    mode_savings[output_name] = difference
                    mode_savings[f"{output_name}_percent"] = (
                        difference / baseline_value * 100
                        if baseline_value > 0
                        else None
                    )

            def mode_entry(batch: dict) -> dict:
                mem = batch.get("memory") or {}
                cpu = {
                    key: value
                    for key, value in mem.items()
                    if "cpu" in key or key in ("cpu_samples", "guest_cpu_samples")
                }
                mem_only = {
                    key: value for key, value in mem.items() if key not in cpu
                }
                entry = {
                    "running_peak": batch.get("running_peak"),
                    "succeeded": batch.get("succeeded"),
                    "failed": batch.get("failed"),
                    "elapsed_sec": batch.get("elapsed_sec"),
                    "throughput_tasks_per_sec": batch.get("throughput_tasks_per_sec"),
                    "memory": mem_only,
                    "cpu": cpu,
                    "guest_metrics": batch.get("guest_metrics"),
                }
                if batch.get("bench_kind") == "developer":
                    entry.update(
                        {
                            "completed_tasks": batch.get("completed_tasks"),
                            "interrupted_tasks": batch.get("interrupted_tasks"),
                            "sample_commands": batch.get("sample_commands"),
                            "throughput_commands_per_sec": batch.get("throughput_commands_per_sec"),
                        }
                    )
                return entry

            comparisons.append(
                {
                    "ratio": baseline["ratio"],
                    "repeat": baseline["repeat"],
                    "concurrency": baseline["concurrency"],
                    "total": baseline["total"],
                    **{mode: mode_entry(batch) for mode, batch in batch_by_mode.items()},
                    "savings": savings,
                }
            )
        return {
            "schema_version": "2.0",
            "modes": modes,
            "baseline_mode": base_mode,
            "experiment_modes": exp_modes,
            "definition": (
                f"savings = {base_mode} - mode, computed per experiment mode; "
                "positive values mean the experiment mode uses less"
            ),
            "base_count": benchmarks[base_mode].get("base_count"),
            "ratios": benchmarks[base_mode].get("ratios"),
            "repeats": benchmarks[base_mode].get("repeats"),
            "total_multiplier": benchmarks[base_mode].get("total_multiplier"),
            "batches": comparisons,
        }

    def write_comparison(self) -> None:
        run_dirs = {mode: self.run_dir / mode for mode in self.ab_modes}
        summary_by_mode = {
            mode: json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))
            for mode, run_dir in run_dirs.items()
        }
        self.comparison = self.compare_benchmarks(summary_by_mode)
        self.comparison.update(
            {"run_dirs": {mode: str(run_dir) for mode, run_dir in run_dirs.items()}}
        )
        self.comparison_json.write_text(
            json.dumps(self.comparison, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

        def kib_mib(value: float | None) -> str:
            return "n/a" if value is None else f"{value / 1024:.1f}"

        def percent(value: float | None) -> str:
            return "n/a" if value is None else f"{value:.1f}%"

        def bytes_mib(value: float | None) -> str:
            return "n/a" if value is None else f"{value / 2**20:.1f}"

        def saving_cell(savings: dict, name: str) -> str:
            return (
                f"{kib_mib(savings.get(name))} "
                f"({percent(savings.get(f'{name}_percent'))})"
            )

        def byte_saving_cell(savings: dict, name: str) -> str:
            return (
                f"{bytes_mib(savings.get(name))} "
                f"({percent(savings.get(f'{name}_percent'))})"
            )

        def guest_span(metrics: dict, name: str) -> str:
            first = metrics.get(f"{name}_first_bytes")
            peak = metrics.get(f"{name}_peak_bytes")
            if first is None or peak is None:
                return "n/a"
            return f"{bytes_mib(first)}→{bytes_mib(peak)}"

        base_mode = self.comparison["baseline_mode"]
        exp_modes = self.comparison["experiment_modes"]
        modes = self.comparison["modes"]
        lines = [
            f"# {' vs '.join(modes)} 多沙箱内存 A/B",
            "",
            f"- {base_mode} 基线：`{run_dirs[base_mode]}`",
            *[f"- {mode} 实验组：`{run_dirs[mode]}`" for mode in exp_modes],
            f"- 节省 = {base_mode} − 实验组；每个实验组分别相对基线计算，"
            "正数表示实验组占用更少，负数表示实验组占用更多。",
            "- 以下为各批采样窗口内的独立峰值差；各列可能来自不同采样时刻，不能把不同列直接相加。",
            "- RAM PSS 是 guest RAM VMA 在 host 上的实际物理页分摊；pmem host PSS 是所有 virtio-pmem VMA 的分摊（pmem: lower+upper；daxfs: pmem0 region + pmem1 backing）。",
            "- host used = MemTotal - MemAvailable；它把大部分可回收 page cache 视为可用，不等于全部驻留物理页。",
            "",
        ]

        # 各模式绝对值对照：跨模式总量对比以这些列为准。
        absolute_header = []
        for mode in modes:
            absolute_header.extend(
                (f"{mode} 总 PSS", f"{mode} RAM PSS", f"{mode} host used")
            )
        lines.extend(
            [
                "## 各模式峰值绝对值（MiB）",
                "",
                "| ratio/repeat | 并发 | " + " | ".join(absolute_header) + " |",
                "| --- | ---: | " + " ---: | " * len(absolute_header),
            ]
        )
        for batch in self.comparison["batches"]:
            cells = []
            for mode in modes:
                memory = (batch.get(mode) or {}).get("memory") or {}
                cells.append(kib_mib(memory.get("qemu_pss_peak_kib")))
                cells.append(kib_mib(memory.get("qemu_ram_pss_peak_kib")))
                cells.append(kib_mib(memory.get("host_mem_used_peak_kib")))
            lines.append(
                f"| {batch['ratio']}/{batch['repeat']} | {batch['concurrency']} | "
                + " | ".join(cells)
                + " |"
            )

        def savings_section(exp_mode: str) -> list[str]:
            section = [
                "",
                f"## {exp_mode} 相对 {base_mode} 的节省（节省 = {base_mode} − {exp_mode}）",
                "",
                "| ratio/repeat | 并发 | RAM PSS 节省 MiB (%) | pmem lower/region PSS 节省 MiB (%) | pmem upper PSS 节省 MiB (%) | pmem backing PSS 节省 MiB (%) | pmem host PSS 节省 MiB (%) | 其他 PSS 节省 MiB (%) | QEMU 总 PSS 节省 MiB (%) | host used 节省 MiB (%) |",
                "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
            ]
            for batch in self.comparison["batches"]:
                savings = batch["savings"][exp_mode]
                cells = [
                    saving_cell(savings, name)
                    for name in (
                        "qemu_ram_pss_peak_kib",
                        "qemu_pmem_lower_pss_peak_kib",
                        "qemu_pmem_upper_pss_peak_kib",
                        "qemu_pmem_backing_pss_peak_kib",
                        "qemu_pmem_pss_peak_kib",
                        "qemu_other_pss_peak_kib",
                        "qemu_pss_peak_kib",
                        "host_mem_used_peak_kib",
                    )
                ]
                section.append(
                    f"| {batch['ratio']}/{batch['repeat']} | {batch['concurrency']} | "
                    + " | ".join(cells)
                    + " |"
                )
            return section

        for exp_mode in exp_modes:
            lines.extend(savings_section(exp_mode))
        lines.extend(
            [
                "",
                "## Guest envd 内存（MiB）",
                "",
                "- guest mem_used = MemTotal - MemAvailable：内核仅保留 min(文件缓存/2, wmark_low)（约 55 MiB）与一半 SReclaimable，已排除绝大部分文件页缓存，不能再减 mem_cache。",
                "- guest mem_cache = Cached + SReclaimable（含 tmpfs/shmem 与非 DAX 文件缓存）；ublk 的 guest cache 对应 pmem/daxfs 的宿主机 pmem 页，不是额外开销，跨模式物理总量以 QEMU 总 PSS 为准。",
            ]
        )
        for exp_mode in exp_modes:
            lines.extend(
                [
                    "",
                    f"### {exp_mode} 相对 {base_mode}（峰值节省 = {base_mode} − {exp_mode}）",
                    "",
                    f"| ratio/repeat | 并发 | {base_mode} used 首→峰 | {exp_mode} used 首→峰 | used 峰值节省 | {base_mode} cache 首→峰 | {exp_mode} cache 首→峰 | cache 峰值节省 |",
                    "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
                ]
            )
            for batch in self.comparison["batches"]:
                savings = batch["savings"][exp_mode]
                base_guest = batch[base_mode].get("guest_metrics") or {}
                exp_guest = batch[exp_mode].get("guest_metrics") or {}
                lines.append(
                    f"| {batch['ratio']}/{batch['repeat']} | {batch['concurrency']} | "
                    f"{guest_span(base_guest, 'mem_used')} | {guest_span(exp_guest, 'mem_used')} | "
                    f"{byte_saving_cell(savings, 'guest_mem_used_peak_bytes')} | "
                    f"{guest_span(base_guest, 'mem_cache')} | {guest_span(exp_guest, 'mem_cache')} | "
                    f"{byte_saving_cell(savings, 'guest_mem_cache_peak_bytes')} |"
                )
        def pct(value: float | None) -> str:
            return "n/a" if value is None else f"{value:.1f}%"

        def sec(value: float | None) -> str:
            return "n/a" if value is None else f"{value:.1f}s"

        lines.extend(
            [
                "",
                "## CPU 与吞吐对比",
                "",
                "- host CPU busy = 整机 `/proc/stat` 非 idle jiffies 占比（0–100%）；QEMU / ublk daemon CPU 为各自进程 utime+stime 占整机 CPU 容量的百分比（同分母，可直接与 host busy 对比）。",
                "- guest 整机 CPU busy / steal / iowait 来自 agent vsock 通道的 `/proc/stat` jiffies 差值（按 vCPU 加权）；每 VM CPU busy 为各沙箱忙碌占比的均值。",
                "- envd `cpu_used_pct` 为单 VM 内全部 vCPU 的平均忙碌百分比（gopsutil，0–100%）。",
            ]
        )
        for exp_mode in exp_modes:
            lines.extend(
                [
                    "",
                    f"### {base_mode} → {exp_mode}",
                    "",
                    f"| ratio/repeat | 并发 | 批次耗时 {base_mode}→{exp_mode} | 吞吐 {base_mode}→{exp_mode} (tasks/s) | Host CPU busy 均值/峰值 | QEMU CPU 均值/峰值 | ublk daemon CPU 均值/峰值 | Guest 整机 busy 均值/峰值 | Guest steal 均值/峰值 | Guest 每 VM busy 均值 |",
                    "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
                ]
            )
            for batch in self.comparison["batches"]:
                bc = batch[base_mode].get("cpu") or {}
                ec = batch[exp_mode].get("cpu") or {}
                lines.append(
                    f"| {batch['ratio']}/{batch['repeat']} | {batch['concurrency']} | "
                    f"{sec(batch[base_mode].get('elapsed_sec'))}→{sec(batch[exp_mode].get('elapsed_sec'))} | "
                    f"{(batch[base_mode].get('throughput_tasks_per_sec') or 0):.3f}→{(batch[exp_mode].get('throughput_tasks_per_sec') or 0):.3f} | "
                    f"{pct(bc.get('host_cpu_busy_pct_mean'))}/{pct(bc.get('host_cpu_busy_pct_peak'))} → "
                    f"{pct(ec.get('host_cpu_busy_pct_mean'))}/{pct(ec.get('host_cpu_busy_pct_peak'))} | "
                    f"{pct(bc.get('qemu_cpu_pct_mean'))}/{pct(bc.get('qemu_cpu_pct_peak'))} → "
                    f"{pct(ec.get('qemu_cpu_pct_mean'))}/{pct(ec.get('qemu_cpu_pct_peak'))} | "
                    f"{pct(bc.get('ublk_cpu_pct_mean'))}/{pct(bc.get('ublk_cpu_pct_peak'))} → "
                    f"{pct(ec.get('ublk_cpu_pct_mean'))}/{pct(ec.get('ublk_cpu_pct_peak'))} | "
                    f"{pct(bc.get('guest_cpu_busy_pct_mean'))}/{pct(bc.get('guest_cpu_busy_pct_peak'))} → "
                    f"{pct(ec.get('guest_cpu_busy_pct_mean'))}/{pct(ec.get('guest_cpu_busy_pct_peak'))} | "
                    f"{pct(bc.get('guest_cpu_steal_pct_mean'))}/{pct(bc.get('guest_cpu_steal_pct_peak'))} → "
                    f"{pct(ec.get('guest_cpu_steal_pct_mean'))}/{pct(ec.get('guest_cpu_steal_pct_peak'))} | "
                    f"{pct(bc.get('guest_cpu_per_vm_busy_pct_mean'))} → {pct(ec.get('guest_cpu_per_vm_busy_pct_mean'))} |"
                )
        lines.extend(
            [
                "",
                "各组绝对值、每 VM RAM/总 PSS、RAM private/shared、QEMU RSS、guest mem_used/mem_cache 首末峰值与增长量及 host MemTotal-MemFree 差值见 comparison.json。",
                "各组完整的 lower/upper/backing、memory.raw fincore 见各自 pagecache CSV；块设备 page cache 以 QEMU 对应 VMA 的 smaps 为准。",
                "TCG 可做内存结构对照；耗时与性能结论必须在 KVM 上复测。",
            ]
        )
        charts = self.write_comparison_charts()
        if charts:
            titles = {
                "savings.svg": f"实验组收益随并发变化（相对 {base_mode}）",
                "host-qemu-memory.svg": "宿主机 / QEMU 物理内存随并发变化",
                "per-vm-memory.svg": "每 VM 扩展性与私有内存随并发变化",
                "guest-memory.svg": "Guest 内部内存与 Pagecache 随并发变化",
                "cpu.svg": "Host / Guest CPU 随并发变化",
            }
            lines.extend(
                [
                    "",
                    "## 折线对比图",
                    "",
                    f"- 自包含 HTML 报告：[comparison.html]({self.comparison_html.name})",
                    "",
                ]
            )
            for name in charts:
                title = titles.get(name, f"批次时序对比（{name}）")
                lines.extend([f"### {title}", "", f"![{title}](charts/{name})", ""])
        self.comparison_md.write_text("\n".join(lines) + "\n", encoding="utf-8")
        if charts:
            self.write_comparison_html(charts)

    def write_comparison_charts(self) -> list[str]:
        if not self.python.is_file():
            self.log(f"missing {self.python}; skipping A/B charts (run --stage build first)")
            return []
        self.stage = "ab-charts"
        if self.comparison_charts_dir.exists():
            shutil.rmtree(self.comparison_charts_dir)
        env = os.environ.copy()
        env.setdefault("MPLCONFIGDIR", str(self.venv.parent / ".matplotlib"))
        result = subprocess.run(
            [
                str(self.python),
                "-c",
                AB_CHART_SCRIPT,
                str(self.comparison_json),
                str(self.comparison_charts_dir),
            ],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode:
            raise StageError(f"A/B chart generation failed: {result.stderr.strip()}")
        return json.loads(result.stdout)

    def write_comparison_html(self, charts: list[str]) -> None:
        self.stage = "ab-html"
        comparison = self.comparison
        modes = comparison["modes"]
        base_mode = comparison["baseline_mode"]
        exp_modes = comparison["experiment_modes"]
        run_dirs = comparison["run_dirs"]
        batches = comparison["batches"]
        last = batches[-1]

        def card(exp_mode: str, title: str, field: str, unit: str, scale: float) -> str:
            savings = last["savings"][exp_mode]
            value = savings.get(field)
            pct = savings.get(f"{field}_percent")
            if value is None:
                return ""
            pct_text = f"{pct:.1f}%" if isinstance(pct, (int, float)) else "n/a"
            css = "good" if value >= 0 else "bad"
            verb = "节省" if value >= 0 else "多出"
            return (
                f'<div class="card"><div class="card-title">{exp_mode}：{title}'
                f'（并发 {last["concurrency"]}）</div>'
                f'<div class="card-value {css}">{abs(value) / scale:,.1f} {unit}</div>'
                f'<div class="card-sub">{verb} {pct_text}（{base_mode} − {exp_mode}）</div></div>'
            )

        cards = "".join(
            card(exp_mode, title, field, unit, scale)
            for exp_mode in exp_modes
            for title, field, unit, scale in (
                ("QEMU 总 PSS", "qemu_pss_peak_kib", "MiB", 1024),
                ("Guest RAM PSS", "qemu_ram_pss_peak_kib", "MiB", 1024),
                ("Host Used", "host_mem_used_peak_kib", "MiB", 1024),
                ("Guest mem_cache 峰值", "guest_mem_cache_peak_bytes", "MiB", 2**20),
            )
        )
        titles = {
            "savings.svg": f"1. 实验组收益随并发变化（相对 {base_mode}）",
            "host-qemu-memory.svg": "2. 宿主机 / QEMU 物理内存随并发变化",
            "per-vm-memory.svg": "3. 每 VM 扩展性与私有内存随并发变化",
            "guest-memory.svg": "4. Guest 内部内存与 Pagecache 随并发变化",
            "cpu.svg": "5. Host / Guest CPU 随并发变化",
        }
        chart_sections = []
        for name in charts:
            heading = titles.get(name, f"6. 批次时序对比（{name}）")
            svg = (self.comparison_charts_dir / name).read_text(encoding="utf-8")
            svg = svg[svg.find("<svg") :]
            chart_sections.append(f"<section><h2>{heading}</h2>{svg}</section>")

        def mib(value: float | None) -> str:
            return "n/a" if value is None else f"{value / 1024:,.1f}"

        def bmib(value: float | None) -> str:
            return "n/a" if value is None else f"{value / 2**20:,.1f}"

        def pct_text(value: float | None) -> str:
            return "n/a" if value is None else f"{value:.1f}%"

        header_cells = ["ratio/repeat", "并发"]
        for mode in modes:
            header_cells.extend(
                (
                    f"{mode} QEMU PSS",
                    f"{mode} RAM PSS",
                    f"{mode} pmem host PSS",
                    f"{mode} host used",
                    f"{mode} mem_used",
                    f"{mode} mem_cache",
                    f"{mode} host CPU",
                    f"{mode} guest CPU",
                    f"{mode} guest steal",
                )
            )
        rows = []
        for batch in batches:
            cells = [f"{batch['ratio']}/{batch['repeat']}", str(batch["concurrency"])]
            for mode in modes:
                entry = batch[mode] or {}
                memory = entry.get("memory") or {}
                guest = entry.get("guest_metrics") or {}
                cpu = entry.get("cpu") or {}
                cells.extend(
                    (
                        mib(memory.get("qemu_pss_peak_kib")),
                        mib(memory.get("qemu_ram_pss_peak_kib")),
                        mib(memory.get("qemu_pmem_pss_peak_kib")),
                        mib(memory.get("host_mem_used_peak_kib")),
                        bmib(guest.get("mem_used_peak_bytes")),
                        bmib(guest.get("mem_cache_peak_bytes")),
                        pct_text(cpu.get("host_cpu_busy_pct_mean")),
                        pct_text(cpu.get("guest_cpu_busy_pct_mean")),
                        pct_text(cpu.get("guest_cpu_steal_pct_mean")),
                    )
                )
            rows.append("<tr>" + "".join(f"<td>{cell}</td>" for cell in cells) + "</tr>")
        config = {
            key: comparison.get(key)
            for key in ("base_count", "ratios", "repeats", "total_multiplier")
        }
        accel = json.loads(
            (self.run_dir / base_mode / "summary.json").read_text(encoding="utf-8")
        ).get("host", {}).get("accel", "unknown")
        def mode_link(mode: str) -> str:
            label = (
                f"{mode} 基线：<code>{run_dirs[mode]}</code>"
                if mode == base_mode
                else f"{mode} 实验组：<code>{run_dirs[mode]}</code>"
            )
            html_path = Path(run_dirs[mode]) / "benchmark" / "index.html"
            if html_path.is_file():
                return label + f'（<a href="{mode}/benchmark/index.html">{mode} 单组报告</a>）'
            return label

        mode_links = "；<br>".join(mode_link(mode) for mode in modes)
        html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{' vs '.join(modes)} 多沙箱内存 A/B</title>
<style>
body {{ font-family: -apple-system, "Noto Sans CJK SC", "Segoe UI", sans-serif; margin: 0; background: #f6f8fa; color: #1f2328; }}
main {{ max-width: 1280px; margin: 0 auto; padding: 24px; }}
h1 {{ margin-bottom: 4px; }} h2 {{ margin-top: 32px; font-size: 18px; }}
.meta, .note {{ color: #57606a; font-size: 13px; line-height: 1.6; }}
.cards {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: 12px; margin: 20px 0; }}
.card {{ background: #fff; border: 1px solid #d0d7de; border-radius: 8px; padding: 14px 16px; }}
.card-title {{ font-size: 13px; color: #57606a; }}
.card-value {{ font-size: 26px; font-weight: 700; margin: 6px 0; }}
.card-sub {{ font-size: 12px; color: #57606a; }}
.good {{ color: #1a7f37; }} .bad {{ color: #cf222e; }}
section {{ background: #fff; border: 1px solid #d0d7de; border-radius: 8px; padding: 16px; margin-bottom: 20px; }}
section svg {{ width: 100%; height: auto; }}
table {{ width: 100%; border-collapse: collapse; background: #fff; font-size: 13px; }}
th, td {{ border: 1px solid #d0d7de; padding: 6px 8px; text-align: right; }}
th {{ background: #f0f3f6; }} td:nth-child(-n+2), th:nth-child(-n+2) {{ text-align: center; }}
a {{ color: #0969da; }}
</style>
</head>
<body><main>
<h1>{' vs '.join(modes)} 多沙箱内存 A/B</h1>
<div class="meta">
生成时间：{now_iso()}；加速方式：{accel}；并发参数：{config}；repeat 批次取均值。<br>
{mode_links}。<br>
</div>
<div class="cards">{cards}</div>
<div class="note">
口径：各点为批次采样窗口内峰值的均值；节省 = 基线 {base_mode} − 实验组，按实验组分别计算；
guest mem_used = MemTotal − MemAvailable（已排除绝大部分可回收文件页缓存，不能再减 mem_cache）；
guest mem_cache = Cached + SReclaimable（ublk 把文件缓存放在 guest RAM，pmem/daxfs 主要放在宿主机 pmem 映射中），跨模式物理总量以 QEMU 总 PSS 为准。
TCG 仅用于功能与内存结构验证，性能结论请在 KVM 复测。
</div>
{''.join(chart_sections)}
<section>
<h2>7. 峰值数据汇总（内存 MiB，CPU %）</h2>
<table>
<thead><tr>
{''.join(f'<th>{cell}</th>' for cell in header_cells)}
</tr></thead>
<tbody>{''.join(rows)}</tbody>
</table>
</section>
</main></body></html>
"""
        self.comparison_html.write_text(html, encoding="utf-8")
