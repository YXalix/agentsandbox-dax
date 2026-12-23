#!/bin/bash
# Build Firecracker from source with the local DAX/ublk patches and install
# it as build/bin/firecracker.
#
# Same patch workflow as QEMU and mkdaxfs: build/dl/firecracker.git is a
# local clone (FIRECRACKER_REPO, default upstream firecracker-microvm) with
# the requested FIRECRACKER_REF tagged `pristine`; build/firecracker is a
# git worktree kept at pristine + patches/firecracker/*.patch by
# scripts/apply-patches.sh (stamp: build/.firecracker-patch-stamp).  The
# clone is shallow and keeps no resolvable ref for FIRECRACKER_REF, so each
# successful fetch records "<repo> <ref> <commit>" in its fetch-state file;
# later runs of the same ref skip the network entirely (FETCH_HEAD is
# parsed as a one-time migration path for clones predating that file).
#
# FIRECRACKER_REPO / FIRECRACKER_REF / FIRECRACKER_PATCHES_DIR override the
# source remote, tag/commit and patch directory.
#
# Release builds target <arch>-unknown-linux-musl so the binary is statically
# linked and picks up resources/seccomp/<target>.json (the GNU target falls
# back to an empty seccomp policy).  Everything the build needs is provisioned
# on demand into build/toolchain/, no root required:
#
# * musl-gcc, in find_musl_gcc priority order: $CC_<target>, cross/musl gcc on
#   PATH, a native musl prefix ($MUSL_PREFIX, /usr/local/musl, /opt/musl), a
#   pinned Bootlin musl toolchain (x86-64 hosts only -- the tarballs are
#   x86-64-hosted binaries), and finally musl built from source into
#   build/toolchain/musl-native when the guest arch matches the host.
# * kernel UAPI headers: native musl sysroots ship only libc headers (the
#   wrapper specs run -nostdinc) but userfaultfd-sys et al. need linux/*.h.
#   build/toolchain/musl-native gets them via `make headers_install` from the
#   pinned kernel tarball; a foreign musl (e.g. a distro package) falls back
#   to -idirafter /usr/include on CFLAGS_<target> when the host has
#   kernel-headers (idirafter keeps musl/gcc headers ahead of glibc's);
#   Bootlin sysroots bundle their own UAPI and pass the probe untouched.
# * libseccomp >= 2.6 (seccomp_export_bpf_mem): seccompiler's bindings.rs
#   carries #[link(name = "seccomp")], so every dependent link -- the host
#   build script's included -- needs the symbol resolvable at link time and
#   runtime.  Probe both; on failure the pinned release tarball is built
#   rootlessly into build/toolchain/ and sudo-installed into /usr/local
#   (the path seccompiler's build.rs already searches) plus an ldconfig
#   entry -- RUSTFLAGS cannot smuggle -L into host links (cargo drops it
#   when cross-compiling), so /usr/local is the one reliable hook.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
. "$ROOT/scripts/arch.sh"

FIRECRACKER_REPO="${FIRECRACKER_REPO:-https://github.com/firecracker-microvm/firecracker}"
FIRECRACKER_REF="${FIRECRACKER_REF:-v1.19.0}"
PATCHES_DIR="${FIRECRACKER_PATCHES_DIR:-$ROOT/patches/firecracker}"
JOBS="${JOBS:-4}"
export RUSTUP_TOOLCHAIN="${RUSTUP_TOOLCHAIN:-stable}"

# Provisioned from source when the host has no musl gcc (v1.2.6 tag on the
# github.com/kraj/musl mirror; the commit id pins the content).
MUSL_VERSION=1.2.6
MUSL_COMMIT=9fa28ece75d8a2191de7c5bb53bed224c5947417
# Release tarball (pre-generated configure, no autotools/gperf needed); hash
# of the official github.com/seccomp/libseccomp release download.
SECCOMP_VERSION=2.6.2
SECCOMP_SHA256=6b845d352c6d7887d8d134c43d86850d40f5dcee11ad1675c18197ae4d869d42
SECCOMP_URL="https://github.com/seccomp/libseccomp/releases/download/v${SECCOMP_VERSION}/libseccomp-${SECCOMP_VERSION}.tar.gz"
# Keep in sync with scripts/build-kernel.sh: only used for `make headers_install`.
KERNEL_VERSION="${KERNEL_VERSION:-7.3.8}"
KERNEL_SHA256="${KERNEL_SHA256:-92e118f37ec9971bb20f91144cc5907fac4af7899f60109681ce2462e0e22eec}"
KERNEL_URL="${KERNEL_URL:-https://mirrors.ustc.edu.cn/kernel.org/linux/kernel/v7.x/linux-${KERNEL_VERSION}.tar.xz}"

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

