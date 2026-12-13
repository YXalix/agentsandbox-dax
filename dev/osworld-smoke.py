#!/usr/bin/env python3
"""OSWorld 单条轨迹：前置检查、构建、mock、真实回放、报告与 summary。

只依赖 Python 标准库；suite 的运行依赖由 uv 安装到
build/osworld-smoke/venv。必须在 agentsandbox-dax 仓库中运行本脚本，但不要求
当前目录是仓库根目录。镜像由 asdax/regctl 直接拉取，不使用 Docker。

环境前提
========
* Linux aarch64；check/build/mock/replay/all 需要 root（ublk、挂载、/proc）。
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

等价于 --stage all，依次执行 check -> build -> mock -> replay -> report。
默认写入 build/osworld-smoke/runs/<时间戳>-<pid>/；完整执行要求输出目录为空。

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
* replay：启动独立服务和宿主 fincore/QEMU RSS 采样，执行真实单条回放并读取
  replay-result.json，随后停止服务。可不经 mock，但必须有 build 产物。
* report：离线重建 command-timing.csv、envd-metrics.csv 和 index.html，并汇总
  已有 replay-result.json。replay 失败后也可尝试对已写出的结果执行 report。

mock/replay 默认随机选择空闲 API 端口，服务仅监听 127.0.0.1，并在阶段结束或
失败时清理。模板不会在阶段结束时删除，因此后续阶段和复跑无需重复拉镜像；
显式重跑 build 才会 --force 重建模板。默认加 --skip-delays，保留录制等待时设
OSWORLD_KEEP_DELAYS=1。重复执行 mock/replay 要求对应子目录仍为空；如需重跑，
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
replay/envd-metrics.csv         envd 内存原始序列
replay/index.html               自包含指标报告（report 阶段生成）
host-metrics.csv                replay 期间的 fincore/QEMU RSS 两秒采样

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


class StageError(RuntimeError):
    pass


class HostSampler:
    def __init__(self, image: Path, output: Path):
        self.image = image
        self.output = output
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self.output.write_text(
            "timestamp,wall_ts,fincore_bytes,qemu_rss_kib,qemu_count\n",
            encoding="utf-8",
        )
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        if self.thread.is_alive():
            self.thread.join(timeout=10)

    def _run(self) -> None:
        with self.output.open("a", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream)
            while not self.stop_event.is_set():
                writer.writerow(
                    [
                        time.time(),
                        now_iso(),
                        self._fincore_bytes(),
                        self._qemu_rss_kib(),
                        len(self._qemu_pids()),
                    ]
                )
                stream.flush()
                self.stop_event.wait(2)

    def _fincore_bytes(self) -> int:
        result = subprocess.run(
            ["fincore", "-n", "-b", str(self.image)],
            capture_output=True,
            text=True,
            check=False,
        )
        for line in result.stdout.splitlines():
            fields = line.split()
            if fields and fields[0].isdigit():
                return int(fields[0])
        return 0

    def _qemu_pids(self) -> list[int]:
        pids = []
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
                pids.append(int(entry.name))
        return pids

    def _qemu_rss_kib(self) -> int:
        total = 0
        for pid in self._qemu_pids():
            try:
                for line in Path(f"/proc/{pid}/smaps_rollup").read_text().splitlines():
                    if line.startswith("Rss:"):
                        total += int(line.split()[1])
                        break
            except OSError:
                pass
        return total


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
        self.skip_delays = os.environ.get("OSWORLD_KEEP_DELAYS") != "1"
        self.started_at = now_iso()
        self.started_monotonic = time.monotonic()
        self.stage = "preflight"
        self.status = "running"
        self.error = None
        self.replay_rc = None
        self.report_rc = None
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
        self.log_dir = self.run_dir / "logs"
        self.summary_json = self.run_dir / "summary.json"
        self.summary_md = self.run_dir / "summary.md"
        self.config_path = self.run_dir / "run-config.json"
        self.stage_history = self.run_dir / "stages.jsonl"
        self.host_metrics = self.run_dir / "host-metrics.csv"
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
                "report needs the --output-dir of a previous check/build/replay stage"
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
            keys = [
                key for key in current if key not in {"trajectory", "trajectory_steps"}
            ]
            mismatches = {
                key: {"saved": saved.get(key), "current": current[key]}
                for key in keys
                if saved.get(key) != current[key]
            }
            if mismatches:
                raise StageError(f"staged run configuration mismatch: {mismatches}")
            if saved.get("trajectory"):
                self.trajectory = Path(saved["trajectory"])
                self.trajectory_steps = saved.get("trajectory_steps")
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

    def start_service(self) -> None:
        self.stage = "serve"
        if "OSWORLD_API_PORT" in os.environ:
            port = env_int("OSWORLD_API_PORT", 8000)
        else:
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
        self.api_url = f"http://127.0.0.1:{port}"
        serve_log = (self.log_dir / "serve.log").open("w", encoding="utf-8")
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
                raise StageError(
                    f"asdax serve exited; see {self.log_dir / 'serve.log'}"
                )
            try:
                with opener.open(self.api_url + "/health", timeout=1) as response:
                    if response.status == 200:
                        self.log(f"serve ready: {self.api_url} (pid {self.serve.pid})")
                        return
            except OSError:
                time.sleep(0.2)
        raise StageError(
            f"asdax serve did not become healthy; see {self.log_dir / 'serve.log'}"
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

    def read_result(self, *, require_success: bool) -> None:
        paths = sorted(self.replay_dir.rglob("replay-result.json"))
        if len(paths) != 1:
            raise StageError(f"expected one replay-result.json, found {len(paths)}")
        self.result_path = paths[0]
        self.result = json.loads(paths[0].read_text(encoding="utf-8"))
        if require_success and not self.result.get("succeeded"):
            raise StageError(f"replay did not succeed; see {paths[0]}")

    def generate_report(self) -> None:
        self.stage = "report"
        if not self.python.is_file():
            raise StageError(f"missing {self.python}; run --stage build first")
        for name, module in (
            ("command-timing", "benchmark.agent_replay.report.command_timing"),
            ("envd-metrics", "benchmark.agent_replay.report.envd_metrics_csv"),
        ):
            self.run_command(
                name,
                [str(self.python), "-m", module, str(self.replay_dir)],
                cwd=self.suite,
                env=self.runner_env(),
            )
        self.report_rc = self.runner(
            "metrics-report", ["metrics-report", str(self.replay_dir)], check=False
        )
        if self.report_rc or not (self.replay_dir / "index.html").is_file():
            raise StageError("metrics HTML report was not generated")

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

    def host_summary(self) -> dict:
        if not self.host_metrics.is_file():
            return {"samples": 0}
        with self.host_metrics.open(encoding="utf-8", newline="") as stream:
            rows = list(csv.DictReader(stream))
        if not rows:
            return {"samples": 0}
        fincore = [int(row["fincore_bytes"]) for row in rows]
        rss = [int(row["qemu_rss_kib"]) for row in rows]
        return {
            "samples": len(rows),
            "fincore_first_bytes": fincore[0],
            "fincore_last_bytes": fincore[-1],
            "fincore_peak_bytes": max(fincore),
            "qemu_rss_peak_kib": max(rss),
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
            "replay_exit_code": self.replay_rc,
            "report_exit_code": self.report_rc,
            "replay": replay,
            "host_metrics": self.host_summary(),
            "paths": {
                "run_dir": str(self.run_dir),
                "mock_dir": str(self.mock_dir),
                "replay_dir": str(self.replay_dir),
                "replay_result": str(self.result_path) if self.result_path else None,
                "html_report": str(self.replay_dir / "index.html"),
                "host_metrics": str(self.host_metrics),
                "serve_log": str(self.log_dir / "serve.log"),
                "run_config": str(self.config_path),
                "stage_history": str(self.stage_history),
            },
        }
        self.summary_json.write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        lines = [
            "# OSWorld 单条轨迹冒烟 summary",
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
        lines.extend(
            [
                "## 产物",
                "",
                f"- HTML 报告：`{self.replay_dir / 'index.html'}`",
                f"- 逐命令 CSV：`{self.replay_dir / 'command-timing.csv'}`",
                f"- envd CSV：`{self.replay_dir / 'envd-metrics.csv'}`",
                f"- 宿主采样：`{self.host_metrics}`",
                f"- 服务日志：`{self.log_dir / 'serve.log'}`",
                f"- 机器可读汇总：`{self.summary_json}`",
                "",
                "注意：非零命令退出不必然意味着回放失败，以 replay-result.json 顶层 succeeded 为准。",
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

    def service_check(self) -> None:
        self.runner(
            "check",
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
        self.sampler = HostSampler(self.template_image, self.host_metrics)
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
            "--output-dir",
            str(self.replay_dir),
        ]
        if self.skip_delays:
            arguments.append("--skip-delays")
        self.replay_rc = self.runner("replay", arguments, check=False)
        self.read_result(require_success=False)
        if self.replay_rc:
            raise StageError(f"replay exited with status {self.replay_rc}")
        if not self.result.get("succeeded"):
            raise StageError(f"replay did not succeed; see {self.result_path}")

    def report_stage(self) -> None:
        self.read_result(require_success=False)
        self.generate_report()
        if not self.result.get("succeeded"):
            raise StageError(
                f"replay did not succeed; report was generated from {self.result_path}"
            )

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
            "report_exit_code": self.report_rc,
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
        description="One-command OSWorld single-trace check, mock, replay and summary."
    )
    parser.add_argument(
        "suite", type=Path, help="agent-workload-benchmark-suite checkout"
    )
    parser.add_argument("image", help="aarch64 OSWorld OCI/Docker image reference")
    parser.add_argument(
        "--stage",
        choices=("all", "check", "build", "mock", "replay", "report"),
        default="all",
        help="stage to execute (default: all); see the module docstring for staged usage",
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
