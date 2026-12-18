#!/bin/bash
# daxfs performance benchmark — three modes over the same guest workload:
#
#   BENCH_MODE=backing-pmem (default, no root) — daxfs, both halves in pmem:
#     pmem0 -> region.raw  (super + base metadata + overlay + pcache, rw)
#     pmem1 -> backing.img (flat base file data, ro, direct memremap)
#     guest mounts with backing_phys= — base reads are direct memcpy from the
#     shared mapping and read faults PFN-insert backing pages.
#
#   BENCH_MODE=ublk (root) — daxfs, base data on a block device:
#     pmem0 -> region.raw, backing.img served by asdax-ublk-daemon as a
#     read-only O_DIRECT loop -> QEMU readonly virtio-blk (/dev/vda).
#     Guest mounts with backing=/dev/vda — base reads go kernel_read ->
#     block page cache -> pcache slot (double copy + guest page cache).
#
#   BENCH_MODE=ublk-rootfs (root) — the product's ublk BASELINE (no daxfs):
#     a single ext4 rootfs image on a read-write ublk loop -> QEMU
#     virtio-blk (/dev/vda), mounted directly rw like the AgentENV-style
#     single-layer root (`aenv_root=ublk`; no lower/upper/overlayfs, no
#     pmem at all).  Same workload tree, so every test measures the plain
#     block-device filesystem path.
#
# Guest microbenchmarks (dev/c/daxfs-bench.c), identical in every mode:
#
#   seqread      read() MiB/s                     (base-data transport)
#   mmapread     MAP_SHARED read faults/s         (PFN insert vs pcache/pagecache)
#   mmappriv     MAP_PRIVATE read faults/s        (per-fault alloc+copy)
#   seqwrite     write() MiB/s to fresh files     (overlay copy-up / ext4)
#   overwrite    write() MiB/s over a base file
#   concwrite    aggregate MiB/s, 4 threads       (overlay mutation locking)
#   recycle      create/write/unlink rounds       (unlink reclamation)
#   statwalk     open+fstat+close ops/s           (lookup/inode path)
#
#   dev/daxfs-bench.sh [kernel Image, default build/kernel/Image]
#   BENCH_LABEL=<name>   tag for the JSON output (e.g. pre/post a change)
#   BENCH_MODE=<backing-pmem|ublk|ublk-rootfs>
#   BENCH_CONC_THREADS=<n>
#   BENCH_PERF=1         profiling kit: ship the host perf binary into the
#                        guest and, after the plain metrics, run perf stat +
#                        perf record + ftrace function_graph over the write
#                        and fault paths, dumping hotspot tables to the
#                        console (### PSTAT / ### PREPORT / ### FTRACE).
#
# Results land in build/bench/daxfs-bench-<label>-<timestamp>.{json,log}.
# Not part of the smoke sets: it measures, it does not assert (only missing
# data or a failed verify counts as failure).
set -euo pipefail
P="$(cd "$(dirname "$0")/.." && pwd)"
IMG="${1:-$P/build/kernel/Image}"
LABEL="${BENCH_LABEL:-run}"
MODE="${BENCH_MODE:-backing-pmem}"
ITERS="${BENCH_ITERS:-3}"
BENCH_PERF="${BENCH_PERF:-0}"
# The concwrite test spawns 4 writer threads; give the guest as many vCPUs
# so the numbers measure the kernel's locking, not KVM futex-handoff latency
# on oversubscribed vCPUs.
export SMP="${SMP:-4}"
# With BENCH_PERF=1 ask for the guest PMU so perf record samples on cycles
# (perf falls back to cpu-clock events if the PMU is unavailable).
if [ "$BENCH_PERF" = 1 ]; then
    export CPU="${CPU:-host,pmu=on}"
fi
. "$P/dev/smoke-env.sh"
smoke_arch_env
smoke_require_file "$IMG" "build the guest kernel: make kernel"
smoke_require_file "$P/build/bin/$QEXE" "build QEMU: make qemu"
MKDAXFS="$P/build/bin/mkdaxfs"
if [ "$MODE" != ublk-rootfs ]; then
    "$P/dev/build-mkdaxfs.sh" >/dev/null
fi
DAEMON="$P/build/bin/asdax-ublk-daemon"
QEMU_PID=""
UBLK_SOCK=""
UBLKDEV=""
UBLK_ID=""
D="$(mktemp -d "$P/build/daxfs-bench.XXXXXX")"
REGION="$D/region.raw"
BACKING="$D/backing.img"
G="$D/guest"
INITRD="$D/initrd.cpio.gz"
OUTDIR="$P/build/bench"
TS=$(date +%Y%m%d-%H%M%S)

