#!/bin/bash
# Download and build the guest kernel using the checked-in full config.
# The guest arch follows the host (x86_64 native / aarch64 cross) and can be
# forced with ASDAX_GUEST_ARCH=aarch64 for the cross-TCG flow.
set -euo pipefail

KERNEL_VERSION="${KERNEL_VERSION:-7.3.8}"
KERNEL_SHA256="${KERNEL_SHA256:-92e118f37ec9971bb20f91144cc5907fac4af7899f60109681ce2462e0e22eec}"
# Published at https://cdn.kernel.org/pub/linux/kernel/v7.x/sha256sums.asc
KERNEL_URL="${KERNEL_URL:-https://mirrors.ustc.edu.cn/kernel.org/linux/kernel/v7.x/linux-${KERNEL_VERSION}.tar.xz}"
JOBS="${JOBS:-4}"

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
OUT="$ROOT/build/linux-$KERNEL_VERSION-build"
GUEST_ARCH="${ASDAX_GUEST_ARCH:-$(uname -m)}"
case "$GUEST_ARCH" in
    x86_64)
        KERNEL_ARCH=x86_64
        KERNEL_CONFIG="$ROOT/kernel/x86_64-dax.config"
        KERNEL_TARGET=bzImage
        KERNEL_BIN="$OUT/arch/x86/boot/bzImage"
        ;;
    aarch64|arm64)
        KERNEL_ARCH=arm64
        KERNEL_CONFIG="$ROOT/kernel/aarch64-dax.config"
        KERNEL_TARGET=Image
        KERNEL_BIN="$OUT/arch/arm64/boot/Image"
        ;;
    *)
        echo "unsupported guest arch: $GUEST_ARCH (ASDAX_GUEST_ARCH=aarch64|x86_64)" >&2
        exit 1
        ;;
esac
ARCHIVE="$ROOT/build/dl/linux-$KERNEL_VERSION.tar.xz"
SRC="$ROOT/build/linux-$KERNEL_VERSION"
# The daxfs filesystem is real source in this repo (kernel/daxfs/), not a
# patch: it is copied into fs/daxfs/ of the patched tree after the patch set.
# ASDAX_DAXFS_SRC points the build at another copy (dev/kernel-ab.sh daxfs:<ref>).
DAXFS_SRC="${ASDAX_DAXFS_SRC:-$ROOT/kernel/daxfs}"
[ -f "$DAXFS_SRC/Makefile" ] || { echo "daxfs sources not found at $DAXFS_SRC" >&2; exit 1; }
DAXFS_SRC="$(cd "$DAXFS_SRC" && pwd)"
# Identity for the pristine commit and the `git am` committer fields.
GIT_ID=(-c user.name=asdax-build -c user.email=asdax@build.local -c commit.gpgsign=false)

if [ -z "${CROSS_COMPILE:-}" ] && [ "$KERNEL_ARCH" = arm64 ] \
    && [ "$(uname -m)" != "aarch64" ] && [ "$(uname -m)" != "arm64" ]; then
    if command -v aarch64-linux-gnu-gcc >/dev/null 2>&1; then
        CROSS_COMPILE=aarch64-linux-gnu-
    else
        TC_VERSION="${AARCH64_TOOLCHAIN_VERSION:-aarch64--glibc--stable-2025.08-1}"
        TC_SHA256="${AARCH64_TOOLCHAIN_SHA256:-dfb47eee874eef9e8a7fc042eee4e0a183f444b6bcde6a82fef8f009918389c9}"
        TC_ARCHIVE="$ROOT/build/dl/toolchain/$TC_VERSION.tar.xz"
        TC_DIR="$ROOT/build/toolchain/aarch64"
        if [ ! -x "$TC_DIR/bin/aarch64-buildroot-linux-gnu-gcc" ]; then
            mkdir -p "$ROOT/build/dl/toolchain" "$ROOT/build/toolchain"
            if [ ! -f "$TC_ARCHIVE" ]; then
                curl -fsSL --retry 3 -o "$TC_ARCHIVE.download" \
                    "https://toolchains.bootlin.com/downloads/releases/toolchains/aarch64/tarballs/$TC_VERSION.tar.xz"
                mv "$TC_ARCHIVE.download" "$TC_ARCHIVE"
            fi
            echo "$TC_SHA256  $TC_ARCHIVE" | sha256sum -c -
            rm -rf "$TC_DIR" "$ROOT/build/toolchain/$TC_VERSION"
            tar -xJf "$TC_ARCHIVE" -C "$ROOT/build/toolchain"
            mv "$ROOT/build/toolchain/$TC_VERSION" "$TC_DIR"
        fi
        CROSS_COMPILE="$TC_DIR/bin/aarch64-buildroot-linux-gnu-"
    fi
fi
if [ -n "${CROSS_COMPILE:-}" ]; then
    export CROSS_COMPILE
fi

