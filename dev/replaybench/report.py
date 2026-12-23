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
import re
import shutil
import subprocess
import time
from datetime import datetime
from statistics import median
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
"""Render focused daxfs-benefit SVG charts from comparison.json (runs in the venv)."""

import json
import sys
from pathlib import Path
from statistics import median

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt

MODE_COLORS = {
    "daxfs": "#1a7f37",
    "pmem": "#1f6fb2",
    "ublk": "#e67e22",
}
COLOR_CYCLE = ("#8e44ad", "#16a085", "#d35400", "#7f8c8d")


def mode_color(mode, index=0):
    return MODE_COLORS.get(mode) or COLOR_CYCLE[index % len(COLOR_CYCLE)]


def series_by_concurrency(batches, mode, group, field, scale, agg="mean"):
    grouped = {}
    for batch in batches:
        entry = batch.get(mode) or {}
        source = (entry.get(group) or {}) if group else entry
        value = source.get(field)
        if isinstance(value, (int, float)):
            grouped.setdefault(int(batch["concurrency"]), []).append(value / scale)
    result = {}
    for conc, values in sorted(grouped.items()):
        if not values:
            continue
        result[conc] = median(values) if agg == "median" else sum(values) / len(values)
    return result


def pooled_throughput_series(batches, mode):
    tasks_by_conc = {}
    walls_by_conc = {}
    for batch in batches:
        entry = batch.get(mode) or {}
        tasks = entry.get("succeeded")
        if tasks is None:
            tasks = entry.get("total") if entry.get("total") is not None else batch.get("total")
        wall = entry.get("elapsed_sec")
        if isinstance(tasks, (int, float)) and isinstance(wall, (int, float)) and wall > 0:
            conc = int(batch["concurrency"])
            tasks_by_conc[conc] = tasks_by_conc.get(conc, 0.0) + tasks
            walls_by_conc[conc] = walls_by_conc.get(conc, 0.0) + wall
    return {
        conc: tasks_by_conc[conc] / walls_by_conc[conc]
        for conc in sorted(tasks_by_conc)
        if walls_by_conc.get(conc)
    }


def saving_pct_from_mean_series(batches, focus, peer, group, field):
    fseries = series_by_concurrency(batches, focus, group, field, 1)
    pseries = series_by_concurrency(batches, peer, group, field, 1)
    return {
        conc: (pseries[conc] - fseries[conc]) / pseries[conc] * 100.0
        for conc in fseries
        if conc in pseries and pseries[conc] > 0
    }


def plot_lines(ax, lines, title, ylabel, fmt="{y:.1f}", zero_line=False):
    lines = [(label, color, lw, ls, data) for label, color, lw, ls, data in lines if data]
    if not lines:
        ax.set_visible(False)
        return
    plotted_y = []
    points_by_x = {}
    for label, color, lw, ls, data in lines:
        xs = sorted(data)
        ys = [data[x] for x in xs]
        plotted_y.extend(ys)
        ax.plot(xs, ys, label=label, color=color, linewidth=lw, linestyle=ls, marker="o", markersize=5)
        for x, y in zip(xs, ys):
            points_by_x.setdefault(x, []).append((y, color))
    all_xs = sorted(points_by_x)
    if zero_line:
        ax.axhline(0, color="#888888", linewidth=0.8)
    span = max(plotted_y) - min(plotted_y)
    pad = span * 0.18 if span > 0 else max(abs(plotted_y[0]) * 0.12, 0.5)
    ax.set_ylim(min(plotted_y) - pad, max(plotted_y) + pad)
    ax.set_xticks(all_xs)
    ax.set_xlabel("Concurrency")
    ax.set_ylabel(ylabel)
    ax.set_title(title, fontsize=11)
    ax.grid(True, alpha=0.3)
    ax.legend(loc="best", fontsize=9)

    dpi = ax.figure.dpi or 100
    ax_height_px = ax.get_position().height * ax.figure.get_figheight() * dpi
    y_lo, y_hi = ax.get_ylim()
    units_per_px = (y_hi - y_lo) / ax_height_px if ax_height_px > 0 else 0.0
    min_gap_px = 17.0
    for x, items in points_by_x.items():
        items.sort(key=lambda item: item[0])
        positions_px = [11.0] * len(items)
        if units_per_px > 0:
            for _ in range(12):
                moved = False
                for i in range(len(positions_px) - 1):
                    y_i = ax.transData.transform((x, items[i][0]))[1] + positions_px[i]
                    y_j = ax.transData.transform((x, items[i + 1][0]))[1] + positions_px[i + 1]
                    if y_j - y_i < min_gap_px:
                        push = (min_gap_px - (y_j - y_i)) / 2.0
                        positions_px[i] -= push
                        positions_px[i + 1] += push
                        moved = True
                if not moved:
                    break
        for (orig_y, color), offset_px in zip(items, positions_px):
            ax.annotate(
                fmt.format(y=orig_y),
                (x, orig_y),
                textcoords="offset points",
                xytext=(0, offset_px * 72.0 / dpi),
                ha="center",
                va="center",
                fontsize=8,
                color=color,
                bbox={"boxstyle": "square,pad=0.12", "fc": "white", "ec": "none", "alpha": 0.85},
            )


