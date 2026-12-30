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
        [--expect shared|off|fallback] [--misaligned-pmem]
        [--baseline-expect off|fallback]

`--expect` selects what the kernel under test must do:
- `shared` (default): CONFIG_FS_DAX_SHARED_VMEMMAP=y and shared vmemmap
  active; counter present and classic 16 KiB/MiB cost avoided.
- `off`: compiled out; `vmemmap_materialized` must not exist in
  /proc/vmstat, and the extra 4 GiB pmem must cost classic struct page
  memory (~64 MiB, accepted 32-96 MiB) while DAX write/mmap still works.
- `fallback`: counter present, but runtime fallback to classic vmemmap
  (use with `--misaligned-pmem`, which adds 4 MiB to each pmem size so
  range_len is not a 128 MiB multiple); counter delta must stay 0.

`--baseline` runs the 2 GiB vs 6 GiB MemFree measurement on another kernel
too; `--baseline-expect` (default `off`) checks its counter presence.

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
CLASSIC_TOTAL_MIN = 32 * MIB
CLASSIC_TOTAL_MAX = 96 * MIB


def vmstat_count(agent) -> int:
    return int(agent.check("grep", f"^{VMMAT} ", "/proc/vmstat").text().split()[1])


def has_vmstat(agent) -> bool:
    return agent.exec("sh", "-c", f"grep -q '^{VMMAT} ' /proc/vmstat").code == 0


def check_counter_present(agent, expect: str) -> None:
    present = has_vmstat(agent)
    if expect == "off":
        need(not present, f"{VMMAT} exists in /proc/vmstat on a config-off kernel")
    else:
        need(present, f"{VMMAT} missing in /proc/vmstat on a config-on kernel")


def pmem_path(work: Work, size: int) -> str:
    return work.path(f"pmem-{size}.raw")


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


def boot_free(kernel: str, work: Work, size: int, expect: str | None = None) -> int:
    """Free memory of a freshly booted guest with a `size`-byte pmem device."""
    path = pmem_path(work, size)
    with open(path, "wb") as f:
        f.truncate(size)
    with guest(NAME, memory="1G", kernel=kernel, pmem=[(path, False)]) as vm:
        if expect is not None:
            check_counter_present(vm.agent, expect)
        return settled(vm.agent)


def per_gib(kernel: str, work: Work, sizes: tuple[int, int], expect: str | None = None) -> int:
    """Free memory (kB) that an extra GiB of pmem costs a guest."""
    small, big = (boot_free(kernel, work, size, expect) for size in sizes)
    return (small - big) // ((sizes[1] - sizes[0]) >> 30)


def check_mem_cost(paid_kib: int, expect: str) -> None:
    if expect == "shared":
        need(
            paid_kib < 16 * MIB,
            f"4 GiB more pmem cost {paid_kib / MIB:.1f} MiB (> 16 MiB): struct pages "
            "are allocated up front instead of shared",
        )
    else:
        need(
            CLASSIC_TOTAL_MIN < paid_kib < CLASSIC_TOTAL_MAX,
            f"4 GiB more pmem cost {paid_kib / MIB:.1f} MiB, expected classic "
            f"{CLASSIC_TOTAL_MIN // MIB}-{CLASSIC_TOTAL_MAX // MIB} MiB for up-front struct pages",
        )


