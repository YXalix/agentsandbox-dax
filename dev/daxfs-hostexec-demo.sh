#!/bin/bash
# Demo: AST-classified host/guest collaborative execution of one SWE-bench
# trajectory on a daxfs-split root filesystem.
#
# Pipeline:
#   E2B SDK (benchmark runner)            one trajectory's shell commands
#     -> asdax serve (proxy)               intercepts Process.Start
#        -> tree-sitter AST classify        Pure  -> run on the HOST against the
#                                             sandbox's daxfs workspace mount
#                                           else  -> replay to the guest envd
#     <- synthesized envd event stream      host results look like envd output
#
# The sandbox root IS a daxfs split image (region in virtio-pmem, file data on
# a read-only ublk-backed virtio-blk disk) that the host mounts at
# build/state/sandboxes/<id>/mnt, so host-run commands see exactly the files
# the guest sees (open-to-open coherence via d_revalidate).
#
#   dev/daxfs-hostexec-demo.sh [SUITE_DIR] [REPLAY_JSON]
#
# Defaults: SUITE_DIR=/root/openEuler/agent-workload-benchmark-suite,
# REPLAY=triggermesh__aws-event-sources-152 (32 steps, mostly find/grep/cat
# on /testbed plus go build/git diff).  The fabricated rootfs mirrors the
# /testbed layout that trajectory expects.  Requires root; ~6-10 min under
# TCG.  DEMO_KEEP=1 keeps the template and output for inspection.
# BACKING_PMEM=1 puts backing.img in a second shared read-only virtio-pmem
# device (--backing-pmem) and probes guest page cache before/after reading
# /testbed inside the guest.
set -euo pipefail
P="$(cd "$(dirname "$0")/.." && pwd)"
SUITE="${1:-/root/openEuler/agent-workload-benchmark-suite}"
REPLAY="${2:-$SUITE/artifacts/swe-bench/traces/replays/triggermesh__aws-event-sources-152.replay.json}"
TEMPLATE="swe-daxfs-demo"
PORT="${DEMO_PORT:-8123}"
BACKING_PMEM="${BACKING_PMEM:-0}"
D="$P/build/daxfs-hostexec-demo"
R="$D/rootfs"
OUT="$D/run"
SERVE_LOG="$D/serve.log"
BUSYBOX="$P/build/dl/busybox/busybox"
[ "$(id -u)" = 0 ] || { echo "need root (ublk + mounts)" >&2; exit 1; }
[ -f "$REPLAY" ] || { echo "trajectory not found: $REPLAY" >&2; exit 1; }
command -v uv >/dev/null || { echo "uv is required (suite venv)" >&2; exit 1; }

# ---- one-time artifacts -----------------------------------------------------
[ -x "$P/target/release/asdax" ] || make -C "$P" release
[ -f "$P/build/dl/busybox/busybox" ] || make -C "$P" busybox
"$P/dev/host-daxfs-module.sh" tools >/dev/null   # patched mkdaxfs (-D takes a file)
"$P/dev/host-daxfs-module.sh" load  >/dev/null   # host daxfs module (path= mount)

# ---- fabricated SWE-bench workspace ----------------------------------------
# The trajectory runs against /testbed, a Go module with three AWS adapters.
# Like the real SWE-bench images /testbed is a real directory (an absolute
# symlink would dangle on the host's workspace mount, and daxfs overlay
# replacement of a baked symlink loses the entry); /aws-event-sources is a
# relative symlink so it resolves on both sides.
rm -rf "$D"
mkdir -p "$R"/{bin,etc,root,tmp}
\cp -f "$BUSYBOX" "$R/bin/busybox"
for a in $("$BUSYBOX" --list); do ln -sf busybox "$R/bin/$a"; done
chmod 1777 "$R/tmp"

# PID 1 after pivot-init hands over: keep the guest alive; envd already runs
# under runsv from the tools drive.
cat > "$R/init" <<'EOF'
#!/bin/sh
export PATH=/bin
while :; do sleep 3600; done
EOF
chmod 755 "$R/init"

