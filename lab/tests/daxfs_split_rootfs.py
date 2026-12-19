"""A DAXFS split image as the guest's root filesystem, its data on ublk.

    virtio-pmem region  super + base metadata + overlay + pcache (this guest's)
    /dev/vda           the base files' data: a read-only ublk loop device
                       over backing.img, served by the asdax ublk daemon

The guest mounts `phys=<pmem0>,backing=/dev/vda` and every command of the
test then runs with the image as its root — the way processes in a sandbox
do — so each binary it runs and each file it reads is base-image data
resolved through the pcache from the ublk-backed backing.

Checked: base reads (marker, a 1 MiB seed, busybox itself); kernel
filesystems mounted on the daxfs root (the removed d_revalidate used to
make that a silent no-op); overlay writes through write() and through a
shared writable mmap, read back inside the guest and pulled to the host;
an overlay delete; a nested directory; and a whole-image digest listing.
"""

import os
import shutil
import subprocess
import sys

from lab import tools
from lab.host import digest, md5_table
from lab.tests.common import Work, guest, need, pmem_namespaces, prerequisites, require_root
from lab.ublk import DAEMON, UblkDaemon

NAME = "daxfs-split-rootfs"
REGION = 128 << 20
MARKER = "split-rootfs-v1"


def build(work: Work) -> dict:
    """The source tree, its split image, and the seed's digest."""
    src = work.path("src")
    tools.busybox_tree(src)
    for sub in ("etc", "proc", "sys", "dev", "tmp"):
        os.makedirs(os.path.join(src, sub))
    shutil.copy2(tools.helper("mmapwrite"), os.path.join(src, "mmapwrite"))
    with open(os.path.join(src, "etc", "marker"), "w") as out:
        out.write(MARKER + "\n")
    with open("/dev/urandom", "rb") as random, open(os.path.join(src, "seed.bin"), "wb") as out:
        out.write(random.read(1 << 20))
    region, backing = work.path("region.raw"), work.path("backing.img")
    with open(region, "wb") as f:
        f.truncate(REGION)
    subprocess.run(
        [tools.tool("mkdaxfs"), "-d", src, "-D", region, "-s", str(REGION), "-o", backing],
        check=True, capture_output=True,
    )
    need(os.path.getsize(backing) > 0, "mkdaxfs wrote no backing file")
    return {"region": region, "backing": backing, "seed": digest(os.path.join(src, "seed.bin"))}


def run(argv=None) -> None:
    prerequisites(extra=[(tools.tool("mkdaxfs"), "make daxfs"), (DAEMON, "make ublk-daemon")])
    require_root()
    with Work(NAME) as work:
        built = build(work)
        with UblkDaemon(log=work.path("ublk-daemon.log")) as daemon:
            _, device = daemon.loop(built["backing"], read_only=True)
            with guest(NAME, memory="512M", pmem=[(built["region"], False)], disks=[(device, True)]) as vm:
                agent = vm.agent

                def inside(*command, **options):
                    """Run with the image as root, the way a sandbox's processes do."""
                    return agent.check(*command, root="/mnt/root", **options)

                (base, size), = pmem_namespaces(agent)
                agent.check("mkdir", "-p", "/mnt/root")
                agent.check(
                    "mount", "-t", "daxfs", "-o", f"phys={base},size={size},backing=/dev/vda",
                    "none", "/mnt/root",
                )
                got = agent.check("cat", "/mnt/root/etc/marker").text()
                need(got == MARKER + "\n", f"the marker reads {got!r} through the ublk backing")
                seed = agent.check("md5sum", "/mnt/root/seed.bin").text().split()[0]
                need(seed == built["seed"], f"the seed reads {seed} through the ublk backing, baked {built['seed']}")
                agent.check("mkdir", "-p", "/mnt/root/proc", "/mnt/root/dev", "/mnt/root/sys")
                agent.check("mount", "-t", "proc", "proc", "/mnt/root/proc")
                agent.check("mount", "-o", "bind", "/dev", "/mnt/root/dev")
                agent.check("mount", "-o", "bind", "/sys", "/mnt/root/sys")
                agent.check("sh", "-c", "head -c 1048576 /dev/urandom > /mnt/root/.rand")
                banner = inside("sh", "-c", "/bin/busybox 2>&1 | head -1").text()
                need("BusyBox" in banner, f"busybox out of the image printed {banner!r}")
                print("### base reads through backing=/dev/vda: marker, seed digest, busybox")

                # Kernel filesystems mounted on the daxfs root after it is mounted.
                inside("mount", "-t", "tmpfs", "none", "/tmp")
                inside("sh", "-c", "grep -q ' /proc proc ' /proc/mounts && grep -q ' /tmp tmpfs ' /proc/mounts && touch /tmp/.probe")
                inside("umount", "/tmp")
                print("### proc and a tmpfs mount and unmount on the daxfs root")

                def written(path: str, command: str) -> str:
                    """Run a write in the image and check the guest's digest against the host's."""
                    printed = inside("sh", "-c", f"{command}; md5sum {path}").text().split()[0]
                    pulled = digest(agent.get("/mnt/root" + path))
                    need(printed == pulled, f"{path}: the guest reports {printed}, the host pulled {pulled}")
                    return printed

                written("/guest_w.bin", "head -c 1048576 /.rand > /guest_w.bin")
                written("/nested.d/nested.bin", "mkdir -p /nested.d; head -c 262144 /.rand > /nested.d/nested.bin")
                need(inside("/mmapwrite", "/guest_m.bin", "524288").text().startswith("mmapwrite ok"), "mmap write did not read back")
                written("/guest_m.bin", "true")
                inside("sh", "-c", "cp /seed.bin /del.bin && rm /del.bin && test ! -e /del.bin")
                print("### overlay writes through write() and mmap, a delete, a nested directory: all read back")

                tree = md5_table(inside("sh", "-c", "find / -xdev -type f ! -path '/.*' | sort | xargs md5sum").text())
                need(tree.get("/seed.bin") == built["seed"], "the tree listing lost the seed")
                need({"/guest_w.bin", "/guest_m.bin", "/nested.d/nested.bin"} <= set(tree), f"the tree lists {sorted(tree)}")
                print(f"### the image lists {len(tree)} files after the workload")


if __name__ == "__main__":
    from lab.tests.common import standalone

    sys.exit(standalone(NAME, run))
