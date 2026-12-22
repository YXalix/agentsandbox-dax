"""Host-side sampling for a replay/bench run: one CSV row per interval.

A background thread reads /proc/meminfo and /proc/stat, every QEMU of this
service (descendants of the serve pid) and their smaps, classifying each VMA
by its memory-backend-file id (mem/pmem/upmem/daxdata), the asdax-ublk-daemon
CPU, and runs fincore over the template images and the live sandboxes' COW
files.  RSS double-counts shared pages, PSS apportions them — cross-mode
totals are judged on QEMU PSS.
"""
import csv
import os
import subprocess
import threading
import time
from pathlib import Path

from .common import QEMU_MEMORY_FIELDS, now_iso
from lab.arch import arch as guest_arch

HOST_CPU_FIELDS = (
    "host_cpu_count",
    "host_cpu_total_delta",
    "host_cpu_busy_delta",
    "host_cpu_user_delta",
    "host_cpu_system_delta",
    "host_cpu_iowait_delta",
    "host_cpu_steal_delta",
    "host_cpu_busy_pct",
    "host_cpu_user_pct",
    "host_cpu_system_pct",
    "host_cpu_iowait_pct",
    "qemu_cpu_jiffies_delta",
    "qemu_cpu_pct",
    "ublk_cpu_jiffies_delta",
    "ublk_cpu_pct",
)

CPU_JIFFIES_INDEX = {
    "user": 0,
    "nice": 1,
    "system": 2,
    "idle": 3,
    "iowait": 4,
    "irq": 5,
    "softirq": 6,
    "steal": 7,
}


def parent_pid(pid: int) -> int | None:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        fields = stat[stat.rfind(") ") + 2 :].split()
        return int(fields[1])
    except (OSError, ValueError, IndexError):
        return None


def belongs_to_service(pid: int, service_pid: int) -> bool:
    seen = set()
    while pid > 1 and pid not in seen:
        if pid == service_pid:
            return True
        seen.add(pid)
        parent = parent_pid(pid)
        if parent is None:
            return False
        pid = parent
    return False


def qemu_processes(service_pid: int, executable: str) -> list[tuple[int, bytes]]:
    """(pid, cmdline) of this service's QEMU processes, by /proc/<pid>/exe."""
    processes = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        try:
            cmdline = (entry / "cmdline").read_bytes()
            exe = os.path.basename(os.readlink(entry / "exe"))
        except OSError:
            continue
        if exe == executable and belongs_to_service(pid, service_pid):
            processes.append((pid, cmdline))
    return processes


