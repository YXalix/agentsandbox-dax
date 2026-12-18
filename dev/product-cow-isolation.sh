#!/bin/bash
# Root suite wrapper for the product-path self-test, so dev/selftest.sh can
# treat it like any other engine script (exit 0 / 97=skip / else fail).
# The actual test lives in crates/asdax/tests/cow_isolation_smoke.rs.
set -euo pipefail
P="$(cd "$(dirname "$0")/.." && pwd)"
[ "$(id -u)" = 0 ] || {
    echo "### SKIP: need root (rerun via sudo / dev/selftest.sh --all)" >&2
    exit 97
}
# sudo's secure_path resets PATH, so do not rely on `command -v cargo` alone.
CARGO="$(command -v cargo || true)"
if [ -z "$CARGO" ] && [ -x "$HOME/.cargo/bin/cargo" ]; then
    CARGO="$HOME/.cargo/bin/cargo"
fi
[ -n "$CARGO" ] || {
    echo "### SKIP: cargo not found (install the Rust toolchain)" >&2
    exit 97
}
cd "$P"
exec "$CARGO" test -p agentsandbox-dax --test cow_isolation_smoke -- --ignored --nocapture
