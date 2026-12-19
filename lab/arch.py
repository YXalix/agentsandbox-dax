"""Guest facts that follow the guest architecture.

One place for what the shell scripts spell out with `case` blocks: the QEMU
binary, the machine, the console and where the busybox and agent binaries of
each guest architecture live.
"""

import os
import platform
from typing import NamedTuple

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class Arch(NamedTuple):
    name: str
    qemu: str
    machine: str
    console: str
    busybox: str
    agent: str
    """First PCI slot free for lab devices; the pc machine's chipset takes slot 1."""
    first_slot: int
    """x86_64 guests only ever run under KVM."""
    kvm_only: bool


_ARCHS = {
    "x86_64": Arch(
        name="x86_64",
        qemu="qemu-system-x86_64",
        machine="pc",
        console="ttyS0",
        busybox="build/dl/busybox/busybox-amd64",
        agent="build/bin/agent-amd64",
        first_slot=0x2,
        kvm_only=True,
    ),
    "aarch64": Arch(
        name="aarch64",
        qemu="qemu-system-aarch64",
        machine="virt",
        console="ttyAMA0",
        busybox="build/dl/busybox/busybox-arm64",
        agent="build/bin/agent-arm64",
        first_slot=0x1,
        kvm_only=False,
    ),
}


def guest_arch() -> str:
    """The guest architecture: `ASDAX_GUEST_ARCH`, else the host's."""
    arch = os.environ.get("ASDAX_GUEST_ARCH") or platform.machine()
    if arch == "arm64":
        arch = "aarch64"
    if arch not in _ARCHS:
        raise SystemExit(f"unsupported guest arch: {arch}")
    return arch


def arch() -> Arch:
    return _ARCHS[guest_arch()]


def default_accel() -> str:
    """KVM whenever the host has /dev/kvm; x86_64 guests accept nothing else."""
    return "kvm" if os.access("/dev/kvm", os.R_OK | os.W_OK) else "tcg"
