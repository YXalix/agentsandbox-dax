"""Facts and small parsers every osworld stage module shares.

One place for the constants (repo layout, mode names, the QEMU memory
fields the sampler collects) and the option/env parsing helpers the
CLI and the stages both need.  `prepare_failure` is the suite-facing
rule that decides whether an OSWorld prepare step actually worked.
"""
import argparse
import os
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ASDAX = ROOT / "target/release/asdax"
DEFAULT_OUTPUT_ROOT = ROOT / "build/osworld-smoke/runs"
MODES = ("pmem", "ublk", "daxfs")
DEFAULT_TEMPLATES = {
    "pmem": "osworld-smoke",
    "ublk": "osworld-smoke-ublk",
    "daxfs": "osworld-smoke-daxfs",
}

def now_iso() -> str:
    return datetime.now().astimezone().isoformat()


def env_int(name: str, default: int) -> int:
    value = int(os.environ.get(name, default))
    if value <= 0:
        raise ValueError(f"{name} must be positive")
    return value


def env_float(name: str, default: float) -> float:
    value = float(os.environ.get(name, default))
    if value <= 0:
        raise ValueError(f"{name} must be positive")
    return value


def parse_ratios(value: str) -> list[int]:
    ratios = [int(item.strip()) for item in value.split(",") if item.strip()]
    if not ratios or any(ratio <= 0 for ratio in ratios):
        raise ValueError("ratios must be comma-separated positive integers")
    return ratios


def parse_ab_modes(value: str) -> tuple[str, str]:
    modes = tuple(item.strip() for item in value.split(",") if item.strip())
    if len(modes) != 2 or any(mode not in MODES for mode in modes) or modes[0] == modes[1]:
        raise ValueError(
            f"ab-modes must be two distinct modes from {','.join(MODES)}, got {value!r}"
        )
    return modes[0], modes[1]


def positive_int(value: str) -> int:
    parsed = int(value)
    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be positive")
    return parsed


def parse_size_bytes(spec: str) -> int:
    """Match asdax's parse_size: plain bytes or K/M/G/T binary suffixes."""
    split = next((i for i, ch in enumerate(spec) if not ch.isdigit()), len(spec))
    number, unit = spec[:split], spec[split:].upper()
    factors = {"": 1, "B": 1, "K": 1 << 10, "M": 1 << 20, "G": 1 << 30, "T": 1 << 40}
    if not number or unit not in factors:
        raise ValueError(f"invalid size {spec!r} (expected bytes or K/M/G/T)")
    return int(number) * factors[unit]


def prepare_failure(document: dict) -> str | None:
    """Return why the OSWorld prepare step failed, or None when it succeeded.

    The suite marks a trajectory succeeded once every step ran, even when
    prepare.sh timed out waiting for osworld-desktop.service and every GUI
    step then failed on a missing X display.
    """
    steps = document.get("steps") or []
    prepare = next(
        (step for step in steps if "prepare.sh" in str(step.get("action", ""))),
        steps[0] if steps else None,
    )
    if prepare is None:
        return "no prepare step recorded"
    if prepare.get("return_code") != 0:
        return f"prepare exited with {prepare.get('return_code')}"
    if "OSWORLD_TASK_PREPARED" not in str(prepare.get("stdout", "")):
        return "prepare did not print OSWORLD_TASK_PREPARED"
    return None


class StageError(RuntimeError):
    pass

QEMU_MEMORY_FIELDS = (
    "qemu_rss_kib",
    "qemu_pss_kib",
    "qemu_ram_rss_kib",
    "qemu_ram_pss_kib",
    "qemu_ram_private_kib",
    "qemu_ram_shared_kib",
    "qemu_pmem_lower_rss_kib",
    "qemu_pmem_lower_pss_kib",
    "qemu_pmem_upper_rss_kib",
    "qemu_pmem_upper_pss_kib",
    "qemu_pmem_backing_rss_kib",
    "qemu_pmem_backing_pss_kib",
    "qemu_pmem_pss_kib",
    "qemu_other_pss_kib",
)
