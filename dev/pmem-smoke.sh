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
# patches/kernel/0005 to see the classic-vmemmap baseline.
set -euo pipefail
P="$(cd "$(dirname "$0")/.." && pwd)"
IMG="${1:-$P/build/kernel/Image}"
. "$P/dev/smoke-env.sh"
smoke_arch_env
smoke_require_file "$IMG" "build the guest kernel: make kernel"
smoke_require_file "$P/build/bin/$QEXE" "build QEMU: make qemu"
D="$(mktemp -d "${SMOKE_DIR:-$P/build}/pmem-smoke.XXXXXX")"
INITRD="$D/initrd.cpio.gz"
R="$D/initrd"
cleanup() { [ -n "${SMOKE_KEEP:-}" ] || rm -rf "$D"; }
trap cleanup EXIT

# Small static helper: mmap a file and touch every page so the faults go
# through the FS-DAX fault path (block IO would not materialize vmemmap).
smoke_cc_static "$P/dev/c/faultfile.c" "$D/faultfile"

# Guest root: BusyBox plus a PID 1 that runs the measurement sequence.
mkdir -p "$R"/{dev,proc,sys,tmp,pm}
smoke_install_busybox "$R" sh mount mke2fs mkdir grep cat ls head tail dd cp cmp \
    md5sum sync poweroff dmesg uname seq sleep free cut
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
smoke_pack_initramfs "$R" "$INITRD"

truncate -s 2G "$D/pmem.raw"
set +e
SHOW_RE='^###|^m[0-9] ' "$P/dev/guest-boot.sh" "$D" "$IMG" "$INITRD" \
  "console=$CONSOLE panic=-1" 420 'PMEM-SMOKE-END' \
  -m 1G,slots=4,maxmem=8G \
  -object memory-backend-file,id=pmem0,share=on,mem-path="$D/pmem.raw",size=2G \
  -device virtio-pmem-pci,memdev=pmem0
rc=$?
set -e
if [ "$rc" -eq 0 ]; then
    echo "### PMEM-SMOKE-OK"
    exit 0
fi
echo "### PMEM-SMOKE-FAIL"
exit "$rc"
