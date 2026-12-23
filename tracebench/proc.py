"""Host-side /proc memory and CPU sampling (never executes inside guests).

Uses a single persistent `sudo -n` helper process for batch reads when VMM
processes are root-owned or picobox HUGE_PAGES allocation counters are wanted.
"""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
import select
import statistics
import subprocess
import sys
import time

HUGE_PAGE_SIZE = 2 << 20
RAM_START = 1 << 30
KERNEL_SLOT_START = 0x10_0000

MEM_FIELDS = [
    "guest_ram_alloc_bytes",
    "guest_ram_free_bytes",
    "guest_ram_used_pct",
    "guest_ram_rss_bytes",
    "guest_ram_pss_bytes",
    "guest_ram_thp_bytes",
    "guest_kernel_rss_bytes",
    "guest_kernel_pss_bytes",
    "image_layers_rss_bytes",
    "image_layers_pss_bytes",
    "image_meta_rss_bytes",
    "image_meta_pss_bytes",
    "file_region_rss_bytes",
    "file_region_pss_bytes",
    "pmem_private_rss_bytes",
    "pmem_private_pss_bytes",
    "vmm_other_rss_bytes",
    "vmm_other_pss_bytes",
    "rss_total_bytes",
    "pss_total_bytes",
    "private_dirty_total_bytes",
    "swap_total_bytes",
]

SAMPLE_COLUMNS = [
    "t_mono_sec",
    "t_unix_sec",
    "backend",
    "step_index",
    "phase",
    "cpu_percent",
    "cpu_user_percent",
    "cpu_sys_percent",
    "cpu_total_sec",
    "cpu_user_sec",
    "cpu_sys_sec",
    "threads",
    "vmrss_bytes",
    "vm_hwm_bytes",
    "rss_check_diff_bytes",
    *MEM_FIELDS,
]


def parse_size(size: str) -> int:
    digits = 0
    while digits < len(size) and size[digits].isascii() and size[digits].isdigit():
        digits += 1
    unit = {"": 1, "b": 1, "k": 1 << 10, "m": 1 << 20, "g": 1 << 30, "t": 1 << 40}[size[digits:].lower()]
    return int(size[:digits]) * unit


def round_huge(n: int) -> int:
    return (n + HUGE_PAGE_SIZE - 1) // HUGE_PAGE_SIZE * HUGE_PAGE_SIZE


def percentile(values, q):
    if not values:
        return None
    s = sorted(values)
    pos = (len(s) - 1) * q
    lo, hi = math.floor(pos), math.ceil(pos)
    if lo == hi:
        return s[lo]
    return s[lo] + (s[hi] - s[lo]) * (pos - lo)


def stats_of(rows, key):
    vals = [r[key] for r in rows if r.get(key) is not None]
    if not vals:
        return {"mean": None, "max": None, "p95": None}
    return {
        "mean": round(statistics.fmean(vals), 4),
        "max": round(max(vals), 4),
        "p95": round(percentile(vals, 0.95), 4),
    }


def read_meminfo_bytes():
    out = {}
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                k, rest = line.split(":", 1)
                out[k] = int(rest.strip().split()[0]) * 1024
    except OSError:
        pass
    return {
        "host_mem_total_bytes": out.get("MemTotal"),
        "host_mem_available_bytes": out.get("MemAvailable"),
        "host_mem_used_bytes": (out["MemTotal"] - out["MemAvailable"])
        if out.get("MemTotal") is not None and out.get("MemAvailable") is not None else None,
    }


def read_cpu(pid: int, clk_tck: int):
    try:
        text = Path(f"/proc/{pid}/stat").read_text()
        after = text[text.rfind(")") + 2:].split()
        return int(after[11]) / clk_tck, int(after[12]) / clk_tck, int(after[17])
    except (FileNotFoundError, ProcessLookupError, PermissionError, IndexError, ValueError):
        return None


