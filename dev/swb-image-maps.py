#!/usr/bin/env python3
"""Generate per-mode agent_replay image maps from traces/swe-bench/manifest.json.

The suite runner's --trajectory-dir traces/swe-bench resolves (via dataset.yaml)
to traces/swe-bench/replays/, while template bindings live in manifest.json.
This writes the two full-pool maps plus small single-trajectory verify maps so
developer bench / bench never reads image maps out of an external checkout:

    python3 dev/swb-image-maps.py
    python3 dev/swb-image-maps.py --check
"""

from __future__ import annotations

import argparse
import json
import pathlib
import sys

REPO = pathlib.Path(__file__).resolve().parent.parent
TRACES = REPO / "traces" / "swe-bench"
DEFAULT_OUT = REPO / "build" / "replay" / "image-maps"
DEFAULT_VERIFY = "vaskoz__dailycodingproblem-go-763"


def load_manifest() -> dict[str, dict]:
    manifest = json.loads((TRACES / "manifest.json").read_text(encoding="utf-8"))
    stems = {path.name.removesuffix(".replay.json") for path in (TRACES / "replays").glob("*.replay.json")}
    if set(manifest) != stems:
        missing = sorted(stems - set(manifest))
        extra = sorted(set(manifest) - stems)
        sys.exit(f"error: manifest/replays mismatch (unbound={missing}, missing_files={extra})")
    return manifest


def render_maps(manifest: dict[str, dict], verify_stems: list[str]) -> dict[str, str]:
    for stem in verify_stems:
        if stem not in manifest:
            sys.exit(f"error: no manifest entry for {stem!r}")
    maps: dict[str, dict[str, str]] = {}
    for mode, suffix in (("daxfs", ""), ("ublk", "-ublk")):
        maps[f"image-map-{mode}.json"] = {
            f"{stem}.replay.json": f"{entry['name']}{suffix}"
            for stem, entry in sorted(manifest.items())
        }
        maps[f"image-map-verify-{mode}.json"] = {
            f"{stem}.replay.json": f"{manifest[stem]['name']}{suffix}"
            for stem in verify_stems
        }
    return {name: json.dumps(mapping, indent=2) + "\n" for name, mapping in maps.items()}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--output-dir", type=pathlib.Path, default=DEFAULT_OUT)
    parser.add_argument("--verify-stem", action="append", metavar="STEM",
                        help=f"stem(s) for image-map-verify-*.json (default: {DEFAULT_VERIFY})")
    parser.add_argument("--check", action="store_true",
                        help="verify existing maps match manifest.json without writing")
    args = parser.parse_args()

    rendered = render_maps(load_manifest(), args.verify_stem or [DEFAULT_VERIFY])
    if args.check:
        stale = [
            name for name, content in rendered.items()
            if not (args.output_dir / name).is_file()
            or (args.output_dir / name).read_text(encoding="utf-8") != content
        ]
        if stale:
            sys.exit(f"error: stale or missing image maps in {args.output_dir}: {', '.join(stale)}")
        print(f"ok: {len(rendered)} image maps in {args.output_dir} match manifest.json")
        return

    args.output_dir.mkdir(parents=True, exist_ok=True)
    for name, content in rendered.items():
        (args.output_dir / name).write_text(content, encoding="utf-8")
        print(f"wrote {args.output_dir / name}")


if __name__ == "__main__":
    main()
