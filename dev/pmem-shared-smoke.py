#!/usr/bin/env python3
"""Shared read-only page cache check for two pmem-mode sandboxes.

Boots two sandboxes of one pmem template, makes both guests read the same
files of the EROFS lower through FS-DAX, then proves on the host that the
pages behind those reads are one physical copy shared by both QEMUs:

  - ``fincore`` on the template image: resident bytes rise after the first
    guest reads and stay put after the second;
  - ``/proc/<pid>/pagemap`` of both QEMU processes over the pmem backend
    VMA: the pages the guests read resolve to the same PFNs;
  - guest ``Cached`` before/after the reads: FS-DAX does not fill a guest
    page cache of its own;
  - both QEMUs use ``MAP_PRIVATE`` on the same buffered-loop RAM device.

Usage:
  ASDAX_API_URL=http://127.0.0.1:8931 \\
    uv run --with e2b==2.46.0 python3 dev/pmem-shared-smoke.py <template>
"""

import os
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

from e2b import Sandbox

API_URL = os.environ.get("ASDAX_API_URL", "http://127.0.0.1:8931")
OPTS = {"api_key": "local", "api_url": API_URL, "sandbox_url": API_URL}
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from lab.arch import arch  # noqa: E402

PAGE = os.sysconf("SC_PAGE_SIZE")

# Reads everything above 8k on the overlay (i.e. the EROFS lower through
# FS-DAX), so both guests touch the same working set.
WORKLOAD = r"""
grep -E '^(Cached|MemTotal|MemFree):' /proc/meminfo
for f in /data/f1.bin /data/f2.bin /data/f3.bin /bin/busybox; do md5sum "$f"; done
echo "read_all_bytes=$(find / -xdev -type f -size +8k -exec cat {} + 2>/dev/null | wc -c)"
grep -E '^(Cached|MemTotal|MemFree):' /proc/meminfo
"""


