#!/bin/bash
# Fetch the static busybox of the docker image busybox:1.37.0-musl (arm64)
# straight from the registry, without a docker daemon.  Pinned by manifest
# digest; the layer's content digest is verified.
set -euo pipefail

IMAGE_DIGEST="${BUSYBOX_IMAGE_DIGEST:-sha256:a4b7bbbb14a7e50bec3f6cbc4e256c0c9b6792a7ae7062637bdfc25793817d4ff}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
OUT="$ROOT/build/dl/busybox/busybox"

[ -x "$OUT" ] && exit 0
mkdir -p "$(dirname "$OUT")"
python3 -I - "$IMAGE_DIGEST" "$OUT" <<'PY'
import hashlib, io, json, os, sys, tarfile, urllib.request

digest, out = sys.argv[1], sys.argv[2]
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
                if m["platform"]["os"] == "linux" and m["platform"]["architecture"] == "arm64")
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
