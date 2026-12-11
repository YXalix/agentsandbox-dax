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
# Identity for the pristine commit and the `git am` committer fields.
GIT_ID=(-c user.name=asdax-build -c user.email=asdax@build.local -c commit.gpgsign=false)

mkdir -p "$ROOT/build/dl" "$ROOT/build/bin"
if [ ! -f "$ARCHIVE" ]; then
    curl -fsSL -o "$ARCHIVE.download" "$QEMU_URL"
    mv "$ARCHIVE.download" "$ARCHIVE"
fi
echo "$QEMU_SHA256  $ARCHIVE" | sha256sum -c -

# Same mechanism as build-kernel.sh: pristine tarball content committed to a
# local git repo and tagged `pristine`, patches applied with `git am`, and any
# out-of-sync detection resets the tree exactly with `git reset --hard
# pristine` + full replay.  The stamp (unlike the kernel's, this is new) also
# catches a *removed* patch, which the dry-run check cannot see.
fresh_sources=false
if [ ! -d "$SRC/.git" ]; then
    rm -rf "$SRC"
    mkdir -p "$SRC"
    tar -xJf "$ARCHIVE" -C "$SRC" --strip-components=1
    git -C "$SRC" "${GIT_ID[@]}" init -q -b main
    git -C "$SRC" add -Af
    git -C "$SRC" "${GIT_ID[@]}" commit -qm "pristine qemu-$QEMU_VERSION"
    git -C "$SRC" tag pristine
    fresh_sources=true
fi

patch_files=("$ROOT"/patches/qemu/*.patch)
stamp_file="$ROOT/build/.qemu-patch-stamp"
stamp_now="$(for f in "${patch_files[@]}"; do sha256sum "$f"; done | sha256sum | cut -d' ' -f1)"
stamp_old="$(cat "$stamp_file" 2>/dev/null || true)"

sync_sources=false
if $fresh_sources; then
    echo "fresh sources; applying patch set"
    sync_sources=true
elif [ -n "$stamp_old" ] && [ "$stamp_old" != "$stamp_now" ]; then
    echo "patch set changed; resetting $SRC to pristine and replaying"
    sync_sources=true
fi

if $sync_sources; then
    git -C "$SRC" am --abort >/dev/null 2>&1 || true
    git -C "$SRC" reset --hard --quiet pristine
    for patch_file in "${patch_files[@]}"; do
        git -C "$SRC" "${GIT_ID[@]}" am -q "$patch_file"
        echo "applied $(basename "$patch_file")"
    done
else
    # Stamp unchanged: each patch must be already applied (reverse check
    # passes) or is applied now (forward check passes).  A patch failing
    # both means the tree is out of sync with the set (hand-edited sources,
    # a crashed `git am`); recover with reset + full replay.
    git -C "$SRC" am --abort >/dev/null 2>&1 || true
    for patch_file in "${patch_files[@]}"; do
        if git -C "$SRC" apply --check "$patch_file"; then
            git -C "$SRC" "${GIT_ID[@]}" am -q "$patch_file"
            echo "applied $(basename "$patch_file")"
        elif ! git -C "$SRC" apply --check --reverse "$patch_file"; then
            echo "$SRC out of sync with the patch set; resetting to pristine and replaying"
            git -C "$SRC" am --abort >/dev/null 2>&1 || true
            git -C "$SRC" reset --hard --quiet pristine
            for patch_file in "${patch_files[@]}"; do
                git -C "$SRC" "${GIT_ID[@]}" am -q "$patch_file"
                echo "applied $(basename "$patch_file")"
            done
            break
        fi
    done
fi

printf '%s\n' "$stamp_now" > "$stamp_file"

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
# Option ROMs in the relocated datadir (build/bin/../share/qemu): without
# them any default device (including the default NIC) aborts with
# `failed to find romfile "efi-virtio.rom"`.
mkdir -p "$ROOT/build/share/qemu"
find "$SRC/pc-bios" -maxdepth 1 -name '*.rom' -exec cp -f {} "$ROOT/build/share/qemu/" \;
echo "installed $ROOT/build/bin/qemu-system-aarch64, qemu-img"
echo "installed $ROOT/build/share/qemu (option ROMs)"
echo "installed $SRC/compile_commands.json"
