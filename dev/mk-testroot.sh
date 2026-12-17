#!/bin/bash
# Build a small rootfs for exercising asdax without docker: BusyBox with every
# applet linked, a /bin/sh-backed bash entry for the E2B SDK, the accounts
# envd cares about, and a PID 1 that stays alive.
#
#   dev/mk-testroot.sh [target-dir]
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
TARGET="${1:-$ROOT/build/testroot}"
case "${ASDAX_GUEST_ARCH:-$(uname -m)}" in
    x86_64) BUSYBOX="$ROOT/build/dl/busybox/busybox-amd64" ;;
    aarch64 | arm64) BUSYBOX="$ROOT/build/dl/busybox/busybox-arm64" ;;
    *) echo "unsupported guest arch" >&2; exit 1 ;;
esac

rm -rf "$TARGET"
mkdir -p "$TARGET"/{bin,sbin,usr/bin,usr/sbin,etc,home/user,root,tmp,var/tmp,var/log/agentenv,proc,dev,sys,run}
cp "$BUSYBOX" "$TARGET/bin/busybox"
chmod 755 "$TARGET/bin/busybox"
for applet in $("$BUSYBOX" --list); do
    ln -sf busybox "$TARGET/bin/$applet"
done
cat > "$TARGET/bin/bash" <<'BASH'
#!/bin/sh
exec /bin/sh "$@"
BASH
chmod 755 "$TARGET/bin/bash"
ln -sf ../bin/busybox "$TARGET/sbin/init"
chmod 1777 "$TARGET/tmp" "$TARGET/var/tmp"

cat > "$TARGET/etc/passwd" <<'PASSWD'
root:x:0:0:root:/root:/bin/sh
user:x:1000:1000:user:/home/user:/bin/sh
PASSWD
cat > "$TARGET/etc/group" <<'GROUP'
root:x:0:
user:x:1000:
GROUP
printf 'NAME="asdax-testroot"\nID=busybox\n' > "$TARGET/etc/os-release"
printf '127.0.0.1 localhost\n::1 localhost\n' > "$TARGET/etc/hosts"
echo "testroot-v1" > "$TARGET/etc/marker"

cat > "$TARGET/init" <<'INIT'
#!/bin/sh
# PID 1 of the sandbox: the image's own init in a real template.
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
echo "### TESTROOT INIT: $(grep ' / ' /proc/mounts | cut -d' ' -f1,3) marker=$(cat /etc/marker)"
while :; do sleep 3600 & wait $!; done
INIT
chmod 755 "$TARGET/init"
echo "test rootfs ready in $TARGET ($(du -sh "$TARGET" | cut -f1))"
