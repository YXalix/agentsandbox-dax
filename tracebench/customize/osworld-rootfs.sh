#!/usr/bin/env bash
# asdax template build --customize hook for the OSWorld desktop image:
#   osworld-customize-rootfs.sh <extracted-rootfs>
#
# The upstream rootfs comes from a VM disk install and ships a 4.4 GiB
# /swapfile. On the pmem lower+upper overlayfs, swapon's O_RDWR open copies
# the whole file into the per-sandbox upper before swapon(2) fails on DAX,
# stalling journal-flush and the desktop units past prepare.sh's 100 s gate.
# Drop swap, and widen the desktop unit/prepare budgets for cold TCG boots.
set -euo pipefail

ROOTFS=${1:?usage: osworld-customize-rootfs.sh ROOTFS}

if [[ -f "$ROOTFS/etc/fstab" ]]; then
    tmp=$(mktemp "$ROOTFS/etc/fstab.XXXXXX")
    awk '$1 ~ /^#/ || NF < 3 || $3 != "swap"' "$ROOTFS/etc/fstab" > "$tmp"
    cat "$tmp" > "$ROOTFS/etc/fstab"
    rm -f "$tmp"
fi
rm -f "$ROOTFS/swapfile"
if [[ -d "$ROOTFS/etc/systemd/system" ]]; then
    ln -sfn /dev/null "$ROOTFS/etc/systemd/system/swapfile.swap"
fi

for unit in \
    "$ROOTFS/opt/osworld/osworld-desktop.service" \
    "$ROOTFS/etc/systemd/system/osworld-desktop.service"; do
    if [[ -f "$unit" ]]; then
        sed -i 's/^TimeoutStartSec=.*/TimeoutStartSec=300/' "$unit"
    fi
done

prepare="$ROOTFS/opt/osworld/prepare.sh"
if [[ -f "$prepare" ]]; then
    sed -i 's/timeout 100 bash -c/timeout 300 bash -c/' "$prepare"
fi