# Skip the network when the requested source is already in the local clone.
# A shallow fetch leaves no resolvable ref for FIRECRACKER_REF (only
# FETCH_HEAD and the locally-created pristine tag), so every successful
# fetch records "<repo-url> <ref> <commit>" in $STATE; FETCH_HEAD (which
# carries the same "tag '<ref>' of <url>" description) is parsed once as a
# migration path for clones predating the state file.
STATE="$REPO_DIR/fetch-state"

COMMIT=""
if [ -f "$STATE" ]; then
    read -r st_repo st_ref st_commit < "$STATE" || true
    if [ "${st_repo:-}" = "$FIRECRACKER_REPO" ] && [ "${st_ref:-}" = "$FIRECRACKER_REF" ] &&
        git -C "$REPO_DIR" cat-file -e "${st_commit:-}^{commit}" 2>/dev/null; then
        COMMIT="$st_commit"
    fi
fi
if [ -z "$COMMIT" ] && [ -s "$REPO_DIR/FETCH_HEAD" ]; then
    line="$(grep -F "'$FIRECRACKER_REF' of $FIRECRACKER_REPO" "$REPO_DIR/FETCH_HEAD" | head -n 1 || true)"
    fh_commit="$(printf '%s\n' "$line" | awk '{print $1}')"
    # FETCH_HEAD records the tag object for an annotated tag; peel to the
    # commit the pristine tag compares against.
    fh_commit="$(git -C "$REPO_DIR" rev-parse -q --verify "${fh_commit:-}^{commit}" 2>/dev/null)" || fh_commit=
    if [ "$(git -C "$REPO_DIR" rev-parse refs/tags/pristine^{commit} 2>/dev/null)" = "$fh_commit" ]; then
        COMMIT="$fh_commit"
    fi
fi

if [ -n "$COMMIT" ]; then
    echo "### $FIRECRACKER_REF ($COMMIT) already cached in $REPO_DIR, skipping fetch"
else
    echo "### fetching $FIRECRACKER_REF from $FIRECRACKER_REPO"
    git -C "$REPO_DIR" fetch -q --depth=1 origin "$FIRECRACKER_REF"
    COMMIT="$(git -C "$REPO_DIR" rev-parse FETCH_HEAD^{commit})"
fi
printf '%s %s %s\n' "$FIRECRACKER_REPO" "$FIRECRACKER_REF" "$COMMIT" > "$STATE"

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

# Does the given musl-gcc resolve kernel UAPI headers on its own?
musl_has_uapi() {
    printf '#include <linux/types.h>\n' | "$1" -E -x c - >/dev/null 2>&1
}

# curl to <dest>.download, verify the pinned sha256, move into place: a
# failed check never leaves an archive at <dest>.
fetch_pinned() {  # <url> <sha256> <dest>
    local url="$1" sha256="$2" dest="$3"
    echo "### fetching $(basename "$dest")" >&2
    curl -fsSL --retry 3 -o "$dest.download" "$url"
    echo "$sha256  $dest.download" | sha256sum -c - >&2
    mv "$dest.download" "$dest"
}

