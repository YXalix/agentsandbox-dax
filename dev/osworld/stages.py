"""The stages themselves: check/build/mock/replay/bench/ab.

StageMixin drives the suite runner (a subprocess using the suite
venv) against an asdax serve it starts and stops, samples the host
while a replay or bench runs, and validates that the sampling came
back complete before a stage may pass.  The template build/reuse
policy (template_status) keeps ab from rebuilding compatible
templates.  Report-side helpers are reached through self; Smoke
composes this mixin together with ReportMixin.
"""
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from .common import (
    ASDAX,
    DEFAULT_TEMPLATES,
    ROOT,
    TRAJECTORY_POOL_KEYS,
    StageError,
    env_int,
    parse_size_bytes,
    prepare_failure,
    trajectory_pools,
)
from .agent_sampler import AgentSampler
from .sampler import HostSampler
from lab.arch import arch as guest_arch


class StageMixin:
    """Stage half of Smoke (see smoke.Smoke for the composition)."""

    def configuration(self) -> dict:
        return {
            "suite": str(self.suite),
            "traces_dir": str(self.traces_dir),
            "image": self.image,
            "mode": self.mode,
            "template": self.template,
            "lower": self.lower_fs,
            "upper_pmem": self.mode == "pmem",
            "backing_pmem": self.mode == "daxfs",
            "accel": self.accel,
            "guest_arch": guest_arch().name,
            "memory": self.memory,
            "smp": self.smp,
            "disk": self.disk,
            "customize": str(self.customize) if self.customize else None,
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
        if self.is_ab_report_root():
            saved = json.loads(
                (self.run_dir / self.ab_modes[0] / "run-config.json").read_text(
                    encoding="utf-8"
                )
            )
            self.base_count = saved.get("base_count", self.base_count)
            self.ratios = saved.get("ratios", self.ratios)
            self.repeats = saved.get("repeats", self.repeats)
            self.total_multiplier = saved.get(
                "total_multiplier", self.total_multiplier
            )
            self.log_dir.mkdir(parents=True, exist_ok=True)
            self.summary_enabled = True
            return
        if self.requested_stage == "ab":
            if nonempty and not self.ab_config_path.is_file():
                staged_modes = {
                    entry.name: entry
                    for entry in self.run_dir.iterdir()
                    if entry.is_dir() and entry.name != "logs"
                }
                if not staged_modes or not set(staged_modes).issubset(self.ab_modes):
                    raise StageError(
                        f"output directory is not an empty or compatible ab run: {self.run_dir}"
                    )
                for staged_mode, staged_dir in staged_modes.items():
                    staged_cfg = staged_dir / "run-config.json"
                    if not staged_cfg.is_file() or json.loads(
                        staged_cfg.read_text(encoding="utf-8")
                    ).get("mode") != staged_mode:
                        raise StageError(
                            f"staged directory {staged_dir} has no compatible run-config.json"
                        )
            if self.ab_config_path.is_file():
                saved_ab = json.loads(
                    self.ab_config_path.read_text(encoding="utf-8")
                )
                expected = {
                    "ab_modes": list(self.ab_modes),
                    "suite": str(self.suite),
                    "image": self.image,
                    "memory": self.memory,
                    "smp": self.smp,
                    "disk": self.disk,
                    "accel": self.accel,
                    "customize": str(self.customize) if self.customize else None,
                }
                mismatches = {
                    key: {"saved": saved_ab.get(key), "current": value}
                    for key, value in expected.items()
                    if key in saved_ab and saved_ab[key] != value
                }
                if mismatches:
                    raise StageError(f"ab configuration mismatch: {mismatches}")
            self.log_dir.mkdir(parents=True, exist_ok=True)
            self.summary_enabled = True
            return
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
            if saved.get("trajectory"):
                self.trajectory = Path(saved["trajectory"])
                self.trajectory_steps = saved.get("trajectory_steps")
            if mismatches:
                raise StageError(f"staged run configuration mismatch: {mismatches}")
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
            self.traces_dir / "dataset.yaml",
        ]
        missing = [str(path) for path in required_files if not path.is_file()]
        if missing:
            raise StageError(f"not a compatible benchmark suite; missing: {missing}")
        if self.customize and not self.customize.is_file():
            raise StageError(f"customize script not found: {self.customize}")
        if self.requested_stage != "report":
            if os.geteuid() != 0:
                raise StageError(
                    "run as root: ublk, mounts and /proc access are required"
                )
            info = guest_arch()
            if info.kvm_only and not os.access("/dev/kvm", os.R_OK | os.W_OK):
                raise StageError(
                    f"{info.name} guests only run under KVM and /dev/kvm is "
                    "unusable; fix the host or set ASDAX_GUEST_ARCH=aarch64"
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
            if missing_commands:
                raise StageError(
                    f"missing host commands: {', '.join(missing_commands)}"
                )
        usage = shutil.disk_usage(ROOT)
        self.log(
            f"stage={self.requested_stage} suite={self.suite} mode={self.mode} "
            f"accel={self.accel} free_disk={usage.free / 2**30:.1f} GiB"
        )
        self.log(f"results: {self.run_dir}")

    def select_trajectory(self) -> None:
        pools = trajectory_pools(self.traces_dir)
        key = TRAJECTORY_POOL_KEYS[guest_arch().name]
        pool = pools.get(key)
        if not pool:
            raise StageError(
                f"{self.traces_dir / 'dataset.yaml'} has no trajectory pool "
                f"for {key!r} (has: {', '.join(sorted(pools))})"
            )
        trace_dir = self.traces_dir / pool
        candidates = []
        for path in trace_dir.glob("*.replay.json"):
            data = json.loads(path.read_text(encoding="utf-8"))
            actions = data.get("trajectory")
            if isinstance(actions, list) and actions:
                delay = sum(float(item.get("delay_time") or 0) for item in actions)
                candidates.append((len(actions), path.name, delay, path))
        if not candidates:
            raise StageError(
                f"no usable OSWorld {guest_arch().name} trajectories in {trace_dir}"
            )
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
        template_dir = self.template_dir
        required = ["meta.json", "memory.raw", "snapshot.vmstate"]
        if self.mode == "daxfs":
            required.extend(["region.raw", "backing.img"])
        else:
            required.append(self.template_image.name)
        missing = [name for name in required if not (template_dir / name).is_file()]
        if missing:
            raise StageError(
                f"template {self.template} is incomplete ({missing}); run --stage build first"
            )
        meta = json.loads((template_dir / "meta.json").read_text(encoding="utf-8"))
        if meta.get("mode") != self.mode:
            raise StageError(
                f"template {self.template} uses mode {meta.get('mode')}, expected {self.mode}"
            )
        if self.mode == "daxfs" and not meta.get("backing_pmem"):
            raise StageError(
                f"daxfs template {self.template} was not built with --backing-pmem"
            )
        if self.trajectory is None:
            self.select_trajectory()
        if not self.trajectory.is_file():
            pool = trajectory_pools(self.traces_dir)[
                TRAJECTORY_POOL_KEYS[guest_arch().name]
            ]
            local = self.traces_dir / pool / self.trajectory.name
            if not local.is_file():
                raise StageError(f"saved trajectory no longer exists: {self.trajectory}")
            self.trajectory = local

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

    def observed_runner_arguments(self) -> list[str]:
        arguments = [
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
        ]
        if self.skip_delays:
            arguments.append("--skip-delays")
        return arguments

    def read_result(self, *, require_success: bool) -> None:
        results = self.load_results(self.replay_dir)
        if len(results) != 1:
            raise StageError(f"expected one replay-result.json, found {len(results)}")
        self.result_path, self.result = results[0]
        if require_success and not self.result.get("succeeded"):
            raise StageError(f"replay did not succeed; see {self.result_path}")

    def start_host_sampler(self, host_output: Path, pagecache_output: Path) -> None:
        with self.template_image.open("rb") as image:
            os.posix_fadvise(image.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
        self.sampler = HostSampler(
            self.template_image,
            host_output,
            pagecache_output,
            ROOT / "build/state/sandboxes",
            self.host_sample_interval,
            self.mode,
            self.serve.pid,
        )
        self.sampler.start()

    def stop_host_sampler(self) -> None:
        if self.sampler:
            self.sampler.stop()
            self.sampler = None

    def start_agent_sampler(self, output: Path) -> None:
        """Guest /proc tables through the agent relay, in parallel to envd.

        Purely additive: the sampler never fails a stage, it only widens what
        a run records (and proves the vsock agent path works under replay).
        """
        if not self.agent_sample:
            self.log("agent guest sampling disabled (OSWORLD_AGENT_SAMPLE=0)")
            return
        self.agent_sampler = AgentSampler(
            self.api_url,
            output,
            self.serve.pid,
            self.guest_sample_interval,
        )
        self.agent_sampler.start()
        self.log(
            f"agent guest sampling -> {output.name} every {self.guest_sample_interval}s"
        )

    def stop_agent_sampler(self) -> None:
        if self.agent_sampler:
            sampler, self.agent_sampler = self.agent_sampler, None
            sampler.stop()
            outcome = sampler.summary()
            self.log(
                "agent guest samples: ok={samples} failed={failed}".format(**outcome)
            )
            if outcome["first_error"]:
                self.log(f"agent guest sampling first error: {outcome['first_error']}")

    def cleanup(self) -> None:
        self.stop_agent_sampler()
        self.stop_host_sampler()
        if self.serve and self.serve.poll() is None:
            self.serve.terminate()
            try:
                self.serve.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.serve.kill()
                self.serve.wait(timeout=10)

    def build_stage(self) -> None:
        self.run_command("build", ["make", "-C", str(ROOT), "artifacts", "release"])
        command = [
            str(ASDAX),
            "template",
            "build",
            "--image",
            self.image,
            "--name",
            self.template,
            "--mode",
            self.mode,
            "--lower",
            self.lower_fs,
            "--memory",
            self.memory,
            "--smp",
            str(self.smp),
            "--disk",
            self.disk,
            "--accel",
            self.accel,
            "--force",
        ]
        if self.customize:
            command.extend(["--customize", str(self.customize)])
        if self.mode == "pmem":
            command.append("--upper-pmem")
        if self.mode == "daxfs":
            command.append("--backing-pmem")
        self.run_command("template", command)
        self.prepare_python()
        if self.trajectory is None:
            self.select_trajectory()

    def service_check(self, log_name: str = "check") -> None:
        self.runner(
            log_name,
            ["check", "--api-url", self.api_url, "--template", self.template],
        )

    def prepare_stage_output(
        self, directory: Path, label: str, artifacts: tuple[Path, ...] = ()
    ) -> None:
        if self.args.force:
            for path in (directory, *artifacts):
                if path.is_dir() and not path.is_symlink():
                    self.log(f"--force: removing {path}")
                    shutil.rmtree(path)
                elif path.exists() or path.is_symlink():
                    self.log(f"--force: removing {path}")
                    path.unlink()
        if directory.exists() and any(directory.iterdir()):
            raise StageError(f"{label} output is not empty: {directory}")

    def mock_stage(self) -> None:
        self.prepare_runtime()
        self.prepare_stage_output(self.mock_dir, "mock")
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
        host_metrics = self.host_summary(host_path)
        if not host_metrics["samples"]:
            raise StageError(
                "execution succeeded but no host memory samples were collected"
            )
        required_peaks = {
            "pmem": (
                "qemu_ram_pss_peak_kib",
                "qemu_pmem_lower_rss_peak_kib",
                "qemu_pmem_upper_rss_peak_kib",
            ),
            "ublk": ("qemu_ram_pss_peak_kib",),
            "daxfs": (
                "qemu_ram_pss_peak_kib",
                "qemu_pmem_lower_rss_peak_kib",
                "qemu_pmem_backing_rss_peak_kib",
            ),
        }[self.mode]
        missing_peaks = [name for name in required_peaks if not host_metrics.get(name)]
        if missing_peaks:
            raise StageError(
                "execution succeeded but QEMU VMA memory samples are missing: "
                + ", ".join(missing_peaks)
            )
        pagecache_metrics = self.pagecache_summary(pagecache_path)
        required = {
            "pmem": {"pmem_lower", "pmem_upper", "ublk_memory_base"},
            "ublk": {"ublk_rootfs", "ublk_rootfs_cow", "ublk_memory_base"},
            "daxfs": {
                "daxfs_backing",
                "daxfs_region_base",
                "daxfs_region_cow",
                "ublk_memory_base",
            },
        }[self.mode]
        missing = sorted(required - pagecache_metrics.keys())
        if missing:
            raise StageError(
                f"execution succeeded but pagecache samples are missing: {missing}"
            )

    def replay_stage(self) -> None:
        self.prepare_runtime()
        self.prepare_stage_output(
            self.replay_dir,
            "replay",
            (self.host_metrics, self.pagecache_metrics, self.agent_guest_metrics),
        )
        self.start_service()
        self.service_check()
        self.start_host_sampler(self.host_metrics, self.pagecache_metrics)
        self.start_agent_sampler(self.agent_guest_metrics)
        arguments = [
            "run",
            "--mode",
            "continuous",
            "--trajectory",
            str(self.trajectory),
            "--template",
            self.template,
            "--output-dir",
            str(self.replay_dir),
            *self.observed_runner_arguments(),
        ]
        self.replay_rc = self.runner("replay", arguments, check=False)
        self.stop_host_sampler()
        self.read_result(require_success=False)
        if self.replay_rc:
            raise StageError(f"replay exited with status {self.replay_rc}")
        if not self.result.get("succeeded"):
            raise StageError(f"replay did not succeed; see {self.result_path}")
        if reason := prepare_failure(self.result):
            raise StageError(f"replay prepare failed ({reason}); see {self.result_path}")
        self.validate_sampling([self.result], self.host_metrics, self.pagecache_metrics)

    def bench_stage(self) -> None:
        self.prepare_runtime()
        self.prepare_stage_output(
            self.bench_dir,
            "benchmark",
            (
                self.benchmark_host_metrics,
                self.benchmark_pagecache_metrics,
                self.benchmark_agent_guest_metrics,
            ),
        )
        self.save_configuration()
        source_map = self.traces_dir / "image-map.json"
        image_map = json.loads(source_map.read_text(encoding="utf-8"))
        if not isinstance(image_map, dict) or not image_map:
            raise StageError(f"empty or invalid OSWorld image map: {source_map}")
        self.bench_image_map.write_text(
            json.dumps({name: self.template for name in image_map}, indent=2) + "\n",
            encoding="utf-8",
        )
        self.start_service("benchmark-serve.log")
        self.service_check("benchmark-check")
        self.start_host_sampler(
            self.benchmark_host_metrics, self.benchmark_pagecache_metrics
        )
        self.start_agent_sampler(self.benchmark_agent_guest_metrics)
        arguments = [
            "bench",
            "--mode",
            "continuous",
            "--trajectory-dir",
            str(self.traces_dir),
            "--image-map",
            str(self.bench_image_map),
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
            *self.observed_runner_arguments(),
        ]
        self.bench_rc = self.runner("bench", arguments, check=False)
        self.stop_host_sampler()
        result_pairs = self.load_results(self.bench_dir)
        if not result_pairs:
            raise StageError("benchmark produced no replay-result.json")
        if self.bench_rc:
            raise StageError(f"benchmark exited with status {self.bench_rc}")
        failed = []
        for path, document in result_pairs:
            if not document.get("succeeded"):
                failed.append(str(path))
            elif reason := prepare_failure(document):
                failed.append(f"{path} ({reason})")
        if failed:
            raise StageError(f"benchmark has failed tasks: {failed}")
        self.validate_sampling(
            [document for _, document in result_pairs],
            self.benchmark_host_metrics,
            self.benchmark_pagecache_metrics,
        )

    def ab_child(self, name: str, stage: str, mode: str) -> None:
        command = [
            sys.executable,
            str(ROOT / "dev/osworld-smoke.py"),  # re-enter through the CLI shim
            str(self.suite),
            self.image,
            "--traces-dir",
            str(self.traces_dir),
            "--stage",
            stage,
            "--mode",
            mode,
            "--base-count",
            str(self.base_count),
            "--ratios",
            ",".join(str(ratio) for ratio in self.ratios),
            "--repeats",
            str(self.repeats),
            "--total-multiplier",
            str(self.total_multiplier),
            "--output-dir",
            str(self.run_dir / mode),
        ]
        if (self.args.force or self.rebuild) and stage == "bench":
            command.append("--force")
        env = os.environ.copy()
        env["OSWORLD_MODE"] = mode
        env["OSWORLD_CUSTOMIZE"] = str(self.customize) if self.customize else ""
        if env.get("OSWORLD_TEMPLATE"):
            env["OSWORLD_TEMPLATE"] = f"{env['OSWORLD_TEMPLATE']}-{mode}"
        self.run_command(name, command, env=env)

    def template_status(self, mode: str) -> tuple[bool, str]:
        """Return whether ab can reuse the existing template for `mode`."""
        prefix = os.environ.get("OSWORLD_TEMPLATE")
        template = f"{prefix}-{mode}" if prefix else DEFAULT_TEMPLATES[mode]
        staged_cfg = self.run_dir / mode / "run-config.json"
        if staged_cfg.is_file():
            saved = json.loads(staged_cfg.read_text(encoding="utf-8"))
            expected = {
                "suite": str(self.suite),
                "image": self.image,
                "mode": mode,
                "template": template,
                "memory": self.memory,
                "smp": self.smp,
                "disk": self.disk,
                "accel": self.accel,
                "customize": str(self.customize) if self.customize else None,
            }
            mismatches = [
                key for key, value in expected.items() if saved.get(key) != value
            ]
            if mismatches:
                return False, f"staged run-config differs on {', '.join(mismatches)}"

        template_dir = ROOT / "build/state/templates" / template
        required = ["meta.json", "memory.raw", "snapshot.vmstate"]
        if mode == "daxfs":
            required.extend(["region.raw", "backing.img"])
        else:
            lower_fs = "erofs" if mode == "pmem" else "ext4"
            required.append(f"rootfs.{lower_fs}")
        missing = [name for name in required if not (template_dir / name).is_file()]
        if missing:
            return False, f"template '{template}' incomplete ({', '.join(missing)})"

        meta = json.loads((template_dir / "meta.json").read_text(encoding="utf-8"))
        expected_meta = {
            "mode": mode,
            "memory_mib": parse_size_bytes(self.memory) >> 20,
            "smp": self.smp,
            "disk": parse_size_bytes(self.disk),
            "accel": self.accel,
        }
        if mode == "pmem":
            expected_meta["upper_pmem"] = True
        if mode == "daxfs":
            expected_meta["backing_pmem"] = True
        meta_mismatches = [
            key for key, value in expected_meta.items() if meta.get(key) != value
        ]
        if meta_mismatches:
            return False, f"template '{template}' meta differs on {', '.join(meta_mismatches)}"

        snapshot_mtime = (template_dir / "snapshot.vmstate").stat().st_mtime
        for artifact in (
            ROOT / "build/kernel/Image",
            ROOT / "build/bin" / guest_arch().qemu,
        ):
            if artifact.is_file() and snapshot_mtime + 1.0 < artifact.stat().st_mtime:
                return False, f"template '{template}' snapshot older than {artifact.name}"
        return True, f"template '{template}' matches config and current kernel/QEMU"

    def ab_stage(self) -> None:
        base_mode, exp_mode = self.ab_modes
        self.ab_config_path.write_text(
            json.dumps(
                {
                    "ab_modes": list(self.ab_modes),
                    "suite": str(self.suite),
                    "image": self.image,
                    "memory": self.memory,
                    "smp": self.smp,
                    "disk": self.disk,
                    "accel": self.accel,
                    "customize": str(self.customize) if self.customize else None,
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        for mode in self.ab_modes:
            reusable, reason = (
                (False, "--rebuild requested") if self.rebuild else self.template_status(mode)
            )
            if reusable:
                self.log(f"ab-{mode}-build: reusing {reason} (pass --rebuild to rebuild)")
            else:
                self.log(f"ab-{mode}-build: {reason}; building")
                self.ab_child(f"ab-{mode}-build", "build", mode)
        for mode in self.ab_modes:
            self.ab_child(f"ab-{mode}-bench", "bench", mode)
        for mode in self.ab_modes:
            self.ab_child(f"ab-{mode}-report", "report", mode)
        self.write_comparison(self.run_dir / base_mode, self.run_dir / exp_mode)

    def report_stage(self) -> None:
        if self.is_ab_report_root():
            base_mode, exp_mode = self.ab_modes
            for mode in self.ab_modes:
                self.ab_child(f"ab-{mode}-report", "report", mode)
            self.write_comparison(self.run_dir / base_mode, self.run_dir / exp_mode)
            return
        found = False
        failed = []
        if self.load_results(self.replay_dir):
            found = True
            self.read_result(require_success=False)
            self.generate_report(self.replay_dir, "replay")
            if not self.result.get("succeeded"):
                failed.append(f"single replay failed: {self.result_path}")
            elif reason := prepare_failure(self.result):
                failed.append(
                    f"single replay prepare failed ({reason}): {self.result_path}"
                )
        bench_results = self.load_results(self.bench_dir)
        if bench_results:
            found = True
            self.generate_report(self.bench_dir, "benchmark")
            for path, document in bench_results:
                if not document.get("succeeded"):
                    failed.append(f"benchmark task failed: {path}")
                elif reason := prepare_failure(document):
                    failed.append(f"benchmark prepare failed ({reason}): {path}")
        if not found:
            raise StageError("no replay-result.json found under replay/ or benchmark/")
        if failed:
            raise StageError("; ".join(failed))