def fincore_mib(path: Path) -> float:
    """Resident bytes of `path` in the host page cache, via fincore -n -b."""
    out = subprocess.run(
        ["fincore", "-n", "-b", str(path)],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    for line in out.splitlines():
        fields = line.split()
        if fields and fields[0].isdigit():
            return int(fields[0]) / 2**20
    return 0.0


def drop_cache(path: Path) -> None:
    """Evict `path` from the host page cache for a cold baseline."""
    fd = os.open(path, os.O_RDONLY)
    try:
        os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
    finally:
        os.close(fd)


def qemu_pids(image: Path) -> list[int]:
    """PIDs of QEMU processes that map `image` as their pmem backend."""
    pids = []
    needle = str(image).encode()
    qemu_name = arch().qemu
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            exe = os.readlink(entry / "exe")
            cmdline = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        if os.path.basename(exe).removesuffix(" (deleted)") == qemu_name and needle in cmdline:
            pids.append(int(entry.name))
    return sorted(pids)


def ram_backend(pid: int) -> tuple[str, dict[str, str]]:
    """Return QEMU's guest-RAM backend path and memory-backend options."""
    cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
    for argument in cmdline.split(b"\0"):
        if not argument.startswith(b"memory-backend-file,"):
            continue
        options = {}
        for item in os.fsdecode(argument).split(",")[1:]:
            if "=" in item:
                key, value = item.split("=", 1)
                options[key] = value
        if options.get("id") == "mem":
            return options["mem-path"], options
    raise AssertionError(f"QEMU {pid} has no guest-RAM backend")


def pmem_pfns(pid: int, image: Path) -> Counter:
    """Physical pages one QEMU maps of `image`, keyed by PFN.

    Reads the pmem backend VMA out of /proc/<pid>/maps and resolves each
    page through /proc/<pid>/pagemap.  Needs root.
    """
    ranges = []
    with open(f"/proc/{pid}/maps") as maps:
        for line in maps:
            fields = line.split()
            if len(fields) >= 6 and fields[-1] == str(image):
                start, end = (int(part, 16) for part in fields[0].split("-"))
                ranges.append((start, end))
    pfns: Counter = Counter()
    if not ranges:
        return pfns
    with open(f"/proc/{pid}/pagemap", "rb") as pagemap:
        for start, end in ranges:
            count = (end - start) // PAGE
            pagemap.seek(start // PAGE * 8)
            data = pagemap.read(count * 8)
            for index in range(count):
                entry = int.from_bytes(data[index * 8 : (index + 1) * 8], "little")
                if entry & (1 << 63):  # present
                    pfn = entry & ((1 << 55) - 1)
                    if pfn:
                        pfns[pfn] += 1
    return pfns


def workload(sandbox: Sandbox) -> str:
    result = sandbox.commands.run(WORKLOAD, user="root", timeout=300)
    assert result.exit_code == 0, f"workload failed: {result}"
    return result.stdout


def parse_meminfo(stdout: str) -> list[tuple[int, int]]:
    """The Cached/MemTotal/MemFree triples, before and after the reads."""
    cached = []
    for line in stdout.splitlines():
        if line.startswith("Cached:"):
            cached.append(int(line.split()[1]))
    assert len(cached) == 2, f"expected two Cached readings, got {stdout!r}"
    return cached


def md5s(stdout: str) -> dict[str, str]:
    return {
        fields[1]: fields[0]
        for fields in (line.split() for line in stdout.splitlines())
        if len(fields) == 2 and len(fields[0]) == 32
    }


def read_bytes(stdout: str) -> int:
    for line in stdout.splitlines():
        if line.startswith("read_all_bytes="):
            return int(line.split("=")[1])
    raise AssertionError(f"no read_all_bytes in {stdout!r}")


def main() -> None:
    template = sys.argv[1] if len(sys.argv) > 1 else "pmem-shared"
    image = ROOT / "build/state/templates" / template / "rootfs.erofs"
    assert image.is_file(), f"template image {image} not found"

    sandboxes = []
    try:
        drop_cache(image)
        before = fincore_mib(image)
        print(f"host page cache of {image.name} before: {before:.1f} MiB")

        guest_a = Sandbox.create(template=template, timeout=900, **OPTS)
        sandboxes.append(guest_a)
        out_a = workload(guest_a)
        after_a = fincore_mib(image)
        print(f"after guest A: resident {after_a:.1f} MiB")

        guest_b = Sandbox.create(template=template, timeout=900, **OPTS)
        sandboxes.append(guest_b)
        out_b = workload(guest_b)
        after_b = fincore_mib(image)
        print(f"after guest B: resident {after_b:.1f} MiB")

        pids = qemu_pids(image)
        print(f"qemu pids mapping the image: {pids}")
        assert len(pids) >= 2, f"expected two sandbox QEMUs, found {pids}"
        ram_backends = [ram_backend(pid) for pid in pids[:2]]
        ram_paths = {path for path, _ in ram_backends}
        private_ram = all(
            options.get("share") == "off" and options.get("readonly") == "on"
            for _, options in ram_backends
        )
        print(f"guest RAM backends: {ram_backends}")
        pfns_a = pmem_pfns(pids[0], image)
        pfns_b = pmem_pfns(pids[1], image)
        shared = sum((pfns_a & pfns_b).values())
        unique = len(pfns_a.keys() | pfns_b.keys())
        print(
            f"pmem backend pages: A {sum(pfns_a.values())} "
            f"({sum(pfns_a.values()) * PAGE / 2**20:.1f} MiB), "
            f"B {sum(pfns_b.values())}, shared {shared} "
            f"({shared * PAGE / 2**20:.1f} MiB), unique physical {unique}"
        )

        cache_a = parse_meminfo(out_a)
        cache_b = parse_meminfo(out_b)
        hashes_a, hashes_b = md5s(out_a), md5s(out_b)
        bytes_a, bytes_b = read_bytes(out_a), read_bytes(out_b)
        print(f"guest A read {bytes_a / 2**20:.1f} MiB, cached {cache_a[0]} -> {cache_a[1]} kB")
        print(f"guest B read {bytes_b / 2**20:.1f} MiB, cached {cache_b[0]} -> {cache_b[1]} kB")

        mib = 2**20
        checks = {
            "guest RAM maps one shared loop privately": len(ram_paths) == 1
            and next(iter(ram_paths)).startswith("/dev/ublkb")
            and private_ram,
            "guests read the same bytes": bytes_a == bytes_b and bytes_a > 16 * mib,
            "identical md5 across guests": hashes_a == hashes_b and len(hashes_a) >= 4,
            # A per-guest page-cache copy would move Cached by ~the read size;
            # FS-DAX must stay far below that (a few MiB of boot noise allowed).
            "guest page cache stays flat": max(
                abs(cache_a[1] - cache_a[0]), abs(cache_b[1] - cache_b[0])
            )
            < 4 * mib,
            "image cached once, not twice": after_b < after_a + 4
            and after_b >= bytes_a / mib - 4,
            "pages shared between both QEMUs": shared * PAGE >= bytes_a / 4,
            "unique physical copy matches resident bytes": unique * PAGE
            <= after_b * mib + 4 * mib,
        }
        for name, ok in checks.items():
            print(f"{'PASS' if ok else 'FAIL'}: {name}")
        assert all(checks.values()), "shared page cache verification failed"
        print(f"PASS pmem-shared: {template}")
    finally:
        for sandbox in reversed(sandboxes):
            try:
                sandbox.kill()
            except Exception as error:  # noqa: BLE001
                print(f"cleanup {sandbox.sandbox_id}: {error}")
        time.sleep(0.5)


if __name__ == "__main__":
    main()
