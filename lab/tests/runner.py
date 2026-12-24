"""`python3 -m lab test`: run each suite as a process, judge by exit code and SKIP marker.

Contract with every suite: exit 0 passes; a missing prerequisite exits 97 (or
exits 97 through cargo, which reports 101) after printing a line starting with
`### SKIP` and an optional `### HINT` line; anything else fails.  Root suites
are re-executed under one `sudo -n` child which reports per-suite verdicts and
durations back in a JSON file.  Full output lands in
build/selftest/last/<name>.log.
"""

import argparse
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from typing import Dict, List, Optional, Sequence, Set, Tuple

from lab.arch import ROOT
from lab.vm import Vm

from . import SUITES, Suite

LOGDIR = os.path.join(ROOT, "build", "selftest", "last")
PASS, SKIP, FAIL = "PASS", "SKIP", "FAIL"
INNER = "LAB_TEST_INNER"
EXTRA_ENV = "LAB_TEST_EXTRA_JSON"


def suite(name: str) -> Suite:
    for entry in SUITES:
        if entry.name == name:
            return entry
    raise SystemExit(f"unknown suite {name!r} (python3 -m lab test --list)")


def module(entry: Suite) -> str:
    return "lab.tests." + (entry.module or entry.name).replace("-", "_")


def listing() -> int:
    print("Suites (class, what they prove):")
    for entry in SUITES:
        print(f"  {entry.name:<24} {entry.cls:<5} {entry.help}")
    print("\nA single suite takes extra arguments after --, e.g.")
    print("  python3 -m lab test pmem-vmemmap -- --baseline build/ab/0005-*/Image")
    return 0


def daemons() -> Set[int]:
    """The ublk daemons lab tests started (their socket names say so)."""
    found = set()
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/cmdline", "rb") as f:
                argv = f.read()
        except OSError:
            continue
        if b"asdax-ublk-daemon" in argv and b"lab-ublk-" in argv:
            found.add(int(entry))
    return found


def sweep(guests: Set[int], daemon_pids: Set[int]) -> None:
    """Kill what a stopped suite could not clean up itself."""
    for pid in set(Vm.orphans().values()) - guests:
        _kill(pid, signal.SIGKILL)
    for pid in daemons() - daemon_pids:
        _kill(pid, signal.SIGTERM)


def _kill(pid: int, number: int) -> None:
    try:
        os.kill(pid, number)
    except OSError:
        pass


def command_of(entry: Suite, extra: Sequence[str]) -> List[str]:
    if entry.command:
        return [*entry.command, *extra]
    if entry.rust:
        return [
            "cargo", "test", "-p", "agentsandbox-dax", "--test", entry.rust,
            "--", "--ignored", "--nocapture",
        ]
    return [sys.executable, "-m", module(entry), *entry.args, *extra]


def missing_need(entry: Suite) -> Optional[Tuple[str, str]]:
    for rel, hint in entry.needs:
        path = rel if rel.startswith("/") else os.path.join(ROOT, rel)
        if not os.path.exists(path):
            return rel, hint
    return None


def run_suite(entry: Suite, extra: Sequence[str], keep: bool, timeout: float) -> Tuple[str, float]:
    os.makedirs(LOGDIR, exist_ok=True)
    log_path = os.path.join(LOGDIR, f"{entry.name}.log")
    started = time.monotonic()
    missing = missing_need(entry)
    if missing is not None:
        rel, hint = missing
        with open(log_path, "w") as log:
            log.write(f"### SKIP: missing {rel}\n### HINT: {hint}\n")
        return SKIP, 0.0

    env = dict(os.environ)
    env.pop("SMOKE_KEEP", None)
    if keep:
        env["SMOKE_KEEP"] = "1"
    guests, daemon_pids = set(Vm.orphans().values()), daemons()
    timed_out = False
    with open(log_path, "w") as log:
        child = subprocess.Popen(
            command_of(entry, extra), cwd=ROOT, env=env, stdout=log,
            stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True,
        )
        try:
            code = child.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill(child.pid, signal.SIGTERM)
            try:
                child.wait(timeout=30)
            except subprocess.TimeoutExpired:
                _kill(child.pid, signal.SIGKILL)
                child.wait()
            with open(log_path, "a") as tail:
                tail.write(f"\n### {entry.name.upper()}-FAIL: stopped after {timeout:.0f}s\n")
            sweep(guests, daemon_pids)
    seconds = time.monotonic() - started
    with open(log_path, errors="replace") as log:
        lines = log.read().splitlines()
    has_skip = not timed_out and any(line.startswith("### SKIP") for line in lines)
    verdict = PASS if code == 0 and not has_skip else (SKIP if code == 97 or has_skip else FAIL)

    print(f"{entry.name:<24} {verdict:<5} {seconds:.0f}s", flush=True)
    if os.geteuid() == 0 and env.get("SUDO_UID"):
        subprocess.run(
            ["chown", "-R", f"{env['SUDO_UID']}:{env['SUDO_GID']}",
             "target/debug", "build/lab", os.path.relpath(LOGDIR, ROOT)],
            check=False,
        )
    if verdict == SKIP:
        for line in (line for line in lines if line.startswith(("### SKIP", "### HINT"))):
            print(f"    {line}")
    elif verdict == FAIL:
        print(f"--- tail of {os.path.relpath(log_path, ROOT)} ---")
        for line in lines[-20:]:
            print(f"    {line[:300]}")
    return verdict, round(seconds, 1)


