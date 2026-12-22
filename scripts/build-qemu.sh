#!/bin/bash
# Download QEMU, apply the local DAX patches, and build the guest-facing
# system emulator. The guest arch follows the host (x86_64 / aarch64) and can
# be forced with ASDAX_GUEST_ARCH.
set -euo pipefail

QEMU_VERSION="${QEMU_VERSION:-11.1.4}"
QEMU_SHA256="${QEMU_SHA256:-2ec793f6eb71425797906837e05f7539df2ba580810d5bcfcbb06f2dc9b07458}"
QEMU_URL="${QEMU_URL:-https://download.qemu.org/qemu-${QEMU_VERSION}.tar.xz}"
JOBS="${JOBS:-4}"

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
. "$ROOT/scripts/arch.sh"
QEMU_BIN="$QEMU_EXE"
# The pc machine needs the full SeaBIOS / linuxboot firmware set for
# `-kernel` direct boot, not just the .rom option ROMs.
case "$GUEST_ARCH" in
    x86_64) QEMU_TARGET=x86_64-softmmu; INSTALL_FIRMWARE=all ;;
    aarch64) QEMU_TARGET=aarch64-softmmu; INSTALL_FIRMWARE=roms ;;
esac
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

# One target per build dir: a dir configured for another guest arch must be
# reconfigured from scratch (ninja would keep the old target's artifacts).
if [ -f "$OUT/build.ninja" ] && ! grep -q "$QEMU_BIN" "$OUT/build.ninja"; then
    echo "qemu target changed to $QEMU_TARGET; reconfiguring $OUT from scratch"
    rm -rf "$OUT"
fi
# seccomp is never used by asdax (-sandbox is not part of any invocation) and
# would pin the build to a host libseccomp: configure it out deterministically.
# A dir configured with seccomp keeps a hard ninja dependency on whatever
# libseccomp.so path configure resolved back then (it breaks when the file
# disappears, e.g. after a libseccomp-devel removal) -- reconfigure fresh.
if [ -f "$OUT/build.ninja" ] && grep -q libseccomp "$OUT/build.ninja"; then
    echo "qemu build dir was configured with seccomp; reconfiguring $OUT from scratch"
    rm -rf "$OUT"
fi
if [ ! -f "$OUT/build.ninja" ]; then
    mkdir -p "$OUT"
    cd "$OUT"
    "$SRC/configure" \
        --target-list=$QEMU_TARGET \
        --disable-docs \
        --disable-seccomp \
        --enable-virtfs \
        --enable-slirp
fi

ninja -C "$OUT" -j"$JOBS" "$QEMU_BIN" qemu-img
if [ ! -f "$OUT/compile_commands.json" ]; then
    ninja -C "$OUT" -t compdb > "$OUT/compile_commands.json"
fi
for bin in "$QEMU_BIN" qemu-img; do
    cmp -s "$OUT/$bin" "$ROOT/build/bin/$bin" ||
        \cp -f "$OUT/$bin" "$ROOT/build/bin/$bin" </dev/null
done
cmp -s "$OUT/compile_commands.json" "$SRC/compile_commands.json" ||
    \cp -f "$OUT/compile_commands.json" "$SRC/compile_commands.json" </dev/null
# Firmware in the relocated datadir (build/bin/../share/qemu): without the
# .rom option ROMs any default device aborts with `failed to find romfile`.
# x86 additionally needs the SeaBIOS / linuxboot / kvmvapic blobs for
# `-kernel` direct boot on the pc machine.
mkdir -p "$ROOT/build/share/qemu"
if [ "$INSTALL_FIRMWARE" = all ]; then
    find "$SRC/pc-bios" -maxdepth 1 -type f -exec cp -f {} "$ROOT/build/share/qemu/" \;
else
    find "$SRC/pc-bios" -maxdepth 1 -name '*.rom' -exec cp -f {} "$ROOT/build/share/qemu/" \;
fi
echo "installed $ROOT/build/bin/$QEMU_BIN, qemu-img"
echo "installed $ROOT/build/share/qemu (firmware)"
echo "installed $SRC/compile_commands.json"
