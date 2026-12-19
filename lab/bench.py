"""The daxfs performance benchmark, driven through the lab guest agent.

Same guest workload in three shapes (`--mode`, env `BENCH_MODE`):

  backing-pmem (default, no root) — daxfs, both halves in pmem: region.raw
      holds super/metadata/overlay/pcache, backing.img the base file data.
      The guest mounts `backing_phys=`; base reads are a direct memcpy out
      of the shared mapping and read faults PFN-insert backing pages.
  ublk (root) — daxfs with the base data on a read-only direct-I/O ublk
      loop (/dev/vda): base reads go kernel_read -> block page cache ->
      pcache slot (double copy + guest page cache).
  ublk-rootfs (root) — the product's ublk baseline: one writable ext4
      image on a rw ublk loop as the whole root (`aenv_root=ublk`-style
      single layer; no daxfs, no pmem).  Same workload tree, so every
      number measures the plain block-device filesystem path.

The guest-side microbenchmarks live in guest/helpers/daxfs-bench.c
(seqread, mmapread, mmappriv, seqwrite, overwrite, concwrite, recycle,
statwalk).  Each runs through the agent with the image as root and its
`### BENCH` lines stream back over vsock — the console is no longer the
transport, so dmesg can no longer garble the results.  With `--perf`
(env `BENCH_PERF=1`) the host perf binary ships inside the image and,
after the plain metrics, perf stat + perf record + ftrace function_graph
profile the write and fault paths; perf.data is pulled out with
`agent.get`.

    python3 -m lab bench [--image Image] [--mode MODE] [--label NAME]
                         [--iters N] [--conc-threads N] [--perf]
                         [--smp N] [--cpu MODEL] [--timeout S]

Env fallbacks: BENCH_MODE, BENCH_LABEL, BENCH_ITERS, BENCH_CONC_THREADS,
BENCH_PERF=1, SMP, CPU.  Results land in
build/bench/daxfs-bench-<label>-<ts>.{json,log}, same JSON schema as the
bash driver this replaces.  Measurement, not assertion: only missing
numbers, a failed verify flag or a dead guest count as failure.
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from typing import Dict, List, Optional, Sequence, Tuple

from . import tools
from .agent import AgentError, ProcessError
from .arch import ROOT, arch
from .tests.common import Work, drop_caches, meminfo, pmem_namespaces
from .ublk import UblkDaemon, UblkError
from .vm import Vm, VmError

MARKER = "daxfs-bench-v1"
MODES = ("backing-pmem", "ublk", "ublk-rootfs")
SEQ_MIB = 256
OVER_MIB = 32
WRITE_MIB = 48
TREE_FILES = 2048
CONC_MIB = 32
REGION_SIZE = 512 << 20
ROOTFS_SIZE = 768 << 20
PMEM_ALIGN = 128 << 20
"""The metrics a complete run must have produced."""
EXPECTED = (
    "seqread", "mmapread-faults", "mmappriv-faults", "overwrite",
    "seqwrite", "concwrite", "concwrite-verify", "recycle",
    "recycle-verify", "statwalk",
)
ITER_RE = re.compile(r"### BENCH-ITER (\S+) (\d+) ([0-9.]+)")
BENCH_RE = re.compile(r"### BENCH (\S+) (\S+) (\S+)\s*$")


class BenchError(Exception):
    """The benchmark could not run, or came back incomplete."""


class _Tee:
    """Stream a command's output into the log and the terminal alike."""

    def __init__(self, *sinks):
        self.sinks = sinks

    def write(self, data: bytes) -> int:
        for sink in self.sinks:
            sink.write(data)
        return len(data)

    def flush(self) -> None:
        for sink in self.sinks:
            sink.flush()


