from pathlib import Path

from .base import DatasetProfile, TemplateSpec
from .osworld import OsworldProfile
from .swebench import SweBenchProfile

DATASETS = ("osworld", "swe-bench")


def get_profile(name: str, root: Path) -> DatasetProfile:
    if name == "osworld":
        return OsworldProfile(root)
    if name in ("swe-bench", "swebench"):
        return SweBenchProfile(root)
    raise ValueError(f"unknown dataset {name!r}; expected one of {DATASETS}")
