#!/bin/bash
# Unified smoke runner — the single entry point for dev/* regression smokes.
#
#   dev/selftest.sh                 # fast set (no root)
#   dev/selftest.sh --all           # fast + root suites (auto-sudo re-exec)
#   dev/selftest.sh <name>...       # run named suites only
#   dev/selftest.sh --list          # describe every suite and exit
#   dev/selftest.sh --keep          # keep per-suite scratch dirs (SMOKE_KEEP=1)
#
# Contract with the suites: a suite is a script that exits 0 on success,
# 97 on "skipped (prerequisite missing, HINT printed to stderr)", non-zero
# otherwise.  The runner judges by exit code only — never by parsing output.
# Every suite's full output lands in build/selftest/last/<name>.log; the
# summary table prints PASS/FAIL/SKIP and the aggregate exit code is 0 only
# when nothing FAILED.
set -euo pipefail
P="$(cd "$(dirname "$0")/.." && pwd)"
LOGDIR="$P/build/selftest/last"

# name|class(fast|root)|script|args (args word-split by the runner)
SUITES=(
    "pmem-vmemmap|fast|$P/dev/pmem-smoke.sh|"
    "erofs-ishare|fast|$P/dev/ishare-smoke.sh|"
    "erofs-daxfs-share|fast|$P/dev/daxfs-smoke.sh|erofs"
    "daxfs-share|fast|$P/dev/daxfs-smoke.sh|daxfs"
    "daxfs-backing-pmem|fast|$P/dev/daxfs-backing-pmem-smoke.sh|"
    "daxfs-split-rootfs|root|$P/dev/daxfs-split-smoke.sh|"
    "product-cow-isolation|root|$P/dev/product-cow-isolation.sh|"
)

# Not wired into the default sets: external preconditions (network, uv/e2b,
# hours of runtime, or an already-running serve).  Run them by hand.
EXTERNAL_HELP=(
    "swb-replay        dev/replay.py --trajectory <stem>  (needs uv + e2b; traces/swe-bench)"
    "pmem-shared       dev/pmem-shared-smoke.sh   (needs uv + e2b, root serve)"
    "sdk-smoke         dev/sdk-smoke.py           (needs a running serve + uv/e2b)"
    "osworld-bench     dev/osworld-smoke.py       (staged benchmark, OCI image + suite)"
)

usage() {
    echo "usage: $0 [--list] [--all] [--keep] [suite-name...]" >&2
    exit 2
}

list_suites() {
    echo "Suites (class, what they prove):"
    echo "  pmem-vmemmap          fast  FS-DAX shared vmemmap registration/fault cost"
    echo "  erofs-ishare          fast  EROFS page-cache share via fingerprint xattrs"
    echo "  erofs-daxfs-share     fast  EROFS dax=always vs in-tree DAXFS two-guest sharing"
    echo "  daxfs-share           fast  (daxfs mode of the same two-guest comparison)"
    echo "  daxfs-backing-pmem    fast  backing_phys= direct reads, zero guest page cache"
    echo "  daxfs-split-rootfs    root  split daxfs as guest rootfs via ublk/vda + switch_root"
    echo "  product-cow-isolation root  serve API: COW isolation, poison containment, teardown"
    echo
    echo "External (run by hand, prerequisites outside this repo):"
    printf '  %s\n' "${EXTERNAL_HELP[@]}"
}

all_names() {
    local s
    for s in "${SUITES[@]}"; do printf '%s\n' "${s%%|*}"; done
}

suite_field() { # <name> <field-index: 2=class 3=script 4=args>
    local s
    for s in "${SUITES[@]}"; do
        if [ "${s%%|*}" = "$1" ]; then
            printf '%s' "$s" | cut -d'|' -f"$2"
            return 0
        fi
    done
    return 1
}

KEEP=0
ALL=0
LIST=0
ONLY=()      # explicit --only names (sudo re-exec path)
SELECTED=()  # names to run

while [ "$#" -gt 0 ]; do
    case "$1" in
        --list) LIST=1 ;;
        --all) ALL=1 ;;
        --keep) KEEP=1 ;;
        --only) shift; ONLY=("$@"); break ;;   # internal: sudo re-exec
        -h|--help) usage ;;
        -*)
            echo "unknown option: $1" >&2
            usage
            ;;
        *)
            # Validate against the registry up front so typos fail fast.
            suite_field "$1" 2 >/dev/null || {
                echo "unknown suite: $1 (see --list)" >&2
                exit 2
            }
            SELECTED+=("$1")
            ;;
    esac
    shift
done

if [ "$LIST" = 1 ]; then
    list_suites
    exit 0
fi

if [ "${#ONLY[@]}" -gt 0 ]; then
    SELECTED=("${ONLY[@]}")
elif [ "${#SELECTED[@]}" -eq 0 ]; then
    if [ "$ALL" = 1 ]; then
        SELECTED=($(all_names))
    else
        # Default: the fast (no-root) set.
        for s in "${SUITES[@]}"; do
            name="${s%%|*}"
            [ "$(suite_field "$name" 2)" = fast ] && SELECTED+=("$name")
        done
    fi
fi

[ "${#SELECTED[@]}" -gt 0 ] || { echo "nothing selected" >&2; exit 2; }

[ "$KEEP" = 1 ] && export SMOKE_KEEP=1

