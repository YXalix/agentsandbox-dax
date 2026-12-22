#!/usr/bin/env python3
"""Batch-build SWE-bench template pairs (thin wrapper over SweBenchProfile).

Template naming and build arguments come from SweBenchProfile
(dev/replaybench/profiles/swebench.py): daxfs uses --lower erofs +
--backing-pmem + manifest overlay_pool, ublk uses --lower ext4.  For full
build + serve + bench + report runs prefer dev/replay-bench.py.

Must run as root unless --dry-run (use sudo -E for registry credentials):

    sudo -E python3 dev/swb-templates.py              # daxfs + ublk pairs
    sudo -E python3 dev/swb-templates.py --mode ublk
    sudo -E python3 dev/swb-templates.py --only vaskoz__dailycodingproblem-go-763
    python3 dev/swb-templates.py --dry-run
"""
from __future__ import annotations

import argparse
import concurrent.futures as futures
import pathlib
import subprocess
import sys

REPO = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "dev"))

from replaybench.profiles import get_profile  # noqa: E402
from replaybench.smoke import Smoke, build_parser  # noqa: E402

STATE_TEMPLATES = REPO / "build/state/templates"


def meta_path(name: str) -> pathlib.Path:
    return STATE_TEMPLATES / name / "meta.json"


def build_one(command: list[str]) -> tuple[bool, str]:
    name = command[command.index("--name") + 1]
    proc = subprocess.run(command, cwd=REPO)
    ok = proc.returncode == 0 and meta_path(name).is_file()
    return ok, (f"ok {name}" if ok else f"FAIL {name}: exit {proc.returncode}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--only", action="append", metavar="STEM",
                        help="restrict to a trajectory stem (repeatable); default: all")
    parser.add_argument("--mode", choices=("daxfs", "ublk", "pmem"), action="append",
                        help="restrict to one mode (repeatable); default: daxfs + ublk")
    parser.add_argument("--force", action="store_true",
                        help="rebuild even when the template exists")
    parser.add_argument("--jobs", type=int, default=1,
                        help="parallel template builds (default 1; concurrent template build "
                             "CLIs race on the singleton ublk-daemon, keep 1 unless daemon-safe)")
    parser.add_argument("--dry-run", action="store_true",
                        help="print the build commands without running them")
    args = parser.parse_args()

    cli = build_parser().parse_args(
        ["--dataset", "swe-bench", "--stage", "build", "--jobs", str(args.jobs)]
        + sum((["--only", stem] for stem in args.only or []), [])
        + [str(REPO)]
    )
    profile = get_profile("swe-bench", REPO)
    ctx = Smoke(cli, profile)
    modes = args.mode or ["daxfs", "ublk"]
    commands = [
        spec.build_argv(REPO / "target/release/asdax", "kvm")
        for mode in modes
        for spec in profile.template_specs_for_stems(ctx, mode, ctx.selected_stems)
    ]
    if not args.dry_run:
        asdax = REPO / "target/release/asdax"
        if not asdax.is_file():
            sys.exit(f"error: {asdax} missing; run make artifacts release first")
        import os

        if os.geteuid() != 0:
            sys.exit("error: template build needs root; re-run with sudo -E")

    results: list[tuple[bool, str]] = []
    pending = []
    for command in commands:
        name = command[command.index("--name") + 1]
        if args.dry_run:
            results.append((True, f"dry-run {name}: {' '.join(command[1:])}"))
        elif not args.force and meta_path(name).exists():
            results.append((True, f"skip {name}: exists"))
        else:
            pending.append(command)

    if args.jobs <= 1 or len(pending) <= 1:
        results.extend(build_one(command) for command in pending)
    elif pending:
        with futures.ThreadPoolExecutor(max_workers=args.jobs) as pool:
            results.extend(pool.map(build_one, pending))

    for _, line in results:
        if line.startswith("dry-run") or not line.startswith(("ok", "skip")):
            print(line, flush=True)
    failed = [line for ok, line in results if not ok]
    built = sum(line.startswith("ok") for _, line in results)
    skipped = sum(line.startswith("skip") for _, line in results)
    print(f"== summary: built={built} skipped={skipped} failed={len(failed)} ==", flush=True)
    for line in failed:
        print(f"   {line}", flush=True)
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
