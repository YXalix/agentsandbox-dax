"""DAXFS split image with both halves in virtio-pmem: reads cost no page cache.

    pmem0  region.raw    super + base metadata + overlay + pcache (per guest)
    pmem1  backing.img   the base files' data, one read-only copy for everyone

The guest mounts `phys=<pmem0>,backing_phys=<pmem1>`: a base-file read that
misses the pcache is copied straight out of the second pmem mapping, so
the guest's own page cache stays flat however much is read — through
read() and through mmap — and nothing is written on the COW path either.
Checked here:

  - 80 MiB read + a 16 MiB mmap + binaries executed from the image leave
    Cached, Buffers, nr_file_pages and MemFree where they were, with 16-page
    fault-around reducing the mmap to about 256 actual faults;
  - the image still holds the bytes mkdaxfs baked (66 base files);
  - a writable MAP_PRIVATE mapping of a base file takes a private copy
    and leaves the file alone;
  - a writable MAP_SHARED mapping of a base file copies up on the first
    store even after read faults mapped the base pages (both direct
    PROT_WRITE and PROT_READ + mprotect), visible to pread and to a second
    guest sharing the region;
  - a read-only MAP_PRIVATE mapping maps the backing PFNs directly
    (16-page fault-around, about 256 faults for 16 MiB) and sees copy-up
    updates on its next fault;
  - an unaligned partial-page write to a base file is seeded from the
    backing and read back right, including through a previously cached
    base PFN after local and cross-guest copy-up;
  - a tmpfs stacked on a base-image directory (/etc) survives overlay
    writes and unmounts cleanly; utimensat on a base file returns;
  - writes into a fresh directory land and read back.
"""

import os
import shutil
import subprocess
import sys

from lab import tools
from lab.host import digest, md5_table
from lab.tests.common import (
    Work, drop_caches, guest, meminfo, need, pmem_namespaces, prerequisites, vmstat,
)

NAME = "daxfs-backing-pmem"
MIB = 1024
REGION = 256 << 20
MARKER = "backing-pmem-v1"
COW_TEXT = "DIRECT-BACKING-COW-OK"
SHCOW_TEXT = "SHARED-MMAP-COW-OK"
SHCOW_MPROT_TEXT = "SHARED-MPROTECT-COW-OK"
SHCOW_CROSS_TEXT = "SHARED-CROSS-COW-OK"


