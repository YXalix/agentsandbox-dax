#!/bin/bash
# Download QEMU, apply the local DAX patches, and build qemu-system-aarch64.
set -euo pipefail

QEMU_VERSION="${QEMU_VERSION:-11.1.4}"
QEMU_SHA256="${QEMU_SHA256:-2ec793f6eb71425797906837e05f7539df2ba580810d5bcfcbb06f2dc9b07458}"
QEMU_URL="${QEMU_URL:-https://download.qemu.org/qemu-${QEMU_VERSION}.tar.xz}"
JOBS="${JOBS:-4}"

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
ARCHIVE="$ROOT/build/dl/qemu-$QEMU_VERSION.tar.xz"
SRC="$ROOT/build/qemu-$QEMU_VERSION"
OUT="$ROOT/build/qemu-$QEMU_VERSION-build"
# Identity for the pristine commit and the `git am` committer fields.
GIT_ID=(-c user.name=asdax-build -c user.email=asdax@build.local -c commit.gpgsign=false)

mkdir -p "$ROOT/build/dl" "$ROOT/build/bin"
if [ ! -f "$ARCHIVE" ]; then
    curl -fsSL -o "$ARCHIVE.download" "$QEMU_URL"
    mv "$ARCHIVE.download" "$ARCHIVE"
fi
echo "$QEMU_SHA256  $ARCHIVE" | sha256sum -c -

# The source tree is a throwaway local git repo: pristine tarball committed
# once and tagged `pristine`; scripts/apply-patches.sh then keeps the tree
# at exactly pristine + patches/ (patch-set sha256 stamp decides whether a
# reset-and-replay is needed at all).
if [ ! -d "$SRC/.git" ]; then
    rm -rf "$SRC"
    mkdir -p "$SRC"
    tar -xJf "$ARCHIVE" -C "$SRC" --strip-components=1
    git -C "$SRC" "${GIT_ID[@]}" init -q -b main
    git -C "$SRC" add -Af
    git -C "$SRC" "${GIT_ID[@]}" commit -qm "pristine qemu-$QEMU_VERSION"
    git -C "$SRC" tag pristine
fi

"$ROOT/scripts/apply-patches.sh" "$SRC" "$ROOT/patches/qemu" "$ROOT/build/.qemu-patch-stamp"

if [ ! -f "$OUT/build.ninja" ]; then
    mkdir -p "$OUT"
    cd "$OUT"
    "$SRC/configure" \
        --target-list=aarch64-softmmu \
        --disable-docs \
        --enable-virtfs \
        --enable-slirp
fi

ninja -C "$OUT" -j"$JOBS" qemu-system-aarch64 qemu-img
if [ ! -f "$OUT/compile_commands.json" ]; then
    ninja -C "$OUT" -t compdb > "$OUT/compile_commands.json"
fi
for bin in qemu-system-aarch64 qemu-img; do
    cmp -s "$OUT/$bin" "$ROOT/build/bin/$bin" ||
        \cp -f "$OUT/$bin" "$ROOT/build/bin/$bin" </dev/null
done
cmp -s "$OUT/compile_commands.json" "$SRC/compile_commands.json" ||
    \cp -f "$OUT/compile_commands.json" "$SRC/compile_commands.json" </dev/null
# Option ROMs in the relocated datadir (build/bin/../share/qemu): without
# them any default device (including the default NIC) aborts with
# `failed to find romfile "efi-virtio.rom"`.
mkdir -p "$ROOT/build/share/qemu"
find "$SRC/pc-bios" -maxdepth 1 -name '*.rom' -exec cp -f {} "$ROOT/build/share/qemu/" \;
echo "installed $ROOT/build/bin/qemu-system-aarch64, qemu-img"
echo "installed $ROOT/build/share/qemu (option ROMs)"
echo "installed $SRC/compile_commands.json"
