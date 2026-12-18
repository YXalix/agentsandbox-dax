#!/bin/bash
# SPLIT-mode daxfs with BOTH halves in virtio-pmem (no virtio-blk / ublk disk):
#
#   pmem0 -> region.raw  (super + base metadata + overlay + pcache, rw, per-VM)
#   pmem1 -> backing.img (flat base file data, ro, shared read-only)
#
# The guest mounts with phys=<pmem0>,backing_phys=<pmem1> (patches/kernel/0008).
# Every base-file read on a pcache miss memcpy()s straight out of the second
# pmem mapping, so guest page cache (Cached / nr_file_pages) stays flat even
# after reading tens of MiB through read() and mmap().
#
#   dev/daxfs-backing-pmem-smoke.sh [kernel Image, default build/kernel/Image]
#
# No root needed (no ublk, no mounts — plain QEMU).  Runs under KVM on
# x86_64 / TCG on aarch64, ~2-4 min.
set -euo pipefail
P="$(cd "$(dirname "$0")/.." && pwd)"
IMG="${1:-$P/build/kernel/Image}"
. "$P/dev/smoke-env.sh"
smoke_arch_env
smoke_require_file "$IMG" "build the guest kernel: make kernel"
smoke_require_file "$P/build/bin/$QEXE" "build QEMU: make qemu"
"$P/dev/build-mkdaxfs.sh" >/dev/null
MKDAXFS="$P/build/bin/mkdaxfs"
QEMU_PID=""
D="$(mktemp -d "${SMOKE_DIR:-$P/build}/daxfs-backing-pmem.XXXXXX")"
REGION="$D/region.raw"
BACKING="$D/backing.img"
G="$D/guest"
INITRD="$D/initrd.cpio.gz"

cleanup() {
    [ -n "$QEMU_PID" ] && kill "$QEMU_PID" 2>/dev/null || true
    [ -n "${SMOKE_KEEP:-}" ] || rm -rf "$D"
}
trap cleanup EXIT
fail() {
    echo "### FAIL: $1"
    echo "--- guest console tail ---"
    tail -25 "$G/console.log" 2>/dev/null || true
    exit 1
}

# ---- rootfs source: busybox + 80 MiB of base file data ---------------------
R="$D/src"
mkdir -p "$R"/{etc,proc,sys,dev,tmp,data}
smoke_install_busybox "$R"
echo "backing-pmem-v1" > "$R/etc/marker"
for i in $(seq -w 0 63); do
    head -c 1048576 /dev/urandom > "$R/data/f$i.bin"
done
head -c 16777216 /dev/urandom > "$R/data/big.bin"
(cd "$R" && find data etc -type f | sort | xargs md5sum) > "$D/base-md5.txt"

smoke_cc_static "$P/dev/c/faultfile.c" "$R/faultfile"

cat > "$D/privcow.c" <<'EOF'
#include <sys/mman.h>
#include <sys/stat.h>
#include <fcntl.h>
#include <stdio.h>
#include <string.h>
#include <unistd.h>
int main(void)
{
    char before[64] = {0}, after[64] = {0};
    int fd = open("/etc/marker", O_RDONLY);
    if (fd < 0) { perror("open"); return 1; }
    if (read(fd, before, sizeof(before) - 1) <= 0) { perror("read"); return 1; }
    char *p = mmap(NULL, 4096, PROT_READ | PROT_WRITE, MAP_PRIVATE, fd, 0);
    if (p == MAP_FAILED) { perror("mmap"); return 1; }
    if (memcmp(p, before, strlen(before)) != 0) { fprintf(stderr, "initial mismatch\n"); return 1; }
    p[0] = 'X';
    if (lseek(fd, 0, SEEK_SET) < 0 || read(fd, after, sizeof(after) - 1) <= 0) { perror("reread"); return 1; }
    if (memcmp(before, after, strlen(before)) != 0) { fprintf(stderr, "private COW leaked into file\n"); return 1; }
    if (p[0] != 'X') { fprintf(stderr, "private write lost\n"); return 1; }
    printf("PRIVATE-COW-OK\n");
    return 0;
}
EOF
smoke_cc_static "$D/privcow.c" "$R/privcow"

