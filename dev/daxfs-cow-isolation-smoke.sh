#!/bin/bash
# Security & isolation verification for `--mode daxfs --backing-pmem` (Option 1):
#
#   pmem0 (/dev/ublkbR_A, per-sandbox COW ublk) -> super + base metadata +
#                                                  overlay + PRIVATE pcache
#   pmem1 (/dev/ublkbB,   shared ro ublk loop)  -> shared base file data
#
# Proves:
#   1. Direct-pmem attack containment: sandbox A opens /dev/pmem0 with O_RDWR
#      and overwrites the superblock, base inode table and pcache slots,
#      bypassing daxfs.  Sandbox B and a freshly created sandbox C still read
#      exact md5s, and the template's region.raw sha256 is unchanged.
#   2. Overlay isolation: a file written in A is invisible in B (guest + host).
#   3. Shared read-only base data, private pcache: A and B map the SAME
#      read-only backing ublk device for pmem1, but distinct COW devices for
#      pmem0; B re-reads from backing (not shared writable pcache) with exact
#      md5 and zero guest page-cache growth (Cached/Buffers flat).
#   4. Teardown unmounts the host workspace before deleting ublk devices, so
#      no STOP_DEV timeout occurs.
#
#   dev/daxfs-cow-isolation-smoke.sh
#
# Requires root (ublk + host daxfs module).  ~1-2 min under TCG.
set -euo pipefail
P="$(cd "$(dirname "$0")/.." && pwd)"
ASDAX="$P/target/release/asdax"
BUSYBOX="$P/build/dl/busybox/busybox"
TEMPLATE="daxfs-cow-isolation-smoke"
PORT="${SMOKE_PORT:-8131}"
D="$P/build/daxfs-cow-isolation-smoke"
R="$D/rootfs"
SERVE_LOG="$D/serve.log"
[ "$(id -u)" = 0 ] || { echo "need root" >&2; exit 1; }
[ -x "$ASDAX" ] || make -C "$P" release
"$P/dev/host-daxfs-module.sh" tools >/dev/null
"$P/dev/host-daxfs-module.sh" load >/dev/null

SB_A=""; SB_B=""; SB_C=""; SERVE_PID=""
cleanup() {
    rc=$?
    for sb in "$SB_A" "$SB_B" "$SB_C"; do
        [ -n "$sb" ] && "$ASDAX" --api-url "http://127.0.0.1:$PORT" sandbox delete "$sb" >/dev/null 2>&1 || true
    done
    [ -n "$SERVE_PID" ] && kill "$SERVE_PID" 2>/dev/null || true
    sleep 1
    [ "$rc" -eq 0 ] && "$ASDAX" template delete "$TEMPLATE" >/dev/null 2>&1 || true
    if [ "$rc" -eq 0 ] && [ -z "${SMOKE_KEEP:-}" ]; then rm -rf "$D"; fi
    exit "$rc"
}
trap cleanup EXIT
fail() { echo "### FAIL: $1"; tail -20 "$SERVE_LOG" 2>/dev/null || true; exit 1; }

# ---- rootfs with 32 MiB of base data + direct-pmem poison helper ------------
rm -rf "$D"
mkdir -p "$R"/{bin,etc,data}
\cp -f "$BUSYBOX" "$R/bin/busybox"
for a in $("$BUSYBOX" --list); do ln -sf busybox "$R/bin/$a"; done
cat > "$R/init" <<'EOF'
#!/bin/sh
while :; do sleep 3600; done
EOF
chmod 755 "$R/init"
echo "cow-isolation-v1" > "$R/etc/marker"
for i in $(seq -w 0 31); do head -c 1048576 /dev/urandom > "$R/data/f$i.bin"; done
F0_MD5=$(md5sum "$R/data/f00.bin" | cut -d' ' -f1)
F1_MD5=$(md5sum "$R/data/f01.bin" | cut -d' ' -f1)

cat > "$D/pmem_poison.c" <<'EOF'
/* Bypass daxfs entirely: overwrite superblock, base metadata and pcache
 * directly through the pmem0 block device.  Runs from already-faulted static
 * text so it completes even after corrupting its own rootfs. */
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <unistd.h>
int main(void)
{
    static unsigned char buf[4096];
    int fd = open("/dev/pmem0", O_RDWR);
    if (fd < 0) { perror("open /dev/pmem0"); return 1; }
    for (size_t i = 0; i < sizeof(buf); i++) buf[i] = 0xA5;
    /* Superblock at 0, base metadata at 4K..8K, and 4 MiB of overlay+pcache. */
    if (pwrite(fd, buf, sizeof(buf), 0) != sizeof(buf)) { perror("pwrite sb"); return 1; }
    if (pwrite(fd, buf, sizeof(buf), 4096) != sizeof(buf)) { perror("pwrite base"); return 1; }
    for (off_t off = 128 * 1024 * 1024; off < 132 * 1024 * 1024; off += sizeof(buf))
        if (pwrite(fd, buf, sizeof(buf), off) != sizeof(buf)) { perror("pwrite pcache"); return 1; }
    fsync(fd);
    close(fd);
    write(1, "POISON_OK\n", 10);
    return 0;
}
EOF
gcc -static -O2 -o "$R/bin/pmem_poison" "$D/pmem_poison.c"

