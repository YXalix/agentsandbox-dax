"""One read-only lower image, two guests: do they share its pages?

Guest A and guest B both get the same virtio-pmem backing file (read-only)
and read an 80 MiB data set from it: read() over all of it, then mmap
faults over 48 MiB (read() alone would not exercise PFN insert).

    erofs   `mount -t erofs -o ro,dax=always` — the pmem mode's lower
    daxfs   `mount -t daxfs -o phys=...,size=...` — the in-tree DAXFS

Promises, for both:
  - both guests read exactly the bytes the host holds;
  - the host holds one copy: the backing file's residency stays near the
    data set's size although two guests read it, and the two QEMUs share
    the mapping;
  - the guests' own page cache stays flat: nothing is copied into RAM.

The kernel-side cost is what separates the modes and is printed, not
asserted: EROFS FS-DAX materializes vmemmap struct pages, DAXFS does not.

    python3 -m lab.tests.daxfs_share [erofs|daxfs] [Image]
"""

import os
import subprocess
import sys

from lab import tools
from lab.arch import ROOT
from lab.host import digest, resident, sharing
from lab.tests.common import (
    Work, drop_caches, guest, meminfo, need, pmem_namespaces, prerequisites,
)

NAME = "daxfs-share"
MIB = 1024
DATA = {"f1.bin": 32, "f2.bin": 32, "f3.bin": 16}  # MiB
MARKER = "daxfs-share-v1"


def build(work: Work, mode: str) -> dict:
    """The rootfs tree, its image for `mode`, and the digests expected."""
    rootfs = work.path("rootfs")
    tools.busybox_tree(rootfs)
    os.makedirs(os.path.join(rootfs, "etc"))
    os.makedirs(os.path.join(rootfs, "data"))
    with open(os.path.join(rootfs, "etc", "marker"), "w") as out:
        out.write(MARKER + "\n")
    with open("/dev/urandom", "rb") as random:
        for name, mib in DATA.items():
            with open(os.path.join(rootfs, "data", name), "wb") as out:
                out.write(random.read(mib << 20))
    image = work.path(f"rootfs.{mode}")
    if mode == "erofs":
        command = [tools.tool("mkfs.erofs"), image, rootfs]
    else:
        command = [tools.tool("mkdaxfs"), "-d", rootfs, "-o", image]
    subprocess.run(command, check=True, capture_output=True)
    # Padded to 2 MiB the way the pmem templates are.
    with open(image, "r+b") as f:
        size = f.seek(0, os.SEEK_END)
        f.truncate(-(-size // (2 << 20) * (2 << 20)))
    expected = {name: digest(os.path.join(rootfs, "data", name)) for name in DATA}
    return {"image": image, "expected": expected, "bytes": sum(DATA.values()) << 20}


def read_all(agent, mode: str) -> dict:
    """Mount the lower, read it, fault part of it; memory before and after."""
    agent.check("mkdir", "-p", "/mnt/lower")
    if mode == "erofs":
        agent.check("mount", "-t", "erofs", "-o", "ro,dax=always", "/dev/pmem0", "/mnt/lower")
    else:
        # The region shows up as a pmem namespace; its sysfs resource and
        # size are the guest-physical base daxfs is mounted by.
        base, size = pmem_namespaces(agent)[0]
        agent.check("mount", "-t", "daxfs", "-o", f"phys={base},size={size}", "none", "/mnt/lower")
    got = agent.check("cat", "/mnt/lower/etc/marker").text()
    need(got == MARKER + "\n", f"the marker reads {got!r}")
    drop_caches(agent)
    before = meminfo(agent)
    table = dict(
        line.split()[::-1]
        for line in agent.check("md5sum", *[f"/mnt/lower/data/{name}" for name in DATA]).text().splitlines()
    )
    for name in ("f1.bin", "f3.bin"):
        agent.check("/faultfile", f"/mnt/lower/data/{name}")
    drop_caches(agent)
    after = meminfo(agent)
    return {"md5": table, "before": before, "after": after}


def run(argv=None) -> None:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] not in ("erofs", "daxfs"):
        raise SystemExit("usage: python3 -m lab.tests.daxfs_share erofs|daxfs [Image]")
    mode, argv = argv[0], argv[1:]
    image = argv[0] if argv else os.path.join(ROOT, "build", "kernel", "Image")
    extra = {"erofs": (tools.tool("mkfs.erofs"), "make erofs"), "daxfs": (tools.tool("mkdaxfs"), "make daxfs")}
    prerequisites(extra=[extra[mode]])
    label = "erofs-daxfs-share" if mode == "erofs" else NAME
    with Work(label) as work:
        built = build(work, mode)
        options = dict(memory="512M", kernel=image, pmem=[(built["image"], True)],
                       files={"/faultfile": tools.helper("faultfile")})
        with guest(f"{label}-a", **options) as first, guest(f"{label}-b", **options) as second:
            results = [read_all(vm.agent, mode) for vm in (first, second)]
            # Both guests are still mapping the file here: that is the proof.
            proof = sharing(first.pid, second.pid, built["image"])
            held = resident(built["image"])
        print(f"### {mode}: {proof.proof}")
        print(f"### {mode}: {held / MIB / MIB:.1f} MiB of the image resident on the host "
              f"after two guests read {built['bytes'] / MIB / MIB:.0f} MiB")
        for role, result in zip("ab", results):
            for name, want in built["expected"].items():
                got = result["md5"].get(f"/mnt/lower/data/{name}")
                need(got == want, f"guest {role} read {got} from {name}, the host holds {want}")
            grown = (result["after"]["Cached"] - result["before"]["Cached"]) / MIB
            freed = (result["after"]["MemFree"] - result["before"]["MemFree"]) / MIB
            print(f"### {mode}: guest {role} after reading 80 MiB: Cached {grown:+.1f} MiB, MemFree {freed:+.1f} MiB")
            need(grown < 4, f"guest {role} cached {grown:.1f} MiB of the lower in its own page cache")
        need(proof.shared, "the two guests did not share the backing file's pages")
        need(held <= 3 * built["bytes"] // 2,
             "the host holds more than one and a half copies of a file two guests only read")


if __name__ == "__main__":
    from lab.tests.common import label, standalone

    name = "erofs-daxfs-share" if sys.argv[1:2] == ["erofs"] else NAME
    sys.exit(standalone(name, run))