cat > "$R/init2" <<'EOF'
#!/bin/sh
export PATH=/bin
echo "### INIT2-OK $(cat /etc/marker)"
/privcow || { echo "### PRIV-COW-FAIL"; poweroff -f; exit 0; }

head -c 524288 /.rand > /guest_w.bin
echo "### G-GUESTW $(md5sum /guest_w.bin | cut -d' ' -f1)"
# Snapshot the untouched base files before the COW experiment below rewrites
# data/f00.bin: this is the integrity set compared against the baked md5s.
echo "### BASE-TREE-BEGIN"
md5sum /data/*.bin /etc/marker
echo "### BASE-TREE-END"
# Unaligned partial-page overwrite of a base file: COW must seed the overlay
# page from the direct backing_mem pointer, not a pcache slot.
printf 'DIRECT-BACKING-COW-OK' | dd of=/data/f00.bin bs=1 seek=100 conv=notrunc 2>/dev/null
if [ "$(dd if=/data/f00.bin bs=1 skip=100 count=21 2>/dev/null)" = "DIRECT-BACKING-COW-OK" ]; then
    echo "### G-PARTIAL-COW-OK"
else
    echo "### G-PARTIAL-COW-FAIL"
    poweroff -f
    exit 0
fi
# A tmpfs stacked on a base-image directory (/etc) must survive subsequent
# overlay writes (regression: the removed epoch-driven d_revalidate used to
# drop base dentries and let VFS cover the mount; umount then said EINVAL).
mount -t tmpfs tmpfs /etc || { echo "### G-MOUNTPOINT-FAIL mount"; poweroff -f; exit 0; }
echo in-tmpfs > /etc/mntprobe
grep -q ' /etc tmpfs ' /proc/mounts || { echo "### G-MOUNTPOINT-FAIL covered"; poweroff -f; exit 0; }
[ "$(cat /etc/mntprobe)" = "in-tmpfs" ] || { echo "### G-MOUNTPOINT-FAIL lost"; poweroff -f; exit 0; }
umount /etc || { echo "### G-MOUNTPOINT-FAIL umount"; poweroff -f; exit 0; }
echo "### G-MOUNTPOINT-OK"
mkdir -p /nested.d
head -c 262144 /.rand > /nested.d/nested.bin
echo "### G-NESTED $(md5sum /nested.d/nested.bin | cut -d' ' -f1)"

echo "### SPLIT-TREE-BEGIN"
find . -xdev -type f | grep -v '^\./\.' | sort | xargs md5sum
echo "### SPLIT-TREE-END"
dmesg | grep -E 'daxfs|pmem' | tail -8 | sed 's/^/### DMESG /'
echo "### BACKING-PMEM-SMOKE-END"
poweroff -f
EOF
chmod 755 "$R/init2"

# ---- split image: region (pmem0) + backing (pmem1) --------------------------
truncate -s 256M "$REGION"
"$MKDAXFS" -d "$R" -D "$REGION" -s 268435456 -o "$BACKING" 2>&1 \
    | grep -E 'Split|Overlay|PCache|Base|total|Backing|Error|error' || true
[ -s "$BACKING" ] || fail "mkdaxfs produced no backing file"
# Pad backing.img to 128 MiB (shared FS-DAX vmemmap alignment), like asdax.
BSIZE=$(stat -c %s "$BACKING")
truncate -s $(( (BSIZE + 134217727) / 134217728 * 134217728 )) "$BACKING"
RSIZE=$(stat -c %s "$REGION")
BSIZE=$(stat -c %s "$BACKING")
echo "### region=$RSIZE bytes backing=$BSIZE bytes (base data $(du -sh "$R/data" | cut -f1))"

# ---- guest initramfs: mount split root via phys= + backing_phys= ------------
mkdir -p "$G" "$D/initfs"/{proc,sys,dev,mnt/root}
smoke_install_busybox "$D/initfs"
cat > "$D/initfs/init" <<'EOF'
#!/bin/sh
export PATH=/bin
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t devtmpfs devtmpfs /dev

NS_LIST=$(ls /sys/bus/nd/devices/ 2>/dev/null | grep '^namespace' | sort)
NS=$(echo "$NS_LIST" | head -1)
DNS=$(echo "$NS_LIST" | sed -n 2p)
BASE=$(cat /sys/bus/nd/devices/$NS/resource 2>/dev/null)
RSIZE=$(cat /sys/bus/nd/devices/$NS/size 2>/dev/null)
DBASE=$(cat /sys/bus/nd/devices/$DNS/resource 2>/dev/null)
DSIZE=$(cat /sys/bus/nd/devices/$DNS/size 2>/dev/null)
echo "### PMEM0 $NS base=$BASE size=$RSIZE"
echo "### PMEM1 $DNS base=$DBASE size=$DSIZE"
[ -n "$BASE" ] && [ -n "$DBASE" ] && [ "$NS" != "$DNS" ] || { echo "### NO_2PMEM"; poweroff -f; exit 0; }

mount -n -t daxfs -o "phys=$BASE,size=$RSIZE,backing_phys=$DBASE,backing_size=$DSIZE" none /mnt/root \
    || { echo "### MOUNT_FAIL"; dmesg | tail -10; poweroff -f; exit 0; }
grep -q ' /mnt/root ' /proc/mounts || { echo "### MOUNT_FAIL"; poweroff -f; exit 0; }
echo "### MOUNT_OK backing_phys=$DBASE"
head -c 1048576 /dev/urandom > /mnt/root/.rand

memstat() {
    mf=$(awk '/^MemFree:/{print $2}' /proc/meminfo)
    ca=$(awk '/^Cached:/{print $2}' /proc/meminfo)
    bu=$(awk '/^Buffers:/{print $2}' /proc/meminfo)
    nf=$(awk '/^nr_file_pages /{print $2}' /proc/vmstat)
    echo "### MEM $1 MemFree=${mf}kB Cached=${ca}kB Buffers=${bu}kB nr_file_pages=${nf}"
}

echo 3 > /proc/sys/vm/drop_caches
memstat BEFORE
# Read all 80 MiB of base files via read() (pcache misses -> backing_phys),
# plus a 16 MiB MAP_SHARED mmap fault and binary execs from the split root.
md5sum /mnt/root/data/*.bin > /dev/null || { echo "### READ_FAIL md5sum"; poweroff -f; exit 0; }
cat /mnt/root/data/big.bin > /dev/null || { echo "### READ_FAIL cat"; poweroff -f; exit 0; }
memstat AFTER_READ
/mnt/root/faultfile /mnt/root/data/big.bin || { echo "### READ_FAIL mmap"; poweroff -f; exit 0; }
memstat AFTER_MMAP
/mnt/root/bin/busybox --list > /dev/null || { echo "### READ_FAIL exec"; poweroff -f; exit 0; }

cd /mnt/root
mkdir -p .pivot_old
pivot_root . .pivot_old || { echo "### PIVOT_FAIL"; poweroff -f; exit 0; }
mount --move /.pivot_old/proc /proc || echo "### MOVE-PROC-FAIL"
mount --move /.pivot_old/sys /sys || echo "### MOVE-SYS-FAIL"
mount --move /.pivot_old/dev /dev || echo "### MOVE-DEV-FAIL"
exec /init2
EOF
chmod 755 "$D/initfs/init"
smoke_pack_initramfs "$D/initfs" "$INITRD"

SHOW='^###|^[0-9a-f]{32} |^faulted'
SHOW_RE="$SHOW" "$P/dev/guest-boot.sh" "$G" "$IMG" "$INITRD" \
    "console=$CONSOLE panic=-1" \
    900 'BACKING-PMEM-SMOKE-END' \
    -m 512M,slots=4,maxmem=8G \
    -object "memory-backend-file,id=pmem0,share=on,mem-path=$REGION,size=$RSIZE" \
    -device virtio-pmem-pci,memdev=pmem0,addr=0x2 \
    -object "memory-backend-file,id=pmem1,share=on,readonly=on,mem-path=$BACKING,size=$BSIZE" \
    -device virtio-pmem-pci,memdev=pmem1,addr=0x4 &
QEMU_PID=$!

console_val() { tr -d '\r' < "$G/console.log" | grep "$1" | tail -1 | awk '{print $NF}'; }

smoke_wait_log "$G/console.log" 'INIT2-OK' 300 "$QEMU_PID" || fail "guest never reached init2"
smoke_wait_log "$G/console.log" 'BACKING-PMEM-SMOKE-END' 300 "$QEMU_PID" || fail "guest never finished"
sleep 2
grep -q 'PRIVATE-COW-OK' "$G/console.log" || fail "MAP_PRIVATE writable COW on base file failed or leaked into shared file"
grep -q '### G-PARTIAL-COW-OK' "$G/console.log" || fail "unaligned base-file COW overwrite seeded from backing_mem failed"
grep -q '### G-MOUNTPOINT-OK' "$G/console.log" || fail "tmpfs on base dir /etc was covered or lost across overlay writes"
grep -q '### G-GUESTW' "$G/console.log" || fail "guest overlay write missing"

# ---- base data integrity: baked md5 vs guest-read-back md5 ------------------
# Both sides sorted by path (sort -k2 on the "md5  path" lines); the guest
# dump uses absolute paths, normalize them to the baked layout.
tr -d '\r' < "$G/console.log" | sed -n '/BASE-TREE-BEGIN/,/BASE-TREE-END/p' \
    | grep -E '^[0-9a-f]{32} ' | sed 's|  /|  |' | sort -k2 > "$D/guest-base-md5.txt"
diff -u "$D/base-md5.txt" "$D/guest-base-md5.txt" || fail "base file md5 mismatch (baked vs guest read-back via backing_phys)"
echo "### BASE-MD5-OK $(wc -l < "$D/base-md5.txt") base files identical via backing_phys"

# ---- guest page-cache verdict -----------------------------------------------
# Note: /proc/meminfo "Cached" excludes block-device page cache (bufferram);
# buffered reads of backing=/dev/vda or /dev/pmem1 show up in "Buffers" and
# nr_file_pages.  backing_phys= must keep all three flat.
BEFORE=$(tr -d '\r' < "$G/console.log" | grep '### MEM BEFORE' | tail -1)
AFTER=$(tr -d '\r' < "$G/console.log" | grep '### MEM AFTER_READ' | tail -1)
BC=$(echo "$BEFORE" | sed -n 's/.*Cached=\([0-9]*\)kB.*/\1/p')
AC=$(echo "$AFTER" | sed -n 's/.*Cached=\([0-9]*\)kB.*/\1/p')
BB=$(echo "$BEFORE" | sed -n 's/.*Buffers=\([0-9]*\)kB.*/\1/p')
AB=$(echo "$AFTER" | sed -n 's/.*Buffers=\([0-9]*\)kB.*/\1/p')
BF=$(echo "$BEFORE" | sed -n 's/.*nr_file_pages=\([0-9]*\).*/\1/p')
AF=$(echo "$AFTER" | sed -n 's/.*nr_file_pages=\([0-9]*\).*/\1/p')
BM=$(echo "$BEFORE" | sed -n 's/.*MemFree=\([0-9]*\)kB.*/\1/p')
AM=$(echo "$AFTER" | sed -n 's/.*MemFree=\([0-9]*\)kB.*/\1/p')
DELTA=$((AC - BC))
BDELTA=$((AB - BB))
MDROP=$((BM - AM))
echo "### PAGE-CACHE before=[${BEFORE#### MEM BEFORE }] after=[${AFTER#### MEM AFTER_READ }]"
echo "### PAGE-CACHE delta Cached=${DELTA}kB Buffers=${BDELTA}kB nr_file_pages=$((AF - BF)) MemFree_drop=${MDROP}kB after reading 80 MiB via read()+mmap()"
[ "$DELTA" -lt 8192 ] || fail "guest Cached grew by ${DELTA}kB (expected < 8192kB)"
[ "$BDELTA" -lt 1024 ] || fail "guest Buffers grew by ${BDELTA}kB (expected < 1024kB)"
[ $((AF - BF)) -lt 2048 ] || fail "guest nr_file_pages grew by $((AF - BF)) (expected < 2048)"
# MAP_SHARED read faults on backing_phys= insert pmem1 PFNs directly instead
# of allocating 16 MiB of per-guest daxfs_fault_copy pages.
[ "$MDROP" -lt 4096 ] || fail "guest MemFree dropped by ${MDROP}kB (expected < 4096kB with direct PFN mmap)"

echo "### DAXFS-BACKING-PMEM-SMOKE-OK"