class HostSampler:
    def __init__(
        self,
        image: Path,
        output: Path,
        pagecache_output: Path,
        sandboxes_dir: Path,
        interval_sec: float,
        mode: str,
        service_pid: int,
        extra_images: list[Path] | None = None,
    ):
        self.image = image
        self.images = [image, *(extra_images or [])]
        self.output = output
        self.pagecache_output = pagecache_output
        self.sandboxes_dir = sandboxes_dir
        self.interval_sec = interval_sec
        self.mode = mode
        self.service_pid = service_pid
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.cpu_count = os.cpu_count() or 1
        self._prev_cpu: tuple[list[int], int, int] | None = None

    def start(self) -> None:
        self.output.write_text(
            "timestamp,wall_ts,host_mem_total_kib,host_mem_free_kib,"
            "host_mem_available_kib,host_cached_kib,host_buffers_kib,"
            "host_sreclaimable_kib,host_shmem_kib,qemu_rss_kib,qemu_pss_kib,"
            "qemu_ram_rss_kib,qemu_ram_pss_kib,qemu_ram_private_kib,"
            "qemu_ram_shared_kib,qemu_pmem_lower_rss_kib,qemu_pmem_lower_pss_kib,"
            "qemu_pmem_upper_rss_kib,qemu_pmem_upper_pss_kib,"
            "qemu_pmem_backing_rss_kib,qemu_pmem_backing_pss_kib,qemu_pmem_pss_kib,"
            "qemu_other_pss_kib,qemu_count,pmem_lower_fincore_bytes,pmem_upper_fincore_bytes,"
            "ublk_rootfs_fincore_bytes,ublk_rootfs_cow_fincore_bytes,"
            "ublk_memory_base_fincore_bytes,ublk_memory_cow_fincore_bytes,"
            "daxfs_backing_fincore_bytes,daxfs_region_cow_fincore_bytes,"
            "daxfs_region_base_fincore_bytes,"
            + ",".join(HOST_CPU_FIELDS)
            + "\n",
            encoding="utf-8",
        )
        self.pagecache_output.write_text(
            "timestamp,wall_ts,kind,sandbox_id,path,fincore_bytes\n",
            encoding="utf-8",
        )
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        if self.thread.is_alive():
            self.thread.join(timeout=10)

    def _run(self) -> None:
        with (
            self.output.open("a", encoding="utf-8", newline="") as host_stream,
            self.pagecache_output.open(
                "a", encoding="utf-8", newline=""
            ) as pagecache_stream,
        ):
            host_writer = csv.writer(host_stream)
            pagecache_writer = csv.writer(pagecache_stream)
            while not self.stop_event.is_set():
                timestamp = time.time()
                wall_ts = now_iso()
                processes = qemu_processes(self.service_pid, guest_arch().qemu)
                pagecache_rows = self._pagecache_rows(processes)
                totals = {
                    kind: sum(row[3] for row in pagecache_rows if row[0] == kind)
                    for kind in (
                        "pmem_lower",
                        "pmem_upper",
                        "ublk_rootfs",
                        "ublk_rootfs_cow",
                        "ublk_memory_base",
                        "ublk_memory_cow",
                        "daxfs_backing",
                        "daxfs_region_cow",
                        "daxfs_region_base",
                    )
                }
                meminfo = self._meminfo()
                qemu_memory = self._qemu_memory(processes)
                cpu = self._cpu_sample(processes)
                host_writer.writerow(
                    [
                        timestamp,
                        wall_ts,
                        meminfo.get("MemTotal", 0),
                        meminfo.get("MemFree", 0),
                        meminfo.get("MemAvailable", 0),
                        meminfo.get("Cached", 0),
                        meminfo.get("Buffers", 0),
                        meminfo.get("SReclaimable", 0),
                        meminfo.get("Shmem", 0),
                        *(qemu_memory[name] for name in QEMU_MEMORY_FIELDS),
                        len(processes),
                        totals["pmem_lower"],
                        totals["pmem_upper"],
                        totals["ublk_rootfs"],
                        totals["ublk_rootfs_cow"],
                        totals["ublk_memory_base"],
                        totals["ublk_memory_cow"],
                        totals["daxfs_backing"],
                        totals["daxfs_region_cow"],
                        totals["daxfs_region_base"],
                        *(cpu[name] for name in HOST_CPU_FIELDS),
                    ]
                )
                for kind, sandbox_id, path, fincore_bytes in pagecache_rows:
                    pagecache_writer.writerow(
                        [timestamp, wall_ts, kind, sandbox_id, path, fincore_bytes]
                    )
                host_stream.flush()
                pagecache_stream.flush()
                elapsed = time.time() - timestamp
                self.stop_event.wait(max(0.05, self.interval_sec - elapsed))

    @staticmethod
    def _meminfo() -> dict[str, int]:
        values = {}
        for line in Path("/proc/meminfo").read_text().splitlines():
            fields = line.split()
            if len(fields) >= 2 and fields[1].isdigit():
                values[fields[0].rstrip(":")] = int(fields[1])
        return values

    @staticmethod
    def _host_cpu_jiffies() -> list[int]:
        for line in Path("/proc/stat").read_text().splitlines():
            if line.startswith("cpu "):
                # guest/guest_nice are already included in user/nice.
                return [int(value) for value in line.split()[1:9]]
        return [0] * 8

    @staticmethod
    def _proc_cpu_jiffies(pid: int) -> int:
        try:
            stat = Path(f"/proc/{pid}/stat").read_text()
            fields = stat[stat.rfind(") ") + 2 :].split()
            return int(fields[11]) + int(fields[12])
        except (OSError, ValueError, IndexError):
            return 0

    def _ublk_daemon_pid(self) -> int | None:
        pid_file = self.sandboxes_dir.parent / "ublk-daemon.pid"
        candidates = []
        try:
            candidates.append(int(pid_file.read_text().strip()))
        except (OSError, ValueError):
            pass
        for entry in Path("/proc").iterdir():
            if entry.name.isdigit():
                candidates.append(int(entry.name))
        seen = set()
        for pid in candidates:
            if pid in seen or pid == os.getpid():
                continue
            seen.add(pid)
            try:
                if os.path.basename(os.readlink(f"/proc/{pid}/exe")) == "asdax-ublk-daemon":
                    return pid
            except OSError:
                continue
        return None

    def _cpu_sample(self, processes: list[tuple[int, bytes]]) -> dict[str, int | float | None]:
        host = self._host_cpu_jiffies()
        qemu = sum(self._proc_cpu_jiffies(pid) for pid, _ in processes)
        ublk_pid = self._ublk_daemon_pid()
        ublk = self._proc_cpu_jiffies(ublk_pid) if ublk_pid else 0
        previous, self._prev_cpu = self._prev_cpu, (host, qemu, ublk)
        empty: dict[str, int | float | None] = dict.fromkeys(HOST_CPU_FIELDS)
        empty["host_cpu_count"] = self.cpu_count
        if previous is None:
            return empty
        prev_host, prev_qemu, prev_ublk = previous
        deltas = [max(0, cur - prev) for cur, prev in zip(host, prev_host)]
        total = sum(deltas)
        idle = deltas[CPU_JIFFIES_INDEX["idle"]]
        busy = max(0, total - idle)
        qemu_delta = max(0, qemu - prev_qemu)
        ublk_delta = max(0, ublk - prev_ublk) if ublk_pid and prev_ublk else 0

        def pct(part: int) -> float | None:
            return round(100.0 * part / total, 3) if total > 0 else None

        return {
            "host_cpu_count": self.cpu_count,
            "host_cpu_total_delta": total,
            "host_cpu_busy_delta": busy,
            "host_cpu_user_delta": deltas[CPU_JIFFIES_INDEX["user"]]
            + deltas[CPU_JIFFIES_INDEX["nice"]],
            "host_cpu_system_delta": deltas[CPU_JIFFIES_INDEX["system"]]
            + deltas[CPU_JIFFIES_INDEX["irq"]]
            + deltas[CPU_JIFFIES_INDEX["softirq"]],
            "host_cpu_iowait_delta": deltas[CPU_JIFFIES_INDEX["iowait"]],
            "host_cpu_steal_delta": deltas[CPU_JIFFIES_INDEX["steal"]],
            "host_cpu_busy_pct": pct(busy),
            "host_cpu_user_pct": pct(deltas[0] + deltas[1]),
            "host_cpu_system_pct": pct(deltas[2] + deltas[5] + deltas[6]),
            "host_cpu_iowait_pct": pct(deltas[4]),
            "qemu_cpu_jiffies_delta": qemu_delta,
            "qemu_cpu_pct": pct(qemu_delta),
            "ublk_cpu_jiffies_delta": ublk_delta,
            "ublk_cpu_pct": pct(ublk_delta),
        }

    @staticmethod
    def _fincore_bytes(path: Path) -> int:
        result = subprocess.run(
            ["fincore", "-n", "-b", str(path)],
            capture_output=True,
            text=True,
            check=False,
        )
        for line in result.stdout.splitlines():
            fields = line.split()
            if fields and fields[0].isdigit():
                return int(fields[0])
        return 0

    @staticmethod
    def _backend_paths(cmdline: bytes) -> dict[str, str]:
        backends = {}
        names = {
            "mem": "ram",
            "pmem": "pmem_lower",
            "upmem": "pmem_upper",
            "daxdata": "pmem_backing",
        }
        for argument in cmdline.split(b"\0"):
            if not argument.startswith(b"memory-backend-file,"):
                continue
            options = {}
            for item in os.fsdecode(argument).split(",")[1:]:
                if "=" in item:
                    key, value = item.split("=", 1)
                    options[key] = value
            kind = names.get(options.get("id", ""))
            if kind and options.get("mem-path"):
                backends[options["mem-path"]] = kind
        return backends

    @staticmethod
    def _parse_smaps(lines: list[str], backends: dict[str, str]) -> dict[str, int]:
        memory = dict.fromkeys(QEMU_MEMORY_FIELDS, 0)
        kind = "other"
        for line in lines:
            fields = line.split(maxsplit=5)
            if len(fields) >= 5 and fields[4].isdigit() and "-" in fields[0]:
                path = fields[5] if len(fields) == 6 else ""
                path = path.removesuffix(" (deleted)")
                kind = backends.get(path, "other")
                continue
            if len(fields) < 2 or not fields[1].isdigit():
                continue
            value = int(fields[1])
            if fields[0] == "Rss:":
                memory["qemu_rss_kib"] += value
                if kind != "other":
                    memory[f"qemu_{kind}_rss_kib"] += value
            elif fields[0] == "Pss:":
                memory["qemu_pss_kib"] += value
                memory[f"qemu_{kind}_pss_kib"] += value
            elif kind == "ram" and fields[0] in ("Private_Clean:", "Private_Dirty:"):
                memory["qemu_ram_private_kib"] += value
            elif kind == "ram" and fields[0] in ("Shared_Clean:", "Shared_Dirty:"):
                memory["qemu_ram_shared_kib"] += value
        memory["qemu_pmem_pss_kib"] = (
            memory["qemu_pmem_lower_pss_kib"]
            + memory["qemu_pmem_upper_pss_kib"]
            + memory["qemu_pmem_backing_pss_kib"]
        )
        return memory

    @staticmethod
    def _qemu_memory(processes: list[tuple[int, bytes]]) -> dict[str, int]:
        totals = dict.fromkeys(QEMU_MEMORY_FIELDS, 0)
        for pid, cmdline in processes:
            try:
                lines = Path(f"/proc/{pid}/smaps").read_text().splitlines()
            except OSError:
                continue
            memory = HostSampler._parse_smaps(
                lines, HostSampler._backend_paths(cmdline)
            )
            for name in QEMU_MEMORY_FIELDS:
                totals[name] += memory[name]
        return totals

    def _pagecache_rows(
        self, processes: list[tuple[int, bytes]]
    ) -> list[tuple[str, str, str, int]]:
        lower_kind = {
            "pmem": "pmem_lower",
            "ublk": "ublk_rootfs",
            "daxfs": "daxfs_backing",
        }[self.mode]
        rows = []
        seen = set()
        for image in self.images:
            image = Path(image)
            if image not in seen:
                seen.add(image)
                rows.append((lower_kind, "", str(image), self._fincore_bytes(image)))
            if self.mode == "daxfs":
                region_base = image.parent / "region.raw"
                if region_base.is_file() and region_base not in seen:
                    seen.add(region_base)
                    rows.append(
                        (
                            "daxfs_region_base",
                            "",
                            str(region_base),
                            self._fincore_bytes(region_base),
                        )
                    )
            memory_base = image.parent / "memory.raw"
            if memory_base.is_file() and memory_base not in seen:
                seen.add(memory_base)
                rows.append(
                    (
                        "ublk_memory_base",
                        "",
                        str(memory_base),
                        self._fincore_bytes(memory_base),
                    )
                )
        if not self.sandboxes_dir.is_dir():
            return rows
        for sandbox in self.sandboxes_dir.iterdir():
            if not sandbox.is_dir() or not any(
                str(sandbox).encode() in cmdline for _, cmdline in processes
            ):
                continue
            for kind, name in (
                ("pmem_upper", "upper-pmem.ext4"),
                ("ublk_rootfs_cow", "rootfs-cow.raw"),
                ("daxfs_region_cow", "region-cow.raw"),
                ("ublk_memory_cow", "memory-cow.raw"),
            ):
                path = sandbox / name
                if path.is_file():
                    rows.append(
                        (kind, sandbox.name, str(path), self._fincore_bytes(path))
                    )
        return rows

