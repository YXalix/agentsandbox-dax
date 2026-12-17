#!/bin/bash
# Pack tools-image/init, tools-image/pivot-init, a static busybox and envd into
# build/initramfs.cpio.gz.  Needs root for the /dev/console node.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
BUSYBOX="${BUSYBOX:-$ROOT/build/dl/busybox/busybox}"
ENVD="${ENVD:-$ROOT/build/bin/envd}"

[ -x "$BUSYBOX" ] || { echo "busybox not found at $BUSYBOX (run scripts/fetch-busybox.sh)" >&2; exit 1; }
[ -x "$ENVD" ] || { echo "envd not found at $ENVD" >&2; exit 1; }

STAGE="$(mktemp -d "$ROOT/build/initramfs.XXXXXX")"
trap 'rm -rf "$STAGE"' EXIT
mkdir -p "$STAGE/bin" "$STAGE/dev" "$STAGE/proc" "$STAGE/sys" "$STAGE/mnt/user" \
         "$STAGE/run" "$STAGE/tmp" "$STAGE/agentenv/bin"
cp "$BUSYBOX" "$STAGE/agentenv/bin/busybox"
cp "$ENVD" "$STAGE/agentenv/envd"
cp "$ROOT/tools-image/init" "$STAGE/init"
cp "$ROOT/tools-image/pivot-init" "$STAGE/agentenv/pivot-init"
chmod 755 "$STAGE/init" "$STAGE/agentenv/pivot-init" "$STAGE/agentenv/envd" "$STAGE/agentenv/bin/busybox"
# Shell utilities for init and for debugging; ash's `read` needs none of them.
for applet in $("$STAGE/agentenv/bin/busybox" --list); do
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
