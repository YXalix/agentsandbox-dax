"""Guest-side sampling through the agent relay (the lab/agent channel).

While the runner samples envd ``GET /metrics`` through the HTTP proxy, this
thread speaks to each sandbox's in-guest agent: it POSTs the EXEC wire format
(``EXEC <root_len> <cwd_len> <cmd_len> <stdin_len> <limit_ms>\\n`` + the raw
fields, exactly what ``crates/asdax/src/agent.rs`` ``exec_request`` builds)
to ``POST /sandboxes/{id}/agent`` and asks for ``cat /proc/meminfo
/proc/vmstat``.  The stage-2 leftover, additively: envd stays the primary
channel and this one never fails a stage — it adds the raw guest counters
envd does not expose (meminfo fields, vmstat paging counters) and exercises
the vsock agent path end to end.

Sandboxes and their vsock cids are discovered from the service's QEMU
cmdlines (``guest-cid=`` and the ``build/state/sandboxes/<id>/`` mem-path),
the same scan the HostSampler does; the cid equals the envd port.
"""
import csv
import os
import re
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from .common import now_iso
from .sampler import qemu_processes
from lab.arch import arch as guest_arch

REQUEST_TIMEOUT_SEC = 5.0
EXEC_LIMIT_MS = 5000
COMMAND = "cat /proc/meminfo /proc/vmstat /proc/stat"

# meminfo fields kept as columns (KiB) and vmstat counters kept raw.  A field
# the guest kernel does not have is written empty rather than failing.
MEMINFO_FIELDS = (
    "MemTotal",
    "MemFree",
    "MemAvailable",
    "Buffers",
    "Cached",
    "SwapCached",
    "Shmem",
    "Slab",
    "SReclaimable",
    "SUnreclaim",
    "KernelStack",
    "PageTables",
    "AnonPages",
    "Mapped",
)
VMSTAT_FIELDS = (
    "nr_file_pages",
    "nr_anon_pages",
    "nr_shmem",
    "nr_slab_reclaimable",
    "nr_slab_unreclaimable",
    "pgfault",
    "pgmajfault",
    "pswpin",
    "pswpout",
)
CPU_FIELDS = (
    "user",
    "nice",
    "system",
    "idle",
    "iowait",
    "irq",
    "softirq",
    "steal",
)
STAT_FIELDS = ("procs_running", "procs_blocked", "ctxt")
COLUMN_NAMES = (
    "timestamp",
    "wall_ts",
    "sandbox_id",
    "cid",
    *(f"guest_{name.lower()}_kib" for name in MEMINFO_FIELDS),
    *(f"guest_vmstat_{name}" for name in VMSTAT_FIELDS),
    *(f"guest_cpu_{name}_jiffies" for name in CPU_FIELDS),
    *(f"guest_{name}" for name in STAT_FIELDS),
)


def sandbox_targets(processes: list[tuple[int, bytes]]) -> dict[str, int]:
    """sandbox_id -> vsock cid for each of the service's QEMU cmdlines."""
    targets: dict[str, int] = {}
    for _, cmdline in processes:
        text = os.fsdecode(cmdline).replace("\0", " ")
        cid = re.search(r"guest-cid=(\d+)", text)
        sandbox = re.search(r"sandboxes/([^/\s\\]+)/", text)
        if cid and sandbox:
            targets[sandbox.group(1)] = int(cid.group(1))
    return targets


def exec_request(command: str, limit_ms: int) -> bytes:
    """The agent EXEC wire format (agent.rs `exec_request`)."""
    root, cwd, stdin = "", "", b""
    head = f"EXEC {len(root)} {len(cwd)} {len(command)} {len(stdin)} {limit_ms}\n"
    return head.encode() + root.encode() + cwd.encode() + command.encode() + stdin


def _read_line(stream) -> str | None:
    line = bytearray()
    while True:
        byte = stream.read(1)
        if not byte:
            return None if not line else line.decode(errors="replace")
        line += byte
        if byte == b"\n":
            return line.decode(errors="replace")


def _read_exact(stream, amount: int) -> bytes:
    data = bytearray()
    while len(data) < amount:
        chunk = stream.read(amount - len(data))
        if not chunk:
            raise ValueError("agent answer truncated")
        data += chunk
    return bytes(data)


def parse_agent_answer(stream) -> tuple[int, bytes]:
    """Consume O/E frames until RC; return (exit code, stdout bytes)."""
    stdout = bytearray()
    while True:
        line = _read_line(stream)
        if line is None:
            raise ValueError("agent answer ended without RC")
        fields = line.split()
        if len(fields) != 2:
            continue
        kind, value = fields[0], int(fields[1])
        if kind == "O":
            stdout += _read_exact(stream, value)
        elif kind == "E":
            _read_exact(stream, value)
        elif kind == "RC":
            return value, bytes(stdout)


