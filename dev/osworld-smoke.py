#!/usr/bin/env python3
"""OSWorld 单条/多轨迹：检查、构建、并发回放与共享内存收益汇总。

只依赖 Python 标准库；suite 的运行依赖由 uv 安装到
build/osworld-smoke/venv。必须在 agentsandbox-dax 仓库中运行本脚本，但不要求
当前目录是仓库根目录。镜像由 asdax/regctl 直接拉取，不使用 Docker。

环境前提
========
* Linux aarch64；check/build/mock/replay/bench/all 需要 root（ublk、挂载、/proc）。
* 已安装 make、cargo、uv、curl、fincore、mke2fs、tar、gzip、zstd 和
  /usr/local/sbin/ublk；首次全量构建还需要内核/QEMU 的常规编译依赖。
* 私有 registry 的凭据沿用 Docker 配置。report 只读已有结果，不需要 root、
  模板、服务或网络。
* 有 /dev/kvm 时自动使用 KVM，否则使用 TCG；TCG 结果只用于功能验证。

一键完整执行（兼容最初的调用方式）
==================================
在 agentsandbox-dax 仓库根目录执行：

    dev/osworld-smoke.py /path/to/agent-workload-benchmark-suite \
        'swr.cn-north-4.myhuaweicloud.com/kunpeng-ai/osworld-official-arm64:no-opencv'

等价于 --stage all，依次执行 check -> build -> mock -> replay -> report；all 固定为
单轨迹，不会自动启动多轨迹并发。默认写入 build/osworld-smoke/runs/<时间戳>-<pid>/；
完整执行要求输出目录为空。

分阶段执行
==========
建议显式指定同一个输出目录。每次执行都会更新 summary.json/summary.md，并向
stages.jsonl 追加一条记录；run-config.json 用于防止混用不同 suite、镜像或参数。

    S=/path/to/agent-workload-benchmark-suite
    I='swr.cn-north-4.myhuaweicloud.com/kunpeng-ai/osworld-official-arm64:no-opencv'
    R=build/osworld-smoke/runs/osworld-demo

    dev/osworld-smoke.py --stage check  "$S" "$I" --output-dir "$R"
    dev/osworld-smoke.py --stage build  "$S" "$I" --output-dir "$R"
    dev/osworld-smoke.py --stage mock   "$S" "$I" --output-dir "$R"
    dev/osworld-smoke.py --stage replay "$S" "$I" --output-dir "$R"
    dev/osworld-smoke.py --stage report "$S" "$I" --output-dir "$R"

各阶段职责：
* check：检查宿主、suite、命令、架构和磁盘余量；不编译、不拉镜像、不起服务。
* build：make artifacts release，强制重建并保留 pmem 模板，准备 Python 依赖，
  选择当前架构轨迹池中步骤最少的一条轨迹。执行前可只跑 check。
* mock：启动独立 asdax serve，执行 runner check 和不创建沙箱的 mock 回放，
  随后停止服务。需要 build 产生的模板和 Python 环境。
* replay：启动独立服务，周期采集 guest envd、宿主机 /proc/meminfo、QEMU RSS/PSS
  和 pmem/ublk backing 的 fincore，执行真实单条回放并读取 replay-result.json，
  随后停止服务。可不经 mock，但必须有 build 产物。缺少 guest 周期样本、host
  样本或任一 pmem/ublk pagecache 通道时，即使轨迹 succeeded 也会判为失败。
* bench：运行多轨迹 runner bench，按 ratios 逐批改变并发，采集所有 guest、host、
  QEMU 和 pagecache 时序。需要 build 产物，可不经 mock/replay。
* report：离线重建 command-timing.csv、envd-metrics.csv 和 index.html，并汇总
  replay/ 与 benchmark/ 中已有的 replay-result.json。失败回放也可尝试 report；
  不需要重复 bench 的并发参数，自动沿用 run-config.json。

多轨迹并发
==========
建议单轨迹确认兼容后，复用另一个输出目录先 build，再执行 bench：

    R=build/osworld-smoke/runs/osworld-multi
    dev/osworld-smoke.py --stage build "$S" "$I" -o "$R"
    dev/osworld-smoke.py --stage bench "$S" "$I" -o "$R" \
        --base-count 2 --ratios 1,2,4 --repeats 1 --total-multiplier 1
    dev/osworld-smoke.py --stage report "$S" "$I" -o "$R"

ratio=k 时启动 k 个执行进程、每进程最多 N=base-count 个 worker，RUNNING 上限和
每批任务数（total-multiplier=1 时）都是 k*N；重复次数由 repeats 控制。默认
N=2、ratios=1,2、repeats=1，TCG 上不要盲目提高并发，性能结论必须到 KVM 复测。

脚本将 suite image-map 的值全部改写成当前模板，输出 benchmark/、独立的
benchmark-host-metrics.csv 和 benchmark-pagecache-metrics.csv。summary.json 的
benchmark.batches[] 按批次 started_at/completed_at 对齐宿主采样，包含 concurrency、
running_peak、QEMU 总 RSS/PSS、每 VM PSS、host used、pmem lower/upper 和 ublk
base/COW 峰值，另有每批及全局 guest 汇总。重点比较并发增加时 lower fincore 是否
趋于共享工作集、QEMU PSS 是否近似线性，以及每 VM PSS 是否下降；RSS 会重复计
共享页，不能单独用于判断收益。没有 ublk 基线时不计算虚构的“节省百分比”，
ublk A/B 绝对收益仍按 docs/osworld-single-trace.md 的基线流程对齐采集。

mock/replay/bench 默认随机选择空闲 API 端口，服务仅监听 127.0.0.1，并在阶段结束或
失败时清理。模板不会在阶段结束时删除，因此后续阶段和复跑无需重复拉镜像；
显式重跑 build 才会 --force 重建模板。默认加 --skip-delays，保留录制等待时设
OSWORLD_KEEP_DELAYS=1。重复执行 mock/replay/bench 要求对应子目录仍为空；如需重跑，
请换一个新的 --output-dir 并先执行 build，或手工移走旧子目录。

产物
====
run-config.json                  跨阶段一致的输入、模板参数与轨迹选择
stages.jsonl                    每次阶段执行的状态、耗时和错误
summary.json / summary.md       最近一次执行及已有回放结果的汇总
logs/                           各阶段命令日志和 serve.log
mock/                           mock 的批次、任务与调度产物
replay/tasks/<任务>/replay-result.json
replay/command-timing.csv       每步耗时、CPU 与 guest 内存变化
replay/envd-metrics.csv         guest 内存原始序列（mem_used_gib/mem_cache_gib）
replay/index.html               自包含指标报告（report 阶段生成）
host-metrics.csv                宿主机 meminfo、QEMU RSS/PSS 与各通道 fincore 总量
pagecache-metrics.csv           每个 pmem/ublk backing 文件的 fincore 明细
benchmark/                     多轨迹 ratio/repeat、任务、CSV 与 HTML
benchmark-host-metrics.csv      多轨迹 host/QEMU 时序，不覆盖单轨迹文件
benchmark-pagecache-metrics.csv 多轨迹 backing fincore 明细
benchmark-image-map.json        全部指向当前模板的 bench 映射

采样口径
========
* guest：runner 通过 envd GET /metrics 每 0.5 秒采样一次，并在每步前后采样；
  envd-metrics.csv 的 mem_used_gib/mem_cache_gib 来自 guest /proc。原始数据也嵌在
  replay-result.json 的 envd_metrics 中，单位是 bytes。
* host：每 2 秒读取 /proc/meminfo 和本模板 QEMU 的 smaps_rollup；内存字段单位
  是 KiB。summary 的 host used = MemTotal - MemAvailable。RSS 会重复计算共享页，
  PSS 按比例分摊共享页，两者应结合看。
* pagecache：fincore 单位是 bytes。pmem_lower 是模板 rootfs.erofs，pmem_upper 是
  每沙箱 upper-pmem.ext4；ublk_memory_base/cow 分别是模板 memory.raw 和每沙箱
  memory-cow.raw。当前 pmem 模式没有 ublk rootfs；ublk direct-I/O 的 fincore
  接近 0 是预期。pagecache-metrics.csv 用 kind/sandbox_id/path 区分来源。
* guest 和 host 文件都有 wall_ts，host 另有 Unix timestamp；可按时间对齐。
  summary.json/md 汇总三类样本数、首尾值、峰值和 envd 采样错误。

只有当前请求的阶段全部成功才返回 0；all 还要求真实回放成功且 HTML 报告生成。
非零命令退出不必然代表轨迹失败，以 replay-result.json 顶层 succeeded 为准。

可选覆盖（分阶段复用输出目录时必须保持一致）
============================================
OSWORLD_TEMPLATE               模板名，默认 osworld-smoke
OSWORLD_MEMORY / OSWORLD_SMP / OSWORLD_DISK
                               guest 资源，默认 4G / 2 / 8G
OSWORLD_API_PORT               API 端口，默认随机空闲端口
OSWORLD_PORT_RANGE             envd 转发端口段，默认 22000-24000
OSWORLD_REQUEST_TIMEOUT_SEC    API 请求超时，默认 300
OSWORLD_COMMAND_TIMEOUT_SEC    单命令超时，默认 600
OSWORLD_GUEST_SAMPLE_INTERVAL_SEC
                               guest envd 采样间隔，默认 0.5 秒，最小 0.1 秒
OSWORLD_HOST_SAMPLE_INTERVAL_SEC
                               host/QEMU/pagecache 采样间隔，默认 2 秒
OSWORLD_BASE_COUNT / OSWORLD_RATIOS / OSWORLD_REPEATS
                               bench 并发参数，默认 2 / 1,2 / 1
OSWORLD_TOTAL_MULTIPLIER       每并发槽任务倍数，默认 1
OSWORLD_KEEP_DELAYS=1          保留轨迹录制等待，默认跳过
"""

