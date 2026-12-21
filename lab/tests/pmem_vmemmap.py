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

MemFree is read once it has stopped moving: a burst of buffered block
writes leaves it tens of MiB low for some seconds, and mkfs is such a
burst.  The write/fault deltas wobble a couple of MiB with guest churn
even after that, so the materialization claim is judged on the median of
three fresh 256 MiB ranges — the first fault of a range is unrepeatable,
so each round faults its own file.
"""

import os
import sys
import time

from lab import tools
from lab.arch import ROOT
from lab.tests.common import Work, drop_caches, guest, meminfo, need, prerequisites

NAME = "pmem-vmemmap"
MIB = 1024  # MemFree is in kB
SIZES = (2 << 30, 6 << 30)  # the pmem devices whose costs are compared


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
    """MemFree through mkfs, a DAX mount, and three fresh 256 MiB
    write+fault rounds.  Each round faults its own file — a range's first
    fault materializes once, so the round is what cannot repeat.  The
    median carries the assertion; MemFree deltas wobble with guest churn.
    """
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
        drop_caches(agent)
        points = {"boot": settled(agent)}
        agent.check("sh", "-c", "echo pmem-dax-works > /pm/hello.txt")
        rounds = []
        for i in range(3):
            name = f"big-{i}.bin"
            agent.check("dd", "if=/dev/zero", "of=/pm/" + name, "bs=1M", "count=256")
            drop_caches(agent)
            write = settled(agent)
            agent.check("/faultfile", "/pm/" + name)
            drop_caches(agent)
            fault = settled(agent)
            agent.check("/faultfile", "/pm/" + name)
            drop_caches(agent)
            again = settled(agent)
            rounds.append({"write": write, "fault": fault, "again": again})
            print(
                f"### round {i}: faulting 256 MiB cost {(write - fault) / MIB:+.1f} MiB, "
                f"second pass {(fault - again) / MIB:+.1f} MiB"
            )
        rounds.sort(key=lambda r: r["write"] - r["fault"])
        points.update(rounds[1])  # the median round
        content = agent.check("cat", "/pm/hello.txt").text()
        need(content == "pmem-dax-works\n", f"the DAX mount read back {content!r}")
        return points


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
        points = faulting(image, work)
        paid = points["write"] - points["fault"]
        print(
            f"### faulting 256 MiB through mmap cost {paid / MIB:.1f} MiB (median of 3; "
            f"16 KiB per MiB would be 4.0), a second pass "
            f"{(points['fault'] - points['again']) / MIB:+.1f} MiB"
        )
        need(1 * MIB <= paid <= 8 * MIB, "faulting 256 MiB did not cost the expected ~4 MiB of struct pages")
        need(points["fault"] - points["again"] < MIB, "the second pass over the same pages paid again")
        need(points["boot"] - points["write"] < 8 * MIB,
            f"mkfs, mount and a DAX write cost {points['boot'] - points['write'] / MIB:.1f} MiB (> 8 MiB)")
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