ROOT_HELPER_CODE = r"""
import json, os, struct, sys

fds = {}
clk = os.sysconf("SC_CLK_TCK")

def read_status(pid):
    out = {}
    with open(f"/proc/{pid}/status") as f:
        for line in f:
            if line.startswith("VmRSS:") or line.startswith("VmHWM:"):
                out[line.split(":")[0]] = int(line.split()[1]) * 1024
    return out

def read_stat(pid):
    text = open(f"/proc/{pid}/stat").read()
    after = text[text.rfind(")") + 2:].split()
    return [int(after[11]) / clk, int(after[12]) / clk, int(after[17])]

def read_smaps(pid):
    blocks = []
    cur = None
    for line in open(f"/proc/{pid}/smaps"):
        if not line:
            continue
        if line[0] in "0123456789abcdef" and "-" in line.split()[0]:
            if cur is not None:
                blocks.append(cur)
            p = line.rstrip().split(None, 5)
            a, b = (int(x, 16) for x in p[0].split("-"))
            path = p[5] if len(p) > 5 else ""
            cur = [a, b, int(p[2], 16), p[1], path, 0, 0, 0, 0, 0]
        elif cur is not None:
            key = line.partition(":")[0]
            idx = {"Rss": 5, "Pss": 6, "Private_Dirty": 7, "Swap": 8, "AnonHugePages": 9}.get(key)
            if idx is not None:
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    cur[idx] = int(parts[1]) * 1024
    if cur is not None:
        blocks.append(cur)
    return blocks

def read_alloc(pid, base, pages):
    fd = fds.get(pid)
    try:
        if fd is None:
            fd = os.open(f"/proc/{pid}/mem", os.O_RDONLY)
            fds[pid] = fd
        data = os.pread(fd, pages * 8, base + 0x200000)
        if len(data) != pages * 8:
            raise OSError("short pread")
        vals = struct.unpack("<%dH" % (pages * 4), data)
        return sum(vals[0::4]) * 4096
    except Exception:
        try:
            if fd is not None:
                os.close(fd)
        except OSError:
            pass
        fds.pop(pid, None)
        return None

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    try:
        req = json.loads(line)
    except Exception:
        continue
    data = {}
    for pid in req.get("pids", []):
        try:
            data[str(pid)] = {"stat": read_stat(pid), "status": read_status(pid), "smaps": read_smaps(pid)}
        except Exception:
            data[str(pid)] = None
    alloc = {}
    for pid, base, pages in req.get("alloc", []):
        alloc[str(pid)] = read_alloc(pid, base, pages)
    sys.stdout.write(json.dumps({"data": data, "alloc": alloc}) + "\n")
    sys.stdout.flush()
"""


