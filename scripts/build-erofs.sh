#!/bin/bash
# Download and build mkfs.erofs without installing host packages.
set -euo pipefail

VERSION="${EROFS_VERSION:-1.8.9}"
SHA256="${EROFS_SHA256:-145a6f7fe4941814d30099c3568448d37c819ccd030fc5bfbcaab21134e6176e}"
URL="${EROFS_URL:-https://github.com/erofs/erofs-utils/archive/refs/tags/v${VERSION}.tar.gz}"
JOBS="${JOBS:-4}"

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
ARCHIVE="$ROOT/build/dl/erofs-utils-$VERSION.tar.gz"
SRC="$ROOT/build/erofs-utils-$VERSION"
OUT="$ROOT/build/erofs-utils-$VERSION-build"
PREFIX="$ROOT/build/erofs-utils-install"

mkdir -p "$ROOT/build/dl" "$ROOT/build/bin"
if [ ! -f "$ARCHIVE" ]; then
    curl -fsSL -o "$ARCHIVE.download" "$URL"
    mv "$ARCHIVE.download" "$ARCHIVE"
fi
echo "$SHA256  $ARCHIVE" | sha256sum -c -

if [ ! -f "$SRC/autogen.sh" ]; then
    rm -rf "$SRC"
    mkdir -p "$SRC"
    tar -xzf "$ARCHIVE" -C "$SRC" --strip-components=1
fi

if [ ! -f "$SRC/configure" ]; then
    (cd "$SRC" && ./autogen.sh)
fi
mkdir -p "$OUT"
cd "$OUT"
if [ ! -f Makefile ]; then
    "$SRC/configure" --prefix="$PREFIX" --disable-fuse
fi
make -j"$JOBS"
make install
cp "$PREFIX/bin/mkfs.erofs" "$ROOT/build/bin/mkfs.erofs"
