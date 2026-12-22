#!/usr/bin/env python3
"""Generate per-mode agent_replay image maps (wrapper over SweBenchProfile).

Writes the same filenames as before from the shared template naming rules:
image-map-{daxfs,ublk}.json and image-map-verify-{daxfs,ublk}.json.
dev/replay-bench.py writes its own benchmark-image-map.json per run.

    python3 dev/swb-image-maps.py
    python3 dev/swb-image-maps.py --check
"""
from __future__ import annotations

import argparse
import json
import pathlib
import sys

REPO = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "dev"))

from replaybench.profiles import get_profile  # noqa: E402
from replaybench.smoke import Smoke, build_parser  # noqa: E402

TRACES = REPO / "traces/swe-bench"
DEFAULT_OUT = REPO / "build/replay/image-maps"
DEFAULT_VERIFY = "vaskoz__dailycodingproblem-go-763"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--output-dir", type=pathlib.Path, default=DEFAULT_OUT)
    parser.add_argument("--verify-stem", action="append", metavar="STEM",
                        help=f"stem(s) for image-map-verify-*.json (default: {DEFAULT_VERIFY})")
    parser.add_argument("--check", action="store_true",
                        help="verify existing maps match without writing")
    args = parser.parse_args()

    profile = get_profile("swe-bench", REPO)
    manifest = json.loads((TRACES / "manifest.json").read_text(encoding="utf-8"))
    pool = {p.name.removesuffix(".replay.json") for p in (TRACES / "replays").glob("*.replay.json")}
    if set(manifest) != pool:
        sys.exit("error: manifest/replays mismatch")
    verify = args.verify_stem or [DEFAULT_VERIFY]
    for stem in verify:
        if stem not in manifest:
            sys.exit(f"error: no manifest entry for {stem!r}")

    renders: dict[str, str] = {}
    for suffix, stems in (("", sorted(manifest)), ("-verify", verify)):
        cli = build_parser().parse_args(
            ["--dataset", "swe-bench", "--stage", "check"]
            + sum((["--only", stem] for stem in stems), [])
            + [str(REPO)]
        )
        ctx = Smoke(cli, profile)
        for mode in ("daxfs", "ublk"):
            mapping = {
                f"{s.stem}.replay.json": s.name
                for s in profile.template_specs_for_stems(ctx, mode, stems)
            }
            renders[f"image-map{suffix}-{mode}.json"] = json.dumps(mapping, indent=2) + "\n"

    if args.check:
        stale = [
            name for name, content in renders.items()
            if not (args.output_dir / name).is_file()
            or (args.output_dir / name).read_text(encoding="utf-8") != content
        ]
        if stale:
            sys.exit(f"error: stale or missing image maps in {args.output_dir}: {', '.join(stale)}")
        print(f"ok: {len(renders)} image maps in {args.output_dir} match manifest.json")
        return

    args.output_dir.mkdir(parents=True, exist_ok=True)
    for name, content in renders.items():
        (args.output_dir / name).write_text(content, encoding="utf-8")
        print(f"wrote {args.output_dir / name}")


if __name__ == "__main__":
    main()
