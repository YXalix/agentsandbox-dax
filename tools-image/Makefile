SHELL := /usr/bin/env bash
.SHELLFLAGS := -eu -o pipefail -c
.DEFAULT_GOAL := build

.PHONY: build busybox

build: busybox
	./mkinitramfs.sh

busybox:
	../scripts/fetch-busybox.sh
