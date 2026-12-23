"""Dataset profile contract shared by the replay/bench engine.

A profile supplies only dataset-specific facts: where trajectories live,
which templates a mode needs (one per mode for OSWorld, one per trajectory
image for SWE-bench), image-map contents, single-trajectory acceptance and
default CLI knobs.  Everything about service lifetime, sampling, run
configuration and comparison reports lives in the engine.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from ..common import ROOT, StageError, parse_size_bytes


def argv_value(argv: list[str], flag: str) -> str | None:
    for index, item in enumerate(argv):
        if item == flag and index + 1 < len(argv):
            return argv[index + 1]
    return None


@dataclass(frozen=True)
class TemplateSpec:
    name: str
    image: str
    mode: str
    memory: str
    smp: int
    disk: str
    lower: str
    upper_pmem: bool = False
    backing_pmem: bool = False
    balloon: bool = False
    fpr_order: int = 6
    overlay_pool: str | None = None
    customize: Path | None = None
    stem: str | None = None

    def template_dir(self) -> Path:
        return ROOT / "build/state/templates" / self.name

    def lower_image(self) -> Path:
        filename = "backing.img" if self.mode == "daxfs" else f"rootfs.{self.lower}"
        return self.template_dir() / filename

    def required_files(self) -> list[str]:
        files = ["meta.json", "memory.raw", "snapshot.vmstate"]
        if self.mode == "daxfs":
            files.extend(["region.raw", "backing.img"])
        else:
            files.append(f"rootfs.{self.lower}")
        return files

    def expected_meta(self, accel: str) -> dict:
        return {
            "mode": self.mode,
            "memory_mib": parse_size_bytes(self.memory) >> 20,
            "smp": self.smp,
            "disk": parse_size_bytes(self.disk),
            "accel": accel,
            "upper_pmem": self.upper_pmem,
            "backing_pmem": self.backing_pmem,
            "balloon": self.balloon,
        }

    def meta_mismatches(self, meta: dict, accel: str) -> list[str]:
        mismatches = []
        for key, value in self.expected_meta(accel).items():
            actual = bool(meta.get(key)) if isinstance(value, bool) else meta.get(key)
            if actual != value:
                mismatches.append(key)
        if self.balloon and meta.get("fpr_order", 6) != self.fpr_order:
            mismatches.append("fpr_order")
        if self.mode == "daxfs" and self.overlay_pool is not None:
            argv = (meta.get("build") or {}).get("argv") or []
            pool = argv_value(argv, "--overlay-pool")
            if pool is None or parse_size_bytes(pool) != parse_size_bytes(self.overlay_pool):
                mismatches.append("overlay_pool")
        return mismatches

    def build_argv(self, asdax: Path, accel: str) -> list[str]:
        command = [
            str(asdax),
            "template",
            "build",
            "--image",
            self.image,
            "--name",
            self.name,
            "--mode",
            self.mode,
            "--lower",
            self.lower,
            "--memory",
            self.memory,
            "--smp",
            str(self.smp),
            "--disk",
            self.disk,
            "--accel",
            accel,
            "--force",
        ]
        if self.customize:
            command.extend(["--customize", str(self.customize)])
        if self.upper_pmem:
            command.append("--upper-pmem")
        if self.backing_pmem:
            command.append("--backing-pmem")
        if self.balloon:
            command.extend(["--balloon", "--fpr-order", str(self.fpr_order)])
        if self.mode == "daxfs" and self.overlay_pool is not None:
            command.extend(["--overlay-pool", self.overlay_pool])
        return command


class DatasetProfile:
    """Base profile: subclasses override the dataset-shaped methods."""

    key = "base"
    title = "Replay"
    env_prefix = "REPLAYBENCH"
    modes = ("pmem", "ublk", "daxfs")
    default_mode = "pmem"
    default_ab_modes = "ublk,pmem"
    default_traces = ROOT / "traces"
    default_output_root = ROOT / "build/replaybench/runs"
    default_customize: Path | None = None
    default_memory = "4G"
    default_smp = 2
    default_disk = "8G"
    default_command_timeout = 600
    default_bench_kind = "bench"
    default_build_jobs = 1
    default_venv = ROOT / "build/replaybench/venv"
    requires_envd_samples = False
    supports_image_arg = False

    def env(self, ctx, suffix: str, default=None):
        return ctx.env(suffix, default)

    def default_skip_delays(self, ctx) -> bool:
        return ctx.env("KEEP_DELAYS") != "1"

    def resolve_stems(self, ctx) -> list[str]:
        raise NotImplementedError

    def pool_dir(self, ctx) -> Path:
        raise NotImplementedError

    def trajectory_path(self, ctx, stem: str) -> Path:
        return self.pool_dir(ctx) / f"{stem}.replay.json"

    def template_specs_for_stems(self, ctx, mode: str, stems: list[str]) -> list[TemplateSpec]:
        raise NotImplementedError

    def template_specs(self, ctx, mode: str) -> list[TemplateSpec]:
        return self.template_specs_for_stems(ctx, mode, ctx.selected_stems)

    def ab_mode_specs(self, ctx, mode: str) -> list[TemplateSpec]:
        return self.template_specs(ctx, mode)

    def default_template_label(self, ctx, mode: str) -> str:
        specs = self.template_specs(ctx, mode)
        return specs[0].name if len(specs) == 1 else f"{mode}x{len(specs)}"

    def smoke_spec(self, ctx) -> TemplateSpec:
        if ctx.smoke_stem:
            specs = self.template_specs_for_stems(ctx, ctx.mode, [ctx.smoke_stem])
            if specs:
                return specs[0]
        return self.template_specs(ctx, ctx.mode)[0]

    def bench_specs(self, ctx, mode: str) -> list[TemplateSpec]:
        return self.template_specs(ctx, mode)

    def runtime_specs(self, ctx) -> list[TemplateSpec]:
        if ctx.requested_stage in {"mock", "replay"}:
            return [self.smoke_spec(ctx)]
        return self.bench_specs(ctx, ctx.mode)

    def check_template(self, ctx) -> str:
        return self.smoke_spec(ctx).name

    def select_smoke_trajectory(self, ctx) -> tuple[Path, int, float]:
        raise NotImplementedError

    def image_map(self, ctx, mode: str) -> dict[str, str]:
        raise NotImplementedError

    def bench_trajectory_dir(self, ctx) -> Path:
        return ctx.traces_dir

    def trajectory_error(self, ctx, document: dict) -> str | None:
        return None

    def preflight_extra(self, ctx) -> None:
        pass

    def observed_runner_arguments(self, ctx, kind: str) -> list[str]:
        arguments = [
            "--api-url",
            ctx.api_url,
            "--request-timeout-sec",
            str(ctx.request_timeout),
            "--command-timeout-sec",
            str(ctx.command_timeout),
            "--no-observability",
        ]
        if kind == "developer":
            arguments.append("--no-observability-per-vm")
        else:
            arguments.extend(
                [
                    "--sandbox-metrics",
                    "--metrics-interval-sec",
                    str(ctx.guest_sample_interval),
                ]
            )
        if ctx.skip_delays:
            arguments.append("--skip-delays")
        return arguments
