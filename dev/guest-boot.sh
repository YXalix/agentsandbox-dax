#!/bin/bash
# Shared guest boot driver for the dev/* smoke scripts.
#
#   dev/guest-boot.sh <workdir> <image> <initrd> <append> <timeout> <marker-regex> \
#       [extra qemu args...]
#
# Boots one guest (machine/accel follow the host arch: x86_64 runs `-M pc`
# with ACCEL=kvm only, aarch64 runs `-M virt` with ACCEL=tcg default; kvm
# needs /dev/kvm and CPU=host), writes console.log / qemu.log into <workdir>,
# prints the console lines matching SHOW_RE (defaults to <marker-regex>), and
# exits 0 only if <marker-regex> matched.  On failure prints the console/qemu
# tails and exits 1.  Pass -nodefaults or explicit devices: pc-bios firmware
# lives in build/share/qemu.
set -euo pipefail
P="$(cd "$(dirname "$0")/.." && pwd)"
W="$1"; IMG="$2"; INITRD="$3"; APPEND="$4"; TIMEOUT="$5"; MARKER="$6"
shift 6
GUEST_ARCH="${ASDAX_GUEST_ARCH:-$(uname -m)}"
case "$GUEST_ARCH" in
    x86_64) QEMU_BIN=qemu-system-x86_64; DEF_MACHINE=pc; DEFAULT_ACCEL=kvm ;;
    aarch64|arm64) QEMU_BIN=qemu-system-aarch64; DEF_MACHINE=virt; DEFAULT_ACCEL=tcg ;;
    *) echo "unsupported guest arch: $GUEST_ARCH" >&2; exit 1 ;;
esac
QEMU="${QEMU:-$P/build/bin/$QEMU_BIN}"
MACHINE="${MACHINE:-$DEF_MACHINE}"
ACCEL="${ACCEL:-$DEFAULT_ACCEL}"
# CPU model override via env (e.g. CPU='host,pmu=on' for guest perf profiling);
# default: host on KVM, max otherwise.
CPU="${CPU:-}"
if [ -z "$CPU" ]; then
    CPU="max"
    [ "$ACCEL" = kvm ] && CPU="host"
fi
set +e
printf 'cpu=%s accel=%s machine=%s smp=%s\n' "$CPU" "$ACCEL" "$MACHINE" "${SMP:-2}" \
    > "$W/env.log"
timeout "$TIMEOUT" "$QEMU" -M "$MACHINE" -accel "$ACCEL" -cpu "$CPU" -smp "${SMP:-2}" \
    -kernel "$IMG" -initrd "$INITRD" -append "$APPEND" -nodefaults \
    -display none -monitor none -serial "file:$W/console.log" -no-reboot \
    "$@" >"$W/qemu.log" 2>&1 </dev/null
STATUS=$?
set -e
echo "qemu exit=$STATUS"
# SHOW_RE overrides which lines get printed; MARKER decides success.
SHOW="${SHOW_RE:-$MARKER}"
grep -E "$SHOW" "$W/console.log" || true
if [ -s "$W/console.log" ] && grep -qE "$MARKER" "$W/console.log"; then
    exit 0
fi
tail -5 "$W/console.log" 2>/dev/null || true
tail -5 "$W/qemu.log" 2>/dev/null || true
exit 1
