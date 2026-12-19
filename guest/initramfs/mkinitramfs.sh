#!/bin/bash
# Pack the guest boot files (guest/initramfs/init and pivot-init), a static
# busybox, envd and the guest agent into build/initramfs.cpio.gz.  Needs root
# for the /dev/console node, or fakeroot.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
HERE="$ROOT/guest/initramfs"
GUEST_ARCH="${ASDAX_GUEST_ARCH:-$(uname -m)}"
case "$GUEST_ARCH" in
    x86_64) BUSYBOX_ARCH=amd64; GATE_TTY=/dev/ttyS1 ;;
    aarch64|arm64) BUSYBOX_ARCH=arm64; GATE_TTY=/dev/ttyAMA1 ;;
    *) echo "unsupported guest arch: $GUEST_ARCH" >&2; exit 1 ;;
esac
BUSYBOX="${BUSYBOX:-$ROOT/build/dl/busybox/busybox-$BUSYBOX_ARCH}"
ENVD="${ENVD:-$ROOT/build/bin/envd-$BUSYBOX_ARCH}"
AGENT="${AGENT:-$ROOT/build/bin/agent-$BUSYBOX_ARCH}"

[ -x "$BUSYBOX" ] || { echo "busybox not found at $BUSYBOX (run make busybox)" >&2; exit 1; }
[ -x "$ENVD" ] || { echo "envd not found at $ENVD (run make envd)" >&2; exit 1; }
[ -x "$AGENT" ] || { echo "agent not found at $AGENT (run make agent)" >&2; exit 1; }

STAGE="$(mktemp -d "$ROOT/build/initramfs.XXXXXX")"
trap 'rm -rf "$STAGE"' EXIT
mkdir -p "$STAGE/bin" "$STAGE/dev" "$STAGE/proc" "$STAGE/sys" "$STAGE/mnt/user" \
         "$STAGE/run" "$STAGE/tmp" "$STAGE/agentenv/bin"
cp "$BUSYBOX" "$STAGE/agentenv/bin/busybox"
cp "$ENVD" "$STAGE/agentenv/envd"
cp "$AGENT" "$STAGE/agentenv/agent"
# The template gate blocks on the second serial port; its guest device name
# follows the machine type (ttyS1 on pc, ttyAMA1 on arm virt).
printf '%s\n' "$GATE_TTY" > "$STAGE/agentenv/gate-tty"
cp "$HERE/init" "$STAGE/init"
cp "$HERE/pivot-init" "$STAGE/agentenv/pivot-init"
chmod 755 "$STAGE/init" "$STAGE/agentenv/pivot-init" "$STAGE/agentenv/envd" \
    "$STAGE/agentenv/agent" "$STAGE/agentenv/bin/busybox"
# Shell utilities for init and for debugging; ash's `read` needs none of them.
if applets="$("$STAGE/agentenv/bin/busybox" --list 2>/dev/null)"; then
    :
else
    applets="$(python3 -I - "$STAGE/agentenv/bin/busybox" <<'PY'
import sys

data = open(sys.argv[1], "rb").read()
start = data.find(b"\x00[\x00[[\x00acpid\x00")
end = data.find(b"\x00\x00", start + 1) if start >= 0 else -1
if start < 0 or end < 0:
    sys.exit("cannot run busybox and failed to locate its applet_names table")
names = [n.decode("ascii") for n in data[start + 1:end + 1].split(b"\x00") if n]
if not names or names != sorted(names):
    sys.exit("busybox applet_names table is corrupt")
print("\n".join(names))
PY
)"
fi
for applet in $applets; do
    [ -e "$STAGE/bin/$applet" ] || ln -s ../agentenv/bin/busybox "$STAGE/bin/$applet"
done
rm -f "$STAGE/bin/sh"; ln -s ../agentenv/bin/busybox "$STAGE/bin/sh"

if [ "$(id -u)" -eq 0 ]; then
    mknod -m 600 "$STAGE/dev/console" c 5 1
    (cd "$STAGE" && find . | LC_ALL=C sort | cpio -o -H newc --quiet | gzip -9) > "$ROOT/build/initramfs.cpio.gz"
elif command -v fakeroot >/dev/null 2>&1; then
    STAGE="$STAGE" ROOT="$ROOT" fakeroot bash -c '
        mknod -m 600 "$STAGE/dev/console" c 5 1
        (cd "$STAGE" && find . | LC_ALL=C sort | cpio -o -H newc --quiet | gzip -9) > "$ROOT/build/initramfs.cpio.gz"
    '
else
    echo "mkinitramfs.sh needs root (for /dev/console mknod) or fakeroot" >&2
    exit 1
fi
ls -la "$ROOT/build/initramfs.cpio.gz"
