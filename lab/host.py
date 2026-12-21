"""The host's view of a guest: QEMU's mappings, page residency, hashes.

Tests pair what a guest reports about itself with what the host sees from
outside — whether two QEMUs really share a file's pages, whether a backing
file sits in the page cache once, whether what the guest read is what the
host holds.
"""

import ctypes
import hashlib
import io
import mmap
import os
import struct
from typing import Dict, Iterable, List, NamedTuple, Set, Tuple

PAGE = mmap.PAGESIZE
_SMAPS_FIELDS = (
    "Rss",
    "Pss",
    "Shared_Clean",
    "Shared_Dirty",
    "Private_Clean",
    "Private_Dirty",
)


def digest(source, name: str = "md5") -> str:
    """Hex digest of a file path or of the bytes themselves."""
    hasher = hashlib.new(name)
    data = io.BytesIO(source) if isinstance(source, bytes) else open(source, "rb")
    with data as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def md5s(paths: Iterable[str], relative_to: str = "") -> Dict[str, str]:
    """`path -> md5` for files; keys are made relative to `relative_to`."""
    return {
        os.path.relpath(path, relative_to) if relative_to else path: digest(path)
        for path in paths
    }


def md5_table(text: str) -> Dict[str, str]:
    """`path -> md5` from busybox `md5sum` output (`<md5>  <path>` lines)."""
    table = {}
    for line in text.splitlines():
        fields = line.split()
        if len(fields) == 2 and len(fields[0]) == 32 and all(c in "0123456789abcdef" for c in fields[0]):
            table[fields[1]] = fields[0]
    return table


def resident(path: str) -> int:
    """Bytes of `path` that sit in the host page cache (mincore)."""
    size = os.path.getsize(path)
    if size == 0:
        return 0
    fd = os.open(path, os.O_RDONLY)
    try:
        # Private and writable so ctypes can hand out its address; nothing
        # is written, and mincore still reports the file's cache.
        view = mmap.mmap(fd, size, flags=mmap.MAP_PRIVATE, prot=mmap.PROT_READ | mmap.PROT_WRITE)
    finally:
        os.close(fd)
    try:
        pages = -(-size // PAGE)
        vector = (ctypes.c_ubyte * pages)()
        address = ctypes.addressof((ctypes.c_ubyte * size).from_buffer(view))
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.mincore(ctypes.c_void_p(address), ctypes.c_size_t(pages * PAGE), vector) != 0:
            raise OSError(ctypes.get_errno(), "mincore", path)
        return sum(1 for byte in vector if byte & 1) * PAGE
    finally:
        view.close()


def vmm_pids() -> List[int]:
    """Every QEMU or Firecracker on the host, found by executable."""
    pids = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            exe = os.readlink(f"/proc/{entry}/exe")
        except OSError:
            continue
        name = os.path.basename(exe)
        if name.startswith("qemu-system") or name == "firecracker":
            pids.append(int(entry))
    return sorted(pids)


qemu_pids = vmm_pids


def mappings(pid: int, needle: str) -> List[Tuple[int, int]]:
    """Address ranges of `pid` mapped from the file whose path holds `needle`."""
    ranges = []
    with open(f"/proc/{pid}/maps") as f:
        for line in f:
            fields = line.split(None, 5)
            if len(fields) == 6 and needle in fields[5]:
                start, end = fields[0].split("-")
                ranges.append((int(start, 16), int(end, 16)))
    return ranges


def smaps(pid: int, needle: str) -> Dict[str, int]:
    """Sums (kB) of the smaps counters over the mappings that hold `needle`."""
    wanted = set(mappings(pid, needle))
    totals = {name: 0 for name in _SMAPS_FIELDS}
    with open(f"/proc/{pid}/smaps") as f:
        inside = False
        for line in f:
            fields = line.split()
            if fields and "-" in fields[0] and ":" not in fields[0]:
                start, end = fields[0].split("-")
                inside = (int(start, 16), int(end, 16)) in wanted
            elif inside and fields[0] in [name + ":" for name in _SMAPS_FIELDS]:
                totals[fields[0][:-1]] += int(fields[1])
    return totals


def pfns(pid: int, needle: str) -> Set[int]:
    """Frame numbers behind `pid`'s mappings of `needle`; empty when the
    kernel hides them (no CAP_SYS_ADMIN over the process)."""
    found: Set[int] = set()
    try:
        with open(f"/proc/{pid}/pagemap", "rb", 0) as pm:
            for start, end in mappings(pid, needle):
                pm.seek(start // PAGE * 8)
                data = pm.read((end - start) // PAGE * 8)
                for (entry,) in struct.iter_unpack("<Q", data[: len(data) // 8 * 8]):
                    frame = entry & ((1 << 55) - 1)
                    if entry >> 63 & 1 and frame:
                        found.add(frame)
    except OSError:
        return set()
    return found


class Sharing(NamedTuple):
    """How two processes that map one file were shown to share its pages."""
    proof: str
    shared: bool


def sharing(first: int, second: int, path: str) -> Sharing:
    """Do QEMUs `first` and `second` share the pages of the file `path`?

    Both map it MAP_SHARED, so the pages are shared by construction; the
    question is which counter this host kernel lets us read.  With
    CAP_SYS_ADMIN the frame numbers of /proc/<pid>/pagemap intersect.
    Otherwise residency has to do: two mappings that each report tens of
    MiB of Rss cannot hold separate copies of a file that has only one
    copy's worth of pages in the page cache.
    """
    a, b = pfns(first, path), pfns(second, path)
    if a and b:
        overlap = len(a & b)
        return Sharing(f"pagemap: {len(a)} and {len(b)} frames, {overlap} in common", overlap > 0)
    rss = [smaps(pid, path)["Rss"] for pid in (first, second)]
    held = resident(path) // 1024
    return Sharing(
        f"smaps (pagemap frames hidden): Rss {rss[0]} and {rss[1]} kB over a file "
        f"with {held} kB resident",
        min(rss) > 0 and held < sum(rss) * 3 // 4,
    )
