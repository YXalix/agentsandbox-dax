"""OSWorld dataset profile: one desktop image/template per mode."""
import json
from pathlib import Path

from ..common import (
    DEFAULT_TEMPLATES,
    StageError,
    manifest_images,
    prepare_failure,
    trajectory_pools,
)
from .base import DatasetProfile, TemplateSpec
from lab.arch import arch as guest_arch

TRAJECTORY_POOL_KEYS = {"aarch64": "arm64", "x86_64": "x86"}


class OsworldProfile(DatasetProfile):
    key = "osworld"
    title = "OSWorld"
    env_prefix = "OSWORLD"
    modes = ("pmem", "ublk", "daxfs")
    default_mode = "pmem"
    default_ab_modes = "ublk,pmem"
    default_customize = Path(__file__).resolve().parents[2] / "osworld-customize-rootfs.sh"
    default_memory = "4G"
    default_smp = 2
    default_disk = "8G"
    default_command_timeout = 600
    default_bench_kind = "bench"
    default_build_jobs = 1
    requires_envd_samples = True
    supports_image_arg = True

    def __init__(self, root: Path):
        self.default_traces = root / "traces/osworld"
        self.default_output_root = root / "build/osworld-smoke/runs"
        self.default_venv = root / "build/osworld-smoke/venv"

    def default_image(self, ctx) -> str:
        image = ctx.args.image or ctx.env("IMAGE") or manifest_images(ctx.traces_dir).get(
            guest_arch().name
        )
        if not image:
            raise ValueError(
                f"no OSWorld image given and manifest.json in {ctx.traces_dir} "
                f"has no default for {guest_arch().name}"
            )
        return image

    def pool_dir(self, ctx) -> Path:
        pools = trajectory_pools(ctx.traces_dir)
        key = TRAJECTORY_POOL_KEYS[guest_arch().name]
        pool = pools.get(key)
        if not pool:
            raise StageError(
                f"{ctx.traces_dir / 'dataset.yaml'} has no trajectory pool "
                f"for {key!r} (has: {', '.join(sorted(pools))})"
            )
        return ctx.traces_dir / pool

    def resolve_stems(self, ctx) -> list[str]:
        pool_dir = self.pool_dir(ctx)
        available = {
            path.name.removesuffix(".replay.json")
            for path in pool_dir.glob("*.replay.json")
        }
        if ctx.only_stems:
            missing = [stem for stem in ctx.only_stems if stem not in available]
            if missing:
                raise StageError(
                    f"trajectory stem(s) not found in {pool_dir}: {', '.join(missing)}"
                )
            stems = list(dict.fromkeys(ctx.only_stems))
        else:
            stems = sorted(available)
        return stems[: ctx.limit] if ctx.limit else stems

    def template_specs_for_stems(
        self, ctx, mode: str, stems: list[str]
    ) -> list[TemplateSpec]:
        default_name = (
            f"{DEFAULT_TEMPLATES[mode]}-balloon" if ctx.balloon else DEFAULT_TEMPLATES[mode]
        )
        name = ctx.template_arg or default_name
        return [
            TemplateSpec(
                name=name,
                image=ctx.image,
                mode=mode,
                memory=ctx.memory,
                smp=ctx.smp,
                disk=ctx.disk,
                lower="ext4" if mode == "ublk" else "erofs",
                upper_pmem=mode == "pmem",
                backing_pmem=mode == "daxfs",
                balloon=ctx.balloon,
                fpr_order=ctx.fpr_order,
                overlay_pool=None,
                customize=ctx.customize,
            )
        ]

    def default_template_label(self, ctx, mode: str) -> str:
        if ctx.template_arg:
            return ctx.template_arg
        return f"{DEFAULT_TEMPLATES[mode]}-balloon" if ctx.balloon else DEFAULT_TEMPLATES[mode]

    def ab_mode_specs(self, ctx, mode: str) -> list[TemplateSpec]:
        base = f"{ctx.template_arg}-{mode}" if ctx.template_arg else DEFAULT_TEMPLATES[mode]
        name = f"{base}-balloon" if ctx.balloon else base
        specs = self.template_specs_for_stems(ctx, mode, ctx.selected_stems)
        return [TemplateSpec(**{**specs[0].__dict__, "name": name})]

    def select_smoke_trajectory(self, ctx) -> tuple[Path, int, float]:
        pool_dir = self.pool_dir(ctx)
        if ctx.only_stems or ctx.limit:
            stem = ctx.selected_stems[0]
            path = self.trajectory_path(ctx, stem)
            data = json.loads(path.read_text(encoding="utf-8"))
            actions = data.get("trajectory") or []
            delay = sum(float(item.get("delay_time") or 0) for item in actions)
            return path, len(actions), delay
        candidates = []
        for path in pool_dir.glob("*.replay.json"):
            data = json.loads(path.read_text(encoding="utf-8"))
            actions = data.get("trajectory")
            if isinstance(actions, list) and actions:
                delay = sum(float(item.get("delay_time") or 0) for item in actions)
                candidates.append((len(actions), path.name, delay, path))
        if not candidates:
            raise StageError(
                f"no usable OSWorld {guest_arch().name} trajectories in {pool_dir}"
            )
        steps, _, delay, path = min(candidates)
        return path, steps, delay

    def image_map(self, ctx, mode: str) -> dict[str, str]:
        source_map = ctx.traces_dir / "image-map.json"
        image_map = json.loads(source_map.read_text(encoding="utf-8"))
        if not isinstance(image_map, dict) or not image_map:
            raise StageError(f"empty or invalid OSWorld image map: {source_map}")
        template = self.template_specs(ctx, mode)[0].name
        if ctx.only_stems or ctx.limit:
            names = {f"{stem}.replay.json" for stem in ctx.selected_stems}
            keys = [key for key in image_map if key in names]
            if not keys:
                keys = [f"{stem}.replay.json" for stem in ctx.selected_stems]
            return {key: template for key in keys}
        return {name: template for name in image_map}

    def trajectory_error(self, ctx, document: dict) -> str | None:
        return prepare_failure(document)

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
                ["--sandbox-metrics", "--metrics-interval-sec", str(ctx.guest_sample_interval)]
            )
        if ctx.skip_delays:
            arguments.append("--skip-delays")
        return arguments
