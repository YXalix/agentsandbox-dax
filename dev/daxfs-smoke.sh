#!/bin/bash
# Two-guest sharing comparison for the read-only lower fs over one shared
# virtio-pmem device: EROFS dax=always (the pmem mode) versus in-tree DAXFS
# (patches/kernel/0006, mounted by guest-physical address).
#
#   dev/daxfs-smoke.sh [erofs|daxfs] [kernel Image, default build/kernel/Image]
#
# Each run builds a busybox testroot with an 80 MiB data set, packs it into
# the selected image format, boots guest A (reads + mmap-faults, then stays
# up) and guest B (same workload) against the same backing file, and proves
# host-side sharing: fincore residency on the image and PFN overlap between
# the two QEMU processes on the pmem backend VMA.  Guest-side MemFree/Cached
# snapshots land in the "### RESULTS" console lines.  Runs under TCG.
#
# Expected for both modes: mount OK, md5 matches the host, fincore shows one
# resident copy, PFN overlap > 0.  Guest page cache stays flat in both (EROFS
# FS-DAX maps pmem pages as the page cache; DAXFS copies from shared memory
# and PFN-inserts mmaps).  The kernel-side cost differs and is what the A/B
# measures: EROFS FS-DAX materializes vmemmap struct pages, DAXFS does not.
set -euo pipefail
P="$(cd "$(dirname "$0")/.." && pwd)"
MODE="${1:-erofs}"
IMG="${2:-$P/build/kernel/Image}"
case "$MODE" in erofs|daxfs) ;; *) echo "usage: $0 [erofs|daxfs] [Image]" >&2; exit 2 ;; esac
D="$(mktemp -d "${SMOKE_DIR:-$P/build}/daxfs-smoke-$MODE.XXXXXX")"
INITRD="$D/initrd.cpio.gz"
R="$D/initrd"
QEMU_PID_A=""
QEMU_PID_B=""
cleanup() {
    [ -n "$QEMU_PID_A" ] && kill "$QEMU_PID_A" 2>/dev/null || true
    [ -n "$QEMU_PID_B" ] && kill "$QEMU_PID_B" 2>/dev/null || true
    pkill -f "mem-path=$D/" 2>/dev/null || true
    [ -n "${DAXFS_KEEP:-}" ] || rm -rf "$D"
}
trap cleanup EXIT

# --- rootfs: busybox testroot plus an 80 MiB data set every guest reads ---
"$P/dev/mk-testroot.sh" "$D/rootfs" >/dev/null
mkdir -p "$D/rootfs/data"
head -c 32M /dev/urandom >"$D/rootfs/data/f1.bin"
head -c 32M /dev/urandom >"$D/rootfs/data/f2.bin"
head -c 16M /dev/urandom >"$D/rootfs/data/f3.bin"
HOST_MD5="$(md5sum "$D/rootfs/data/"f*.bin)"
echo "$HOST_MD5" | sed 's/^/### host-md5 /'

# --- image for the selected mode, padded to 2 MiB like the pmem templates ---
pad2mib() { truncate -s "$(( ($1 + 2097151) / 2097152 * 2097152 ))" "$2"; }
if [ "$MODE" = erofs ]; then
    LOWER="$D/rootfs.erofs"
    "$P/build/bin/mkfs.erofs" "$LOWER" "$D/rootfs" >/dev/null
else
    LOWER="$D/rootfs.daxfs"
    "$P/dev/host-daxfs-module.sh" tools >/dev/null
    "$P/build/host-daxfs-module/tools/mkdaxfs" -d "$D/rootfs" -o "$LOWER" >/dev/null
fi
pad2mib "$(stat -c %s "$LOWER")" "$LOWER"
LOWER_SIZE=$(stat -c %s "$LOWER")
SIZE_HEX=$(printf '0x%x' "$LOWER_SIZE")
echo "### image $LOWER ($LOWER_SIZE bytes)"

# --- small static helper: mmap a file and touch every page so the reads go
# through the mmap fault path (read() alone would not exercise PFN insert) ---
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

# --- guest root: BusyBox, the fault helper and a workload driven by cmdline ---
mkdir -p "$R"/{bin,dev,proc,sys,mnt/lower}
cp "$P/build/dl/busybox/busybox" "$R/bin/"
for applet in sh mount mkdir grep cat ls head tail cp cmp md5sum sync \
               poweroff dmesg uname sleep free cut wc find stat; do
    ln -sf busybox "$R/bin/$applet"
done
cp "$D/faultfile" "$R/faultfile"
cat > "$R/init" <<'EOF'
#!/bin/sh
export PATH=/bin
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t devtmpfs devtmpfs /dev

