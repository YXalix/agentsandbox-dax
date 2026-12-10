#!/usr/bin/env python3
"""S5: take the template snapshot while PID 1 waits at the gate, then restore
sandboxes from it.  Each sandbox gets its own overlay, virtiofsd and hostfwd
port.  Verifies: the gate is woken over the serial port, the root filesystem is
mounted and pivoted into, and envd answers through a hostfwd port that differs
from the template VM's.

    dev/snapshot_smoke.py [count] [window]
"""
import json, os, shutil, socket, subprocess, sys, time, urllib.request

P = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
D = os.path.join(P, "build", "snap")
VFSD = os.path.join(P, "build", "bin", "virtiofsd")
QEMU = os.environ.get("QEMU", os.path.join(P, "build", "bin", "qemu-system-aarch64"))
KERNEL = os.path.join(P, "build", "kernel", "Image")
INITRD = os.path.join(P, "build", "initramfs.cpio.gz")
COUNT = int(sys.argv[1]) if len(sys.argv) > 1 else 3
WINDOW = sys.argv[2] if len(sys.argv) > 2 else "2G"
TEMPLATE_PORT = 29901
SANDBOX_PORT = 29910


class Qmp:
    def __init__(self, path):
        self.s = socket.socket(socket.AF_UNIX)
        self.s.connect(path)
        self.f = self.s.makefile("rwb")
        self._greeting()
        self.cmd("qmp_capabilities")

    def _recv(self):
        return json.loads(self.f.readline())

    def _greeting(self):
        while True:
            if "QMP" in self._recv():
                return

    def cmd(self, execute, **args):
        msg = {"execute": execute}
        if args:
            msg["arguments"] = args
        self.f.write(json.dumps(msg).encode() + b"\n")
        self.f.flush()
        while True:
            reply = self._recv()
            if "return" in reply or "error" in reply:
                return reply

    def wait(self, fn, done, timeout, what):
        deadline = time.time() + timeout
        while time.time() < deadline:
            value = fn()
            if done(value):
                return value
            time.sleep(0.05)
        raise TimeoutError(f"timed out waiting for {what}")


def wait_for(path, needle, timeout):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with open(path, errors="replace") as f:
                if needle in f.read():
                    return
        except FileNotFoundError:
            pass
        time.sleep(0.1)
    raise TimeoutError(f"'{needle}' not in {os.path.basename(path)}")


def start_virtiofsd(name, shared, window=True):
    d = os.path.join(D, name)
    sock = os.path.join(d, "vfsd.sock")
    args = [VFSD, "--socket-path", sock, "--shared-dir", shared]
    if window:
        args += ["--dax-window-size", WINDOW]
    log = open(os.path.join(d, "vfsd.log"), "w")
    p = subprocess.Popen(args, stdout=log, stderr=log)
    for _ in range(200):
        if os.path.exists(sock):
            return p
        if p.poll() is not None:
            raise RuntimeError(f"virtiofsd for {name} exited: see {d}/vfsd.log")
        time.sleep(0.05)
    raise TimeoutError("virtiofsd socket")


def start_qemu(name, port, vfsd_sock, extra=()):
    d = os.path.join(D, name)
    args = [QEMU, "-M", "virt", "-accel", "tcg", "-cpu", "max", "-smp", "2", "-m", "1G",
            "-object", "memory-backend-memfd,id=mem,size=1G,share=on", "-machine", "memory-backend=mem",
            "-kernel", KERNEL, "-initrd", INITRD,
            "-append", "console=ttyAMA0 reboot=k panic=-1 aenv_gate=1 ip=dhcp",
            "-netdev", f"user,id=n0,hostfwd=tcp:127.0.0.1:{port}-:49983",
            "-device", "virtio-net-pci,netdev=n0",
            "-chardev", f"socket,id=char0,path={vfsd_sock}",
            "-device", f"vhost-user-fs-pci,chardev=char0,tag=rootfs,cache-size={WINDOW}",
            "-serial", f"file:{d}/console.log",
            "-serial", f"unix:{d}/gate.sock,server=on,wait=off",
            "-qmp", f"unix:{d}/qmp.sock,server=on,wait=off",
            "-display", "none", "-monitor", "none", "-no-reboot", *extra]
    log = open(os.path.join(d, "qemu.log"), "w")
    p = subprocess.Popen(args, stdout=log, stderr=log)
    for _ in range(200):
        if os.path.exists(os.path.join(d, "qmp.sock")):
            return p
        time.sleep(0.05)
    raise TimeoutError("qmp socket")


def console(name):
    with open(os.path.join(D, name, "console.log"), errors="replace") as f:
        return f.read()


def http_status(url):
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            return r.status
    except Exception as e:  # noqa: BLE001
        return repr(e)


def sh(*cmd):
    subprocess.run(cmd, check=True)


subprocess.run(["pkill", "-9", "-f", f"{VFSD} --socket-path"], check=False)
subprocess.run(["pkill", "-9", "-f", f"{QEMU} -M virt .* {D}/"], check=False)
with open("/proc/mounts") as f:
    for line in f:
        mnt = line.split()[1].replace("\\040", " ")
        if mnt.startswith(D + "/"):
            subprocess.run(["umount", "-l", mnt], check=False)
