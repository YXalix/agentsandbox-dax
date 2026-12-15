#!/bin/bash
# SPLIT-mode daxfs used DIRECTLY as the guest rootfs, shared with the host:
#
#   [Super][Base meta][Overlay][PCache]  -> virtio-pmem region (guest mounts
#       phys=, host mounts path= — the same shared memory as the rw smoke)
#   file data (backing file)             -> ublk loop device on the host,
#       attached to QEMU as a read-only virtio-blk disk; the guest's daxfs
#       uses backing=/dev/vda while the host uses backing=<the file>.
#
# The guest pivot_roots into the split image (switch_root): after that every
# binary it runs and every file it reads comes from the shared image — the
# busybox executing IS base-image data resolved through the pcache from the
# ublk-backed backing file.  Host and guest then drive the same interleaved
# write/delete handshake as the rw smoke; cross-side visibility relies on
# d_revalidate (patches/kernel/0008, host patches/host-daxfs/0002), no
# remount tricks.
#
#   dev/daxfs-split-smoke.sh [kernel Image, default build/kernel/Image]
#
# Requires root (ublk + mounts).  Runs under TCG, ~4-6 min.
set -euo pipefail
P="$(cd "$(dirname "$0")/.." && pwd)"
IMG="${1:-$P/build/kernel/Image}"
# Patched tools: -D accepts a regular file as the DAX portion (loop-file
# setups); pristine upstream cannot address a plain file.
"$P/dev/host-daxfs-module.sh" tools >/dev/null
MKDAXFS="$P/build/host-daxfs-module/tools/mkdaxfs"
BUSYBOX="$P/build/dl/busybox/busybox"
DAEMON="$P/build/bin/asdax-ublk-daemon"
QEMU_PID=""
UBLK_SOCK=""
D="$(mktemp -d "${SMOKE_DIR:-$P/build}/daxfs-split-smoke.XXXXXX")"
REGION="$D/region.raw"
BACKING="$D/backing.img"
HOSTMNT="$D/hostmnt"
G="$D/guest"
INITRD="$D/initrd.cpio.gz"
RESULT=0

