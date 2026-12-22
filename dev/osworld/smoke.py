"""The composed Smoke run and the command line.

Smoke mixes the stage driver (StageMixin) with the reporting half
(ReportMixin); this module holds only what is truly cross-cutting:
configuration of a run, the subprocess runner, the stage dispatch in
run() and the argparse entry.  The full manual (stages, modes,
sampling semantics, environment overrides) lives in the docstring of
the dev/osworld-smoke.py shim that calls main() here.
"""
import argparse
import json
import os
import shlex
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from .common import (
    DEFAULT_OUTPUT_ROOT,
    DEFAULT_TEMPLATES,
    DEFAULT_TRACES,
    MODES,
    ROOT,
    StageError,
    env_float,
    env_int,
    manifest_images,
    now_iso,
    parse_ab_modes,
    parse_ratios,
    positive_int,
)
from .report import ReportMixin
from .stages import StageMixin
from lab.arch import arch as guest_arch


class Smoke(StageMixin, ReportMixin):
    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.requested_stage = args.stage
        self.suite = args.suite.expanduser().resolve()
        traces_dir = (
            args.traces_dir
            or os.environ.get("OSWORLD_TRACES_DIR")
            or DEFAULT_TRACES
        )
        self.traces_dir = Path(traces_dir).expanduser().resolve()
        self.image = (
            args.image
            or os.environ.get("OSWORLD_IMAGE")
            or manifest_images(self.traces_dir).get(guest_arch().name)
        )
        if not self.image:
            raise ValueError(
                f"no OSWorld image given and manifest.json in {self.traces_dir} "
                f"has no default for {guest_arch().name}"
            )
        self.mode = args.mode or os.environ.get("OSWORLD_MODE", "pmem")
        if self.mode not in MODES:
            raise ValueError(f"OSWORLD_MODE must be one of {', '.join(MODES)}")
        self.ab_modes = parse_ab_modes(
            args.ab_modes or os.environ.get("OSWORLD_AB_MODES", "ublk,pmem")
        )
        self.rebuild = bool(args.rebuild) or os.environ.get("OSWORLD_REBUILD") == "1"
        self.template = os.environ.get("OSWORLD_TEMPLATE", DEFAULT_TEMPLATES[self.mode])
        self.lower_fs = "erofs" if self.mode == "pmem" else "ext4"
        self.accel = "kvm" if Path("/dev/kvm").exists() else "tcg"
        self.memory = os.environ.get("OSWORLD_MEMORY", "4G")
        self.smp = env_int("OSWORLD_SMP", 2)
        self.disk = os.environ.get("OSWORLD_DISK", "8G")
        customize = (
            args.customize
            if args.customize is not None
            else os.environ.get("OSWORLD_CUSTOMIZE")
        )
        if customize is None:
            customize = str(ROOT / "dev/osworld-customize-rootfs.sh")
        self.customize = Path(customize).expanduser().resolve() if customize else None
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
        self.agent_sample = os.environ.get("OSWORLD_AGENT_SAMPLE", "1") != "0"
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
        self.agent_sampler = None
        self.result_path = None
        self.result = None
        self.comparison = None
        self.summary_enabled = False

        if args.output_dir:
            output_root = args.output_dir.expanduser().resolve()
        else:
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            output_root = DEFAULT_OUTPUT_ROOT / f"{stamp}-{os.getpid()}"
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
        self.benchmark_pagecache_metrics = (
            self.run_dir / "benchmark-pagecache-metrics.csv"
        )
        self.benchmark_agent_guest_metrics = (
            self.run_dir / "benchmark-agent-guest-metrics.csv"
        )
        self.template_dir = ROOT / "build/state/templates" / self.template
        self.template_image = (
            self.template_dir / "backing.img"
            if self.mode == "daxfs"
            else self.template_dir / f"rootfs.{self.lower_fs}"
        )
        self.ab_config_path = output_root / "ab-config.json"
        self.venv = ROOT / "build/osworld-smoke/venv"
        self.python = self.venv / "bin/python"

    def _resolve_run_dir(self, output_root: Path) -> Path:
        if self.requested_stage == "ab" or output_root.name == self.mode:
            return output_root
        ab_config = output_root / "ab-config.json"
        if self.requested_stage == "report" and ab_config.is_file():
            self.ab_modes = parse_ab_modes(
                ",".join(json.loads(ab_config.read_text(encoding="utf-8"))["ab_modes"])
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
        "suite", type=Path, help="agent-workload-benchmark-suite checkout (runner code)"
    )
    parser.add_argument(
        "image",
        nargs="?",
        help=(
            "OSWorld OCI/Docker image reference matching the guest arch "
            "(default: OSWORLD_IMAGE or traces/osworld/manifest.json: "
            "osworld-official-amd64 on x86_64 hosts, -arm64 on aarch64)"
        ),
    )
    parser.add_argument(
        "--traces-dir",
        type=Path,
        help=(
            "trajectory dataset directory with dataset.yaml and image-map.json "
            "(default: OSWORLD_TRACES_DIR or traces/osworld)"
        ),
    )
    parser.add_argument(
        "--stage",
        choices=("all", "check", "build", "mock", "replay", "bench", "ab", "report"),
        default="all",
        help="stage to execute (default: all); see the module docstring for staged usage",
    )
    parser.add_argument(
        "--mode",
        choices=MODES,
        help="rootfs mode (default: OSWORLD_MODE or pmem)",
    )
    parser.add_argument(
        "--ab-modes",
        help=(
            "baseline,experiment[,...] mode list for --stage ab; the first "
            "mode is the baseline each other mode is compared against "
            "(default: OSWORLD_AB_MODES or ublk,pmem; e.g. ublk,pmem,daxfs)"
        ),
    )
    parser.add_argument(
        "--customize",
        type=Path,
        help=(
            "asdax template build --customize script (default: OSWORLD_CUSTOMIZE "
            "or dev/osworld-customize-rootfs.sh; set OSWORLD_CUSTOMIZE='' to disable)"
        ),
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
    parser.add_argument(
        "--force",
        action="store_true",
        help="discard existing output and samples before rerunning mock, replay, bench or ab",
    )
    parser.add_argument(
        "--rebuild",
        action="store_true",
        help="force rebuilding templates in --stage ab (default: reuse compatible templates)",
    )
    args = parser.parse_args()
    if args.force and args.stage not in {"mock", "replay", "bench", "ab"}:
        parser.error("--force is only valid with --stage mock, replay, bench or ab")
    if args.rebuild and args.stage != "ab":
        parser.error("--rebuild is only valid with --stage ab")
    return Smoke(args).run()


if __name__ == "__main__":
    sys.exit(main())
