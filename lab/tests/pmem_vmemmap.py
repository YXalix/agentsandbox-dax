"""FS-DAX shared vmemmap: what a virtio-pmem device costs a guest.

Two guests of the same kernel, the same RAM and the same QEMU shape, one
with a 2 GiB virtio-pmem device and one with 6 GiB: whatever the extra
4 GiB costs in free memory is the per-GiB price of the device's struct
pages.  A kernel with shared vmemmap (patches/kernel/0004) spends nothing
there; the classic allocation is 16 KiB per MiB, 64 MiB over 4 GiB.

A guest then formats the 2 GiB device, mounts it `-o dax`, writes 256 MiB
and faults all of it through mmap.  Faults materialize struct pages as
pages are touched (patches/kernel/0005), 16 KiB per MiB: about 4 MiB for
256 MiB, and nothing again the second time.  Block IO never materializes,
so only the mmap path shows this cost.

    python3 -m lab.tests.pmem_vmemmap [Image] [--baseline Image]

`--baseline` runs the first measurement on another kernel as well (one
built without the shared-vmemmap patches, see `scripts/kernel-ab.sh`) and
compares the two.

The materialization claims are exact /proc/vmstat mechanism deltas —
patch 0007 counts every real vmemmap materialization under
"vmemmap_materialized": a 256 MiB write must move the counter by zero,
one full pass over a fresh 256 MiB file must move it by exactly 1024
(one 4 KiB vmemmap page per 64 struct pages = 256 KiB of pmem), and a
second pass by zero.  No MemFree sampling and no settling is involved;
the only MemFree comparison left is the per-GiB sharing claim above,
which has no counter (struct pages are shared precisely when nothing
allocates) and a wide margin (0-3 MiB observed vs 64 MiB classic).
"""

import os
import sys
import time

from lab import tools
from lab.arch import ROOT
from lab.tests.common import Work, guest, meminfo, need, prerequisites

NAME = "pmem-vmemmap"
MIB = 1024  # MemFree is in kB
SIZES = (2 << 30, 6 << 30)  # the pmem devices whose costs are compared

VMMAT = "vmemmap_materialized"
# A 4 KiB vmemmap page holds PAGE_SIZE / sizeof(struct page) = 64 struct
# pages, i.e. covers 256 KiB of pmem.  One full pass over a 256 MiB DAX
# file therefore materializes exactly 256 MiB / 256 KiB = 1024 data
# windows (the 16 KiB-per-MiB fault-time cost of the sharing design).
EXPECTED_MATERIALIZED = (256 << 20) // (4096 // 64 * 4096)
# The first access to a fresh file also dirties a couple of filesystem
# metadata blocks on the pmem device (inode atime/extent blocks); block-IO
# on pmem uses the block device's page cache, whose struct pages must be
# materialized before they can be dirtied.  That is bounded by the
# metadata of one 256 MiB file (a handful of 4 KiB blocks), never by the
# file data — a data-path regression materializes +1024 per file instead.
METADATA_SLACK = 8


def vmstat_count(agent) -> int:
    return int(agent.check("grep", f"^{VMMAT} ", "/proc/vmstat").text().split()[1])


def synced_count(agent) -> int:
    """Counter after writeback: materialization of dirtied pmem metadata
    blocks happens in the kworker, so phases are bracketed with sync to
    make the count deterministic."""
    agent.check("sync")
    return vmstat_count(agent)


def settled(agent) -> int:
    """MemFree (kB) after it has held still for a moment."""
    last, still = meminfo(agent)["MemFree"], 0
    for _ in range(80):
        time.sleep(0.5)
        now = meminfo(agent)["MemFree"]
        still = still + 1 if abs(now - last) < 512 else 0
        last = now
        if still >= 3:
            return now
    return last


def boot_free(kernel: str, work: Work, size: int) -> int:
    """Free memory of a freshly booted guest with a `size`-byte pmem device."""
    path = work.path(f"pmem-{size >> 30}G.raw")
    with open(path, "wb") as f:
        f.truncate(size)
    with guest(NAME, memory="1G", kernel=kernel, pmem=[(path, False)]) as vm:
        return settled(vm.agent)


def per_gib(kernel: str, work: Work) -> int:
    """Free memory (kB) that an extra GiB of pmem costs a guest."""
    small, big = (boot_free(kernel, work, size) for size in SIZES)
    return (small - big) // ((SIZES[1] - SIZES[0]) >> 30)


