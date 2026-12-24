"""The lab test suites and their runner.

    python3 -m lab test              # fast suites (no root needed)
    python3 -m lab test --all        # plus the root suites (sudo re-exec)
    python3 -m lab test <name>...    # only these
    python3 -m lab test --list       # what each suite proves

A suite is either a module in this package (a `run(argv)` function) or a
cargo integration test of asdax.  Either way it runs as its own process and
is judged by its exit code alone: 0 pass, 97 skipped (prerequisite missing,
hint printed), anything else failed.  Full output lands in
build/selftest/last/<name>.log.
"""

from typing import NamedTuple, Optional, Tuple


class Suite(NamedTuple):
    name: str
    cls: str  # "fast": any user; "root": needs root
    help: str
    needs: Tuple[Tuple[str, str], ...] = ()  # (path from the repo, how to get it)
    module: str = ""  # the lab.tests module, when it is not named like the suite
    args: Tuple[str, ...] = ()  # extra argv for the test module
    rust: Optional[str] = None  # cargo integration test name instead of a module
    command: Tuple[str, ...] = ()  # explicit argv instead of a module or rust test
    timeout: int = 900  # seconds before the runner stops the suite


SUITES = (
    Suite("tracebench-selftest", "fast", "offline unit checks for tracebench specs, roles, datasets and report",
          command=("python3", "-m", "tracebench.selftest")),
    Suite("pmem-vmemmap", "fast", "FS-DAX shared vmemmap: what 2 GiB of pmem costs a guest"),
    Suite("erofs-ishare", "fast", "EROFS page-cache share through fingerprint xattrs", needs=(("build/bin/mkfs.erofs", "make erofs"),)),
    Suite("erofs-daxfs-share", "fast", "EROFS dax=always on one shared pmem, two guests", module="daxfs_share", needs=(("build/bin/mkfs.erofs", "make erofs"),), args=("erofs",)),
    Suite("daxfs-share", "fast", "in-tree DAXFS on one shared pmem, two guests", module="daxfs_share", args=("daxfs",)),
    Suite("daxfs-backing-pmem", "fast", "backing_phys= reads straight from pmem: zero guest page cache"),
    Suite("daxfs-split-rootfs", "root", "split DAXFS as the guest root: metadata in pmem, data on ublk", needs=(("build/bin/asdax-ublk-daemon", "make ublk-daemon"),)),
    Suite("product-cow-isolation", "root", "the service: COW isolation, poison containment, teardown", needs=(("build/bin/asdax-ublk-daemon", "make ublk-daemon"),), rust="cow_isolation_smoke"),
    Suite("product-agent", "root", "the guest agent over vsock: exec/pull/push on a restored sandbox", needs=(("build/bin/asdax-ublk-daemon", "make ublk-daemon"),), rust="agent_smoke"),
    Suite("product-firecracker", "root", "Firecracker microVM: snapshot restore, TAP ip switch, sharing, agent relay", needs=(("build/bin/asdax-ublk-daemon", "make ublk-daemon"),), rust="firecracker_smoke"),
    Suite("product-pmem-share", "root", "pmem service mode: two sandboxes share one EROFS lower page set on the host", needs=(("build/bin/asdax-ublk-daemon", "make ublk-daemon"), ("build/bin/mkfs.erofs", "make erofs")), rust="pmem_share_smoke"),
)