class ProcBatchSampler:
    """Batch-reads stat/status/smaps (and optional picobox HUGE_PAGES) for many PIDs."""

    def __init__(self, prefer_root_helper: bool = True):
        self.clk_tck = os.sysconf("SC_CLK_TCK")
        self.proc = None
        self.err_file = None
        self.buf = b""
        self.use_helper = prefer_root_helper
        if prefer_root_helper:
            self._start_helper()

    def _start_helper(self):
        try:
            self.err_file = open(os.devnull, "wb")
            self.proc = subprocess.Popen(
                ["sudo", "-n", sys.executable, "-u", "-c", ROOT_HELPER_CODE],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.err_file, bufsize=0,
                start_new_session=True,
            )
        except Exception:
            self.proc = None
            self.use_helper = False

    def _helper_request(self, pids, alloc_specs):
        if self.proc is None or self.proc.poll() is not None:
            return None
        req = {"pids": list(pids), "alloc": alloc_specs or []}
        payload = (json.dumps(req) + "\n").encode()
        try:
            self.proc.stdin.write(payload)
            self.proc.stdin.flush()
            deadline = time.monotonic() + 5.0
            while b"\n" not in self.buf:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutError("proc helper timed out")
                ready, _, _ = select.select([self.proc.stdout], [], [], rem)
                if not ready:
                    raise TimeoutError("proc helper timed out")
                chunk = os.read(self.proc.stdout.fileno(), 1 << 20)
                if not chunk:
                    raise BrokenPipeError("proc helper exited")
                self.buf += chunk
            line, self.buf = self.buf.split(b"\n", 1)
            resp = json.loads(line.decode())
            return resp.get("data") or {}, resp.get("alloc") or {}
        except Exception:
            self._stop_helper_proc()
            return None

    def _stop_helper_proc(self):
        if self.proc is not None:
            try:
                self.proc.stdin.close()
            except Exception:
                pass
            try:
                self.proc.wait(timeout=2)
            except Exception:
                try:
                    self.proc.kill()
                    self.proc.wait(timeout=2)
                except Exception:
                    pass
            self.proc = None

    def sample(self, pids, alloc_specs=None):
        """Returns dict int pid -> {"cpu": (u,s,nt), "status": {...}, "blocks": [...], "alloc": int|None}."""
        pids = list(dict.fromkeys(int(p) for p in pids if p))
        alloc_specs = alloc_specs or []
        out = {}

        need_helper = bool(alloc_specs)
        if not need_helper:
            for pid in pids:
                try:
                    if os.stat(f"/proc/{pid}").st_uid != os.geteuid():
                        need_helper = True
                        break
                except OSError:
                    continue

        if need_helper and self.use_helper and self.proc is not None:
            got = self._helper_request(pids, alloc_specs)
            if got is not None:
                data_map, alloc_map = got
                for pid in pids:
                    d = data_map.get(str(pid))
                    if not d:
                        continue
                    blocks = [self._block_from_list(b) for b in d["smaps"]]
                    u, s, nt = d["stat"]
                    out[pid] = {
                        "cpu": (u, s, nt),
                        "status": {k: v for k, v in d["status"].items()},
                        "blocks": blocks,
                        "alloc": alloc_map.get(str(pid)),
                    }
                return out

        for pid in pids:
            c = read_cpu(pid, self.clk_tck)
            if c is None:
                continue
            try:
                blocks = read_smaps_local(pid)
                status = {}
                with open(f"/proc/{pid}/status") as f:
                    for line in f:
                        if line.startswith(("VmRSS:", "VmHWM:")):
                            status[line.split(":")[0]] = int(line.split()[1]) * 1024
            except OSError:
                continue
            out[pid] = {"cpu": c, "status": status, "blocks": blocks, "alloc": None}
        return out

    @staticmethod
    def _block_from_list(b):
        a, end, off, perms, path, rss, pss, pd, sw, thp = b
        return {
            "a": a, "b": end, "off": off, "perms": perms, "path": path,
            "Rss": rss, "Pss": pss, "Private_Dirty": pd, "Swap": sw, "AnonHugePages": thp,
        }

    def close(self):
        self._stop_helper_proc()
        if self.err_file is not None:
            try:
                self.err_file.close()
            except Exception:
                pass
            self.err_file = None


def read_smaps_local(pid: int):
    blocks = []
    cur = None
    with open(f"/proc/{pid}/smaps") as f:
        for line in f:
            if not line:
                continue
            if line[0] in "0123456789abcdef" and "-" in line.split()[0]:
                if cur is not None:
                    blocks.append(cur)
                p = line.rstrip().split(None, 5)
                a, b = (int(x, 16) for x in p[0].split("-"))
                path = p[5] if len(p) > 5 else ""
                cur = {
                    "a": a, "b": b, "perms": p[1], "off": int(p[2], 16), "path": path,
                    "Rss": 0, "Pss": 0, "AnonHugePages": 0, "Private_Dirty": 0, "Swap": 0,
                }
            elif cur is not None:
                key = line.partition(":")[0]
                if key in ("Rss", "Pss", "Private_Dirty", "Swap", "AnonHugePages"):
                    parts = line.split()
                    if len(parts) >= 2 and parts[1].isdigit():
                        cur[key] = int(parts[1]) * 1024
    if cur is not None:
        blocks.append(cur)
    return blocks


def norm_path(path: str) -> str:
    return path[:-10] if path.endswith(" (deleted)") else path


def find_picobox_layout_from_blocks(blocks, ram_bytes: int):
    kernel_vmas = [
        b for b in blocks
        if b["off"] == 0 and Path(b["path"]).parent.name == "kernel" and b["perms"].startswith("rw")
    ]
    for kv in kernel_vmas:
        map_base = kv["a"] - KERNEL_SLOT_START
        k_hi = map_base + RAM_START
        r_hi = k_hi + ram_bytes
        low_ok = any(
            b["a"] == map_base and b["b"] == map_base + KERNEL_SLOT_START
            and not b["path"] and b["perms"].startswith("rw")
            for b in blocks
        )
        end_ok = any(
            b["b"] == r_hi and not b["path"] and b["perms"].startswith("rw")
            for b in blocks
        )
        if low_ok and end_ok:
            return map_base, k_hi, r_hi
    raise RuntimeError("cannot identify picobox memory map layout")