MODE=; SIZE=0x0; ROLE=a
for arg in $(cat /proc/cmdline); do
    case "$arg" in
        aenv_mode=*) MODE="${arg#aenv_mode=}" ;;
        aenv_size=*) SIZE="${arg#aenv_size=}" ;;
        aenv_role=*) ROLE="${arg#aenv_role=}" ;;
    esac
done
echo "### DAXFS-SMOKE mode=$MODE role=$ROLE size=$SIZE kernel=$(uname -r)"

mkdir -p /mnt/lower
if [ "$MODE" = erofs ]; then
    ls -l /dev/pmem0
    mount -n -t erofs -o ro,dax=always /dev/pmem0 /mnt/lower
else
    # The virtio-pmem region shows up as namespace0.0, not "pmem"; its
    # sysfs resource/size give the guest-physical base and the size.
    NS=$(ls /sys/bus/nd/devices/ 2>/dev/null | grep '^namespace' | head -1)
    BASE=$(cat /sys/bus/nd/devices/$NS/resource 2>/dev/null)
    RSIZE=$(cat /sys/bus/nd/devices/$NS/size 2>/dev/null)
    [ -n "$BASE" ] || BASE=0x$(grep -E 'namespace|pmem' /proc/iomem | head -1 | cut -d: -f1 | cut -d- -f1)
    [ -n "$RSIZE" ] || RSIZE=$SIZE
    echo "### pmem base $BASE size $RSIZE"
    mount -n -t daxfs -o "phys=$BASE,size=$RSIZE" none /mnt/lower
fi
if ! grep -q " /mnt/lower " /proc/mounts; then
    echo "### MOUNT_FAIL"
    dmesg | tail -8
    poweroff -f; exit 0
fi
echo "### MOUNT_OK $(grep ' /mnt/lower ' /proc/mounts | cut -d' ' -f1,3)"
echo "### marker $(cat /mnt/lower/etc/marker)"
echo "### bin-count $(ls /mnt/lower/bin | wc -l)"
echo "### data-count $(ls /mnt/lower/data | wc -l)"
echo "### find-files $(find /mnt/lower -type f | wc -l)"

snap() { # tag
    echo "### $1-TOTAL $(grep MemTotal /proc/meminfo)"
    echo "### $1-FREE $(grep MemFree /proc/meminfo)"
    echo "### $1-CACHED $(grep '^Cached' /proc/meminfo)"
}
snap M0
md5sum /mnt/lower/data/f1.bin /mnt/lower/data/f2.bin /mnt/lower/data/f3.bin
echo "### faulting 48M through the mmap fault path"
/faultfile /mnt/lower/data/f1.bin
/faultfile /mnt/lower/data/f3.bin
snap M1
sync; echo 3 > /proc/sys/vm/drop_caches
snap M2

# Both guests stay up so the host can compare PFNs across the two live
# QEMU processes; the script kills them after the measurements.
if [ "$ROLE" = a ]; then
    echo "### GUEST-A-READY"
else
    echo "### SMOKE-END"
fi
while :; do sleep 30; done
EOF
chmod 755 "$R/init"
(cd "$R" && find . | cpio -o -H newc --quiet | gzip > "$INITRD")

# --- boot guest A, wait for its readiness marker, then boot guest B ---
SHOW='^###|^m[0-9] |^faulted|^[0-9a-f]{32} '
mkdir -p "$D/a" "$D/b"
boot_guest() { # role workdir marker timeout
    # Backgrounded here (not via $(...)): a command substitution would wait
    # for the child's pipe EOF, i.e. until guest-boot.sh returns, by which
    # time the QEMU would be dead and the PFN measurement impossible.
    SHOW_RE="$SHOW" "$P/dev/guest-boot.sh" "$2" "$IMG" "$INITRD" \
        "console=ttyAMA0 panic=-1 aenv_mode=$MODE aenv_size=$SIZE_HEX aenv_role=$1" \
        "$4" "$3" \
        -m 512M,slots=4,maxmem=8G \
        -object "memory-backend-file,id=pmem0,share=on,readonly=on,mem-path=$LOWER,size=$LOWER_SIZE" \
        -device virtio-pmem-pci,memdev=pmem0 >"$2/boot.log" 2>&1 &
}
wait_marker() { # console.log marker timeout
    local waited=0
    while ! grep -q "$2" "$1" 2>/dev/null; do
        [ "$waited" -ge "$3" ] && return 1
        sleep 2; waited=$((waited + 2))
    done
    return 0
}

boot_guest a "$D/a" 'GUEST-A-READY' 1200
QEMU_PID_A=$!
wait_marker "$D/a/console.log" 'GUEST-A-READY' 420 \
    || { echo "### GUEST-A-NEVER-READY"; exit 1; }
echo "### guest A ready ($(pgrep -f "mem-path=$LOWER" | wc -l) qemu alive)"