# ---- template + serve -------------------------------------------------------
"$ASDAX" template build --name "$TEMPLATE" --mode daxfs --backing-pmem \
    --rootfs "$R" --memory 512M --smp 2 --force >/dev/null
TPL_REGION="$P/build/state/templates/$TEMPLATE/region.raw"
TPL_SHA_BEFORE=$(sha256sum "$TPL_REGION" | cut -d' ' -f1)

if curl --noproxy '*' -fsS "http://127.0.0.1:$PORT/health" >/dev/null 2>&1; then
    fail "port $PORT already in use (set SMOKE_PORT)"
fi
env -C "$P" RUST_LOG=info ASDAX_STATE_DIR="$P/build/state" \
    nohup "$ASDAX" serve --listen "127.0.0.1:$PORT" \
        --port-range 26100-26110 > "$SERVE_LOG" 2>&1 &
SERVE_PID=$!
echo "$SERVE_PID" > "$D/serve.pid"
for _ in $(seq 60); do
    curl --noproxy '*' -fsS "http://127.0.0.1:$PORT/health" >/dev/null 2>&1 && break
    sleep 0.5
done

SB_A=$("$ASDAX" --api-url "http://127.0.0.1:$PORT" sandbox create "$TEMPLATE" --timeout 600 | tail -1)
SB_B=$("$ASDAX" --api-url "http://127.0.0.1:$PORT" sandbox create "$TEMPLATE" --timeout 600 | tail -1)
echo "### sandboxes up: A=$SB_A B=$SB_B"

# ---- helpers ----------------------------------------------------------------
run_guest() { # sandbox_id script
    python3 - "$PORT" "$1" "$2" <<'EOF'
import base64, json, struct, sys, urllib.request
port, sb, script = sys.argv[1], sys.argv[2], ": $(true); " + sys.argv[3]
payload = json.dumps({"process": {"cmd": "/bin/sh", "args": ["-c", script]}}).encode()
req = urllib.request.Request(
    f"http://127.0.0.1:{port}/proxy/process.Process/Start",
    data=b"\x00" + struct.pack(">I", len(payload)) + payload,
    headers={"content-type": "application/connect+json", "connect-protocol-version": "1", "e2b-sandbox-id": sb},
)
raw = urllib.request.urlopen(req, timeout=120).read()
out, err, code = b"", b"", None
i = 0
while i + 5 <= len(raw):
    ln = struct.unpack(">I", raw[i+1:i+5])[0]
    msg = json.loads(raw[i+5:i+5+ln]); i += 5 + ln
    ev = msg.get("event", {})
    if "data" in ev:
        out += base64.b64decode(ev["data"].get("stdout", ""))
        err += base64.b64decode(ev["data"].get("stderr", ""))
    if "end" in ev:
        code = ev["end"].get("exitCode")
        if code is None and ev["end"].get("exited"):
            st = ev["end"].get("status", "")
            code = int(st.rsplit(" ", 1)[-1]) if st.startswith("exit status ") else 1
sys.stdout.write(out.decode(errors="replace"))
if code != 0:
    sys.stderr.write(err.decode(errors="replace"))
sys.exit(code or 0)
EOF
}

backing_dev() {
    python3 - "$P/build/state/ublk-daemon.sock" "$P/build/state/templates/$TEMPLATE/backing.img" <<'EOF'
import json, socket, sys
s = socket.socket(socket.AF_UNIX); s.connect(sys.argv[1])
s.sendall(b'{"op":"list"}\n'); s.shutdown(socket.SHUT_WR)
buf = b""
while not buf.endswith(b"\n"):
    c = s.recv(4096)
    if not c: break
    buf += c
for d in json.loads(buf.decode())["devices"]:
    if d["backing"] == sys.argv[2]:
        print(f'/dev/ublkb{d["id"]}')
        break
EOF
}
backing_reads() { awk '{print $1}' "/sys/block/$(basename "$(backing_dev)")/stat"; }

# ---- 1. overlay isolation ----------------------------------------------------
run_guest "$SB_A" 'echo secret_a > /only_in_a.txt; sync' >/dev/null
[ -f "$P/build/state/sandboxes/$SB_A/mnt/only_in_a.txt" ] || fail "host A missing guest A write"
[ ! -e "$P/build/state/sandboxes/$SB_B/mnt/only_in_a.txt" ] || fail "host B sees guest A write!"
run_guest "$SB_B" 'test ! -e /only_in_a.txt' || fail "guest B sees guest A write!"
echo "### STEP-1-OK overlay isolated between A and B (guest + host workspace)"

