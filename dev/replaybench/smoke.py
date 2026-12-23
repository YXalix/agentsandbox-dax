"""The composed run object, shared CLI parser and entry points."""
import argparse
import json
import os
import shlex
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

from .common import (
    ROOT,
    StageError,
    env_float,
    env_int,
    now_iso,
    parse_ab_modes,
    parse_ratios,
    positive_int,
)
from .profiles import DATASETS, get_profile
from .profiles.base import DatasetProfile
from .report import ReportMixin
from .stages import StageMixin


class Smoke(StageMixin, ReportMixin):
    def __init__(self, args: argparse.Namespace, profile: DatasetProfile):
        self.args = args
        self.profile = profile
        self.requested_stage = args.stage
        self.log_prefix = "[osworld-smoke]" if profile.key == "osworld" else f"[{profile.key}-bench]"
        self.suite = args.suite.expanduser().resolve()
        self.only_stems = (
            [item.removesuffix(".replay.json") for item in args.only]
            if args.only
            else None
        )
        self.limit = args.limit
        self.traces_dir = Path(
            args.traces_dir or self.env("TRACES_DIR") or profile.default_traces
        ).expanduser().resolve()
        if profile.supports_image_arg:
            self.image = profile.default_image(self)
        else:
            if args.image:
                raise ValueError(
                    f"dataset {profile.key} takes per-trajectory images from manifest.json; "
                    "omit the positional image argument"
                )
            self.image = None
        self.mode = args.mode or self.env("MODE") or profile.default_mode
        if self.mode not in profile.modes:
            raise ValueError(f"mode must be one of {', '.join(profile.modes)}, got {self.mode!r}")
        self.bench_kind = args.bench_kind or self.env("BENCH_KIND") or profile.default_bench_kind
        if self.bench_kind not in ("bench", "developer"):
            raise ValueError(f"bench-kind must be bench or developer, got {self.bench_kind!r}")
        self.ab_modes = parse_ab_modes(
            args.ab_modes or self.env("AB_MODES") or profile.default_ab_modes,
            profile.modes,
        )
        self.rebuild = bool(args.rebuild) or self.env("REBUILD") == "1"
        self.balloon = bool(args.balloon) or self.env("BALLOON") == "1"
        self.fpr_order = (
            args.fpr_order
            if args.fpr_order is not None
            else int(self.env("FPR_ORDER") or 6)
        )
        if not 0 <= self.fpr_order <= 10:
            raise ValueError(f"fpr-order must be between 0 and 10, got {self.fpr_order}")
        self.template_arg = args.template or self.env("TEMPLATE")
        self.memory_override = self._opt(args.memory, "MEMORY")
        self.memory = self.memory_override or profile.default_memory
        self.smp_explicit = args.smp is not None or self.env("SMP") is not None
        self.smp = self._int_opt(args.smp, "SMP", profile.default_smp)
        self.disk_override = self._opt(args.disk, "DISK")
        self.disk = self.disk_override or profile.default_disk

        customize = (
            args.customize
            if args.customize is not None
            else self.env("CUSTOMIZE")
        )
        if customize is None:
            customize = profile.default_customize
        self.customize = Path(customize).expanduser().resolve() if customize else None

        self.selected_stems = profile.resolve_stems(self)
        self.template = profile.default_template_label(self, self.mode)
        self.lower_fs = "ext4" if self.mode == "ublk" else "erofs"
        self.accel = "kvm" if Path("/dev/kvm").exists() else "tcg"

        self.port_range = self._opt(None, "PORT_RANGE", "22000-24000")
        self.request_timeout = self._int_opt(None, "REQUEST_TIMEOUT_SEC", 300)
        self.command_timeout = self._int_opt(
            None, "COMMAND_TIMEOUT_SEC", profile.default_command_timeout
        )
        self.guest_sample_interval = self._float_opt("GUEST_SAMPLE_INTERVAL_SEC", 0.5)
        self.host_sample_interval = self._float_opt("HOST_SAMPLE_INTERVAL_SEC", 2.0)
        self.base_count = args.base_count or self._int_opt(None, "BASE_COUNT", 2)
        self.ratios = parse_ratios(
            args.ratios or self.env("RATIOS") or "1,2"
        )
        self.repeats = args.repeats or self._int_opt(None, "REPEATS", 1)
        self.total_multiplier = args.total_multiplier or self._int_opt(
            None, "TOTAL_MULTIPLIER", 1
        )
        self.bench_duration = str(self._opt(args.duration, "DURATION", "10m"))
        self.bench_warmup = str(self._opt(args.warmup, "WARMUP", "30s"))
        self.prewarm_concurrency = self._int_opt(
            args.prewarm_concurrency, "PREWARM_CONCURRENCY", 2, allow_zero=True
        )
        self.prewarm_timeout = str(self._opt(args.prewarm_timeout, "PREWARM_TIMEOUT", "3600s"))
        self.destroy_batch_size = self._int_opt(
            args.destroy_batch_size, "DESTROY_BATCH_SIZE", 64, allow_zero=True
        )
        self.build_jobs = max(1, self._int_opt(args.jobs, "BUILD_JOBS", profile.default_build_jobs))

        if args.skip_delays is not None:
            self.skip_delays = args.skip_delays
        elif self.env("KEEP_DELAYS") is not None:
            self.skip_delays = self.env("KEEP_DELAYS") != "1"
        else:
            self.skip_delays = profile.default_skip_delays(self)
        self.agent_sample = self.env("AGENT_SAMPLE", "1") != "0"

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
        self.smoke_stem = self.selected_stems[0] if self.selected_stems else None
        self.smoke_template = None
        self.mode_specs = []
        self.api_url = None
        self.serve = None
        self.current_process = None
        self.sampler = None
        self.agent_sampler = None
        self.result_path = None
        self.result = None
        self.comparison = None
        self.summary_enabled = False
        self._build_lock = threading.Lock()
        self._build_procs = set()

        if args.output_dir:
            output_root = args.output_dir.expanduser().resolve()
        else:
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            output_root = profile.default_output_root / f"{stamp}-{os.getpid()}"
        self.run_dir = self._resolve_run_dir(output_root)
        self.mock_dir = self.run_dir / "mock"
        self.replay_dir = self.run_dir / "replay"
        self.bench_dir = self.run_dir / "benchmark"
        self.bench_image_map = self.run_dir / "benchmark-image-map.json"
        self.log_dir = self.run_dir / "logs"
        self.summary_json = self.run_dir / "summary.json"
        self.summary_md = self.run_dir / "summary.md"
        self.comparison_json = self.run_dir / "comparison.json"
        self.comparison_md = self.run_dir / "comparison.md"
        self.comparison_html = self.run_dir / "comparison.html"
        self.comparison_charts_dir = self.run_dir / "charts"
        self.config_path = self.run_dir / "run-config.json"
        self.stage_history = self.run_dir / "stages.jsonl"
        self.host_metrics = self.run_dir / "host-metrics.csv"
        self.pagecache_metrics = self.run_dir / "pagecache-metrics.csv"
        self.agent_guest_metrics = self.run_dir / "agent-guest-metrics.csv"
        self.benchmark_host_metrics = self.run_dir / "benchmark-host-metrics.csv"
        self.benchmark_pagecache_metrics = self.run_dir / "benchmark-pagecache-metrics.csv"
        self.benchmark_agent_guest_metrics = self.run_dir / "benchmark-agent-guest-metrics.csv"
        self.template_dir = ROOT / "build/state/templates" / self.template
        self.template_image = self.template_dir / (
            "backing.img" if self.mode == "daxfs" else f"rootfs.{self.lower_fs}"
        )
        self.ab_config_path = output_root / "ab-config.json"
        self.venv = Path(
            self._opt(args.venv, "VENV", str(profile.default_venv))
        ).expanduser()
        self.python = self.venv / "bin/python"

    def env(self, suffix: str, default=None):
        generic = os.environ.get(f"REPLAYBENCH_{suffix}")
        if generic is not None:
            return generic
        return os.environ.get(f"{self.profile.env_prefix}_{suffix}", default)

    def _opt(self, cli_value, suffix: str, default=None):
        if cli_value is not None:
            return cli_value
        return self.env(suffix, default)

    def _int_opt(self, cli_value, suffix: str, default: int, allow_zero: bool = False) -> int:
        if cli_value is not None:
            value = int(cli_value)
        elif self.env(suffix) is not None:
            value = int(self.env(suffix))
        else:
            value = default
        minimum = 0 if allow_zero else 1
        if value < minimum:
            raise ValueError(f"{suffix} must be >= {minimum}, got {value}")
        return value

    def _float_opt(self, suffix: str, default: float) -> float:
        raw = self.env(suffix)
        value = default if raw is None else float(raw)
        if value <= 0:
            raise ValueError(f"{suffix} must be positive")
        return value

    def _resolve_run_dir(self, output_root: Path) -> Path:
        if self.requested_stage == "ab" or output_root.name == self.mode:
            return output_root
        ab_config = output_root / "ab-config.json"
        if self.requested_stage == "report" and ab_config.is_file():
            self.ab_modes = parse_ab_modes(
                ",".join(json.loads(ab_config.read_text(encoding="utf-8"))["ab_modes"]),
                self.profile.modes,
            )
            return output_root
        if (
            self.requested_stage == "report"
            and not (output_root / "run-config.json").is_file()
            and all(
                (output_root / mode / "summary.json").is_file()
                for mode in self.ab_modes
            )
        ):
            return output_root
        mode_dir = output_root / self.mode
        if (mode_dir / "run-config.json").is_file():
            return mode_dir
        config_path = output_root / "run-config.json"
        if config_path.is_file():
            saved = json.loads(config_path.read_text(encoding="utf-8"))
            saved_mode = saved.get("mode")
            if saved_mode is None:
                saved_mode = (
                    "ublk"
                    if saved.get("lower") == "ext4"
                    or str(saved.get("template", "")).endswith("-ublk")
                    else "pmem"
                )
            if saved_mode == self.mode:
                return output_root
        return mode_dir

    def log(self, message: str) -> None:
        print(f"{self.log_prefix} {message}", flush=True)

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
                except Exception as error:  # noqa: BLE001
                    replay_error = error
                if list(self.replay_dir.rglob("replay-result.json")):
                    try:
                        self.report_stage()
                    except Exception as error:  # noqa: BLE001
                        report_error = error
                if replay_error:
                    if report_error:
                        self.log(f"report also failed: {report_error}")
                    raise replay_error
                if report_error:
                    raise report_error
            elif self.requested_stage == "check":
                pass
            elif self.requested_stage == "build":
                self.build_stage()
            elif self.requested_stage == "mock":
                self.mock_stage()
            elif self.requested_stage == "replay":
                self.replay_stage()
            elif self.requested_stage == "bench":
                self.bench_stage()
            elif self.requested_stage == "ab":
                self.ab_stage()
            elif self.requested_stage == "report":
                self.report_stage()
            self.status = "passed"
            self.stage = "done"
            exit_code = 0
        except KeyboardInterrupt:
            self.status = "cancelled"
            self.error = "interrupted"
            exit_code = 130
        except Exception as error:  # noqa: BLE001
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


