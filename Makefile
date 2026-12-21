SHELL := /usr/bin/env bash
.SHELLFLAGS := -eu -o pipefail -c
.DEFAULT_GOAL := check

# Keep every recipe inside the repo root, no matter where make was invoked.
ROOT := $(abspath $(dir $(firstword $(MAKEFILE_LIST))))

CARGO ?= cargo
JOBS ?= 4
export CARGO_BUILD_JOBS = $(JOBS)
export JOBS

.PHONY: check check-workspace test test-workspace fmt fmt-check build release
.PHONY: qemu firecracker kernel busybox envd agent initramfs ublk-daemon regctl erofs daxfs artifacts
.PHONY: smoke smoke-all rebuild-templates pmem-smoke bench-daxfs

check:
	cd "$(ROOT)" && $(CARGO) check --locked

check-workspace:
	cd "$(ROOT)" && $(CARGO) check --workspace --locked

test:
	cd "$(ROOT)" && $(CARGO) test --locked

test-workspace:
	cd "$(ROOT)" && $(CARGO) test --workspace --locked

fmt:
	cd "$(ROOT)" && $(CARGO) fmt --all

fmt-check:
	cd "$(ROOT)" && $(CARGO) fmt --all -- --check

build:
	cd "$(ROOT)" && $(CARGO) build --locked

release:
	cd "$(ROOT)" && $(CARGO) build --release --locked -p agentsandbox-dax -p asdax-ublk
	cd "$(ROOT)" && mkdir -p build/bin && cp target/release/asdax-ublk-daemon build/bin/asdax-ublk-daemon

qemu:
	cd "$(ROOT)" && scripts/build-qemu.sh

# Patched Firecracker VMM (static musl build, no Docker needed).
firecracker:
	cd "$(ROOT)" && scripts/build-firecracker.sh

kernel:
	cd "$(ROOT)" && scripts/build-kernel.sh

busybox:
	cd "$(ROOT)" && scripts/fetch-busybox.sh

# The static envd from the pinned e2b-dev/infra source.
envd:
	cd "$(ROOT)" && scripts/build-envd.sh

# The guest agent (guest/agent.c): exec and file transfer over virtio-vsock.
agent:
	cd "$(ROOT)" && scripts/build-agent.sh

initramfs: agent busybox envd
	cd "$(ROOT)" && guest/initramfs/mkinitramfs.sh

# mkfs.erofs, for template lowers built with `--lower erofs`.
erofs:
	cd "$(ROOT)" && scripts/build-erofs.sh

# Patched mkdaxfs image builder, installed as build/bin/mkdaxfs (no host
# kernel headers needed).
daxfs:
	cd "$(ROOT)" && ./scripts/build-mkdaxfs.sh

ublk-daemon:
	cd "$(ROOT)" && $(CARGO) build -p asdax-ublk --locked
	cd "$(ROOT)" && mkdir -p build/bin && cp target/debug/asdax-ublk-daemon build/bin/asdax-ublk-daemon

# regctl, the registry client template builds pull docker images with.
regctl:
	cd "$(ROOT)" && scripts/fetch-regctl.sh

artifacts: qemu firecracker kernel initramfs ublk-daemon regctl erofs daxfs

# The regression suites (lab/tests): the fast ones need no root, and each
# is judged by its exit code alone.  `python3 -m lab test --list` describes
# them; `python3 -m lab test <name> [-- --keep]` runs one and keeps the
# guest of a failed suite up for `python3 -m lab exec`.
smoke:
	cd "$(ROOT)" && python3 -m lab test

# Everything, including the root suites (sudo re-exec inside).
smoke-all:
	cd "$(ROOT)" && python3 -m lab test --all

# Rebuild templates whose snapshots are stale after a kernel or QEMU change,
# replaying each template's own recorded build arguments.
rebuild-templates:
	cd "$(ROOT)" && ./scripts/rebuild-templates.sh

# The FS-DAX shared vmemmap measurement alone.  PMEM_ARGS="--baseline
# <Image>" compares against a kernel built without the patches
# (`scripts/kernel-ab.sh 0005`).
pmem-smoke:
	cd "$(ROOT)" && python3 -m lab.tests.pmem_vmemmap $(PMEM_ARGS)

# daxfs performance benchmark: boots the split-mode image and runs the
# guest-side microbenchmarks (read / fault / write / concurrent write /
# lookup) through the agent.  Measurement, not pass/fail — results land in
# build/bench/ as JSON + log; tag runs with BENCH_LABEL=<name> for A/B
# comparison; BENCH_MODE picks backing-pmem|ublk (the product's ublk
# baseline), BENCH_PERF=1 adds the profiling kit.
bench-daxfs:
	cd "$(ROOT)" && python3 -m lab bench