# Native musl built from the pinned mirror commit into build/toolchain/
# (no root) -- the Bootlin fallback below cannot run on non-x86-64 hosts.
build_native_musl() {
    local prefix="$ROOT/build/toolchain/musl-native"
    if [ -x "$prefix/bin/musl-gcc" ]; then
        printf '%s\n' "$prefix/bin/musl-gcc"
        return
    fi
    local src="$ROOT/build/toolchain/musl-$MUSL_VERSION-src"
    local bld="$ROOT/build/toolchain/musl-$MUSL_VERSION-build"
    local cc; cc="$(command -v gcc || command -v cc)"
    if [ ! -f "$src/Makefile" ]; then
        echo "### fetching musl $MUSL_VERSION ($MUSL_COMMIT) from github.com/kraj/musl" >&2
        rm -rf "$src"
        git clone -q --depth 1 --branch "v$MUSL_VERSION" https://github.com/kraj/musl "$src"
        [ "$(git -C "$src" rev-parse HEAD)" = "$MUSL_COMMIT" ] ||
            { echo "### musl mirror commit mismatch, refusing to build" >&2; exit 1; }
    fi
    mkdir -p "$bld"
    # find_musl_gcc runs under command substitution: everything but the final
    # gcc path must stay off stdout (>&2).
    (cd "$bld" && CC="$cc" "$src/configure" --prefix="$prefix") >&2
    make -C "$bld" -j"$JOBS" >&2
    make -C "$bld" install >&2
    printf '%s\n' "$prefix/bin/musl-gcc"
}