def summary(results: Dict[str, Tuple[str, float]], ordered: Sequence[str], keep: bool) -> int:
    print("\n===== lab test summary =====")
    for name in ordered:
        verdict, seconds = results.get(name, (FAIL, 0.0))
        print(f"{name:<24} {verdict:<5} {seconds:.0f}s")
    if keep:
        up = Vm.running()
        if up:
            print(f"kept for inspection: {', '.join(up)}")
            print("  python3 -m lab console --name <guest> | python3 -m lab exec --name <guest> -- <command>")
    verdicts = [v for v, _ in results.values()]
    print("-----")
    print(
        f"pass={verdicts.count(PASS)} fail={verdicts.count(FAIL)} skip={verdicts.count(SKIP)}  "
        f"(logs: {os.path.relpath(LOGDIR, ROOT)})"
    )
    return 1 if FAIL in verdicts else 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="lab test", description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--all", action="store_true", help="also the root suites")
    parser.add_argument("--list", action="store_true", help="describe every suite")
    parser.add_argument("--keep", action="store_true",
                        help="keep scratch dirs, and the guests of failed suites")
    parser.add_argument("--timeout", type=float, default=900.0, help="seconds per suite")
    parser.add_argument("--only", nargs="+", metavar="SUITE", help=argparse.SUPPRESS)
    parser.add_argument("--result-json", help=argparse.SUPPRESS)
    parser.add_argument("names", nargs="*", metavar="suite")
    parser.add_argument("extra", nargs=argparse.REMAINDER, metavar="-- args",
                        help="extra arguments for the one suite named")
    args = parser.parse_args(argv)
    if args.list:
        return listing()

    if args.only is not None:
        selected = list(args.only)
    else:
        selected = args.names or [entry.name for entry in SUITES if args.all or entry.cls == "fast"]
    known = {entry.name for entry in SUITES}
    unknown = [name for name in selected if name not in known]
    if unknown:
        parser.error(f"unknown suite {', '.join(unknown)} (see --list)")

    extra = list(args.extra[1:] if args.extra[:1] == ["--"] else args.extra)
    if EXTRA_ENV in os.environ:
        extra = json.loads(os.environ[EXTRA_ENV])
    if extra and len(selected) != 1:
        parser.error("extra arguments after -- go with exactly one suite")

    keep = args.keep or bool(os.environ.get("SMOKE_KEEP"))
    results: Dict[str, Tuple[str, float]] = {}
    remote: List[str] = []
    local = selected
    if os.geteuid() != 0 and INNER not in os.environ:
        remote = [name for name in selected if suite(name).cls == "root"]
        local = [name for name in selected if suite(name).cls != "root"]

    print()
    for name in local:
        print(f"===== [{suite(name).cls}] {name} =====", flush=True)
        results[name] = run_suite(suite(name), extra if len(local) == 1 else [], keep, args.timeout)

    if remote:
        os.makedirs(LOGDIR, exist_ok=True)
        fd, result_file = tempfile.mkstemp(prefix="root-results-", suffix=".json", dir=LOGDIR)
        os.close(fd)
        os.chmod(result_file, 0o666)
        try:
            env_extra = json.dumps(extra if len(remote) == 1 and not local else [])
            cmd = [
                "sudo", "-n", "-E", "env",
                f"PATH={os.environ.get('PATH', '')}",
                f"HOME={os.environ.get('HOME', '')}",
                f"{INNER}=1",
                f"{EXTRA_ENV}={env_extra}",
                sys.executable, "-m", "lab", "test",
                "--timeout", str(args.timeout),
                "--result-json", result_file,
            ]
            if keep:
                cmd.append("--keep")
            cmd += ["--only", *remote]
            print(f"===== [root] {len(remote)} suites via sudo: {' '.join(remote)} =====", flush=True)
            subprocess.call(cmd, cwd=ROOT)
            try:
                with open(result_file) as f:
                    inner = json.load(f)
            except (OSError, ValueError):
                inner = {}
            for name in remote:
                verdict, seconds = inner.get("results", {}).get(name, [FAIL, 0.0])
                results[name] = (verdict, seconds)
        finally:
            try:
                os.remove(result_file)
            except OSError:
                pass

    if args.result_json:
        with open(args.result_json, "w") as f:
            json.dump({"results": results}, f)
        return 1 if any(v == FAIL for v, _ in results.values()) else 0

    return summary(results, selected, keep)
