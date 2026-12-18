#!/bin/bash
# SPLIT-mode daxfs used DIRECTLY as the guest rootfs (guest-only):
#
#   [Super][Base meta][Overlay][PCache]  -> virtio-pmem region (guest mounts
#       phys=)
#   file data (backing file)             -> ublk loop device on the host,
#       attached to QEMU as a read-only virtio-blk disk; the guest's daxfs
#       uses backing=/dev/vda.
#
# The guest pivot_roots into the split image (switch_root): after that every
# binary it runs and every file it reads comes from the image — the busybox
# executing IS base-image data resolved through the pcache from the
# ublk-backed backing file.  The guest then exercises the overlay write,
# mmap-write, delete and nested-dir paths and dumps a full-tree md5 list.
#
#   dev/daxfs-split-smoke.sh [kernel Image, default build/kernel/Image]
#
# Requires root (ublk).  Runs under KVM on x86_64 / TCG on aarch64.
set -euo pipefail
P="$(cd "$(dirname "$0")/.." && pwd)"
IMG="${1:-$P/build/kernel/Image}"
. "$P/dev/smoke-env.sh"
smoke_arch_env
smoke_require_file "$IMG" "build the guest kernel: make kernel"
smoke_require_file "$P/build/bin/$QEXE" "build QEMU: make qemu"
smoke_require_root
# Patched tools: -D accepts a regular file as the DAX portion (loop-file
# setups); pristine upstream cannot address a plain file.
"$P/dev/build-mkdaxfs.sh" >/dev/null
MKDAXFS="$P/build/bin/mkdaxfs"
DAEMON="$P/build/bin/asdax-ublk-daemon"
smoke_require_file "$DAEMON" "build the ublk daemon: make ublk-daemon"
QEMU_PID=""
UBLK_SOCK=""
D="$(mktemp -d "${SMOKE_DIR:-$P/build}/daxfs-split-smoke.XXXXXX")"
REGION="$D/region.raw"
BACKING="$D/backing.img"
G="$D/guest"
INITRD="$D/initrd.cpio.gz"
RESULT=0

cleanup() {
    [ -n "$QEMU_PID" ] && kill "$QEMU_PID" 2>/dev/null || true
    if [ -n "$UBLK_SOCK" ] && [ -n "${UBLKDEV:-}" ]; then
        # Canonical teardown via the daemon (STOP_DEV -> worker -> DEL_DEV).
        python3 "$D/ublkctl.py" "$UBLK_SOCK" delete "${UBLK_ID:-0}" >/dev/null 2>&1 || true
    fi
    if [ -n "$UBLK_SOCK" ]; then
        python3 "$D/ublkctl.py" "$UBLK_SOCK" shutdown >/dev/null 2>&1 || true
        "$P/dev/killproc.sh" "asdax-ublk-daemon --socket-path $UBLK_SOCK" >/dev/null || true
    fi
    [ -n "${SMOKE_KEEP:-}" ] || rm -rf "$D"
}
trap cleanup EXIT
fail() { # message
    echo "### FAIL: $1"
    echo "--- guest console tail ---"
    tail -15 "$G/console.log" 2>/dev/null || true
    exit 1
}

# ---- minimal python client for the ublk daemon (newline-JSON protocol) ----
cat > "$D/ublkctl.py" <<'EOF'
import json, socket, sys
sock, cmd = sys.argv[1], sys.argv[2]

def call(req):
    s = socket.socket(socket.AF_UNIX)
    s.connect(sock)
    s.sendall((json.dumps(req) + "\n").encode())
    s.shutdown(socket.SHUT_WR)
    buf = b""
    while not buf.endswith(b"\n"):
        c = s.recv(4096)
        if not c:
            break
        buf += c
    s.close()
    return json.loads(buf.decode())

if cmd == "ping":
    print(call({"op": "ping"}).get("result"))
elif cmd == "create":
    r = call({"op": "create_loop", "backing": sys.argv[3],
              "direct_io": True, "read_only": True})
    if r.get("result") != "created":
        sys.exit("create_loop failed: %s" % r)
    print(r["device_path"])
elif cmd == "delete":
    print(call({"op": "delete", "dev_id": int(sys.argv[3])}).get("result"))
elif cmd == "shutdown":
    print(call({"op": "shutdown"}).get("result"))
EOF

# ---- rootfs source directory = the split image's BASE (guest's future /) --
R="$D/src"
mkdir -p "$R"/{etc,proc,sys,dev,tmp}
smoke_install_busybox "$R"
cat > "$D/mmapwrite.c" <<'EOF'
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <fcntl.h>
#include <unistd.h>
#include <sys/mman.h>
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
smoke_cc_static "$D/mmapwrite.c" "$R/mmapwrite"
echo "split-rootfs-v1" > "$R/etc/marker"
head -c 1048576 /dev/urandom > "$R/seed.bin"
SEED_MD5=$(md5sum "$R/seed.bin" | cut -d' ' -f1)
echo "### seed baked at mkfs: $SEED_MD5"

