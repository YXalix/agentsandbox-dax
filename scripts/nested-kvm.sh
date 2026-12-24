#!/bin/bash
# Run a KVM-accelerated guest boot on a host without /dev/kvm.  An outer VM
# boots with TCG and virtualization=on, which gives it its own /dev/kvm, and
# the guest is started inside it with --accel kvm.  The outer VM runs the
# host's kernel (KVM must be built in) and chroots into read-only 9p exports of
# the host's /usr and /etc and of this checkout.
#   scripts/nested-kvm.sh
# TEST_CMD replaces the smoke test with a shell command; IMG overrides the
# inner guest kernel (must match the outer VM's arch, aarch64).
set -euo pipefail
P="$(cd "$(dirname "$0")/.." && pwd)"
W="$P/build/nested"
RELEASE="${RELEASE:-$(uname -r)}"
OUTER_KERNEL="${OUTER_KERNEL:-/boot/vmlinuz-$RELEASE}"
QEMU="${QEMU:-$P/build/bin/qemu-system-aarch64}"
BUSYBOX="${BUSYBOX:-$P/build/testroot/bin/busybox}"
SMP="${SMP:-4}"
MEM="${MEM:-4G}"
TIMEOUT="${TIMEOUT:-900}"
mkdir -p "$W"

R="$W/initfs"; rm -rf "$R"
mkdir -p "$R/bin" "$R/proc" "$R/sys" "$R/dev" "$R/mnt/state"
cp "$BUSYBOX" "$R/bin/busybox"
for a in $("$R/bin/busybox" --list); do ln -sf busybox "$R/bin/$a"; done
mknod -m 600 "$R/dev/console" c 5 1
# modprobe prints each module after its dependencies; keep that order.
mapfile -t MODULES < <(
    for m in virtio virtio_ring virtio_pci virtio_blk 9pnet 9pnet_virtio 9p ext4 \
        loop ublk_drv vhost_vsock; do
        modprobe -d / -S "$RELEASE" --show-depends "$m" 2>/dev/null || true
    done | sed -n 's|^insmod //\([^ ]*\.ko\).*|/\1|p' | awk '!seen[$0]++'
)
for m in "${MODULES[@]}"; do
    if [ -f "$m" ]; then
        mkdir -p "$R$(dirname "$m")"
        cp -fL "$m" "$R$m"
    elif [ -f "$m.xz" ]; then
        mkdir -p "$R$(dirname "$m")"
        xz -dc "$m.xz" >"$R$m"
    fi
done

# The inner guest boot smoke: a tiny aarch64 initramfs built up front (the
# outer VM runs a foreign-arch kernel, so anything it executes must match it),
# placed on the writable state disk for the inner scripts/guest-boot.sh run.  No
# applet symlinks: init calls /bin/busybox by absolute path only.
B="$W/inner-initfs"; rm -rf "$B"
mkdir -p "$B/bin" "$B/dev"
cp "$P/build/dl/busybox/busybox-arm64" "$B/bin/busybox"
mknod -m 600 "$B/dev/console" c 5 1
cat >"$B/init" <<'EOF'
#!/bin/sh
/bin/busybox echo "NESTED-KVM-BOOT-OK"
/bin/busybox poweroff -f
EOF
chmod 755 "$B/init"
(cd "$B" && find . | cpio -o -H newc --quiet | gzip -1) >"$W/inner-initramfs.cpio.gz"
cp "$W/inner-initramfs.cpio.gz" "$R/boot-inner.cpio.gz"

cat >"$R/nested-test.sh" <<EOF
#!/bin/bash
# Runs inside the outer VM's chroot.
set -u
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin HOME=/root
export ACCEL=kvm TIMEOUT=$TIMEOUT
cd $P
if [ -n $(printf '%q' "${TEST_CMD:-}") ]; then
    bash -c $(printf '%q' "${TEST_CMD:-}")
else
rm -rf /mnt/state/kvm-boot; mkdir -p /mnt/state/kvm-boot
IMG="\${IMG:-$P/build/kernel/Image}"
scripts/guest-boot.sh /mnt/state/kvm-boot "\$IMG" /mnt/state/boot-inner.cpio.gz \\
    "console=ttyAMA0 reboot=k panic=-1" "$TIMEOUT" "NESTED-KVM-BOOT-OK"; rc=\$?
echo "NESTED: guest console tail from /mnt/state/kvm-boot"
tail -n 40 /mnt/state/kvm-boot/console.log
exit \$rc
fi
EOF

