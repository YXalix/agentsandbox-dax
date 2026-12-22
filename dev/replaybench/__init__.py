"""Shared replay / multi-mode A/B bench engine for OSWorld and SWE-bench.

  common    constants, parsers, OSWorld prepare.sh validator
  sampler   host /proc/meminfo, /proc/stat, QEMU smaps VMA PSS/RSS, fincore
  agent_sampler  guest /proc tables over asdax vsock agent relay
  report    summaries, A/B comparison (schema 2.0), charts, HTML (ReportMixin)
  stages    check/build/mock/replay/bench/ab (StageMixin)
  profiles  dataset profiles (osworld, swe-bench) and TemplateSpec
  smoke     composed Smoke class and main()
"""

from .smoke import Smoke, main


def osworld_main(argv: list[str] | None = None) -> int:
    return main(argv, default_dataset="osworld")


__all__ = ["Smoke", "main", "osworld_main"]
