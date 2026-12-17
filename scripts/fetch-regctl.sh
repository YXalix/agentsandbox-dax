#!/bin/bash
# Download the pinned regctl binary used to pull OCI images (AgentENV keeps
# the same version in its setup dependency manifest).
set -euo pipefail

VERSION="${REGCTL_VERSION:-v0.11.5}"
SHA256_AMD64="${REGCTL_SHA256_AMD64:-c93aa7638749f5aaac1a8e01787321889c78f0101809bb2880343478d0ba0467}"
SHA256_ARM64="${REGCTL_SHA256_ARM64:-c4cf231e74cda685f1599f3d866b02b03c572e54b79ec8b062f32070b0ba4587}"

case "$(uname -m)" in
    x86_64) ARCH=amd64; DEFAULT_SHA256="$SHA256_AMD64" ;;
    aarch64 | arm64) ARCH=arm64; DEFAULT_SHA256="$SHA256_ARM64" ;;
    *) echo "unsupported architecture: $(uname -m)" >&2; exit 1 ;;
esac
SHA256="${REGCTL_SHA256:-$DEFAULT_SHA256}"

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
OUT="$ROOT/build/bin/regctl"
URL="https://github.com/regclient/regclient/releases/download/${VERSION}/regctl-linux-${ARCH}"

mkdir -p "$ROOT/build/bin"
if [ -x "$OUT" ] && echo "$SHA256  $OUT" | sha256sum -c - >/dev/null 2>&1; then
    exit 0
fi
curl -fsSL --retry 3 -o "$OUT.download" "$URL"
echo "$SHA256  $OUT.download" | sha256sum -c -
mv "$OUT.download" "$OUT"
chmod +x "$OUT"