class Run:
    """One benchmark invocation: the log, the images, the guest."""

    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.info = arch()
        self.ts = time.strftime("%Y%m%d-%H%M%S")
        self.outdir = os.path.join(ROOT, "build", "bench")
        stem = f"daxfs-bench-{args.label}-{self.ts}"
        self.log_path = os.path.join(self.outdir, stem + ".log")
        self.json_path = os.path.join(self.outdir, stem + ".json")
        self._log = None
        self.image_md5 = ""

    # ---- log --------------------------------------------------------------
    def __enter__(self) -> "Run":
        os.makedirs(self.outdir, exist_ok=True)
        self._log = open(self.log_path, "wb")
        return self

    def __exit__(self, *_: object) -> None:
        if self._log is not None:
            self._log.close()
            self._log = None

    def log(self, line: str) -> None:
        print(line)
        if self._log is not None:
            self._log.write(line.encode() + b"\n")
            self._log.flush()

    def tail(self, lines: int = 20) -> None:
        with open(self.log_path, errors="replace") as f:
            kept = f.readlines()[-lines:]
        for line in kept:
            sys.stdout.write(line)

    # ---- prerequisites ----------------------------------------------------
    def require(self) -> None:
        """Exit 97 (the runner's SKIP) when a prerequisite is missing."""

        def need(path: str, hint: str) -> None:
            full = path if os.path.isabs(path) else os.path.join(ROOT, path)
            if not os.path.exists(full):
                print(f"### SKIP: missing {path}", file=sys.stderr)
                print(f"### HINT: {hint}", file=sys.stderr)
                raise SystemExit(97)

        need(self.args.image, "build the guest kernel: make kernel")
        need(f"build/bin/{self.info.qemu}", "build QEMU: make qemu")
        need(self.info.busybox, "make busybox")
        need(self.info.agent, "make agent")
        if not os.access("/dev/vhost-vsock", os.W_OK):
            print("### SKIP: /dev/vhost-vsock is not writable", file=sys.stderr)
            print("### HINT: modprobe vhost_vsock", file=sys.stderr)
            raise SystemExit(97)
        if self.args.mode != "backing-pmem" and os.geteuid() != 0:
            print(f"### SKIP: --mode {self.args.mode} needs root (ublk devices)", file=sys.stderr)
            print("### HINT: rerun as root", file=sys.stderr)
            raise SystemExit(97)
        if self.args.mode != "ublk-rootfs":
            need("build/bin/mkdaxfs", "make daxfs")
        elif shutil.which("mkfs.ext4") is None:
            print("### SKIP: mkfs.ext4 missing", file=sys.stderr)
            print("### HINT: install e2fsprogs", file=sys.stderr)
            raise SystemExit(97)
        if self.args.perf and shutil.which("perf") is None:
            print("### SKIP: host perf missing", file=sys.stderr)
            print("### HINT: pacman -S perf", file=sys.stderr)
            raise SystemExit(97)
        with open(self.args.image, "rb") as f:
            self.image_md5 = hashlib.md5(f.read()).hexdigest()

    # ---- image ------------------------------------------------------------
    def build_tree(self, work: Work) -> str:
        """The rootfs source: busybox, the bench binary, its data."""
        src = work.path("src")
        tools.busybox_tree(src)
        for sub in ("etc", "proc", "sys", "dev", "tmp", os.path.join("data", "tree")):
            os.makedirs(os.path.join(src, sub), exist_ok=True)
        with open(os.path.join(src, "etc", "marker"), "w") as f:
            f.write(MARKER + "\n")
        shutil.copy2(tools.helper("daxfs-bench"), os.path.join(src, "bench"))
        if self.args.perf:
            _perf_kit(src, self.log)
        # Deterministic data so A/B runs see the same bytes (content does
        # not matter for timing, but keep runs comparable).
        with open("/dev/urandom", "rb") as rnd:
            for name, mib in (("seq.bin", SEQ_MIB), ("over.bin", OVER_MIB)):
                with open(os.path.join(src, "data", name), "wb") as out:
                    out.write(rnd.read(mib << 20))
        for index in range(TREE_FILES):
            with open(os.path.join(src, "data", "tree", "f%05d" % index), "w") as f:
                f.write("bench-file-%05d\n" % index + "x" * 500)
        return src

    def build_images(self, work: Work, src: str) -> dict:
        """Per mode: a split daxfs image, or the single ext4 baseline."""
        region, backing = work.path("region.raw"), work.path("backing.img")
        mkfs_log = work.path("mkfs.log")
        if self.args.mode == "ublk-rootfs":
            with open(backing, "wb") as f:
                f.truncate(ROOTFS_SIZE)
            with open(mkfs_log, "wb") as err:
                try:
                    subprocess.run(
                        ["mkfs.ext4", "-F", "-q", "-L", "rootfs", "-d", src, backing],
                        check=True, stdout=err, stderr=err,
                    )
                except subprocess.CalledProcessError as error:
                    raise BenchError(f"mkfs.ext4 failed; its log is {mkfs_log}") from error
            self.log(f"### mode={self.args.mode} ext4 rootfs={os.path.getsize(backing)} bytes "
                     "(single-layer rw baseline)")
            return {"root": backing}
        # daxfs split image.  Write tests unlink their files and the kernel
        # reclaims overlay pages/slots (destroy_inode purge), so pool use
        # stays at the live high-water mark (overwrite keeps 32 MiB); a
        # 384 MiB pool leaves generous headroom either way.
        mkdaxfs = tools.tool("mkdaxfs")
        with open(region, "wb") as f:
            f.truncate(REGION_SIZE)
        with open(mkfs_log, "wb") as err:
            try:
                subprocess.run(
                    [mkdaxfs, "-d", src, "-D", region, "-s", str(REGION_SIZE),
                     "-O", "402653184", "-C", "16384", "-o", backing],
                    check=True, stdout=err, stderr=err,
                )
            except subprocess.CalledProcessError as error:
                raise BenchError(f"mkdaxfs failed; its log is {mkfs_log}") from error
        size = os.path.getsize(backing)
        if size == 0:
            raise BenchError("mkdaxfs produced no backing file")
        # Padded to 128 MiB like asdax does, for the shared FS-DAX vmemmap.
        with open(backing, "r+b") as f:
            f.truncate(-(-size // PMEM_ALIGN * PMEM_ALIGN))
        self.log(f"### mode={self.args.mode} region={REGION_SIZE} "
                 f"backing={os.path.getsize(backing)} overlay=384M pcache=64M")
        return {"region": region, "backing": backing}

    # ---- the guest --------------------------------------------------------
    def guest(self, images: dict, loop: Optional[Tuple[int, str]]) -> Vm:
        args = self.args
        pmem, disks = [], []
        if args.mode == "backing-pmem":
            pmem = [(images["region"], False), (images["backing"], True)]
        elif args.mode == "ublk":
            pmem = [(images["region"], False)]
            disks = [(loop[1], True)]
        else:
            disks = [(loop[1], False)]
        cpu = args.cpu
        if cpu is None and args.perf:
            # Ask for the guest PMU so perf record samples on cycles; perf
            # falls back to cpu-clock events if the PMU is unavailable.
            cpu = "host,pmu=on"
        return Vm(
            "daxfs-bench", memory="1G", smp=args.smp, cpu=cpu,
            kernel=args.image, pmem=pmem, disks=disks,
            replace=True, boot_timeout=300.0,
        )

    def mount(self, agent) -> None:
        """Per-mode mount with the image at /mnt/root, ready to chroot."""
        agent.check("mkdir", "-p", "/mnt/root")
        mode = self.args.mode
        if mode == "ublk-rootfs":
            agent.check("mount", "-t", "ext4", "/dev/vda", "/mnt/root")
        elif mode == "ublk":
            (base, size), = pmem_namespaces(agent)
            agent.check(
                "mount", "-t", "daxfs",
                "-o", f"phys={base},size={size},backing=/dev/vda", "none", "/mnt/root",
            )
        else:
            (base, size), (data, data_size) = pmem_namespaces(agent)
            agent.check(
                "mount", "-t", "daxfs",
                "-o", f"phys={base},size={size},backing_phys={data},backing_size={data_size}",
                "none", "/mnt/root",
            )
        got = agent.check("cat", "/mnt/root/etc/marker").text()
        if got != MARKER + "\n":
            raise BenchError(f"the image's marker reads {got!r}, baked {MARKER!r}")
        # What a chrooted process expects to find (the bench itself needs
        # none of them, perf and ftrace do their looking here).
        agent.check("mount", "-t", "proc", "proc", "/mnt/root/proc")
        agent.check("mount", "-o", "bind", "/dev", "/mnt/root/dev")
        agent.check("mount", "-o", "bind", "/sys", "/mnt/root/sys")
        self.log("### MOUNT_OK")

    # ---- the workload -----------------------------------------------------
    def benches(self, agent, iters: int, conc: int, timeout: float) -> List[str]:
        """Run every microbenchmark, streaming its output into the log.

        Returns the names whose command failed; the parse of what did come
        out happens once the run is over."""
        runs = [
            ("seqread", ("/data/seq.bin", SEQ_MIB, iters)),
            ("mmapread", ("/data/seq.bin", SEQ_MIB, iters)),
            ("mmappriv", ("/data/seq.bin", 64, iters)),
            ("overwrite", ("/data/over.bin", OVER_MIB)),
            ("seqwrite", ("/tmp/w", WRITE_MIB, iters)),
            ("concwrite", ("/tmp/c", conc, CONC_MIB)),
            # 6 rounds x 4 files x 16 MiB over one pool budget: only stays
            # green when unlink reclamation returns pool pages (a leak
            # would ENOSPC by round 6).
            ("recycle", ("/tmp/rc", 16, 4, 6)),
            ("statwalk", ("/data/tree", TREE_FILES, iters)),
        ]
        failed = []
        tee = _Tee(self._log, sys.stdout.buffer)
        for name, args in runs:
            self.log(f"### BENCH-RUN {name}")
            code = agent.exec_sinks(
                ("/bench", name) + tuple(str(a) for a in args),
                tee, tee, root="/mnt/root", cwd="/", timeout=timeout,
            )
            if code != 0:
                failed.append(name)
                self.log(f"### BENCH-ERR {name} rc={code}")
        return failed

    @staticmethod
    def memory_line(mem: Dict[str, int]) -> str:
        return " ".join(f"{key}={mem[key]}kB" for key in ("MemFree", "Cached", "Buffers") if key in mem)

    # ---- profiling --------------------------------------------------------
    def perf_section(self, agent, outdir: str) -> None:
        """perf stat + record + ftrace over the write and fault paths.

        perf runs from the guest's global namespace against the image's
        paths, so its own output never lands in the filesystem being
        measured; the recorded profiles are pulled out with agent.get."""
        perf, bench = "/mnt/root/bin/perf", "/mnt/root/bench"
        version = agent.exec(perf, "--version")
        self.log(f"### PERF-KIT {version.text().strip() or f'rc={version.code}'}")

        arch_perfmon = agent.exec("sh", "-c", "grep -c arch_perfmon /proc/cpuinfo || true").text().strip()
        pmu = agent.exec(
            "sh", "-c", "[ -d /sys/bus/event_source/devices/cpu ] && echo yes || echo no"
        ).text().strip() == "yes"
        if pmu:
            # Hybrid PMUs (Alder/Raptor Lake) get vPMU force-disabled by KVM;
            # the device directory is the honest signal, not the CPU model.
            events, rec = "cycles,instructions,cache-references,cache-misses,branch-misses", []
            self.log(f"### PERF-PMU yes (arch_perfmon cpus={arch_perfmon})")
        else:
            events, rec = "cpu-clock,context-switches,page-faults", ["-e", "cpu-clock"]
            self.log("### PERF-PMU no (software events: cpu-clock sampling)")

        self._perf_stat(agent, perf, bench, events)
        self._perf_record(agent, perf, bench, rec, "seqwrite",
                          ("seqwrite", "/mnt/root/tmp/pw", 256, 2), outdir)
        self._perf_record(agent, perf, bench, rec, "mmapread",
                          ("mmapread", "/mnt/root/data/seq.bin", 64, 1), outdir)
        self._ftrace(agent, bench)

    def _perf_stat(self, agent, perf: str, bench: str, events: str) -> None:
        code = agent.exec(
            perf, "stat", "-e", events, "-o", "/tmp/ow.stat",
            "--", bench, "seqwrite", "/mnt/root/tmp/pw", "32", "1", timeout=600,
        ).code
        if code != 0:
            self.log(f"### PERF-ERR stat-seqwrite rc={code}")
            return
        for line in agent.check("cat", "/tmp/ow.stat").text().splitlines():
            self.log("### PSTAT-OW " + line)

    def _perf_record(self, agent, perf: str, bench: str, rec: Sequence[str],
                     tag: str, workload: tuple, outdir: str) -> None:
        data = f"/tmp/{tag}.data"
        code = agent.exec(
            perf, "record", "-F", "997", "-g", *rec, "-o", data,
            "--", bench, *(str(a) for a in workload), timeout=900,
        ).code
        if code != 0:
            self.log(f"### PERF-ERR rec-{tag} rc={code}")
            return
        report = agent.exec(perf, "report", "--stdio", "--no-children", "-i", data, timeout=300)
        rows = [line for line in report.text().splitlines()
                if re.match(r"^ *[0-9]+\.[0-9]+% ", line)][:20]
        for line in rows:
            self.log(f"### PREPORT-{tag.upper()} {line}")
        dest = os.path.join(outdir, f"perf-{tag}.data")
        with open(dest, "wb") as f:
            written = agent.get_to(data, f)
        self.log(f"### PERF-PULL {data} -> {dest} ({written} bytes)")

    def _ftrace(self, agent, bench: str) -> None:
        """function_graph over every daxfs_* call: warm up once and clear
        the buffer so exec-time faults don't fill it; start at the first
        write_iter call, the actual write-path workload."""
        tracing = "/sys/kernel/tracing"
        if agent.exec("mount", "-t", "tracefs", "none", tracing).code != 0:
            self.log("### FTRACE tracefs unavailable")
            return

        def sh(cmd: str) -> None:
            agent.check("sh", "-c", cmd)

        sh(f"echo 0 > {tracing}/tracing_on")
        sh(f"echo function_graph > {tracing}/current_tracer")
        sh(f"echo 'daxfs_*' > {tracing}/set_ftrace_filter")
        sh(f"echo 1 > {tracing}/tracing_on")
        agent.exec(bench, "seqwrite", "/mnt/root/tmp/pf", "4", "1")
        sh(f"echo 0 > {tracing}/tracing_on")
        sh(f": > {tracing}/trace")
        sh(f"echo 1 > {tracing}/tracing_on")
        agent.exec(bench, "seqwrite", "/mnt/root/tmp/pg", "16", "1")
        sh(f"echo 0 > {tracing}/tracing_on")
        trace = agent.check("cat", f"{tracing}/trace").text().splitlines()
        cut = next((i for i, line in enumerate(trace) if "daxfs_write_iter(" in line), None)
        if cut is None:
            self.log("### FTRACE no daxfs_write_iter in the trace")
            return
        for line in trace[cut:cut + 260]:
            self.log("### FTRACE " + line)

    # ---- results ----------------------------------------------------------
    def parse(self) -> Tuple[Dict[str, dict], List[str]]:
        tests: Dict[str, dict] = {}
        order: List[str] = []
        with open(self.log_path, errors="replace") as f:
            for line in f:
                m = ITER_RE.match(line)
                if m:
                    tests.setdefault(m.group(1), {"iters": []})["iters"].append(
                        (int(m.group(2)), float(m.group(3)))
                    )
                    continue
                m = BENCH_RE.match(line)
                if m:
                    name, value, unit = m.group(1), float(m.group(2)), m.group(3)
                    if name not in tests:
                        tests[name] = {"iters": []}
                    tests[name].update(value=value, unit=unit)
                    order.append(name)
        return tests, order

    def summarize(self, tests: Dict[str, dict], order: List[str], meta: dict) -> dict:
        res = {
            "label": self.args.label,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "image_md5": self.image_md5,
            "meta": meta,
            "results": {name: self._entry(tests[name]) for name in order},
        }
        with open(self.json_path, "w") as f:
            json.dump(res, f, indent=1)
        pc = meta.get("page_cache_after_reads", {})
        pc_str = ("cached+%dMiB buffers+%dMiB after reads"
                  % (pc.get("Cached", 0) // 1024, pc.get("Buffers", 0) // 1024))
        self.log(f"### daxfs bench — {self.args.label} [{self.args.mode}] "
                 f"({meta.get('kernel', '?')}, {meta.get('accel', '?')}, {pc_str})")
        for name in order:
            entry = res["results"][name]
            value = entry.get("median", entry.get("value"))
            unit = entry.get("unit") or ""
            if name in ("mmapread-faults", "mmappriv-faults", "statwalk"):
                value, unit = value / 1000.0, "K" + unit
            extra = ""
            if name.endswith("-verify"):
                extra = "  " + ("OK" if entry.get("value") else "*** VERIFY FAILED ***")
            self.log(f"  {name:18s} {value:12.1f} {unit}{extra}")
        self.log(f"### results: {self.json_path}")
        return res

    @staticmethod
    def _entry(test: dict) -> dict:
        entry = {"unit": test.get("unit"), "value": test.get("value")}
        iters = [v for _, v in sorted(test.get("iters") or [])]
        if iters:
            entry["iters"] = iters
            entry["median"] = sorted(iters)[len(iters) // 2]
        return entry


def _perf_kit(src: str, log) -> None:
    """The host perf binary and its shared libraries: the guest runs the
    same architecture (guest arch follows host), so they work as they are."""
    perf = shutil.which("perf")
    for sub in ("bin", "lib", "lib64", os.path.join("usr", "lib")):
        os.makedirs(os.path.join(src, sub), exist_ok=True)
    shutil.copy2(perf, os.path.join(src, "bin", "perf"))
    libs, loader = [], None
    for line in subprocess.run(["ldd", perf], check=True, capture_output=True,
                               text=True).stdout.splitlines():
        parts = line.split()
        if len(parts) >= 4 and "=>" in parts and parts[2].startswith("/"):
            libs.append(parts[2])
        elif parts and parts[0].startswith("/") and "ld-linux" in parts[0]:
            loader = parts[0]
    for lib in libs:
        shutil.copy2(lib, os.path.join(src, "lib", os.path.basename(lib)))
    if loader is not None:
        for sub in ("lib64", os.path.join("usr", "lib")):
            # Arch glibc searches /usr/lib; cover both layouts.
            shutil.copy2(loader, os.path.join(src, sub, os.path.basename(loader)))
    for lib in os.listdir(os.path.join(src, "lib")):
        shutil.copy2(os.path.join(src, "lib", lib), os.path.join(src, "usr", "lib", lib))
    log("### PERF-KIT packed " + perf)


def _inside(run: Run, vm: Vm, args: argparse.Namespace) -> int:
    """Boot is done: mount, measure, summarize.  Returns the exit code."""
    agent = vm.agent
    run.mount(agent)
    drop_caches(agent)
    before = meminfo(agent)
    run.log("### MEM-BEFORE-READS " + run.memory_line(before))
    failed = run.benches(agent, args.iters, args.conc_threads, args.timeout)
    after = meminfo(agent)
    run.log("### MEM-AFTER-READS " + run.memory_line(after))
    if args.perf:
        run.perf_section(agent, run.outdir)
    tests, order = run.parse()
    missing = [name for name in EXPECTED if name not in tests]
    if failed or missing:
        run.log(f"### FAIL: benchmark incomplete (failed: {', '.join(failed) or 'none'}; "
                f"missing: {', '.join(missing) or 'none'})")
        run.tail()
        return 1
    meta: Dict[str, object] = {"mode": args.mode, "page_cache_after_reads": {}}
    meta["kernel"] = agent.check("uname", "-r").text().strip()
    hypervisor = agent.exec(
        "sh", "-c", "dmesg | grep -oE 'Hypervisor detected: .*' | head -1"
    ).text().strip()
    if hypervisor:
        meta["accel"] = hypervisor.partition(":")[2].strip()
    page_cache = {}
    for key in ("Cached", "Buffers", "MemFree"):
        if key in before and key in after:
            page_cache[key] = after[key] - before[key]
    meta["page_cache_after_reads"] = page_cache
    run.summarize(tests, order, meta)
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    env = os.environ
    parser = argparse.ArgumentParser(
        prog="lab bench", description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--image", default=os.path.join(ROOT, "build", "kernel", "Image"),
                        help="guest kernel Image (default: build/kernel/Image)")
    parser.add_argument("--mode", default=env.get("BENCH_MODE", "backing-pmem"), choices=MODES,
                        help="the shape under test (default: %(default)s)")
    parser.add_argument("--label", default=env.get("BENCH_LABEL", "run"),
                        help="tag for the output files, e.g. pre/post a change (default: %(default)s)")
    parser.add_argument("--iters", type=int, default=int(env.get("BENCH_ITERS", 3)),
                        help="iterations per benchmark, median reported (default: %(default)s)")
    parser.add_argument("--conc-threads", type=int, default=int(env.get("BENCH_CONC_THREADS", 4)),
                        help="concwrite writer threads (default: %(default)s)")
    parser.add_argument("--perf", action="store_true", default=env.get("BENCH_PERF") == "1",
                        help="run the profiling kit after the plain metrics")
    parser.add_argument("--smp", type=int, default=int(env.get("SMP", 4)),
                        help="guest vCPUs; match concwrite's threads (default: %(default)s)")
    parser.add_argument("--cpu", default=env.get("CPU"),
                        help="QEMU CPU model (default: host under kvm; perf adds pmu=on)")
    parser.add_argument("--timeout", type=float, default=900.0,
                        help="seconds per benchmark before it is killed (default: %(default)s)")
    args = parser.parse_args(argv)

    run = Run(args)
    try:
        run.require()
    except SystemExit as stop:
        return stop.code or 1

    status = 1
    with run, Work("daxfs-bench") as work:
        daemon, loop = None, None
        try:
            src = run.build_tree(work)
            images = run.build_images(work, src)
            if args.mode != "backing-pmem":
                daemon = UblkDaemon().start()
                # ublk: ro loop over the daxfs backing; ublk-rootfs: rw over ext4.
                loop = daemon.loop(images["root" if args.mode == "ublk-rootfs" else "backing"],
                                   read_only=args.mode == "ublk")
            vm = run.guest(images, loop)
            vm.up()
        except (BenchError, VmError, UblkError, OSError) as error:
            run.log(f"### FAIL: {error}")
            return status
        else:
            try:
                status = _inside(run, vm, args)
            except (AgentError, ProcessError, OSError) as error:
                run.log(f"### FAIL: {error}")
                run.tail()
                status = 1
            finally:
                if status != 0 and os.environ.get("SMOKE_KEEP"):
                    # A failed run under SMOKE_KEEP leaves its guest up.
                    run.log("### guest 'daxfs-bench' kept up: python3 -m lab console daxfs-bench "
                            "| python3 -m lab exec daxfs-bench -- <command>")
                else:
                    vm.down()
                if daemon is not None:
                    daemon.stop()
    return status


if __name__ == "__main__":
    sys.exit(main())