# Kernel UAPI headers into a writable musl prefix (kernel arch spellings
# differ from the guest arch).
install_kernel_uapi() {  # <musl prefix>
    local prefix="$1" archive src bld karch
    case "$GUEST_ARCH" in
        x86_64) karch=x86_64 ;;
        aarch64) karch=arm64 ;;
    esac
    archive="$ROOT/build/dl/linux-$KERNEL_VERSION.tar.xz"
    [ -f "$archive" ] || fetch_pinned "$KERNEL_URL" "$KERNEL_SHA256" "$archive"
    src="$ROOT/build/toolchain/linux-$KERNEL_VERSION-headers-src"
    bld="$ROOT/build/toolchain/linux-$KERNEL_VERSION-headers-build"
    if [ ! -f "$src/Makefile" ]; then
        echo "### extracting kernel source for UAPI headers" >&2
        rm -rf "$src" "$bld"
        mkdir -p "$src"
        tar -xJf "$archive" -C "$src" --strip-components=1
    fi
    make -C "$src" O="$bld" ARCH="$karch" INSTALL_HDR_PATH="$prefix" headers_install
}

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
        if [ "$GUEST_ARCH" = "$(uname -m)" ]; then
            build_native_musl
            return
        fi
        {
            echo "### no usable musl-gcc: Bootlin toolchains are x86-64-hosted and cannot run"
            echo "### on a $(uname -m) host, and a native musl cannot serve a $GUEST_ARCH guest."
            echo "### install a ${GUEST_ARCH}-linux-musl-gcc or set CC_$T / MUSL_PREFIX"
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
TC_PREFIX="${MUSL_GCC%-gcc}"

# Kernel UAPI probe: complete our own musl-native sysroot in place via
# headers_install; a foreign musl falls back to -idirafter /usr/include
# (rationale in the file header).
extra_cflags=""
if ! musl_has_uapi "$MUSL_GCC"; then
    case "$MUSL_GCC" in
        "$ROOT"/build/toolchain/musl-native/*)
            install_kernel_uapi "$(cd "$(dirname "$MUSL_GCC")/.." && pwd)"
            musl_has_uapi "$MUSL_GCC" ||
                { echo "### kernel UAPI headers_install did not fix the musl sysroot" >&2; exit 1; }
            echo "### installed kernel UAPI headers into build/toolchain/musl-native"
            ;;
        *)
            if [ -f /usr/include/linux/types.h ]; then
                extra_cflags="-idirafter /usr/include"
                echo "### musl sysroot lacks kernel UAPI; using -idirafter /usr/include"
            else
                echo "### $MUSL_GCC cannot find <linux/types.h> and /usr/include has no kernel-headers" >&2
                echo "### install kernel-headers or point CC_$T at a sysroot with kernel UAPI" >&2
                exit 1
            fi
            ;;
    esac
fi

if command -v rustup >/dev/null 2>&1; then
    if ! rustup target list --installed --toolchain "$RUSTUP_TOOLCHAIN" | grep -qx "$TARGET"; then
        rustup target add --toolchain "$RUSTUP_TOOLCHAIN" "$TARGET"
    fi
fi

export "CC_$T=$MUSL_GCC"
export "CMAKE_C_COMPILER_$T=$MUSL_GCC"
export "CARGO_TARGET_${TU}_LINKER=$MUSL_GCC"
if [ -n "$extra_cflags" ]; then
    # cc-crate build scripts honor CFLAGS_<target-normalized> (user values win).
    local_cflags_var="CFLAGS_$T"
    export "$local_cflags_var=${!local_cflags_var:+${!local_cflags_var} }$extra_cflags"
fi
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

# seccompiler's bindings.rs carries #[link(name = "seccomp")]: every link
# that includes the rlib -- the host build script's included -- needs
# seccomp_export_bpf_mem (libseccomp >= 2.6; distros ship 2.5.x or none)
# resolvable at link time AND runtime.  Probe both; on failure build the
# pinned release tarball rootlessly under build/toolchain/ and sudo-install
# it into /usr/local -- the path seccompiler's build.rs already searches --
# plus an ldconfig entry for the runtime lookup.  RUSTFLAGS cannot smuggle
# -L into host links (cargo drops it when cross-compiling), so /usr/local
# is the one reliable hook.
host_cc="$(command -v cc || command -v gcc)"
seccomp_probe="$ROOT/build/.seccomp-probe"
cat > "$seccomp_probe.c" <<'EOF'
int seccomp_export_bpf_mem(const void *ctx, void *buf, unsigned long *len);
int main(void) {
    void *volatile sym = (void *)&seccomp_export_bpf_mem;
    return sym == 0;
}
EOF
if ! "$host_cc" "$seccomp_probe.c" -o "$seccomp_probe.bin" -L/usr/local/lib -lseccomp >/dev/null 2>&1 ||
    ! "$seccomp_probe.bin" >/dev/null 2>&1; then
    archive="$ROOT/build/dl/libseccomp-$SECCOMP_VERSION.tar.gz"
    [ -f "$archive" ] || fetch_pinned "$SECCOMP_URL" "$SECCOMP_SHA256" "$archive"
    src="$ROOT/build/toolchain/libseccomp-$SECCOMP_VERSION-src"
    bld="$ROOT/build/toolchain/libseccomp-$SECCOMP_VERSION-build"
    echo "### building libseccomp $SECCOMP_VERSION into /usr/local (sudo install + ldconfig)"
    rm -rf "$src" "$bld"
    mkdir -p "$src" "$bld"
    tar -xzf "$archive" -C "$src" --strip-components=1
    (cd "$bld" && "$src/configure" --prefix=/usr/local && make -j"$JOBS")
    sudo -n make -C "$bld" install
    [ -f /etc/ld.so.conf.d/000-usr-local-lib.conf ] ||
        printf '/usr/local/lib\n' | sudo -n tee /etc/ld.so.conf.d/000-usr-local-lib.conf >/dev/null
    sudo -n ldconfig
fi
rm -f "$seccomp_probe.c" "$seccomp_probe.bin"

(
    cd "$WORK"
    # Recent Rust musl targets default to dynamic musl linking unless crt-static
    # is requested explicitly; Firecracker must be a self-contained static ELF.
    rustflags_var="CARGO_TARGET_${TU}_RUSTFLAGS"
    existing_rustflags="${!rustflags_var:-}"
    export "$rustflags_var=${existing_rustflags:+$existing_rustflags }-C target-feature=+crt-static"
    CARGO_BUILD_JOBS="$JOBS" cargo build --release --locked -p firecracker --target "$TARGET"
)

BIN="$WORK/build/cargo_target/$TARGET/release/firecracker"
[ -f "$BIN" ] || BIN="$WORK/target/$TARGET/release/firecracker"
[ -f "$BIN" ] || { echo "firecracker binary not found under $WORK" >&2; exit 1; }
file "$BIN" | grep -q "static" || {
    echo "### firecracker binary is not static (distro musl-gcc specs ignoring crt-static? set CC_$T to the Bootlin musl-gcc): $(file "$BIN")" >&2
    exit 1
}

cmp -s "$BIN" "$OUT" || \cp -f "$BIN" "$OUT" </dev/null
echo "### installed $OUT ($("$OUT" --version | head -n 1), $TARGET)"