def parse_proc_tables(text: str) -> dict[str, int]:
    """`Key value` lines of /proc/meminfo, /proc/vmstat and /proc/stat."""
    values: dict[str, int] = {}
    for line in text.splitlines():
        fields = line.split()
        if len(fields) >= 2 and fields[1].isdigit():
            values[fields[0].rstrip(":")] = int(fields[1])
        if fields and fields[0] == "cpu" and len(fields) >= 9:
            for name, raw in zip(CPU_FIELDS, fields[1:9]):
                if raw.isdigit():
                    values[f"cpu_{name}"] = int(raw)
    return values


class AgentSampler:
    """Periodically pulls guest /proc tables through the agent relay."""

    def __init__(
        self,
        api_url: str,
        output: Path,
        service_pid: int,
        interval_sec: float,
    ):
        self.api_url = api_url.rstrip("/")
        self.output = output
        self.service_pid = service_pid
        self.interval_sec = interval_sec
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({})
        )
        self.ok = 0
        self.failed = 0
        self.first_error: str | None = None
        self.sandbox_ids: set[str] = set()

    def start(self) -> None:
        self.output.parent.mkdir(parents=True, exist_ok=True)
        self.output.write_text(",".join(COLUMN_NAMES) + "\n", encoding="utf-8")
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        if self.thread.is_alive():
            self.thread.join(timeout=10)

    def _fetch(self, sandbox_id: str) -> dict[str, int]:
        request = urllib.request.Request(
            f"{self.api_url}/sandboxes/{sandbox_id}/agent",
            data=exec_request(COMMAND, EXEC_LIMIT_MS),
            method="POST",
        )
        with self.opener.open(request, timeout=REQUEST_TIMEOUT_SEC) as response:
            if response.status != 200:
                raise ValueError(f"relay answered {response.status}")
            code, stdout = parse_agent_answer(response)
            if code != 0:
                raise ValueError(f"agent command exited {code}")
            return parse_proc_tables(stdout.decode(errors="replace"))

    def _fetch_safe(self, sandbox_id: str) -> dict[str, int] | Exception:
        try:
            return self._fetch(sandbox_id)
        except Exception as exc:  # never fatal for a stage
            return exc

    def _run(self) -> None:
        with (
            self.output.open("a", encoding="utf-8", newline="") as stream,
            ThreadPoolExecutor(max_workers=8) as pool,
        ):
            writer = csv.writer(stream)
            while not self.stop_event.is_set():
                started = time.time()
                processes = qemu_processes(self.service_pid, guest_arch().qemu)
                targets = sandbox_targets(processes)
                self.sandbox_ids.update(targets)
                sandbox_ids = sorted(targets)
                fetched = pool.map(self._fetch_safe, sandbox_ids) if sandbox_ids else ()
                for sandbox_id, result in zip(sandbox_ids, fetched):
                    if isinstance(result, Exception):
                        self.failed += 1
                        if self.first_error is None:
                            self.first_error = f"{type(result).__name__}: {result}"
                        continue
                    self.ok += 1
                    writer.writerow(
                        [
                            started,
                            now_iso(),
                            sandbox_id,
                            targets[sandbox_id],
                            *(result.get(name) for name in MEMINFO_FIELDS),
                            *(result.get(name) for name in VMSTAT_FIELDS),
                            *(result.get(f"cpu_{name}") for name in CPU_FIELDS),
                            *(result.get(name) for name in STAT_FIELDS),
                        ]
                    )
                stream.flush()
                delay = self.interval_sec - (time.time() - started)
                if delay > 0:
                    self.stop_event.wait(delay)

    def summary(self) -> dict:
        return {
            "samples": self.ok,
            "failed": self.failed,
            "first_error": self.first_error,
            "sandbox_ids": sorted(self.sandbox_ids),
        }


def parse_wall_ts(value: str) -> datetime | None:
    text = value.strip().replace("Z", "+00:00")
    try:
        stamp = datetime.fromisoformat(text)
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.astimezone()
    return stamp


def read_agent_rows(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    with path.open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


def guest_used_cache_bytes(row: dict) -> tuple[int | None, int | None]:
    """(mem_used, mem_cache) in bytes, matching envd's definitions."""
    try:
        total = int(row.get("guest_memtotal_kib") or 0)
        available = int(row.get("guest_memavailable_kib") or 0)
        used = max(0, total - available) << 10
    except ValueError:
        return None, None
    try:
        cache = (
            int(row.get("guest_cached_kib") or 0)
            + int(row.get("guest_sreclaimable_kib") or 0)
        ) << 10
    except ValueError:
        return used, None
    return used, cache
