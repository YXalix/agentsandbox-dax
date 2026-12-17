#!/bin/bash
# Build / load the HOST-side daxfs kernel module and patched mkdaxfs tools.
#
# build/dl/daxfs is a clone of upstream (DAXFS_REPO, default
# https://github.com/multikernel/daxfs) auto-fetched at DAXFS_COMMIT and
# tagged `pristine`.  build/host-daxfs-module is a git worktree of that
# clone kept at pristine + patches/host-daxfs/*.patch by
# scripts/apply-patches.sh — the same mechanism as the guest kernel and
# QEMU trees, so a stale or broken patch aborts loudly instead of silently
# skipping hunks inside an untracked repo subdirectory.
#
# Both daxfs.ko and tools/mkdaxfs build from this single patched worktree so
# they always share the same include/daxfs_format.h.  Patch series:
#   0001 path= mount source (vmaps a regular file's page-cache pages)
#   0002 d_revalidate + shared overlay mutation epoch (host 6.6 port)
#   0003 accept a block device as the path= mount source
#   0004 revalidate uncopied base dirents; never drop mountpoint dentries
#   0005 widen pcache backing page offset to 32 bits + O_LARGEFILE
#   0006 mkdaxfs: accept a regular file as the -D/--dax target
#   0007 mkdaxfs: scale split builds past 4 GiB / 100k inodes
#   0008 support Linux 6.14 through 7.3 host dcache and VFS APIs
#
#   dev/host-daxfs-module.sh build    # sync worktree + make module & tools
#   dev/host-daxfs-module.sh tools    # sync worktree + make tools only
#   dev/host-daxfs-module.sh load     # build + insmod (reloads if stale)
#   dev/host-daxfs-module.sh unload   # rmmod
#
# Module + source tree: build/host-daxfs-module/daxfs/daxfs.ko
set -euo pipefail
P="$(cd "$(dirname "$0")/.." && pwd)"
SRC="$P/build/dl/daxfs"
WORK="$P/build/host-daxfs-module"
KDIR="${KDIR:-/lib/modules/$(uname -r)/build}"
KO="$WORK/daxfs/daxfs.ko"
DAXFS_REPO="${DAXFS_REPO:-https://github.com/multikernel/daxfs}"
DAXFS_COMMIT="${DAXFS_COMMIT:-4831cfded6767eb692e1dddddde75f482bdba66e}"

ensure_upstream() {
    if [ ! -d "$SRC/.git" ]; then
        rm -rf "$SRC"
        mkdir -p "$SRC"
        git -C "$SRC" init -q -b main
        git -C "$SRC" remote add origin "$DAXFS_REPO"
    elif ! git -C "$SRC" remote get-url origin >/dev/null 2>&1; then
        git -C "$SRC" remote add origin "$DAXFS_REPO"
    fi
    if ! git -C "$SRC" cat-file -e "$DAXFS_COMMIT^{commit}" 2>/dev/null; then
        echo "### fetching daxfs $DAXFS_COMMIT from $(git -C "$SRC" remote get-url origin)"
        # Shallow-fetch the pinned commit; fall back to a full fetch for
        # remotes that disallow want-by-sha.
        git -C "$SRC" fetch -q --depth=1 origin "$DAXFS_COMMIT" ||
            git -C "$SRC" fetch -q origin
    fi
    git -C "$SRC" cat-file -e "$DAXFS_COMMIT^{commit}" 2>/dev/null || {
        echo "failed to fetch daxfs $DAXFS_COMMIT from $(git -C "$SRC" remote get-url origin)" >&2
        echo "set DAXFS_REPO=<mirror-url> or configure git http.proxy / https_proxy" >&2
        exit 1
    }
    if git -C "$SRC" rev-parse -q --verify refs/tags/pristine >/dev/null; then
        local pinned
        pinned="$(git -C "$SRC" rev-parse refs/tags/pristine^{commit})"
        [ "$pinned" = "$DAXFS_COMMIT" ] || {
            echo "pristine tag in $SRC points to $pinned, expected $DAXFS_COMMIT" >&2
            exit 1
        }
    else
        git -C "$SRC" tag pristine "$DAXFS_COMMIT"
    fi
}

ensure_worktree() {
    ensure_upstream

    # Replace a stale plain-directory copy or a broken worktree pointer.
    if [ -e "$WORK/.git" ] && ! git -C "$WORK" rev-parse --git-dir >/dev/null 2>&1; then
        rm -rf "$WORK"
    fi
    if [ ! -e "$WORK/.git" ]; then
        rm -rf "$WORK"
        git -C "$SRC" worktree prune
        git -C "$SRC" worktree add -q --detach "$WORK" pristine
    fi
    "$P/scripts/apply-patches.sh" "$WORK" "$P/patches/host-daxfs" "$P/build/.host-daxfs-patch-stamp"
}

build_tools() {
    # A checkout may carry ignored prebuilt binaries next to the sources;
    # drop them so make can never satisfy the target from an unpatched binary.
    rm -f "$WORK/tools/mkdaxfs" "$WORK/tools/daxfs-inspect"
    make -C "$WORK/tools" >/dev/null
}

ensure_kdir() {
    [ -d "$KDIR" ] || {
        echo "host kernel headers missing: $KDIR" >&2
        echo "install headers for $(uname -r) (linux-headers-$(uname -r) / kernel-devel-$(uname -r)) or set KDIR=<kernel-build-dir>" >&2
        exit 1
    }
}

build() {
    ensure_kdir
    ensure_worktree
    make -C "$WORK/daxfs" KDIR="$KDIR" >/dev/null
    build_tools
    echo "### built $KO"
}

tools() {
    ensure_worktree
    build_tools
    echo "### tools $WORK/tools"
}

load() {
    build
    local built_src loaded_src
    built_src="$(modinfo -F srcversion "$KO" 2>/dev/null || true)"
    loaded_src="$(cat /sys/module/daxfs/srcversion 2>/dev/null || true)"
    if [ -d /sys/module/daxfs ]; then
        if [ -n "$built_src" ] && [ "$built_src" = "$loaded_src" ]; then
            return 0
        fi
        # A force-killed serve leaves host daxfs workspaces mounted and
        # rmmod cannot succeed while any of them pins the module.  Unmount
        # the sandbox workspaces this repo owns (only sandbox workspaces live
        # under sandboxes/*/mnt; a live serve tears its own down in order).
        unmount_stale_workspaces
        echo "### reloading daxfs ($loaded_src -> $built_src)"
        rmmod daxfs || {
            echo "daxfs is still in use; unmount host daxfs workspaces first" >&2
            exit 1
        }
    fi
    insmod "$KO"
}

# Leftover `sandboxes/*/mnt` daxfs mounts of a crashed serve.  Best-effort:
# plain umount first, lazy umount if something still holds a reference.
unmount_stale_workspaces() {
    command -v findmnt >/dev/null || return 0
    local target
    while read -r target; do
        case "$target" in
            "$P"/build/state/sandboxes/*/mnt)
                echo "### unmounting leftover workspace $target"
                umount "$target" 2>/dev/null || umount -l "$target" ;;
        esac
    done < <(findmnt -rn -t daxfs -o TARGET)
}

# Serialize worktree creation, patch replay and make across concurrent callers.
mkdir -p "$P/build"
exec 9>"$P/build/.host-daxfs-module.lock"
flock 9

case "${1:-build}" in
build)
    build
    ;;
tools)
    tools
    ;;
load)
    load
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
