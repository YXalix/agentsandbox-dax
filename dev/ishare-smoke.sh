#!/bin/bash
# Boot a guest and exercise EROFS page cache share (CONFIG_EROFS_FS_PAGE_CACHE_SHARE):
# files with an identical fingerprint xattr are grouped onto one anonymous
# shared inode and share its page cache — even across different mounts/images.
#
#   dev/ishare-smoke.sh [kernel Image, default build/kernel/Image]
#
# Requires mkfs.erofs >= v1.9 for `--xattr-inode-digest` (mkfs hashes every
# regular file with sha256 and records "sha256:<32B>" under the configured
# fingerprint xattr, default "erofs.fingerprint.v1", and writes the
# COMPAT_ISHARE_XATTRS feature bit plus its prefix id).  The stock build is
# 1.9.4 (`make erofs`), which has the feature; the guard below only trips if
# someone downgraded the tool.
#
# Three drives from the SAME source files (sget_dev() reuses one superblock
# per fs_type+device, so each role needs its own drive):
#   vda = image with digests, mounted inode_share,domain_id=t1
#   vdb = identical image with digests, also inode_share,domain_id=t1
#   vdc = image without digests, plain mount (control)
#
# Verified via /proc/meminfo Cached deltas after drop_caches:
#   - same-fingerprint files within one mount add ~filesize once (shared);
#   - reading vdb/dup_a after vda/dup_a adds ~0 (cross-image share);
#   - the two plain-mount files add ~2*filesize (no sharing control);
#   - O_DIRECT works on the plain image but is rejected on shared ones.
# No root needed.  Runs under KVM on x86_64 / TCG on aarch64.
set -euo pipefail
P="$(cd "$(dirname "$0")/.." && pwd)"
IMG="${1:-$P/build/kernel/Image}"
MKFS="${EROFS_MKFS:-$P/build/bin/mkfs.erofs}"
. "$P/dev/smoke-env.sh"
smoke_arch_env
smoke_require_file "$IMG" "build the guest kernel: make kernel"
smoke_require_file "$P/build/bin/$QEXE" "build QEMU: make qemu"
smoke_require_file "$MKFS" "build mkfs.erofs: make erofs"
# Guard against a downgraded mkfs.erofs: the stock build is 1.9.4, which has
# the feature.  Skip with a hint instead of failing if it ever disappears.
if ! "$MKFS" --help 2>&1 | grep -q xattr-inode-digest; then
    echo "### SKIP: $MKFS does not support --xattr-inode-digest (need mkfs.erofs >= 1.9)" >&2
    echo "### HINT: make erofs restores the stock 1.9.4 build (sha pinned in scripts/build-erofs.sh)" >&2
    exit 97
fi
D="$(mktemp -d "${SMOKE_DIR:-$P/build}/ishare-smoke.XXXXXX")"
INITRD="$D/initrd.cpio.gz"
R="$D/initrd"
cleanup() { [ -n "${SMOKE_KEEP:-}" ] || rm -rf "$D"; }
trap cleanup EXIT

# ---------------------------------------------------------------- image side
FSIZE_MB=8
SRC="$D/src"
mkdir -p "$SRC"
head -c $((FSIZE_MB * 1024 * 1024)) /dev/urandom > "$SRC/dup_a"
\cp -f "$SRC/dup_a" "$SRC/dup_b"    # identical content, separate inodes
head -c $((FSIZE_MB * 1024 * 1024)) /dev/urandom > "$SRC/unique"

# One shared source tree for all three images so vda/vdb files carry equal
# sha256 fingerprints; vdc is built from the same files without --xattr-inode-digest.
build_image() {  # <img-path> <digest yes|no>
    local img="$1" digest="$2"
    if [ "$digest" = yes ]; then
        "$MKFS" --xattr-inode-digest "$img" "$SRC"
    else
        "$MKFS" "$img" "$SRC"
    fi
}
# Sanity: the digest images must carry the ishare feature bit natively.
check_sb() {
    python3 - "$1" <<'PYEOF'
import struct, sys
with open(sys.argv[1], "rb") as f:
    buf = f.read()
SB = 1024
fc = struct.unpack_from("<I", buf, SB + 8)[0]
assert struct.unpack_from("<I", buf, SB) == (0xE0F5E1E2,), "bad magic"
assert fc & 0x20, f"COMPAT_ISHARE_XATTRS not set: {fc:#x}"
print(f"ishare feature bit present: feature_compat={fc:#x}, "
      f"prefix_id={buf[SB + 105]}")
PYEOF
}
build_image "$D/erofs1.img" yes
build_image "$D/erofs2.img" yes
build_image "$D/erofs3.img" no
check_sb "$D/erofs1.img"

