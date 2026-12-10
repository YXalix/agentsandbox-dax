#!/bin/bash
# Reproduce the shutdown hang with the test initramfs and dump QEMU's stacks.
set -u
P="$(cd "$(dirname "$0")/.." && pwd)"
D="$(mktemp -d "$P/build/hang.XXXXXX")"
VFSD="$P/target/debug/virtiofsd"
QEMU="${QEMU:-$P/build/bin/qemu-system-aarch64}"
WIN="${1:-2G}"

"$VFSD" --socket-path "$D/vfsd.sock" --shared-dir "$P/build/share" --dax-window-size "$WIN" >"$D/vfsd.log" 2>&1 &
VFSD_PID=$!
for _ in $(seq 100); do [ -S "$D/vfsd.sock" ] && break; sleep 0.1; done

"$QEMU" -M virt -accel tcg -cpu max -smp 2 -m 1G \
  -object memory-backend-memfd,id=mem,size=1G,share=on -machine memory-backend=mem \
  -kernel "$P/build/kernel/Image" -initrd "$P/build/test-initramfs.cpio.gz" \
  -append "console=ttyAMA0 reboot=k panic=-1 ip=dhcp" \
  -netdev user,id=n0 -device virtio-net-pci,netdev=n0 \
  -chardev socket,id=char0,path="$D/vfsd.sock" \
  -device "vhost-user-fs-pci,chardev=char0,tag=rootfs,cache-size=$WIN" \
  -display none -monitor none -serial "file:$D/console.log" -no-reboot \
  -qmp "unix:$D/qmp.sock,server=on,wait=off" \
  >"$D/qemu.log" 2>&1 </dev/null &
QEMU_PID=$!
echo "dir=$D qemu_pid=$QEMU_PID"
for _ in $(seq 400); do grep -q 'TEST-INIT DONE' "$D/console.log" 2>/dev/null && break; sleep 0.1; done
sleep 4
if kill -0 "$QEMU_PID" 2>/dev/null; then
    echo "HUNG: guest console tail:"; tail -3 "$D/console.log"
    echo "--- qemu threads ---"; ps -L -o tid,comm,pcpu,stat,wchan:24 -p "$QEMU_PID"
    echo "--- eu-stack ---"; eu-stack -p "$QEMU_PID" 2>&1 | cut -c1-220 | head -80
    kill -9 "$QEMU_PID"
else
    echo "guest powered off normally:"; tail -2 "$D/console.log"
fi
kill "$VFSD_PID" 2>/dev/null; wait "$VFSD_PID" 2>/dev/null
echo "--- qemu.log ---"; tail -5 "$D/qemu.log"
