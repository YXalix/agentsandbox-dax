#!/bin/bash
# Download and build the arm64 guest kernel using the checked-in full config.
set -euo pipefail

KERNEL_VERSION="${KERNEL_VERSION:-7.3.8}"
KERNEL_SHA256="${KERNEL_SHA256:-92e118f37ec9971bb20f91144cc5907fac4af7899f60109681ce2462e0e22eec}"
# Published at https://cdn.kernel.org/pub/linux/kernel/v7.x/sha256sums.asc
KERNEL_URL="${KERNEL_URL:-https://mirrors.ustc.edu.cn/kernel.org/linux/kernel/v7.x/linux-${KERNEL_VERSION}.tar.xz}"
JOBS="${JOBS:-4}"

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
ARCHIVE="$ROOT/build/dl/linux-$KERNEL_VERSION.tar.xz"
SRC="$ROOT/build/linux-$KERNEL_VERSION"
OUT="$ROOT/build/linux-$KERNEL_VERSION-build"
# Identity for the pristine commit and the `git am` committer fields.
GIT_ID=(-c user.name=asdax-build -c user.email=asdax@build.local -c commit.gpgsign=false)

mkdir -p "$ROOT/build/dl" "$ROOT/build/kernel"
if [ ! -f "$ARCHIVE" ]; then
    curl -fsSL -o "$ARCHIVE.download" "$KERNEL_URL"
    mv "$ARCHIVE.download" "$ARCHIVE"
fi
echo "$KERNEL_SHA256  $ARCHIVE" | sha256sum -c -

# The source tree is a throwaway local git repo: the pristine tarball content
# is committed once and tagged `pristine`, then patches/kernel/*.patch are
# applied on top with `git am`.  Out-of-sync detection below recovers by
# `git reset --hard pristine` + full replay, which restores every file
# exactly — a dropped patch cannot leave its changes (or files it added)
# behind, and hand-edited sources are reverted too.
fresh_sources=false
if [ ! -d "$SRC/.git" ]; then
    rm -rf "$SRC"
    mkdir -p "$SRC"
    tar -xJf "$ARCHIVE" -C "$SRC" --strip-components=1
    git -C "$SRC" "${GIT_ID[@]}" init -q -b main
    git -C "$SRC" add -Af
    git -C "$SRC" "${GIT_ID[@]}" commit -qm "pristine linux-$KERNEL_VERSION"
    git -C "$SRC" tag pristine
    fresh_sources=true
fi

patch_files=("$ROOT"/patches/kernel/*.patch)
stamp_file="$ROOT/build/.kernel-patch-stamp"
stamp_now="$(for f in "${patch_files[@]}"; do sha256sum "$f"; done | sha256sum | cut -d' ' -f1)"
stamp_old="$(cat "$stamp_file" 2>/dev/null || true)"

sync_sources=false
if $fresh_sources; then
    echo "fresh sources; applying patch set"
    sync_sources=true
elif [ -n "$stamp_old" ] && [ "$stamp_old" != "$stamp_now" ]; then
    # The patch set changed.  The per-patch idempotency check below cannot
    # detect a *removed* patch: its hunks would still reverse-apply on files
    # it shares with the remaining patches, so its changes would silently
    # linger.  Reset to pristine and replay the whole set.
    echo "patch set changed; resetting $SRC to pristine and replaying"
    sync_sources=true
fi

if $sync_sources; then
    git -C "$SRC" am --abort >/dev/null 2>&1 || true
    git -C "$SRC" reset --hard --quiet pristine
    for patch_file in "${patch_files[@]}"; do
        git -C "$SRC" "${GIT_ID[@]}" am -q "$patch_file"
        echo "applied $(basename "$patch_file")"
    done
else
    # Stamp unchanged: each patch must be already applied (reverse check
    # passes) or is applied now (forward check passes).  A patch failing
    # both means the tree is out of sync with the set (hand-edited sources,
    # a crashed `git am`); recover with reset + full replay.
    git -C "$SRC" am --abort >/dev/null 2>&1 || true
    for patch_file in "${patch_files[@]}"; do
        if git -C "$SRC" apply --check "$patch_file"; then
            git -C "$SRC" "${GIT_ID[@]}" am -q "$patch_file"
            echo "applied $(basename "$patch_file")"
        elif ! git -C "$SRC" apply --check --reverse "$patch_file"; then
            echo "$SRC out of sync with the patch set; resetting to pristine and replaying"
            git -C "$SRC" am --abort >/dev/null 2>&1 || true
            git -C "$SRC" reset --hard --quiet pristine
            for patch_file in "${patch_files[@]}"; do
                git -C "$SRC" "${GIT_ID[@]}" am -q "$patch_file"
                echo "applied $(basename "$patch_file")"
            done
            break
        fi
    done
fi

printf '%s\n' "$stamp_now" > "$stamp_file"

mkdir -p "$OUT"
cp "$ROOT/kernel/aarch64-dax.config" "$OUT/.config"
make -C "$SRC" O="$OUT" ARCH=arm64 olddefconfig
make -C "$SRC" O="$OUT" ARCH=arm64 -j"$JOBS" Image
make -C "$SRC" O="$OUT" ARCH=arm64 -j"$JOBS" compile_commands.json
cp "$OUT/arch/arm64/boot/Image" "$ROOT/build/kernel/Image"
cp "$OUT/compile_commands.json" "$SRC/compile_commands.json"
echo "installed $ROOT/build/kernel/Image"
echo "installed $SRC/compile_commands.json"
