"""Lab guests: boot one, drive it through the agent, throw it away.

A lab guest is a busybox initramfs with the agent in it, plus whatever
devices a test asks for.  Nothing is baked in: a test boots the guest, then
mounts, formats, writes and measures through `vm.agent.exec(...)`, and pulls
its results out with `vm.agent.get(...)`.  Guests outlive the process that
started them and are named, so an interactive session can `lab up` once and
keep working with `lab exec`.  With SMOKE_KEEP set, a test that fails inside
`with Vm(...)` leaves its guest up to look at.

    with lab.vm.Vm("split", pmem=[("region.raw", False), ("backing.img", True)]) as vm:
        vm.agent.check("mount", "-t", "daxfs", "-o", f"phys={base},...", "none", "/mnt")

State lives under build/lab/<name>/ (console.log, qemu.log, vm.json).
"""

import http.client
import json
import os
import random
import shutil
import re
import signal
import socket
import subprocess
import sys
import time
from typing import Mapping, Optional, Sequence, Tuple

from .agent import Agent, AgentError
from .arch import ROOT, Arch, arch, default_accel, default_vmm, firecracker_binary

LAB_DIR = os.environ.get("LAB_DIR", os.path.join(ROOT, "build", "lab"))
MIB = 1 << 20
GIB = 1 << 30
"""pmem devices plug into memory slots, so the machine needs room reserved."""
PMEM_ALIGN = 128 * MIB


class VmError(Exception):
    """A guest could not be booted, or died."""


Device = Tuple[str, bool]


def _size_of(path: str) -> int:
    """Size of a file or block device."""
    fd = os.open(path, os.O_RDONLY)
    try:
        return os.lseek(fd, 0, os.SEEK_END)
    finally:
        os.close(fd)


def _tail(path: str, lines: int = 25) -> str:
    try:
        with open(path, errors="replace") as f:
            return "".join(f.readlines()[-lines:])
    except OSError:
        return ""


INIT_TEMPLATE = """\
#!/bin/sh
export PATH=/bin
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t devtmpfs devtmpfs /dev
exec >/dev/console 2>&1 </dev/console
{agent_start}
echo "### LAB-READY"
{init}
while :; do sleep 3600; done
"""


