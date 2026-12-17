#!/bin/bash
# Two-way read/write consistency between the host and one guest on the SAME
# daxfs region, in the writable EMPTY mode (super + overlay, no base image):
#
#   - guest: virtio-pmem exposes the region as guest memory; the in-tree
#     DAXFS (patches/kernel/0006) mounts it by guest-physical address.
#   - host:  dev/host-daxfs-module.sh builds the out-of-tree module with the
#     path= mount source (patches/host-daxfs/0001), which vmaps the same
#     backing file's page-cache pages, so the host kernel aliases the very
#     DRAM the guest sees — one coherence domain, the CAS overlay protocol's
#     validated configuration.
#
#   dev/daxfs-rw-smoke.sh [kernel Image, default build/kernel/Image]
#
# Both sides drive a file-based handshake (marker files .s1..\.s9 in the
# shared namespace, itself a cross-side visibility test) through interleaved
# write / overwrite / delete / mmap-write / mkdir / concurrent-insert steps,
# each side md5-verifying what the other wrote.  It ends with a full-tree
# md5 comparison: the guest prints its tree to the console, the host diffs
# it against its own listing.  Runs under TCG (~3-5 min).
set -euo pipefail
P="$(cd "$(dirname "$0")/.." && pwd)"
IMG="${1:-$P/build/kernel/Image}"
MKDAXFS="$P/build/host-daxfs-module/tools/mkdaxfs"
BUSYBOX="$P/build/dl/busybox/busybox"
D="$(mktemp -d "${SMOKE_DIR:-$P/build}/daxfs-rw-smoke.XXXXXX")"
REGION="$D/region.raw"
HOSTMNT="$D/hostmnt"
G="$D/guest"
INITRD="$D/initrd.cpio.gz"
QEMU_PID=""
RESULT=0
cleanup() {
    [ -n "$QEMU_PID" ] && kill "$QEMU_PID" 2>/dev/null || true
    umount "$HOSTMNT" 2>/dev/null || true
    "$P/dev/host-daxfs-module.sh" unload >/dev/null 2>&1 || true
    [ -n "${DAXFS_KEEP:-}" ] || rm -rf "$D"
}
trap cleanup EXIT
fail() { # message
    echo "### FAIL: $1"
    echo "--- guest console tail ---"
    tail -15 "$G/console.log" 2>/dev/null || true
    echo "--- hostmnt ---"
    ls -laR "$HOSTMNT" 2>/dev/null | head -30 || true
    exit 1
}

# --- host module: build + load, then mount the region by path ---
"$P/dev/host-daxfs-module.sh" load

# --- empty-mode writable region, padded to 2 MiB like the pmem templates ---
"$MKDAXFS" --empty -o "$REGION" -s 128M >/dev/null
pad2mib() { truncate -s "$(( ($1 + 2097151) / 2097152 * 2097152 ))" "$2"; }
pad2mib "$(stat -c %s "$REGION")" "$REGION"
REGSIZE=$(stat -c %s "$REGION")
SIZE_HEX=$(printf '0x%x' "$REGSIZE")
echo "### region $REGION ($REGSIZE bytes)"
mkdir -p "$HOSTMNT"
mount -t daxfs -o "path=$REGION" none "$HOSTMNT"
grep -q " $HOSTMNT daxfs " /proc/mounts || fail "host mount"
echo "### HOST-MOUNT-OK $(grep " $HOSTMNT " /proc/mounts | cut -d' ' -f1,3,6)"

# --- guest rootfs: full-applet testroot + mmap-write helper + our init ---
"$P/dev/mk-testroot.sh" "$D/rootfs" >/dev/null
R="$D/rootfs"
mkdir -p "$R/mnt/lower"
cat > "$D/mmapwrite.c" <<'EOF'
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <fcntl.h>
#include <unistd.h>
#include <sys/mman.h>
/* mmapwrite <path> <size>: create the file, fill every page through a
 * MAP_SHARED writable mapping (the mmap write fault path), verify the
 * readback, so the guest side also exercises daxfs mmap stores. */