import argparse
import csv
import json
import os
import platform
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ASDAX = ROOT / "target/release/asdax"
DEFAULT_OUTPUT_ROOT = ROOT / "build/osworld-smoke/runs"


def now_iso() -> str:
    return datetime.now().astimezone().isoformat()


def env_int(name: str, default: int) -> int:
    value = int(os.environ.get(name, default))
    if value <= 0:
        raise ValueError(f"{name} must be positive")
    return value


def env_float(name: str, default: float) -> float:
    value = float(os.environ.get(name, default))
    if value <= 0:
        raise ValueError(f"{name} must be positive")
    return value


def parse_ratios(value: str) -> list[int]:
    ratios = [int(item.strip()) for item in value.split(",") if item.strip()]
    if not ratios or any(ratio <= 0 for ratio in ratios):
        raise ValueError("ratios must be comma-separated positive integers")
    return ratios


def positive_int(value: str) -> int:
    parsed = int(value)
    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be positive")
    return parsed


class StageError(RuntimeError):
    pass


class HostSampler:
    def __init__(
        self,
        image: Path,
        output: Path,
        pagecache_output: Path,
        sandboxes_dir: Path,
        interval_sec: float,
    ):
        self.image = image
        self.output = output
        self.pagecache_output = pagecache_output
        self.sandboxes_dir = sandboxes_dir
        self.interval_sec = interval_sec
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self.output.write_text(
            "timestamp,wall_ts,host_mem_total_kib,host_mem_free_kib,"
            "host_mem_available_kib,host_cached_kib,host_buffers_kib,"
            "host_sreclaimable_kib,host_shmem_kib,qemu_rss_kib,qemu_pss_kib,"
            "qemu_count,pmem_lower_fincore_bytes,pmem_upper_fincore_bytes,"
            "ublk_memory_base_fincore_bytes,ublk_memory_cow_fincore_bytes\n",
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
                processes = self._qemu_processes()
                pagecache_rows = self._pagecache_rows(processes)
                totals = {
                    kind: sum(row[3] for row in pagecache_rows if row[0] == kind)
                    for kind in (
                        "pmem_lower",
                        "pmem_upper",
                        "ublk_memory_base",
                        "ublk_memory_cow",
                    )
                }
                meminfo = self._meminfo()
                rss_kib, pss_kib = self._qemu_memory(processes)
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
                        rss_kib,
                        pss_kib,
                        len(processes),
                        totals["pmem_lower"],
                        totals["pmem_upper"],
                        totals["ublk_memory_base"],
                        totals["ublk_memory_cow"],
                    ]
                )
                for kind, sandbox_id, path, fincore_bytes in pagecache_rows:
                    pagecache_writer.writerow(
                        [timestamp, wall_ts, kind, sandbox_id, path, fincore_bytes]
                    )
                host_stream.flush()
                pagecache_stream.flush()
                self.stop_event.wait(self.interval_sec)

    @staticmethod
    def _meminfo() -> dict[str, int]:
        values = {}
        for line in Path("/proc/meminfo").read_text().splitlines():
            fields = line.split()
            if len(fields) >= 2 and fields[1].isdigit():
                values[fields[0].rstrip(":")] = int(fields[1])
        return values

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

    def _qemu_processes(self) -> list[tuple[int, bytes]]:
        processes = []
        needle = str(self.image).encode()
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            try:
                cmdline = (entry / "cmdline").read_bytes()
                executable = os.path.basename(os.readlink(entry / "exe"))
            except OSError:
                continue
            if executable == "qemu-system-aarch64" and needle in cmdline:
                processes.append((int(entry.name), cmdline))
        return processes

    @staticmethod
    def _qemu_memory(processes: list[tuple[int, bytes]]) -> tuple[int, int]:
        rss = 0
        pss = 0
        for pid, _ in processes:
            try:
                for line in Path(f"/proc/{pid}/smaps_rollup").read_text().splitlines():
                    fields = line.split()
                    if len(fields) >= 2 and fields[0] == "Rss:":
                        rss += int(fields[1])
                    elif len(fields) >= 2 and fields[0] == "Pss:":
                        pss += int(fields[1])
            except OSError:
                pass
        return rss, pss

    def _pagecache_rows(
        self, processes: list[tuple[int, bytes]]
    ) -> list[tuple[str, str, str, int]]:
        rows = [("pmem_lower", "", str(self.image), self._fincore_bytes(self.image))]
        memory_base = self.image.parent / "memory.raw"
        if memory_base.is_file():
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
                ("ublk_memory_cow", "memory-cow.raw"),
            ):
                path = sandbox / name
                if path.is_file():
                    rows.append(
                        (kind, sandbox.name, str(path), self._fincore_bytes(path))
                    )
        return rows


