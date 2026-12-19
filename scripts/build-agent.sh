#!/bin/bash
# Build the guest agent (guest/agent.c) as a static binary for the guest arch:
# build/bin/agent-<amd64|arm64>.  Skipped while the binary is newer than its
# source, so it fits the `make artifacts` chain without touching timestamps.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
GUEST_ARCH="${ASDAX_GUEST_ARCH:-$(uname -m)}"
case "$GUEST_ARCH" in
    x86_64) VARIANT=amd64 ;;
    aarch64|arm64) VARIANT=arm64 ;;
    *) echo "unsupported guest arch: $GUEST_ARCH" >&2; exit 1 ;;
esac
SRC="$ROOT/guest/agent.c"
OUT="$ROOT/build/bin/agent-$VARIANT"

[ -x "$OUT" ] && [ "$OUT" -nt "$SRC" ] && exit 0

# The host compiles its own guest natively; anything else needs a cross gcc.
if [ -z "${CC:-}" ]; then
    case "$GUEST_ARCH:$(uname -m)" in
        x86_64:x86_64|aarch64:aarch64|aarch64:arm64|arm64:aarch64|arm64:arm64) CC=gcc ;;
        aarch64:*|arm64:*) CC=aarch64-linux-gnu-gcc ;;
        *) CC=x86_64-linux-gnu-gcc ;;
    esac
fi
command -v "$CC" >/dev/null 2>&1 || {
    echo "no C compiler for guest arch $GUEST_ARCH (set CC=...)" >&2
    exit 1
}

mkdir -p "$ROOT/build/bin"
"$CC" -static -O2 -Wall -Wextra -s -o "$OUT.tmp" "$SRC"
mv "$OUT.tmp" "$OUT"
echo "installed $OUT"