int main(int argc, char **argv)
{
	int fd;
	size_t size, off;
	unsigned char expect;
	char *p;

	if (argc < 3) return 2;
	size = strtoul(argv[2], NULL, 0);
	fd = open(argv[1], O_RDWR | O_CREAT | O_TRUNC, 0644);
	if (fd < 0) { perror("open"); return 1; }
	if (ftruncate(fd, size) < 0) { perror("ftruncate"); return 1; }
	p = mmap(NULL, size, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
	if (p == MAP_FAILED) { perror("mmap"); return 1; }
	for (off = 0; off < size; off += 4096)
		memset(p + off, (int)((off / 4096) & 0xff), 4096);
	msync(p, size, MS_SYNC);
	for (off = 0; off < size; off += 4096) {
		expect = (unsigned char)((off / 4096) & 0xff);
		if ((unsigned char)p[off] != expect) {
			fprintf(stderr, "readback mismatch at %zu\n", off);
			return 1;
		}
	}
	munmap(p, size);
	close(fd);
	printf("mmapwrite ok %zu\n", size);
	return 0;
}
EOF
gcc -static -O2 -o "$R/mmapwrite" "$D/mmapwrite.c"

cat > "$R/init" <<'EOF'
#!/bin/sh
export PATH=/bin
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t devtmpfs devtmpfs /dev

# The virtio-pmem region shows up as namespace0.0 (not "pmem"); its sysfs
# resource/size give the guest-physical base and size for the mount.
NS=$(ls /sys/bus/nd/devices/ 2>/dev/null | grep '^namespace' | head -1)
BASE=$(cat /sys/bus/nd/devices/$NS/resource 2>/dev/null)
RSIZE=$(cat /sys/bus/nd/devices/$NS/size 2>/dev/null)
echo "### pmem base $BASE size $RSIZE"
[ -n "$BASE" ] || { echo "### NO_PMEM"; poweroff -f; exit 0; }
mount -n -t daxfs -o "phys=$BASE,size=$RSIZE" none /mnt/lower
grep -q ' /mnt/lower ' /proc/mounts || { echo "### MOUNT_FAIL"; dmesg | tail -8; poweroff -f; exit 0; }
echo "### MOUNT_OK $(grep ' /mnt/lower ' /proc/mounts | cut -d' ' -f1,3)"
echo "### mode $(grep ' /mnt/lower ' /proc/mounts | cut -d' ' -f6)"

# No remount tricks here on purpose: cross-side visibility must come from
# daxfs_d_revalidate (patches/kernel/0007) revalidating the private dcache
# against the shared overlay on every hit.  This waitf is the regression.
cd /mnt/lower

waitf() { # marker timeout_s
    n=0
    while [ ! -e "$1" ]; do
        sleep 1
        n=$((n + 1))
        [ "$n" -ge "$2" ] && { echo "### G-TIMEOUT $1"; poweroff -f; exit 0; }
    done
}
md5() { md5sum "$1" | cut -d' ' -f1; }

# s1: host wrote seed.bin before we booted
waitf .s1 600
echo "### G-STEP1 seed $(md5 seed.bin)"

# s2: guest writes guest_a.bin
head -c 2097152 /dev/urandom > guest_a.bin
echo "### G-STEP2 guest_a $(md5 guest_a.bin)"
touch .s2

# s3: host overwrote seed.bin and wrote host_b.bin
waitf .s3 300
echo "### G-S3-SEEN"
echo "### G-STEP3 seed2 $(md5 seed.bin)"
echo "### G-STEP3b host_b $(md5 host_b.bin)"

# s4: guest deletes its own file and writes guest_c.bin through mmap stores
rm -f guest_a.bin
/mmapwrite guest_c.bin 1048576 || { echo "### G-MMAPWRITE-FAIL"; poweroff -f; exit 0; }
echo "### G-STEP4 guest_c $(md5 guest_c.bin)"
touch .s4

# s5: host wrote host_del.bin; guest deletes it and builds a nested tree
waitf .s5 300
rm -f host_del.bin
mkdir -p nested.d
head -c 524288 /dev/urandom > nested.d/nested.bin
echo "### G-STEP6 nested $(md5 nested.d/nested.bin)"
touch .s6

# s7: concurrent overlay inserts, both sides writing the same directory
waitf .s7 300
for i in 0 1 2 3 4 5 6 7; do
    head -c 262144 /dev/urandom > conc/g$i.bin
done
echo "### G-STEP8 conc-done"
touch .s8
waitf .s9 300

# full-tree listing: hidden handshake files excluded; the host diffs this
echo "### G-TREE-BEGIN"
find . -type f | grep -v '^\./\.' | sort | xargs md5sum
echo "### G-TREE-END"

# data lives in the shared region, so unmounting must not disturb the host
cd /
umount /mnt/lower && echo "### G-UMOUNT-OK" || echo "### G-UMOUNT-FAIL"
echo "### SMOKE-END"
poweroff -f
EOF
chmod 755 "$R/init"
(cd "$R" && find . | cpio -o -H newc --quiet | gzip > "$INITRD")

# --- boot the guest against the region (writable: no readonly=on) ---
mkdir -p "$G"
SHOW='^###|^[0-9a-f]{32} |^mmapwrite'
SHOW_RE="$SHOW" "$P/dev/guest-boot.sh" "$G" "$IMG" "$INITRD" \
    "console=ttyAMA0 panic=-1 aenv_role=g" \
    1800 'SMOKE-END' \
    -m 512M,slots=4,maxmem=8G \
    -object "memory-backend-file,id=pmem0,share=on,mem-path=$REGION,size=$REGSIZE" \
    -device virtio-pmem-pci,memdev=pmem0 \
    -monitor "unix:$D/mon.sock,server,nowait" >"$G/boot.log" 2>&1 &
QEMU_PID=$!

wait_log() { # pattern timeout_s
    local waited=0
    while ! grep -q "$1" "$G/console.log" 2>/dev/null; do
        [ "$waited" -ge "$2" ] && return 1
        sleep 2; waited=$((waited + 2))
    done
    return 0
}

# --- step 1+2: host seed -> guest; guest guest_a.bin -> host ---------------
head -c 4M /dev/urandom > "$HOSTMNT/seed.bin"
SEED1=$(md5sum "$HOSTMNT/seed.bin" | cut -d' ' -f1)
touch "$HOSTMNT/.s1"
echo "### H-STEP1 wrote seed.bin $SEED1"

wait_log 'G-STEP2' 300 || fail "guest never reached step 2"
sleep 2   # let the step-2 line fully flush before reading hashes
GOT=$(tr -d '\r' < "$G/console.log" | grep '### G-STEP1 seed' | awk '{print $4}')
[ "$GOT" = "$SEED1" ] || fail "guest read of host seed.bin ($GOT != $SEED1)"
G_A=$(tr -d '\r' < "$G/console.log" | grep '### G-STEP2 guest_a' | awk '{print $4}')
H_A=$(md5sum "$HOSTMNT/guest_a.bin" | cut -d' ' -f1)
[ "$G_A" = "$H_A" ] || fail "host read of guest guest_a.bin ($H_A != $G_A)"
echo "### STEP1-2-OK seed.bin and guest_a.bin cross-read consistent"

# --- step 3+4: host overwrites seed + writes host_b; guest verifies, then
# deletes its own file and writes guest_c via mmap -------------------------
head -c 64K /dev/urandom > "$HOSTMNT/seed.bin"
SEED2=$(md5sum "$HOSTMNT/seed.bin" | cut -d' ' -f1)
head -c 1M /dev/urandom > "$HOSTMNT/host_b.bin"
H_B=$(md5sum "$HOSTMNT/host_b.bin" | cut -d' ' -f1)
touch "$HOSTMNT/.s3"
echo "### H-STEP3 overwrote seed.bin $SEED2, wrote host_b.bin $H_B"

wait_log 'G-STEP4' 300 || fail "guest never reached step 4"
sleep 2
GOT=$(tr -d '\r' < "$G/console.log" | grep '### G-STEP3 seed2' | awk '{print $4}')
[ "$GOT" = "$SEED2" ] || fail "guest saw stale seed.bin after overwrite ($GOT != $SEED2)"
GOT=$(tr -d '\r' < "$G/console.log" | grep '### G-STEP3b host_b' | awk '{print $4}')
[ "$GOT" = "$H_B" ] || fail "guest read of host_b.bin ($GOT != $H_B)"
[ ! -e "$HOSTMNT/guest_a.bin" ] || fail "guest_a.bin still visible to host after guest rm"
G_C=$(tr -d '\r' < "$G/console.log" | grep '### G-STEP4 guest_c' | awk '{print $4}')
H_C=$(md5sum "$HOSTMNT/guest_c.bin" | cut -d' ' -f1)
[ "$G_C" = "$H_C" ] || fail "host read of mmap-written guest_c.bin ($H_C != $G_C)"
echo "### STEP3-4-OK overwrite+delete+mmap-write consistent"

# --- step 5+6: host writes host_del; guest deletes it, builds nested dir ---
head -c 256K /dev/urandom > "$HOSTMNT/host_del.bin"
touch "$HOSTMNT/.s5"

wait_log 'G-STEP6' 300 || fail "guest never reached step 6"
sleep 2
[ ! -e "$HOSTMNT/host_del.bin" ] || fail "host_del.bin still visible to host after guest rm"
G_N=$(tr -d '\r' < "$G/console.log" | grep '### G-STEP6 nested' | awk '{print $4}')
H_N=$(md5sum "$HOSTMNT/nested.d/nested.bin" | cut -d' ' -f1)
[ "$G_N" = "$H_N" ] || fail "host read of guest nested.bin ($H_N != $G_N)"
echo "### STEP5-6-OK cross-delete+mkdir consistent"

# --- step 7-9: concurrent inserts into the same directory ------------------
mkdir -p "$HOSTMNT/conc"
touch "$HOSTMNT/.s7"
for i in 0 1 2 3 4 5 6 7; do
    head -c 262144 /dev/urandom > "$HOSTMNT/conc/h$i.bin"
done
wait_log 'G-STEP8' 300 || fail "guest never finished concurrent writes"
GOT=$(tr -d '\r' < "$G/console.log" | grep -c '### G-STEP8 conc-done')
[ "$GOT" -ge 1 ] || fail "no conc-done marker"
touch "$HOSTMNT/.s9"
N_CONC=$(ls "$HOSTMNT/conc" | wc -l)
[ "$N_CONC" -eq 16 ] || fail "concurrent phase lost files: $N_CONC/16 present"
echo "### STEP7-9-OK concurrent inserts: 16 files survive, no lost updates"

# --- final: full-tree md5 comparison ---------------------------------------
wait_log 'SMOKE-END' 300 || fail "guest never reached SMOKE-END"
grep -q 'G-UMOUNT-OK' "$G/console.log" || fail "guest umount failed"
(cd "$HOSTMNT" && find . -type f | grep -v '^\./\.' | sort | xargs md5sum) \
    | tr -d '\r' | sort > "$D/host-tree.txt"
tr -d '\r' < "$G/console.log" \
    | sed -n '/G-TREE-BEGIN/,/G-TREE-END/p' | grep -E '^[0-9a-f]{32} ' \
    | sort > "$D/guest-tree.txt"
if diff -u "$D/guest-tree.txt" "$D/host-tree.txt" >"$D/tree.diff"; then
    echo "### TREE-MATCH $(wc -l < "$D/host-tree.txt") files identical on both sides"
else
    echo "### TREE-DIFF:"
    head -20 "$D/tree.diff"
    fail "guest and host trees differ"
fi

echo "### DAXFS-RW-SMOKE-OK"