cat >"$R/init" <<EOF
#!/bin/sh
export PATH=/bin
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t devtmpfs devtmpfs /dev
for m in ${MODULES[*]}; do insmod "\$m" || echo "NESTED: insmod \$m failed"; done
for _ in \$(seq 20); do [ -b /dev/vda ] && break; sleep 0.5; done
mount -t ext4 /dev/vda /mnt/state
mkdir -p /dev/pts /dev/shm
mount -t devpts devpts /dev/pts
mount -t tmpfs tmpfs /dev/shm
for t in sysusr sysetc repo; do
    mkdir -p "/mnt/\$t"
    mount -t 9p -o trans=virtio,version=9p2000.L,ro,cache=loose,msize=512000,access=any \
        "\$t" "/mnt/\$t" || echo "NESTED: 9p mount \$t failed"
done
R=/mnt/state/root
rm -rf "\$R"
for d in usr etc proc sys dev run tmp var/tmp var/lib var/log root home opt media \
    root/github/agentsandbox-dax mnt/state; do
    mkdir -p "\$R/\$d"
done
# The chroot root must be a mount (bind over "/" changes its propagation).
mount --bind "\$R" "\$R"
mount --bind /mnt/state "\$R/mnt/state"
mount --bind /mnt/sysusr "\$R/usr"; mount -o remount,ro,bind "\$R/usr"
mount --bind /mnt/sysetc "\$R/etc"; mount -o remount,ro,bind "\$R/etc"
ln -s usr/bin "\$R/bin"; ln -s usr/sbin "\$R/sbin"
ln -s usr/lib "\$R/lib"; ln -s usr/lib64 "\$R/lib64"
ln -s ../run "\$R/var/run"
mount --bind /mnt/repo "\$R/root/github/agentsandbox-dax"
mount --bind /dev "\$R/dev"
mkdir -p "\$R/dev/pts" "\$R/dev/shm"
mount --bind /dev/pts "\$R/dev/pts"
mount --bind /dev/shm "\$R/dev/shm"
mount -t proc proc "\$R/proc"
mount --bind /sys "\$R/sys"
cp /nested-test.sh "\$R/nested-test.sh"
cp /boot-inner.cpio.gz /mnt/state/boot-inner.cpio.gz
echo "NESTED: /dev/kvm: \$(ls -l /dev/kvm 2>&1)"
chroot "\$R" /bin/bash /nested-test.sh
echo "NESTED: test exit=\$?"
dmesg | grep -iE 'kvm|abort|syndrome|unsupported|unexpected' | tail -n 80
poweroff -f
EOF
chmod 755 "$R/init" "$R/nested-test.sh"
(cd "$R" && find . | cpio -o -H newc --quiet | gzip -1) >"$W/initramfs.cpio.gz"

if [ ! -f "$W/state.ext4" ]; then
    truncate -s 16G "$W/state.ext4"
    mkfs.ext4 -q -F "$W/state.ext4"
fi

STATUS=0
timeout $((TIMEOUT * 2 + 120)) "$QEMU" -M virt,virtualization=on \
  -accel tcg,thread="${TCG_THREAD:-single}" -cpu max -smp "$SMP" -m "$MEM" \
  -kernel "$OUTER_KERNEL" -initrd "$W/initramfs.cpio.gz" \
  -append "console=ttyAMA0 panic=-1 kvm-arm.mode=nvhe ${OUTER_APPEND:-}" \
  -fsdev local,id=sysusr,path=/usr,security_model=none,readonly=on \
  -device virtio-9p-pci,fsdev=sysusr,mount_tag=sysusr \
  -fsdev local,id=sysetc,path=/etc,security_model=none,readonly=on \
  -device virtio-9p-pci,fsdev=sysetc,mount_tag=sysetc \
  -fsdev local,id=repo,path="$P",security_model=none,readonly=on \
  -device virtio-9p-pci,fsdev=repo,mount_tag=repo \
  -drive "file=$W/state.ext4,if=none,id=state,format=raw,discard=unmap" \
  -device virtio-blk-pci,drive=state \
  -nic none -display none -monitor none -serial "file:$W/console.log" -no-reboot \
  >"$W/qemu.log" 2>&1 </dev/null || STATUS=$?
echo "outer qemu exit=$STATUS"
grep -E '^NESTED|smoke\.|qemu exit|TESTROOT INIT|FAILED|failed' "$W/console.log" | cut -c1-400 || true
echo "--- outer qemu stderr ---"; tail -5 "$W/qemu.log"
# The outer VM exits 0 either way; what matters is the test's own status.
if [ "$STATUS" -eq 0 ]; then
    STATUS=$(sed -n 's/^NESTED: test exit=\([0-9][0-9]*\).*/\1/p' "$W/console.log" | tr -d '\r' | tail -n 1)
    STATUS=${STATUS:-1}
fi
exit "$STATUS"