adapter_tree() { # dir name ticker
    local dir="$1" name="$2" ticker="$3"
    mkdir -p "$dir"
    cat > "$dir/adapter.go" <<EOF
package $name

import (
	"context"
	"fmt"
	"time"

	"github.com/triggermesh/aws-event-sources/pkg/adapter"
)

// envConfig holds the adapter's environment-driven config.
type envConfig struct {
	Interval time.Duration \`envconfig:"INTERVAL" default:"1m"\`
}

// adapter converts AWS events into CloudEvents.
type adapter struct {
	logger  adapter.Logger
	ticker  *time.Ticker
}

// NewAdapter constructs the adapter from environment variables.
func NewAdapter(ctx context.Context, env envConfig) adapter.Adapter {
	return &adapter{ticker: time.NewTicker(env.Interval)}
}

// Start runs the receive loop until the context is cancelled.
func (a *adapter) Start(ctx context.Context) error {
	for {
		select {
		case <-ctx.Done():
			a.ticker.Stop()
			return ctx.Err()
		case t := <-a.ticker.C:
			fmt.Println("tick", t)
		}
	}
}
EOF
    cat > "$dir/adapter_test.go" <<EOF
package $name

import (
	"context"
	"testing"
	"time"
)

func TestAdapterStartStop(t *testing.T) {
	a := NewAdapter(context.Background(), envConfig{Interval: time.Millisecond})
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- a.Start(ctx) }()
	cancel()
	if err := <-done; err != context.Canceled {
		t.Fatalf("expected context.Canceled, got %v", err)
	}
}
EOF
}

mkdir -p "$R/aws-event-sources"
cat > "$R/aws-event-sources/go.mod" <<'EOF'
module github.com/triggermesh/aws-event-sources

go 1.14
EOF
adapter_tree "$R/testbed/pkg/adapter/awsdynamodbsource" awsdynamodbsource dynamodb
adapter_tree "$R/testbed/pkg/adapter/awskinesissource" awskinesissource kinesis
adapter_tree "$R/testbed/pkg/adapter/awssqssource" awssqssource sqs
ln -sfn testbed "$R/aws-event-sources"

# ---- template: daxfs split rootfs -------------------------------------------
EXTRA_ARGS=()
[ "$BACKING_PMEM" = 1 ] && EXTRA_ARGS+=(--backing-pmem)
"$P/target/release/asdax" template build \
    --name "$TEMPLATE" --mode daxfs --rootfs "$R" \
    --memory 512M --smp 2 --force "${EXTRA_ARGS[@]}"
ls -la "$P/build/state/templates/$TEMPLATE/"

# ---- serve ------------------------------------------------------------------
if curl --noproxy '*' -fsS "http://127.0.0.1:$PORT/health" >/dev/null 2>&1; then
    echo "port $PORT already serves an asdax instance; set DEMO_PORT=<free port>" >&2
    exit 1
fi
rm -f "$SERVE_LOG"
( cd "$P" && RUST_LOG=info ASDAX_STATE_DIR="$P/build/state" \
    nohup ./target/release/asdax serve --listen "127.0.0.1:$PORT" \
        --port-range 26000-26010 > "$SERVE_LOG" 2>&1 & echo $! > "$D/serve.pid" )
for _ in $(seq 60); do
    curl --noproxy '*' -fsS "http://127.0.0.1:$PORT/health" >/dev/null 2>&1 && break
    sleep 0.5
done
curl --noproxy '*' -fsS "http://127.0.0.1:$PORT/health" >/dev/null

# ---- replay the trajectory through the E2B SDK ------------------------------
rm -rf "$OUT"
( cd "$SUITE" && E2B_API_KEY=local uv run -m benchmark.agent_replay.runner run \
    --mode continuous \
    --trajectory "$REPLAY" \
    --template "$TEMPLATE" \
    --api-url "http://127.0.0.1:$PORT" \
    --request-timeout-sec 300 --command-timeout-sec 600 \
    --skip-delays --no-observability \
    --output-dir "$OUT" )

# ---- report: per-step route + outcome ---------------------------------------
python3 - "$SERVE_LOG" "$OUT" "$REPLAY" <<'EOF'
import json, re, sys

serve_log, out, replay = sys.argv[1], sys.argv[2], sys.argv[3]
routes = []
line_re = re.compile(
    r'route="?(?P<route>[^"\s]+)"?.*?classification="?(?P<cls>[^"\s]+)"?'
    r'.*?reason="?(?P<reason>[^"\s]+)"?.*?command=(?P<cmd>.*)$'
)
for line in open(serve_log, errors="replace"):
    if "host file command observed" not in line:
        continue
    m = line_re.search(line)
    if m:
        routes.append(m.groupdict())

result_file = None
import glob
cands = glob.glob(f"{out}/tasks/*/replay-result.json")
if cands:
    result_file = cands[0]
steps = []
if result_file:
    data = json.load(open(result_file))
    steps = [s for s in data.get("steps", []) if "action" in s]

print(f"{'#':>3} {'route':<6} {'class':<8} {'exit':>5}  command")
print("-" * 100)
n_host = n_guest = 0
for i, r in enumerate(routes):
    step = steps[i] if i < len(steps) else {}
    exit_code = step.get("return_code")
    first_line = step.get("action", r["cmd"]).splitlines()[0]
    first_line = re.sub(
        r"^set \+o pipefail; ((?:export \w+=[^;]+; )+)", "", first_line
    )
    cmd = (first_line[:88] + "...") if len(first_line) > 90 else first_line
    mark = "HOST" if r["route"] == "host" else "guest"
    if r["route"] == "host":
        n_host += 1
    else:
        n_guest += 1
    print(f"{i:>3} {mark:<6} {r['cls']:<8} {str(exit_code):>5}  {cmd}")
print("-" * 100)
print(f"host-executed: {n_host}   guest-executed: {n_guest}   "
      f"({100*n_host/max(1,n_host+n_guest):.0f}% on host)")
if not result_file:
    print("WARNING: replay-result.json not found", file=sys.stderr)
    sys.exit(1)
data = json.load(open(result_file))
print(f"replay succeeded={data.get('succeeded')} commands={data.get('commands')}")
if not data.get("succeeded"):
    sys.exit(1)
EOF

# ---- guest page-cache probe on a fresh sandbox of the same template ---------
SB_ID=""
stop_serve() {
    local pat="asdax serve --listen 127.0.0.1:$PORT"
    [ -f "$D/serve.pid" ] && kill "$(cat "$D/serve.pid")" 2>/dev/null || true
    pkill -f "$pat" 2>/dev/null || true
    for _ in $(seq 25); do
        pgrep -f "$pat" >/dev/null 2>&1 || return 0
        sleep 0.2
    done
    pkill -9 -f "$pat" 2>/dev/null || true
    sleep 0.2
}
cleanup_on_error() {
    rc=$?
    [ "$rc" -eq 0 ] && return
    [ -n "${DEMO_KEEP:-}" ] && return
    if [ -n "$SB_ID" ]; then
        "$P/target/release/asdax" --api-url "http://127.0.0.1:$PORT" sandbox delete "$SB_ID" >/dev/null 2>&1 || true
    fi
    stop_serve
    "$P/target/release/asdax" template delete "$TEMPLATE" >/dev/null 2>&1 || true
}
trap cleanup_on_error EXIT
if [ -z "${SKIP_MEMPROBE:-}" ]; then
    SB_ID=$("$P/target/release/asdax" --api-url "http://127.0.0.1:$PORT" \
        sandbox create "$TEMPLATE" --timeout 300 | tail -1)
    echo "### guest page-cache probe (sandbox $SB_ID, backing_pmem=$BACKING_PMEM):"
    python3 - "$PORT" "$SB_ID" <<'EOF'
import base64, json, struct, sys, urllib.request

port, sb = sys.argv[1], sys.argv[2]

def run_guest(script):
    # $(...) keeps the classifier on the guest route; /proxy forwards to envd.
    script = ": $(true); " + script
    payload = json.dumps({"process": {"cmd": "/bin/sh", "args": ["-c", script]}}).encode()
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/proxy/process.Process/Start",
        data=b"\x00" + struct.pack(">I", len(payload)) + payload,
        headers={
            "content-type": "application/connect+json",
            "connect-protocol-version": "1",
            "e2b-sandbox-id": sb,
        },
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        raw = resp.read()
    out, err, code = b"", b"", None
    i = 0
    while i + 5 <= len(raw):
        ln = struct.unpack(">I", raw[i + 1:i + 5])[0]
        msg = json.loads(raw[i + 5:i + 5 + ln])
        i += 5 + ln
        ev = msg.get("event", {})
        if "data" in ev:
            out += base64.b64decode(ev["data"].get("stdout", ""))
            err += base64.b64decode(ev["data"].get("stderr", ""))
        if "end" in ev:
            end = ev["end"]
            code = end.get("exitCode")
            if code is None and end.get("exited"):
                status = end.get("status", "")
                code = int(status.rsplit(" ", 1)[-1]) if status.startswith("exit status ") else 1
    if code != 0:
        raise RuntimeError(f"guest command failed ({code}): {err.decode(errors='replace')}")
    return out.decode(errors="replace")

def mem(label):
    text = run_guest("awk '/^(MemFree|Cached|Buffers|MemAvailable):/{print $1,$2}' /proc/meminfo; "
                     "awk '/^nr_file_pages /{print $1,$2}' /proc/vmstat")
    vals = dict(line.split() for line in text.splitlines() if line.strip())
    print(f"  {label:<12} Cached={vals.get('Cached:')}kB Buffers={vals.get('Buffers:')}kB "
          f"MemFree={vals.get('MemFree:')}kB nr_file_pages={vals.get('nr_file_pages')}")
    return vals

run_guest("sync; echo 3 > /proc/sys/vm/drop_caches")
before = mem("before")
run_guest("find /testbed -type f -exec cat {} + > /dev/null; "
          "md5sum /testbed/pkg/adapter/*/*.go > /dev/null")
after = mem("after-read")
delta = int(after.get("Cached:", 0)) - int(before.get("Cached:", 0))
bdelta = int(after.get("Buffers:", 0)) - int(before.get("Buffers:", 0))
print(f"  guest Cached delta={delta} kB, Buffers delta={bdelta} kB after reading /testbed in guest "
      f"(baseline Cached is initramfs tmpfs: envd + busybox; block backing shows in Buffers)")
EOF
    "$P/target/release/asdax" --api-url "http://127.0.0.1:$PORT" sandbox delete "$SB_ID" >/dev/null
    SB_ID=""
fi

if [ -z "${DEMO_KEEP:-}" ]; then
    stop_serve
    "$P/target/release/asdax" template delete "$TEMPLATE" || true
else
    [ -n "$SB_ID" ] && "$P/target/release/asdax" --api-url "http://127.0.0.1:$PORT" sandbox delete "$SB_ID" >/dev/null || true
    echo "### kept: serve pid $(cat "$D/serve.pid"), template $TEMPLATE, output $OUT"
fi
trap - EXIT
echo "### DAXFS-HOSTEXEC-DEMO-OK"