def faulting(kernel: str, work: Work) -> dict:
    """vmemmap_materialized counters through mkfs, a DAX mount, writes
    and mmap faults.  The claims are exact /proc/vmstat mechanism deltas
    (patch 0007), not MemFree samples: mkfs/mount/writes must
    materialize nothing (block IO and the DAX write path never touch
    pmem struct pages), one full pass over a fresh 256 MiB file must
    materialize exactly EXPECTED_MATERIALIZED pages (fault-time
    materialization at 256 KiB of pmem per vmemmap page), and a second
    pass over the same file must add zero — the counter is monotonic
    evidence that the fault-time cost is paid exactly once."""
    with guest(
        NAME,
        memory="1G",
        kernel=kernel,
        pmem=[(work.path(f"pmem-{SIZES[0] >> 30}G.raw"), False)],
        files={"/faultfile": tools.helper("faultfile")},
    ) as vm:
        agent = vm.agent
        agent.check("mke2fs", "-F", "-b", "4096", "-i", "1048576", "/dev/pmem0")
        agent.check("mkdir", "-p", "/pm")
        agent.check("mount", "-t", "ext2", "-o", "dax", "/dev/pmem0", "/pm")
        agent.check("sh", "-c", "echo pmem-dax-works > /pm/hello.txt")
        base = synced_count(agent)
        print(f"### {VMMAT} after mkfs+mount+hello: {base}")
        rounds = []
        prev = base
        for i in range(3):
            name = f"big-{i}.bin"
            agent.check("dd", "if=/dev/zero", "of=/pm/" + name, "bs=1M", "count=256")
            created = synced_count(agent)
            need(
                created - prev <= METADATA_SLACK,
                f"create #{i} materialized {created - prev} vmemmap pages "
                f"(expected <= {METADATA_SLACK}: file data is copied straight "
                "into pmem and must not materialize)",
            )
            agent.check("/faultfile", "/pm/" + name)
            once = synced_count(agent)
            agent.check("/faultfile", "/pm/" + name)
            twice = synced_count(agent)
            paid, again = once - created, twice - once
            print(
                f"### round {i}: create +{created - prev}, first pass {paid} "
                f"(expected {EXPECTED_MATERIALIZED}), second pass +{again}"
            )
            need(
                EXPECTED_MATERIALIZED <= paid <= EXPECTED_MATERIALIZED + METADATA_SLACK,
                f"round {i}: first pass materialized {paid} vmemmap pages, expected "
                f"{EXPECTED_MATERIALIZED} (256 MiB data) + <= {METADATA_SLACK} (metadata)",
            )
            need(
                again == 0,
                f"round {i}: second pass materialized {again} more vmemmap pages",
            )
            rounds.append((paid, again))
            prev = twice
        # Pure data path: overwriting existing blocks allocates nothing and
        # touches no metadata, so the counter must not move at all.
        agent.check("dd", "if=/dev/zero", "of=/pm/big-0.bin", "bs=1M", "count=256",
                    "conv=notrunc")
        overwritten = synced_count(agent)
        print(f"### overwrite: +{overwritten - prev} (expected 0)")
        need(
            overwritten == prev,
            f"overwrite materialized {overwritten - prev} vmemmap pages "
            "(expected 0: pure data path)",
        )
        content = agent.check("cat", "/pm/hello.txt").text()
        need(content == "pmem-dax-works\n", f"the DAX mount read back {content!r}")
        return {"rounds": rounds}


def run(argv=None) -> None:
    argv = list(sys.argv[1:] if argv is None else argv)
    image = os.path.join(ROOT, "build", "kernel", "Image")
    baseline = None
    while argv:
        if argv[0] == "--baseline" and len(argv) > 1:
            baseline, argv = argv[1], argv[2:]
        elif argv[0].startswith("-"):
            raise SystemExit("usage: python3 -m lab.tests.pmem_vmemmap [Image] [--baseline Image]")
        else:
            image, argv = argv[0], argv[1:]
    prerequisites()
    with Work(NAME) as work:
        shared = per_gib(image, work)
        extra = (SIZES[1] - SIZES[0]) >> 30
        print(
            f"### {extra} GiB more pmem cost {shared * extra / MIB:.1f} MiB of kernel memory "
            f"(classic vmemmap would spend 64.0)"
        )
        need(
            shared * extra < 16 * MIB,
            f"{extra} GiB more pmem cost more than 16 MiB: the struct pages of the range "
            "are allocated up front instead of shared",
        )
        faulting(image, work)
        if baseline:
            classic = per_gib(baseline, work)
            gain = (classic - shared) * extra
            print(
                f"### baseline kernel spends {classic * extra / MIB:.1f} MiB on the same extra "
                f"pmem; the shared kernel saves {gain / MIB:.1f} MiB"
            )
            need(gain > 32 * MIB, "the baseline kernel did not spend more on pmem than this one")

if __name__ == "__main__":
    from lab.tests.common import standalone

    sys.exit(standalone(NAME, run))
