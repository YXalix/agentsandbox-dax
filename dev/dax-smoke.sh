#!/bin/bash
# Boot the test initramfs with an ext4 virtiofs lower and a ublk ext4 upper.
#   dev/dax-smoke.sh [dax|nodax] [window size, default 2G]
# ACCEL picks the accelerator (tcg by default; kvm needs /dev/kvm), TIMEOUT the
# boot deadline in seconds, and SMOKE_DIR a directory for the images, logs and
# sockets instead of build/.
set -euo pipefail
MODE="${1:-dax}"
WINDOW="${2:-2G}"
ACCEL="${ACCEL:-tcg}"
TIMEOUT="${TIMEOUT:-120}"
P="$(cd "$(dirname "$0")/.." && pwd)"
D="$(mktemp -d "${SMOKE_DIR:-$P/build}/smoke.XXXXXX")"
VFSD="$P/target/debug/virtiofsd"
UBLK="${UBLK:-/usr/local/sbin/ublk}"
ROOTFS="${ROOTFS:-$P/build/testroot}"
INITRD="${INITRD:-$P/build/initramfs.cpio.gz}"
VFSD_PID=""
UPPER_ID=""

cleanup() {
    if [ -n "$VFSD_PID" ]; then
        kill "$VFSD_PID" 2>/dev/null || true
        wait "$VFSD_PID" 2>/dev/null || true
    fi
    if [ -n "$UPPER_ID" ]; then
        "$UBLK" del -n "$UPPER_ID" >/dev/null 2>&1 || true
    fi
    umount "$D/lower" 2>/dev/null || true
}
trap cleanup EXIT

ROOTFS_KIB="$(du -sk --apparent-size "$ROOTFS" | cut -f1)"
truncate -s "$((ROOTFS_KIB + ROOTFS_KIB / 5 + 131072))K" "$D/rootfs.ext4"
mke2fs -q -F -t ext4 -d "$ROOTFS" "$D/rootfs.ext4"
mkdir -p "$D/lower"
mount -t ext4 -o loop,rw,noatime "$D/rootfs.ext4" "$D/lower"
truncate -s 1G "$D/upper.ext4"
mke2fs -q -F -t ext4 "$D/upper.ext4"
ADD="$("$UBLK" add -t loop -f "$D/upper.ext4")"
[[ "$ADD" =~ dev\ id\ ([0-9]+): ]]
UPPER_ID="${BASH_REMATCH[1]}"

GUEST_APPEND=""
[ "$MODE" = nodax ] && GUEST_APPEND="aenv_dax=0"
VFSD_ARGS=(--socket-path "$D/vfsd.sock" --shared-dir "$D/lower")
QEMU_ARGS=()
if [ "$MODE" = dax ]; then
    VFSD_ARGS+=(--dax-window-size "$WINDOW")
    QEMU_ARGS+=(,cache-size="$WINDOW")
fi
"$VFSD" "${VFSD_ARGS[@]}" >"$D/vfsd.log" 2>&1 &
VFSD_PID=$!
for _ in $(seq 100); do [ -S "$D/vfsd.sock" ] && break; sleep 0.1; done

# A kernel panic with -no-reboot also makes QEMU exit 0, so success is
# decided by the TESTROOT INIT marker inside guest-boot.sh.
set +e
"$P/dev/guest-boot.sh" "$D" "$P/build/kernel/Image" "$INITRD" \
  "console=ttyAMA0 reboot=k panic=-1 ip=dhcp ${GUEST_APPEND:-}" "$TIMEOUT" \
  'TESTROOT INIT' \
  -m 1G \
  -object memory-backend-memfd,id=mem,size=1G,share=on -machine memory-backend=mem \
  -netdev user,id=n0 -device virtio-net-pci,netdev=n0 \
  -chardev socket,id=char0,path="$D/vfsd.sock" \
  -device "vhost-user-fs-pci,chardev=char0,tag=rootfs,addr=0x2${QEMU_ARGS[*]}" \
  -drive "file=/dev/ublkb$UPPER_ID,if=none,id=upper,format=raw,cache=none" \
  -device virtio-blk-pci,drive=upper,addr=0x3
STATUS=$?
set -e
echo "--- qemu stderr ---"; tail -5 "$D/qemu.log"
echo "--- virtiofsd log ---"; tail -8 "$D/vfsd.log"
exit "$STATUS"
