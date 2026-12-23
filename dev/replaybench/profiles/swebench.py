"""SWE-bench dataset profile: per-trajectory OCI image -> per-mode templates.

daxfs defaults to --backing-pmem (shared read-only pmem1 backing.img plus
per-sandbox COW pmem0 region, with the manifest's overlay_pool sizing the
writable overlay inside region).  ublk is the ext4 rootfs COW baseline;
pmem (--upper-pmem + erofs) is also accepted.
"""
import json
from pathlib import Path

from ..common import ROOT, StageError, trajectory_pools
from .base import DatasetProfile, TemplateSpec
from lab.arch import arch as guest_arch

ARCH_KEYS = {"aarch64": "arm64", "x86_64": "x86"}


class SweBenchProfile(DatasetProfile):
    key = "swe-bench"
    title = "SWE-bench"
    env_prefix = "SWB"
    modes = ("ublk", "daxfs", "pmem")
    default_mode = "daxfs"
    default_ab_modes = "ublk,daxfs"
    default_customize = None
    default_memory = "4G"
    default_smp = 2
    default_disk = "20G"
    default_command_timeout = 900
    default_bench_kind = "developer"
    # template build CLI spawns an ublk-daemon whose lifetime is tied to that CLI
    # process; concurrent builds race on reusing/shutting down the same daemon.
    default_build_jobs = 1
    default_venv = ROOT / "build/replaybench/venv"
    requires_envd_samples = False
    supports_image_arg = False

    def __init__(self, root: Path):
        self.default_traces = root / "traces/swe-bench"
        self.default_output_root = root / "build/swe-bench/runs"

    def default_skip_delays(self, ctx) -> bool:
        return ctx.requested_stage in {"mock", "replay", "all"}

    def preflight_extra(self, ctx) -> None:
        if ctx.requested_stage != "report" and guest_arch().name != "x86_64":
            raise StageError(
                f"SWE-bench pool in {ctx.traces_dir} is x86-only; guest arch is {guest_arch().name}"
            )
        if not (ctx.traces_dir / "manifest.json").is_file():
            raise StageError(f"missing manifest.json in {ctx.traces_dir}")
        self.manifest(ctx)

    def manifest(self, ctx) -> dict[str, dict]:
        path = ctx.traces_dir / "manifest.json"
        if not path.is_file():
            raise StageError(f"missing manifest.json in {ctx.traces_dir}")
        data = json.loads(path.read_text(encoding="utf-8"))
        return data.get("trajectories", data) if isinstance(data, dict) else {}

    def pool_dir(self, ctx) -> Path:
        path = ctx.traces_dir / "dataset.yaml"
        if path.is_file():
            try:
                pools = trajectory_pools(ctx.traces_dir)
                key = ARCH_KEYS.get(guest_arch().name, guest_arch().name)
                if key in pools:
                    return ctx.traces_dir / pools[key]
            except StageError:
                pass
        default = ctx.traces_dir / "replays"
        return default if default.is_dir() else ctx.traces_dir

    def resolve_stems(self, ctx) -> list[str]:
        manifest = self.manifest(ctx)
        pool_dir = self.pool_dir(ctx)
        all_stems = sorted(manifest) if manifest else sorted(
            path.name.removesuffix(".replay.json")
            for path in pool_dir.glob("*.replay.json")
        )
        available = set(all_stems)
        for stem in all_stems:
            if not (pool_dir / f"{stem}.replay.json").is_file():
                raise StageError(f"missing trajectory file for {stem!r} in {pool_dir}")
        if ctx.only_stems:
            missing = [stem for stem in ctx.only_stems if stem not in available]
            if missing:
                raise StageError(
                    f"trajectory stem(s) not in manifest/pool: {', '.join(missing)}"
                )
            stems = list(dict.fromkeys(ctx.only_stems))
        else:
            stems = all_stems
        return stems[: ctx.limit] if ctx.limit else stems

    def template_specs_for_stems(
        self, ctx, mode: str, stems: list[str]
    ) -> list[TemplateSpec]:
        manifest = self.manifest(ctx)
        specs = []
        for stem in stems:
            if stem not in manifest:
                raise StageError(f"no manifest entry for trajectory stem {stem!r}")
            entry = manifest[stem]
            base_name = entry["name"]
            name = base_name if mode == "daxfs" else f"{base_name}-{mode}"
            if ctx.balloon:
                name = f"{name}-balloon"
            memory = ctx.memory_override or entry.get("memory") or self.default_memory
            disk = ctx.disk_override or entry.get("disk") or ctx.disk
            specs.append(
                TemplateSpec(
                    name=name,
                    image=entry["image"],
                    mode=mode,
                    memory=memory,
                    smp=ctx.smp,
                    disk=disk,
                    lower="ext4" if mode == "ublk" else "erofs",
                    upper_pmem=mode == "pmem",
                    backing_pmem=mode == "daxfs",
                    balloon=ctx.balloon,
                    fpr_order=ctx.fpr_order,
                    overlay_pool=entry.get("overlay_pool", "4G") if mode == "daxfs" else None,
                    customize=ctx.customize,
                    stem=stem,
                )
            )
        return specs

    def smoke_stem_for(self, ctx) -> str:
        return ctx.selected_stems[0]

    def select_smoke_trajectory(self, ctx) -> tuple[Path, int, float]:
        stem = self.smoke_stem_for(ctx)
        path = self.trajectory_path(ctx, stem)
        data = json.loads(path.read_text(encoding="utf-8"))
        actions = data.get("trajectory") or []
        delay = sum(float(item.get("delay_time") or 0) for item in actions)
        return path, len(actions), delay

    def image_map(self, ctx, mode: str) -> dict[str, str]:
        return {
            f"{spec.stem}.replay.json": spec.name
            for spec in self.bench_specs(ctx, mode)
        }

    def bench_trajectory_dir(self, ctx) -> Path:
        all_stems = set(self.manifest(ctx)) or {
            path.name.removesuffix(".replay.json")
            for path in self.pool_dir(ctx).glob("*.replay.json")
        }
        if (
            not ctx.only_stems
            and not ctx.limit
            and set(ctx.selected_stems) == all_stems
        ):
            return ctx.traces_dir
        staging = ctx.run_dir / "bench-trajectories"
        pool = staging / "replays"
        pool.mkdir(parents=True, exist_ok=True)
        for old in pool.iterdir():
            if old.is_symlink() or old.is_file():
                old.unlink()
        source_pool = self.pool_dir(ctx)
        for stem in ctx.selected_stems:
            (pool / f"{stem}.replay.json").symlink_to(
                (source_pool / f"{stem}.replay.json").resolve()
            )
        (staging / "dataset.yaml").write_text('glob: "*.replay.json"\n', encoding="utf-8")
        return staging