shutil.rmtree(D, ignore_errors=True)
troot = os.path.join(D, "troot")
for sub in ("bin", "etc", "proc", "dev", "sys", "run", "tmp", "var/log/agentenv"):
    os.makedirs(os.path.join(troot, sub), exist_ok=True)
shutil.copy(os.path.join(P, "build", "dl", "busybox", "busybox"), os.path.join(troot, "bin", "busybox"))
os.chmod(os.path.join(troot, "bin", "busybox"), 0o755)
for applet in subprocess.run([os.path.join(troot, "bin", "busybox"), "--list"], capture_output=True,
                             text=True, check=True).stdout.split():
    os.symlink("busybox" if applet == "sh" else "../bin/busybox" if False else "busybox",
               os.path.join(troot, "bin", applet))
open(os.path.join(troot, "etc", "marker"), "w").write("template-rootfs-v1\n")
open(os.path.join(troot, "init"), "w").write("""#!/bin/sh
export PATH=/bin
echo "### SANDBOX INIT RUNNING: rootfs=$(grep ' / ' /proc/mounts | cut -d' ' -f1,3) marker=$(cat /etc/marker | tr -d '\\n')"
echo "### cached: $(grep ^Cached /proc/meminfo | tr -s ' \\t' ' ')"
while :; do sleep 3600 & wait $!; done
""")
os.chmod(os.path.join(troot, "init"), 0o755)
os.makedirs(os.path.join(D, "empty"))
os.makedirs(os.path.join(D, "t"))

# ---- template ----
t0 = time.time()
vfsd = start_virtiofsd("t", os.path.join(D, "empty"))
qemu = start_qemu("t", TEMPLATE_PORT, os.path.join(D, "t", "vfsd.sock"))
wait_for(os.path.join(D, "t", "console.log"), "AENV_TEMPLATE_READY", 120)
ready = time.time() - t0
print(f"template: guest reached the gate after {ready:.1f}s; DAX window present: "
      f"{'Cache len' in console('t')}")
qmp = Qmp(os.path.join(D, "t", "qmp.sock"))
t1 = time.time()
print("stop:", qmp.cmd("stop"))
snap = os.path.join(D, "snapshot.vmstate")
print("migrate:", qmp.cmd("migrate", **{"uri": "file:" + snap}))
st = qmp.wait(lambda: qmp.cmd("query-migrate")["return"]["status"],
              lambda s: s in ("completed", "failed"), 300, "migrate")
print(f"migrate status: {st} in {time.time() - t1:.1f}s, snapshot size {os.path.getsize(snap) / 2**20:.1f} MiB")
print("status after migrate:", qmp.cmd("query-status")["return"]["status"])
qemu.kill(); qemu.wait(); vfsd.kill(); vfsd.wait()

# ---- sandboxes ----
for i in range(COUNT):
    name = f"sb{i}"
    d = os.path.join(D, name)
    for sub in ("upper", "work", "merged"):
        os.makedirs(os.path.join(d, sub))
    sh("mount", "-t", "overlay", "overlay", "-o",
       f"lowerdir={troot},upperdir={d}/upper,workdir={d}/work", f"{d}/merged")
    port = SANDBOX_PORT + i
    vfsd = start_virtiofsd(name, os.path.join(d, "merged"))
    t0 = time.time()
    qemu = start_qemu(name, port, os.path.join(d, "vfsd.sock"), ("-incoming", "defer"))
    qmp = Qmp(os.path.join(d, "qmp.sock"))
    print("migrate-incoming:", qmp.cmd("migrate-incoming", **{"uri": "file:" + snap}))
    qmp.wait(lambda: qmp.cmd("query-migrate")["return"]["status"], lambda s: s == "completed", 300,
             "incoming migration")
    # The source was stopped, so the destination stays paused after loading.
    qmp.cmd("cont")
    with socket.socket(socket.AF_UNIX) as g:
        g.connect(os.path.join(d, "gate.sock"))
        g.sendall(b"go\n")
    resumed = time.time() - t0
    wait_for(os.path.join(d, "console.log"), "SANDBOX INIT RUNNING", 120)
    init_up = time.time() - t0
    health = None
    deadline = time.time() + 120
    while time.time() < deadline:
        health = http_status(f"http://127.0.0.1:{port}/health")  # envd answers 204
        if health in (200, 204):
            break
        time.sleep(0.5)
    envd_up = time.time() - t0
    lines = [l for l in console(name).splitlines() if l.startswith("###") or "AENV_" in l]
    print(f"[{name}] port {port} (template used {TEMPLATE_PORT}): resume {resumed:.1f}s, init {init_up:.1f}s, "
          f"envd health {health} at {envd_up:.1f}s")
    for l in lines:
        print("    " + l[:200])
    qmp.cmd("quit")
    qemu.wait(timeout=30)
    vfsd.kill(); vfsd.wait()
    sh("umount", os.path.join(d, "merged"))
    upper = sorted(os.path.relpath(os.path.join(r, f), os.path.join(d, "upper"))
                   for r, _, fs in os.walk(os.path.join(d, "upper")) for f in fs)
    print(f"    upper after run: {upper}")
print("done")
