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

mkdir -p "$ROOT/build/dl" "$ROOT/build/kernel"
if [ ! -f "$ARCHIVE" ]; then
    curl -fsSL -o "$ARCHIVE.download" "$KERNEL_URL"
    mv "$ARCHIVE.download" "$ARCHIVE"
fi
echo "$KERNEL_SHA256  $ARCHIVE" | sha256sum -c -

fresh_sources=false
if [ ! -f "$SRC/Makefile" ]; then
    rm -rf "$SRC"
    mkdir -p "$SRC"
    tar -xJf "$ARCHIVE" -C "$SRC" --strip-components=1
    fresh_sources=true
fi

patch_files=("$ROOT"/patches/kernel/*.patch)
stamp_file="$ROOT/build/.kernel-patch-stamp"
stamp_now="$(for f in "${patch_files[@]}"; do sha256sum "$f"; done | sha256sum | cut -d' ' -f1)"
stamp_old="$(cat "$stamp_file" 2>/dev/null || true)"

need_restore=false
if $fresh_sources; then
    :
elif [ -n "$stamp_old" ] && [ "$stamp_old" != "$stamp_now" ]; then
    # The patch set changed.  The dry-run idempotency check below cannot
    # detect a *removed* patch: its hunks would still reverse-apply on files
    # it shares with the remaining patches, so its changes would silently
    # linger.  On any stamp change, restore every file referenced by the
    # current set from the pristine tarball.
    need_restore=true
else
    # Safety net for hand-edited sources: any patch failing both the forward
    # and the reverse dry-run means the tree is out of sync with the set.
    for patch_file in "${patch_files[@]}"; do
        if ! patch -d "$SRC" -p1 --dry-run --silent <"$patch_file" >/dev/null 2>&1 &&
            ! patch -d "$SRC" -p1 -R --dry-run --silent <"$patch_file" >/dev/null 2>&1; then
            need_restore=true
            break
        fi
    done
fi

if $need_restore; then
    mapfile -t source_files < <(
        sed -n "s|^--- a/|linux-$KERNEL_VERSION/|p" "${patch_files[@]}" | sort -u
    )
    echo "patch set changed; restoring patched files from $(basename "$ARCHIVE")"
    tar -xJf "$ARCHIVE" -C "$SRC" --strip-components=1 "${source_files[@]}"
fi

for patch_file in "${patch_files[@]}"; do
    if patch -d "$SRC" -p1 --dry-run --silent <"$patch_file" >/dev/null 2>&1; then
        patch -d "$SRC" -p1 --silent <"$patch_file"
        echo "applied $(basename "$patch_file")"
    elif patch -d "$SRC" -p1 -R --dry-run --silent <"$patch_file" >/dev/null 2>&1; then
        echo "already applied: $(basename "$patch_file")"
    else
        echo "cannot apply $(basename "$patch_file") cleanly" >&2
        exit 1
    fi
done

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