cat > "$R/init2" <<'EOF'
#!/bin/sh
export PATH=/bin
echo "### SPLIT-ROOTFS-INIT ok (running from the shared image)"
echo "### marker $(cat /etc/marker)"
echo "### busybox $(/bin/busybox 2>/dev/null | head -1)"
echo "### seed $(md5sum /seed.bin | cut -d' ' -f1)"

# Regression: mounting kernel filesystems AFTER the daxfs rootfs must work.
# The removed epoch-driven d_revalidate used to silently no-op such mounts
# (mount(2) returned 0 but nothing mounted, umount said EINVAL) and to clobber
# base-dir mountpoints with VFS dentry rebuilds; busybox switch_root does not
# carry the initramfs mounts over, so init2 mounts them itself — which is
# exactly the old failure scenario.
mount -t proc proc /proc
mount -t tmpfs none /tmp
if grep -q " /proc proc " /proc/mounts && grep -q " /tmp tmpfs " /proc/mounts \
    && touch /tmp/.probe; then
    echo "### MOUNTPOINT-OK proc+tmpfs mounted on daxfs rootfs"
else
    echo "### MOUNTPOINT-FAIL"
    dmesg | tail -8
    poweroff -f
    exit 0
fi

# guest writes: plain write path (overlay COW in the pmem region)
head -c 1048576 /.rand > /guest_w.bin
echo "### G-1 guest_w $(md5sum /guest_w.bin | cut -d' ' -f1)"
# guest mmap write path (mmapwrite self-verifies the readback)
/mmapwrite /guest_m.bin 524288 || { echo "### G-MMAPWRITE-FAIL"; poweroff -f; exit 0; }
echo "### G-2 guest_m $(md5sum /guest_m.bin | cut -d' ' -f1)"

# overlay delete (tombstone) of a file created after mkfs
cp /seed.bin /del.bin
rm /del.bin
if [ -e /del.bin ]; then
    echo "### G-DEL-FAIL"
    poweroff -f
    exit 0
fi
echo "### G-3 del gone"

mkdir -p /nested.d
head -c 262144 /.rand > /nested.d/nested.bin
echo "### G-4 nested $(md5sum /nested.d/nested.bin | cut -d' ' -f1)"

echo "### SPLIT-TREE-BEGIN"
find . -xdev -type f | grep -v '^\./\.' | sort | xargs md5sum
echo "### SPLIT-TREE-END"
echo "### SPLIT-SMOKE-END"
poweroff -f
EOF
chmod 755 "$R/init2"

# ---- split image: metadata+overlay+pcache -> region file, data -> backing --
truncate -s 128M "$REGION"          # 2 MiB-aligned pmem region, pre-sized for -D
"$MKDAXFS" -d "$R" -D "$REGION" -s 128M -o "$BACKING" 2>&1 \
    | grep -E 'Split|Overlay|PCache|Base|total|Backing|Error|error' || true
[ -s "$BACKING" ] || fail "mkdaxfs split produced no backing file"
REGSIZE=$(stat -c %s "$REGION")
SIZE_HEX=$(printf '0x%x' "$REGSIZE")
echo "### region $REGION ($REGSIZE bytes), backing $BACKING ($(stat -c %s "$BACKING") bytes)"

# ---- ublk loop device over the backing file ------------------------------
UBLK_SOCK="$D/ublk-daemon.sock"
"$DAEMON" --socket-path "$UBLK_SOCK" >"$D/ublk-daemon.log" 2>&1 &
for _ in $(seq 50); do
    [ "$(python3 "$D/ublkctl.py" "$UBLK_SOCK" ping 2>/dev/null)" = "pong" ] && break
    sleep 0.2