def build_parser(default_dataset: str = "osworld") -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Replay and A/B benchmark harness for OSWorld and SWE-bench on asdax."
    )
    parser.add_argument(
        "suite",
        type=Path,
        help="agent-workload-benchmark-suite checkout (provides benchmark/agent_replay runner code)",
    )
    parser.add_argument(
        "image",
        nargs="?",
        help="OCI image reference (osworld dataset only; swe-bench images come from manifest.json)",
    )
    parser.add_argument(
        "--dataset",
        choices=list(DATASETS),
        default=default_dataset,
        help=f"dataset profile to run (default: {default_dataset})",
    )
    parser.add_argument(
        "--traces-dir",
        type=Path,
        help="trajectory dataset directory (default: traces/osworld or traces/swe-bench)",
    )
    parser.add_argument(
        "--stage",
        choices=("all", "check", "build", "mock", "replay", "bench", "ab", "report"),
        default="all",
        help="stage to execute (default: all)",
    )
    parser.add_argument("--mode", choices=("pmem", "ublk", "daxfs"), help="rootfs mode")
    parser.add_argument(
        "--bench-kind",
        choices=("bench", "developer"),
        help="suite bench subcommand: bench (whole trajectory) or developer (fixed window) (default: profile default)",
    )
    parser.add_argument(
        "--ab-modes",
        help="baseline,experiment[,...] modes for --stage ab (first is baseline)",
    )
    parser.add_argument(
        "--template",
        help="template name override (single-template modes; in ab used as <name>-<mode> prefix)",
    )
    parser.add_argument(
        "--customize",
        type=Path,
        help="asdax template build --customize script (empty env disables default)",
    )
    parser.add_argument(
        "--only",
        action="append",
        metavar="STEM",
        help="restrict to trajectory stem(s) (repeatable; stem without .replay.json)",
    )
    parser.add_argument(
        "--limit",
        type=positive_int,
        help="restrict to the first N selected trajectory stems",
    )
    parser.add_argument(
        "--jobs",
        type=positive_int,
        help="parallel template builds within build/ab (default: profile default)",
    )
    parser.add_argument("--memory", help="guest memory size override")
    parser.add_argument("--smp", type=positive_int, help="guest vCPU count override")
    parser.add_argument("--disk", help="guest disk size override")
    parser.add_argument(
        "--venv",
        type=Path,
        help="Python venv used for the suite runner and matplotlib reports",
    )
    parser.add_argument("--base-count", type=positive_int, help="bench slots per ratio")
    parser.add_argument("--ratios", help="bench oversubscription ratios, e.g. 1,2,4")
    parser.add_argument("--repeats", type=positive_int, help="bench repeats per ratio")
    parser.add_argument("--total-multiplier", type=positive_int, help="tasks per slot for bench kind")
    parser.add_argument("--duration", help="developer bench measurement window (default: 10m)")
    parser.add_argument("--warmup", help="developer bench extra settle time after prewarm (default: 30s)")
    parser.add_argument("--prewarm-concurrency", type=int, help="developer prewarm parallelism (default: 2)")
    parser.add_argument("--prewarm-timeout", help="developer prewarm barrier budget (default: 3600s)")
    parser.add_argument("--destroy-batch-size", type=int, help="developer teardown batch size (default: 64)")
    delays = parser.add_mutually_exclusive_group()
    delays.add_argument("--skip-delays", dest="skip_delays", action="store_true", help="skip recorded delays")
    delays.add_argument("--keep-delays", dest="skip_delays", action="store_false", help="keep recorded delays")
    parser.set_defaults(skip_delays=None)
    parser.add_argument("-o", "--output-dir", type=Path, help="result directory")
    parser.add_argument(
        "--force",
        action="store_true",
        help="discard existing stage output and samples before rerunning mock/replay/bench/ab",
    )
    parser.add_argument(
        "--rebuild",
        action="store_true",
        help="force rebuilding templates in --stage ab (default: reuse compatible templates)",
    )
    parser.add_argument(
        "--balloon",
        action="store_true",
        help="attach virtio-balloon with free page reporting and set page_reporting.page_reporting_order on kernel cmdline (QEMU and Firecracker; default balloon templates get a -balloon suffix)",
    )
    parser.add_argument(
        "--fpr-order",
        type=int,
        help="guest free page reporting order (page_reporting.page_reporting_order, default: 6)",
    )
    return parser


def main(
    argv: list[str] | None = None,
    *,
    default_dataset: str = "osworld",
) -> int:
    parser = build_parser(default_dataset)
    args = parser.parse_args(argv)
    if args.force and args.stage not in {"mock", "replay", "bench", "ab"}:
        parser.error("--force is only valid with --stage mock, replay, bench or ab")
    if args.rebuild and args.stage != "ab":
        parser.error("--rebuild is only valid with --stage ab")
    profile = get_profile(args.dataset, ROOT)
    return Smoke(args, profile).run()