cleanup() {
    [ -n "$QEMU_PID" ] && kill "$QEMU_PID" 2>/dev/null || true
    if [ -n "$UBLKDEV" ]; then
        # Canonical teardown via the daemon (STOP_DEV -> worker -> DEL_DEV).
        python3 "$D/ublkctl.py" "$UBLK_SOCK" delete "$UBLK_ID" >/dev/null 2>&1 || true
        python3 "$D/ublkctl.py" "$UBLK_SOCK" shutdown >/dev/null 2>&1 || true
    fi
    [ -n "$UBLK_SOCK" ] && "$P/dev/killproc.sh" \
        "asdax-ublk-daemon --socket-path $UBLK_SOCK" >/dev/null 2>&1 || true
    [ -n "${SMOKE_KEEP:-}" ] || rm -rf "$D"
}
trap cleanup EXIT

# ---- rootfs source: busybox + benchmark data --------------------------------
R="$D/src"
mkdir -p "$R"/{etc,proc,sys,dev,tmp,data/tree}
smoke_install_busybox "$R"
echo "daxfs-bench-v1" > "$R/etc/marker"

gcc -static -O2 -pthread -o "$R/bench" "$P/dev/c/daxfs-bench.c"

if [ "$BENCH_PERF" = 1 ]; then
    # Profiling kit: the guest runs the same arch (guest arch follows host),
    # so the host perf binary + its shared libs work inside the guest.
    HOSTPERF="$(command -v perf || true)"
    [ -n "$HOSTPERF" ] || { echo "### FAIL: host perf missing (pacman -S perf)"; exit 1; }
    mkdir -p "$R/bin" "$R/lib" "$R/lib64" "$R/usr/lib"
    \cp -f "$HOSTPERF" "$R/bin/perf"
    for l in $(ldd "$HOSTPERF" | awk '$3 ~ /^\// {print $3}'); do
        \cp -f "$l" "$R/lib/"
    done
    LDL="$(ldd "$HOSTPERF" | awk '/ld-linux/ {print $1}')"
    [ -n "$LDL" ] && \cp -f "$LDL" "$R/lib64/"
    # Arch glibc searches /usr/lib; cover both layouts.
    \cp -f "$R/lib/"* "$R/usr/lib/" 2>/dev/null || true
    [ -n "$LDL" ] && \cp -f "$LDL" "$R/usr/lib/"
fi

# 256 MiB sequential-read / fault source; deterministic so A/B runs see the
# same bytes (content does not matter for timing, but keep runs comparable).
head -c 268435456 /dev/urandom > "$R/data/seq.bin"
head -c 33554432 /dev/urandom > "$R/data/over.bin"
python3 - "$R/data/tree" <<'EOF'
import sys, os
d = sys.argv[1]
for i in range(2048):
    with open(os.path.join(d, "f%05d" % i), "w") as f:
        f.write("bench-file-%05d\n" % i + "x" * 500)
EOF

# ---- image build (per mode) --------------------------------------------------
if [ "$MODE" = ublk-rootfs ]; then
    # Product ublk baseline: single writable ext4 rootfs image on a rw ublk
    # loop.  e2fsprogs -d populates directly from the source tree.
    command -v mkfs.ext4 >/dev/null \
        || { echo "### FAIL: mkfs.ext4 missing (e2fsprogs)"; exit 1; }
    truncate -s 768M "$BACKING"
    mkfs.ext4 -F -q -L rootfs -d "$R" "$BACKING" > "$D/mkfs.log" 2>&1
    [ -s "$BACKING" ] || { echo "### FAIL: mkfs.ext4 failed"; tail -10 "$D/mkfs.log"; exit 1; }
    BSIZE=$(stat -c %s "$BACKING")
    RSIZE=""
    echo "### mode=$MODE ext4 rootfs=$BSIZE bytes (single-layer rw baseline)"