done
[ "$(python3 "$D/ublkctl.py" "$UBLK_SOCK" ping)" = "pong" ] || fail "ublk daemon not ready"
UBLKDEV=$(python3 "$D/ublkctl.py" "$UBLK_SOCK" create "$BACKING")
[ -b "$UBLKDEV" ] || fail "ublk device $UBLKDEV missing"
UBLK_ID=${UBLKDEV##*ublk}
echo "### UBLK-OK $UBLKDEV ($(blockdev --getsize64 "$UBLKDEV") bytes, ro loop)"

# ---- guest initramfs: mounts the split fs, then switch_root into it ------
mkdir -p "$G" "$D/initfs"/{proc,sys,dev,mnt/root}
smoke_install_busybox "$D/initfs"
cat > "$D/initfs/init" <<'EOF'
#!/bin/sh
export PATH=/bin
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t devtmpfs devtmpfs /dev

NS=$(ls /sys/bus/nd/devices/ 2>/dev/null | grep '^namespace' | head -1)
BASE=$(cat /sys/bus/nd/devices/$NS/resource 2>/dev/null)
RSIZE=$(cat /sys/bus/nd/devices/$NS/size 2>/dev/null)
echo "### pmem base $BASE size $RSIZE"
[ -n "$BASE" ] || { echo "### NO_PMEM"; poweroff -f; exit 0; }
[ -b /dev/vda ] || { echo "### NO_VDA"; poweroff -f; exit 0; }

# The split daxfs: metadata+overlay+pcache in the pmem region, file data
# from the ublk-backed virtio-blk disk.
mount -n -t daxfs -o "phys=$BASE,size=$RSIZE,backing=/dev/vda" none /mnt/root
grep -q ' /mnt/root ' /proc/mounts || { echo "### MOUNT_FAIL"; dmesg | tail -8; poweroff -f; exit 0; }
echo "### MOUNT_OK backing=/dev/vda"

# Entropy for the workload: write the random pool into the shared image
# while this /dev still exists.
head -c 1048576 /dev/urandom > /mnt/root/.rand

# Hand the root over: every subsequent binary comes from the shared image.
# The initramfs mounts stay behind; init2 mounts its own fresh stack.
exec switch_root /mnt/root /init2
EOF
chmod 755 "$D/initfs/init"
smoke_pack_initramfs "$D/initfs" "$INITRD"

SHOW='^###|^[0-9a-f]{32} |^mmapwrite'
SHOW_RE="$SHOW" "$P/dev/guest-boot.sh" "$G" "$IMG" "$INITRD" \
    "console=$CONSOLE panic=-1 aenv_role=g" \
    1800 'SPLIT-SMOKE-END' \
    -m 512M,slots=4,maxmem=8G \
    -object "memory-backend-file,id=pmem0,share=on,mem-path=$REGION,size=$REGSIZE" \
    -device virtio-pmem-pci,memdev=pmem0 \
    -drive "file=$UBLKDEV,if=none,id=backing,format=raw,cache=none,readonly=on" \
    -device "virtio-blk-pci,drive=backing,addr=0x4" \
    -monitor "unix:$D/mon.sock,server,nowait" >"$G/boot.log" 2>&1 &
QEMU_PID=$!

console_md5() { # marker-line pattern
    tr -d '\r' < "$G/console.log" | grep "$1" | tail -1 | awk '{print $NF}'
}

# --- base image reads: marker/seed/exec from the shared root --------------
smoke_wait_log "$G/console.log" 'SPLIT-ROOTFS-INIT' 420 "$QEMU_PID" \
    || fail "guest never reached the split rootfs"
sleep 2
[ "$(console_md5 '### marker')" = "split-rootfs-v1" ] || fail "marker from base image wrong"
GOT=$(console_md5 '### seed'); [ "$GOT" = "$SEED_MD5" ] || fail "seed md5 from backing ($GOT != $SEED_MD5)"
grep -q 'MOUNTPOINT-OK' "$G/console.log" || fail "tmpfs mount on daxfs base dir broken"
echo "### STEP-A-OK switch_root ok; base reads (marker/seed/busybox exec) + base-dir mountpoint consistent"

# --- guest overlay writes: write + mmap write, read back in-guest ---------
smoke_wait_log "$G/console.log" 'G-2' 300 "$QEMU_PID" || fail "guest never finished writes"
sleep 2
grep -q 'mmapwrite ok' "$G/console.log" || fail "guest mmap write readback mismatch"
grep -q '### G-1 guest_w' "$G/console.log" || fail "guest write missing"
echo "### STEP-B-OK guest writes (write+mmap) written and read back"

# --- overlay delete + nested dir -------------------------------------------
smoke_wait_log "$G/console.log" 'G-4' 300 "$QEMU_PID" || fail "guest never finished delete/nested steps"
sleep 2
grep -q '### G-3 del gone' "$G/console.log" || fail "guest tombstone delete broken"
grep -q '### G-4 nested' "$G/console.log" || fail "guest nested dir write broken"
echo "### STEP-C-OK guest tombstone + nested dir consistent"

# --- full-tree md5 snapshot -------------------------------------------------
smoke_wait_log "$G/console.log" 'SPLIT-SMOKE-END' 300 "$QEMU_PID" || fail "guest never reached SPLIT-SMOKE-END"
tr -d '\r' < "$G/console.log" \
    | sed -n '/SPLIT-TREE-BEGIN/,/SPLIT-TREE-END/p' | grep -E '^[0-9a-f]{32} ' \
    | sort > "$D/guest-tree.txt"
TREE_COUNT=$(wc -l < "$D/guest-tree.txt")
[ "$TREE_COUNT" -ge 8 ] || fail "full-tree md5 snapshot unexpectedly small ($TREE_COUNT files)"
echo "### TREE-SNAPSHOT $TREE_COUNT files md5'd from the shared root"

echo "### DAXFS-SPLIT-SMOKE-OK"
