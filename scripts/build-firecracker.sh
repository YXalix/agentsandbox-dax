#!/bin/bash
# Build Firecracker from source with the local DAX/ublk patches and install
# it as build/bin/firecracker.
#
# Same patch workflow as QEMU and mkdaxfs: build/dl/firecracker.git is a
# local clone (FIRECRACKER_REPO, default upstream firecracker-microvm) with
# the requested FIRECRACKER_REF tagged `pristine`; build/firecracker is a
# git worktree kept at pristine + patches/firecracker/*.patch by
# scripts/apply-patches.sh (stamp: build/.firecracker-patch-stamp).
#
# FIRECRACKER_REPO / FIRECRACKER_REF / FIRECRACKER_PATCHES_DIR override the
# source remote, tag/commit and patch directory.
#
# Release builds target <arch>-unknown-linux-musl so the binary is statically
# linked and picks up resources/seccomp/<target>.json (the GNU target falls
# back to an empty seccomp policy).  Toolchain selection in find_musl_gcc, in
# priority order: $CC_<target>, cross/musl gcc on PATH, a native musl prefix
# ($MUSL_PREFIX, /usr/local/musl, /opt/musl), and finally a pinned Bootlin
# musl toolchain fetched into build/toolchain/ -- the Bootlin tarballs are
# x86-64-hosted binaries, so that fallback only works on x86-64 hosts (on
# other hosts build a native musl from source instead).
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
. "$ROOT/scripts/arch.sh"

FIRECRACKER_REPO="${FIRECRACKER_REPO:-https://github.com/firecracker-microvm/firecracker}"
FIRECRACKER_REF="${FIRECRACKER_REF:-v1.19.0}"
PATCHES_DIR="${FIRECRACKER_PATCHES_DIR:-$ROOT/patches/firecracker}"
JOBS="${JOBS:-4}"
export RUSTUP_TOOLCHAIN="${RUSTUP_TOOLCHAIN:-stable}"

REPO_DIR="$ROOT/build/dl/firecracker.git"
WORK="$ROOT/build/firecracker"
STAMP="$ROOT/build/.firecracker-patch-stamp"
OUT="$ROOT/build/bin/firecracker"
TARGET="${GUEST_ARCH}-unknown-linux-musl"
T="${GUEST_ARCH}_unknown_linux_musl"
TU="$(printf '%s' "$T" | tr '[:lower:]' '[:upper:]')"

mkdir -p "$ROOT/build/dl" "$ROOT/build/bin" "$PATCHES_DIR"

if [ ! -d "$REPO_DIR" ]; then
    rm -rf "$REPO_DIR"
    git init -q --bare "$REPO_DIR"
fi
if ! git -C "$REPO_DIR" remote get-url origin >/dev/null 2>&1; then
    git -C "$REPO_DIR" remote add origin "$FIRECRACKER_REPO"
else
    git -C "$REPO_DIR" remote set-url origin "$FIRECRACKER_REPO"
fi

echo "### fetching $FIRECRACKER_REF from $FIRECRACKER_REPO"
git -C "$REPO_DIR" fetch -q --depth=1 origin "$FIRECRACKER_REF"
COMMIT="$(git -C "$REPO_DIR" rev-parse FETCH_HEAD^{commit})"

if [ -e "$WORK/.git" ] && ! git -C "$WORK" rev-parse --git-dir >/dev/null 2>&1; then
    rm -rf "$WORK"
fi
if [ ! -e "$WORK/.git" ]; then
    rm -rf "$WORK"
    git -C "$REPO_DIR" worktree prune
    git -C "$REPO_DIR" worktree add -q --detach "$WORK" "$COMMIT"
fi

if ! git -C "$REPO_DIR" rev-parse -q --verify refs/tags/pristine >/dev/null ||
    [ "$(git -C "$REPO_DIR" rev-parse refs/tags/pristine^{commit})" != "$COMMIT" ]; then
    git -C "$REPO_DIR" tag -f pristine "$COMMIT"
    # Force apply-patches.sh to reset the worktree onto the new pristine.
    rm -f "$STAMP"
fi

"$ROOT/scripts/apply-patches.sh" "$WORK" "$PATCHES_DIR" "$STAMP"