else
    # daxfs split image.  Write tests unlink their files and the kernel
    # reclaims overlay pages/slots (destroy_inode purge), so pool use stays
    # at the live high-water mark (overwrite keeps 32 MiB); 384 MiB pool
    # leaves generous headroom either way.
    truncate -s 512M "$REGION"
    "$MKDAXFS" -d "$R" -D "$REGION" -s 536870912 -O 402653184 -C 16384 \
        -o "$BACKING" > "$D/mkfs.log" 2>&1
    [ -s "$BACKING" ] || { echo "### FAIL: mkdaxfs produced no backing file"; tail -10 "$D/mkfs.log"; exit 1; }
    BSIZE=$(stat -c %s "$BACKING")
    truncate -s $(( (BSIZE + 134217727) / 134217728 * 134217728 )) "$BACKING"
    BSIZE=$(stat -c %s "$BACKING")
    RSIZE=$(stat -c %s "$REGION")
    echo "### mode=$MODE region=$RSIZE backing=$BSIZE overlay=384M pcache=64M"
fi

# ---- ublk transports (BENCH_MODE=ublk|ublk-rootfs) ---------------------------
if [ "$MODE" = ublk ] || [ "$MODE" = ublk-rootfs ]; then
    smoke_require_root
    smoke_require_file "$DAEMON" "build the ublk daemon: make ublk-daemon"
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
    # ublk: ro O_DIRECT loop over the backing file;
    # ublk-rootfs: rw O_DIRECT loop over the ext4 rootfs image.
    r = call({"op": "create_loop", "backing": sys.argv[3],
              "direct_io": True, "read_only": True})
    if r.get("result") != "created":
        sys.exit("create_loop failed: %s" % r)
    print(r["device_path"])
elif cmd == "create-rw":
    r = call({"op": "create_loop", "backing": sys.argv[3],
              "direct_io": True, "read_only": False})
    if r.get("result") != "created":
        sys.exit("create_loop failed: %s" % r)
    print(r["device_path"])
elif cmd == "delete":
    print(call({"op": "delete", "dev_id": int(sys.argv[3])}).get("result"))
elif cmd == "shutdown":
    print(call({"op": "shutdown"}).get("result"))
EOF
    UBLK_SOCK="$D/ublk-daemon.sock"
    "$DAEMON" --socket-path "$UBLK_SOCK" >"$D/ublk-daemon.log" 2>&1 &
    for _ in $(seq 50); do
        [ "$(python3 "$D/ublkctl.py" "$UBLK_SOCK" ping 2>/dev/null)" = "pong" ] && break
        sleep 0.2
    done
    [ "$(python3 "$D/ublkctl.py" "$UBLK_SOCK" ping)" = "pong" ] \
        || { echo "### FAIL: ublk daemon not ready"; tail -5 "$D/ublk-daemon.log"; exit 1; }
    if [ "$MODE" = ublk-rootfs ]; then
        UBLKDEV=$(python3 "$D/ublkctl.py" "$UBLK_SOCK" create-rw "$BACKING")
    else
        UBLKDEV=$(python3 "$D/ublkctl.py" "$UBLK_SOCK" create "$BACKING")
    fi
    [ -b "$UBLKDEV" ] || { echo "### FAIL: ublk device missing"; exit 1; }
    UBLK_ID=${UBLKDEV##*ublk}
    echo "### UBLK-OK $UBLKDEV O_DIRECT loop over $BACKING"
fi

# ---- guest init: per-mode device discovery + mount ---------------------------
if [ "$MODE" = ublk ]; then
    MOUNT_BLOCK="$(cat <<'GEOF'
[ -b /dev/vda ] || { echo "### NO_VDA"; poweroff -f; exit 0; }
mount -n -t daxfs -o "phys=$BASE,size=$RSIZE,backing=/dev/vda" none /mnt/root \
    || { echo "### MOUNT_FAIL"; dmesg | tail -5; poweroff -f; exit 0; }
echo "### MOUNT_OK backing=/dev/vda"
GEOF
)"
elif [ "$MODE" = ublk-rootfs ]; then
    MOUNT_BLOCK="$(cat <<'GEOF'
[ -b /dev/vda ] || { echo "### NO_VDA"; poweroff -f; exit 0; }
mount -n -t ext4 /dev/vda /mnt/root \
    || { echo "### MOUNT_FAIL"; dmesg | tail -5; poweroff -f; exit 0; }
echo "### MOUNT_OK ext4 rootfs rw single-layer"
GEOF
)"
else
    MOUNT_BLOCK="$(cat <<'GEOF'
DNS=$(echo "$NS_LIST" | sed -n 2p)
DBASE=$(cat /sys/bus/nd/devices/$DNS/resource 2>/dev/null)
DSIZE=$(cat /sys/bus/nd/devices/$DNS/size 2>/dev/null)
[ -n "$BASE" ] && [ -n "$DBASE" ] && [ "$NS" != "$DNS" ] || { echo "### NO_2PMEM"; poweroff -f; exit 0; }
mount -n -t daxfs -o "phys=$BASE,size=$RSIZE,backing_phys=$DBASE,backing_size=$DSIZE" none /mnt/root \
    || { echo "### MOUNT_FAIL"; dmesg | tail -5; poweroff -f; exit 0; }
