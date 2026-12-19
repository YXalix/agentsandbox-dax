#!/bin/bash
# Build the patched mkdaxfs image tool and install it as build/bin/mkdaxfs.
#
# build/dl/daxfs is a clone of upstream (DAXFS_REPO, default
# https://github.com/multikernel/daxfs) auto-fetched at DAXFS_COMMIT and
# tagged `pristine`.  build/daxfs-tools is a git worktree of that clone kept
# at pristine + patches/mkdaxfs/*.patch by scripts/apply-patches.sh — the
# same mechanism as the guest kernel and QEMU trees, so a stale or broken
# patch aborts loudly instead of silently skipping hunks inside an untracked
# repo subdirectory.  Patch series:
#   0001 mkdaxfs: accept a regular file as the -D/--dax target
#   0002 mkdaxfs: scale split builds past 4 GiB / 100k inodes
#
# The former host-side daxfs kernel module is gone: the guest mounts the
# in-tree fs/daxfs (sources in kernel/daxfs/) and nothing mounts daxfs on
# the host anymore.  mkdaxfs still builds from the upstream tree so its
# include/daxfs_format.h stays in lockstep with the guest's vendored copy.
set -euo pipefail
P="$(cd "$(dirname "$0")/.." && pwd)"
SRC="$P/build/dl/daxfs"
WORK="$P/build/daxfs-tools"
OUT="$P/build/bin/mkdaxfs"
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
    "$P/scripts/apply-patches.sh" "$WORK" "$P/patches/mkdaxfs" "$P/build/.mkdaxfs-patch-stamp"
}

build_tools() {
    # A checkout may carry ignored prebuilt binaries next to the sources;
    # drop them so make can never satisfy the target from an unpatched binary.
    rm -f "$WORK/tools/mkdaxfs" "$WORK/tools/daxfs-inspect"
    make -C "$WORK/tools" >/dev/null
}

install_tool() {
    mkdir -p "$P/build/bin"
    # Content-compare install: a no-op rebuild must not refresh the target
    # mtime (same pattern as build-kernel.sh / build-qemu.sh artifacts).
    cmp -s "$WORK/tools/mkdaxfs" "$OUT" || \cp -f "$WORK/tools/mkdaxfs" "$OUT" </dev/null
}

# Serialize worktree creation, patch replay and make across concurrent callers.
mkdir -p "$P/build"
exec 9>"$P/build/.mkdaxfs.lock"
flock 9

ensure_worktree
build_tools
install_tool
echo "### built $OUT"