# ---------------------------------------------------------------- guest side
mkdir -p "$R"/{dev,proc,sys,tmp}
smoke_install_busybox "$R"
cat > "$R/init" <<'EOF'
#!/bin/sh
export PATH=/bin
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t devtmpfs devtmpfs /dev
echo "### ISHARE-SMOKE kernel=$(uname -r)"
mkdir -p /m1 /m2 /m3
err=$(mount -t erofs -o ro,inode_share,domain_id=t1 /dev/vda /m1 2>&1)
echo "### MOUNT_v1_SHARE rc=$? $err"
[ -e /m1/dup_a ] || { echo "### MOUNT_v1_FAIL_ABORT"; poweroff -f; exit 0; }
err=$(mount -t erofs -o ro,inode_share,domain_id=t1 /dev/vdb /m2 2>&1)
echo "### MOUNT_v2_SHARE rc=$? $err"
err=$(mount -t erofs -o ro /dev/vdc /m3 2>&1)
echo "### MOUNT_v3_PLAIN rc=$? $err"
echo "### MOUNTS: $(grep erofs /proc/mounts | cut -d' ' -f1,2 | tr '\n' ' ')"

dmesg | grep -q "Turning off inode_share" && echo "### ISHARE_DOWNGRADED_BAD" \
    || echo "### ISHARE_ACTIVE"
dmesg | grep -q "page cache share support in use" && echo "### EXP_MSG_SEEN"

stat -c "### INO %i %s %n" /m1/dup_a /m1/dup_b /m1/unique

cached() { grep "^Cached:" /proc/meminfo | grep -o "[0-9]*"; }
drop() { sync; echo 3 > /proc/sys/vm/drop_caches; }
readf() { for f in "$@"; do dd if="$f" of=/dev/null bs=1M 2>/dev/null; done; }

drop; C0=$(cached); readf /m1/dup_a; C1=$(cached)
echo "### DELTA_1_vda_dup_a          $((C1 - C0)) kB (expect ~8M)"
drop; C0=$(cached); readf /m1/dup_a /m1/dup_b; C2=$(cached)
echo "### DELTA_2_vda_dups           $((C2 - C0)) kB (share: ~8M, noshare: ~16M)"
drop; C0=$(cached); readf /m1/dup_a; C3=$(cached); readf /m2/dup_a; C4=$(cached)
echo "### DELTA_3_vdb_after_vda      $((C4 - C3)) kB (cross-image share: ~0, else ~8M)"
drop; C0=$(cached); readf /m3/dup_a /m3/dup_b; C5=$(cached)
echo "### DELTA_4_plain_mount_dups   $((C5 - C0)) kB (control, no share: ~16M)"

dd if=/m1/dup_a of=/dev/null bs=4k iflag=direct 2>/dev/null \
    && echo "### O_DIRECT_shared_OK(unexpected)" || echo "### O_DIRECT_shared_REJECTED(expected)"
dd if=/m3/dup_a of=/dev/null bs=4k iflag=direct 2>/dev/null \
    && echo "### O_DIRECT_plain_OK(expected)" || echo "### O_DIRECT_plain_REJECTED"
readf /m1/unique
echo "### ISHARE-SMOKE-END"
poweroff -f
sleep 100
EOF
chmod 755 "$R/init"
smoke_pack_initramfs "$R" "$INITRD"

set +e
SHOW_RE='^###|ishare feature bit' "$P/dev/guest-boot.sh" "$D" "$IMG" "$INITRD" \
  "console=$CONSOLE panic=-1" 420 'ISHARE-SMOKE-END' \
  -m 1G \
  -drive file="$D/erofs1.img",format=raw,if=none,id=erofs1 \
  -device virtio-blk-pci,drive=erofs1 \
  -drive file="$D/erofs2.img",format=raw,if=none,id=erofs2 \
  -device virtio-blk-pci,drive=erofs2 \
  -drive file="$D/erofs3.img",format=raw,if=none,id=erofs3 \
  -device virtio-blk-pci,drive=erofs3
rc=$?
set -e
if [ "$rc" -eq 0 ] && grep -q 'ISHARE-SMOKE-END' "$D/console.log" 2>/dev/null; then
    echo "### ISHARE-SMOKE-OK"
    exit 0
fi
echo "### ISHARE-SMOKE-FAIL"
exit "$rc"