class Smoke:
    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.requested_stage = args.stage
        self.suite = args.suite.expanduser().resolve()
        self.image = args.image
        self.template = os.environ.get("OSWORLD_TEMPLATE", "osworld-smoke")
        self.accel = "kvm" if Path("/dev/kvm").exists() else "tcg"
        self.memory = os.environ.get("OSWORLD_MEMORY", "4G")
        self.smp = env_int("OSWORLD_SMP", 2)
        self.disk = os.environ.get("OSWORLD_DISK", "8G")
        self.port_range = os.environ.get("OSWORLD_PORT_RANGE", "22000-24000")
        self.request_timeout = env_int("OSWORLD_REQUEST_TIMEOUT_SEC", 300)
        self.command_timeout = env_int("OSWORLD_COMMAND_TIMEOUT_SEC", 600)
        self.guest_sample_interval = env_float("OSWORLD_GUEST_SAMPLE_INTERVAL_SEC", 0.5)
        self.host_sample_interval = env_float("OSWORLD_HOST_SAMPLE_INTERVAL_SEC", 2.0)
        self.base_count = args.base_count or env_int("OSWORLD_BASE_COUNT", 2)
        self.ratios = parse_ratios(
            args.ratios or os.environ.get("OSWORLD_RATIOS", "1,2")
        )
        self.repeats = args.repeats or env_int("OSWORLD_REPEATS", 1)
        self.total_multiplier = args.total_multiplier or env_int(
            "OSWORLD_TOTAL_MULTIPLIER", 1
        )
        self.skip_delays = os.environ.get("OSWORLD_KEEP_DELAYS") != "1"
        self.started_at = now_iso()
        self.started_monotonic = time.monotonic()
        self.stage = "preflight"
        self.status = "running"
        self.error = None
        self.replay_rc = None
        self.bench_rc = None
        self.report_rc = None
        self.report_rcs = {}
        self.trajectory = None
        self.trajectory_steps = None
        self.api_url = None
        self.serve = None
        self.current_process = None
        self.sampler = None
        self.result_path = None
        self.result = None
        self.summary_enabled = False

        if args.output_dir:
            self.run_dir = args.output_dir.expanduser().resolve()
        else:
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            self.run_dir = DEFAULT_OUTPUT_ROOT / f"{stamp}-{os.getpid()}"
        self.mock_dir = self.run_dir / "mock"
        self.replay_dir = self.run_dir / "replay"
        self.bench_dir = self.run_dir / "benchmark"
        self.bench_image_map = self.run_dir / "benchmark-image-map.json"
        self.log_dir = self.run_dir / "logs"
        self.summary_json = self.run_dir / "summary.json"
        self.summary_md = self.run_dir / "summary.md"
        self.config_path = self.run_dir / "run-config.json"
        self.stage_history = self.run_dir / "stages.jsonl"
        self.host_metrics = self.run_dir / "host-metrics.csv"
        self.pagecache_metrics = self.run_dir / "pagecache-metrics.csv"
        self.benchmark_host_metrics = self.run_dir / "benchmark-host-metrics.csv"
        self.benchmark_pagecache_metrics = (
            self.run_dir / "benchmark-pagecache-metrics.csv"
        )
        self.template_image = (
            ROOT / "build/state/templates" / self.template / "rootfs.erofs"
        )
        self.venv = ROOT / "build/osworld-smoke/venv"
        self.python = self.venv / "bin/python"

    def log(self, message: str) -> None:
        print(f"[osworld-smoke] {message}", flush=True)

    def run_command(
        self,
        name: str,
        command: list[str],
        *,
        cwd: Path = ROOT,
        env: dict[str, str] | None = None,
        check: bool = True,
    ) -> int:
        self.stage = name
        self.log(f"{name}: {shlex.join(command)}")
        log_path = self.log_dir / f"{name}.log"
        with log_path.open("w", encoding="utf-8") as log:
            process = subprocess.Popen(
                command,
                cwd=cwd,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                errors="replace",
            )
            self.current_process = process
            try:
                assert process.stdout is not None
                for line in process.stdout:
                    sys.stdout.write(line)
                    sys.stdout.flush()
                    log.write(line)
                returncode = process.wait()
            except BaseException:
                if process.poll() is None:
                    process.send_signal(signal.SIGINT)
                    try:
                        process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        process.terminate()
                        process.wait(timeout=10)
                raise
            finally:
                self.current_process = None
        if check and returncode:
            raise StageError(f"{name} exited with status {returncode}; see {log_path}")
        return returncode

    def configuration(self) -> dict:
        return {
            "suite": str(self.suite),
            "image": self.image,
            "template": self.template,
            "accel": self.accel,
            "memory": self.memory,
            "smp": self.smp,
            "disk": self.disk,
            "port_range": self.port_range,
            "request_timeout_sec": self.request_timeout,
            "command_timeout_sec": self.command_timeout,
            "guest_sample_interval_sec": self.guest_sample_interval,
            "host_sample_interval_sec": self.host_sample_interval,
            "base_count": self.base_count,
            "ratios": self.ratios,
            "repeats": self.repeats,
            "total_multiplier": self.total_multiplier,
            "skip_delays": self.skip_delays,
            "trajectory": str(self.trajectory) if self.trajectory else None,
            "trajectory_steps": self.trajectory_steps,
        }

    def save_configuration(self) -> None:
        self.config_path.write_text(
            json.dumps(self.configuration(), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    def prepare_output(self) -> None:
        if self.run_dir.exists() and not self.run_dir.is_dir():
            raise StageError(f"output path is not a directory: {self.run_dir}")
        nonempty = self.run_dir.exists() and any(self.run_dir.iterdir())
        if self.requested_stage == "report" and (
            not self.args.output_dir or not self.config_path.is_file()
        ):
            raise StageError(
                "report needs the --output-dir of a previous replay/bench stage"
            )
        if nonempty and (
            self.requested_stage == "all" or not self.config_path.is_file()
        ):
            raise StageError(
                f"output directory is not an empty or compatible staged run: {self.run_dir}"
            )
        if nonempty:
            saved = json.loads(self.config_path.read_text(encoding="utf-8"))
            current = self.configuration()
            ignored = {
                "trajectory",
                "trajectory_steps",
                "base_count",
                "ratios",
                "repeats",
                "total_multiplier",
            }
            keys = [key for key in current if key not in ignored]
            mismatches = {
                key: {"saved": saved.get(key), "current": current[key]}
                for key in keys
                if key in saved and saved[key] != current[key]
            }
            if mismatches:
                raise StageError(f"staged run configuration mismatch: {mismatches}")
            if saved.get("trajectory"):
                self.trajectory = Path(saved["trajectory"])
                self.trajectory_steps = saved.get("trajectory_steps")
            if self.requested_stage == "report":
                self.base_count = saved.get("base_count", self.base_count)
                self.ratios = saved.get("ratios", self.ratios)
                self.repeats = saved.get("repeats", self.repeats)
                self.total_multiplier = saved.get(
                    "total_multiplier", self.total_multiplier
                )
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.summary_enabled = True
        if not self.config_path.exists():
            self.save_configuration()

    def preflight(self) -> None:
        self.stage = "preflight"
        self.prepare_output()
        required_files = [
            self.suite / "benchmark/agent_replay/requirements.txt",
            self.suite / "benchmark/agent_replay/runner/cli.py",
            self.suite / "artifacts/osworld/traces/dataset.yaml",
        ]
        missing = [str(path) for path in required_files if not path.is_file()]
        if missing:
            raise StageError(f"not a compatible benchmark suite; missing: {missing}")
        if self.requested_stage != "report":
            if os.geteuid() != 0:
                raise StageError(
                    "run as root: ublk, mounts and /proc access are required"
                )
            if platform.machine() != "aarch64":
                raise StageError(
                    f"asdax currently needs an aarch64 host, got {platform.machine()}"
                )
            commands = [
                "make",
                "cargo",
                "uv",
                "curl",
                "fincore",
                "mke2fs",
                "tar",
                "gzip",
                "zstd",
            ]
            missing_commands = [
                command for command in commands if not shutil.which(command)
            ]
            if not Path("/usr/local/sbin/ublk").is_file():
                missing_commands.append("/usr/local/sbin/ublk")
            if missing_commands:
                raise StageError(
                    f"missing host commands: {', '.join(missing_commands)}"
                )
        usage = shutil.disk_usage(ROOT)
        self.log(
            f"stage={self.requested_stage} suite={self.suite} accel={self.accel} "
            f"free_disk={usage.free / 2**30:.1f} GiB"
        )
        self.log(f"results: {self.run_dir}")

    def select_trajectory(self) -> None:
        trace_dir = self.suite / "artifacts/osworld/traces/replays-arm"
        candidates = []
        for path in trace_dir.glob("*.replay.json"):
            data = json.loads(path.read_text(encoding="utf-8"))
            actions = data.get("trajectory")
            if isinstance(actions, list) and actions:
                delay = sum(float(item.get("delay_time") or 0) for item in actions)
                candidates.append((len(actions), path.name, delay, path))
        if not candidates:
            raise StageError(f"no usable OSWorld ARM trajectories in {trace_dir}")
        steps, _, delay, self.trajectory = min(candidates)
        self.trajectory_steps = steps
        self.log(
            f"selected {self.trajectory.name}: {steps} steps, recorded delays {delay:.1f}s"
        )
        if self.summary_enabled:
            self.save_configuration()

    def prepare_python(self) -> None:
        if not self.python.is_file():
            self.run_command("venv", ["uv", "venv", str(self.venv)])
        self.run_command(
            "python-deps",
            [
                "uv",
                "pip",
                "install",
                "--python",
                str(self.python),
                "-r",
                "benchmark/agent_replay/requirements.txt",
            ],
            cwd=self.suite,
        )

    def prepare_runtime(self) -> None:
        self.stage = "prepare"
        if not ASDAX.is_file():
            raise StageError(f"missing {ASDAX}; run --stage build first")
        if not self.python.is_file():
            raise StageError(f"missing {self.python}; run --stage build first")
        template_dir = self.template_image.parent
        required = ["meta.json", "memory.raw", "snapshot.vmstate", "rootfs.erofs"]
        missing = [name for name in required if not (template_dir / name).is_file()]
        if missing:
            raise StageError(
                f"template {self.template} is incomplete ({missing}); run --stage build first"
            )
        if self.trajectory is None:
            self.select_trajectory()
        if not self.trajectory.is_file():
            raise StageError(f"saved trajectory no longer exists: {self.trajectory}")

    def start_service(self, log_name: str = "serve.log") -> None:
        self.stage = "serve"
        if "OSWORLD_API_PORT" in os.environ:
            port = env_int("OSWORLD_API_PORT", 8000)
        else:
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
        self.api_url = f"http://127.0.0.1:{port}"
        serve_log = (self.log_dir / log_name).open("w", encoding="utf-8")
        env = os.environ.copy()
        env["RUST_LOG"] = "info"
        self.serve = subprocess.Popen(
            [
                str(ASDAX),
                "serve",
                "--listen",
                f"127.0.0.1:{port}",
                "--port-range",
                self.port_range,
            ],
            cwd=ROOT,
            env=env,
            stdout=serve_log,
            stderr=subprocess.STDOUT,
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if self.serve.poll() is not None:
                raise StageError(f"asdax serve exited; see {self.log_dir / log_name}")
            try:
                with opener.open(self.api_url + "/health", timeout=1) as response:
                    if response.status == 200:
                        self.log(f"serve ready: {self.api_url} (pid {self.serve.pid})")
                        return
            except OSError:
                time.sleep(0.2)
        raise StageError(
            f"asdax serve did not become healthy; see {self.log_dir / log_name}"
        )

    def runner_env(self) -> dict[str, str]:
        env = os.environ.copy()
        env.update(
            {
                "E2B_API_KEY": "local",
                "E2B_ACCESS_TOKEN": "dummy",
                "NO_PROXY": "localhost,127.0.0.1,::1",
                "no_proxy": "localhost,127.0.0.1,::1",
            }
        )
        return env

    def runner(self, name: str, arguments: list[str], check: bool = True) -> int:
        return self.run_command(
            name,
            [str(self.python), "-m", "benchmark.agent_replay.runner", *arguments],
            cwd=self.suite,
            env=self.runner_env(),
            check=check,
        )

    @staticmethod
    def load_results(directory: Path) -> list[tuple[Path, dict]]:
        return [
            (path, json.loads(path.read_text(encoding="utf-8")))
            for path in sorted(directory.rglob("replay-result.json"))
        ]

    def read_result(self, *, require_success: bool) -> None:
        results = self.load_results(self.replay_dir)
        if len(results) != 1:
            raise StageError(f"expected one replay-result.json, found {len(results)}")
        self.result_path, self.result = results[0]
        if require_success and not self.result.get("succeeded"):
            raise StageError(f"replay did not succeed; see {self.result_path}")

    def generate_report(self, directory: Path, prefix: str) -> None:
        self.stage = "report"
        if not self.python.is_file():
            raise StageError(f"missing {self.python}; run --stage build first")
        for name, module in (
            ("command-timing", "benchmark.agent_replay.report.command_timing"),
            ("envd-metrics", "benchmark.agent_replay.report.envd_metrics_csv"),
        ):
            self.run_command(
                f"{prefix}-{name}",
                [str(self.python), "-m", module, str(directory)],
                cwd=self.suite,
                env=self.runner_env(),
            )
        report_rc = self.runner(
            f"{prefix}-metrics-report",
            ["metrics-report", str(directory)],
            check=False,
        )
        self.report_rcs[prefix] = report_rc
        if prefix == "replay":
            self.report_rc = report_rc
        if report_rc or not (directory / "index.html").is_file():
            raise StageError(f"metrics HTML report was not generated for {directory}")

    def cleanup(self) -> None:
        if self.sampler:
            self.sampler.stop()
        if self.serve and self.serve.poll() is None:
            self.serve.terminate()
            try:
                self.serve.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.serve.kill()
                self.serve.wait(timeout=10)

    def host_summary(self, path: Path | None = None) -> dict:
        path = path or self.host_metrics
        if not path.is_file():
            return {"samples": 0}
        with path.open(encoding="utf-8", newline="") as stream:
            rows = list(csv.DictReader(stream))
        if not rows:
            return {"samples": 0}

        def series(name: str) -> list[int]:
            return [int(row.get(name) or 0) for row in rows]

        total = series("host_mem_total_kib")
        available = series("host_mem_available_kib")
        used = [max(0, whole - free) for whole, free in zip(total, available)]
        lower = series("pmem_lower_fincore_bytes")
        return {
            "samples": len(rows),
            "host_mem_used_first_kib": used[0],
            "host_mem_used_last_kib": used[-1],
            "host_mem_used_peak_kib": max(used),
            "host_mem_available_first_kib": available[0],
            "host_mem_available_last_kib": available[-1],
            "host_mem_available_min_kib": min(available),
            "host_cached_peak_kib": max(series("host_cached_kib")),
            "qemu_rss_peak_kib": max(series("qemu_rss_kib")),
            "qemu_pss_peak_kib": max(series("qemu_pss_kib")),
            "fincore_first_bytes": lower[0],
            "fincore_last_bytes": lower[-1],
            "fincore_peak_bytes": max(lower),
        }

    def pagecache_summary(self, path: Path | None = None) -> dict:
        path = path or self.pagecache_metrics
        if not path.is_file():
            return {}
        with path.open(encoding="utf-8", newline="") as stream:
            rows = list(csv.DictReader(stream))
        grouped = {}
        for kind in sorted({row["kind"] for row in rows}):
            selected = [row for row in rows if row["kind"] == kind]
            per_timestamp = {}
            for row in selected:
                per_timestamp[row["timestamp"]] = per_timestamp.get(
                    row["timestamp"], 0
                ) + int(row["fincore_bytes"])
            values = list(per_timestamp.values())
            grouped[kind] = {
                "samples": len(selected),
                "objects": len({row["path"] for row in selected}),
                "fincore_first_bytes": values[0],
                "fincore_last_bytes": values[-1],
                "fincore_peak_bytes": max(values),
            }
        return grouped

    def guest_summary(self, results: list[dict] | None = None) -> dict:
        documents = (
            results if results is not None else ([self.result] if self.result else [])
        )
        samples = [
            sample
            for document in documents
            for sample in document.get("envd_metrics") or []
        ]

        def values(name: str) -> list[int]:
            return [
                int(sample[name])
                for sample in samples
                if isinstance(sample.get(name), (int, float))
            ]

        def total_field(name: str) -> int | None:
            items = [
                document[name]
                for document in documents
                if isinstance(document.get(name), (int, float))
            ]
            return sum(items) if items else None

        def first_error(name: str) -> str | None:
            return next(
                (document[name] for document in documents if document.get(name)), None
            )

        used = values("mem_used")
        cache = values("mem_cache")
        total = values("mem_total")
        summary = {
            "tasks": len(documents),
            "tasks_with_periodic_samples": sum(
                any(
                    sample.get("kind") == "periodic"
                    for sample in document.get("envd_metrics") or []
                )
                for document in documents
            ),
            "samples": len(samples),
            "periodic_samples": sum(
                sample.get("kind") == "periodic" for sample in samples
            ),
            "periodic_ok": total_field("envd_metrics_periodic_ok"),
            "periodic_failed": total_field("envd_metrics_periodic_failed"),
            "periodic_error": first_error("envd_metrics_periodic_error"),
            "step_error": first_error("envd_metrics_step_error"),
            "mem_total_bytes": total[0] if total else None,
        }
        for name, items in (("mem_used", used), ("mem_cache", cache)):
            summary[f"{name}_first_bytes"] = items[0] if items else None
            summary[f"{name}_last_bytes"] = items[-1] if items else None
            summary[f"{name}_peak_bytes"] = max(items) if items else None
        return summary

    def batch_memory(self, batch: dict) -> dict:
        if not self.benchmark_host_metrics.is_file():
            return {"samples": 0}
        started = datetime.fromisoformat(batch["started_at"]).timestamp()
        completed = datetime.fromisoformat(batch["completed_at"]).timestamp()
        with self.benchmark_host_metrics.open(encoding="utf-8", newline="") as stream:
            rows = [
                row
                for row in csv.DictReader(stream)
                if started <= float(row["timestamp"]) <= completed
            ]
        if not rows:
            return {"samples": 0}

        def peak(name: str) -> int:
            return max(int(row.get(name) or 0) for row in rows)

        per_vm_pss = [
            int(row["qemu_pss_kib"]) / int(row["qemu_count"])
            for row in rows
            if int(row["qemu_count"]) > 0
        ]
        return {
            "samples": len(rows),
            "host_mem_used_peak_kib": max(
                int(row["host_mem_total_kib"]) - int(row["host_mem_available_kib"])
                for row in rows
            ),
            "qemu_count_peak": peak("qemu_count"),
            "qemu_rss_peak_kib": peak("qemu_rss_kib"),
            "qemu_pss_peak_kib": peak("qemu_pss_kib"),
            "qemu_pss_per_vm_peak_kib": max(per_vm_pss) if per_vm_pss else None,
            "pmem_lower_fincore_peak_bytes": peak("pmem_lower_fincore_bytes"),
            "pmem_upper_fincore_peak_bytes": peak("pmem_upper_fincore_bytes"),
            "ublk_memory_base_fincore_peak_bytes": peak(
                "ublk_memory_base_fincore_bytes"
            ),
            "ublk_memory_cow_fincore_peak_bytes": peak("ublk_memory_cow_fincore_bytes"),
        }

    def benchmark_summary(self) -> dict | None:
        result_pairs = self.load_results(self.bench_dir)
        if not result_pairs:
            return None
        documents = [document for _, document in result_pairs]
        batches = []
        for path in sorted(self.bench_dir.rglob("batch-summary.json")):
            batch = json.loads(path.read_text(encoding="utf-8"))
            batch_documents = [
                document for _, document in self.load_results(path.parent)
            ]
            batches.append(
                {
                    "ratio": int(path.parent.parent.name.split("-")[1]),
                    "repeat": int(path.parent.name.split("-")[1]),
                    "concurrency": batch.get("concurrency"),
                    "running_peak": (batch.get("running_slots") or {}).get(
                        "peak_active"
                    ),
                    "total": batch.get("total"),
                    "succeeded": batch.get("succeeded"),
                    "failed": batch.get("failed"),
                    "interrupted": batch.get("interrupted"),
                    "error": batch.get("error"),
                    "elapsed_sec": batch.get("elapsed_sec"),
                    "started_at": batch.get("started_at"),
                    "completed_at": batch.get("completed_at"),
                    "guest_metrics": self.guest_summary(batch_documents),
                    "memory": self.batch_memory(batch),
                }
            )
        return {
            "base_count": self.base_count,
            "ratios": self.ratios,
            "repeats": self.repeats,
            "total_multiplier": self.total_multiplier,
            "tasks": len(documents),
            "succeeded": sum(bool(document.get("succeeded")) for document in documents),
            "failed": sum(not document.get("succeeded") for document in documents),
            "commands": sum(document.get("commands") or 0 for document in documents),
            "guest_metrics": self.guest_summary(documents),
            "host_metrics": self.host_summary(self.benchmark_host_metrics),
            "pagecache_metrics": self.pagecache_summary(
                self.benchmark_pagecache_metrics
            ),
            "batches": batches,
        }

    def write_summary(self, exit_code: int) -> None:
        if self.result is None:
            paths = sorted(self.replay_dir.rglob("replay-result.json"))
            if len(paths) == 1:
                self.result_path = paths[0]
                self.result = json.loads(paths[0].read_text(encoding="utf-8"))
        steps = self.result.get("steps", []) if self.result else []
        replay = None
        if self.result:
            replay = {
                key: self.result.get(key)
                for key in (
                    "succeeded",
                    "replay_completed",
                    "cleanup_succeeded",
                    "sandbox_id",
                    "commands",
                    "succeeded_commands",
                    "failed_commands",
                    "elapsed_sec",
                    "sandbox_create_sec",
                    "first_command_to_last_command_sec",
                )
            }
            replay["timed_out_commands"] = sum(
                bool(step.get("timed_out")) for step in steps
            )
        guest_metrics = self.guest_summary()
        host_metrics = self.host_summary()
        pagecache_metrics = self.pagecache_summary()
        benchmark = self.benchmark_summary()
        data = {
            "schema_version": "1.0",
            "status": self.status,
            "requested_stage": self.requested_stage,
            "failed_stage": self.stage if self.status != "passed" else None,
            "error": self.error,
            "exit_code": exit_code,
            "started_at": self.started_at,
            "finished_at": now_iso(),
            "elapsed_sec": time.monotonic() - self.started_monotonic,
            "host": {"machine": platform.machine(), "accel": self.accel},
            "suite": str(self.suite),
            "image": self.image,
            "template": self.template,
            "template_parameters": {
                "mode": "pmem",
                "lower": "erofs",
                "upper_pmem": True,
                "memory": self.memory,
                "smp": self.smp,
                "disk": self.disk,
            },
            "api_url": self.api_url,
            "trajectory": str(self.trajectory) if self.trajectory else None,
            "trajectory_steps": self.trajectory_steps,
            "skip_delays": self.skip_delays,
            "request_timeout_sec": self.request_timeout,
            "command_timeout_sec": self.command_timeout,
            "guest_sample_interval_sec": self.guest_sample_interval,
            "host_sample_interval_sec": self.host_sample_interval,
            "replay_exit_code": self.replay_rc,
            "bench_exit_code": self.bench_rc,
            "report_exit_code": self.report_rc,
            "report_exit_codes": self.report_rcs,
            "replay": replay,
            "benchmark": benchmark,
            "guest_metrics": guest_metrics,
            "host_metrics": host_metrics,
            "pagecache_metrics": pagecache_metrics,
            "paths": {
                "run_dir": str(self.run_dir),
                "mock_dir": str(self.mock_dir),
                "replay_dir": str(self.replay_dir),
                "replay_result": str(self.result_path) if self.result_path else None,
                "html_report": str(self.replay_dir / "index.html"),
                "guest_metrics": str(self.replay_dir / "envd-metrics.csv"),
                "host_metrics": str(self.host_metrics),
                "pagecache_metrics": str(self.pagecache_metrics),
                "benchmark_dir": str(self.bench_dir),
                "benchmark_html_report": str(self.bench_dir / "index.html"),
                "benchmark_host_metrics": str(self.benchmark_host_metrics),
                "benchmark_pagecache_metrics": str(self.benchmark_pagecache_metrics),
                "benchmark_image_map": str(self.bench_image_map),
                "benchmark_serve_log": str(self.log_dir / "benchmark-serve.log"),
                "serve_log": str(self.log_dir / "serve.log"),
                "run_config": str(self.config_path),
                "stage_history": str(self.stage_history),
            },
        }
        self.summary_json.write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        lines = [
            "# OSWorld 轨迹回放与共享内存 summary",
            "",
            f"- 状态：**{self.status.upper()}**",
            f"- 请求阶段：`{self.requested_stage}`；结束位置：`{self.stage}`",
            f"- 总耗时：{data['elapsed_sec']:.1f} s",
            f"- 镜像：`{self.image}`",
            f"- 模板：`{self.template}`（pmem + EROFS + pmem upper，{self.accel}）",
            f"- 轨迹：`{self.trajectory}`（{self.trajectory_steps or '?'} 步）",
            f"- 跳过录制等待：{self.skip_delays}",
            "",
        ]
        if self.error:
            lines.extend([f"错误：{self.error}", ""])
        if replay:
            lines.extend(
                [
                    "## 回放结果",
                    "",
                    f"- succeeded：`{replay['succeeded']}`",
                    (
                        f"- 命令：{replay['commands']}，成功 {replay['succeeded_commands']}，"
                        f"非零/失败 {replay['failed_commands']}，超时 {replay['timed_out_commands']}"
                    ),
                    f"- 沙箱创建：{replay['sandbox_create_sec']} s",
                    f"- 首命令到末命令：{replay['first_command_to_last_command_sec']} s",
                    "",
                ]
            )

        def bytes_mib(value: int | None) -> str:
            return "n/a" if value is None else f"{value / 2**20:.1f}"

        def kib_mib(value: int | None) -> str:
            return "n/a" if value is None else f"{value / 1024:.1f}"

        if benchmark:
            lines.extend(
                [
                    "## 多轨迹并发",
                    "",
                    f"- 任务：{benchmark['tasks']}，成功 {benchmark['succeeded']}，失败 {benchmark['failed']}",
                    f"- base-count：{benchmark['base_count']}；ratios：{benchmark['ratios']}；repeats：{benchmark['repeats']}",
                    f"- Guest 样本：{benchmark['guest_metrics']['samples']}",
                    "",
                ]
            )
            for batch in benchmark["batches"]:
                memory = batch["memory"]
                lines.append(
                    f"- ratio={batch['ratio']} repeat={batch['repeat']} "
                    f"concurrency={batch['concurrency']} running_peak={batch['running_peak']}："
                    f"QEMU PSS 峰值 {kib_mib(memory.get('qemu_pss_peak_kib'))} MiB，"
                    f"每 VM PSS 峰值 {kib_mib(memory.get('qemu_pss_per_vm_peak_kib'))} MiB，"
                    f"pmem lower 峰值 {bytes_mib(memory.get('pmem_lower_fincore_peak_bytes'))} MiB"
                )
            lines.append("")

        pmem_upper = pagecache_metrics.get("pmem_upper", {})
        ublk_base = pagecache_metrics.get("ublk_memory_base", {})
        ublk_cow = pagecache_metrics.get("ublk_memory_cow", {})
        lines.extend(
            [
                "## 内存采样（MiB）",
                "",
                (
                    f"- Guest envd：{guest_metrics['samples']} 个样本；used "
                    f"{bytes_mib(guest_metrics['mem_used_first_bytes'])} → "
                    f"{bytes_mib(guest_metrics['mem_used_last_bytes'])}，峰值 "
                    f"{bytes_mib(guest_metrics['mem_used_peak_bytes'])}；cache 峰值 "
                    f"{bytes_mib(guest_metrics['mem_cache_peak_bytes'])}"
                ),
                (
                    f"- Host：used {kib_mib(host_metrics.get('host_mem_used_first_kib'))} → "
                    f"{kib_mib(host_metrics.get('host_mem_used_last_kib'))}，峰值 "
                    f"{kib_mib(host_metrics.get('host_mem_used_peak_kib'))}；Cached 峰值 "
                    f"{kib_mib(host_metrics.get('host_cached_peak_kib'))}"
                ),
                (
                    f"- QEMU：RSS 峰值 {kib_mib(host_metrics.get('qemu_rss_peak_kib'))}；"
                    f"PSS 峰值 {kib_mib(host_metrics.get('qemu_pss_peak_kib'))}"
                ),
                (
                    f"- pmem lower fincore 峰值：{bytes_mib(host_metrics.get('fincore_peak_bytes'))}；"
                    f"pmem upper：{bytes_mib(pmem_upper.get('fincore_peak_bytes'))}"
                ),
                (
                    f"- ublk memory base fincore 峰值：{bytes_mib(ublk_base.get('fincore_peak_bytes'))}；"
                    f"memory COW：{bytes_mib(ublk_cow.get('fincore_peak_bytes'))}"
                ),
                "",
            ]
        )
        if guest_metrics.get("periodic_error"):
            lines.extend([f"Guest 周期采样错误：{guest_metrics['periodic_error']}", ""])
        lines.extend(
            [
                "## 产物",
                "",
                f"- HTML 报告：`{self.replay_dir / 'index.html'}`",
                f"- 逐命令 CSV：`{self.replay_dir / 'command-timing.csv'}`",
                f"- guest envd 采样：`{self.replay_dir / 'envd-metrics.csv'}`",
                f"- 宿主机/QEMU 采样：`{self.host_metrics}`",
                f"- pmem/ublk pagecache 采样：`{self.pagecache_metrics}`",
                f"- 服务日志：`{self.log_dir / 'serve.log'}`",
                f"- 机器可读汇总：`{self.summary_json}`",
                "",
                "注意：非零命令退出不必然意味着回放失败，以 replay-result.json 顶层 succeeded 为准。",
            ]
        )
        if benchmark:
            lines.extend(
                [
                    "",
                    f"- 多轨迹 HTML：`{self.bench_dir / 'index.html'}`",
                    f"- 多轨迹 host/QEMU：`{self.benchmark_host_metrics}`",
                    f"- 多轨迹 pagecache：`{self.benchmark_pagecache_metrics}`",
                ]
            )
        if self.accel == "tcg":
            lines.append("TCG 结果只用于功能验证，不能作为性能结论。")
        self.summary_md.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def build_stage(self) -> None:
        self.run_command("build", ["make", "-C", str(ROOT), "artifacts", "release"])
        self.run_command(
            "template",
            [
                str(ASDAX),
                "template",
                "build",
                "--image",
                self.image,
                "--name",
                self.template,
                "--mode",
                "pmem",
                "--lower",
                "erofs",
                "--upper-pmem",
                "--memory",
                self.memory,
                "--smp",
                str(self.smp),
                "--disk",
                self.disk,
                "--accel",
                self.accel,
                "--force",
            ],
        )
        self.prepare_python()
        if self.trajectory is None:
            self.select_trajectory()

    def service_check(self, log_name: str = "check") -> None:
        self.runner(
            log_name,
            ["check", "--api-url", self.api_url, "--template", self.template],
        )

    def mock_stage(self) -> None:
        self.prepare_runtime()
        if self.mock_dir.exists() and any(self.mock_dir.iterdir()):
            raise StageError(f"mock output is not empty: {self.mock_dir}")
        self.start_service()
        self.service_check()
        arguments = [
            "run",
            "--mode",
            "continuous",
            "--trajectory",
            str(self.trajectory),
            "--template",
            self.template,
            "--mock",
            "--event-loop",
            "asyncio",
            "--no-observability",
            "--output-dir",
            str(self.mock_dir),
        ]
        if self.skip_delays:
            arguments.append("--skip-delays")
        self.runner("mock", arguments)

    def validate_sampling(
        self,
        documents: list[dict],
        host_path: Path,
        pagecache_path: Path,
    ) -> None:
        guest_metrics = self.guest_summary(documents)
        if guest_metrics["tasks_with_periodic_samples"] != len(documents):
            raise StageError(
                "periodic guest memory samples are missing for "
                f"{len(documents) - guest_metrics['tasks_with_periodic_samples']} task(s); "
                f"error={guest_metrics.get('periodic_error')}"
            )
        if not self.host_summary(host_path)["samples"]:
            raise StageError(
                "execution succeeded but no host memory samples were collected"
            )
        pagecache_metrics = self.pagecache_summary(pagecache_path)
        required = {"pmem_lower", "pmem_upper", "ublk_memory_base", "ublk_memory_cow"}
        missing = sorted(required - pagecache_metrics.keys())
        if missing:
            raise StageError(
                f"execution succeeded but pagecache samples are missing: {missing}"
            )

    def replay_stage(self) -> None:
        self.prepare_runtime()
        if self.replay_dir.exists() and any(self.replay_dir.iterdir()):
            raise StageError(f"replay output is not empty: {self.replay_dir}")
        self.start_service()
        self.service_check()
        fd = os.open(self.template_image, os.O_RDONLY)
        try:
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        finally:
            os.close(fd)
        self.sampler = HostSampler(
            self.template_image,
            self.host_metrics,
            self.pagecache_metrics,
            ROOT / "build/state/sandboxes",
            self.host_sample_interval,
        )
        self.sampler.start()
        arguments = [
            "run",
            "--mode",
            "continuous",
            "--trajectory",
            str(self.trajectory),
            "--template",
            self.template,
            "--api-url",
            self.api_url,
            "--request-timeout-sec",
            str(self.request_timeout),
            "--command-timeout-sec",
            str(self.command_timeout),
            "--no-observability",
            "--sandbox-metrics",
            "--metrics-interval-sec",
            str(self.guest_sample_interval),
            "--output-dir",
            str(self.replay_dir),
        ]
        if self.skip_delays:
            arguments.append("--skip-delays")
        self.replay_rc = self.runner("replay", arguments, check=False)
        if self.sampler:
            self.sampler.stop()
            self.sampler = None
        self.read_result(require_success=False)
        if self.replay_rc:
            raise StageError(f"replay exited with status {self.replay_rc}")
        if not self.result.get("succeeded"):
            raise StageError(f"replay did not succeed; see {self.result_path}")
        self.validate_sampling([self.result], self.host_metrics, self.pagecache_metrics)

    def bench_stage(self) -> None:
        self.prepare_runtime()
        if self.bench_dir.exists() and any(self.bench_dir.iterdir()):
            raise StageError(f"benchmark output is not empty: {self.bench_dir}")
        self.save_configuration()
        source_map = self.suite / "artifacts/osworld/traces/image-map.json"
        image_map = json.loads(source_map.read_text(encoding="utf-8"))
        if not isinstance(image_map, dict) or not image_map:
            raise StageError(f"empty or invalid OSWorld image map: {source_map}")
        self.bench_image_map.write_text(
            json.dumps({name: self.template for name in image_map}, indent=2) + "\n",
            encoding="utf-8",
        )
        self.start_service("benchmark-serve.log")
        self.service_check("benchmark-check")
        fd = os.open(self.template_image, os.O_RDONLY)
        try:
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        finally:
            os.close(fd)
        self.sampler = HostSampler(
            self.template_image,
            self.benchmark_host_metrics,
            self.benchmark_pagecache_metrics,
            ROOT / "build/state/sandboxes",
            self.host_sample_interval,
        )
        self.sampler.start()
        arguments = [
            "bench",
            "--mode",
            "continuous",
            "--trajectory-dir",
            str(self.suite / "artifacts/osworld/traces"),
            "--image-map",
            str(self.bench_image_map),
            "--api-url",
            self.api_url,
            "--request-timeout-sec",
            str(self.request_timeout),
            "--command-timeout-sec",
            str(self.command_timeout),
            "--no-observability",
            "--sandbox-metrics",
            "--metrics-interval-sec",
            str(self.guest_sample_interval),
            "--base-count",
            str(self.base_count),
            "--ratios",
            ",".join(str(ratio) for ratio in self.ratios),
            "--repeats",
            str(self.repeats),
            "--total-multiplier",
            str(self.total_multiplier),
            "--output-dir",
            str(self.bench_dir),
        ]
        if self.skip_delays:
            arguments.append("--skip-delays")
        self.bench_rc = self.runner("bench", arguments, check=False)
        if self.sampler:
            self.sampler.stop()
            self.sampler = None
        result_pairs = self.load_results(self.bench_dir)
        if not result_pairs:
            raise StageError("benchmark produced no replay-result.json")
        if self.bench_rc:
            raise StageError(f"benchmark exited with status {self.bench_rc}")
        failed = [
            str(path)
            for path, document in result_pairs
            if not document.get("succeeded")
        ]
        if failed:
            raise StageError(f"benchmark has failed tasks: {failed}")
        self.validate_sampling(
            [document for _, document in result_pairs],
            self.benchmark_host_metrics,
            self.benchmark_pagecache_metrics,
        )

    def report_stage(self) -> None:
        found = False
        failed = []
        if self.load_results(self.replay_dir):
            found = True
            self.read_result(require_success=False)
            self.generate_report(self.replay_dir, "replay")
            if not self.result.get("succeeded"):
                failed.append(f"single replay failed: {self.result_path}")
        bench_results = self.load_results(self.bench_dir)
        if bench_results:
            found = True
            self.generate_report(self.bench_dir, "benchmark")
            failed.extend(
                f"benchmark task failed: {path}"
                for path, document in bench_results
                if not document.get("succeeded")
            )
        if not found:
            raise StageError("no replay-result.json found under replay/ or benchmark/")
        if failed:
            raise StageError("; ".join(failed))

    def record_stage(self, exit_code: int) -> None:
        record = {
            "requested_stage": self.requested_stage,
            "status": self.status,
            "finished_stage": self.stage,
            "error": self.error,
            "exit_code": exit_code,
            "started_at": self.started_at,
            "finished_at": now_iso(),
            "elapsed_sec": time.monotonic() - self.started_monotonic,
            "replay_exit_code": self.replay_rc,
            "bench_exit_code": self.bench_rc,
            "report_exit_code": self.report_rc,
            "report_exit_codes": self.report_rcs,
        }
        with self.stage_history.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(record, ensure_ascii=False) + "\n")

    def run(self) -> int:
        exit_code = 1
        try:
            self.preflight()
            if self.requested_stage == "all":
                self.build_stage()
                self.mock_stage()
                replay_error = None
                report_error = None
                try:
                    self.replay_stage()
                except Exception as error:  # noqa: BLE001 - report is best-effort here
                    replay_error = error
                if list(self.replay_dir.rglob("replay-result.json")):
                    try:
                        self.report_stage()
                    except Exception as error:  # noqa: BLE001 - preserve the replay error
                        report_error = error
                if replay_error:
                    if report_error:
                        self.log(f"report also failed: {report_error}")
                    raise replay_error
                if report_error:
                    raise report_error
            elif self.requested_stage == "build":
                self.build_stage()
            elif self.requested_stage == "mock":
                self.mock_stage()
            elif self.requested_stage == "replay":
                self.replay_stage()
            elif self.requested_stage == "bench":
                self.bench_stage()
            elif self.requested_stage == "report":
                self.report_stage()
            self.status = "passed"
            self.stage = "done"
            exit_code = 0
        except KeyboardInterrupt:
            self.status = "cancelled"
            self.error = "interrupted"
            exit_code = 130
        except Exception as error:  # noqa: BLE001 - every failure must produce a summary
            self.status = "failed"
            self.error = str(error)
            self.log(self.error)
        finally:
            self.cleanup()
            if self.summary_enabled:
                self.record_stage(exit_code)
                self.write_summary(exit_code)
                self.log(f"{self.status.upper()}: {self.summary_md}")
        return exit_code


def main() -> int:
    parser = argparse.ArgumentParser(
        description="OSWorld single/multi-trace replay and shared-memory reporting."
    )
    parser.add_argument(
        "suite", type=Path, help="agent-workload-benchmark-suite checkout"
    )
    parser.add_argument("image", help="aarch64 OSWorld OCI/Docker image reference")
    parser.add_argument(
        "--stage",
        choices=("all", "check", "build", "mock", "replay", "bench", "report"),
        default="all",
        help="stage to execute (default: all); see the module docstring for staged usage",
    )
    parser.add_argument(
        "--base-count",
        type=positive_int,
        help="bench slots per ratio (default: OSWORLD_BASE_COUNT or 2)",
    )
    parser.add_argument(
        "--ratios",
        help="bench oversubscription ratios, e.g. 1,2,4 (default: OSWORLD_RATIOS or 1,2)",
    )
    parser.add_argument(
        "--repeats",
        type=positive_int,
        help="bench repeats per ratio (default: OSWORLD_REPEATS or 1)",
    )
    parser.add_argument(
        "--total-multiplier",
        type=positive_int,
        help="bench tasks per concurrency slot (default: OSWORLD_TOTAL_MULTIPLIER or 1)",
    )
    parser.add_argument(
        "-o",
        "--output-dir",
        type=Path,
        help="result directory; reuse one directory across stages (all requires an empty directory)",
    )
    args = parser.parse_args()
    return Smoke(args).run()


if __name__ == "__main__":
    sys.exit(main())
