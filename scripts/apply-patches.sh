#!/bin/bash
# Shared patch-set sync for the pristine-tagged source trees (build-qemu.sh,
# build-kernel.sh).  Usage:
#   apply-patches.sh <src-dir> <patches-dir> <stamp-file> [overlay-dir...]
#
# The stamp holds "<patch-set sha256> <HEAD sha>", both written right after
# a successful sync: the first is the sha256 chain over the patch files
# (content + names + count), the second bookmarks where that replay ended.
# A run skips only when the patch set is unchanged, HEAD is exactly that
# bookmark, and the tree is clean — so a replay that died halfway, an
# externally reset tree or hand edits can never be skipped as "in sync";
# they replay and heal instead.  Each replay touches the files the patches
# change, so the following ninja/kbuild step incrementally rebuilds those —
# the stamp is what keeps repeated builds from replaying at all.
#
# An overlay dir (relative to <src-dir>) is populated by the caller after
# the sync rather than by the patches — build-kernel.sh copies kernel/daxfs/
# into fs/daxfs.  It never counts as dirty, `git clean` leaves it alone, and
# a replay wipes it first so a patch that adds files there (an older patch
# set, say) cannot collide with what the last build laid down.
set -euo pipefail

# Callers may pass relative paths, but `git -C "$SRC" am "$patch_file"`
# resolves the patch file against $SRC, not the caller's CWD — normalize
# everything here so a bare `apply-patches.sh build/linux-7.3.8 patches/kernel
# build/.kernel-patch-stamp` from the repo root works.
SRC="$(cd "$1" && pwd)"
PATCHES_DIR="$(cd "$2" && pwd)"
mkdir -p "$(dirname "$3")"
STAMP_FILE="$(cd "$(dirname "$3")" && pwd)/$(basename "$3")"
# Identity for the `git am` committer fields.
GIT_ID=(-c user.name=asdax-build -c user.email=asdax@build.local -c commit.gpgsign=false)

shift 3
overlay_dirs=()
for d in "$@"; do
    d="${d#/}"; d="${d%/}"
    [ -n "$d" ] && [ "$d" != "." ] || { echo "invalid overlay dir: '$1'" >&2; exit 1; }
    overlay_dirs+=("$d")
done

patch_files=()
while IFS= read -r f; do patch_files+=("$f"); done < <(compgen -G "$PATCHES_DIR/*.patch" | sort)
stamp_now="$(for f in "${patch_files[@]}"; do sha256sum "$f"; done | sha256sum | cut -d' ' -f1)"

# `compile_commands.json` is dropped into the trees by the build scripts and
# `.clangd` holds local clangd flags; exclude both so neither counts as dirty
# or gets removed by `git clean`.  The overlay dirs are excluded for the same
# reason (a trailing slash makes each pattern a directory match).
# Resolve via git so linked worktrees (.git is a file, info/exclude lives in
# the common dir) work the same as standalone clones.
exclude_file="$(git -C "$SRC" rev-parse --git-path info/exclude)"
case "$exclude_file" in
    /*) ;;
    *) exclude_file="$SRC/$exclude_file" ;;
esac
mkdir -p "$(dirname "$exclude_file")"
exclude_patterns=(compile_commands.json .clangd "${overlay_dirs[@]/%//}")
for pattern in "${exclude_patterns[@]}"; do
    grep -qxF "$pattern" "$exclude_file" 2>/dev/null ||
        printf '%s\n' "$pattern" >> "$exclude_file"
done

stamp_old="$(cat "$STAMP_FILE" 2>/dev/null || true)"
old_set=""
old_head=""
read -r old_set old_head _ <<<"$stamp_old" || true
head_now="$(git -C "$SRC" rev-parse HEAD 2>/dev/null || true)"
dirty="$(git -C "$SRC" status --porcelain)"

if [ "$old_set" = "$stamp_now" ] && [ -n "$old_head" ] \
    && [ "$head_now" = "$old_head" ] && [ -z "$dirty" ]; then
    exit 0
fi

if [ "$old_set" != "$stamp_now" ]; then
    echo "patch set changed; resetting $SRC to pristine and replaying"
else
    echo "$SRC out of sync with the patch set; resetting to pristine and replaying"
fi
git -C "$SRC" "${GIT_ID[@]}" am --abort >/dev/null 2>&1 || true
# A crashed `git am` can leave state `am --abort` refuses to touch.
rm -rf "$SRC/.git/rebase-apply" "$SRC/.git/rebase-merge"
git -C "$SRC" reset --hard --quiet pristine
git -C "$SRC" clean -fdq
# `git clean` spares ignored files, so clear the overlay dirs by hand.
for d in "${overlay_dirs[@]}"; do
    rm -rf "$SRC/$d"
done

while IFS= read -r patch_file; do
    if ! git -C "$SRC" "${GIT_ID[@]}" am -q "$patch_file"; then
        echo "git am failed on $(basename "$patch_file"); the patch is stale against the series" >&2
        exit 1
    fi
    echo "applied $(basename "$patch_file")"
done < <(compgen -G "$PATCHES_DIR/*.patch" | sort)

printf '%s %s\n' "$stamp_now" "$(git -C "$SRC" rev-parse HEAD)" > "$STAMP_FILE"
