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
.PHONY: qemu kernel busybox initramfs ublk-daemon regctl erofs daxfs artifacts
.PHONY: smoke smoke-all rebuild-templates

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

kernel:
	cd "$(ROOT)" && scripts/build-kernel.sh

busybox:
	cd "$(ROOT)" && scripts/fetch-busybox.sh

# mkfs.erofs, for template lowers built with `--lower erofs`.
erofs:
	cd "$(ROOT)" && scripts/build-erofs.sh

# Patched mkdaxfs image builder, installed as build/bin/mkdaxfs (no host
# kernel headers needed).
daxfs:
	cd "$(ROOT)" && ./dev/build-mkdaxfs.sh

initramfs:
	cd "$(ROOT)" && $(MAKE) -C tools-image

ublk-daemon:
	cd "$(ROOT)" && $(CARGO) build -p asdax-ublk --locked
	cd "$(ROOT)" && mkdir -p build/bin && cp target/debug/asdax-ublk-daemon build/bin/asdax-ublk-daemon

# regctl, the registry client template builds pull docker images with.
regctl:
	cd "$(ROOT)" && scripts/fetch-regctl.sh

artifacts: qemu kernel initramfs ublk-daemon regctl erofs daxfs

# Unified regression entry point (dev/selftest.sh): fast no-root smokes.
smoke:
	cd "$(ROOT)" && ./dev/selftest.sh

# Everything, including root-requiring suites (auto-sudo re-exec inside).
smoke-all:
	cd "$(ROOT)" && ./dev/selftest.sh --all

# Rebuild templates whose snapshots are stale after a kernel or QEMU change,
# replaying each template's own recorded build arguments.
rebuild-templates:
	cd "$(ROOT)" && ./dev/rebuild-templates.sh

# A/B-verify the FS-DAX shared vmemmap patches: run the pmem-vmemmap suite
# against the canonical Image here, and against the baseline from
# `dev/kernel-ab.sh 0005` to compare.  See dev/pmem-smoke.sh for what it
# measures.
pmem-smoke:
	cd "$(ROOT)" && ./dev/pmem-smoke.sh

# daxfs performance benchmark: boots the split-mode image and runs the
# guest-side microbenchmarks (read / fault / write / concurrent write /
# lookup).  Measurement, not pass/fail — results land in build/bench/ as
# JSON + console log; tag runs with BENCH_LABEL=<name> for A/B comparison.
bench-daxfs:
	cd "$(ROOT)" && ./dev/daxfs-bench.sh
