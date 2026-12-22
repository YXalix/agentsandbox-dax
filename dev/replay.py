#!/usr/bin/env python3
"""Self-contained SWE-bench trajectory replay against asdax sandboxes.

Replays one recorded trajectory (``{"trajectory": [{"action": ...}, ...]}``)
through the E2B SDK 2.46 against a local asdax serve, once per sandbox
template mode (``ublk`` baseline and ``daxfs``), then compares the two
runs step by step (exit code + stdout + stderr) so any behavioural
difference is attributable to the sandbox root filesystem, not the workload.

The repo carries its own trajectories under ``traces/swe-bench/replays/``
together with ``manifest.json``, which binds every trajectory to its
template-name prefix, OCI image ref and overlay-pool size — the same
parameters recorded in the templates' own meta.json ``build`` records.
Passing ``--trajectory <stem>`` is therefore enough; the templates
themselves are built or reused as needed (see ``make rebuild-templates``).

Run as root (template build and serve need ublk/mount privileges):

    sudo -E uv run --with e2b==2.46.0 python3 dev/replay.py \
        --trajectory vaskoz__dailycodingproblem-go-763
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import os
import pathlib
import subprocess
import sys
import time
from typing import Any

from e2b import AsyncSandbox, CommandExitException, TimeoutException

PROBE_COMMAND = "echo asdax-swe-replay-ok"
CREATE_RETRIES = 3
# Stored stdout/stderr keep head+tail so a runaway build cannot bloat the JSON.
STORE_CAP_HEAD = 256 * 1024
STORE_CAP_TAIL = 256 * 1024

REPO = pathlib.Path(__file__).resolve().parent.parent
TRACES = REPO / "traces" / "swe-bench"


def log(message: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


def cap(text: str) -> str:
    if len(text) <= STORE_CAP_HEAD + STORE_CAP_TAIL:
        return text
    return (
        text[:STORE_CAP_HEAD]
        + f"\n...[{len(text) - STORE_CAP_HEAD - STORE_CAP_TAIL} bytes truncated]...\n"
        + text[-STORE_CAP_TAIL:]
    )


# ------------------------------------------------------------- manifest


def lookup_manifest(stem: str) -> dict[str, Any]:
    """Binding for a trajectory stem from traces/swe-bench/manifest.json."""
    path = TRACES / "manifest.json"
    if not path.is_file():
        return {}
    return json.loads(path.read_text()).get(stem, {})


def resolve_trajectory(value: str) -> pathlib.Path:
    """Accept a manifest stem (`vaskoz__…-763`) or an explicit path."""
    candidate = pathlib.Path(value)
    if candidate.is_file():
        return candidate
    resolved = TRACES / "replays" / f"{value}.replay.json"
    if resolved.is_file():
        return resolved
    sys.exit(f"error: trajectory not found: {value} (expected {resolved} or a path)")


# ---------------------------------------------------------------- templates


def template_name_for(prefix: str, mode: str) -> str:
    return f"{prefix}-ublk" if mode == "ublk" else prefix


def ensure_template(args: argparse.Namespace, mode: str) -> None:
    name = template_name_for(args.name, mode)
    meta = REPO / "build" / "state" / "templates" / name / "meta.json"
    if meta.exists() and not args.force_rebuild:
        recorded = json.loads(meta.read_text(encoding="utf-8"))
        if bool(recorded.get("backing_pmem")) == (mode == "daxfs"):
            log(f"template {name}: exists, skip")
            return
        log(f"template {name}: backing_pmem mismatch, rebuilding")
    asdax = str(REPO / "target" / "release" / "asdax")
    cmd = [
        asdax, "template", "build",
        "--name", name,
        "--mode", mode,
        "--image", args.image,
        "--memory", args.memory,
        "--smp", str(args.smp),
        "--disk", args.disk,
        "--accel", "kvm",
        "--lower", "ext4" if mode == "ublk" else "erofs",
        "--force",
    ]
    if mode == "daxfs":
        cmd += ["--backing-pmem", "--overlay-pool", args.overlay_pool]
    log(f"template {name}: building ({' '.join(cmd[3:7])})")
    subprocess.run(cmd, check=True, cwd=REPO)
    log(f"template {name}: ready")


# -------------------------------------------------------------------- serve


class Serve:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.url = f"http://127.0.0.1:{args.api_port}"
        self.log_path: pathlib.Path | None = None
        self.proc: subprocess.Popen | None = None

    def healthy(self) -> bool:
        try:
            out = subprocess.run(
                ["curl", "--noproxy", "*", "-fsS", f"{self.url}/health"],
                capture_output=True, timeout=5,
            )
        except subprocess.TimeoutExpired:
            return False
        return out.returncode == 0 and out.stdout.strip() == b"ok"

    def start(self) -> None:
        if self.healthy():
            sys.exit(f"error: port {self.args.api_port} already serves an asdax "
                     f"instance; pick another --api-port for a clean run")
        run_dir = pathlib.Path(self.args.output_dir)
        run_dir.mkdir(parents=True, exist_ok=True)
        self.log_path = run_dir / "serve.log"
        log_fd = self.log_path.open("w")
        asdax = str(REPO / "target" / "release" / "asdax")
        self.proc = subprocess.Popen(
            [asdax, "serve", "--listen", f"127.0.0.1:{self.args.api_port}",
             "--port-range", args_port_range(self.args)],
            cwd=REPO, stdout=log_fd, stderr=log_fd,
        )
        for _ in range(60):
            if self.healthy():
                log(f"serve: healthy on {self.url} (pid {self.proc.pid})")
                return
            if self.proc.poll() is not None:
                sys.exit(f"error: serve exited early, see {self.log_path}")
            time.sleep(0.5)
        sys.exit(f"error: serve did not become healthy, see {self.log_path}")

    def stop(self) -> None:
        if self.proc is None or self.proc.poll() is not None:
            return
        self.proc.terminate()
        try:
            self.proc.wait(timeout=60)
            log("serve: stopped, all sandboxes destroyed")
        except subprocess.TimeoutExpired:
            self.proc.kill()
            log("serve: killed (did not exit in 60s)")


def args_port_range(args: argparse.Namespace) -> str:
    lo = args.port_base
    return f"{lo}-{lo + 20}"


# ------------------------------------------------------------------- replay


async def run_command(sandbox: AsyncSandbox, command: str, timeout: int) -> Any:
    """Same shape as the suite runner: background start + wait.

    ``handle.wait()`` raises CommandExitException on a non-zero exit; like the
    suite runner we return it as the result object — it is a CommandResult
    subclass, so .stdout/.stderr/.exit_code work uniformly.
    """
    handle = await sandbox.commands.run(
        cmd=command,
        background=True,
        timeout=timeout,
        request_timeout=timeout,
        user="root",
    )
    try:
        return await handle.wait()
    except CommandExitException as exc:
        return exc


async def replay_mode(args: argparse.Namespace, mode: str) -> dict[str, Any]:
    trajectory = json.loads(pathlib.Path(args.trajectory).read_text())
    steps = [s for s in trajectory.get("trajectory", []) if s.get("action", "").strip()]

    os.environ["E2B_API_URL"] = f"http://127.0.0.1:{args.api_port}"
    os.environ["E2B_SANDBOX_URL"] = f"http://127.0.0.1:{args.api_port}"
    os.environ.setdefault("E2B_API_KEY", "local")
    os.environ.setdefault("E2B_ACCESS_TOKEN", "dummy")

    template = template_name_for(args.name, mode)
    sandbox: AsyncSandbox | None = None
    result: dict[str, Any] = {
        "mode": mode,
        "template": template,
        "trajectory": str(args.trajectory),
        "succeeded": False,
        "replay_completed": False,
        "steps": [],
        "error": None,
    }
    started = time.monotonic()
    try:
        for attempt in range(CREATE_RETRIES):
            try:
                sandbox = await AsyncSandbox.create(
                    template=template,
                    metadata={"runner": "swe-replay", "mode": mode,
                              "trajectory": pathlib.Path(args.trajectory).name},
                    timeout=args.sandbox_timeout_sec,
                    request_timeout=args.request_timeout_sec,
                )
                break
            except Exception as exc:
                if attempt == CREATE_RETRIES - 1:
                    raise
                log(f"{mode}: create attempt {attempt + 1} failed: {exc!r}")
                await asyncio.sleep(2)
        result["sandbox_id"] = sandbox.sandbox_id
        log(f"{mode}: sandbox {sandbox.sandbox_id} created")

        probe = await run_command(sandbox, PROBE_COMMAND, args.request_timeout_sec)
        if probe.exit_code != 0 or "asdax-swe-replay-ok" not in (probe.stdout or ""):
            raise RuntimeError(f"probe command failed: rc={probe.exit_code} out={probe.stdout!r}")
        log(f"{mode}: protocol probe ok")

        for step in steps:
            action = step["action"].strip()
            began = time.monotonic()
            record: dict[str, Any] = {
                "index": len(result["steps"]),
                "action": cap(action),
                "succeeded": False,
                "timed_out": False,
                "return_code": None,
                "stdout": "",
                "stderr": "",
                "error": None,
            }
            try:
                raw = await run_command(sandbox, action, args.command_timeout_sec)
                record["stdout"] = cap(str(raw.stdout or ""))
                record["stderr"] = cap(str(raw.stderr or ""))
                record["return_code"] = raw.exit_code
                record["succeeded"] = raw.exit_code == 0
            except TimeoutException:
                record["timed_out"] = True
                record["error"] = f"command timed out after {args.command_timeout_sec}s"
            except Exception as exc:  # infrastructure failure: fatal
                record["error"] = f"{type(exc).__name__}: {exc}"
                result["steps"].append(record)
                raise
            record["elapsed_sec"] = round(time.monotonic() - began, 3)
            result["steps"].append(record)
            if record["timed_out"]:
                result["error"] = f"step {record['index']} timed out"
                raise RuntimeError(result["error"])
            mark = "" if record["succeeded"] else f"  (rc={record['return_code']})"
            log(f"{mode}: step {record['index']:>3}/{len(steps)} "
                f"{record['elapsed_sec']:>7.2f}s{mark}  {action[:70].replace(chr(10), ' ')}")

        result["replay_completed"] = True
    except Exception as exc:
        result["error"] = result["error"] or f"{type(exc).__name__}: {exc}"
        log(f"{mode}: FAILED: {result['error']}")
    finally:
        if sandbox is not None:
            try:
                await sandbox.kill()
                result["cleanup_succeeded"] = True
            except Exception as exc:
                result["cleanup_succeeded"] = False
                result["cleanup_error"] = repr(exc)
                log(f"{mode}: sandbox kill failed: {exc!r}")
        result["commands"] = len(result["steps"])
        result["succeeded_commands"] = sum(s["succeeded"] for s in result["steps"])
        result["failed_commands"] = sum(
            not s["succeeded"] and not s["timed_out"] for s in result["steps"]
        )
        result["elapsed_sec"] = round(time.monotonic() - started, 3)
        result["succeeded"] = bool(
            result["replay_completed"]
            and result.get("cleanup_succeeded")
            and result["error"] is None
        )
    log(f"{mode}: replay succeeded={result['succeeded']} "
        f"commands={result['commands']} "
        f"succeeded_commands={result['succeeded_commands']} "
        f"failed_commands={result['failed_commands']} "
        f"elapsed={result['elapsed_sec']}s")
    return result


# ------------------------------------------------------------------ compare


def first_diff(a: str, b: str) -> str:
    la, lb = a.splitlines(), b.splitlines()
    for i in range(max(len(la), len(lb))):
        xa = la[i] if i < len(la) else "<missing>"
        xb = lb[i] if i < len(lb) else "<missing>"
        if xa != xb:
            return f"line {i + 1}: {xa[:90]!r} != {xb[:90]!r}"
    return "<no line diff; content differs in whitespace/length>"


def compare(result_a: dict, result_b: dict, out_dir: pathlib.Path) -> bool:
    """Step-by-step A/B.  Returns True when no hard mismatch was found."""
    steps_a = result_a["steps"]
    steps_b = result_b["steps"]
    counts: dict[str, int] = {}
    rows: list[dict] = []
    hard_failures: list[str] = []
    for i in range(max(len(steps_a), len(steps_b))):
        sa = steps_a[i] if i < len(steps_a) else None
        sb = steps_b[i] if i < len(steps_b) else None
        action = (sa or sb or {}).get("action", "")[:70].replace("\n", " ")
        if sa is None or sb is None:
            verdict = "STEP_MISSING"
            detail = f"steps {len(steps_a)} vs {len(steps_b)}"
            hard_failures.append(f"step {i}: {verdict} ({detail})")
        elif sa["timed_out"] or sb["timed_out"]:
            verdict = "TIMEOUT_DIFF" if sa["timed_out"] != sb["timed_out"] else "TIMEOUT"
            detail = "timed out"
            if verdict == "TIMEOUT_DIFF":
                hard_failures.append(f"step {i}: TIMEOUT_DIFF")
        elif sa["return_code"] != sb["return_code"]:
            verdict = "RESULT_DIFF"
            detail = f"rc {sa['return_code']} vs {sb['return_code']}"
            hard_failures.append(f"step {i}: RESULT_DIFF ({detail}) {action}")
        elif sa["return_code"] is None:
            verdict = "ERROR"
            detail = f"{sa['error']} / {sb['error']}"
            hard_failures.append(f"step {i}: ERROR ({detail})")
        elif sa["stdout"] == sb["stdout"] and sa["stderr"] == sb["stderr"]:
            verdict = "IDENTICAL"
            detail = ""
        else:
            verdict = "STDOUT_DIFF" if sa["stdout"] != sb["stdout"] else "STDERR_DIFF"
            detail = first_diff(sa["stdout"] if verdict == "STDOUT_DIFF" else sa["stderr"],
                                sb["stdout"] if verdict == "STDOUT_DIFF" else sb["stderr"])
        counts[verdict] = counts.get(verdict, 0) + 1
        rows.append({"step": i, "verdict": verdict, "rc": f"{sa['return_code'] if sa else '-'}/"
                     f"{sb['return_code'] if sb else '-'}", "action": action, "detail": detail})

    out_dir.mkdir(parents=True, exist_ok=True)
    with (out_dir / "compare.csv").open("w", newline="") as fd:
        writer = csv.DictWriter(fd, fieldnames=["step", "verdict", "rc", "action", "detail"])
        writer.writeheader()
        writer.writerows(rows)

    print(f"\n== compare {result_a['mode']} vs {result_b['mode']} "
          f"({len(rows)} steps) ==")
    for row in rows:
        if row["verdict"] != "IDENTICAL":
            print(f"#{row['step']:>3} {row['verdict']:<12} rc={row['rc']:<7} "
                  f"{row['action']}")
            if row["detail"]:
                print(f"      {row['detail']}")
    print(f"== summary == {counts}")
    ok = not hard_failures
    print(f"== verdict: {'PASS' if ok else 'FAIL'} "
          f"(hard mismatches: {len(hard_failures)}) ==")
    if not ok:
        for line in hard_failures:
            print(f"   {line}")
    return ok


# --------------------------------------------------------------------- main


async def main_async(args: argparse.Namespace) -> int:
    run_dir = pathlib.Path(args.output_dir)
    run_dir.mkdir(parents=True, exist_ok=True)

    modes = [m.strip() for m in args.modes.split(",") if m.strip()]
    for mode in modes:
        ensure_template(args, mode)

    serve = Serve(args)
    serve.start()
    ok = True
    try:
        results = {}
        for mode in modes:
            result = await replay_mode(args, mode)
            results[mode] = result
            out = run_dir / mode
            out.mkdir(parents=True, exist_ok=True)
            (out / "replay-result.json").write_text(json.dumps(result, indent=1))
            if not result["succeeded"]:
                ok = False

        if len(results) == 2:
            [first, second] = list(results.values())
            if first["succeeded"] and second["succeeded"]:
                if not compare(first, second, run_dir):
                    ok = False
            else:
                ok = False
                print("== compare skipped: an arm failed ==")
    finally:
        serve.stop()
    return 0 if ok else 1


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--trajectory", required=True,
                        help="traces/swe-bench stem or path to *.replay.json")
    parser.add_argument("--image", default=None,
                        help="OCI image ref for the template (default: manifest)")
    parser.add_argument("--name", default=None,
                        help="template name prefix (default: manifest)")
    parser.add_argument("--modes", default="ublk,daxfs",
                        help="comma list of modes replayed and compared (default ublk,daxfs)")
    parser.add_argument("--overlay-pool", default=None,
                        help="daxfs overlay pool size (default: manifest)")
    parser.add_argument("--memory", default=None, help="guest memory (default: manifest)")
    parser.add_argument("--smp", type=int, default=2)
    parser.add_argument("--disk", default="20G", help="writable disk capacity (default: 20G)")
    parser.add_argument("--api-port", type=int, default=8123)
    parser.add_argument("--port-base", type=int, default=26000,
                        help="host port range base for envd forwards")
    parser.add_argument("--command-timeout-sec", type=int, default=900)
    parser.add_argument("--request-timeout-sec", type=int, default=300)
    parser.add_argument("--sandbox-timeout-sec", type=int, default=86400)
    parser.add_argument("--output-dir", default=None,
                        help="default: build/replay/runs/<trajectory stem>-<timestamp>")
    parser.add_argument("--force-rebuild", action="store_true")
    args = parser.parse_args()

    args.trajectory = str(resolve_trajectory(args.trajectory))
    stem = pathlib.Path(args.trajectory).stem.removesuffix(".replay")

    entry = lookup_manifest(stem)
    if args.image is None:
        args.image = entry.get("image")
    if args.name is None:
        args.name = entry.get("name")
    if args.overlay_pool is None:
        args.overlay_pool = entry.get("overlay_pool", "4G")
    if args.memory is None:
        args.memory = entry.get("memory", "4G")
    for required, hint in (("image", "--image"), ("name", "--name")):
        if not getattr(args, required):
            sys.exit(f"error: no manifest entry for {stem!r} and {hint} was not given")

    if args.output_dir is None:
        args.output_dir = str(
            REPO / "build" / "replay" / "runs" / f"{stem}-{time.strftime('%Y%m%d-%H%M%S')}")

    sys.exit(asyncio.run(main_async(args)))


if __name__ == "__main__":
    main()