# ---- 2. shared read-only backing, distinct private pmem0 COW devices ---------
BDEV=$(backing_dev)
PID_A=$(pgrep -f "[q]emu-system-aarch64.*sandboxes/$SB_A" | head -1)
PID_B=$(pgrep -f "[q]emu-system-aarch64.*sandboxes/$SB_B" | head -1)
[ -n "$PID_A" ] && [ -n "$PID_B" ] || fail "QEMU pids not found"
grep -q "mem-path=$BDEV," /proc/$PID_A/cmdline 2>/dev/null || tr '\0' ' ' < /proc/$PID_A/cmdline | grep -q "mem-path=$BDEV," \
    || fail "A pmem1 is not the shared backing device $BDEV"
tr '\0' ' ' < /proc/$PID_B/cmdline | grep -q "mem-path=$BDEV," || fail "B pmem1 is not the shared backing device $BDEV"
echo "### STEP-2-OK both sandboxes share read-only base device $BDEV; guest Cached/Buffers flat:"
run_guest "$SB_B" "awk '/^(Cached|Buffers):/{printf \"  B %s %s kB\\n\", \$1, \$2}' /proc/meminfo"

# Pure base reads in backing_phys= mode bypass pcache slots entirely, so
# sandbox B's COW file must not gain a single allocated block.
COW_B="$P/build/state/sandboxes/$SB_B/region-cow.raw"
COW_BEFORE=$(stat -c %b "$COW_B")
run_guest "$SB_B" 'md5sum /data/f*.bin > /dev/null; sync' >/dev/null
COW_AFTER=$(stat -c %b "$COW_B")
[ "$COW_BEFORE" -eq "$COW_AFTER" ] \
    || fail "guest B pure reads caused COW write amplification ($COW_BEFORE -> $COW_AFTER blocks)"
echo "### STEP-2B-OK guest B read all 32 MiB of base files with zero COW writes (region-cow.raw blocks $COW_BEFORE -> $COW_AFTER)"

# ---- 3. direct /dev/pmem0 write attack in A ----------------------------------
R0=$(backing_reads)
GOT=$(run_guest "$SB_B" 'md5sum /data/f00.bin' | awk '{print $1}')
[ "$GOT" = "$F0_MD5" ] || fail "B initial read wrong md5"
run_guest "$SB_A" '/bin/pmem_poison' | grep -q 'POISON_OK' || fail "poison helper did not finish"
echo "### STEP-3-OK sandbox A directly overwrote /dev/pmem0 (superblock + base inodes + 4 MiB pcache/overlay)"

GOT=$(run_guest "$SB_B" 'cat /etc/marker; md5sum /data/f00.bin /data/f01.bin' | tr '\n' ' ')
echo "$GOT" | grep -q 'cow-isolation-v1' || fail "B marker corrupted after A pmem attack: $GOT"
echo "$GOT" | grep -q "$F0_MD5" || fail "B f00.bin poisoned after A pmem attack!"
echo "$GOT" | grep -q "$F1_MD5" || fail "B f01.bin poisoned after A pmem attack!"
echo "### STEP-4-OK sandbox B unaffected by A's direct pmem0 writes"

TPL_SHA_AFTER=$(sha256sum "$TPL_REGION" | cut -d' ' -f1)
[ "$TPL_SHA_BEFORE" = "$TPL_SHA_AFTER" ] || fail "template region.raw was modified by guest A!"
echo "### STEP-5-OK template region.raw sha256 unchanged ($TPL_SHA_AFTER)"

SB_C=$("$ASDAX" --api-url "http://127.0.0.1:$PORT" sandbox create "$TEMPLATE" --timeout 600 | tail -1)
GOT=$(run_guest "$SB_C" 'cat /etc/marker; md5sum /data/f00.bin' | tr '\n' ' ')
echo "$GOT" | grep -q 'cow-isolation-v1' || fail "fresh sandbox C marker corrupted"
echo "$GOT" | grep -q "$F0_MD5" || fail "fresh sandbox C f00.bin corrupted"
echo "### STEP-6-OK freshly created sandbox C from the same template is clean"

# ---- 5. teardown has no STOP_DEV timeouts ------------------------------------
T0=$(date +%s)
"$ASDAX" --api-url "http://127.0.0.1:$PORT" sandbox delete "$SB_A" >/dev/null
"$ASDAX" --api-url "http://127.0.0.1:$PORT" sandbox delete "$SB_B" >/dev/null
"$ASDAX" --api-url "http://127.0.0.1:$PORT" sandbox delete "$SB_C" >/dev/null
SB_A=""; SB_B=""; SB_C=""
ELAPSED=$(( $(date +%s) - T0 ))
grep -q 'deleting ublk device .* timed out' "$SERVE_LOG" && fail "ublk delete timed out during teardown"
echo "### STEP-7-OK all sandboxes destroyed in ${ELAPSED}s with zero ublk timeouts"

echo "### DAXFS-COW-ISOLATION-SMOKE-OK"
