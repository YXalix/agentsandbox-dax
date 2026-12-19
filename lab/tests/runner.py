"""`python3 -m lab test`: run each suite as a process, judge it by exit code.

The contract with every suite is the exit code and nothing else: 0 pass,
97 skipped (a prerequisite is missing and the suite printed a HINT), any
other value failed.  Root suites run under a `sudo -n` re-exec of this
runner when the caller is not root; each suite's full output goes to
build/selftest/last/<name>.log, and a failing one leaves its guest up for
inspection when `--keep` is given.
"""

import os
import signal
import subprocess
import sys
import time
from typing import Dict, List, Optional, Sequence, Set

from lab.arch import ROOT
from lab.vm import Vm

from . import SUITES, Suite

LOGDIR = os.path.join(ROOT, "build", "selftest", "last")
PASS, SKIP, FAIL = "PASS", "SKIP", "FAIL"
INNER = "LAB_TEST_INNER"


def suite(name: str) -> Suite:
    for entry in SUITES:
        if entry.name == name:
            return entry
    raise SystemExit(f"unknown suite {name!r} (python3 -m lab test --list)")


def module(entry: Suite) -> str:
    return "lab.tests." + (entry.module or entry.name).replace("-", "_")


def usage() -> None:
    print(
        "usage: python3 -m lab test [--all] [--list] [--keep] [--timeout S] [suite...] [-- extra args]",
        file=sys.stderr,
    )
    raise SystemExit(2)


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
    if entry.rust:
        return [
            "cargo", "test", "-p", "agentsandbox-dax", "--test", entry.rust,
            "--", "--ignored", "--nocapture",
        ]
    return [sys.executable, "-m", module(entry), *entry.args, *extra]


def run_suite(entry: Suite, extra: Sequence[str], keep: bool, timeout: float, took: Dict[str, float]) -> str:
    os.makedirs(LOGDIR, exist_ok=True)
    log_path = os.path.join(LOGDIR, f"{entry.name}.log")
    env = dict(os.environ)
    env.pop("SMOKE_KEEP", None)
    if keep:
        env["SMOKE_KEEP"] = "1"
    guests, daemon_pids = set(Vm.orphans().values()), daemons()
    started = time.monotonic()
    with open(log_path, "w") as log:
        child = subprocess.Popen(
            command_of(entry, extra), cwd=ROOT, env=env, stdout=log,
            stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True,
        )
        try:
            code = child.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            # SIGTERM lets the suite unwind its `with Vm` blocks; then make sure.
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
    verdict = {0: PASS, 97: SKIP}.get(code, FAIL)
    took[entry.name] = seconds
    print(f"{entry.name:<24} {verdict:<5} {seconds:.0f}s")
    if os.geteuid() == 0 and env.get("SUDO_UID"):
        # The suite ran as root (cargo, lab guests, their scratch): hand
        # what it wrote back to whoever invoked sudo.
        subprocess.run(
            ["chown", "-R", f"{env['SUDO_UID']}:{env['SUDO_GID']}",
         "target/debug", "build/lab", os.path.relpath(LOGDIR, ROOT)],
            check=False,
        )
    with open(log_path, errors="replace") as log:
        lines = log.read().splitlines()
    if verdict == SKIP:
        for line in (line for line in lines if line.startswith(("### SKIP", "### HINT"))):
            print(f"    {line}")
    elif verdict == FAIL:
        print(f"--- tail of {os.path.relpath(log_path, ROOT)} ---")
        for line in lines[-20:]:
            print(f"    {line[:300]}")
    return verdict


def summary(verdicts: Dict[str, str], took: Dict[str, float], elsewhere: Sequence[str] = ()) -> int:
    """The table; suites in `elsewhere` were run (and listed) by the sudo re-exec."""
    print("\n===== lab test summary =====")
    for name, verdict in verdicts.items():
        if name not in elsewhere:
            print(f"{name:<24} {verdict:<5} {took.get(name, 0):.0f}s")
    if elsewhere:
        print("as root (listed by the sudo run above): " + ", ".join(
            f"{name} {verdicts[name]}" for name in elsewhere))
    if os.environ.get("SMOKE_KEEP"):
        up = Vm.running()
        if up:
            print(f"kept for inspection: {', '.join(up)}")
            print("  python3 -m lab console <guest> | python3 -m lab exec <guest> -- <command>")
    print("-----")
    print(
        f"pass={sum(v == PASS for v in verdicts.values())} fail={sum(v == FAIL for v in verdicts.values())} "
        f"skip={sum(v == SKIP for v in verdicts.values())}  (logs: {os.path.relpath(LOGDIR, ROOT)})"
    )
    return 1 if FAIL in verdicts.values() else 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    import argparse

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
    parser.add_argument("names", nargs="*", metavar="suite")
    parser.add_argument("extra", nargs=argparse.REMAINDER, metavar="-- args",
                        help="extra arguments for the one suite named")
    args = parser.parse_args(argv)
    if args.list:
        return listing()

    if args.only is not None:  # the sudo re-exec arrives here
        selected = args.only
    else:
        selected = args.names or [entry.name for entry in SUITES if args.all or entry.cls == "fast"]
    known = {entry.name for entry in SUITES}
    unknown = [name for name in selected if name not in known]
    if unknown:
        parser.error(f"unknown suite {', '.join(unknown)} (see --list)")
    extra = args.extra[1:] if args.extra[:1] == ["--"] else args.extra
    if extra and len(selected) != 1:
        parser.error("extra arguments after -- go with exactly one suite")

    verdicts: Dict[str, str] = {}
    took: Dict[str, float] = {}
    as_root: List[str] = []
    if os.geteuid() != 0 and INNER not in os.environ:
        root = [name for name in selected if suite(name).cls == "root"]
        selected = [name for name in selected if suite(name).cls != "root"]
        if root:
            # sudo resets PATH and HOME; pass both along so the suites find
            # cargo and rustup the way the caller does.
            print(f"### root suites ({' '.join(root)}) need root; re-executing via sudo", flush=True)
            code = subprocess.call(
                ["sudo", "-n", "-E", "env", f"PATH={os.environ['PATH']}", f"HOME={os.environ['HOME']}",
                 f"{INNER}=1", sys.executable, "-m", "lab", "test", "--only", *root],
                cwd=ROOT,
            )
            as_root = root
            for name in root:
                verdicts[name] = PASS if code == 0 else FAIL

    keep = args.keep or bool(os.environ.get("SMOKE_KEEP"))
    print()
    for name in selected:
        print(f"===== [{suite(name).cls}] {name} =====")
        verdicts[name] = run_suite(suite(name), extra, keep, args.timeout, took)
    return summary(verdicts, took, as_root)
