#!/bin/bash
# Boot a guest with a 2G virtio-pmem device and measure the FS-DAX shared
# vmemmap optimization: MemFree right after the pmem driver registers the
# device, after mkfs, and after faulting 256 MiB through the DAX fault path.
#
#   dev/pmem-smoke.sh [kernel Image, default build/kernel/Image]
#
# Requires the host compiler (for the mmap-fault helper) and the repo's
# QEMU build; the guest arch/accel follow dev/guest-boot.sh (KVM on x86_64
# hosts, TCG on aarch64).  Compare against a kernel built without
# patches/kernel/0006 to see the classic-vmemmap baseline.
set -euo pipefail
P="$(cd "$(dirname "$0")/.." && pwd)"
IMG="${1:-$P/build/kernel/Image}"
D="$(mktemp -d "${SMOKE_DIR:-$P/build}/pmem-smoke.XXXXXX")"
INITRD="$D/initrd.cpio.gz"
R="$D/initrd"
cleanup() { [ -n "${KEEP_SMOKE:-}" ] || rm -rf "$D"; }
trap cleanup EXIT
case "${ASDAX_GUEST_ARCH:-$(uname -m)}" in
    x86_64) BUSYBOX="$P/build/dl/busybox/busybox-amd64"; CONSOLE=ttyS0 ;;
    aarch64|arm64) BUSYBOX="$P/build/dl/busybox/busybox-arm64"; CONSOLE=ttyAMA0 ;;
    *) echo "unsupported guest arch" >&2; exit 1 ;;
esac

# Small static helper: mmap a file and touch every page so the faults go
# through the FS-DAX fault path (block IO would not materialize vmemmap).
cat > "$D/faultfile.c" <<'EOF'
#include <stdio.h>
#include <fcntl.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>
int main(int argc, char **argv)
{
	int fd;
	struct stat st;
	size_t len, off;
	char *p;
	unsigned long sum = 0;
	if (argc < 2) return 2;
	fd = open(argv[1], O_RDONLY);
	if (fd < 0) { perror("open"); return 1; }
	if (fstat(fd, &st) < 0) { perror("fstat"); return 1; }
	len = (size_t)st.st_size;
	p = mmap(NULL, len, PROT_READ, MAP_SHARED, fd, 0);
	if (p == MAP_FAILED) { perror("mmap"); return 1; }
	for (off = 0; off < len; off += 4096) sum += (unsigned char)p[off];
	munmap(p, len); close(fd);
	printf("faulted %zu bytes, sum=%lu\n", len, sum);
	return 0;
}
EOF
gcc -static -O2 -o "$D/faultfile" "$D/faultfile.c"

# Guest root: BusyBox plus a PID 1 that runs the measurement sequence.
mkdir -p "$R"/{bin,dev,proc,sys,tmp,pm}
cp "$BUSYBOX" "$R/bin/busybox"
for applet in sh mount mke2fs mkdir grep cat ls head tail dd cp cmp \
               md5sum sync poweroff dmesg uname seq sleep free cut; do
    ln -sf busybox "$R/bin/$applet"
done
cp "$D/faultfile" "$R/faultfile"
cat > "$R/init" <<'EOF'
#!/bin/sh
export PATH=/bin
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t devtmpfs devtmpfs /dev
echo "### PMEM-SMOKE kernel=$(uname -r)"
dmesg | grep -E 'pmem|namespace' | head -6
mem() { grep MemFree /proc/meminfo; }
mem > /m0
ls -l /dev/pmem0
mke2fs -F -b 4096 /dev/pmem0 && echo "### MKFS_OK"
mem > /m1
mkdir -p /pm
mount -t ext2 -o dax /dev/pmem0 /pm && echo "### MOUNT_DAX_OK" || {
    echo "### MOUNT_DAX_FAIL"; poweroff -f; exit 0; }
echo pmem-dax-works > /pm/hello.txt && echo "### WRITE_OK: $(cat /pm/hello.txt)"
dd if=/dev/zero of=/pm/big.bin bs=1M count=256 2>/dev/null
md5sum /pm/big.bin
# Reclaim the block-device page cache so MemFree tracks kernel allocations
# (mkfs/dd leave reclaimable cache that masks the vmemmap deltas otherwise).
sync; echo 3 > /proc/sys/vm/drop_caches
mem > /m2
echo "### faulting 256M through fs-dax fault path"
/faultfile /pm/big.bin
sync; echo 3 > /proc/sys/vm/drop_caches
mem > /m3
echo "### RESULTS"
echo "m0 $(cat /m0)"
echo "m1 $(cat /m1)"
echo "m2 $(cat /m2)"
echo "m3 $(cat /m3)"
echo "### PMEM-SMOKE-END"
poweroff -f
sleep 100
EOF
chmod 755 "$R/init"
(cd "$R" && find . | cpio -o -H newc --quiet | gzip > "$INITRD")

truncate -s 2G "$D/pmem.raw"
set +e
SHOW_RE='^###|^m[0-9] ' "$P/dev/guest-boot.sh" "$D" "$IMG" "$INITRD" \
  "console=$CONSOLE panic=-1" 420 'PMEM-SMOKE-END' \
  -m 1G,slots=4,maxmem=8G \
  -object memory-backend-file,id=pmem0,share=on,mem-path="$D/pmem.raw",size=2G \
  -device virtio-pmem-pci,memdev=pmem0
