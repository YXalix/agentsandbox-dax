#!/bin/bash
# Build / load the HOST-side daxfs kernel module.
#
# The in-tree DAXFS (patches/kernel/0007) only exists in the guest kernel.
# For host-side access to the same virtio-pmem backing this script builds
# the upstream out-of-tree module (build/dl/daxfs) against the running
# host kernel and applies patches/host-daxfs/*.patch on top — 0001 adds a
# path= mount source that vmaps a regular file's page-cache pages, so the
# host can mount the very file a guest's memory-backend-file maps.
#
#   dev/host-daxfs-module.sh build    # fresh copy + patch + make (idempotent)
#   dev/host-daxfs-module.sh load     # insmod (build if needed)
#   dev/host-daxfs-module.sh unload   # rmmod
#
# Module + source tree: build/host-daxfs-module/daxfs/daxfs.ko
set -euo pipefail
P="$(cd "$(dirname "$0")/.." && pwd)"
SRC="$P/build/dl/daxfs"
WORK="$P/build/host-daxfs-module"
KDIR="${KDIR:-/lib/modules/$(uname -r)/build}"
KO="$WORK/daxfs/daxfs.ko"

build() {
    [ -d "$SRC/daxfs" ] || { echo "daxfs upstream source missing: $SRC" >&2; exit 1; }
    [ -d "$KDIR" ] || { echo "host kernel headers missing: $KDIR" >&2; exit 1; }
    rm -rf "$WORK"
    mkdir -p "$WORK"
    \cp -rf "$SRC/daxfs" "$SRC/include" "$WORK/"
    for patch in "$P"/patches/host-daxfs/*.patch; do
        [ -e "$patch" ] || continue
        # WORK sits inside the main repo, where `git apply` would resolve
        # patch paths against the repo root and silently skip every hunk
        # ("Skipped patch ..."); GIT_CEILING_DIRECTORIES stops the repo
        # discovery so paths stay relative to WORK.
        (cd "$WORK" && GIT_CEILING_DIRECTORIES="$P" git apply "$patch")
    done
    # The ceiling trick is load-bearing; fail loudly if a patch ever
    # no-ops again (git apply skips already-looking-applied hunks with
    # rc 0 and no output).
    diff -q "$SRC/daxfs/super.c" "$WORK/daxfs/super.c" >/dev/null && {
        echo "module patches did not change the tree" >&2
        exit 1
    }
    make -C "$WORK/daxfs" KDIR="$KDIR" >/dev/null
    echo "### built $KO"
}

tools() {
    # Patched mkdaxfs/daxfs-inspect: build/dl/daxfs is pristine upstream,
    # patches/mkdaxfs adds loop-file support (regular file as -D target).
    [ -f "$WORK/tools/mkdaxfs" ] && { echo "### tools $WORK/tools"; return 0; }
    [ -f "$KO" ] || build
    rm -rf "$WORK/tools"
    # Reuse the patched include/ from build(); overwriting it with pristine
    # upstream headers would drop mut_epoch from daxfs_format.h.
    \cp -rf "$SRC/tools" "$WORK/"
    # Upstream ships prebuilt binaries next to the sources; drop them so
    # make cannot satisfy the target from the unpatched binary (git apply
    # keeps mtimes identical, so "mkdaxfs: mkdaxfs.c" looks up to date).
    rm -f "$WORK/tools/mkdaxfs" "$WORK/tools/daxfs-inspect"
    for patch in "$P"/patches/mkdaxfs/*.patch; do
        [ -e "$patch" ] || continue
        # Patch paths are relative to WORK (tools/…/include/…); the ceiling
        # keeps git apply from finding the main repo and silently skipping.
        (cd "$WORK" && GIT_CEILING_DIRECTORIES="$P" git apply "$patch")
    done
    # Same loud-failure guard as the module patches above.
    diff -q "$SRC/tools/mkdaxfs.c" "$WORK/tools/mkdaxfs.c" >/dev/null && {
        echo "mkdaxfs patches did not change the tree" >&2
        exit 1
    }
    make -C "$WORK/tools" >/dev/null
    echo "### tools $WORK/tools"
}

case "${1:-build}" in
build)
    build
    ;;
tools)
    tools
    ;;
load)
    [ -f "$KO" ] || build
    [ -d /sys/module/daxfs ] || insmod "$KO"
    ;;
unload)
    if [ -d /sys/module/daxfs ]; then
        rmmod daxfs
    fi
    ;;
*)
    echo "usage: $0 [build|tools|load|unload]" >&2
    exit 2
    ;;
esac
