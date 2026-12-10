SHELL := /usr/bin/env bash
.SHELLFLAGS := -eu -o pipefail -c
.DEFAULT_GOAL := build

.PHONY: build busybox envd

build: busybox envd
	./mkinitramfs.sh

busybox:
	../scripts/fetch-busybox.sh

envd:
	../scripts/build-envd.sh
