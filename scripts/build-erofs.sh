#!/bin/bash
# Download and build mkfs.erofs without installing host packages.
set -euo pipefail

VERSION="${EROFS_VERSION:-1.9.4}"
# Per-version archive digests (recorded from the official GitHub tag
# archives, cross-checked between the github.com and codeload endpoints).
# 1.9.4 is the default (adds --xattr-inode-digest for the erofs-ishare suite);
# 1.8.9 stays pinned for anyone needing the older mkfs via EROFS_VERSION.
# Unknown versions require EROFS_SHA256 explicitly.
case "$VERSION" in
    1.8.9) SHA256="${EROFS_SHA256:-145a6f7fe4941814d30099c3568448d37c819ccd030fc5bfbcaab21134e6176e}" ;;
    1.9.4) SHA256="${EROFS_SHA256:-7d135aa2550326a5acf20f53c518aea5a8900015ce50700044e40f818c31dd80}" ;;
    *) SHA256="${EROFS_SHA256:-}" ;;
esac
URL="${EROFS_URL:-https://github.com/erofs/erofs-utils/archive/refs/tags/v${VERSION}.tar.gz}"
JOBS="${JOBS:-4}"

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
ARCHIVE="$ROOT/build/dl/erofs-utils-$VERSION.tar.gz"
SRC="$ROOT/build/erofs-utils-$VERSION"
OUT="$ROOT/build/erofs-utils-$VERSION-build"
PREFIX="$ROOT/build/erofs-utils-install"
LIBTOOL_VERSION=2.4.7
LIBTOOL_SHA256=4f7f217f057ce655ff22559ad221a0fd8ef84ad1fc5fcb6990cecc333aa1635d
LIBTOOL_ARCHIVE="$ROOT/build/dl/libtool-$LIBTOOL_VERSION.tar.xz"
LIBTOOL_SRC="$ROOT/build/libtool-$LIBTOOL_VERSION"
LIBTOOL_OUT="$ROOT/build/libtool-$LIBTOOL_VERSION-build"
LIBTOOL_PREFIX="$ROOT/build/libtool-install"

mkdir -p "$ROOT/build/dl" "$ROOT/build/bin"
if [ ! -f "$LIBTOOL_ARCHIVE" ]; then
    curl -fsSL --retry 3 -o "$LIBTOOL_ARCHIVE.download" \
        "https://ftp.gnu.org/gnu/libtool/libtool-$LIBTOOL_VERSION.tar.xz"
    mv "$LIBTOOL_ARCHIVE.download" "$LIBTOOL_ARCHIVE"
fi
echo "$LIBTOOL_SHA256  $LIBTOOL_ARCHIVE" | sha256sum -c -
if [ ! -x "$LIBTOOL_PREFIX/bin/libtoolize" ]; then
    if [ ! -f "$LIBTOOL_SRC/configure" ]; then
        rm -rf "$LIBTOOL_SRC"
        mkdir -p "$LIBTOOL_SRC"
        tar -xJf "$LIBTOOL_ARCHIVE" -C "$LIBTOOL_SRC" --strip-components=1
    fi
    mkdir -p "$LIBTOOL_OUT"
    if [ ! -f "$LIBTOOL_OUT/Makefile" ]; then
        (cd "$LIBTOOL_OUT" && "$LIBTOOL_SRC/configure" --prefix="$LIBTOOL_PREFIX")
    fi
    make -C "$LIBTOOL_OUT" -j"$JOBS"
    make -C "$LIBTOOL_OUT" install
fi
export PATH="$LIBTOOL_PREFIX/bin:$PATH"
export ACLOCAL_PATH="$LIBTOOL_PREFIX/share/aclocal${ACLOCAL_PATH:+:$ACLOCAL_PATH}"

if [ ! -f "$ARCHIVE" ]; then
    curl -fsSL -o "$ARCHIVE.download" "$URL"
    mv "$ARCHIVE.download" "$ARCHIVE"
fi
if [ -z "$SHA256" ]; then
    echo "no pinned SHA256 for erofs-utils $VERSION; set EROFS_SHA256 explicitly" >&2
    exit 1
fi
echo "$SHA256  $ARCHIVE" | sha256sum -c -

if [ ! -f "$SRC/autogen.sh" ]; then
    rm -rf "$SRC"
    mkdir -p "$SRC"
    tar -xzf "$ARCHIVE" -C "$SRC" --strip-components=1
fi

if [ ! -f "$SRC/configure" ] || \
    [ ! -f "$SRC/config/compile" ] || \
    [ ! -f "$SRC/config/ar-lib" ] || \
    [ ! -f "$SRC/config/missing" ] || \
    [ ! -f "$SRC/config/install-sh" ] || \
    [ ! -f "$SRC/config/config.guess" ] || \
    [ ! -f "$SRC/config/config.sub" ]; then
    (cd "$SRC" && libtoolize --copy --force && ./autogen.sh)
fi
mkdir -p "$OUT"
cd "$OUT"
if [ ! -f Makefile ]; then
    "$SRC/configure" --prefix="$PREFIX" --disable-fuse
fi
make -j"$JOBS"
make install
cp "$PREFIX/bin/mkfs.erofs" "$ROOT/build/bin/mkfs.erofs"
