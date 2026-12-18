#!/bin/bash
# Shared environment for the dev/* smoke scripts.  Source it after computing
# $P, then call smoke_arch_env.  This is the single source of truth for the
# guest-arch derivation: each smoke used to duplicate the case block and they
# drifted (arm-only console names, per-arch busybox paths, QEMU exe matches).
#
# Sets:
#   BUSYBOX     guest-arch busybox binary (build/dl/busybox/busybox-<arch>)
#   CONSOLE     guest serial console device (ttyS0 / ttyAMA0)
#   QEXE        QEMU binary name for this arch (for exe/pgrep matching)
#   ACCEL_ARGS  extra args for `asdax template build` (x86_64 guests only
#               accept --accel kvm; aarch64 keeps the tool's default)
smoke_arch_env() {
    case "${ASDAX_GUEST_ARCH:-$(uname -m)}" in
        x86_64)
            BUSYBOX="$P/build/dl/busybox/busybox-amd64"
            CONSOLE=ttyS0
            QEXE=qemu-system-x86_64
            ACCEL_ARGS="--accel kvm"
            ;;
        aarch64|arm64)
            BUSYBOX="$P/build/dl/busybox/busybox-arm64"
            CONSOLE=ttyAMA0
            QEXE=qemu-system-aarch64
            ACCEL_ARGS=""
            ;;
        *) echo "unsupported guest arch: ${ASDAX_GUEST_ARCH:-$(uname -m)}" >&2; exit 1 ;;
    esac
}

# Copy busybox into <dir>/bin/busybox and symlink applets.  The explicit
# target name matters: `cp "$BUSYBOX" <dir>/bin/` lands as busybox-<arch>
# and leaves every applet symlink (and #!/bin/sh) dangling — the guest then
# fails /init with ENOENT.  With no applet arguments the full `--list` set
# is linked; pass a subset to keep a minimal initramfs.
smoke_install_busybox() { # dir [applet...]
    local d="$1" a
    shift
    mkdir -p "$d/bin"
    \cp -f "$BUSYBOX" "$d/bin/busybox"
    if [ "$#" -gt 0 ]; then
        for a in "$@"; do ln -sf busybox "$d/bin/$a"; done
    else
        for a in $("$BUSYBOX" --list); do ln -sf busybox "$d/bin/$a"; done
    fi
}

# Keep-artifact switch: one name for every dev smoke (legacy aliases kept so
# old habits still work).
SMOKE_KEEP="${SMOKE_KEEP:-${KEEP_SMOKE:-${DAXFS_KEEP:-${PMEM_SHARED_KEEP:-}}}}"

# Prerequisite assertions.  Both exit 97 — the unified runner reports that as
# SKIP (with the HINT line), a bare invocation shows the reason directly.
smoke_require_file() { # path hint
    if [ ! -e "$1" ]; then
        echo "### SKIP: missing $1" >&2
        echo "### HINT: $2" >&2
        exit 97
    fi
}
smoke_require_root() {
    [ "$(id -u)" = 0 ] || {
        echo "### SKIP: need root (rerun via sudo / dev/selftest.sh --all)" >&2
        exit 97
    }
}

# Compile a small static helper for the guest initramfs.
smoke_cc_static() { # src.c out
    gcc -static -O2 -o "$2" "$1"
}

# Pack an initramfs directory (cpio newc + gzip) — the pipeline every smoke
# used to hand-roll.
smoke_pack_initramfs() { # dir outfile
    (cd "$1" && find . | cpio -o -H newc --quiet | gzip > "$2")
}

# Wait for a marker in a console log, failing fast when the QEMU already
# exited (a boot crash would otherwise burn the whole timeout on a dead
# guest).  Usage: smoke_wait_log <log> <marker> <timeout_s> <qemu-pid>
smoke_wait_log() { # log marker timeout_s qemu_pid
    local waited=0
    while ! grep -q "$2" "$1" 2>/dev/null; do
        if [ -n "${4:-}" ] && ! kill -0 "$4" 2>/dev/null; then
            return 1
        fi
        [ "$waited" -ge "$3" ] && return 1
        sleep 2; waited=$((waited + 2))
    done
    return 0
}