arch_qemu() {
    case "${ASDAX_GUEST_ARCH:-$(uname -m)}" in
        x86_64) echo qemu-system-x86_64 ;;
        *) echo qemu-system-aarch64 ;;
    esac
}

# Preflight: cheap prerequisite assertions per class.  Missing artifacts are
# reported as SKIP-with-hint (matching the suites' own exit-97 convention),
# never as silent failures.
preflight() { # <name>
    local missing=()
    local qemu_bin="build/bin/$(arch_qemu)"
    [ -e "$P/build/kernel/Image" ] || missing+=("build/kernel/Image          (make kernel)")
    [ -e "$P/$qemu_bin" ] || missing+=("$qemu_bin  (make qemu)")
    case "$(suite_field "$1" 2)" in
        root)
            [ -e "$P/build/bin/asdax-ublk-daemon" ] || missing+=("build/bin/asdax-ublk-daemon (make ublk-daemon)")
            [ -x "$P/target/release/asdax" ] || missing+=("target/release/asdax        (make release)")
            ;;
    esac
    if [ "${#missing[@]}" -gt 0 ]; then
        echo "### SKIP preflight: missing artifacts for $1" >&2
        printf '### HINT: build %s\n' "${missing[@]}" >&2
        return 97
    fi
    return 0
}

mkdir -p "$LOGDIR"
declare -A RESULTS=() DURATIONS=()
FAILS=0 SKIPS=0 PASSES=0

# Root suites under a non-root caller: finish the fast ones first, then hand
# the root set to a sudo re-exec of this runner (sudo -n so a password prompt
# never hangs an automation run).
ROOT_RC=0
if [ "$(id -u)" != 0 ] && [ -z "${ASDAX_SELFTEST_INNER:-}" ]; then
    ROOT_NAMES=()
    FILTERED=()
    for name in "${SELECTED[@]}"; do
        if [ "$(suite_field "$name" 2)" = root ]; then
            ROOT_NAMES+=("$name")
        else
            FILTERED+=("$name")
        fi
    done
    if [ "${#ROOT_NAMES[@]}" -gt 0 ]; then
        echo "### root suites (${ROOT_NAMES[*]}) need root; re-executing via sudo"
        # sudo resets PATH (secure_path); pass it through explicitly so the
        # root suites can find cargo/rustup etc.
        ROOT_RC=0
        if ! ASDAX_SELFTEST_INNER=1 sudo -n -E env "PATH=$PATH" "HOME=$HOME" \
                "$0" --only "${ROOT_NAMES[@]}"; then
            ROOT_RC=$?
            FAILS=$((FAILS + 1))
            RESULTS["root:${ROOT_NAMES[*]}"]=FAIL
        fi
        [ "${#FILTERED[@]}" -gt 0 ] || exit "$ROOT_RC"
        # The inner run printed its own summary; continue with the fast set.
        SELECTED=("${FILTERED[@]}")
    fi
fi

run_suite() { # <name>
    local name="$1" script args class start end rc verdict
    script="$(suite_field "$name" 3)"
    args="$(suite_field "$name" 4)"
    class="$(suite_field "$name" 2)"
    echo
    echo "===== [$class] $name ====="
    start=$(date +%s)
    set +e
    "$script" $args > "$LOGDIR/$name.log" 2>&1
    rc=$?
    set -e
    end=$(date +%s)
    DURATIONS[$name]=$((end - start))
    case "$rc" in
        0) verdict=PASS; PASSES=$((PASSES + 1)) ;;
        97)
            verdict=SKIP
            SKIPS=$((SKIPS + 1))
            grep -E '^### (SKIP|HINT)' "$LOGDIR/$name.log" | head -4 || true
            ;;
        *)
            verdict=FAIL
            FAILS=$((FAILS + 1))
            echo "--- tail of $name.log ---"
            tail -15 "$LOGDIR/$name.log" || true
            ;;
    esac
    RESULTS[$name]="$verdict"
}

# The sudo re-exec path reaches here directly with its --only list.
if [ -n "${ASDAX_SELFTEST_INNER:-}" ]; then
    for name in "${SELECTED[@]}"; do
        preflight "$name" || continue
        run_suite "$name"
    done
    echo
    echo "===== selftest (root inner run) ====="
    for name in "${SELECTED[@]}"; do
        printf '%-24s %-5s %ss\n' "$name" "${RESULTS[$name]:-SKIPPED}" "${DURATIONS[$name]:-?}"
    done
    [ "$FAILS" -eq 0 ]
    exit $?
fi

for name in "${SELECTED[@]}"; do
    if ! preflight "$name"; then
        RESULTS[$name]=SKIP
        DURATIONS[$name]=0
        SKIPS=$((SKIPS + 1))
        continue
    fi
    run_suite "$name"
done

echo
echo "===== selftest summary ====="
for name in "${SELECTED[@]}"; do
    printf '%-24s %-5s %ss\n' "$name" "${RESULTS[$name]}" "${DURATIONS[$name]}"
done
if [ "$ROOT_RC" -ne 0 ]; then
    printf '%-24s %-5s\n' "root:${ROOT_NAMES[*]:-}" FAIL
fi
echo "-----"
printf 'pass=%d fail=%d skip=%d  (logs: %s)\n' "$PASSES" "$FAILS" "$SKIPS" "$LOGDIR"
[ "$FAILS" -eq 0 ]
