#!/bin/bash
# pkill -f without the self-match trap.
#
# `pkill -f <pattern>` matches the caller's own command line whenever the
# pattern string appears in it, which has killed shells and smoke wrappers
# outright (twice in this repo).  This wrapper resolves the invoking process
# chain — the script itself plus every ancestor up to PID 1 — and never
# signals any of them, so a pattern like "daxfs-smoke" only hits the
# processes it was meant to hit.
#
#   scripts/killproc.sh [-9] <pattern>     # SIGTERM (default) or SIGKILL matches
#
# Exit codes: 0 = signalled or nothing matched, 1 = usage, 2 = a target
# survived the signal.
set -euo pipefail

SIG=TERM
if [ "${1:-}" = "-9" ]; then
    SIG=KILL
    shift
fi
[ "$#" -eq 1 ] || { echo "usage: $0 [-9] <pattern>" >&2; exit 1; }
PATTERN=$1

# Own process chain: this script plus every ancestor up to PID 1.
declare -A protected=()
pid=$$
while [ -n "$pid" ] && [ "$pid" != 1 ] && [ "$pid" != 0 ]; do
    protected[$pid]=1
    pid=$(awk '/^PPid:/{print $2}' "/proc/$pid/status" 2>/dev/null || true)
done
protected[$$]=1
protected[1]=1

cmdline_of() { # pid — process cmdline or empty (the process may vanish mid-read)
    { tr '\0' ' ' < "/proc/$1/cmdline" 2>/dev/null || true; } | cut -c1-100
}

matched=0
signalled=0
survived=0
for pid in $(pgrep -f -- "$PATTERN" || true); do
    matched=$((matched + 1))
    if [ -n "${protected[$pid]:-}" ]; then
        echo "### skip $pid (self or ancestor): $(cmdline_of "$pid")"
        continue
    fi
    if kill "-$SIG" "$pid" 2>/dev/null; then
        signalled=$((signalled + 1))
        echo "### $SIG -> $pid: $(cmdline_of "$pid")"
    fi
done

# Give TERM targets a moment, then report survivors (only meaningful for TERM).
if [ "$SIG" = TERM ] && [ "$signalled" -gt 0 ]; then
    sleep 0.3
    for pid in $(pgrep -f -- "$PATTERN" || true); do
        [ -n "${protected[$pid]:-}" ] && continue
        if kill -0 "$pid" 2>/dev/null; then
            survived=$((survived + 1))
            echo "### still alive: $pid"
        fi
    done
fi

echo "### killproc: matched=$matched signalled=$signalled survived=$survived pattern=$PATTERN"
if [ "$survived" -gt 0 ]; then
    exit 2
fi
exit 0