echo "### MOUNT_OK backing_phys=$DBASE"
GEOF
)"
fi

mkdir -p "$G" "$D/initfs"/{proc,sys,dev,mnt/root}
smoke_install_busybox "$D/initfs"
cat > "$D/initfs/init" <<EOF
#!/bin/sh
export PATH=/bin
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t devtmpfs devtmpfs /dev

if [ "$MODE" != ublk-rootfs ]; then
NS_LIST=\$(ls /sys/bus/nd/devices/ 2>/dev/null | grep '^namespace' | sort)
NS=\$(echo "\$NS_LIST" | head -1)
BASE=\$(cat /sys/bus/nd/devices/\$NS/resource 2>/dev/null)
RSIZE=\$(cat /sys/bus/nd/devices/\$NS/size 2>/dev/null)
[ -n "\$BASE" ] || { echo "### NO_PMEM"; poweroff -f; exit 0; }
fi

$MOUNT_BLOCK

memstat() { awk '/^(MemFree|Cached|Buffers):/{n=\$1; sub(/:/, "", n); printf "%s=%skB ", n, \$2} END {print ""}' /proc/meminfo; }
echo 3 > /proc/sys/vm/drop_caches
echo "### MEM-BEFORE-READS \$(memstat)"

cd /mnt/root
mkdir -p .pivot_old
pivot_root . .pivot_old || { echo "### PIVOT_FAIL"; poweroff -f; exit 0; }
mount --move /.pivot_old/proc /proc || echo "### MOVE-PROC-FAIL"
mount --move /.pivot_old/sys /sys || echo "### MOVE-SYS-FAIL"
mount --move /.pivot_old/dev /dev || echo "### MOVE-DEV-FAIL"

echo "### BENCH-BEGIN kernel=\$(uname -r)"
echo "### DMESG-ACCEL \$(dmesg | grep -oE 'Hypervisor detected: .*' | head -1)"
/bench seqread  /data/seq.bin 256 $ITERS   || echo "### BENCH-ERR seqread"
/bench mmapread /data/seq.bin 256 $ITERS   || echo "### BENCH-ERR mmapread"
/bench mmappriv /data/seq.bin 64 $ITERS    || echo "### BENCH-ERR mmappriv"
echo "### MEM-AFTER-READS \$(memstat)"

/bench overwrite /data/over.bin 32         || echo "### BENCH-ERR overwrite"
/bench seqwrite /tmp/w 48 $ITERS           || echo "### BENCH-ERR seqwrite"
/bench concwrite /tmp/c ${BENCH_CONC_THREADS:-4} 32               || echo "### BENCH-ERR concwrite"
# 6 rounds x 4 files x 16 MiB over one pool budget: only stays green when
# unlink reclamation returns pool pages (a leak would ENOSPC by round 6).
/bench recycle /tmp/rc 16 4 6              || echo "### BENCH-ERR recycle"
/bench statwalk /data/tree 2048 $ITERS     || echo "### BENCH-ERR statwalk"

