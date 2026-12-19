"""OSWorld replay/AB tooling, split out of dev/osworld-smoke.py.

The shim dev/osworld-smoke.py keeps the documented invocation and the
usage manual; this package holds the code:
  common   constants and parsers
  sampler  the host/QEMU/pagecache sampling thread
  report   summaries, A/B comparison, charts, HTML (ReportMixin)
  stages   check/build/mock/replay/bench/ab (StageMixin)
  smoke    the composed Smoke class and main()
"""

from .smoke import Smoke, main

__all__ = ["Smoke", "main"]
