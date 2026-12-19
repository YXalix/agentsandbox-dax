#!/bin/bash
# Guest-arch facts for the shell side; the Python counterpart is lab/arch.py.
# Every build / initramfs / dev script used to duplicate this case block and
# they drifted (unnormalized arm64, per-script console names), so source this
# file instead — after computing the repo root if you need arch-relative
# paths.  Sets plain (not exported) variables, so nothing leaks into spawned
# build tools:
#   GUEST_ARCH     canonical guest arch: x86_64 | aarch64 ("arm64" aliases in)
#   ARCH_VARIANT   binary-name suffix: amd64 | arm64 (agent-amd64, busybox-arm64, ...)
#   QEMU_EXE       qemu-system-x86_64 | qemu-system-aarch64
#   GUEST_MACHINE  QEMU machine asdax targets: pc | virt
#   CONSOLE        primary guest serial console: ttyS0 | ttyAMA0
#   GATE_TTY       second serial console the initramfs gate blocks on
#   KVM_ONLY       1 when the guest arch accepts nothing but --accel kvm
# An unsupported arch exits 1 with the standard message (sourced scripts exit
# their caller, which is the wanted fail-fast).
case "${ASDAX_GUEST_ARCH:-$(uname -m)}" in
    x86_64)
        GUEST_ARCH=x86_64 ARCH_VARIANT=amd64
        QEMU_EXE=qemu-system-x86_64 GUEST_MACHINE=pc
        CONSOLE=ttyS0 GATE_TTY=/dev/ttyS1 KVM_ONLY=1
        ;;
    aarch64|arm64)
        GUEST_ARCH=aarch64 ARCH_VARIANT=arm64
        QEMU_EXE=qemu-system-aarch64 GUEST_MACHINE=virt
        CONSOLE=ttyAMA0 GATE_TTY=/dev/ttyAMA1 KVM_ONLY=0
        ;;
    *)
        echo "unsupported guest arch: ${ASDAX_GUEST_ARCH:-$(uname -m)} (ASDAX_GUEST_ARCH=aarch64|x86_64)" >&2
        exit 1
        ;;
esac