class Vm:
    def __init__(
        self,
        name: str = "default",
        *,
        memory: str = "1G",
        smp: int = 2,
        accel: Optional[str] = None,
        cpu: Optional[str] = None,
        kernel: Optional[str] = None,
        pmem: Sequence[Device] = (),
        disks: Sequence[Device] = (),
        append: str = "",
        init: str = "",
        transport: str = "vsock",
        boot_timeout: float = 120.0,
        files: Mapping[str, str] = {},
        replace: bool = False,
        vmm: Optional[str] = None,
    ):
        """`pmem` and `disks` take `(path, read_only)` pairs, in PCI order;
        `files` maps a guest path to a host file packed into the initramfs.
        `replace` boots over a guest of this name that is still up."""
        if not name or any(c in name for c in "/ \t\n"):
            raise VmError(f"invalid guest name {name!r}")
        if transport not in ("vsock", "serial"):
            raise VmError(f"unknown transport {transport!r} (vsock or serial)")
        self.vmm = vmm or default_vmm()
        if self.vmm not in ("qemu", "firecracker"):
            raise VmError(f"unknown VMM {self.vmm!r} (qemu or firecracker)")
        if self.vmm == "firecracker" and transport == "serial":
            raise VmError("firecracker has no virtio-serial; use --transport vsock")
        self.name = name
        self.memory = memory
        self.smp = smp
        self.accel = accel or ("kvm" if self.vmm == "firecracker" else default_accel())
        self.cpu = cpu or ("host" if self.accel == "kvm" else "max")
        self.kernel = kernel or os.path.join(ROOT, "build", "kernel", "Image")
        self.pmem = [tuple(d) for d in pmem]
        self.disks = [tuple(d) for d in disks]
        self.append = append
        self.init = init
        self.transport = transport
        self.boot_timeout = boot_timeout
        self.files = dict(files)
        self.replace = replace
        self.info: Arch = arch()
        self.dir = os.path.join(LAB_DIR, name)
        self.console = os.path.join(self.dir, "console.log")
        self.qemu_log = os.path.join(self.dir, "qemu.log")
        self.serial_socket = os.path.join(self.dir, "agent.sock")
        self.fc_log = os.path.join(self.dir, "firecracker.log")
        self.api_socket = os.path.join(self.dir, "fc.sock")
        self.vsock_socket = os.path.join(self.dir, "vsock.sock")
        self.registry = os.path.join(self.dir, "vm.json")
        self.pid: Optional[int] = None
        self.cid: Optional[int] = None
        self._proc: Optional[subprocess.Popen] = None
        self._agent: Optional[Agent] = None

    # ---- state ------------------------------------------------------------
    def _read_state(self) -> dict:
        with open(self.registry) as f:
            return json.load(f)

    @staticmethod
    def orphans() -> dict:
        """Running lab VMs by name, registry or not (argv says which guest)."""
        found = {}
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            try:
                with open(f"/proc/{entry}/cmdline", "rb") as f:
                    argv = f.read().split(b"\0")
            except OSError:
                continue
            if not argv:
                continue
            exe = os.path.basename(argv[0].decode(errors="replace"))
            for arg in argv:
                text = arg.decode(errors="replace")
                if exe.startswith("qemu-system") and text.startswith(f"file:{LAB_DIR}/") and text.endswith("/console.log"):
                    found[os.path.basename(os.path.dirname(text[5:]))] = int(entry)
                    break
                if exe == "firecracker" and text.startswith(f"{LAB_DIR}/") and text.endswith("/fc.sock"):
                    found[os.path.basename(os.path.dirname(text))] = int(entry)
                    break
        return found

    @classmethod
    def running(cls) -> list:
        """Guests that are up right now; registries of dead ones are dropped."""
        if not os.path.isdir(LAB_DIR):
            return []
        names = []
        for name in sorted(os.listdir(LAB_DIR)):
            vm = cls(name)
            if not os.path.exists(vm.registry):
                continue
            try:
                state = vm._read_state()
            except (OSError, ValueError):
                vm._forget()
                continue
            vm.pid = state.get("pid")
            if vm.alive():
                names.append(name)
            else:
                vm._forget()
        return names

    @classmethod
    def load(cls, name: str) -> "Vm":
        """The guest `name` as it was booted; it must still be up."""
        vm = cls(name)
        try:
            state = vm._read_state()
        except OSError as error:
            raise VmError(f"guest {name!r} is not up (python3 -m lab up --name {name})") from error
        for field in ("memory", "smp", "accel", "cpu", "kernel", "append", "init", "transport", "vmm"):
            setattr(vm, field, state.get(field, "qemu" if field == "vmm" else None))
        vm.pmem = [tuple(d) for d in state.get("pmem", ())]
        vm.disks = [tuple(d) for d in state.get("disks", ())]
        vm.pid = state["pid"]
        vm.cid = state.get("cid")
        if not vm.alive():
            vm._forget()
            raise VmError(f"guest {name!r} exited; its console is {vm.console}")
        return vm

    def alive(self) -> bool:
        """Whether QEMU still runs; an exited child counts as gone."""
        if self.pid is None:
            return False
        if self._proc is not None:
            # poll() also reaps: os.kill(pid, 0) would keep seeing a zombie.
            return self._proc.poll() is None
        try:
            with open(f"/proc/{self.pid}/stat") as f:
                state = f.read().rsplit(")", 1)[1].split()[0]
        except (OSError, IndexError):
            return False
        return state != "Z"

    def _forget(self) -> None:
        try:
            os.remove(self.registry)
        except OSError:
            pass

    # ---- life cycle -------------------------------------------------------
    def up(self, timeout: Optional[float] = None) -> "Vm":
        """Boot the guest and wait until its agent answers."""
        if self.replace:
            try:
                Vm.load(self.name).down()
            except VmError:
                pass
        if self.alive():
            raise VmError(f"guest {self.name!r} is already up")
        paths = [self.kernel, os.path.join(ROOT, self.info.agent), os.path.join(ROOT, self.info.busybox)]
        if self.vmm == "firecracker":
            paths.append(firecracker_binary())
            if self.accel != "kvm":
                raise VmError("firecracker guests only run under KVM")
        else:
            paths.append(os.path.join(ROOT, "build", "bin", self.info.qemu))
        for path in paths:
            if not os.path.exists(path):
                raise VmError(f"missing {path} (make kernel agent busybox firecracker)")
        if self.vmm == "qemu" and self.transport == "vsock" and not os.access("/dev/vhost-vsock", os.W_OK):
            raise VmError(
                "/dev/vhost-vsock is not writable: load vhost_vsock, or pass --transport serial"
            )
        if self.accel == "tcg" and self.info.kvm_only:
            raise VmError("x86_64 guests only run under KVM")
        os.makedirs(self.dir, exist_ok=True)
        initrd = self._build_initramfs()
        limit = timeout or self.boot_timeout
        # A cid is host-wide; on the rare clash QEMU exits at once, so try again.
        for attempt in range(1 if self.vmm == "firecracker" else 4):
            self.cid = random.randrange(1 << 16, 1 << 31)
            self._launch(initrd)
            try:
                self._agent = Agent.connect(
                    self.transport,
                    self._agent_target(),
                    timeout=limit,
                    exited=lambda: self._proc.poll() is not None,
                )
                break
            except AgentError as error:
                log = _tail(self.qemu_log if self.vmm == "qemu" else self.fc_log)
                if self.vmm == "qemu" and re.search(r"cid", log, re.I) and attempt < 3:
                    self.kill()
                    continue
                self.kill()
                raise VmError(
                    f"guest {self.name!r} did not boot: {error}\n"
                    f"--- console.log ---{_tail(self.console)}"
                    f"--- vmm.log ---{log}"
                ) from error
        with open(self.registry, "w") as f:
            json.dump(self._state(), f, indent=1)
        return self

    def _agent_target(self):
        if self.transport != "vsock":
            return self.serial_socket
        return self.vsock_socket if self.vmm == "firecracker" else self.cid

    def _state(self) -> dict:
        return {
            "pid": self.pid,
            "cid": self.cid,
            "vmm": self.vmm,
            "transport": self.transport,
            "memory": self.memory,
            "smp": self.smp,
            "accel": self.accel,
            "cpu": self.cpu,
            "kernel": self.kernel,
            "pmem": self.pmem,
            "disks": self.disks,
            "append": self.append,
            "init": self.init,
            "started": time.time(),
        }

    def _launch(self, initrd: str) -> None:
        if self.vmm == "firecracker":
            self._launch_firecracker(initrd)
        else:
            self._launch_qemu(initrd)

    def _fc_request(self, method: str, path: str, body: Optional[dict] = None) -> None:
        class Uds(http.client.HTTPConnection):
            def connect(inner):
                inner.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                inner.sock.settimeout(10)
                inner.sock.connect(self.api_socket)

        conn = Uds("localhost")
        payload = json.dumps(body) if body is not None else None
        try:
            conn.request(method, path, payload, {"Content-Type": "application/json"})
            resp = conn.getresponse()
            data = resp.read()
            if resp.status >= 300:
                raise VmError(f"firecracker {method} {path}: {resp.status} {data.decode(errors='replace')}")
        finally:
            conn.close()

    def _launch_firecracker(self, initrd: str) -> None:
        info = self.info
        for stale in (self.api_socket, self.vsock_socket):
            if os.path.exists(stale):
                os.remove(stale)
        log = open(self.fc_log, "w")
        try:
            self._proc = subprocess.Popen(
                [firecracker_binary(), "--api-sock", self.api_socket],
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                close_fds=True,
            )
        finally:
            log.close()
        self.pid = self._proc.pid

        deadline = time.monotonic() + 10
        while True:
            try:
                self._fc_request("GET", "/")
                break
            except (OSError, http.client.HTTPException, VmError):
                if self._proc.poll() is not None:
                    raise VmError(f"firecracker exited early:\n{_tail(self.fc_log)}")
                if time.monotonic() > deadline:
                    raise VmError("timed out waiting for the firecracker API socket")
                time.sleep(0.02)

        self._fc_request("PUT", "/serial", {"serial_out_path": self.console})
        self._fc_request("PUT", "/machine-config", {
            "vcpu_count": self.smp,
            "mem_size_mib": _parse_size(self.memory) // MIB,
            "smt": False,
        })
        self._fc_request("PUT", "/boot-source", {
            "kernel_image_path": self.kernel,
            "initrd_path": initrd,
            "boot_args": f"console={info.console} panic=-1 reboot=k {self.append}".strip(),
        })
        for index, (path, read_only) in enumerate(self.pmem):
            self._fc_request("PUT", f"/pmem/pmem{index}", {
                "id": f"pmem{index}",
                "path_on_host": path,
                "root_device": False,
                "read_only": read_only,
            })
        for index, (path, read_only) in enumerate(self.disks):
            self._fc_request("PUT", f"/drives/disk{index}", {
                "drive_id": f"disk{index}",
                "path_on_host": path,
                "is_root_device": False,
                "is_read_only": read_only,
            })
        self._fc_request("PUT", "/vsock/vsock0", {
            "guest_cid": self.cid,
            "uds_path": self.vsock_socket,
        })
        self._fc_request("PUT", "/entropy", {})
        self._fc_request("PUT", "/actions", {"action_type": "InstanceStart"})

    def _launch_qemu(self, initrd: str) -> None:
        info = self.info
        slot = info.first_slot
        memory = self.memory
        args = [
            os.path.join(ROOT, "build", "bin", info.qemu),
            "-M", info.machine,
            "-accel", self.accel,
            "-cpu", self.cpu,
            "-smp", str(self.smp),
        ]
        if self.pmem:
            plug = sum(-(-_size_of(path) // PMEM_ALIGN) * PMEM_ALIGN for path, _ in self.pmem)
            total = _parse_size(memory) + plug + GIB
            args += ["-m", f"{memory},slots=4,maxmem={total // MIB}M"]
        else:
            args += ["-m", memory]
        for index, (path, read_only) in enumerate(self.pmem):
            args += [
                "-object",
                f"memory-backend-file,id=pmem{index},size={_size_of(path)},mem-path={path},"
                f"share=on,readonly={'on' if read_only else 'off'},discard-data=off",
                "-device",
                f"virtio-pmem-pci,memdev=pmem{index},addr=0x{slot:x}",
            ]
            slot += 1
        for index, (path, read_only) in enumerate(self.disks):
            drive = f"file={path},if=none,id=disk{index},format=raw,cache=none"
            if read_only:
                drive += ",readonly=on"
            args += ["-drive", drive, "-device", f"virtio-blk-pci,drive=disk{index},addr=0x{slot:x}"]
            slot += 1
        if self.transport == "vsock":
            args += ["-device", f"vhost-vsock-pci,id=vsock0,guest-cid={self.cid},addr=0x{slot:x}"]
        else:
            args += [
                "-device", f"virtio-serial-pci,id=vser0,addr=0x{slot:x}",
                "-chardev", f"socket,id=agent0,path={self.serial_socket},server=on,wait=off",
                "-device", "virtserialport,bus=vser0.0,name=agent,chardev=agent0",
            ]
        args += [
            "-kernel", self.kernel,
            "-initrd", initrd,
            "-append", f"console={info.console} panic=-1 reboot=k {self.append}".strip(),
            "-serial", f"file:{self.console}",
            "-nodefaults",
            "-display", "none",
            "-monitor", "none",
            "-no-reboot",
        ]
        with open(self.qemu_log, "w") as log:
            self._proc = subprocess.Popen(
                args,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                close_fds=True,
            )
        self.pid = self._proc.pid

    def _build_initramfs(self) -> str:
        stage = os.path.join(self.dir, "initfs")
        shutil.rmtree(stage, ignore_errors=True)
        for sub in ("bin", "dev", "proc", "sys", "tmp", "mnt"):
            os.makedirs(os.path.join(stage, sub))
        busybox = os.path.join(ROOT, self.info.busybox)
        shutil.copy2(busybox, os.path.join(stage, "bin", "busybox"))
        listing = subprocess.run(
            [os.path.join(stage, "bin", "busybox"), "--list"],
            capture_output=True, text=True, check=True,
        )
        for applet in listing.stdout.split():
            os.symlink("busybox", os.path.join(stage, "bin", applet))
        shutil.copy2(os.path.join(ROOT, self.info.agent), os.path.join(stage, "agent"))
        for guest_path, host_path in self.files.items():
            target = os.path.join(stage, guest_path.lstrip("/"))
            os.makedirs(os.path.dirname(target), exist_ok=True)
            shutil.copy2(host_path, target)
        if self.transport == "vsock":
            agent_start = "/agent vsock 1024 &"
        else:
            agent_start = 'for d in /dev/vport*p1; do [ -e "$d" ] && /agent serial "$d" & done'
        with open(os.path.join(stage, "init"), "w") as f:
            f.write(INIT_TEMPLATE.format(agent_start=agent_start, init=self.init))
        os.chmod(os.path.join(stage, "init"), 0o755)
        initrd = os.path.join(self.dir, "initrd.cpio.gz")
        listing = subprocess.run(
            ["find", "."], cwd=stage, stdout=subprocess.PIPE, check=True
        )
        with open(initrd, "wb") as out:
            cpio = subprocess.Popen(
                ["cpio", "-o", "-H", "newc", "--quiet"], cwd=stage,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            )
            gzip = subprocess.Popen(["gzip"], stdin=cpio.stdout, stdout=out)
            cpio.stdin.write(listing.stdout)
            cpio.stdin.close()
            cpio.stdout.close()
            gzip.wait()
            cpio.wait()
        return initrd

    def down(self, grace: float = 10.0) -> None:
        """Power the guest off through its agent; kill it if it will not."""
        if self._agent is None and self.alive():
            try:
                self._agent = Agent.connect(
                    self.transport,
                    self._agent_target(),
                    timeout=3.0,
                )
            except AgentError:
                self._agent = None
        if self.alive() and self._agent is not None:
            try:
                self._agent.poweroff()
            except (AgentError, OSError):
                pass
        if self.vmm == "firecracker":
            # x86_64 Firecracker has no ACPI S5 poweroff; SIGTERM stops it cleanly.
            grace = min(grace, 1.0)
        deadline = time.monotonic() + grace
        while self.alive() and time.monotonic() < deadline:
            time.sleep(0.1)
        if self.alive() and self.vmm == "firecracker":
            try:
                os.kill(self.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            deadline = time.monotonic() + 3.0
            while self.alive() and time.monotonic() < deadline:
                time.sleep(0.1)
        if self.alive():
            self.kill()
        self._forget()

    def kill(self) -> None:
        """Stop QEMU at once, the way a failed boot needs."""
        if self.alive():
            try:
                os.kill(self.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        if self._proc is not None:
            try:
                self._proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        self._forget()

    def __enter__(self) -> "Vm":
        return self.up()

    def __exit__(self, kind, *_: object) -> None:
        # SystemExit/KeyboardInterrupt is the runner stopping the test, or a
        # Ctrl-C: never leave that guest behind.
        if kind is not None and kind not in (SystemExit, KeyboardInterrupt) and os.environ.get("SMOKE_KEEP"):
            # A failed test under --keep: leave the guest for `lab exec`.
            print(
                f"### guest {self.name!r} kept up: python3 -m lab console --name {self.name}"
                f" | python3 -m lab exec --name {self.name} -- <command>",
                file=sys.stderr,
            )
            return
        self.down()

    # ---- the guest --------------------------------------------------------
    @property
    def agent(self) -> Agent:
        """A connection to the guest's agent."""
        if self._agent is None:
            if not self.alive():
                raise VmError(f"guest {self.name!r} is not up")
            self._agent = Agent.connect(
                self.transport,
                self._agent_target(),
                timeout=5.0,
            )
        return self._agent

    def console_tail(self, lines: int = 25) -> str:
        return _tail(self.console, lines)


def _parse_size(spec: str) -> int:
    spec = spec.strip().upper()
    for suffix, factor in (("G", GIB), ("M", MIB), ("K", 1024)):
        if spec.endswith(suffix):
            return int(spec[:-1]) * factor
    return int(spec)
