# SPDX-License-Identifier: GPL-2.0
#
# Makefile for the DAXFS shared-memory filesystem.
#
# In-tree adaptation of the out-of-tree module at
# <https://github.com/multikernel/daxfs> (commit 4831cfde): the obj-m
# wrapper and the $(MAKE) M= driver are dropped, the format headers live
# next to the sources, and the fs is built from obj-$(CONFIG_DAXFS_FS).

obj-$(CONFIG_DAXFS_FS) += daxfs.o

daxfs-y := super.o inode.o dir.o file.o dax_mem.o validate.o pcache.o overlay.o
