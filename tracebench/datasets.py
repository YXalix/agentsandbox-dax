"""Dataset profiles (SWE-bench vs OSWorld) decoupled from backend and runner logic."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
from pathlib import Path
import platform


SWEBENCH_DEFAULT_STEMS = [
    "moov-io__customers-275",
    "alangpierce__sucrase-800",
    "aquasecurity__tfsec-969",
    "formidablelabs__urql-410",
    "aftership__clickhouse-sql-parser-128",
]

OSWORLD_DEFAULT_STEMS = [
    "af630914-714e-4a24-a7bb-f9af687d3b91",
    "51b11269-2ca8-4b2a-9163-f21758420e78",
    "869de13e-bef9-4b91-ba51-f6708c40b096",
    "2ad9387a-65d8-4e33-ad5b-7580065a27ca",
    "37887e8c-da15-4192-923c-08fa390a176d",
]

SWEBENCH_TYPES = {
    "moov-io__customers-275": "Go HTTP microservice",
    "alangpierce__sucrase-800": "TypeScript compiler / Node build",
    "hipparchus-math__hipparchus-266": "Java / Maven math library",
    "aquasecurity__tfsec-969": "Go IaC security static analysis",
    "ceph__go-ceph-889": "CGO / Ceph C-library bindings",
    "formidablelabs__urql-410": "GraphQL React client (Jest tests)",
    "aftership__clickhouse-sql-parser-128": "SQL parser (Go parser tests)",
}


def parse_trajectory_dirs(dataset_yaml: Path) -> dict[str, str]:
    if not dataset_yaml.is_file():
        return {}
    out = {}
    in_block = False
    for line in dataset_yaml.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if not line.startswith((" ", "\t")):
            in_block = stripped == "trajectory_dirs:"
            continue
        if in_block and ":" in stripped:
            k, _, v = stripped.partition(":")
            v = v.strip().strip("'\"")
            if v:
                out[k.strip().strip("'\"")] = v
    return out


@dataclass(frozen=True)
class DatasetSpec:
    key: str
    title: str
    default_traces_rel: str
    default_memory: str
    fallback_vcpus: int
    fallback_disk: str
    default_command_timeout: float
    fallback_overlay_pool: str
    default_customize_rel: str | None
    shared_template_per_image: bool

    def default_traces_dir(self, repo: Path) -> Path:
        return repo / self.default_traces_rel

    def default_customize(self, repo: Path) -> str | None:
        return str(repo / self.default_customize_rel) if self.default_customize_rel else None

    def pool_dir(self, traces_dir: Path, machine: str | None = None) -> Path:
        machine = machine or platform.machine()
        pools = parse_trajectory_dirs(traces_dir / "dataset.yaml")
        if pools:
            keys = ("x86", "x86_64") if machine == "x86_64" else ("arm64", "aarch64", "arm")
            for k in keys:
                if k in pools and (traces_dir / pools[k]).is_dir():
                    return traces_dir / pools[k]
        if machine == "x86_64":
            for cand in ("replays", "replays-x86"):
                if (traces_dir / cand).is_dir():
                    return traces_dir / cand
        else:
            for cand in ("replays-arm", "replays"):
                if (traces_dir / cand).is_dir():
                    return traces_dir / cand
        return traces_dir / ("replays" if machine == "x86_64" else "replays-arm")

    def resolve_trace_path(self, traces_dir: Path, stem: str) -> Path:
        direct = Path(stem)
        if direct.is_file():
            return direct
        pool = self.pool_dir(traces_dir)
        cand = pool / f"{stem}.replay.json"
        if cand.is_file():
            return cand
        return traces_dir / "replays" / f"{stem}.replay.json"

    def default_stems(self, manifest: dict) -> list[str]:
        defaults = SWEBENCH_DEFAULT_STEMS if self.key == "swe-bench" else OSWORLD_DEFAULT_STEMS
        present = [s for s in defaults if s in manifest]
        if present:
            return present
        return sorted(manifest.keys())[:5]

    def image_for(self, stem: str, entry: dict, manifest_raw: dict, override: str | None = None) -> str | None:
        if override:
            return override
        if entry.get("image"):
            return entry["image"]
        images = manifest_raw.get("images") or {}
        machine = platform.machine()
        arch_key = "x86_64" if machine == "x86_64" else "aarch64"
        return images.get(arch_key) or next(iter(images.values()), None)

    def default_vcpus(self, manifest_raw: dict, entry: dict) -> int:
        manifest_smp = manifest_raw.get("smp") if self.key == "osworld" else None
        return int(entry.get("smp") or manifest_smp or self.fallback_vcpus)

    def default_disk(self, manifest_raw: dict, entry: dict) -> str:
        return str(entry.get("disk") or manifest_raw.get("disk") or self.fallback_disk)

    def overlay_pool_for(self, manifest_raw: dict, entry: dict, override: str | None = None) -> str | None:
        if override:
            return override
        return entry.get("overlay_pool") or manifest_raw.get("overlay_pool") or self.fallback_overlay_pool

    def template_key_for(self, stem: str, image: str) -> tuple[str, str]:
        """Return (key_stem_for_template_name, dedupe_key) for a trace's backend template."""
        if self.shared_template_per_image:
            digest = hashlib.sha1(image.encode()).hexdigest()[:10]
            return "osworld", f"image:{image}"
        return stem, f"stem:{stem}"

    def workload_type_for(self, stem: str) -> str:
        if self.key == "osworld":
            return "OSWorld GUI (pyautogui)"
        return SWEBENCH_TYPES.get(stem, "custom")


DATASETS = {
    "swe-bench": DatasetSpec(
        key="swe-bench",
        title="SWE-bench",
        default_traces_rel="traces/swe-bench",
        default_memory="4G",
        fallback_vcpus=1,
        fallback_disk="20G",
        default_command_timeout=300.0,
        fallback_overlay_pool="4G",
        default_customize_rel=None,
        shared_template_per_image=False,
    ),
    "osworld": DatasetSpec(
        key="osworld",
        title="OSWorld",
        default_traces_rel="traces/osworld",
        default_memory="4G",
        fallback_vcpus=2,
        fallback_disk="8G",
        default_command_timeout=600.0,
        fallback_overlay_pool="64M",
        default_customize_rel="dev/osworld-customize-rootfs.sh",
        shared_template_per_image=True,
    ),
}


def get_dataset(key: str | None) -> DatasetSpec:
    norm = (key or "swe-bench").strip().lower().replace("_", "-")
    if norm == "swebench":
        norm = "swe-bench"
    if norm not in DATASETS:
        raise ValueError(f"unknown dataset {key!r} (choose from {', '.join(DATASETS)})")
    return DATASETS[norm]
