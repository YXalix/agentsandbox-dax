#!/bin/bash
# Fetch the static busybox of the docker image busybox:1.37.0-musl straight
# from the registry, without a docker daemon.  The variant follows the guest
# arch (ASDAX_GUEST_ARCH, default host arch); pinned by manifest digest and
# the layer's content digest is verified.
set -euo pipefail

IMAGE_DIGEST="${BUSYBOX_IMAGE_DIGEST:-sha256:f6a95d611e0a8780fabdb2aec43e31275b2720dfefa3e41b16835bfc42454478}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
GUEST_ARCH="${ASDAX_GUEST_ARCH:-$(uname -m)}"
case "$GUEST_ARCH" in
    x86_64) BUSYBOX_ARCH=amd64 ;;
    aarch64|arm64) BUSYBOX_ARCH=arm64 ;;
    *)
        echo "unsupported guest arch: $GUEST_ARCH (ASDAX_GUEST_ARCH=aarch64|x86_64)" >&2
        exit 1
        ;;
esac
OUT="$ROOT/build/dl/busybox/busybox-$BUSYBOX_ARCH"

[ -x "$OUT" ] && exit 0
mkdir -p "$(dirname "$OUT")"
python3 -I - "$IMAGE_DIGEST" "$OUT" "$BUSYBOX_ARCH" <<'PY'
import hashlib, io, json, os, sys, tarfile, urllib.request

digest, out, arch = sys.argv[1], sys.argv[2], sys.argv[3]
repo, reg = "library/busybox", "https://registry-1.docker.io"

def get(url, headers=None):
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers or {}), timeout=120) as r:
        return r.read()

token = json.loads(get(f"https://auth.docker.io/token?service=registry.docker.io&scope=repository:{repo}:pull"))["token"]
headers = {
    "Authorization": f"Bearer {token}",
    "Accept": ", ".join([
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    ]),
}
index = json.loads(get(f"{reg}/v2/{repo}/manifests/{digest}", headers))
platform = next(m for m in index["manifests"]
                if m["platform"]["os"] == "linux" and m["platform"]["architecture"] == arch)
manifest = json.loads(get(f"{reg}/v2/{repo}/manifests/{platform['digest']}", headers))
(layer,) = manifest["layers"]
blob = get(f"{reg}/v2/{repo}/blobs/{layer['digest']}", headers)
actual = "sha256:" + hashlib.sha256(blob).hexdigest()
if actual != layer["digest"]:
    sys.exit(f"layer digest mismatch: {actual} != {layer['digest']}")
with tarfile.open(fileobj=io.BytesIO(blob)) as tf:
    data = tf.extractfile(tf.getmember("bin/busybox")).read()
with open(out, "wb") as f:
    f.write(data)
os.chmod(out, 0o755)
print(f"busybox: {out} ({len(data)} bytes, layer {layer['digest'][:19]})")
PY