def find_fc_ram_range_from_blocks(blocks, ram_bytes: int):
    for b in blocks:
        if not b["path"] and b["perms"].startswith("rw") and b["b"] - b["a"] == ram_bytes:
            return b["a"], b["b"]
    raise RuntimeError(f"cannot find guest RAM VMA of {ram_bytes} bytes")


class Monitor:
    """Single-VMM sampler state. sample(sampled_dict) builds one time-series row."""

    def __init__(self, kind: str, label: str, pid: int, ram_bytes: int, init_blocks,
                 role_rules: dict | None = None, want_alloc: bool = False):
        self.kind = kind
        self.label = label
        self.pid = pid
        self.ram_bytes = ram_bytes
        self.want_alloc = want_alloc
        self.role_rules = role_rules or {}
        self.samples = []
        self.step_index = -1
        self.phase = "starting"
        self.last_tick = None

        store_home = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local/share")) / "picobox"
        self.store_layers = str(store_home / "layers") + "/"
        self.store_meta = str(store_home / "meta") + "/"
        self.store_kernel = str(store_home / "kernel") + "/"

        self.map_base = self.k_hi = self.r_hi = None
        self.ram_lo = self.ram_hi = None
        if kind == "picobox":
            self.map_base, self.k_hi, self.r_hi = find_picobox_layout_from_blocks(init_blocks, ram_bytes)
        elif kind == "agentenv":
            self.ram_lo, self.ram_hi = find_fc_ram_range_from_blocks(init_blocks, ram_bytes)

    def set_state(self, step_index: int, phase: str):
        self.step_index = step_index
        self.phase = phase

    def alloc_spec(self):
        if self.kind == "picobox" and self.want_alloc and self.map_base is not None:
            return [self.pid, self.map_base, self.ram_bytes // HUGE_PAGE_SIZE]
        return None

    def build_row(self, entry):
        if entry is None:
            return None
        blocks = entry["blocks"]
        u, s, nt = entry["cpu"]
        status = entry["status"]

        cat = {k: 0 for k in (
            "guest_ram_rss_bytes", "guest_ram_pss_bytes", "guest_ram_thp_bytes",
            "guest_kernel_rss_bytes", "guest_kernel_pss_bytes",
            "image_layers_rss_bytes", "image_layers_pss_bytes",
            "image_meta_rss_bytes", "image_meta_pss_bytes",
            "file_region_rss_bytes", "file_region_pss_bytes",
            "pmem_private_rss_bytes", "pmem_private_pss_bytes",
            "vmm_other_rss_bytes", "vmm_other_pss_bytes",
        )}
        rss_total = pss_total = private_dirty = swap = 0

        for b in blocks:
            rss, pss = b["Rss"], b["Pss"]
            rss_total += rss
            pss_total += pss
            private_dirty += b["Private_Dirty"]
            swap += b["Swap"]
            a, end, path = b["a"], b["b"], b["path"]
            span = end - a

            if self.kind == "picobox":
                if path.startswith(self.store_layers):
                    cat["image_layers_rss_bytes"] += rss
                    cat["image_layers_pss_bytes"] += pss
                    continue
                if path.startswith(self.store_meta):
                    cat["image_meta_rss_bytes"] += rss
                    cat["image_meta_pss_bytes"] += pss
                    continue
                ks = max(0, min(end, self.k_hi) - max(a, self.map_base))
                rs = max(0, min(end, self.r_hi) - max(a, self.k_hi))
                if ks == span:
                    cat["guest_kernel_rss_bytes"] += rss
                    cat["guest_kernel_pss_bytes"] += pss
                elif rs == span:
                    cat["guest_ram_rss_bytes"] += rss
                    cat["guest_ram_pss_bytes"] += pss
                    cat["guest_ram_thp_bytes"] += b["AnonHugePages"]
                elif ks + rs == span:
                    r_rss = rss * rs // span
                    r_pss = pss * rs // span
                    cat["guest_ram_rss_bytes"] += r_rss
                    cat["guest_ram_pss_bytes"] += r_pss
                    cat["guest_ram_thp_bytes"] += b["AnonHugePages"] * rs // span
                    cat["guest_kernel_rss_bytes"] += rss - r_rss
                    cat["guest_kernel_pss_bytes"] += pss - r_pss
                else:
                    cat["vmm_other_rss_bytes"] += rss
                    cat["vmm_other_pss_bytes"] += pss
            elif self.kind == "agentenv":
                rs = max(0, min(end, self.ram_hi) - max(a, self.ram_lo))
                if rs == span:
                    cat["guest_ram_rss_bytes"] += rss
                    cat["guest_ram_pss_bytes"] += pss
                elif rs > 0:
                    r_rss = rss * rs // span
                    r_pss = pss * rs // span
                    cat["guest_ram_rss_bytes"] += r_rss
                    cat["guest_ram_pss_bytes"] += r_pss
                    cat["vmm_other_rss_bytes"] += rss - r_rss
                    cat["vmm_other_pss_bytes"] += pss - r_pss
                else:
                    cat["vmm_other_rss_bytes"] += rss
                    cat["vmm_other_pss_bytes"] += pss
            else:
                np = norm_path(path)
                rr = self.role_rules
                if np in rr.get("ram", ()):
                    cat["guest_ram_rss_bytes"] += rss
                    cat["guest_ram_pss_bytes"] += pss
                    cat["guest_ram_thp_bytes"] += b["AnonHugePages"]
                elif np in rr.get("shared_file", ()):
                    cat["file_region_rss_bytes"] += rss
                    cat["file_region_pss_bytes"] += pss
                elif np in rr.get("priv_pmem", ()):
                    cat["pmem_private_rss_bytes"] += rss
                    cat["pmem_private_pss_bytes"] += pss
                else:
                    cat["vmm_other_rss_bytes"] += rss
                    cat["vmm_other_pss_bytes"] += pss

        row = {k: None for k in MEM_FIELDS}
        row.update(cat)
        if self.kind == "picobox":
            row["file_region_rss_bytes"] = cat["image_layers_rss_bytes"] + cat["image_meta_rss_bytes"]
            row["file_region_pss_bytes"] = cat["image_layers_pss_bytes"] + cat["image_meta_pss_bytes"]
        elif self.kind != "asdax":
            row["file_region_rss_bytes"] = 0
            row["file_region_pss_bytes"] = 0

        alloc = entry.get("alloc") if self.kind == "picobox" else None
        row["guest_ram_alloc_bytes"] = alloc
        if alloc is not None:
            row["guest_ram_free_bytes"] = max(0, self.ram_bytes - alloc)
            row["guest_ram_used_pct"] = round(alloc * 100.0 / self.ram_bytes, 4)

        now = time.monotonic()
        row.update({
            "t_mono_sec": round(now, 6),
            "t_unix_sec": round(time.time(), 6),
            "backend": self.label,
            "step_index": self.step_index,
            "phase": self.phase,
            "cpu_total_sec": round(u + s, 4),
            "cpu_user_sec": round(u, 4),
            "cpu_sys_sec": round(s, 4),
            "threads": nt,
            "vmrss_bytes": status.get("VmRSS"),
            "vm_hwm_bytes": status.get("VmHWM"),
            "rss_check_diff_bytes": rss_total - status.get("VmRSS", rss_total),
            "rss_total_bytes": rss_total,
            "pss_total_bytes": pss_total,
            "private_dirty_total_bytes": private_dirty,
            "swap_total_bytes": swap,
        })
        if self.last_tick is not None:
            prev_t, prev_c, prev_u, prev_s = self.last_tick
            dt = row["t_mono_sec"] - prev_t
            if dt > 0:
                row["cpu_percent"] = round(max(0.0, (row["cpu_total_sec"] - prev_c) / dt * 100.0), 2)
                row["cpu_user_percent"] = round(max(0.0, (row["cpu_user_sec"] - prev_u) / dt * 100.0), 2)
                row["cpu_sys_percent"] = round(max(0.0, (row["cpu_sys_sec"] - prev_s) / dt * 100.0), 2)
        self.last_tick = (row["t_mono_sec"], row["cpu_total_sec"], row["cpu_user_sec"], row["cpu_sys_sec"])
        self.samples.append(row)
        return row
