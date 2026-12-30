#!/usr/bin/env python3
"""Concurrent trace replay benchmark (SWE-bench and OSWorld) with host-only CPU/memory monitoring.

Pure stdlib orchestrator (runs as normal user). asdax serve / template build and
root-owned /proc smaps reads use `sudo -n`. All outputs stay under ./swe-runs/
(gitignored). Generates HTML + SVG + 2x PNG reports.

Examples:
  python3 -m tracebench                                  # SWE-bench: daxfs vs ublk, 5 traces, x8
  python3 -m tracebench --dataset osworld --backends daxfs,pmem,ublk --baseline ublk
  python3 -m tracebench --dataset osworld --concurrency 4 --keep-delays --delay-scale 0.1
  python3 -m tracebench --backends 'asdax:daxfs?vmm=firecracker',daxfs,agentenv --baseline agentenv
  python3 -m tracebench --keep-delays --run-name with-delay
  python3 -m tracebench --report-only swe-runs/latest
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import time

from .backends import (
    BackendDriver, AsdaxServiceManager, parse_backend_spec,
)
from .datasets import get_dataset
from .proc import read_meminfo_bytes


def governor_paths():
    return sorted(Path("/sys/devices/system/cpu").glob("cpu[0-9]*/cpufreq/scaling_governor"))


def read_governors():
    out = {}
    for p in governor_paths():
        try:
            out[str(p)] = p.read_text().strip()
        except OSError:
            pass
    return out


def write_governors(mapping):
    if not mapping:
        return False
    code = (
        "import sys\n"
        "val = sys.argv[1]\n"
        "for p in sys.argv[2:]:\n"
        "    with open(p, 'w') as f:\n"
        "        f.write(val + '\\n')\n"
    )
    by_val = {}
    for p, val in mapping.items():
        by_val.setdefault(val, []).append(p)
    ok = True
    for val, paths in by_val.items():
        p = subprocess.run(["sudo", "-n", "python3", "-c", code, val, *paths], capture_output=True, text=True)
        if p.returncode != 0:
            print(f"[governor] failed to set {val}: {p.stderr.strip()}", file=sys.stderr, flush=True)
            ok = False
    return ok


def parse_concurrencies(raw_values, default: int = 8) -> list[int]:
    """Parse repeated and/or comma-separated --concurrency values, preserving order, deduped."""
    if not raw_values:
        return [default]
    out = []
    for item in raw_values:
        for part in str(item).split(","):
            part = part.strip()
            if not part:
                continue
            try:
                n = int(part)
            except ValueError:
                raise ValueError(f"invalid concurrency value {part!r}") from None
            if n < 1:
                raise ValueError(f"concurrency must be >= 1, got {n}")
            if n not in out:
                out.append(n)
    if not out:
        raise ValueError("at least one positive concurrency value required")
    return out


def cpu_model():
    try:
        for line in open("/proc/cpuinfo"):
            if line.startswith("model name"):
                return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return platform.processor() or platform.machine()


def main(argv=None):
    repo = Path(__file__).resolve().parents[1]
    import shutil

    sibling_pbox = repo.parent / "picobox" / "target/release/pbox"
    default_pbox = str(sibling_pbox) if sibling_pbox.is_file() else (shutil.which("pbox") or str(sibling_pbox))

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dataset", default="swe-bench", choices=["swe-bench", "swebench", "osworld"],
                    help="dataset profile: swe-bench (default) or osworld")
    ap.add_argument("traces", nargs="*", default=None, help="trace stems or .replay.json paths (default: dataset default 5)")
    ap.add_argument("--backends", default="daxfs,ublk",
                    help="comma-separated specs: daxfs,pmem,ublk,asdax:<mode>?k=v,agentenv,picobox")
    ap.add_argument("--backend", action="append", default=[], help="extra backend spec (repeatable)")
    ap.add_argument("--baseline", default=None, help="baseline backend label for speedup/savings (default: ublk if present else first)")
    ap.add_argument("--concurrency", action="append", default=None, metavar="N[,N...]",
                    help="concurrency N or comma-separated levels (e.g. 1,2,4,8); each level runs as a separate independent batch (default: 8)")
    ap.add_argument("--memory", default=None, help="identical guest RAM across backends (default: manifest memory or 4G)")
    ap.add_argument("--vcpus", type=int, default=None, help="vCPU count for asdax --smp and AgentENV cpuCount (default: SWE-bench 1, OSWorld manifest smp=2; picobox fixed 1)")
    ap.add_argument("--disk", default=None, help="override writable disk size (default: manifest disk or dataset fallback: SWE-bench 20G, OSWorld 8G)")
    ap.add_argument("--image", default=None, help="override OCI image for all selected traces (useful for OSWorld)")
    ap.add_argument("--traces-dir", default=None, help="trace directory (default: traces/swe-bench or traces/osworld)")
    ap.add_argument("--customize", default=None,
                    help="asdax --customize script path; default: dataset profile script for OSWorld; pass '' to disable")
    ap.add_argument("--overlay-pool", default=None, help="daxfs --overlay-pool size override (default: manifest or dataset default)")
    ap.add_argument("--interval", type=float, default=0.5)
    ap.add_argument("--command-timeout", type=float, default=None, help="per-command timeout seconds (default: SWE-bench 300, OSWorld 600)")
    ap.add_argument("--on-timeout", choices=["stop", "continue"], default="stop")
    ap.add_argument("--skip-delays", dest="skip_delays", action="store_true", default=True,
                    help="skip trace delay_time think-time sleeps (default)")
    ap.add_argument("--keep-delays", dest="skip_delays", action="store_false",
                    help="keep trace delay_time think-time sleeps")
    ap.add_argument("--delay-scale", type=float, default=1.0, help="multiplier for delay_time when --keep-delays (default: 1.0)")
    ap.add_argument("--sandbox-timeout", type=int, default=7200)
    ap.add_argument("--min-host-avail-mib", type=int, default=2048)
    ap.add_argument("--user", default="root")
    ap.add_argument("--cwd", default=None)

    # asdax
    ap.add_argument("--asdax-bin", default=str(repo / "target/release/asdax"))
    ap.add_argument("--asdax-repo", default=str(repo), help="agentsandbox-dax repo root (kernel/QEMU/FC artifact freshness)")
    ap.add_argument("--kernel", default=None, help="asdax guest kernel Image/bzImage (default: <asdax-repo>/build/kernel/Image); hashed into asdax template names")
    ap.add_argument("--asdax-state-dir", default=str(repo / "build/state"))
    ap.add_argument("--asdax-port", type=int, default=None, help="asdax serve listen port (default: auto free port)")
    ap.add_argument("--asdax-port-range", default="24600-25600", help="host port range for asdax envd forwards")
    ap.add_argument("--rebuild-templates", action="store_true", help="force rebuild asdax templates with --force")
    ap.add_argument("--skip-prewarm", action="store_true")

    # AgentENV
    ap.add_argument("--aenv-url", default=None)
    ap.add_argument("--aenv-api-key", default=None)
    ap.add_argument("--aenv-credentials", default=str(Path.home() / ".config/aenv/credentials"))
    ap.add_argument("--aenv-sandbox-timeout", type=int, default=None)
    ap.add_argument("--aenv-create-timeout", type=float, default=900.0)
    ap.add_argument("--aenv-disk-size-mb", type=int, default=None)
    ap.add_argument("--e2b-python", default=None)

    # picobox
    ap.add_argument("--pbox", default=default_pbox)
    ap.add_argument("--regctl", default=None)
    ap.add_argument("--no-console", action="store_true")
    ap.add_argument("--journal", action="store_true", help="write picobox journal.pbox per replica")
    ap.add_argument("--sudo-huge-pages", choices=["auto", "never"], default="auto")
    ap.add_argument("--no-load-missing-image", action="store_false", dest="load_missing_image", default=True)

    ap.add_argument("--all-traces", action="store_true", help="use all stems in the selected trajectory pool instead of default 5")
    ap.add_argument("--exclude-stems", default="", help="comma-separated stems to exclude")
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--no-set-governor", action="store_true")
    ap.add_argument("--out-dir", default=str(repo / "swe-runs"))
    ap.add_argument("--run-name", default=None, help="batch subdirectory name (default: batch-<timestamp>); multiple concurrencies append -c<N>")
    ap.add_argument("--no-report", action="store_true")
    ap.add_argument("--report-only", metavar="DIR", default=None)
    args = ap.parse_args(argv)

    if args.report_only:
        from .report import generate_report
        print(json.dumps(generate_report(Path(args.report_only), args.baseline), indent=2, ensure_ascii=False))
        return

    profile = get_dataset(args.dataset)
    args.dataset = profile.key
    if args.aenv_sandbox_timeout is not None:
        args.sandbox_timeout = args.aenv_sandbox_timeout
    if args.customize is not None:
        args.customize = args.customize.strip() or None
    else:
        args.customize = profile.default_customize(repo)
    args.kernel = str(Path(args.kernel or (Path(args.asdax_repo) / "build/kernel/Image")).resolve())
    if not Path(args.kernel).is_file():
        ap.error(f"--kernel not found: {args.kernel}")
    args.regctl = args.regctl or str(Path(args.asdax_state_dir).resolve().parent / "bin/regctl")
    if not Path(args.regctl).is_file():
        args.regctl = str(repo / "build/bin/regctl")

    spec_texts = [s.strip() for s in args.backends.split(",") if s.strip()] + [b.strip() for b in args.backend if b.strip()]
    try:
        specs = [parse_backend_spec(s) for s in spec_texts]
    except ValueError as exc:
        ap.error(str(exc))
    if not specs:
        ap.error("at least one backend required")
    labels = [s.label for s in specs]
    if len(set(labels)) != len(labels):
        ap.error(f"duplicate backend labels: {labels}; use ?label=... to disambiguate")
    baseline = args.baseline or ("ublk" if "ublk" in labels else ("agentenv" if "agentenv" in labels else labels[0]))
    if baseline not in labels:
        ap.error(f"--baseline {baseline!r} not in backend labels {labels}")

    try:
        concurrency_levels = parse_concurrencies(args.concurrency)
    except ValueError as exc:
        ap.error(str(exc))
    args.concurrency = concurrency_levels[0]
    if args.interval <= 0 or args.delay_scale <= 0:
        ap.error("require interval > 0, delay-scale > 0")
    if profile.key == "swe-bench" and platform.machine() != "x86_64":
        ap.error("bundled SWE-bench traces and images are x86_64-only (OSWorld has x86 and arm pools)")

    traces_dir = Path(args.traces_dir) if args.traces_dir else profile.default_traces_dir(repo)
    manifest_raw = json.loads((traces_dir / "manifest.json").read_text())
    manifest = manifest_raw.get("trajectories", manifest_raw)
    pool_dir = profile.pool_dir(traces_dir)
    pool_stems = sorted(p.name.removesuffix(".replay.json") for p in pool_dir.glob("*.replay.json"))
    if not pool_stems:
        ap.error(f"no *.replay.json files in trajectory pool {pool_dir}")

    args.memory = args.memory or manifest_raw.get("memory") or profile.default_memory
    if args.vcpus is None:
        args.vcpus = profile.default_vcpus(manifest_raw, {})
    if args.vcpus != 1 and any(s.kind == "picobox" for s in specs):
        print(f"WARNING: picobox has fixed 1 vCPU; --vcpus={args.vcpus} makes specs unequal.", file=sys.stderr)
    args.command_timeout = (
        args.command_timeout if args.command_timeout is not None else profile.default_command_timeout
    )
    args.disk = args.disk or profile.default_disk(manifest_raw, {})

    exclude = {s.strip() for s in args.exclude_stems.split(",") if s.strip()}
    trace_inputs = (pool_stems if args.all_traces else (args.traces or profile.default_stems(manifest)))
    resolved = []
    for t in trace_inputs:
        p = Path(t)
        stem = p.name.removesuffix(".replay.json") if p.is_file() else t.removesuffix(".replay.json")
        if stem in exclude:
            continue
        tpath = profile.resolve_trace_path(traces_dir, t)
        if not tpath.is_file():
            ap.error(f"trace file not found for {stem}: {tpath} (pool: {pool_dir})")
        data = json.loads(tpath.read_text())
        steps_raw = [s for s in data.get("trajectory", []) if s.get("action", "").strip()]
        entry = dict(manifest.get(stem) or {})
        image = profile.image_for(stem, entry, manifest_raw, args.image)
        if not image:
            ap.error(f"no image for {stem} in manifest.json (and no --image given)")
        overlay_pool = profile.overlay_pool_for(manifest_raw, entry, args.overlay_pool)
        entry["image"] = image
        entry["overlay_pool"] = overlay_pool
        entry["disk"] = args.disk
        key_stem, template_key = profile.template_key_for(stem, image)
        resolved.append({
            "stem": stem, "image": image, "entry": entry, "steps_raw": steps_raw,
            "trace_file": str(tpath.resolve()), "key_stem": key_stem, "template_key": template_key,
            "overlay_pool": overlay_pool,
        })
    if args.limit is not None:
        resolved = resolved[: args.limit]
    if not resolved:
        ap.error("no traces selected")

    out_root = Path(args.out_dir).resolve()
    out_root.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")

    from .report import generate_report
    from .runner import build_trace_comparison, run_concurrent_group

    asdax_labels = [s.label for s in specs if s.kind == "asdax"]
    multi_conc = len(concurrency_levels) > 1
    total_failures = 0
    batch_summaries = []

    for conc in concurrency_levels:
        args.concurrency = conc
        base_name = args.run_name or f"batch-{stamp}"
        if multi_conc:
            base_name = f"{base_name}-c{conc}"
        batch_root = out_root / base_name
        k = 1
        while batch_root.exists():
            batch_root = out_root / f"{base_name}-{k}"
            k += 1
        batch_root.mkdir(parents=True)

        print(f"\n=== concurrency={conc} run -> {batch_root} ===", flush=True)
        orig_govs = read_governors()
        gov_changed = False
        batch_meta = {
            "kind": "tracebench_batch",
            "dataset": profile.key,
            "dataset_title": profile.title,
            "customize": args.customize,
            "created_at": stamp,
            "backends": [s.public_dict() for s in specs],
            "baseline": baseline,
            "concurrency": conc,
            "concurrency_levels_requested": concurrency_levels,
            "memory_limit": args.memory,
            "vcpus": args.vcpus,
            "disk": args.disk,
            "skip_delays": args.skip_delays,
            "delay_scale": args.delay_scale,
            "interval_sec": args.interval,
            "command_timeout_sec": args.command_timeout,
            "on_timeout": args.on_timeout,
            "min_host_avail_threshold_mib": args.min_host_avail_mib,
            "traces": [
                {"stem": r["stem"], "workload_type": profile.workload_type_for(r["stem"]),
                 "steps": len(r["steps_raw"]), "image": r["image"]}
                for r in resolved
            ],
            "governor_before": orig_govs,
            "governor_set_to": None,
            "host_cpu_count": os.cpu_count(),
            "host_cpu_model": cpu_model(),
            "host_mem_total_bytes": read_meminfo_bytes().get("host_mem_total_bytes"),
            "asdax_state_dir": args.asdax_state_dir,
            "template_builds": [],
        }

        asdax_service = None
        failures = 0
        groups_index = []
        comparisons = []

        try:
            if asdax_labels:
                asdax_service = AsdaxServiceManager(args, batch_root)

            drivers = {
                s.label: BackendDriver(s, args, repo, batch_root, asdax_service) for s in specs
            }

            # Global preflight & template builds BEFORE starting serve (avoids ublk daemon restart races).
            for d in drivers.values():
                d.preflight_global(resolved, manifest)
            for r in resolved:
                for l in asdax_labels:
                    drivers[l].ensure_templates_for_trace(
                        r["stem"], r["entry"], key_stem=r["key_stem"], template_key=r["template_key"],
                    )
                    tname = drivers[l].template_names[r["stem"]]
                    batch_meta["template_builds"].append({"backend": l, "stem": r["stem"], "template": tname})
            args.rebuild_templates = False
            (batch_root / "batch_meta.json").write_text(json.dumps(batch_meta, indent=2, ensure_ascii=False), encoding="utf-8")

            if asdax_service is not None:
                asdax_service.start()

            if not args.no_set_governor and orig_govs:
                new_govs = {k: "performance" for k in orig_govs}
                if write_governors(new_govs):
                    gov_changed = True
                    batch_meta["governor_set_to"] = read_governors()
                    print(f"[governor] switched {sum(v == 'performance' for v in batch_meta['governor_set_to'].values())} policies to performance", flush=True)

            (batch_root / "batch_meta.json").write_text(json.dumps(batch_meta, indent=2, ensure_ascii=False), encoding="utf-8")

            for trace_idx, r in enumerate(resolved):
                stem, image, steps_raw, entry = r["stem"], r["image"], r["steps_raw"], r["entry"]
                # Rotate backend order per trace to cancel order/cache bias.
                order_specs = specs[trace_idx % len(specs):] + specs[: trace_idx % len(specs)]
                trace_groups = {}
                for backend in order_specs:
                    d = drivers[backend.label]
                    try:
                        prewarm_sec = d.prewarm_trace(stem, image, entry, batch_root, trace_idx)
                        print(f"[start group] c={conc} trace {trace_idx + 1}/{len(resolved)} backend={backend.label} x{conc} {stem}",
                              flush=True)
                        gsum = run_concurrent_group(d, stem, image, args.memory, steps_raw, args, batch_root, trace_idx)
                        gsum["prewarm_sec"] = prewarm_sec
                        gsum["backend_order_index"] = [b.label for b in order_specs].index(backend.label)
                        (Path(gsum["run_dir"]) / "group_summary.json").write_text(json.dumps(gsum, indent=2, ensure_ascii=False), encoding="utf-8")
                        trace_groups[backend.label] = gsum
                        groups_index.append({"backend": backend.label, "stem": stem, "group_dir": gsum["group_dir_rel"]})
                        (batch_root / "groups_index.json").write_text(json.dumps(groups_index, indent=2, ensure_ascii=False), encoding="utf-8")
                    except Exception as exc:
                        failures += 1
                        print(f"[ERROR] group {backend.label} {stem} failed: {exc!r}", file=sys.stderr, flush=True)
                        import traceback
                        traceback.print_exc()

                present_labels = [l for l in labels if l in trace_groups]
                if len(present_labels) >= 2:
                    cmp_row = build_trace_comparison(stem, present_labels, trace_groups, baseline, batch_meta.get("work_divergence"))
                    comparisons.append(cmp_row)
                    parts = []
                    for l in present_labels:
                        if l == baseline:
                            continue
                        vb = cmp_row["vs_baseline"].get(l) or {}
                        ws = vb.get("wall_speedup")
                        cs = vb.get("cpu_ratio")
                        ps = vb.get("peak_pss_save_pct")
                        parts.append(
                            f"{l}/{baseline}: wall={ws:.3f}x cpu={cs:.3f}x ΣPSS save={ps:+.1f}% rc={vb.get('rc_match_pct'):.1f}%"
                            if ws and cs and ps is not None else f"{l}: partial metrics"
                        )
                    print(f"[compare x{conc}] {stem} " + " | ".join(parts), flush=True)
        finally:
            if asdax_service is not None:
                asdax_service.stop()
            if gov_changed:
                write_governors(orig_govs)
                restored = read_governors()
                print(f"[governor] restored original governors (match={restored == orig_govs})", flush=True)
                batch_meta["governor_after_restore"] = restored

        batch_meta["failures"] = failures
        (batch_root / "batch_meta.json").write_text(json.dumps(batch_meta, indent=2, ensure_ascii=False), encoding="utf-8")
        if comparisons:
            (batch_root / "comparisons.json").write_text(json.dumps(comparisons, indent=2, ensure_ascii=False), encoding="utf-8")

        html_path = None
        if not args.no_report:
            rep = generate_report(batch_root)
            html_path = rep["html"]
            print(f"report: {rep['html']} (svg={rep['svg_count']}, png={rep['png_count']})", flush=True)

        latest = out_root / "latest"
        try:
            if latest.is_symlink() or latest.exists():
                latest.unlink()
            latest.symlink_to(batch_root.name)
        except OSError:
            pass
        print(f"batch dir: {batch_root} (latest -> {latest})", flush=True)
        total_failures += failures
        batch_summaries.append({
            "concurrency": conc,
            "batch_dir": str(batch_root),
            "report_html": html_path or str(batch_root / "report.html"),
            "failures": failures,
        })

    if multi_conc:
        print("\n=== separate runs by concurrency (compare them yourself) ===", flush=True)
        for item in batch_summaries:
            print(f"c={item['concurrency']}: {item['batch_dir']} (report: {item['report_html']}, failures={item['failures']})", flush=True)
    sys.exit(1 if total_failures else 0)


if __name__ == "__main__":
    main()
