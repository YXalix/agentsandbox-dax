"""The stages: check/build/mock/replay/bench/ab.

StageMixin drives the suite runner against an asdax serve it starts and
stops, samples host/QEMU/fincore and guest-agent /proc while a replay or
bench runs, and validates that the samples and workload outputs came back
complete.  Dataset-specific decisions (template set, image map, acceptance
rules, runner flags) come from self.profile; ReportMixin is mixed in by
Smoke.
"""
import concurrent.futures as futures
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

from .agent_sampler import read_agent_rows
from .common import (
    ASDAX,
    ROOT,
    StageError,
)
from .sampler import HostSampler
from lab.arch import arch as guest_arch


class StageMixin:
    """Stage half of Smoke (see smoke.Smoke for the composition)."""

    def configuration(self) -> dict:
        return {
            "dataset": self.profile.key,
            "bench_kind": self.bench_kind,
            "suite": str(self.suite),
            "traces_dir": str(self.traces_dir),
            "image": self.image,
            "mode": self.mode,
            "template": self.template,
            "lower": self.lower_fs,
            "upper_pmem": self.mode == "pmem",
            "backing_pmem": self.mode == "daxfs",
            "balloon": self.balloon,
            "fpr_order": self.fpr_order,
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
            "bench_duration": self.bench_duration,
            "bench_warmup": self.bench_warmup,
            "prewarm_concurrency": self.prewarm_concurrency,
            "prewarm_timeout": self.prewarm_timeout,
            "destroy_batch_size": self.destroy_batch_size,
            "stems": self.selected_stems,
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
            self.bench_kind = saved.get("bench_kind", self.bench_kind)
            self.balloon = saved.get("balloon", self.balloon)
            self.fpr_order = saved.get("fpr_order", self.fpr_order)
            self.skip_delays = saved.get("skip_delays", self.skip_delays)
            if not (self.only_stems or self.limit) and saved.get("stems"):
                self.selected_stems = list(saved["stems"])
                self.template = self.profile.default_template_label(self, self.mode)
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
                if not (self.only_stems or self.limit) and saved_ab.get("stems"):
                    self.selected_stems = list(saved_ab["stems"])
                expected = {
                    "ab_modes": list(self.ab_modes),
                    "dataset": self.profile.key,
                    "bench_kind": self.bench_kind,
                    "suite": str(self.suite),
                    "image": self.image,
                    "memory": self.memory,
                    "smp": self.smp,
                    "disk": self.disk,
                    "accel": self.accel,
                    "customize": str(self.customize) if self.customize else None,
                    "stems": self.selected_stems,
                    "balloon": self.balloon,
                    "fpr_order": self.fpr_order,
                    "skip_delays": self.skip_delays,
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
            if not (self.only_stems or self.limit) and saved.get("stems"):
                self.selected_stems = list(saved["stems"])
            if self.requested_stage == "report" and "skip_delays" in saved:
                self.skip_delays = saved["skip_delays"]
            if self.requested_stage == "report" and "balloon" in saved:
                self.balloon = saved["balloon"]
            if self.requested_stage == "report" and "fpr_order" in saved:
                self.fpr_order = saved["fpr_order"]
            self.template = self.profile.default_template_label(self, self.mode)
            current = self.configuration()
            ignored = {
                "bench_kind",
                "lower",
                "skip_delays",
                "trajectory",
                "trajectory_steps",
                "base_count",
                "ratios",
                "repeats",
                "total_multiplier",
                "bench_duration",
                "bench_warmup",
                "prewarm_concurrency",
                "prewarm_timeout",
                "destroy_batch_size",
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
                self.smoke_stem = self.trajectory.name.removesuffix(".replay.json")
            if mismatches:
                raise StageError(f"staged run configuration mismatch: {mismatches}")
            if self.requested_stage == "report":
                self.base_count = saved.get("base_count", self.base_count)
                self.ratios = saved.get("ratios", self.ratios)
                self.repeats = saved.get("repeats", self.repeats)
                self.total_multiplier = saved.get(
                    "total_multiplier", self.total_multiplier
                )
                if not (self.args.bench_kind or self.env("BENCH_KIND")):
                    self.bench_kind = saved.get("bench_kind", self.bench_kind)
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
        if self.mode not in self.profile.modes:
            raise StageError(
                f"mode {self.mode!r} not supported for dataset {self.profile.key} "
                f"(choose from {', '.join(self.profile.modes)})"
            )
        self.profile.preflight_extra(self)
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
            f"stage={self.requested_stage} dataset={self.profile.key} suite={self.suite} "
            f"mode={self.mode} bench_kind={self.bench_kind} accel={self.accel} "
            f"free_disk={usage.free / 2**30:.1f} GiB"
        )
        self.log(f"results: {self.run_dir}")

    def select_trajectory(self) -> None:
        path, steps, delay = self.profile.select_smoke_trajectory(self)
        self.trajectory = path
        self.trajectory_steps = steps
        self.smoke_stem = path.name.removesuffix(".replay.json")
        self.smoke_template = self.profile.smoke_spec(self).name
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
            self.prepare_python()
        if self.trajectory is None:
            self.select_trajectory()
        if not self.trajectory.is_file():
            local = self.profile.trajectory_path(
                self,
                self.smoke_stem or self.trajectory.name.removesuffix(".replay.json"),
            )
            if not local.is_file():
                raise StageError(f"saved trajectory no longer exists: {self.trajectory}")
            self.trajectory = local
        specs = self.profile.runtime_specs(self)
        self.mode_specs = specs
        for spec in specs:
            template_dir = spec.template_dir()
            missing = [
                name
                for name in spec.required_files()
                if not (template_dir / name).is_file()
            ]
            if missing:
                raise StageError(
                    f"template {spec.name} is incomplete ({missing}); run --stage build first"
                )
            meta = json.loads(
                (template_dir / "meta.json").read_text(encoding="utf-8")
            )
            if meta.get("mode") != spec.mode:
                raise StageError(
                    f"template {spec.name} uses mode {meta.get('mode')}, expected {spec.mode}"
                )
            if spec.mode == "daxfs" and spec.backing_pmem and not meta.get("backing_pmem"):
                raise StageError(
                    f"daxfs template {spec.name} was not built with --backing-pmem"
                )
        self.smoke_template = self.profile.smoke_spec(self).name
        self.template_dir = self.profile.smoke_spec(self).template_dir()
        self.template_image = self.profile.smoke_spec(self).lower_image()

    def start_service(self, log_name: str = "serve.log") -> None:
        self.stage = "serve"
        if self.env("API_PORT") is not None:
            port = int(self.env("API_PORT"))
            if port <= 0:
                raise StageError(f"invalid API port: {port}")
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

    def observed_runner_arguments(self, kind: str = "replay") -> list[str]:
        return self.profile.observed_runner_arguments(self, kind)

    def read_result(self, *, require_success: bool) -> None:
        results = self.load_results(self.replay_dir)
        if len(results) != 1:
            raise StageError(f"expected one replay-result.json, found {len(results)}")
        self.result_path, self.result = results[0]
        if require_success and not self.result.get("succeeded"):
            raise StageError(f"replay did not succeed; see {self.result_path}")

    def start_host_sampler(
        self, host_output: Path, pagecache_output: Path, specs: list | None = None
    ) -> None:
        specs = specs or self.profile.runtime_specs(self)
        images = list(dict.fromkeys(spec.lower_image() for spec in specs))
        for image in images:
            if image.is_file():
                with image.open("rb") as handle:
                    os.posix_fadvise(handle.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
        self.sampler = HostSampler(
            images[0],
            host_output,
            pagecache_output,
            ROOT / "build/state/sandboxes",
            self.host_sample_interval,
            self.mode,
            self.serve.pid,
            extra_images=images[1:],
        )
        self.sampler.start()

    def stop_host_sampler(self) -> None:
        if self.sampler:
            self.sampler.stop()
            self.sampler = None

    def start_agent_sampler(self, output: Path) -> None:
        if not self.agent_sample:
            self.log(f"agent guest sampling disabled ({self.profile.env_prefix}_AGENT_SAMPLE=0)")
            return
        from .agent_sampler import AgentSampler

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
        with self._build_lock:
            procs = list(self._build_procs)
        for proc in procs:
            if proc.poll() is None:
                proc.terminate()
        self.stop_agent_sampler()
        self.stop_host_sampler()
        if self.serve and self.serve.poll() is None:
            self.serve.terminate()
            try:
                self.serve.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.serve.kill()
                self.serve.wait(timeout=10)

    def _build_one_parallel(self, spec) -> tuple[str, int]:
        log_path = self.log_dir / f"template-{spec.name}.log"
        self.log(f"building {spec.name} ({spec.mode}) -> {log_path.name}")
        with log_path.open("w", encoding="utf-8") as log_file:
            proc = subprocess.Popen(
                spec.build_argv(ASDAX, self.accel),
                cwd=ROOT,
                stdout=log_file,
                stderr=subprocess.STDOUT,
            )
            with self._build_lock:
                self._build_procs.add(proc)
            try:
                rc = proc.wait()
            finally:
                with self._build_lock:
                    self._build_procs.discard(proc)
        self.log(
            f"{'done' if rc == 0 else 'FAIL'} {spec.name} (exit {rc})"
        )
        return spec.name, rc

    def build_stage(self) -> None:
        self.run_command("build", ["make", "-C", str(ROOT), "artifacts", "release"])
        self.prepare_python()
        specs = self.profile.template_specs(self, self.mode)
        failed = []
        if self.build_jobs <= 1 or len(specs) <= 1:
            for spec in specs:
                label = "template" if len(specs) == 1 else f"template-{spec.name}"
                self.run_command(label, spec.build_argv(ASDAX, self.accel))
        else:
            with futures.ThreadPoolExecutor(max_workers=self.build_jobs) as pool:
                for name, rc in pool.map(self._build_one_parallel, specs):
                    if rc:
                        failed.append(name)
            if failed:
                raise StageError(
                    f"template build failed for {len(failed)} template(s): {', '.join(failed)}"
                )
        if self.trajectory is None:
            self.select_trajectory()

    def service_check(self, log_name: str = "check", template: str | None = None) -> None:
        self.runner(
            log_name,
            [
                "check",
                "--api-url",
                self.api_url,
                "--template",
                template or self.smoke_template or self.template,
            ],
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
        self.service_check(template=self.smoke_template)
        arguments = [
            "run",
            "--mode",
            "continuous",
            "--trajectory",
            str(self.trajectory),
            "--template",
            self.smoke_template,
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
        require_envd: bool | None = None,
    ) -> None:
        if require_envd is None:
            require_envd = self.profile.requires_envd_samples
        if require_envd:
            guest_metrics = self.guest_summary(documents)
            if guest_metrics["tasks_with_periodic_samples"] != len(documents):
                raise StageError(
                    "periodic guest memory samples are missing for "
                    f"{len(documents) - guest_metrics['tasks_with_periodic_samples']} task(s); "
                    f"error={guest_metrics.get('periodic_error')}"
                )
        else:
            agent_path = (
                self.agent_guest_metrics
                if host_path == self.host_metrics
                else self.benchmark_agent_guest_metrics
            )
            if not read_agent_rows(agent_path):
                raise StageError(
                    "no guest agent (vsock) memory samples were collected"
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
        self.service_check(template=self.smoke_template)
        self.start_host_sampler(self.host_metrics, self.pagecache_metrics)
        self.start_agent_sampler(self.agent_guest_metrics)
        arguments = [
            "run",
            "--mode",
            "continuous",
            "--trajectory",
            str(self.trajectory),
            "--template",
            self.smoke_template,
            "--output-dir",
            str(self.replay_dir),
            *self.observed_runner_arguments("replay"),
        ]
        self.replay_rc = self.runner("replay", arguments, check=False)
        self.stop_host_sampler()
        self.read_result(require_success=False)
        if self.replay_rc:
            detail = self.result.get("error") or self.result.get("cleanup_error")
            suffix = f": {detail}" if detail else ""
            raise StageError(
                f"replay exited with status {self.replay_rc}{suffix} (see {self.result_path})"
            )
        if not self.result.get("succeeded"):
            raise StageError(f"replay did not succeed; see {self.result_path}")
        if reason := self.profile.trajectory_error(self, self.result):
            raise StageError(f"replay prepare failed ({reason}); see {self.result_path}")
        self.validate_sampling([self.result], self.host_metrics, self.pagecache_metrics)

    def bench_arguments(self, traj_dir: Path) -> list[str]:
        common = [
            "--mode",
            "continuous",
            "--trajectory-dir",
            str(traj_dir),
            "--image-map",
            str(self.bench_image_map),
            "--base-count",
            str(self.base_count),
            "--ratios",
            ",".join(str(ratio) for ratio in self.ratios),
            "--repeats",
            str(self.repeats),
        ]
        if self.bench_kind == "developer":
            return [
                "developer",
                "bench",
                *common,
                "--warmup",
                str(self.bench_warmup),
                "--duration",
                str(self.bench_duration),
                "--prewarm-concurrency",
                str(self.prewarm_concurrency),
                "--prewarm-timeout",
                str(self.prewarm_timeout),
                "--destroy-batch-size",
                str(self.destroy_batch_size),
                "--output-dir",
                str(self.bench_dir),
                *self.observed_runner_arguments("developer"),
            ]
        return [
            "bench",
            *common,
            "--total-multiplier",
            str(self.total_multiplier),
            "--output-dir",
            str(self.bench_dir),
            *self.observed_runner_arguments("bench"),
        ]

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
        specs = self.profile.bench_specs(self, self.mode)
        image_map = self.profile.image_map(self, self.mode)
        if not isinstance(image_map, dict) or not image_map:
            raise StageError(f"empty image map generated for mode {self.mode}")
        self.bench_image_map.write_text(
            json.dumps(image_map, indent=2) + "\n",
            encoding="utf-8",
        )
        traj_dir = self.profile.bench_trajectory_dir(self)
        self.start_service("benchmark-serve.log")
        self.service_check("benchmark-check", template=specs[0].name)
        self.start_host_sampler(
            self.benchmark_host_metrics, self.benchmark_pagecache_metrics, specs=specs
        )
        self.start_agent_sampler(self.benchmark_agent_guest_metrics)
        arguments = self.bench_arguments(traj_dir)
        self.bench_rc = self.runner("bench", arguments, check=False)
        self.stop_host_sampler()
        self.stop_agent_sampler()
        if self.bench_kind == "developer":
            rows = self.developer_ratio_rows(self.bench_dir)
            failed = [
                f"ratio={row.get('ratio')} repeat={row.get('repeat')}: {row.get('error_status')}"
                for row in rows
                if row.get("error_status") != "ok"
            ]
            problems = []
            if self.bench_rc:
                problems.append(f"benchmark exited with status {self.bench_rc}")
            if failed:
                problems.append(f"failed trials: {failed[:10]}")
            if problems:
                raise StageError(
                    f"developer benchmark failed ({'; '.join(problems)}; see {self.bench_dir})"
                )
            if not rows:
                raise StageError(f"developer benchmark produced no ratio-summary.csv rows in {self.bench_dir}")
            self.validate_sampling(
                [], self.benchmark_host_metrics, self.benchmark_pagecache_metrics, require_envd=False
            )
            return
        result_pairs = self.load_results(self.bench_dir)
        failed = []
        for path, document in result_pairs:
            detail = self.task_failure_detail(path, document)
            if detail:
                failed.append(detail)
        invalid_trials = self.invalid_trial_summaries()
        problems = []
        if self.bench_rc:
            problems.append(f"benchmark exited with status {self.bench_rc}")
        if invalid_trials:
            problems.append(
                f"invalid trials ({len(invalid_trials)}): {invalid_trials[:10]}"
            )
        if failed:
            problems.append(f"failed tasks ({len(failed)}): {failed[:10]}")
        if problems:
            raise StageError(
                f"benchmark failed ({'; '.join(problems)}; see {self.bench_dir})"
            )
        if not result_pairs:
            raise StageError(f"benchmark produced no replay-result.json in {self.bench_dir}")
        self.validate_sampling(
            [document for _, document in result_pairs],
            self.benchmark_host_metrics,
            self.benchmark_pagecache_metrics,
        )

    def task_failure_detail(self, path: Path, document: dict) -> str | None:
        if not document.get("succeeded") or not document.get("cleanup_succeeded", True):
            error = document.get("error") or document.get("cleanup_error") or "succeeded=false"
            return f"{path} ({str(error)[:300]})"
        if reason := self.profile.trajectory_error(self, document):
            return f"{path} ({reason})"
        return None

    def invalid_trial_summaries(self) -> list[str]:
        report_path = self.bench_dir / "benchmark-report.json"
        if report_path.is_file():
            try:
                report = json.loads(report_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                report = {}
            invalid = [
                f"ratio={trial.get('ratio')} repeat={trial.get('repeat')}: {trial.get('error')}"
                for trial in report.get("trials", [])
                if isinstance(trial, dict) and not trial.get("valid", True)
            ]
            if invalid or report.get("trials"):
                return invalid
        invalid = []
        for summary_path in sorted(self.bench_dir.rglob("batch-summary.json")):
            try:
                summary = json.loads(summary_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if summary.get("status") != "success" or summary.get("error"):
                rel = summary_path.parent.relative_to(self.bench_dir)
                reason = summary.get("error") or f"status={summary.get('status')} failed={summary.get('failed')}"
                invalid.append(f"{rel}: {reason}")
        return invalid

    @staticmethod
    def developer_ratio_rows(bench_dir: Path) -> list[dict]:
        import csv

        path = bench_dir / "ratio-summary.csv"
        if not path.is_file():
            return []
        with path.open("r", encoding="utf-8-sig", newline="") as stream:
            return list(csv.DictReader(stream))

    def ab_child(self, name: str, stage: str, mode: str) -> None:
        command = [
            sys.executable,
            str(ROOT / "dev/replay-bench.py"),
            "--dataset",
            self.profile.key,
            str(self.suite),
        ]
        if self.image and self.profile.supports_image_arg:
            command.append(self.image)
        command.extend(
            [
                "--traces-dir",
                str(self.traces_dir),
                "--stage",
                stage,
                "--mode",
                mode,
                "--bench-kind",
                self.bench_kind,
                "--base-count",
                str(self.base_count),
                "--ratios",
                ",".join(str(ratio) for ratio in self.ratios),
                "--repeats",
                str(self.repeats),
                "--total-multiplier",
                str(self.total_multiplier),
                "--duration",
                str(self.bench_duration),
                "--warmup",
                str(self.bench_warmup),
                "--prewarm-concurrency",
                str(self.prewarm_concurrency),
                "--prewarm-timeout",
                str(self.prewarm_timeout),
                "--destroy-batch-size",
                str(self.destroy_batch_size),
                "--jobs",
                str(self.build_jobs),
                "--output-dir",
                str(self.run_dir / mode),
            ]
        )
        command.append("--skip-delays" if self.skip_delays else "--keep-delays")
        command.extend(["--fpr-order", str(self.fpr_order)])
        if self.balloon:
            command.append("--balloon")
        for stem in self.selected_stems:
            command.extend(["--only", stem])
        if self.memory_override is not None:
            command.extend(["--memory", str(self.memory_override)])
        if self.smp_explicit:
            command.extend(["--smp", str(self.smp)])
        if self.disk_override is not None:
            command.extend(["--disk", str(self.disk_override)])
        specs = self.profile.ab_mode_specs(self, mode)
        if len(specs) == 1:
            command.extend(["--template", specs[0].name])
        if (self.args.force or self.rebuild) and stage == "bench":
            command.append("--force")
        env = os.environ.copy()
        env.pop(f"{self.profile.env_prefix}_TEMPLATE", None)
        env[f"{self.profile.env_prefix}_CUSTOMIZE"] = (
            str(self.customize) if self.customize else ""
        )
        env[f"{self.profile.env_prefix}_REBUILD"] = "0"
        self.run_command(name, command, env=env)

    def template_status(self, mode: str) -> tuple[bool, str]:
        """Return whether ab can reuse the existing template(s) for `mode`."""
        specs = self.profile.ab_mode_specs(self, mode)
        template_label = (
            specs[0].name if len(specs) == 1 else self.profile.default_template_label(self, mode)
        )
        staged_cfg = self.run_dir / mode / "run-config.json"
        if staged_cfg.is_file():
            saved = json.loads(staged_cfg.read_text(encoding="utf-8"))
            expected = {
                "suite": str(self.suite),
                "image": self.image,
                "mode": mode,
                "template": template_label,
                "memory": self.memory,
                "smp": self.smp,
                "disk": self.disk,
                "accel": self.accel,
                "customize": str(self.customize) if self.customize else None,
                "balloon": self.balloon,
                "fpr_order": self.fpr_order,
                "skip_delays": self.skip_delays,
            }
            mismatches = [
                key for key, value in expected.items() if saved.get(key) != value
            ]
            if mismatches:
                return False, f"staged run-config differs on {', '.join(mismatches)}"

        for spec in specs:
            template_dir = spec.template_dir()
            missing = [
                name
                for name in spec.required_files()
                if not (template_dir / name).is_file()
            ]
            if missing:
                return False, f"template '{spec.name}' incomplete ({', '.join(missing)})"
            meta = json.loads(
                (template_dir / "meta.json").read_text(encoding="utf-8")
            )
            meta_mismatches = spec.meta_mismatches(meta, self.accel)
            if meta_mismatches:
                return (
                    False,
                    f"template '{spec.name}' meta differs on {', '.join(meta_mismatches)}",
                )
            snapshot_mtime = (template_dir / "snapshot.vmstate").stat().st_mtime
            for artifact in (
                ROOT / "build/kernel/Image",
                ROOT / "build/bin" / guest_arch().qemu,
            ):
                if artifact.is_file() and snapshot_mtime + 1.0 < artifact.stat().st_mtime:
                    return (
                        False,
                        f"template '{spec.name}' snapshot older than {artifact.name}",
                    )
        return True, f"{len(specs)} template(s) for {mode} match config and current kernel/QEMU"

    def ab_stage(self) -> None:
        self.ab_config_path.write_text(
            json.dumps(
                {
                    "ab_modes": list(self.ab_modes),
                    "dataset": self.profile.key,
                    "bench_kind": self.bench_kind,
                    "suite": str(self.suite),
                    "image": self.image,
                    "memory": self.memory,
                    "smp": self.smp,
                    "disk": self.disk,
                    "accel": self.accel,
                    "customize": str(self.customize) if self.customize else None,
                    "stems": self.selected_stems,
                    "balloon": self.balloon,
                    "fpr_order": self.fpr_order,
                    "skip_delays": self.skip_delays,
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
        self.write_comparison()

    def report_stage(self) -> None:
        if self.is_ab_report_root():
            for mode in self.ab_modes:
                self.ab_child(f"ab-{mode}-report", "report", mode)
            self.write_comparison()
            return
        found = False
        failed = []
        if self.load_results(self.replay_dir):
            found = True
            self.read_result(require_success=False)
            self.generate_report(self.replay_dir, "replay")
            if not self.result.get("succeeded"):
                failed.append(f"single replay failed: {self.result_path}")
            elif reason := self.profile.trajectory_error(self, self.result):
                failed.append(
                    f"single replay prepare failed ({reason}): {self.result_path}"
                )
        bench_results = self.load_results(self.bench_dir)
        has_developer = bool(self.developer_ratio_rows(self.bench_dir)) and not bench_results
        if bench_results or has_developer:
            found = True
            if bench_results:
                self.generate_report(self.bench_dir, "benchmark")
            if has_developer:
                rows = self.developer_ratio_rows(self.bench_dir)
                failed.extend(
                    f"developer benchmark trial ratio={row.get('ratio')} repeat={row.get('repeat')} failed: {row.get('error_status')}"
                    for row in rows
                    if row.get("error_status") != "ok"
                )
            for path, document in bench_results:
                if not document.get("succeeded"):
                    failed.append(f"benchmark task failed: {path}")
                elif reason := self.profile.trajectory_error(self, document):
                    failed.append(f"benchmark prepare failed ({reason}): {path}")
        if not found:
            raise StageError("no replay-result.json or developer ratio-summary.csv found")
        if failed:
            raise StageError("; ".join(failed))