def main():
    comparison_path, out_dir = map(Path, sys.argv[1:3])
    comparison = json.loads(comparison_path.read_text(encoding="utf-8"))
    batches = comparison["batches"]
    modes = comparison["modes"]
    focus = "daxfs" if "daxfs" in modes else modes[-1]
    peers = [m for m in modes if m != focus]
    out_dir.mkdir(parents=True, exist_ok=True)
    generated = []

    def mode_lines(group, field, scale, agg="mean"):
        result = []
        for i, mode in enumerate(modes):
            result.append(
                (
                    f"{mode} (focus)" if mode == focus else mode,
                    mode_color(mode, i),
                    2.5 if mode == focus else 1.8,
                    "-" if mode == focus else "--",
                    series_by_concurrency(batches, mode, group, field, scale, agg),
                )
            )
        return result

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(13, 4.8))
    plot_lines(
        ax1,
        mode_lines("memory", "qemu_pss_full_mean_kib", 1024),
        "QEMU Total PSS Mean, Full-Concurrency Window (lower is better)",
        "MiB",
        fmt="{y:.0f}",
    )
    plot_lines(
        ax2,
        [
            (f"{focus} vs {peer}", mode_color(peer, j + 1), 1.8, "-", saving_pct_from_mean_series(batches, focus, peer, "memory", "qemu_pss_full_mean_kib"))
            for j, peer in enumerate(peers)
        ],
        f"Memory Saved by {focus} vs Peer (from mean PSS, positive = {focus} saves)",
        "%",
        fmt="{y:.1f}",
        zero_line=True,
    )
    fig.suptitle(f"1. Memory Benefit ({focus} vs {', '.join(peers)})", fontsize=13)
    fig.tight_layout(rect=(0, 0, 1, 0.95))
    fig.savefig(out_dir / "memory-savings.svg", format="svg")
    plt.close(fig)
    generated.append("memory-savings.svg")

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(13, 4.8))
    plot_lines(
        ax1,
        mode_lines("", "trajectory_elapsed_sec_median", 1, agg="median"),
        "Median Trajectory Time, Median of Batch Medians (lower is better)",
        "s",
        fmt="{y:.2f}",
    )
    plot_lines(
        ax2,
        [
            (
                f"{mode} (focus)" if mode == focus else mode,
                mode_color(mode, i),
                2.5 if mode == focus else 1.8,
                "-" if mode == focus else "--",
                pooled_throughput_series(batches, mode),
            )
            for i, mode in enumerate(modes)
        ],
        "Pooled Throughput (total completed / total batch wall, higher is better)",
        "tasks/s",
        fmt="{y:.4f}",
    )
    fig.suptitle(f"2. Execution Efficiency ({focus} vs {', '.join(peers)})", fontsize=13)
    fig.tight_layout(rect=(0, 0, 1, 0.95))
    fig.savefig(out_dir / "execution-efficiency.svg", format="svg")
    plt.close(fig)
    generated.append("execution-efficiency.svg")

    fig, axes = plt.subplots(1, 3, figsize=(16, 4.8))
    cpu_panels = (
        ("Host CPU Busy (Full-Concurrency Window)", "host_cpu_busy_pct_full_mean"),
        ("QEMU CPU (Full-Concurrency Window)", "qemu_cpu_pct_full_mean"),
        ("ublk Daemon CPU (Full-Concurrency Window)", "ublk_cpu_pct_full_mean"),
    )
    for ax, (title, field) in zip(axes, cpu_panels):
        plot_lines(
            ax,
            mode_lines("cpu", field, 1),
            f"{title} (lower is better)",
            "% of host CPU",
            fmt="{y:.1f}",
        )
    fig.suptitle(f"3. CPU Usage ({focus} vs {', '.join(peers)})", fontsize=13)
    fig.tight_layout(rect=(0, 0, 1, 0.95))
    fig.savefig(out_dir / "cpu-usage.svg", format="svg")
    plt.close(fig)
    generated.append("cpu-usage.svg")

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
        concurrency = batch.get("concurrency")
        full_rows = (
            [
                row
                for row in rows
                if int(row.get("qemu_count") or 0) == int(concurrency)
            ]
            if isinstance(concurrency, int) and concurrency > 0
            else []
        )
        full_stat_rows = full_rows or rows
        full_cpu = summarize_host_cpu(full_stat_rows)
        full_used = [
            int(row["host_mem_total_kib"]) - int(row["host_mem_available_kib"])
            for row in full_stat_rows
        ]
        full_pss = [int(row.get("qemu_pss_kib") or 0) for row in full_stat_rows]
        return {
            "samples": len(rows),
            "full_concurrency_samples": len(full_rows),
            "host_cpu_busy_pct_full_mean": full_cpu.get("host_cpu_busy_pct_mean"),
            "qemu_cpu_pct_full_mean": full_cpu.get("qemu_cpu_pct_mean"),
            "ublk_cpu_pct_full_mean": full_cpu.get("ublk_cpu_pct_mean"),
            "host_mem_used_full_mean_kib": (
                sum(full_used) / len(full_used) if full_used else None
            ),
            "qemu_pss_full_mean_kib": (
                sum(full_pss) / len(full_pss) if full_pss else None
            ),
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
                **self.developer_trajectory_timing(trial_dir),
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
            **self.pooled_trajectory_timing(batches),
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
                    **self.trajectory_timing_summary(batch_documents),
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
            **self.trajectory_timing_summary(documents),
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

    @staticmethod
    def trajectory_timing_summary(documents: list[dict]) -> dict:
        def mean_of(name: str) -> float | None:
            values = [
                float(document[name])
                for document in documents
                if isinstance(document.get(name), (int, float))
            ]
            return sum(values) / len(values) if values else None

        elapsed_values = [
            float(document["elapsed_sec"])
            for document in documents
            if isinstance(document.get("elapsed_sec"), (int, float))
        ]
        return {
            "trajectory_count": len(elapsed_values),
            "trajectory_elapsed_sec_mean": mean_of("elapsed_sec"),
            "trajectory_elapsed_sec_median": (
                median(elapsed_values) if elapsed_values else None
            ),
            "first_command_to_last_command_sec_mean": mean_of(
                "first_command_to_last_command_sec"
            ),
        }

    @staticmethod
    def developer_trajectory_timing(trial_dir: Path) -> dict:
        path = trial_dir / "trajectory-latency.csv"
        total_sec = 0.0
        total_runs = 0
        if path.is_file():
            with path.open(encoding="utf-8-sig", newline="") as stream:
                for row in csv.DictReader(stream):
                    try:
                        runs = int(float(row.get("run_count") or 0))
                        avg_sec = float(row.get("avg_sec"))
                    except (TypeError, ValueError):
                        continue
                    if runs > 0:
                        total_sec += avg_sec * runs
                        total_runs += runs
        return {
            "trajectory_count": total_runs,
            "trajectory_elapsed_sec_mean": (
                total_sec / total_runs if total_runs else None
            ),
            "trajectory_elapsed_sec_median": None,
            "first_command_to_last_command_sec_mean": None,
        }

    @staticmethod
    def pooled_trajectory_timing(batches: list[dict]) -> dict:
        total_runs = sum(int(b.get("trajectory_count") or 0) for b in batches)
        weighted = sum(
            float(b["trajectory_elapsed_sec_mean"]) * int(b["trajectory_count"])
            for b in batches
            if b.get("trajectory_elapsed_sec_mean") is not None
            and b.get("trajectory_count")
        )
        return {
            "trajectory_count": total_runs,
            "trajectory_elapsed_sec_mean": (
                weighted / total_runs if total_runs else None
            ),
            "first_command_to_last_command_sec_mean": None,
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
            lines.extend(
                [
                    "",
                    "| ratio/repeat | 并发 | 批次耗时 (s) | 平均轨迹耗时 (s) | 平均首末命令耗时 (s) | 吞吐 (tasks/s) |",
                    "| --- | ---: | ---: | ---: | ---: | ---: |",
                ]
            )
            for batch in benchmark["batches"]:
                elapsed = batch.get("elapsed_sec")
                traj_mean = batch.get("trajectory_elapsed_sec_mean")
                cmd_mean = batch.get("first_command_to_last_command_sec_mean")
                throughput = batch.get("throughput_tasks_per_sec")
                lines.append(
                    f"| {batch['ratio']}/{batch['repeat']} | {batch['concurrency']} | "
                    f"{'n/a' if elapsed is None else f'{elapsed:.1f}'} | "
                    f"{'n/a' if traj_mean is None else f'{traj_mean:.2f}'} | "
                    f"{'n/a' if cmd_mean is None else f'{cmd_mean:.2f}'} | "
                    f"{'n/a' if throughput is None else f'{throughput:.3f}'} |"
                )
            lines.extend(
                [
                    "",
                    "平均轨迹耗时为批次内各任务 `elapsed_sec` 均值（含沙箱创建与清理；developer bench 为 `trajectory-latency.csv` 完成运行命令时间加权均值）；平均首末命令耗时为 `first_command_to_last_command_sec` 均值（纯命令回放窗口）。",
                    "",
                ]
            )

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
                (
                    "trajectory_elapsed_sec_mean",
                    "",
                    "trajectory_elapsed_sec_mean",
                ),
                (
                    "trajectory_elapsed_sec_median",
                    "",
                    "trajectory_elapsed_sec_median",
                ),
                (
                    "qemu_pss_full_mean_kib",
                    "memory",
                    "qemu_pss_full_mean_kib",
                ),
                (
                    "host_mem_used_full_mean_kib",
                    "memory",
                    "host_mem_used_full_mean_kib",
                ),
                (
                    "host_cpu_busy_pct_full_mean",
                    "memory",
                    "host_cpu_busy_pct_full_mean",
                ),
                (
                    "qemu_cpu_pct_full_mean",
                    "memory",
                    "qemu_cpu_pct_full_mean",
                ),
                (
                    "ublk_cpu_pct_full_mean",
                    "memory",
                    "ublk_cpu_pct_full_mean",
                ),
                (
                    "first_command_to_last_command_sec_mean",
                    "",
                    "first_command_to_last_command_sec_mean",
                ),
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
                    "total": batch.get("total"),
                    "succeeded": batch.get("succeeded"),
                    "failed": batch.get("failed"),
                    "elapsed_sec": batch.get("elapsed_sec"),
                    "throughput_tasks_per_sec": batch.get("throughput_tasks_per_sec"),
                    "trajectory_elapsed_sec_mean": batch.get(
                        "trajectory_elapsed_sec_mean"
                    ),
                    "trajectory_elapsed_sec_median": batch.get(
                        "trajectory_elapsed_sec_median"
                    ),
                    "first_command_to_last_command_sec_mean": batch.get(
                        "first_command_to_last_command_sec_mean"
                    ),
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

    def benefit_report(self) -> dict:
        comparison = self.comparison
        modes = comparison["modes"]
        focus = "daxfs" if "daxfs" in modes else modes[-1]
        peers = [m for m in modes if m != focus]
        run_dirs = comparison.get("run_dirs") or {}

        accel = "unknown"
        first_summary = Path(run_dirs[modes[0]]) / "summary.json" if modes[0] in run_dirs else None
        if first_summary is not None and first_summary.is_file():
            accel = json.loads(first_summary.read_text(encoding="utf-8")).get("host", {}).get("accel", "unknown")
        run_cfg = {}
        run_cfg_path = Path(run_dirs[modes[0]]) / "run-config.json" if modes[0] in run_dirs else None
        if run_cfg_path is not None and run_cfg_path.is_file():
            run_cfg = json.loads(run_cfg_path.read_text(encoding="utf-8"))

        groups: dict[int, list[dict]] = {}
        for batch in comparison.get("batches") or []:
            groups.setdefault(int(batch["concurrency"]), []).append(batch)
        concs = sorted(groups)

        def agg_val(conc: int, mode: str, section: str, field: str, scale: float = 1,
                    agg: str = "mean") -> float | None:
            if agg == "pooled_throughput":
                tasks_sum = 0.0
                wall_sum = 0.0
                for batch in groups[conc]:
                    entry = batch.get(mode) or {}
                    tasks = entry.get("succeeded")
                    if tasks is None:
                        tasks = entry.get("total") if entry.get("total") is not None else batch.get("total")
                    wall = entry.get("elapsed_sec")
                    if isinstance(tasks, (int, float)) and isinstance(wall, (int, float)) and wall > 0:
                        tasks_sum += tasks
                        wall_sum += wall
                return tasks_sum / wall_sum if wall_sum > 0 else None
            values = []
            for batch in groups[conc]:
                entry = batch.get(mode) or {}
                source = (entry.get(section) or {}) if section else entry
                value = source.get(field)
                if isinstance(value, (int, float)):
                    values.append(value / scale)
            if not values:
                return None
            return median(values) if agg == "median" else sum(values) / len(values)

        def make_table(caption: str, unit: str, decimals: int, section: str, field: str,
                       scale: float, kind: str, agg: str = "mean") -> dict:
            headers = ["并发", *[str(mode) for mode in modes]]
            for peer in peers:
                if kind == "throughput":
                    headers.append(f"{focus} 相对 {peer} 提升")
                elif kind == "cpu":
                    headers.append(f"相对 {peer} 少占 (pp)")
                else:
                    headers.append(f"{focus} 相对 {peer} 节省")
            rows = []
            for conc in concs:
                vals = {m: agg_val(conc, m, section, field, scale, agg) for m in modes}
                cells = [str(conc), *[(f"{vals[m]:.{decimals}f}" if vals[m] is not None else "n/a") for m in modes]]
                for peer in peers:
                    pv, fv = vals[peer], vals[focus]
                    if pv is None or fv is None or (kind != "cpu" and pv == 0):
                        cells.append("n/a")
                    elif kind == "throughput":
                        raw_diff = fv - pv
                        pct = raw_diff / pv * 100
                        diff = 0.0 if abs(raw_diff) < 0.5 * 10 ** (-decimals) else raw_diff
                        cells.append(f"{diff:+.{decimals}f} ({0.0 if abs(pct) < 0.05 else pct:+.1f}%)")
                    elif kind == "cpu":
                        diff = pv - fv
                        cells.append(f"{0.0 if abs(diff) < 0.005 else diff:+.2f}")
                    else:
                        raw_diff = pv - fv
                        pct = raw_diff / pv * 100
                        diff = 0.0 if abs(raw_diff) < 0.5 * 10 ** (-decimals) else raw_diff
                        cells.append(f"{diff:+.{decimals}f} ({0.0 if abs(pct) < 0.05 else pct:+.1f}%)")
                rows.append(cells)
            return {"caption": f"{caption}（{unit}）", "headers": headers, "rows": rows}

        mode_list = ", ".join(modes)
        skip_delays = run_cfg.get("skip_delays", comparison.get("skip_delays"))
        balloon = run_cfg.get("balloon", False)
        fpr_order = run_cfg.get("fpr_order", 6)
        meta = [
            f"评估重点：**{focus}**；对比对象：{', '.join(peers)}（模式顺序：{mode_list}）",
            f"运行目录：{'; '.join(f'`{m}`={run_dirs[m]}' for m in modes if m in run_dirs)}",
            f"运行配置：加速方式 `{accel}`；跳过录制等待 `{skip_delays}`；virtio-balloon `{balloon}`" + (f"（FPR order = {fpr_order}）" if balloon else ""),
            f"表格与下方折线图各点数值一致，按并发聚合：内存/CPU 取满并发窗口均值的批次均值，平均轨迹耗时取批次均值，中位轨迹耗时取各批次中位数的中位数，吞吐取总完成任务数 / 总批次墙钟。",
            f"差值口径：内存、轨迹耗时、CPU 差值均为 **对比对象 − {focus}**，正数表示 {focus} 有收益（更省内存 / 完成更快 / CPU 更低）；吞吐提升列为 **({focus} − 对比对象) / 对比对象**，正数表示吞吐更高。",
        ]
        footer = [
            "本报告只展开 daxfs 收益的三类核心指标；各 PSS 分量、峰值内存、整批次 CPU、每 VM PSS、guest 内部内存与 steal/iowait、首末命令耗时、批次墙钟、fincore 等完整字段仍保存在 `comparison.json`、各模式 `summary.json` 及 `benchmark-host-metrics.csv` 中。",
        ]
        if accel == "tcg":
            footer.append("当前加速方式为 TCG：仅内存结构可参考，耗时与 CPU 数值不能作为性能结论。")

        sections = [
            {
                "title": "1. 内存节省",
                "notes": [
                    f"统计窗口为批次内全部 `qemu_count == 并发数` 的采样点（满并发窗口）：QEMU 总 PSS 取窗口内均值再对批次取均值，避开启动爬升与部分 VM 提前退出的占空比偏差；Host Used（MemTotal − MemAvailable）同样取满并发窗口均值，含宿主缓存与非 QEMU 开销，仅作参考。",
                    "节省单元格为「差值 MiB (节省百分比)」，括号内为相对对比对象的百分比；右图内存节省百分比由同一条均值序列计算，与表格一致。",
                ],
                "tables": [
                    make_table("QEMU 总 PSS 均值（满并发窗口）", "MiB", 1, "memory", "qemu_pss_full_mean_kib", 1024, "diff"),
                    make_table("Host Used 均值参考（MemTotal − MemAvailable，满并发窗口）", "MiB", 1, "memory", "host_mem_used_full_mean_kib", 1024, "diff"),
                ],
                "chart": ("memory-savings.svg", f"{focus} 内存节省随并发变化"),
            },
            {
                "title": "2. 执行效率",
                "notes": [
                    "平均轨迹完成时间 = 批次内各任务 `elapsed_sec` 均值（含沙箱创建与清理）再对批次取均值；中位轨迹完成时间 = 各批次任务 `elapsed_sec` 中位数的中位数，抗单任务长尾毛刺。developer bench 下轨迹耗时无逐任务中位数时显示 n/a。",
                    "聚合吞吐 = 同并发各批次总完成任务数 / 总批次墙钟（避免单批墙钟突刺把单批 tps 均值拉偏）；提升列正数表示 daxfs 吞吐更高。",
                ],
                "tables": [
                    make_table("平均轨迹完成时间，越小越好", "s", 2, "", "trajectory_elapsed_sec_mean", 1, "diff"),
                    make_table("中位轨迹完成时间（批次中位数的中位数），越小越好", "s", 2, "", "trajectory_elapsed_sec_median", 1, "diff", agg="median"),
                    make_table("聚合吞吐（总完成任务数 / 总批次墙钟），越大越好", "tasks/s", 4, "", "", 1, "throughput", agg="pooled_throughput"),
                ],
                "chart": ("execution-efficiency.svg", f"{focus} 执行效率随并发变化"),
            },
            {
                "title": "3. CPU 占用",
                "notes": [
                    "统计窗口为批次内采样时 `qemu_count == 并发数` 的样本区间，按 jiffies 增量加权平均（分母为整机 CPU 容量 0–100%），排除部分 VM 已退出后的长尾空等窗口对 CPU 均值的稀释。",
                    f"「相对 X 少占」为 `X CPU% − {focus} CPU%` 的百分点差（pp），正数表示 {focus} CPU 占用更低。",
                ],
                "tables": [
                    make_table("Host CPU busy（满并发窗口）", "%", 2, "cpu", "host_cpu_busy_pct_full_mean", 1, "cpu"),
                    make_table("QEMU CPU（满并发窗口，占整机）", "%", 2, "cpu", "qemu_cpu_pct_full_mean", 1, "cpu"),
                    make_table("ublk daemon CPU（满并发窗口，占整机）", "%", 2, "cpu", "ublk_cpu_pct_full_mean", 1, "cpu"),
                ],
                "chart": ("cpu-usage.svg", f"{focus} CPU 占用随并发变化"),
            },
        ]
        return {
            "title": f"{focus} 收益报告（{mode_list}）",
            "meta": meta,
            "sections": sections,
            "footer": footer,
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

        report = self.benefit_report()
        charts = self.write_comparison_charts()
        lines = [f"# {report['title']}", ""]
        lines.extend(f"- {item}" for item in report["meta"])
        for section in report["sections"]:
            lines.extend(["", f"## {section['title']}", ""])
            lines.extend(f"- {note}" for note in section["notes"])
            for table in section["tables"]:
                lines.extend(["", f"**{table['caption']}**", ""])
                lines.append("| " + " | ".join(table["headers"]) + " |")
                lines.append("| " + " | ".join(["---"] + ["---:"] * (len(table["headers"]) - 1)) + " |")
                for row in table["rows"]:
                    lines.append("| " + " | ".join(row) + " |")
            chart_name, chart_title = section["chart"]
            if chart_name in charts:
                lines.extend(["", f"![{chart_title}](charts/{chart_name})"])
            lines.append("")
        lines.extend(["---", "", *[f"- {item}" for item in report["footer"]], ""])
        self.comparison_md.write_text("\n".join(lines), encoding="utf-8")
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
        report = self.benefit_report()

        def esc(text: str) -> str:
            return (
                str(text)
                .replace("&", "&amp;")
                .replace("<", "&lt;")
                .replace(">", "&gt;")
            )

        def rich(text: str) -> str:
            return re.sub(r"`([^`]+)`", r"<code>\1</code>", esc(text))

        meta_items = "".join(f"<li>{rich(item)}</li>" for item in report["meta"])
        section_blocks = []
        for section in report["sections"]:
            notes = "".join(f"<li>{rich(note)}</li>" for note in section["notes"])
            tables_html = []
            for table in section["tables"]:
                headers = "".join(f"<th>{esc(h)}</th>" for h in table["headers"])
                body = "".join(
                    "<tr>" + "".join(f"<td>{esc(c)}</td>" for c in row) + "</tr>"
                    for row in table["rows"]
                )
                tables_html.append(
                    f"<h3>{esc(table['caption'])}</h3>"
                    f"<table><thead><tr>{headers}</tr></thead><tbody>{body}</tbody></table>"
                )
            chart_name, chart_title = section["chart"]
            svg_html = ""
            if chart_name in charts and (self.comparison_charts_dir / chart_name).is_file():
                svg = (self.comparison_charts_dir / chart_name).read_text(encoding="utf-8")
                svg = svg[svg.find("<svg") :]
                svg_html = f'<div class="chart">{svg}</div>'
            section_blocks.append(
                f"<section><h2>{esc(section['title'])}</h2>"
                f'<ul class="note">{notes}</ul>'
                + "".join(tables_html)
                + svg_html
                + "</section>"
            )
        footer = "".join(f"<li>{esc(item)}</li>" for item in report["footer"])
        html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(report['title'])}</title>
<style>
body {{ font-family: -apple-system, "Noto Sans CJK SC", "Segoe UI", sans-serif; margin: 0; background: #f6f8fa; color: #1f2328; }}
main {{ max-width: 1280px; margin: 0 auto; padding: 24px; }}
h1 {{ margin-bottom: 8px; font-size: 24px; }} h2 {{ margin-top: 0; font-size: 19px; }} h3 {{ font-size: 14px; color: #333; margin-bottom: 8px; }}
.meta {{ background: #fff; border: 1px solid #d0d7de; border-radius: 8px; padding: 12px 20px; font-size: 13px; line-height: 1.6; }}
.note {{ color: #57606a; font-size: 13px; line-height: 1.6; }}
section {{ background: #fff; border: 1px solid #d0d7de; border-radius: 8px; padding: 20px; margin-top: 20px; }}
table {{ width: 100%; border-collapse: collapse; margin-bottom: 18px; font-size: 13px; }}
th, td {{ border: 1px solid #d0d7de; padding: 6px 10px; text-align: right; font-variant-numeric: tabular-nums; }}
th {{ background: #f0f3f6; }}
th:first-child, td:first-child {{ text-align: center; font-weight: 600; }}
td:last-child, th:last-child {{ background: #f6fbf7; }}
.chart {{ margin-top: 8px; }}
.chart svg {{ width: 100%; height: auto; }}
code {{ background: #f0f3f6; padding: 1px 4px; border-radius: 3px; font-size: 12px; }}
</style>
</head>
<body><main>
<h1>{esc(report['title'])}</h1>
<ul class="meta">{meta_items}</ul>
{''.join(section_blocks)}
<section><h2>附注</h2><ul class="note">{footer}</ul></section>
</main></body></html>
"""
        self.comparison_html.write_text(html, encoding="utf-8")
