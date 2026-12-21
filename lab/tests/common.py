"""Shared pieces of the lab tests: prerequisites, scratch space, guest probes.

A test is a module with `run(argv)` and a `NAME`; it raises `Skip` when a
prerequisite is missing and `Failure` when a measurement breaks a promise.
`standalone` turns that into the exit codes the runner judges by:
0 pass, 97 skip, anything else fail.
"""

import os
import re
import shutil
import signal
import sys
import tempfile
import traceback
from typing import Callable, Dict, List, Sequence, Tuple

from lab.agent import Agent, AgentError
from lab.arch import ROOT, arch, default_vmm, firecracker_binary
from lab.ublk import UblkError
from lab.vm import LAB_DIR, Vm, VmError

SKIP = 97


class Skip(Exception):
    """A prerequisite is missing; `hint` says how to get it."""

    def __init__(self, what: str, hint: str):
        super().__init__(what)
        self.hint = hint


class Failure(Exception):
    """A measured value is not what the feature promises."""


def need(condition: object, message: str) -> None:
    if not condition:
        raise Failure(message)


def require(path: str, hint: str) -> None:
    if not os.path.exists(path):
        raise Skip(f"missing {path}", hint)


def require_root(hint: str = "rerun as root, or through `python3 -m lab test --all`") -> None:
    if os.geteuid() != 0:
        raise Skip("this test needs root (ublk devices)", hint)


def prerequisites(extra: Sequence[Tuple[str, str]] = ()) -> None:
    """What every guest test needs, then `extra` as (path, hint) pairs."""
    info = arch()
    vmm = default_vmm()
    vmm_req = (
        (firecracker_binary(), "make firecracker"),
        ("/dev/kvm", "firecracker guests need KVM"),
    ) if vmm == "firecracker" else (
        (f"build/bin/{info.qemu}", "make qemu"),
        ("/dev/vhost-vsock", "modprobe vhost_vsock (or boot a kernel with CONFIG_VHOST_VSOCK)"),
    )
    for path, hint in (
        ("build/kernel/Image", "make kernel"),
        (info.busybox, "make busybox"),
        (info.agent, "make agent"),
        *vmm_req,
        *extra,
    ):
        require(os.path.join(ROOT, path) if not path.startswith("/") else path, hint)


class Work:
    """Scratch space under build/lab, wiped unless SMOKE_KEEP is set."""

    def __init__(self, prefix: str):
        os.makedirs(LAB_DIR, exist_ok=True)
        self.dir = tempfile.mkdtemp(prefix=f"{prefix}.", dir=LAB_DIR)

    def path(self, *parts: str) -> str:
        return os.path.join(self.dir, *parts)

    def release(self) -> None:
        if not os.environ.get("SMOKE_KEEP"):
            shutil.rmtree(self.dir, ignore_errors=True)

    def __enter__(self) -> "Work":
        return self

    def __exit__(self, *_: object) -> None:
        self.release()


# ---- guest probes --------------------------------------------------------
def meminfo(agent: Agent) -> Dict[str, int]:
    """/proc/meminfo in kB, by key ("MemFree", "Cached", ...)."""
    table = {}
    for line in agent.check("cat", "/proc/meminfo").text().splitlines():
        key, _, value = line.partition(":")
        table[key] = int(value.split()[0])
    return table


def vmstat(agent: Agent, key: str) -> int:
    for line in agent.check("cat", "/proc/vmstat").text().splitlines():
        fields = line.split()
        if len(fields) == 2 and fields[0] == key:
            return int(fields[1])
    raise Failure(f"/proc/vmstat has no {key}")


def drop_caches(agent: Agent) -> None:
    """Write back and drop what is reclaimable, so MemFree tracks allocations."""
    agent.check("sh", "-c", "sync; echo 3 > /proc/sys/vm/drop_caches")


def dmesg(agent: Agent) -> str:
    return agent.check("dmesg").text()


def pmem_namespaces(agent: Agent) -> List[Tuple[str, str]]:
    """(guest-physical base, size) of the virtio-pmem regions, in PCI order."""
    lines = agent.check("sh", "-c", "cd /sys/bus/nd/devices && for ns in $(ls -d namespace* | sort); do "
                        "echo \"$(cat $ns/resource) $(cat $ns/size)\"; done").text()
    found = [tuple(line.split()) for line in lines.splitlines() if line.strip()]
    for base, size in found:
        if not re.fullmatch(r"0x[0-9a-f]+", base) or not size.isdigit():
            raise Failure(f"odd pmem namespace entry {base!r} {size!r}")
    return found


def markers(text: str) -> Dict[str, str]:
    """`### KEY rest of line` -> {KEY: rest}; a repeated key keeps its last value."""
    found = {}
    for line in text.splitlines():
        if line.startswith("### "):
            key, _, rest = line[4:].partition(" ")
            found[key] = rest
    return found


# ---- entry points --------------------------------------------------------
def label(name: str) -> str:
    return name.upper()


def standalone(name: str, run: Callable[[List[str]], None]) -> int:
    """Run a test as its own process (`python3 -m lab.tests.<name>`)."""
    # The runner's timeout arrives as SIGTERM; exiting unwinds the `with Vm`
    # blocks, so guests and devices never outlive a stopped test.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    try:
        run(sys.argv[1:])
    except Skip as skip:
        print(f"### SKIP: {skip}", file=sys.stderr)
        print(f"### HINT: {skip.hint}", file=sys.stderr)
        return SKIP
    except (Failure, AssertionError, VmError, AgentError, UblkError, OSError) as error:
        print(f"### {label(name)}-FAIL: {error}", file=sys.stderr)
        return 1
    except Exception:
        traceback.print_exc()
        print(f"### {label(name)}-FAIL: the test itself broke", file=sys.stderr)
        return 1
    print(f"### {label(name)}-OK")
    return 0


def guest(name: str, **options) -> Vm:
    """A test's guest: one that a kept-up earlier run left behind is replaced."""
    return Vm(name, replace=True, **options)
