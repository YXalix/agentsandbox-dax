#!/usr/bin/env python3
"""Build the swb-* template pairs (daxfs + ublk) for traces/swe-bench trajectories.

Reads traces/swe-bench/manifest.json (trajectory stem -> template name, OCI
image, memory, overlay pool) and runs ``asdax template build`` for every
missing template: ``<name>`` with ``--mode daxfs`` and ``<name>-ublk`` with
``--mode ublk``, using the same arguments recorded in the meta.json of the
existing templates (--memory 4G --smp 2 --disk 20G --accel kvm, --lower
erofs for daxfs / ext4 for ublk, plus --overlay-pool for daxfs). Existing templates are skipped unless
--force, so the script is resumable and idempotent.

Must run as root (template build needs ublk/mount); use ``sudo -E`` so the
registry credentials from the invoking user's docker config apply:

    sudo -E python3 dev/swb-templates.py              # all 55 pairs
    sudo -E python3 dev/swb-templates.py --mode ublk  # only the -ublk baselines
    sudo -E python3 dev/swb-templates.py --only vaskoz__dailycodingproblem-go-763
    python3 dev/swb-templates.py --dry-run            # no root needed to preview
"""

from __future__ import annotations

import argparse
import concurrent.futures as futures
import json
import os
import pathlib
import subprocess
import sys
import time

REPO = pathlib.Path(__file__).resolve().parent.parent
TRACES = REPO / "traces" / "swe-bench"
STATE_TEMPLATES = REPO / "build" / "state" / "templates"
SMP = "2"
DISK = "20G"


def log(message: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


def load_manifest() -> dict[str, dict]:
    return json.loads((TRACES / "manifest.json").read_text())


def template_meta(name: str) -> pathlib.Path:
    return STATE_TEMPLATES / name / "meta.json"


def build_command(args: argparse.Namespace, entry: dict, mode: str) -> list[str]:
    name = entry["name"] if mode == "daxfs" else f"{entry['name']}-ublk"
    cmd = [
        str(REPO / "target" / "release" / "asdax"), "template", "build",
        "--name", name,
        "--mode", mode,
        "--memory", entry["memory"],
        "--smp", SMP,
        "--disk", DISK,
        "--accel", "kvm",
        "--lower", "erofs" if mode == "daxfs" else "ext4",
        "--image", entry["image"],
        "--force",
    ]
    if mode == "daxfs":
        cmd += ["--overlay-pool", entry["overlay_pool"]]
    return cmd


def build_one(args: argparse.Namespace, stem: str, entry: dict, mode: str) -> str:
    name = entry["name"] if mode == "daxfs" else f"{entry['name']}-ublk"
    cmd = build_command(args, entry, mode)
    if args.dry_run:
        return f"dry-run {name}: {' '.join(cmd[1:])}"
    if template_meta(name).exists() and not args.force:
        return f"skip {name}: exists"
    log(f"build {name} ({mode}, {stem})")
    proc = subprocess.run(cmd, cwd=REPO)
    if proc.returncode != 0:
        return f"FAIL {name}: exit {proc.returncode}"
    if not template_meta(name).exists():
        return f"FAIL {name}: meta.json missing after build"
    log(f"done {name}")
    return f"ok {name}"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--only", action="append", metavar="STEM",
                        help="restrict to a trajectory stem (repeatable); "
                             "default: every manifest entry")
    parser.add_argument("--mode", choices=("daxfs", "ublk"), action="append",
                        help="restrict to one mode (repeatable); default: both")
    parser.add_argument("--force", action="store_true",
                        help="rebuild even when the template exists")
    parser.add_argument("--jobs", type=int, default=2,
                        help="parallel template builds (default 2; each build "
                             "pulls an image and boots a snapshot VM)")
    parser.add_argument("--dry-run", action="store_true",
                        help="print the build commands without running them")
    args = parser.parse_args()
    args.jobs = max(1, args.jobs)

    manifest = load_manifest()
    stems = args.only or sorted(manifest)
    for stem in stems:
        if stem not in manifest:
            sys.exit(f"error: no manifest entry for {stem!r}")

    asdax = REPO / "target" / "release" / "asdax"
    if not args.dry_run and not asdax.is_file():
        sys.exit(f"error: {asdax} missing; run make artifacts release first")
    if not args.dry_run and os.geteuid() != 0:
        sys.exit("error: template build needs root; re-run with sudo -E")

    modes = args.mode or ["daxfs", "ublk"]
    tasks = [(stem, manifest[stem], mode) for stem in stems for mode in modes]
    results: list[str] = []
    if args.jobs == 1 or args.dry_run:
        for stem, entry, mode in tasks:
            results.append(build_one(args, stem, entry, mode))
    else:
        with futures.ThreadPoolExecutor(max_workers=args.jobs) as pool:
            results = list(pool.map(
                lambda t: build_one(args, t[0], t[1], t[2]), tasks))

    for line in results:
        if line.startswith("dry-run") or not line.startswith(("ok", "skip")):
            log(line)
    failed = [r for r in results if r.startswith("FAIL")]
    built = sum(r.startswith("ok") for r in results)
    skipped = sum(r.startswith("skip") for r in results)
    print(f"== summary: built={built} skipped={skipped} failed={len(failed)} ==")
    if failed:
        for line in failed:
            print(f"   {line}")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
