#!/bin/bash
# S4: overlayfs (lower = template files, upper = per sandbox) shared through
# virtiofs + DAX.  Checks page sharing between sandboxes and write isolation.
#   dev/overlay-smoke.sh [dax|nodax] [window, default 2G]
set -u
MODE="${1:-dax}"; WINDOW="${2:-2G}"
P="$(cd "$(dirname "$0")/.." && pwd)"
W="$P/build/ovl"; LOWER="$W/lower"
VFSD="${VFSD:-$P/target/debug/virtiofsd}"
QEMU="${QEMU:-$P/build/bin/qemu-system-aarch64}"

# --- initramfs with every busybox applet linked ---
R="$W/initfs"; rm -rf "$R"; mkdir -p "$R/bin" "$R/mnt/user" "$R/dev" "$R/proc" "$R/sys"
cp "$P/build/dl/busybox/busybox" "$R/bin/busybox"
for a in $("$R/bin/busybox" --list); do ln -sf busybox "$R/bin/$a"; done
cp "$P/dev/guest-test/ovl-init" "$R/init"; chmod 755 "$R/init"
mknod -m 600 "$R/dev/console" c 5 1 2>/dev/null
(cd "$R" && find . | cpio -o -H newc --quiet | gzip -9) > "$W/initramfs.cpio.gz"

# --- template files ---
rm -rf "$LOWER"; mkdir -p "$LOWER/small"
head -c 16M /dev/urandom > "$LOWER/f1.bin"
head -c 16M /dev/urandom > "$LOWER/f2.bin"
head -c 32M /dev/urandom > "$LOWER/f3.bin"
for i in $(seq 1 200); do head -c $((100 + i)) /dev/urandom > "$LOWER/small/$i.txt"; done
EXP_f1=$(md5sum "$LOWER/f1.bin" | cut -d' ' -f1)
EXP_f2=$(md5sum "$LOWER/f2.bin" | cut -d' ' -f1)
EXP_f3=$(md5sum "$LOWER/f3.bin" | cut -d' ' -f1)
# busybox sh sorts glob results by bytes; do the same on the host
EXP_small=$(LC_ALL=C ls "$LOWER/small" | sed "s|^|$LOWER/small/|" | xargs cat | md5sum | cut -d' ' -f1)
python3 -I - "$LOWER" <<'PY'
import os, sys
# Drop only these files' clean pages from the host page cache.
for root, _, files in os.walk(sys.argv[1]):
    for f in files:
        p = os.path.join(root, f)
        fd = os.open(p, os.O_RDONLY)
        os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        os.close(fd)
PY
cached() { awk '/^Cached/{print $2}' /proc/meminfo; }
resident() { fincore -n -b "$LOWER"/f1.bin "$LOWER"/f2.bin "$LOWER"/f3.bin 2>/dev/null | awk '$1 ~ /^[0-9]+$/ {s+=$1; n++} END{printf "%.1f MiB in %d files", s/1048576, n}'; }
echo "== mode=$MODE window=$WINDOW"
echo "host Cached before:           $(cached) kB | lower resident: $(resident)"

run() { # name role
    local name="$1" role="$2" d="$W/$1"
    mkdir -p "$d/upper" "$d/work" "$d/merged"
    mount -t overlay overlay -o "lowerdir=$LOWER,upperdir=$d/upper,workdir=$d/work" "$d/merged"
    local vf=(--socket-path "$d/vfsd.sock" --shared-dir "$d/merged") qa=()
    [ "$MODE" = dax ] && { vf+=(--dax-window-size "$WINDOW"); qa+=(,cache-size="$WINDOW"); }
    "$VFSD" "${vf[@]}" >"$d/vfsd.log" 2>&1 & local vpid=$!
    for _ in $(seq 100); do [ -S "$d/vfsd.sock" ] && break; sleep 0.1; done
    timeout 180 "$QEMU" -M virt -accel tcg -cpu max -smp 2 -m 1G \
      -object memory-backend-memfd,id=mem,size=1G,share=on -machine memory-backend=mem \
      -kernel "$P/build/kernel/Image" -initrd "$W/initramfs.cpio.gz" \
      -append "console=ttyAMA0 reboot=k panic=-1 aenv_role=$role $([ "$MODE" = nodax ] && echo aenv_dax=0)" \
      -chardev socket,id=char0,path="$d/vfsd.sock" \
      -device "vhost-user-fs-pci,chardev=char0,tag=rootfs${qa[*]}" \
      -display none -monitor none -serial "file:$d/console.log" -no-reboot >"$d/qemu.log" 2>&1 </dev/null
    local rc=$?
    kill "$vpid" 2>/dev/null; wait "$vpid" 2>/dev/null
    grep -E '^###' "$d/console.log" | sed "s/^/[$name] /"
    [ $rc -eq 0 ] && grep -q 'OVL-INIT DONE' "$d/console.log" || { echo "[$name] FAILED rc=$rc"; tail -3 "$d/qemu.log"; }
    umount "$d/merged"
}

run A read
echo "host Cached after A read:    $(cached) kB | lower resident: $(resident) | upper A: $(find "$W/A/upper" -type f | wc -l) files"
run B read
echo "host Cached after B read:    $(cached) kB | lower resident: $(resident) | upper B: $(find "$W/B/upper" -type f | wc -l) files"
run C write
echo "host Cached after C write:   $(cached) kB | upper C: $(cd "$W/C/upper" && find . -type f | sort | tr '\n' ' ')"
run D read
echo "host Cached after D read:    $(cached) kB"
echo "== expected md5: f1 $EXP_f1 | f2 $EXP_f2 | f3 $EXP_f3 | small $EXP_small"
echo "== lower f2 unchanged on host: $([ "$(md5sum "$LOWER/f2.bin" | cut -d' ' -f1)" = "$EXP_f2" ] && echo yes || echo NO) | lower file count: $(find "$LOWER" -type f | wc -l)"