def build(work: Work) -> dict:
    """The source tree, its split image and the digests baked into it."""
    src = work.path("src")
    tools.busybox_tree(src)
    for sub in ("etc", "proc", "sys", "dev", "tmp", "data"):
        os.makedirs(os.path.join(src, sub))
    with open(os.path.join(src, "etc", "marker"), "w") as out:
        out.write(MARKER + "\n")
    # The COW check runs with the image as root, so its helper is part of it.
    shutil.copy2(tools.helper("privcow"), os.path.join(src, "privcow"))
    with open("/dev/urandom", "rb") as random:
        for index in range(64):
            with open(os.path.join(src, "data", f"f{index:02}.bin"), "wb") as out:
                out.write(random.read(1 << 20))
        with open(os.path.join(src, "data", "big.bin"), "wb") as out:
            out.write(random.read(16 << 20))
    with open(os.path.join(src, "data", "repeat.bin"), "wb") as out:
        out.write(b"0123456789abcdef" * 4096)
    baked = {
        f"{sub}/{name}": digest(os.path.join(src, sub, name))
        for sub in ("data", "etc")
        for name in sorted(os.listdir(os.path.join(src, sub)))
    }
    region, backing = work.path("region.raw"), work.path("backing.img")
    with open(region, "wb") as f:
        f.truncate(REGION)
    subprocess.run(
        [tools.tool("mkdaxfs"), "-d", src, "-D", region, "-s", str(REGION), "-o", backing],
        check=True, capture_output=True,
    )
    # Padded to 128 MiB like asdax does, for the shared FS-DAX vmemmap.
    with open(backing, "r+b") as f:
        size = f.seek(0, os.SEEK_END)
        need(size > 0, "mkdaxfs produced no backing file")
        f.truncate(-(-size // (128 << 20) * (128 << 20)))
    return {"region": region, "backing": backing, "baked": baked}


def memory(agent) -> dict:
    info = meminfo(agent)
    return {
        "MemFree": info["MemFree"],
        "Cached": info["Cached"],
        "Buffers": info["Buffers"],
        "nr_file_pages": vmstat(agent, "nr_file_pages") * 4,
    }


def run(argv=None) -> None:
    prerequisites(extra=[(tools.tool("mkdaxfs"), "make daxfs")])
    with Work(NAME) as work:
        built = build(work)
        files = {f"/{name}": tools.helper(name) for name in ("faultfile", "privcow", "shcow", "usock")}
        with guest(
            NAME, memory="512M", files=files,
            pmem=[(built["region"], False), (built["backing"], True)],
        ) as vm:
            agent = vm.agent

            def inside(*command, **options):
                """Run with the image as root, the way a sandbox's processes do."""
                return agent.check(*command, root="/mnt/root", **options)

            (base, size), (data, data_size) = pmem_namespaces(agent)
            agent.check("mkdir", "-p", "/mnt/root")
            agent.check(
                "mount", "-t", "daxfs",
                "-o", f"phys={base},size={size},backing_phys={data},backing_size={data_size}",
                "none", "/mnt/root",
            )
            got = agent.check("cat", "/mnt/root/etc/marker").text()
            need(got == MARKER + "\n", f"the marker reads {got!r}")
            agent.check("sh", "-c", "head -c 1048576 /dev/urandom > /mnt/root/.rand")
            # What the image needs mounted so commands can run inside it.
            agent.check("mkdir", "-p", "/mnt/root/proc", "/mnt/root/dev", "/mnt/root/sys")
            agent.check("mount", "-t", "proc", "proc", "/mnt/root/proc")
            agent.check("mount", "-o", "bind", "/dev", "/mnt/root/dev")
            agent.check("mount", "-o", "bind", "/sys", "/mnt/root/sys")

            drop_caches(agent)
            before = memory(agent)
            # Arguments are never globbed by the agent: a pattern goes through sh.
            table = md5_table(agent.check("sh", "-c", "md5sum /mnt/root/data/*.bin /mnt/root/etc/marker").text())
            agent.check("sh", "-c", "cat /mnt/root/data/big.bin > /dev/null")
            after_read = memory(agent)
            faulted = agent.check("/faultfile", "/mnt/root/data/big.bin").text()
            minflt = int(faulted.rsplit("minflt=", 1)[1])
            need(minflt <= 16, f"16 MiB mmap took {minflt} faults; PMD windows did not engage")
            print(f"### 16 MiB shared mmap completed in {minflt} faults")
            after_mmap = memory(agent)
            inside("/bin/busybox", "--list")
            after_exec = memory(agent)
            for name, point in (("read", after_read), ("mmap", after_mmap), ("exec", after_exec)):
                print(f"### after {name}: " + " ".join(f"{key} {value - before[key]:+d} kB" for key, value in point.items()))
            limits = {"Cached": 8192, "Buffers": 1024, "nr_file_pages": 2048}
            for name, point in (("read", after_read), ("mmap", after_mmap), ("exec", after_exec)):
                for key, limit in limits.items():
                    grew = point[key] - before[key]
                    need(grew < limit, f"{key} grew by {grew} kB after reading the image through {name}")
                dropped = before["MemFree"] - point["MemFree"]
                need(dropped < 4096, f"MemFree dropped {dropped} kB: reads allocated more than a page table's worth")

            for path, want in built["baked"].items():
                got = table.get("/mnt/root/" + path)
                need(got == want, f"{path} reads {got}, mkdaxfs baked {want}")
            print(f"### {len(built['baked'])} base files read back through backing_phys with their baked bytes")

            for attempt in range(2):
                agent.check("/faultfile", "/mnt/root/data/repeat.bin", "0", "0123456789abcdef")
            print("### repeated shared mappings of one base file preserve its bytes")

            # mm downgrades vm_page_prot to read-only for shared writable
            # VMAs with ->pfn_mkwrite (vma_wants_writenotify), so read faults
            # map base pages read-only and the first store copies up.
            got = agent.check("/shcow", "/mnt/root/data/f02.bin", "100", SHCOW_TEXT).text().strip()
            need(got.startswith("SHCOW-OK"), f"shared writable mmap COW failed: {got!r}")
            agent.check("/faultfile", "/mnt/root/data/f02.bin", "100", SHCOW_TEXT)
            got = agent.check(
                "/shcow", "/mnt/root/data/repeat.bin", "100", SHCOW_MPROT_TEXT, "mprotect"
            ).text().strip()
            need(got.startswith("SHCOW-OK"), f"mprotect shared mmap COW failed: {got!r}")
            agent.check("/faultfile", "/mnt/root/data/repeat.bin", "100", SHCOW_MPROT_TEXT)
            print("### shared writable MAP_SHARED read-then-write copies up (direct and mprotect)")

            # Read-only private mappings cannot gain write permission, so
            # faults may map the backing PFNs directly, fault-around included.
            faulted = agent.check("/faultfile", "-private", "/mnt/root/data/big.bin").text()
            minflt = int(faulted.rsplit("minflt=", 1)[1])
            need(minflt <= 16, f"16 MiB private mmap took {minflt} faults; whole-window sweeps did not engage")
            print(f"### 16 MiB private mmap completed in {minflt} faults")
            for attempt in range(2):
                agent.check("/faultfile", "-private", "/mnt/root/data/repeat.bin", "0", "0123456789abcdef")
            print("### repeated private mappings of one base file preserve its bytes")

            # A file written through the write path lives in the overlay
            # pool; write batches of at least one PMD window are 2 MiB
            # aligned, so PMD faults must engage on mmaps of it as well.
            agent.check("sh", "-c", "dd if=/dev/urandom of=/mnt/root/data/ovl.bin bs=4M count=4 2>/dev/null")
            written = agent.check("md5sum", "/mnt/root/data/ovl.bin").text().split()[0]
            faulted = agent.check("/faultfile", "/mnt/root/data/ovl.bin").text()
            minflt = int(faulted.rsplit("minflt=", 1)[1])
            need(minflt <= 16, f"16 MiB mmap of a written file took {minflt} faults; overlay PMD windows did not engage")
            print(f"### 16 MiB shared mmap of a written (overlay) file completed in {minflt} faults")
            faulted = agent.check("/faultfile", "-private", "/mnt/root/data/ovl.bin").text()
            minflt = int(faulted.rsplit("minflt=", 1)[1])
            need(minflt <= 16, f"16 MiB private mmap of a written file took {minflt} faults; overlay sweeps did not engage")
            print(f"### 16 MiB private mmap of a written (overlay) file completed in {minflt} faults")
            got = agent.check("md5sum", "/mnt/root/data/ovl.bin").text().split()[0]
            need(got == written, f"ovl.bin reads {got}, it was written as {written}")
            print("### the written file reads back with its written bytes")

            # Socket/FIFO creation goes through ->mknod: Xorg binds
            # /tmp/.X11-unix/X0, and without these markers OSWorld's
            # prepare.sh dies silently (set -e on test -S) on a daxfs root.
            got = agent.check("/usock", "/mnt/root/data").text().strip()
            need(got.startswith("USOCK-OK"), f"unix socket/fifo on daxfs failed: {got!r}")
            print("### unix socket bind/connect and mkfifo work on daxfs")

            agent.check("/faultfile", "/mnt/root/data/f01.bin")
            with guest(
                NAME + "-writer", memory="512M", files=files,
                pmem=[(built["region"], False), (built["backing"], True)],
            ) as writer:
                (other_base, other_size), (other_data, other_data_size) = pmem_namespaces(writer.agent)
                writer.agent.check("mkdir", "-p", "/mnt/root")
                writer.agent.check(
                    "mount", "-t", "daxfs",
                    "-o", f"phys={other_base},size={other_size},backing_phys={other_data},backing_size={other_data_size}",
                    "none", "/mnt/root",
                )
                writer.agent.check(
                    "sh", "-c",
                    f"printf {COW_TEXT} | dd of=/mnt/root/data/f01.bin bs=1 seek=100 conv=notrunc 2>/dev/null",
                )
                agent.check("/faultfile", "/mnt/root/data/f01.bin", "100", COW_TEXT)
            print("### cross-guest copy-up invalidated the cached base PFN")

            # A fresh read-only private mapping must see the same update.
            agent.check("/faultfile", "-private", "/mnt/root/data/f01.bin", "100", COW_TEXT)
            print("### cross-guest copy-up is visible to a fresh private mapping")

            # Copy-up triggered by ->pfn_mkwrite (shared writable mmap store)
            # must publish and bump data_epoch for other guests too.
            agent.check("/faultfile", "/mnt/root/data/f03.bin")
            with guest(
                NAME + "-shwriter", memory="512M", files=files,
                pmem=[(built["region"], False), (built["backing"], True)],
            ) as shwriter:
                (sh_base, sh_size), (sh_data, sh_data_size) = pmem_namespaces(shwriter.agent)
                shwriter.agent.check("mkdir", "-p", "/mnt/root")
                shwriter.agent.check(
                    "mount", "-t", "daxfs",
                    "-o", f"phys={sh_base},size={sh_size},backing_phys={sh_data},backing_size={sh_data_size}",
                    "none", "/mnt/root",
                )
                shwriter.agent.check("/shcow", "/mnt/root/data/f03.bin", "100", SHCOW_CROSS_TEXT)
            agent.check("/faultfile", "/mnt/root/data/f03.bin", "100", SHCOW_CROSS_TEXT)
            print("### cross-guest shared-mmap copy-up invalidated the cached base PFN")

            need(inside("/privcow", "/etc/marker").text().strip() == "PRIVATE-COW-OK", "MAP_PRIVATE write was not private")
            inside("touch", "-c", "/etc/marker", timeout=30)  # utimensat used to deadlock in ->setattr
            agent.check("sh", "-c", "head -c 524288 /mnt/root/.rand > /mnt/root/guest_w.bin; wc -c < /mnt/root/guest_w.bin")
            agent.check("/faultfile", "/mnt/root/data/f00.bin")
            got = inside(
                "sh", "-c",
                f"printf {COW_TEXT} | dd of=/data/f00.bin bs=1 seek=100 conv=notrunc 2>/dev/null; "
                "dd if=/data/f00.bin bs=1 skip=100 count=21 2>/dev/null; echo",
            ).text().strip()
            need(got == COW_TEXT, f"the unaligned partial overwrite read back {got!r}")
            agent.check("/faultfile", "/mnt/root/data/f00.bin", "100", COW_TEXT)

            # A tmpfs on a base-image directory must survive overlay writes and unmount cleanly.
            agent.check("sh", "-c", "echo x > /mnt/root/overlay-probe")
            inside("mount", "-t", "tmpfs", "tmpfs", "/etc")
            inside("sh", "-c", "echo in-tmpfs > /etc/mntprobe")
            need(inside("cat", "/etc/mntprobe").text() == "in-tmpfs\n", "the tmpfs over /etc lost its file")
            inside("grep", "-q", " /etc tmpfs ", "/proc/mounts")
            inside("umount", "/etc")
            need(inside("cat", "/etc/marker").text() == MARKER + "\n", "/etc did not come back after the tmpfs was unmounted")
            inside("mkdir", "-p", "/nested.d")
            inside("sh", "-c", "head -c 262144 /.rand > /nested.d/nested.bin; md5sum /nested.d/nested.bin")
            tree = md5_table(inside("sh", "-c", "find / -xdev -type f ! -path '/.*' | sort | xargs md5sum").text())
            need(len(tree) >= len(built["baked"]), f"the image lists {len(tree)} files, fewer than it was built with")


if __name__ == "__main__":
    from lab.tests.common import standalone

    sys.exit(standalone(NAME, run))