if [ "$BENCH_PERF" = 1 ] && [ -x /bin/perf ]; then
    echo "### PERF-KIT \$(/bin/perf --version 2>&1 | head -1)"
    # Hybrid PMUs (Alder/Raptor Lake) get vPMU force-disabled by KVM; sample
    # on software events there, cycles when a PMU is exposed.
    AP=\$(grep -c arch_perfmon /proc/cpuinfo)
    if [ -d /sys/bus/event_source/devices/cpu ]; then
        echo "### PERF-PMU yes (arch_perfmon cpus=\$AP)"
        STAT_EVENTS="cycles,instructions,cache-references,cache-misses,branch-misses"
        REC_ARGS=""
    else
        echo "### PERF-PMU no (software events: cpu-clock sampling)"
        STAT_EVENTS="cpu-clock,context-switches,page-faults"
        REC_ARGS="-e cpu-clock"
    fi

    # Write path (fresh file = pool alloc + hash publish + copies)
    /bin/perf stat -e \$STAT_EVENTS \
        -o /tmp/ow.stat -- /bench seqwrite /tmp/pw 32 1 \
        || echo "### PERF-ERR stat-seqwrite"
    sed 's/^/### PSTAT-OW /' /tmp/ow.stat
    /bin/perf record -F 997 -g \$REC_ARGS -o /tmp/ow.data -- /bench seqwrite /tmp/pw 256 2 \
        || echo "### PERF-ERR rec-seqwrite"
    /bin/perf report --stdio --no-children -i /tmp/ow.data 2>/dev/null \
        | grep -E '^ *[0-9]+\.[0-9]+% ' | head -20 | sed 's/^/### PREPORT-OW /'

    # Fault path (MAP_SHARED base reads)
    /bin/perf record -F 997 -g \$REC_ARGS -o /tmp/mr.data -- /bench mmapread /data/seq.bin 64 1 \
        || echo "### PERF-ERR rec-mmapread"
    /bin/perf report --stdio --no-children -i /tmp/mr.data 2>/dev/null \
        | grep -E '^ *[0-9]+\.[0-9]+% ' | head -20 | sed 's/^/### PREPORT-MR /'

    # ftrace function_graph: per-call durations of every daxfs_* function.
    # Warm up once and clear the buffer so exec-time faults don't fill it.
    if mount -t tracefs none /sys/kernel/tracing 2>/dev/null; then
        T=/sys/kernel/tracing
        echo 0 > \$T/tracing_on
        echo function_graph > \$T/current_tracer
        echo 'daxfs_*' > \$T/set_ftrace_filter
        echo 1 > \$T/tracing_on
        /bench seqwrite /tmp/pf 4 1
        echo 0 > \$T/tracing_on
        : > \$T/trace
        echo 1 > \$T/tracing_on
        /bench seqwrite /tmp/pg 16 1
        echo 0 > \$T/tracing_on
        # Skip the exec-time fault traffic at the buffer head; start at the
        # first write_iter call (the actual write-path workload).
        awk '/daxfs_write_iter\(/ {f=1} f' \$T/trace | head -260 \
            | sed 's/^/### FTRACE /'
    else
        echo "### FTRACE tracefs unavailable"
    fi
fi
echo "### BENCH-END"
poweroff -f
EOF
chmod 755 "$D/initfs/init"
smoke_pack_initramfs "$D/initfs" "$INITRD"

# ---- boot and wait -----------------------------------------------------------
SHOW='^###'
if [ "$MODE" = ublk ]; then
    BACKING_ARGS=(-drive "file=$UBLKDEV,if=none,id=backing,format=raw,cache=none,readonly=on" \
                  -device "virtio-blk-pci,drive=backing,addr=0x4" \
                  -object "memory-backend-file,id=pmem0,share=on,mem-path=$REGION,size=$RSIZE" \
                  -device "virtio-pmem-pci,memdev=pmem0,addr=0x2")
elif [ "$MODE" = ublk-rootfs ]; then
    # Baseline: one rw virtio-blk disk, no pmem devices at all.
    BACKING_ARGS=(-drive "file=$UBLKDEV,if=none,id=rootfs,format=raw,cache=none" \
                  -device "virtio-blk-pci,drive=rootfs,addr=0x4")
else
    BACKING_ARGS=(-object "memory-backend-file,id=pmem0,share=on,mem-path=$REGION,size=$RSIZE" \
                  -device "virtio-pmem-pci,memdev=pmem0,addr=0x2" \
                  -object "memory-backend-file,id=pmem1,share=on,readonly=on,mem-path=$BACKING,size=$BSIZE" \
                  -device "virtio-pmem-pci,memdev=pmem1,addr=0x4")
fi
SHOW_RE="$SHOW" "$P/dev/guest-boot.sh" "$G" "$IMG" "$INITRD" \
    "console=$CONSOLE panic=-1" \
    900 'BENCH-END' \
    -m 1G,slots=4,maxmem=8G \
    "${BACKING_ARGS[@]}" &
QEMU_PID=$!

for i in $(seq 1 300); do
    tr -d '\r' < "$G/console.log" 2>/dev/null | grep -q 'BENCH-END' && break
    kill -0 "$QEMU_PID" 2>/dev/null || break
    sleep 2
done
kill "$QEMU_PID" 2>/dev/null || true
QEMU_PID=""

# ---- summarize ---------------------------------------------------------------
mkdir -p "$OUTDIR"
JSON="$OUTDIR/daxfs-bench-$LABEL-$TS.json"
tr -d '\r' < "$G/console.log" > "$D/console.clean"

