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

if [ ! -f "$SRC/Makefile" ]; then
    rm -rf "$SRC"
    mkdir -p "$SRC"
    tar -xJf "$ARCHIVE" -C "$SRC" --strip-components=1
fi

mkdir -p "$OUT"
cp "$ROOT/kernel/aarch64-dax.config" "$OUT/.config"
make -C "$SRC" O="$OUT" ARCH=arm64 olddefconfig
make -C "$SRC" O="$OUT" ARCH=arm64 -j"$JOBS" Image
make -C "$SRC" O="$OUT" ARCH=arm64 -j"$JOBS" compile_commands.json
cp "$OUT/arch/arm64/boot/Image" "$ROOT/build/kernel/Image"
cp "$OUT/compile_commands.json" "$SRC/compile_commands.json"
echo "installed $ROOT/build/kernel/Image"
echo "installed $SRC/compile_commands.json"
