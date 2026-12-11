#!/bin/bash
# Build a baseline kernel with one patch dropped, then restore the full set.
#
#   dev/kernel-ab.sh <patch name or number prefix, e.g. 0006> [--keep-baseline]
#
# The baseline Image lands in build/ab/<slug>/Image.  Without
# --keep-baseline the canonical (full patch set) kernel is rebuilt
# afterwards, so build/kernel/Image always ends up canonical.
#
# Relies on build-kernel.sh's stamp-based restore: dropping a patch changes
# the stamp and forces every file referenced by the remaining set to be
# re-restored from the pristine tarball, so the dropped patch's changes are
# really gone (files it alone touches are restored here explicitly).
set -euo pipefail
P="$(cd "$(dirname "$0")/.." && pwd)"
DROP="${1:?usage: dev/kernel-ab.sh <patch, e.g. 0006> [--keep-baseline]}"
KEEP="${2:-}"

MATCH="$(compgen -G "$P/patches/kernel/${DROP}*.patch" | head -1 || true)"
if [ -z "$MATCH" ]; then
    echo "no patch matches '$DROP' in patches/kernel/" >&2
    exit 1
fi
SLUG="$(basename "$MATCH" .patch)"
ARCHIVE="$(ls "$P"/build/dl/linux-*.tar.xz | head -1)"
KERNEL_TARBALL="$(basename "$ARCHIVE" .tar.xz)"
OUTDIR="$P/build/ab/$SLUG"
JOBS="${JOBS:-8}"
mkdir -p "$P/build/ab"

# Pristine-restore the files only the dropped patch touches; files shared
# with the remaining patches are covered by the stamp restore on rebuild.
mapfile -t dropped_files < <(
    sed -n "s|^--- a/|$KERNEL_TARBALL/|p" "$MATCH" | sort -u
)
mv -f "$MATCH" "$OUTDIR.patch.dropped"
restore_trap() {
    mv -f "$OUTDIR.patch.dropped" "$P/patches/kernel/$SLUG.patch" 2>/dev/null || true
}
trap restore_trap EXIT

if [ -d "$P/build/linux-7.3.8" ]; then
    tar -xJf "$ARCHIVE" -C "$P/build/linux-7.3.8" --strip-components=1 "${dropped_files[@]}"
fi
make -C "$P" kernel
mkdir -p "$OUTDIR"
cp -f "$P/build/kernel/Image" "$OUTDIR/Image"
echo "baseline saved: $OUTDIR/Image (patch $SLUG dropped)"

restore_trap
trap - EXIT

if [ "$KEEP" != "--keep-baseline" ]; then
    make -C "$P" kernel
    echo "canonical kernel restored: $P/build/kernel/Image"
fi