if ! grep -q '### BENCH-BEGIN' "$D/console.clean" \
    || ! grep -q '### BENCH-END' "$D/console.clean" \
    || grep -q '### BENCH-ERR' "$D/console.clean" \
    || [ "$(grep -c '^### BENCH ' "$D/console.clean")" -lt 9 ]; then
    echo "### FAIL: benchmark incomplete"
    grep '^###' "$D/console.clean" | tail -20
    exit 1
fi

IMGMd5=$(md5sum "$IMG" | cut -d' ' -f1)
python3 - "$D/console.clean" "$JSON" "$LABEL" "$IMGMd5" "$MODE" <<'EOF'
import json, re, sys
from datetime import datetime, timezone

log, out, label, img_md5, mode = sys.argv[1:6]
tests = {}
order = []
mem = {}
for line in open(log, errors="replace"):
    m = re.match(r"### BENCH-ITER (\S+) (\d+) ([0-9.]+)", line)
    if m:
        name, idx, val = m.group(1), int(m.group(2)), float(m.group(3))
        tests.setdefault(name, {"iters": []})["iters"].append((idx, val))
        continue
    m = re.match(r"### BENCH (\S+) ([0-9.]+) (\S+)$", line)
    if m:
        name, val, unit = m.group(1), float(m.group(2)), m.group(3)
        if name not in tests:
            tests[name] = {"iters": []}
        tests[name].update(value=val, unit=unit)
        order.append(name)
        continue
    m = re.search(r"### MEM-(BEFORE|AFTER)-READS (.*)", line)
    if m:
        mem[m.group(1)] = {k: int(v)
                           for k, v in re.findall(r"(\w+)=(\d+)kB", m.group(2))}
        continue
    m = re.match(r"### BENCH (\S+) (\S+) (\d+)$", line)
    if m and m.group(2) in ("0", "1"):
        name, flag = m.group(1), int(m.group(3))
        tests[name] = {"value": flag, "unit": "bool", "iters": []}
        order.append(name)

meta = {"mode": mode, "page_cache_after_reads": {}}
for line in open(log, errors="replace"):
    m = re.search(r"### BENCH-BEGIN kernel=(\S+)", line)
    if m:
        meta["kernel"] = m.group(1)
    m = re.search(r"### DMESG-ACCEL Hypervisor detected: (.*)", line)
    if m:
        meta["accel"] = m.group(1).strip()
if "BEFORE" in mem and "AFTER" in mem:
    for k in ("Cached", "Buffers", "MemFree"):
        if k in mem["BEFORE"] and k in mem["AFTER"]:
            meta["page_cache_after_reads"][k] = mem["AFTER"][k] - mem["BEFORE"][k]

res = {"label": label,
       "timestamp": datetime.now(timezone.utc).isoformat(),
       "image_md5": img_md5, "meta": meta, "results": {}}
for name in order:
    t = tests[name]
    entry = {"unit": t.get("unit"), "value": t.get("value")}
    iters = [v for _, v in sorted(t["iters"])]
    if iters:
        entry["iters"] = iters
        entry["median"] = sorted(iters)[len(iters) // 2]
    res["results"][name] = entry

with open(out, "w") as f:
    json.dump(res, f, indent=1)

pc = meta["page_cache_after_reads"]
pc_str = ("cached+%dMiB buffers+%dMiB after reads"
          % (pc.get("Cached", 0) // 1024, pc.get("Buffers", 0) // 1024))
print(f"### daxfs bench — {label} [{mode}] ({meta.get('kernel','?')}, "
      f"{meta.get('accel','?')}, {pc_str})")
units = {"seqread": "MiB/s", "mmapread-faults": "Kfaults/s",
         "mmappriv-faults": "Kfaults/s", "seqwrite": "MiB/s",
         "overwrite": "MiB/s", "concwrite": "MiB/s", "statwalk": "Kops/s",
         "recycle": "MiB/s"}
for name in order:
    e = res["results"][name]
    v = e.get("median", e.get("value"))
    u = e.get("unit") or ""
    if name in ("mmapread-faults", "mmappriv-faults", "statwalk"):
        v, u = v / 1000.0, "K" + u
    extra = ""
    if name in ("concwrite-verify", "recycle-verify"):
        extra = "  " + ("OK" if e.get("value") else "*** VERIFY FAILED ***")
    print(f"  {name:18s} {v:12.1f} {u}{extra}")
EOF
cp "$D/console.clean" "$OUTDIR/daxfs-bench-$LABEL-$TS.log"
echo "### results: $JSON"
