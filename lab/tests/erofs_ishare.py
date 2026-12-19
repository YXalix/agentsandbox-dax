"""EROFS page-cache share: same-fingerprint files share their pages.

mkfs.erofs >= 1.9 hashes every regular file (`--xattr-inode-digest`) and
marks the image with the COMPAT_ISHARE_XATTRS feature.  A guest mounting
such an image `inode_share,domain_id=t1` groups files with one fingerprint
onto a shared inode, across mounts and across images: reading one fills
the page cache for all of them.  An image built without digests, mounted
plain, is the control.

Three drives carry the same three files (8 MiB each: `dup_a`, `dup_b` with
identical content, and `unique`):

    vda  digests, inode_share   vdb  digests, inode_share   vdc  plain

What is checked, from the guest's `Cached` after drop_caches:
  - reading one shared file adds about its size once (8 MiB);
  - the second copy in the same mount adds nothing (it would add 8 MiB);
  - the same file in the other shared image adds nothing (8 MiB unshared);
  - the two plain files add twice their size: no sharing there;
  - O_DIRECT is refused on a shared mount and works on the plain one;
  - every read returns the bytes the host holds.
"""

import os
import shutil
import struct
import subprocess
import sys

from lab import tools
from lab.host import digest
from lab.tests.common import Skip, Work, drop_caches, guest, meminfo, need, prerequisites

NAME = "erofs-ishare"
MIB = 1024
FSIZE = 8 << 20
COMPAT_ISHARE_XATTRS = 0x20
FILES = ("dup_a", "dup_b", "unique")


def build_images(work: Work) -> dict:
    """The source tree and its three images; the digests the host expects."""
    src = work.path("src")
    os.makedirs(src)
    with open("/dev/urandom", "rb") as random:
        for name in ("dup_a", "unique"):
            with open(os.path.join(src, name), "wb") as out:
                out.write(random.read(FSIZE))
    shutil.copyfile(os.path.join(src, "dup_a"), os.path.join(src, "dup_b"))
    expected = {name: digest(os.path.join(src, name)) for name in FILES}
    mkfs = tools.tool("mkfs.erofs")
    images = {}
    for name, digests in (("erofs1", True), ("erofs2", True), ("erofs3", False)):
        path = work.path(f"{name}.img")
        command = [mkfs, *(["--xattr-inode-digest"] if digests else []), path, src]
        subprocess.run(command, check=True, capture_output=True)
        # The superblock sits at byte 1024: magic, then feature_compat at +8.
        with open(path, "rb") as f:
            f.seek(1024)
            superblock = f.read(64)
        magic, features = struct.unpack_from("<I", superblock)[0], struct.unpack_from("<I", superblock, 8)[0]
        need(magic == 0xE0F5E1E2, f"{path} is not an EROFS image")
        ishare = bool(features & COMPAT_ISHARE_XATTRS)
        need(ishare == digests, f"{path}: ishare feature bit is {ishare}, wanted {digests}")
        print(f"### {name}.img: ishare feature bit {ishare} (feature_compat={features:#x})")
        images[name] = path
    return {"expected": expected, **images}


def read(*paths):
    return ("sh", "-c", "; ".join(f"dd if={path} of=/dev/null bs=1M 2>/dev/null" for path in paths))


def cached_after(agent, *paths) -> int:
    """Guest `Cached` (kB) with cold caches after reading `paths`."""
    drop_caches(agent)
    agent.check(*read(*paths))
    return meminfo(agent)["Cached"]


def run(argv=None) -> None:
    prerequisites(extra=[(tools.tool("mkfs.erofs"), "make erofs")])
    mkfs = tools.tool("mkfs.erofs")
    help_text = subprocess.run([mkfs, "--help"], capture_output=True)
    if b"xattr-inode-digest" not in help_text.stdout + help_text.stderr:
        raise Skip(f"{mkfs} has no --xattr-inode-digest (need mkfs.erofs >= 1.9)", "make erofs (stock build is 1.9.4)")
    with Work(NAME) as work:
        built = build_images(work)
        with guest(NAME, disks=[(built[name], True) for name in ("erofs1", "erofs2", "erofs3")]) as vm:
            agent = vm.agent
            agent.check("mkdir", "-p", "/m1", "/m2", "/m3")
            agent.check("mount", "-t", "erofs", "-o", "ro,inode_share,domain_id=t1", "/dev/vda", "/m1")
            agent.check("mount", "-t", "erofs", "-o", "ro,inode_share,domain_id=t1", "/dev/vdb", "/m2")
            agent.check("mount", "-t", "erofs", "-o", "ro", "/dev/vdc", "/m3")
            log = agent.check("dmesg").text()
            need(
                "Turning off inode_share" not in log,
                "the kernel turned inode_share off: " + log[log.find("Turning off") :][:200],
            )

            base = meminfo(agent)["Cached"]
            one = cached_after(agent, "/m1/dup_a")
            both = cached_after(agent, "/m1/dup_a", "/m1/dup_b")
            drop_caches(agent)
            agent.check(*read("/m1/dup_a"))
            before = meminfo(agent)["Cached"]
            agent.check(*read("/m2/dup_a"))
            cross = meminfo(agent)["Cached"] - before
            plain = cached_after(agent, "/m3/dup_a", "/m3/dup_b")
            deltas = {
                "one shared file": one - base,
                "both shared copies": both - base,
                "same file from the second shared image": cross,
                "the two plain copies": plain - base,
            }
            for what, size in deltas.items():
                print(f"### {what}: Cached {size / MIB:+.1f} MiB")
            need(6 * MIB <= deltas["one shared file"] <= 11 * MIB, "reading one 8 MiB shared file did not cost about 8 MiB")
            need(deltas["both shared copies"] <= deltas["one shared file"] + 3 * MIB, "the second copy in the same shared mount added its own pages")
            need(abs(deltas["same file from the second shared image"]) <= 3 * MIB, "the second shared image did not reuse the pages of the first")
            need(deltas["the two plain copies"] >= 13 * MIB, "the plain mount did not cache both copies separately")

            shared_direct = agent.exec("dd", "if=/m1/dup_a", "of=/dev/null", "bs=4k", "iflag=direct").code
            plain_direct = agent.exec("dd", "if=/m3/dup_a", "of=/dev/null", "bs=4k", "iflag=direct").code
            print(f"### O_DIRECT: shared mount exits {shared_direct}, plain mount exits {plain_direct}")
            need(shared_direct != 0, "O_DIRECT worked on a shared mount")
            need(plain_direct == 0, "O_DIRECT failed on the plain mount")

            table = dict(
                line.split()[::-1]
                for line in agent.check("md5sum", *[f"/{mount}/{name}" for mount in ("m1", "m2", "m3") for name in FILES]).text().splitlines()
            )
            for mount in ("m1", "m2", "m3"):
                for name in FILES:
                    need(table[f"/{mount}/{name}"] == built["expected"][name], f"/{mount}/{name} does not hold the host's bytes")


if __name__ == "__main__":
    from lab.tests.common import standalone

    sys.exit(standalone(NAME, run))