if ! command -v bc >/dev/null 2>&1; then
    BC_VERSION=1.08.1
    BC_SHA256=515430115b3334c636317503460a0950dff79940aa3259ce2c1aa67c2881d023
    BC_ARCHIVE="$ROOT/build/dl/bc/bc-$BC_VERSION.tar.xz"
    BC_SRC="$ROOT/build/bc-$BC_VERSION"
    BC_OUT="$ROOT/build/bc-$BC_VERSION-build"
    BC_PREFIX="$ROOT/build/toolchain/bc"
    if [ ! -x "$BC_PREFIX/bin/bc" ]; then
        mkdir -p "$ROOT/build/dl/bc" "$ROOT/build/toolchain"
        if [ ! -f "$BC_ARCHIVE" ]; then
            curl -fsSL --retry 3 -o "$BC_ARCHIVE.download" \
                "https://ftp.gnu.org/gnu/bc/bc-$BC_VERSION.tar.xz"
            mv "$BC_ARCHIVE.download" "$BC_ARCHIVE"
        fi
        echo "$BC_SHA256  $BC_ARCHIVE" | sha256sum -c -
        if [ ! -f "$BC_SRC/configure" ]; then
            rm -rf "$BC_SRC"
            mkdir -p "$BC_SRC"
            tar -xJf "$BC_ARCHIVE" -C "$BC_SRC" --strip-components=1
        fi
        mkdir -p "$BC_OUT"
        if [ ! -f "$BC_OUT/Makefile" ]; then
            (cd "$BC_OUT" && "$BC_SRC/configure" --prefix="$BC_PREFIX")
        fi
        make -C "$BC_OUT" -j"$JOBS"
        make -C "$BC_OUT" install
    fi
    export PATH="$BC_PREFIX/bin:$PATH"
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
# fs/daxfs/ is the one exception: an overlay dir the script ignores and
# wipes on replay, filled from $DAXFS_SRC below.
if [ ! -d "$SRC/.git" ]; then
    rm -rf "$SRC"
    mkdir -p "$SRC"
    tar -xJf "$ARCHIVE" -C "$SRC" --strip-components=1
    git -C "$SRC" "${GIT_ID[@]}" init -q -b main
    git -C "$SRC" add -Af
    git -C "$SRC" "${GIT_ID[@]}" commit -qm "pristine linux-$KERNEL_VERSION"
    git -C "$SRC" tag pristine
fi

"$ROOT/scripts/apply-patches.sh" "$SRC" "$ROOT/patches/kernel" \
    "$ROOT/build/.kernel-patch-stamp" fs/daxfs

# Lay $DAXFS_SRC over fs/daxfs/.  Files are compared by content so an
# unchanged tree keeps its mtimes and kbuild stays incremental; a changed
# one gets a fresh mtime (never the source's — a git-archive extraction
# carries commit-time mtimes that would look older than the existing
# objects) so kbuild always rebuilds it.  Edits in the copy are overwritten
# here, the sources of truth are in $ROOT/kernel/daxfs.
DAXFS_DST="$SRC/fs/daxfs"
mkdir -p "$DAXFS_DST"
while IFS= read -r -d '' f; do
    [ -e "$DAXFS_SRC/${f#"$DAXFS_DST"/}" ] || rm -f "$f"
done < <(find "$DAXFS_DST" -type f -print0)
while IFS= read -r -d '' f; do
    rel="${f#"$DAXFS_SRC"/}"
    mkdir -p "$DAXFS_DST/$(dirname "$rel")"
    cmp -s "$f" "$DAXFS_DST/$rel" || \cp -f "$f" "$DAXFS_DST/$rel"
done < <(find "$DAXFS_SRC" -type f -print0)

# The build dir only holds one arch at a time: stale objects from a build of
# the other arch poison kbuild's incremental state (generated headers, offset
# files), so wipe it whenever the recorded arch differs.
mkdir -p "$OUT"
if [ -f "$OUT/.asdax-arch" ] && [ "$(cat "$OUT/.asdax-arch")" != "$KERNEL_ARCH" ]; then
    echo "guest arch changed to $KERNEL_ARCH; rebuilding $OUT from scratch"
    rm -rf "$OUT"
    mkdir -p "$OUT"
fi
printf '%s\n' "$KERNEL_ARCH" > "$OUT/.asdax-arch"
cp "$KERNEL_CONFIG" "$OUT/.config"
make -C "$SRC" O="$OUT" ARCH=$KERNEL_ARCH olddefconfig
make -C "$SRC" O="$OUT" ARCH=$KERNEL_ARCH -j"$JOBS" $KERNEL_TARGET
make -C "$SRC" O="$OUT" ARCH=$KERNEL_ARCH -j"$JOBS" compile_commands.json
cmp -s "$KERNEL_BIN" "$ROOT/build/kernel/Image" ||
    cp "$KERNEL_BIN" "$ROOT/build/kernel/Image"
cmp -s "$OUT/compile_commands.json" "$SRC/compile_commands.json" ||
    cp "$OUT/compile_commands.json" "$SRC/compile_commands.json"
cmp -s "$ROOT/kernel/clangd.config" "$SRC/.clangd" ||
    cp "$ROOT/kernel/clangd.config" "$SRC/.clangd"
echo "installed $ROOT/build/kernel/Image"
echo "installed $SRC/compile_commands.json"
echo "installed $SRC/.clangd"