cleanup() {
    [ -n "$QEMU_PID" ] && kill "$QEMU_PID" 2>/dev/null || true
    umount "$HOSTMNT" 2>/dev/null || true
    if [ -n "$UBLK_SOCK" ] && [ -n "${UBLKDEV:-}" ]; then
        # Canonical teardown via the daemon (STOP_DEV -> worker -> DEL_DEV).
        python3 "$D/ublkctl.py" "$UBLK_SOCK" delete "${UBLK_ID:-0}" >/dev/null 2>&1 || true
    fi
    if [ -n "$UBLK_SOCK" ]; then
        python3 "$D/ublkctl.py" "$UBLK_SOCK" shutdown >/dev/null 2>&1 || true
        pkill -f "asdax-ublk-daemon --socket-path $UBLK_SOCK" 2>/dev/null || true
    fi
    "$P/dev/host-daxfs-module.sh" unload >/dev/null 2>&1 || true
    [ -n "${DAXFS_KEEP:-}" ] || rm -rf "$D"
}
trap cleanup EXIT
fail() { # message
    echo "### FAIL: $1"
    echo "--- guest console tail ---"
    tail -15 "$G/console.log" 2>/dev/null || true
    echo "--- hostmnt ---"
    ls -la "$HOSTMNT" 2>/dev/null | head -20 || true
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

# ---- host module: build + load (path= + d_revalidate) ----
"$P/dev/host-daxfs-module.sh" load

# ---- rootfs source directory = the split image's BASE (guest's future /) --
R="$D/src"
mkdir -p "$R"/{bin,etc,proc,sys,dev,tmp}
\cp "$BUSYBOX" "$R/bin/busybox"
for a in $("$BUSYBOX" --list); do ln -sf busybox "$R/bin/$a"; done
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
gcc -static -O2 -o "$R/mmapwrite" "$D/mmapwrite.c"
echo "split-rootfs-v1" > "$R/etc/marker"
head -c 1048576 /dev/urandom > "$R/seed.bin"
SEED_MD5=$(md5sum "$R/seed.bin" | cut -d' ' -f1)
echo "### seed baked at mkfs: $SEED_MD5"

cat > "$R/init2" <<'EOF'
#!/bin/sh
export PATH=/bin
# NOTE: no /proc /sys /dev mounts here on purpose — on 7.3.8, mounting
# procfs/devtmpfs AFTER a get_tree_nodev daxfs mount silently no-ops
# (mount(2) returns 0, nothing mounts, umount says EINVAL; to be
# investigated separately).  The workload needs none of them: the
# initramfs pre-wrote /.rand into the shared image as the entropy source.
echo "### SPLIT-ROOTFS-INIT ok (running from the shared image)"
echo "### marker $(cat /etc/marker)"
echo "### busybox $(/bin/busybox 2>/dev/null | head -1)"
echo "### seed $(md5sum /seed.bin | cut -d' ' -f1)"

waitf() { # file timeout_s
    n=0
    while [ ! -e "$1" ]; do
        sleep 1
        n=$((n + 1))
        [ "$n" -ge "$2" ] && { echo "### G-TIMEOUT $1"; poweroff -f; exit 0; }
    done
}

# guest writes: plain write path (overlay COW in the pmem region)
head -c 1048576 /.rand > /guest_w.bin
echo "### G-1 guest_w $(md5sum /guest_w.bin | cut -d' ' -f1)"
# guest mmap write path
/mmapwrite /guest_m.bin 524288 || { echo "### G-MMAPWRITE-FAIL"; poweroff -f; exit 0; }
echo "### G-2 guest_m $(md5sum /guest_m.bin | cut -d' ' -f1)"

# host files written before the guest even booted
waitf /host_w.bin 300
echo "### G-3 host_w $(md5sum /host_w.bin | cut -d' ' -f1)"
waitf /host_del.bin 300
rm -f /host_del.bin
echo "### G-4 host_del gone"
touch /.g1

waitf /.h2 300
mkdir -p /nested.d
head -c 262144 /.rand > /nested.d/nested.bin
echo "### G-5 nested $(md5sum /nested.d/nested.bin | cut -d' ' -f1)"
touch /.g2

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

# ---- host mount: same region + the backing file --------------------------
mkdir -p "$HOSTMNT"
mount -t daxfs -o "path=$REGION,backing=$BACKING" none "$HOSTMNT"
grep -q " $HOSTMNT daxfs " /proc/mounts || fail "host mount"
echo "### HOST-MOUNT-OK"
head -c 524288 /dev/urandom > "$HOSTMNT/host_w.bin"
HOST_W_MD5=$(md5sum "$HOSTMNT/host_w.bin" | cut -d' ' -f1)
head -c 262144 /dev/urandom > "$HOSTMNT/host_del.bin"
touch "$HOSTMNT/.h1"
echo "### H-PRE host_w=$HOST_W_MD5 host_del baked, .h1 set"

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
mkdir -p "$G" "$D/initfs"/{bin,proc,sys,dev,mnt/root}
\cp "$BUSYBOX" "$D/initfs/bin/busybox"
for a in $("$BUSYBOX" --list); do ln -sf busybox "$D/initfs/bin/$a"; done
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

# Entropy for the workload: init2 has no /dev (see its NOTE), so write the
# random pool into the shared image while this /dev still exists.
head -c 1048576 /dev/urandom > /mnt/root/.rand

# Hand the root over: every subsequent binary comes from the shared image.
# The initramfs mounts stay behind; init2 mounts its own fresh stack.
exec switch_root /mnt/root /init2
EOF
chmod 755 "$D/initfs/init"
(cd "$D/initfs" && find . | cpio -o -H newc --quiet | gzip > "$INITRD")

SHOW='^###|^[0-9a-f]{32} |^mmapwrite'
SHOW_RE="$SHOW" "$P/dev/guest-boot.sh" "$G" "$IMG" "$INITRD" \
    "console=ttyAMA0 panic=-1 aenv_role=g" \
    1800 'SPLIT-SMOKE-END' \
    -m 512M,slots=4,maxmem=8G \
    -object "memory-backend-file,id=pmem0,share=on,mem-path=$REGION,size=$REGSIZE" \
    -device virtio-pmem-pci,memdev=pmem0 \
    -drive "file=$UBLKDEV,if=none,id=backing,format=raw,cache=none,readonly=on" \
    -device "virtio-blk-pci,drive=backing,addr=0x4" \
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
console_md5() { # marker-line pattern
    tr -d '\r' < "$G/console.log" | grep "$1" | tail -1 | awk '{print $NF}'
}

# --- base image reads: marker/seed/exec from the shared root --------------
wait_log 'SPLIT-ROOTFS-INIT' 420 || fail "guest never reached the split rootfs"
sleep 2
[ "$(console_md5 '### marker')" = "split-rootfs-v1" ] || fail "marker from base image wrong"
GOT=$(console_md5 '### seed'); [ "$GOT" = "$SEED_MD5" ] || fail "seed md5 from backing ($GOT != $SEED_MD5)"
echo "### STEP-A-OK switch_root ok; base reads (marker/seed/busybox exec) consistent"

# --- guest overlay writes -> host -----------------------------------------
wait_log 'G-2' 300 || fail "guest never finished writes"
sleep 2
G_W=$(console_md5 '### G-1 guest_w'); H_W=$(md5sum "$HOSTMNT/guest_w.bin" | cut -d' ' -f1)
[ "$G_W" = "$H_W" ] || fail "host read of guest_w.bin ($H_W != $G_W)"
G_M=$(console_md5 '### G-2 guest_m'); H_M=$(md5sum "$HOSTMNT/guest_m.bin" | cut -d' ' -f1)
[ "$G_M" = "$H_M" ] || fail "host read of mmap guest_m.bin ($H_M != $G_M)"
echo "### STEP-B-OK guest writes (write+mmap) visible to host"

# --- host pre-boot writes -> guest ----------------------------------------
wait_log 'G-3' 300 || fail "guest never read host_w.bin"
sleep 2
GOT=$(console_md5 '### G-3 host_w')
[ "$GOT" = "$HOST_W_MD5" ] || fail "guest read of host_w.bin ($GOT != $HOST_W_MD5)"
echo "### STEP-C-OK host pre-boot writes visible to guest"

# --- guest deletes host file (tombstone), host verifies -------------------
wait_log 'G-4' 300 || fail "guest never confirmed host_del"
sleep 2
[ ! -e "$HOSTMNT/host_del.bin" ] || fail "host_del.bin still visible after guest rm"
echo "### STEP-D-OK guest tombstone on host file visible to host"

# --- host reply + guest nested dir ----------------------------------------
touch "$HOSTMNT/.h2"
wait_log 'G-5' 300 || fail "guest never wrote nested tree"
sleep 2
G_N=$(console_md5 '### G-5 nested'); H_N=$(md5sum "$HOSTMNT/nested.d/nested.bin" | cut -d' ' -f1)
[ "$G_N" = "$H_N" ] || fail "host read of nested.bin ($H_N != $G_N)"
echo "### STEP-E-OK host marker + guest nested dir consistent"

# --- full-tree md5 comparison ---------------------------------------------
wait_log 'SPLIT-SMOKE-END' 300 || fail "guest never reached SPLIT-SMOKE-END"
(cd "$HOSTMNT" && find . -xdev -type f | grep -v '^\./\.' | sort | xargs md5sum) \
    | tr -d '\r' | sort > "$D/host-tree.txt"
tr -d '\r' < "$G/console.log" \
    | sed -n '/SPLIT-TREE-BEGIN/,/SPLIT-TREE-END/p' | grep -E '^[0-9a-f]{32} ' \
    | sort > "$D/guest-tree.txt"
if diff -u "$D/guest-tree.txt" "$D/host-tree.txt" >"$D/tree.diff"; then
    echo "### TREE-MATCH $(wc -l < "$D/host-tree.txt") files identical on both sides"
else
    echo "### TREE-DIFF:"; head -20 "$D/tree.diff"
    fail "guest and host trees differ"
fi

echo "### DAXFS-SPLIT-SMOKE-OK"