find_musl_gcc() {
    local var="CC_$T"
    if [ -n "${!var:-}" ]; then
        command -v "${!var}" || printf '%s\n' "${!var}"
        return
    fi
    local candidate
    for candidate in "${GUEST_ARCH}-linux-musl-gcc" "${GUEST_ARCH}-buildroot-linux-musl-gcc"; do
        if command -v "$candidate" >/dev/null 2>&1; then
            command -v "$candidate"
            return
        fi
    done
    if [ "$GUEST_ARCH" = "$(uname -m)" ] && command -v musl-gcc >/dev/null 2>&1; then
        command -v musl-gcc
        return
    fi
    # Bootlin tarballs are x86-64-hosted binaries, so on any other host they
    # fail with "Exec format error". Prefer a native musl install there (built
    # from musl source, e.g. --prefix=/usr/local/musl) and only fall through
    # to Bootlin on x86-64 hosts.
    local native
    for native in ${MUSL_PREFIX:+"$MUSL_PREFIX/bin/musl-gcc"} \
                  /usr/local/musl/bin/musl-gcc /opt/musl/bin/musl-gcc; do
        if [ -x "$native" ]; then
            printf '%s\n' "$native"
            return
        fi
    done
    if [ "$(uname -m)" != x86_64 ]; then
        {
            echo "### no usable musl-gcc on PATH and Bootlin toolchains are x86-64-hosted"
            echo "### binaries that cannot run on a $(uname -m) host. Build a native musl:"
            echo '###   curl -fsSL https://musl.libc.org/releases/musl-1.2.5.tar.gz | tar xz'
            echo '###   (cd musl-1.2.5 && ./configure --prefix=/usr/local/musl && make -j"$(nproc)" && make install)'
            echo "### or set MUSL_PREFIX to an existing native musl prefix"
        } >&2
        exit 1
    fi

    local bootlin_dir version sha256 archive tc_dir
    case "$GUEST_ARCH" in
        x86_64)
            bootlin_dir=x86-64
            version=x86-64--musl--stable-2025.08-1
            sha256=09fca3aa89540f1b01b5f4210d488cbeb00f522044c53e9989b1dd8a38076912
            ;;
        aarch64)
            bootlin_dir=aarch64
            version=aarch64--musl--stable-2025.08-1
            sha256=defba831ffa1175236f137069333e21ed46d4d19feb5080a90cf248b6fc2cb08
            ;;
    esac
    archive="$ROOT/build/dl/toolchain/$version.tar.xz"
    tc_dir="$ROOT/build/toolchain/musl-$GUEST_ARCH"
    if [ ! -x "$tc_dir/bin/${GUEST_ARCH}-buildroot-linux-musl-gcc" ]; then
        mkdir -p "$ROOT/build/dl/toolchain" "$ROOT/build/toolchain"
        if [ ! -f "$archive" ]; then
            echo "### fetching Bootlin musl toolchain $version" >&2
            curl -fsSL --retry 3 -o "$archive.download" \
                "https://toolchains.bootlin.com/downloads/releases/toolchains/$bootlin_dir/tarballs/$version.tar.xz"
            mv "$archive.download" "$archive"
        fi
        echo "$sha256  $archive" | sha256sum -c - >&2
        rm -rf "$tc_dir" "$ROOT/build/toolchain/$version"
        tar -xJf "$archive" -C "$ROOT/build/toolchain"
        mv "$ROOT/build/toolchain/$version" "$tc_dir"
    fi
    printf '%s\n' "$tc_dir/bin/${GUEST_ARCH}-buildroot-linux-musl-gcc"
}

MUSL_GCC="$(find_musl_gcc)"
TC_BIN="$(dirname "$MUSL_GCC")"
TC_PREFIX="${MUSL_GCC%-gcc}"

if command -v rustup >/dev/null 2>&1; then
    if ! rustup target list --installed --toolchain "$RUSTUP_TOOLCHAIN" | grep -qx "$TARGET"; then
        rustup target add --toolchain "$RUSTUP_TOOLCHAIN" "$TARGET"
    fi
fi

export "CC_$T=$MUSL_GCC"
export "CMAKE_C_COMPILER_$T=$MUSL_GCC"
export "CARGO_TARGET_${TU}_LINKER=$MUSL_GCC"
# A native musl install ships only bin/musl-gcc; skip prefix-derived g++ (no
# C++ sources in the Firecracker dep tree) and use host binutils for the rest
# (same-arch objects). Bootlin prefixes provide all of these.
if [ -x "$TC_PREFIX-g++" ]; then
    export "CXX_$T=$TC_PREFIX-g++" "CMAKE_CXX_COMPILER_$T=$TC_PREFIX-g++"
fi
if [ -x "$TC_PREFIX-ar" ]; then
    export "AR_$T=$TC_PREFIX-ar" "RANLIB_$T=$TC_PREFIX-ranlib"
else
    export "AR_$T=ar" "RANLIB_$T=ranlib"
fi

(
    cd "$WORK"
    CARGO_BUILD_JOBS="$JOBS" cargo build --release --locked -p firecracker --target "$TARGET"
)

BIN="$WORK/build/cargo_target/$TARGET/release/firecracker"
[ -f "$BIN" ] || BIN="$WORK/target/$TARGET/release/firecracker"
[ -f "$BIN" ] || { echo "firecracker binary not found under $WORK" >&2; exit 1; }

cmp -s "$BIN" "$OUT" || \cp -f "$BIN" "$OUT" </dev/null
echo "### installed $OUT ($("$OUT" --version | head -n 1), $TARGET)"
