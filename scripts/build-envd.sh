#!/bin/bash
# Build static arm64 envd 0.6.1 from the pinned e2b-dev/infra source.
set -euo pipefail

ENVD_COMMIT="${ENVD_COMMIT:-56ac610509952ca559404450e65a002f8ac8d6fd}"
ENVD_SHA256="${ENVD_SHA256:-efe31032954bbec8a2afb9c23ae401c8777eb7f6f3cf23a6f05e2a215ac40b9e}"
ENVD_VERSION="${ENVD_VERSION:-0.6.1}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
ARCHIVE="$ROOT/build/dl/envd/infra-$ENVD_COMMIT.tar.gz"
SRC="$ROOT/build/envd-infra-$ENVD_COMMIT"
OUT="$ROOT/build/bin/envd"

[ -x "$OUT" ] && exit 0
command -v go >/dev/null 2>&1 || {
    echo "go is required to build envd $ENVD_VERSION (install the Go toolchain)" >&2
    exit 1
}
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
    CGO_ENABLED=0 GOOS=linux GOARCH=arm64 GOTOOLCHAIN="${GOTOOLCHAIN:-auto}" \
        go build -trimpath -buildvcs=false \
        -ldflags "-X=main.commitSHA=${ENVD_COMMIT:0:7} -s -w -buildid=" \
        -o "$OUT" .
)
case "$(uname -m)" in
    aarch64 | arm64)
        actual="$("$OUT" -version)"
        [ "$actual" = "$ENVD_VERSION" ] || {
            echo "envd version mismatch: $actual != $ENVD_VERSION" >&2
            exit 1
        }
        ;;
    *)
        go version -m "$OUT" | grep -Eq '^[[:space:]]*build[[:space:]]+GOARCH=arm64$' || {
            echo "envd build is not GOARCH=arm64" >&2
            exit 1
        }
        ;;
esac
echo "installed $OUT (envd $actual, commit ${ENVD_COMMIT:0:7})"
