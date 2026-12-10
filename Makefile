SHELL := /usr/bin/env bash
.SHELLFLAGS := -eu -o pipefail -c
.DEFAULT_GOAL := check

CARGO ?= cargo
JOBS ?= 4
export CARGO_BUILD_JOBS = $(JOBS)
export JOBS

.PHONY: check check-workspace test test-workspace fmt fmt-check build release
.PHONY: virtiofsd qemu kernel busybox initramfs erofs ublk-cow artifacts

check:
	$(CARGO) check --locked

check-workspace:
	$(CARGO) check --workspace --locked

test:
	$(CARGO) test --locked

test-workspace:
	$(CARGO) test --workspace --locked

fmt:
	$(CARGO) fmt --all

fmt-check:
	$(CARGO) fmt --all -- --check

build:
	$(CARGO) build --locked

release:
	$(CARGO) build --release --locked -p agentsandbox-dax -p asdax-ublk
	mkdir -p build/bin
	cp target/release/asdax-ublk-cow build/bin/asdax-ublk-cow

virtiofsd:
	scripts/build-virtiofsd.sh

qemu:
	scripts/build-qemu.sh

kernel:
	scripts/build-kernel.sh

busybox:
	scripts/fetch-busybox.sh

initramfs:
	$(MAKE) -C tools-image

erofs:
	scripts/build-erofs.sh

ublk-cow:
	$(CARGO) build -p asdax-ublk --locked
	mkdir -p build/bin
	cp target/debug/asdax-ublk-cow build/bin/asdax-ublk-cow

artifacts: qemu virtiofsd kernel initramfs erofs ublk-cow
