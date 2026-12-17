#!/bin/bash
# Build the static envd 0.6.1 guest binary from the pinned e2b-dev/infra
# source. The target arch follows the guest arch (ASDAX_GUEST_ARCH, default
# host arch); both variants are cached side by side.
set -euo pipefail

ENVD_COMMIT="${ENVD_COMMIT:-56ac610509952ca559404450e65a002f8ac8d6fd}"
ENVD_SHA256="${ENVD_SHA256:-efe31032954bbec8a2afb9c23ae401c8777eb7f6f3cf23a6f05e2a215ac40b9e}"
ENVD_VERSION="${ENVD_VERSION:-0.6.1}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
GUEST_ARCH="${ASDAX_GUEST_ARCH:-$(uname -m)}"
case "$GUEST_ARCH" in
    x86_64) ENVD_GOARCH=amd64 ;;
    aarch64 | arm64) ENVD_GOARCH=arm64 ;;
    *) echo "unsupported guest arch: $GUEST_ARCH" >&2; exit 1 ;;
esac
ARCHIVE="$ROOT/build/dl/envd/infra-$ENVD_COMMIT.tar.gz"
SRC="$ROOT/build/envd-infra-$ENVD_COMMIT"
OUT="$ROOT/build/bin/envd-$ENVD_GOARCH"

[ -x "$OUT" ] && exit 0
if ! command -v go >/dev/null 2>&1; then
    GO_VERSION="${GO_VERSION:-1.26.12}"
    case "$(uname -m)" in
        x86_64)
            GO_ARCH=amd64
            GO_SHA256="${GO_SHA256:-625e6b3f7170876645a980a9c5813c1bba8b3182ba2d06f002b8dcbb599b9f1f}"
            ;;
        aarch64 | arm64)
            GO_ARCH=arm64
            GO_SHA256="${GO_SHA256:-f9d17b1a3568a74cf5ff519f43de64dd6b90460fb0fc875324b3df8aba991428}"
            ;;
        *) echo "unsupported architecture for Go: $(uname -m)" >&2; exit 1 ;;
    esac
    GO_ARCHIVE="$ROOT/build/dl/go/go${GO_VERSION}.linux-${GO_ARCH}.tar.gz"
    GO_PREFIX="$ROOT/build/toolchain"
    if [ ! -x "$GO_PREFIX/go/bin/go" ]; then
        mkdir -p "$(dirname "$GO_ARCHIVE")" "$GO_PREFIX"
        if [ ! -f "$GO_ARCHIVE" ]; then
            curl -fsSL --retry 3 -o "$GO_ARCHIVE.download" \
                "https://go.dev/dl/go${GO_VERSION}.linux-${GO_ARCH}.tar.gz"
            mv "$GO_ARCHIVE.download" "$GO_ARCHIVE"
        fi
        echo "$GO_SHA256  $GO_ARCHIVE" | sha256sum -c -
        rm -rf "$GO_PREFIX/go"
        tar -xzf "$GO_ARCHIVE" -C "$GO_PREFIX"
    fi
    export PATH="$GO_PREFIX/go/bin:$PATH"
fi
mkdir -p "$(dirname "$ARCHIVE")" "$(dirname "$OUT")"
if [ ! -f "$ARCHIVE" ]; then
    curl -fL --retry 3 -o "$ARCHIVE.download" \
        "https://github.com/e2b-dev/infra/archive/$ENVD_COMMIT.tar.gz"
    mv "$ARCHIVE.download" "$ARCHIVE"
fi
echo "$ENVD_SHA256  $ARCHIVE" | sha256sum -c -

if [ ! -f "$SRC/packages/envd/go.mod" ]; then
    rm -rf "$SRC"
    mkdir -p "$SRC"
    tar -xzf "$ARCHIVE" -C "$SRC" --strip-components=1
fi

(
    cd "$SRC/packages/envd"
    CGO_ENABLED=0 GOOS=linux GOARCH="$ENVD_GOARCH" GOTOOLCHAIN="${GOTOOLCHAIN:-auto}" \
        go build -trimpath -buildvcs=false \
        -ldflags "-X=main.commitSHA=${ENVD_COMMIT:0:7} -s -w -buildid=" \
        -o "$OUT" .
)
# Run the binary when the host can execute it natively, otherwise verify the
# recorded target arch from the build metadata.
case "$(uname -m)" in
    x86_64) host_goarch=amd64 ;;
    aarch64 | arm64) host_goarch=arm64 ;;
    *) host_goarch="" ;;
esac
if [ -n "$host_goarch" ] && [ "$host_goarch" = "$ENVD_GOARCH" ]; then
    actual="$("$OUT" -version)"
    [ "$actual" = "$ENVD_VERSION" ] || {
        echo "envd version mismatch: $actual != $ENVD_VERSION" >&2
        exit 1
    }
else
    go version -m "$OUT" | grep -Eq "^[[:space:]]*build[[:space:]]+GOARCH=$ENVD_GOARCH$" || {
        echo "envd build is not GOARCH=$ENVD_GOARCH" >&2
        exit 1
    }
fi
echo "installed $OUT (envd $ENVD_VERSION, GOARCH=$ENVD_GOARCH, commit ${ENVD_COMMIT:0:7})"
