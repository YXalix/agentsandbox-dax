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
.PHONY: virtiofsd qemu kernel busybox initramfs ublk-daemon regctl erofs daxfs artifacts pmem-smoke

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

virtiofsd:
	cd "$(ROOT)" && scripts/build-virtiofsd.sh

qemu:
	cd "$(ROOT)" && scripts/build-qemu.sh

kernel:
	cd "$(ROOT)" && scripts/build-kernel.sh

busybox:
	cd "$(ROOT)" && scripts/fetch-busybox.sh

# mkfs.erofs, for template lowers built with `--lower erofs`.
erofs:
	cd "$(ROOT)" && scripts/build-erofs.sh

# Host-side daxfs.ko (needs /lib/modules/$(uname -r)/build) and patched mkdaxfs.
daxfs:
	cd "$(ROOT)" && ./dev/host-daxfs-module.sh build

initramfs:
	cd "$(ROOT)" && $(MAKE) -C tools-image

ublk-daemon:
	cd "$(ROOT)" && $(CARGO) build -p asdax-ublk --locked
	cd "$(ROOT)" && mkdir -p build/bin && cp target/debug/asdax-ublk-daemon build/bin/asdax-ublk-daemon

# regctl, the registry client template builds pull docker images with.
regctl:
	cd "$(ROOT)" && scripts/fetch-regctl.sh

artifacts: qemu virtiofsd kernel initramfs ublk-daemon regctl erofs daxfs

# A/B-verify the FS-DAX shared vmemmap patches: run against the canonical
# Image here, and against the baseline from `dev/kernel-ab.sh 0006` to
# compare.  See dev/pmem-smoke.sh for what it measures.
pmem-smoke:
	cd "$(ROOT)" && ./dev/pmem-smoke.sh