def faulting(kernel: str, work: Work, size: int, expect: str) -> dict:
    """Exercise mkfs, DAX mount, writes and mmap passes, asserting counter
    presence and deltas according to `expect`."""
    with guest(
        NAME,
        memory="1G",
        kernel=kernel,
        pmem=[(pmem_path(work, size), False)],
        files={"/faultfile": tools.helper("faultfile")},
    ) as vm:
        agent = vm.agent
        check_counter_present(agent, expect)
        agent.check("mke2fs", "-F", "-b", "4096", "-i", "1048576", "/dev/pmem0")
        agent.check("mkdir", "-p", "/pm")
        agent.check("mount", "-t", "ext2", "-o", "dax", "/dev/pmem0", "/pm")
        agent.check("sh", "-c", "echo pmem-dax-works > /pm/hello.txt")

        def count() -> int | None:
            if expect == "off":
                check_counter_present(agent, "off")
                return None
            return synced_count(agent)

        base = count()
        print(f"### {VMMAT} after mkfs+mount+hello: {base}")
        rounds = []
        prev = base
        for i in range(3):
            name = f"big-{i}.bin"
            agent.check("dd", "if=/dev/zero", "of=/pm/" + name, "bs=1M", "count=256")
            created = count()
            if expect != "off":
                limit = 0 if expect == "fallback" else METADATA_SLACK
                need(
                    created - prev <= limit,
                    f"create #{i} materialized {created - prev} vmemmap pages "
                    f"(expected <= {limit})",
                )
            agent.check("/faultfile", "/pm/" + name)
            once = count()
            agent.check("/faultfile", "/pm/" + name)
            twice = count()
            if expect != "off":
                paid, again = once - created, twice - once
                print(
                    f"### round {i}: create +{created - prev}, first pass {paid} "
                    f"(expect={expect}), second pass +{again}"
                )
                if expect == "shared":
                    need(
                        EXPECTED_MATERIALIZED <= paid <= EXPECTED_MATERIALIZED + METADATA_SLACK,
                        f"round {i}: first pass materialized {paid} vmemmap pages, expected "
                        f"{EXPECTED_MATERIALIZED} + <= {METADATA_SLACK}",
                    )
                else:
                    need(paid == 0, f"fallback round {i} materialized {paid} pages on first pass")
                need(again == 0, f"round {i}: second pass materialized {again} more vmemmap pages")
                rounds.append((paid, again))
            prev = twice
        agent.check("dd", "if=/dev/zero", "of=/pm/big-0.bin", "bs=1M", "count=256",
                    "conv=notrunc")
        overwritten = count()
        if expect != "off":
            print(f"### overwrite: +{overwritten - prev} (expected 0)")
            need(overwritten == prev, "overwrite materialized vmemmap pages")
        content = agent.check("cat", "/pm/hello.txt").text()
        need(content == "pmem-dax-works\n", f"the DAX mount read back {content!r}")
        check_counter_present(agent, expect)
        return {"rounds": rounds}


def run(argv=None) -> None:
    argv = list(sys.argv[1:] if argv is None else argv)
    image = os.path.join(ROOT, "build", "kernel", "Image")
    baseline = None
    expect = "shared"
    baseline_expect = "off"
    misaligned = False
    while argv:
        if argv[0] == "--baseline" and len(argv) > 1:
            baseline, argv = argv[1], argv[2:]
        elif argv[0] == "--expect" and len(argv) > 1:
            expect, argv = argv[1], argv[2:]
        elif argv[0] == "--baseline-expect" and len(argv) > 1:
            baseline_expect, argv = argv[1], argv[2:]
        elif argv[0] == "--misaligned-pmem":
            misaligned, argv = True, argv[1:]
        elif argv[0].startswith("-"):
            raise SystemExit(
                "usage: python3 -m lab.tests.pmem_vmemmap [Image] [--baseline Image] "
                "[--expect shared|off|fallback] [--misaligned-pmem] [--baseline-expect off|fallback]"
            )
        else:
            image, argv = argv[0], argv[1:]
    need(expect in ("shared", "off", "fallback"), f"invalid --expect {expect!r}")
    need(baseline_expect in ("off", "fallback"), f"invalid --baseline-expect {baseline_expect!r}")
    prerequisites()
    extra_bytes = (4 << 20) if misaligned else 0
    sizes = (SIZES[0] + extra_bytes, SIZES[1] + extra_bytes)
    extra = (sizes[1] - sizes[0]) >> 30
    with Work(NAME) as work:
        per_gib_cost = per_gib(image, work, sizes, expect)
        paid = per_gib_cost * extra
        print(f"### {extra} GiB more pmem cost {paid / MIB:.1f} MiB of kernel memory (expect={expect})")
        check_mem_cost(paid, expect)
        faulting(image, work, sizes[0], expect)
        if baseline:
            classic = per_gib(baseline, work, sizes, baseline_expect) * extra
            gain = classic - paid
            print(f"### baseline spent {classic / MIB:.1f} MiB; kernel saved {gain / MIB:.1f} MiB")
            check_mem_cost(classic, "off")
            if expect == "shared":
                need(gain > 32 * MIB, "the baseline kernel did not spend more on pmem than this one")

if __name__ == "__main__":
    from lab.tests.common import standalone

    sys.exit(standalone(NAME, run))
