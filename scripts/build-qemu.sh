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

mkdir -p "$ROOT/build/dl" "$ROOT/build/bin"
if [ ! -f "$ARCHIVE" ]; then
    curl -fsSL -o "$ARCHIVE.download" "$QEMU_URL"
    mv "$ARCHIVE.download" "$ARCHIVE"
fi
echo "$QEMU_SHA256  $ARCHIVE" | sha256sum -c -

if [ ! -f "$SRC/configure" ]; then
    rm -rf "$SRC"
    mkdir -p "$SRC"
    tar -xJf "$ARCHIVE" -C "$SRC" --strip-components=1
fi

for patch_file in "$ROOT"/patches/qemu/*.patch; do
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
\cp -f "$OUT/qemu-system-aarch64" "$OUT/qemu-img" "$ROOT/build/bin/" </dev/null
\cp -f "$OUT/compile_commands.json" "$SRC/compile_commands.json" </dev/null
echo "installed $ROOT/build/bin/qemu-system-aarch64, qemu-img"
echo "installed $SRC/compile_commands.json"
