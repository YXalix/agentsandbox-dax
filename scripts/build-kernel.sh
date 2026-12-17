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

# The aarch64 cross build needs a cross toolchain (Arch:
# aarch64-linux-gnu-toolchain) or an explicit CROSS_COMPILE.
if [ "$(uname -m)" != "aarch64" ] && [ "$(uname -m)" != "arm64" ] \
    && [ -z "${CROSS_COMPILE:-}" ] \
    && ! command -v aarch64-linux-gnu-gcc >/dev/null 2>&1; then
    echo "aarch64 cross build needs aarch64-linux-gnu-gcc (or CROSS_COMPILE=<prefix>)" >&2
    exit 1
fi
if [ -n "${CROSS_COMPILE:-}" ]; then
    export CROSS_COMPILE
fi

mkdir -p "$ROOT/build/dl" "$ROOT/build/kernel"
if [ ! -f "$ARCHIVE" ]; then
    curl -fsSL -o "$ARCHIVE.download" "$KERNEL_URL"
    mv "$ARCHIVE.download" "$ARCHIVE"
fi
echo "$KERNEL_SHA256  $ARCHIVE" | sha256sum -c -

# The source tree is a throwaway local git repo: pristine tarball committed
# once and tagged `pristine`; scripts/apply-patches.sh then keeps the tree
# at exactly pristine + patches/ (patch-set sha256 stamp decides whether a
# reset-and-replay is needed at all) — a dropped patch cannot leave its
# changes (or files it added) behind, and hand-edited sources are reverted.
if [ ! -d "$SRC/.git" ]; then
    rm -rf "$SRC"
    mkdir -p "$SRC"
    tar -xJf "$ARCHIVE" -C "$SRC" --strip-components=1
    git -C "$SRC" "${GIT_ID[@]}" init -q -b main
    git -C "$SRC" add -Af
    git -C "$SRC" "${GIT_ID[@]}" commit -qm "pristine linux-$KERNEL_VERSION"
    git -C "$SRC" tag pristine
fi

"$ROOT/scripts/apply-patches.sh" "$SRC" "$ROOT/patches/kernel" "$ROOT/build/.kernel-patch-stamp"

mkdir -p "$OUT"
cp "$ROOT/kernel/aarch64-dax.config" "$OUT/.config"
make -C "$SRC" O="$OUT" ARCH=arm64 olddefconfig
make -C "$SRC" O="$OUT" ARCH=arm64 -j"$JOBS" Image
make -C "$SRC" O="$OUT" ARCH=arm64 -j"$JOBS" compile_commands.json
cmp -s "$OUT/arch/arm64/boot/Image" "$ROOT/build/kernel/Image" ||
    cp "$OUT/arch/arm64/boot/Image" "$ROOT/build/kernel/Image"
cmp -s "$OUT/compile_commands.json" "$SRC/compile_commands.json" ||
    cp "$OUT/compile_commands.json" "$SRC/compile_commands.json"
cmp -s "$ROOT/kernel/clangd.config" "$SRC/.clangd" ||
    cp "$ROOT/kernel/clangd.config" "$SRC/.clangd"
echo "installed $ROOT/build/kernel/Image"
echo "installed $SRC/compile_commands.json"
echo "installed $SRC/.clangd"
