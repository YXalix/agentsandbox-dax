#!/bin/bash
# Rebuild templates from their own recorded build arguments.
#
# `asdax template list --json` supplies freshness (snapshot vs kernel and the
# template's own VMM binary, checked in Rust) and the recorded `build.argv`.
# Every rebuild replays that exact argument vector with --force.
#
#   scripts/rebuild-templates.sh [--check] [--all] [name...]
#     --check   report snapshot freshness only; no rebuild
#     --all     rebuild every template, not just stale ones
#     names     rebuild only these templates
#   Default: rebuild the stale ones.  Needs root (ublk daemon + mounts).
set -euo pipefail
P="$(cd "$(dirname "$0")/.." && pwd)"
A="$P/target/release/asdax"
export P A
LOGDIR="$P/build/selftest/last"

[ "$(id -u)" = 0 ] || {
    echo "### SKIP: need root (rerun via sudo)" >&2
    exit 97
}
[ -x "$A" ] || { echo "### missing $A (make release)" >&2; exit 97; }
[ -e "$P/build/kernel/Image" ] || { echo "### missing build/kernel/Image (make kernel)" >&2; exit 97; }
mkdir -p "$LOGDIR"

python3 - "$@" <<'PY'
import json
import os
import subprocess
import sys

root, asdax = os.environ["P"], os.environ["A"]
logdir = os.path.join(root, "build/selftest/last")
args = sys.argv[1:]
check = "--check" in args
all_flag = "--all" in args
names = {a for a in args if not a.startswith("-")}

proc = subprocess.run(
    [asdax, "--state-dir", os.path.join(root, "build/state"), "template", "list", "--json"],
    capture_output=True, text=True, check=True,
)
items = json.loads(proc.stdout or "[]")

if check:
    for it in items:
        fresh = "fresh" if it["fresh"] else "STALE"
        rec = "yes" if it["has_build_record"] else "no"
        print(f"{it['name']:<46} {it['arch']:<8} snapshot={fresh} build-record={rec}")
    sys.exit(0)

fails = 0
for it in items:
    name = it["name"]
    if names and name not in names:
        continue
    if not names and not all_flag and it["fresh"]:
        continue
    if not it.get("build"):
        print(f"### SKIP {name}: no build record — rebuild once with --force to record it")
        fails += 1
        continue
    argv = list(it["build"]["argv"])
    if "--force" not in argv:
        argv.append("--force")
    print(f"===== rebuild {name} =====", flush=True)
    log_path = os.path.join(logdir, f"rebuild-{name}.log")
    with open(log_path, "w") as log:
        rc = subprocess.run([asdax, *argv], cwd=root, stdout=log, stderr=subprocess.STDOUT).returncode
    if rc == 0:
        print(f"### PASS {name}")
    else:
        print(f"### FAIL {name} (log: {log_path})")
        with open(log_path, errors="replace") as f:
            print("".join(f.readlines()[-10:]), end="")
        fails += 1

pid_file = os.path.join(root, "build/state/ublk-daemon.pid")
if os.path.isfile(pid_file):
    try:
        with open(pid_file) as f:
            os.kill(int(f.read().strip()), 15)
    except (OSError, ValueError):
        pass
    for suffix in ("sock", "pid"):
        try:
            os.remove(os.path.join(root, f"build/state/ublk-daemon.{suffix}"))
        except OSError:
            pass
sys.exit(1 if fails else 0)
PY
