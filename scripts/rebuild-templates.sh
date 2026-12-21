#!/bin/bash
# Rebuild templates from their own recorded build arguments.
#
# meta.json carries a `build.argv` record (written by `asdax template build`)
# with the exact original arguments, so a kernel or QEMU change can rebuild
# every template from its own metadata instead of rediscovering the source
# image and flags:
#
#   scripts/rebuild-templates.sh [--check] [--all] [name...]
#     --check   report snapshot freshness only (snapshot.vmstate vs the
#               current kernel and VMM binary mtimes); no rebuild
#     --all     rebuild every template, not just stale ones
#     names     rebuild only these templates
#   Default: rebuild the stale ones.  Needs root (ublk daemon + mounts).
#
# Templates built before the build record existed report
# "no build record — rebuild once with --force to record it".
set -euo pipefail
P="$(cd "$(dirname "$0")/.." && pwd)"
A="$P/target/release/asdax"
LOGDIR="$P/build/selftest/last"

CHECK=0
ALL=0
declare -a NAMES=()
while [ "$#" -gt 0 ]; do
    case "$1" in
        --check) CHECK=1 ;;
        --all) ALL=1 ;;
        -h|--help) grep '^#' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        -*) echo "unknown option: $1" >&2; exit 2 ;;
        *) NAMES+=("$1") ;;
    esac
    shift
done

[ "$(id -u)" = 0 ] || {
    echo "### SKIP: need root (rerun via sudo)" >&2
    exit 97
}
[ -x "$A" ] || { echo "### missing $A (make release)" >&2; exit 97; }
[ -e "$P/build/kernel/Image" ] || { echo "### missing build/kernel/Image (make kernel)" >&2; exit 97; }

# name mode arch fresh has_record
list_templates() {
    for meta in "$P"/build/state/templates/*/meta.json; do
        [ -f "$meta" ] || continue
        python3 - "$meta" "$P" <<'EOF'
import json, os, pathlib, sys
meta_path = sys.argv[1]
p = pathlib.Path(meta_path)
meta = json.loads(p.read_text())
name = meta["name"]
arch = meta.get("arch", "aarch64")
if meta.get("vmm", "qemu") == "firecracker":
    vmm_bin = "firecracker"
else:
    vmm_bin = f"qemu-system-{'x86_64' if arch == 'x86_64' else 'aarch64'}"
snapshot = p.parent / "snapshot.vmstate"
def mtime(path):
    try:
        return os.stat(path).st_mtime
    except OSError:
        return 0
fresh = (mtime(snapshot) > mtime(f"{sys.argv[2]}/build/kernel/Image")
         and mtime(snapshot) > mtime(f"{sys.argv[2]}/build/bin/{vmm_bin}"))
record = "yes" if meta.get("build") else "no"
print(f"{name}\t{arch}\t{fresh}\t{record}")
EOF
    done
}

if [ "$CHECK" = 1 ]; then
    list_templates | while IFS=$'\t' read -r name arch fresh record; do
        printf '%-46s %-8s snapshot=%s build-record=%s\n' \
            "$name" "$arch" "$([ "$fresh" = True ] && echo fresh || echo STALE)" "$record"
    done
    exit 0
fi

mkdir -p "$LOGDIR"
declare -a SELECTED=()
FAILS=0
while IFS=$'\t' read -r name arch fresh record; do
    if [ "${#NAMES[@]}" -gt 0 ]; then
        wanted=0
        for want in "${NAMES[@]}"; do [ "$want" = "$name" ] && wanted=1; done
        [ "$wanted" = 1 ] || continue
    elif [ "$ALL" != 1 ] && [ "$fresh" = True ]; then
        continue    # default: only stale templates
    fi
    if [ "$record" != yes ]; then
        echo "### SKIP $name: no build record — rebuild once with --force to record it" >&2
        FAILS=$((FAILS + 1))
        continue
    fi
    echo "===== rebuild $name ====="
    mapfile -t argv < <(python3 -c '
import json, sys
print("\n".join(json.load(open(sys.argv[1]))["build"]["argv"]))' \
        "$P/build/state/templates/$name/meta.json")
    if ! printf '%s\n' "${argv[@]}" | grep -qx -- --force; then
        argv+=(--force)
    fi
    if "$A" "${argv[@]}" > "$LOGDIR/rebuild-$name.log" 2>&1; then
        echo "### PASS $name"
    else
        echo "### FAIL $name (log: $LOGDIR/rebuild-$name.log)"
        tail -10 "$LOGDIR/rebuild-$name.log"
        FAILS=$((FAILS + 1))
    fi
done < <(list_templates)

# The root daemon spawned by the builds outlives this script.
if [ -f "$P/build/state/ublk-daemon.pid" ]; then
    kill "$(cat "$P/build/state/ublk-daemon.pid")" 2>/dev/null || true
    sleep 1
    rm -f "$P/build/state/ublk-daemon.sock" "$P/build/state/ublk-daemon.pid"
fi
[ "$FAILS" -eq 0 ]
