#!/bin/bash
# End-to-end check that two pmem-mode sandboxes of one template share the
# read-only lower pages: build an EROFS template with seeded data files,
# run a serve on a dedicated port, boot two sandboxes from it, and let
# dev/pmem-shared-smoke.py prove the host-side sharing (fincore, pagemap,
# flat guest page cache) and the shared-loop MAP_PRIVATE guest RAM backend.
#
#   dev/pmem-shared-smoke.sh [template name, default pmem-shared]
#
# Uses KVM when /dev/kvm is writable, else TCG (x86_64 guests require KVM).
# Cleans up the sandboxes, the template and its serve unless
# PMEM_SHARED_KEEP=1 is set.
set -euo pipefail
P="$(cd "$(dirname "$0")/.." && pwd)"
. "$P/scripts/arch.sh"
ACCEL="${ACCEL:-$([ -w /dev/kvm ] && echo kvm || echo tcg)}"
TPL="${1:-pmem-shared}"
W="$P/build/pmem-shared"
ASDAX="$P/target/release/asdax"
API_PORT="${PMEM_SHARED_PORT:-8931}"
API_URL="http://127.0.0.1:$API_PORT"

SERVE_PID=""
cleanup() {
    if [ -z "${PMEM_SHARED_KEEP:-}" ] && [ -n "$SERVE_PID" ]; then
        kill "$SERVE_PID" 2>/dev/null || true
        wait "$SERVE_PID" 2>/dev/null || true
        "$ASDAX" template delete "$TPL" >/dev/null 2>&1 || true
    fi
}
trap cleanup EXIT

# --- rootfs: busybox testroot plus a 80 MiB data set every guest reads ---
if [ ! -x "$P/target/release/asdax" ]; then
    echo "missing $ASDAX; run make release" >&2
    exit 1
fi
"$P/scripts/mk-testroot.sh" "$W/rootfs"
mkdir -p "$W/rootfs/data"
head -c 32M /dev/urandom >"$W/rootfs/data/f1.bin"
head -c 32M /dev/urandom >"$W/rootfs/data/f2.bin"
head -c 16M /dev/urandom >"$W/rootfs/data/f3.bin"
echo "data set ready: $(du -sh "$W/rootfs/data" | cut -f1)"

# --- template: EROFS lower in a virtio-pmem device ---
"$ASDAX" template build \
    --rootfs "$W/rootfs" --name "$TPL" \
    --mode pmem --lower erofs --accel "$ACCEL" \
    --memory 512M --smp 2 --disk 1G --force

# --- serve on a port of its own (the pmem mode needs this binary) ---
RUST_LOG=info "$ASDAX" serve \
    --listen "127.0.0.1:$API_PORT" \
    --port-range 23100-23199 >"$W/serve.log" 2>&1 &
SERVE_PID=$!
for _ in $(seq 100); do
    NO_PROXY=127.0.0.1 no_proxy=127.0.0.1 \
        curl --noproxy '*' -fsS "$API_URL/health" >/dev/null 2>&1 && break
    sleep 0.2
done
echo "serve ready on $API_URL (pid $SERVE_PID)"

# --- two sandboxes, shared-page proof ---
ASDAX_API_URL="$API_URL" \
    uv run --with e2b==2.46.0 python3 -I "$P/dev/pmem-shared-smoke.py" "$TPL"