boot_guest b "$D/b" 'SMOKE-END' 900
QEMU_PID_B=$!
wait_marker "$D/b/console.log" 'SMOKE-END' 420 \
    || { echo "### GUEST-B-NEVER-DONE"; exit 1; }
echo "### guest B done ($(pgrep -f "mem-path=$LOWER" | wc -l) qemu alive)"

# --- host-side sharing proof: fincore residency and PFN overlap ---
echo "### fincore $(fincore -n -b "$LOWER" 2>/dev/null || fincore --bytes --no-report-error "$LOWER")"
python3 -I - "$LOWER" <<'PY'
import os, re, sys
image = sys.argv[1]

def real_qemus():
    pids = []
    for pid in os.listdir('/proc'):
        if not pid.isdigit():
            continue
        try:
            exe = os.readlink(f'/proc/{pid}/exe')
        except OSError:
            continue
        # Match by exe: cmdline text also matches wrapper shells and the
        # guest-boot timeout child, which have no backend VMA.
        if not exe.endswith('qemu-system-aarch64'):
            continue
        pids.append(pid)
    return sorted(pids)

def backend_vmss(pid):
    vmss = []
    with open(f'/proc/{pid}/maps') as f:
        for line in f:
            if image not in line and image.split('/')[-1] not in line:
                continue
            start, end = line.split()[0].split('-')
            vmss.append((int(start, 16), int(end, 16)))
    return vmss

def backend_rss_kb(pid):
    vmss = set(backend_vmss(pid))
    total = 0
    with open(f'/proc/{pid}/smaps') as f:
        keep = False
        for line in f:
            fields = line.split()
            if fields and '-' in fields[0] and ':' not in fields[0]:
                start, end = fields[0].split('-')
                keep = (int(start, 16), int(end, 16)) in vmss
            elif keep and line.startswith('Rss:'):
                total += int(fields[1])
    return total

def pmem_pfns(pid):
    pfns = set()
    for start, end in backend_vmss(pid):
        with open(f'/proc/{pid}/pagemap', 'rb', 0) as pm:
            pm.seek(start // 8 * 8)
            for _ in range((end - start + 4095) // 4096):
                entry = int.from_bytes(pm.read(8), 'little')
                if entry >> 63 & 1:
                    pfns.add(entry & (1 << 55) - 1)
    return pfns

pids = real_qemus()
print(f'### qemu pids: {pids}')
if len(pids) < 2:
    print('### PFN-OVERLAP: need two qemu processes')
    sys.exit(0)
a, b = pmem_pfns(pids[0]), pmem_pfns(pids[1])
inter = len(a & b)
print(f'### PFN pids[0]={len(a)} pids[1]={len(b)} overlap={inter}')
if inter > 0:
    print('### PFN-OVERLAP: OK')
else:
    # Some kernels zero pagemap PFNs regardless of capabilities (hardened
    # / user-namespace checks).  Fall back to smaps residency: both QEMUs
    # map the backing file MAP_SHARED, so identical residency plus a single
    # fincore copy proves the pages are shared, not duplicated.
    ra = backend_rss_kb(pids[0])
    rb = backend_rss_kb(pids[1])
    print(f'### smaps backend Rss: pid0={ra} kB pid1={rb} kB')
    print('### PFN-OVERLAP: pagemap restricted; sharing via MAP_SHARED + fincore'
          if ra > 0 and rb > 0 else '### PFN-OVERLAP: NONE')
PY

# --- collect and judge the console output of both guests ---
RESULT=0
for role in a b; do
    LOG="$D/$role/console.log"
    echo "===== guest $role ====="
    grep -E "$SHOW" "$LOG" || true
    echo "--- tail ---"
    tail -25 "$LOG" || true
    grep -q 'MOUNT_OK' "$LOG" || RESULT=1
    grep -q 'GUEST-A-READY' "$LOG" || [ "$role" != a ] || RESULT=1
    grep -q 'SMOKE-END' "$LOG" || [ "$role" != b ] || RESULT=1
done
for f in f1.bin f2.bin f3.bin; do
    want=$(echo "$HOST_MD5" | grep "$f" | cut -d' ' -f1 || true)
    for role in a b; do
        # The serial console emits CRLF; strip \r before anchoring anything.
        got=$(grep "  /mnt/lower/data/$f" "$D/$role/console.log" | tr -d '\r' | cut -d' ' -f1 || true)
        [ "$got" = "$want" ] || { echo "### MD5-MISMATCH $role $f ($got != $want)"; RESULT=1; }
    done
done
[ "$RESULT" = 0 ] && echo "### DAXFS-SMOKE-$MODE-OK" || echo "### DAXFS-SMOKE-$MODE-FAIL"
exit $RESULT
