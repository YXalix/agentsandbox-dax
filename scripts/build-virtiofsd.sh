#!/bin/bash
# Build the locally maintained virtiofsd into build/bin/virtiofsd.
set -euo pipefail

JOBS="${JOBS:-4}"

ROOT="$(cd "$(dirname "$0")/.." && pwd)"

CARGO_TARGET_DIR="$ROOT/target" cargo build --release --manifest-path "$ROOT/Cargo.toml" -p virtiofsd -j"$JOBS"
mkdir -p "$ROOT/build/bin"
\cp -f "$ROOT/target/release/virtiofsd" "$ROOT/build/bin/virtiofsd" </dev/null
