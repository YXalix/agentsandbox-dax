#!/usr/bin/env python3
"""OSWorld 单条/多轨迹：检查、构建、并发回放与共享内存收益汇总。

只依赖 Python 标准库；suite 的运行依赖由 uv 安装到
build/osworld-smoke/venv。必须在 agentsandbox-dax 仓库中运行本脚本，但不要求
当前目录是仓库根目录。镜像由 asdax/regctl 直接拉取，不使用 Docker。

环境前提
========
* Linux aarch64；check/build/mock/replay/bench/ab/all 需要 root（ublk、挂载、/proc）。
* 已安装 make、cargo、uv、curl、fincore、mke2fs、tar、gzip 和 zstd；
  首次全量构建还需要内核/QEMU 的常规编译依赖。
* 私有 registry 的凭据沿用 Docker 配置。report 只读已有结果，不需要 root、
  模板、服务或网络。
* 有 /dev/kvm 时自动使用 KVM，否则使用 TCG；TCG 结果只用于功能验证。

一键完整执行（兼容最初的调用方式）
==================================
在 agentsandbox-dax 仓库根目录执行：

    dev/osworld-smoke.py /path/to/agent-workload-benchmark-suite \
        'swr.cn-north-4.myhuaweicloud.com/kunpeng-ai/osworld-official-arm64:no-opencv'

等价于 --stage all，依次执行 check -> build -> mock -> replay -> report；all 固定为
单轨迹，不会自动启动多轨迹并发。默认写入
build/osworld-smoke/runs/<时间戳>-<pid>/<mode>/；完整执行要求模式子目录为空。

分阶段执行
==========
建议显式指定同一个实验根目录。单模式自动写入其 pmem/ 或 ublk/ 子目录，
每次执行都会更新该目录的 summary.json/summary.md，并向 stages.jsonl 追加一条记录；
各模式的 run-config.json 独立防止混用不同 suite、镜像或参数。

    S=/path/to/agent-workload-benchmark-suite
    I='swr.cn-north-4.myhuaweicloud.com/kunpeng-ai/osworld-official-arm64:no-opencv'
    R=build/osworld-smoke/runs/osworld-demo
    MODE=pmem  # 改成 ublk 即走单层 ublk rootfs，五阶段复用同一个 R

    dev/osworld-smoke.py --stage check  "$S" "$I" --output-dir "$R" --mode "$MODE"
    dev/osworld-smoke.py --stage build  "$S" "$I" --output-dir "$R" --mode "$MODE"
    dev/osworld-smoke.py --stage mock   "$S" "$I" --output-dir "$R" --mode "$MODE"
    dev/osworld-smoke.py --stage replay "$S" "$I" --output-dir "$R" --mode "$MODE"
    dev/osworld-smoke.py --stage report "$S" "$I" --output-dir "$R" --mode "$MODE"

一键单轨迹同样支持 dev/osworld-smoke.py --stage all "$S" "$I" --mode ublk。
上述命令实际读写 R/$MODE/，因此同一个 R 可分别保留两组完整实验。传入已含
run-config.json 的旧单模式目录时继续原地读写；直接传 R/ublk 或 R/pmem 也可以。

各阶段职责：
* check：检查宿主、suite、命令、架构和磁盘余量；不编译、不拉镜像、不起服务。
* build：make artifacts release，按 --mode 强制重建并保留 pmem 或单层 ublk
  rootfs 模板，准备 Python 依赖，选择当前架构轨迹池中步骤最少的一条轨迹。
  默认通过 --customize 执行 dev/osworld-customize-rootfs.sh（去掉镜像自带
  /swapfile 避免 overlayfs copy-up，并放宽桌面 unit / prepare.sh 的 TCG
  冷启动等待上限；设 OSWORLD_CUSTOMIZE='' 可关闭）。执行前可只跑 check。
* mock：启动独立 asdax serve，执行 runner check 和不创建沙箱的 mock 回放，
  随后停止服务。需要 build 产生的模板和 Python 环境。
* replay：启动独立服务，周期采集 guest envd、宿主机 /proc/meminfo、QEMU 分 VMA
  RSS/PSS 和 pmem/ublk backing 的 fincore，执行真实单条回放并读取 replay-result.json，
  随后停止服务。可不经 mock，但必须有 build 产物。prepare 步返回码非 0 或缺少
  OSWORLD_TASK_PREPARED，或缺少 guest 周期样本、host 样本、任一 pmem/ublk
  pagecache 通道时，即使轨迹 succeeded 也会判为失败（bench 同样检查 prepare）。
* bench：运行多轨迹 runner bench，按 ratios 逐批改变并发，采集所有 guest、host、
  QEMU 和 pagecache 时序。需要 build 产物，可不经 mock/replay。
* ab：自动构建基线与实验组模板（默认 --ab-modes ublk,pmem；可用
  --ab-modes pmem,daxfs 对比 virtio-pmem 与 daxfs split），以相同参数依次
  执行两组 bench，输出两组 HTML 报告与 comparison.json/md，并生成各指标随
  并发变化的折线对比图（charts/*.svg）和自包含 comparison.html。
* report：离线重建 command-timing.csv、envd-metrics.csv 和 index.html，并汇总
  replay/ 与 benchmark/ 中已有的 replay-result.json。失败回放也可尝试 report；
  不需要重复 bench 的并发参数，自动沿用 run-config.json。对 ab 根目录执行
  --stage report 会同时刷新两组单模式报告并重新生成 comparison.html 对比图。

多轨迹并发与 ublk A/B
====================
建议单轨迹确认兼容后，用独立输出目录一键测量多沙箱内存收益：

    R=build/osworld-smoke/runs/osworld-ab
    dev/osworld-smoke.py --stage ab "$S" "$I" -o "$R" \
        --base-count 2 --ratios 1,2,4 --repeats 1 --total-multiplier 1

ab 在 R/<baseline> 与 R/<experiment> 下保留两组完整产物，并写
R/comparison.json 与 R/comparison.md。ublk 模板由 OCI 层扁平化为单个
rootfs.ext4，每沙箱一个 COW ublk 设备（稀疏 rootfs-cow.raw，--disk 容量
已预留进 ext4）直接挂载，guest 内无 overlayfs；pmem 模板用 rootfs.erofs
+ upper-pmem；daxfs 模板（--backing-pmem）用两块 ublk 后端 virtio-pmem：
pmem0 为每沙箱私有 COW region（region-cow.raw，super+base 元数据+overlay+
pcache），pmem1 为池化共享只读 direct-I/O backing.img（backing_phys= 直读，
guest read()/MAP_SHARED 均不分配 guest 页缓存），host 同时挂载同一 rootfs
供 hostexec 执行纯文件命令（路由计数见 summary 的 command_routes）。
默认模板分别为 osworld-smoke-ublk、osworld-smoke 和 osworld-smoke-daxfs；
显式 OSWORLD_TEMPLATE 在 ab 中作为前缀，自动追加 -<mode>。

只跑一种模式时显式传 --mode ublk 或 daxfs（默认 pmem），分阶段执行：

    dev/osworld-smoke.py --stage build "$S" "$I" -o "$R" --mode ublk
    dev/osworld-smoke.py --stage bench "$S" "$I" -o "$R" --mode ublk \
        --base-count 2 --ratios 1,2,4 --repeats 1 --total-multiplier 1
    dev/osworld-smoke.py --stage report "$S" "$I" -o "$R" --mode ublk

ratio=k 时启动 k 个执行进程、每进程最多 N=base-count 个 worker，RUNNING 上限和
每批任务数（total-multiplier=1 时）都是 k*N；重复次数由 repeats 控制。默认
N=2、ratios=1,2、repeats=1，TCG 上不要盲目提高并发，性能结论必须到 KVM 复测。

脚本将 suite image-map 的值全部改写成当前模板，输出 benchmark/、独立的
benchmark-host-metrics.csv 和 benchmark-pagecache-metrics.csv。summary.json 的
benchmark.batches[] 按批次 started_at/completed_at 对齐宿主采样，包含 concurrency、
running_peak、QEMU 总 RSS/PSS、guest RAM PSS/private/shared、pmem lower/upper
RSS/PSS、QEMU other PSS、每 VM RAM/总 PSS、host used、rootfs lower/每沙箱 cow
（pmem 为 lower/upper）和 memory base fincore 峰值，另有每批及全局 guest 汇总。RAM PSS 是 guest RAM VMA 的实际物理页
分摊；pmem host PSS 是 lower+upper VMA 的分摊；guest envd used 是 guest 内部逻辑
用量，三者不能混用。RSS 会重复计共享页，不能单独用于判断收益。ab 的 comparison
按 ratio/repeat 对齐两组批次，以 ublk − pmem 计算上述分项、host used 和 guest
used/cache 的峰值差及百分比；正数表示 pmem 节省，负数表示开销。各项是采样窗口内
的独立峰值，可能来自不同采样时刻，不能把不同分项的峰值直接相加。

mock/replay/bench 默认随机选择空闲 API 端口，服务仅监听 127.0.0.1，并在阶段结束或
失败时清理。模板不会在阶段结束时删除，因此后续阶段和复跑无需重复拉镜像；
显式重跑 build 才会重建模板。默认加 --skip-delays，保留录制等待时设
OSWORLD_KEEP_DELAYS=1。重复执行 mock/replay/bench 要求对应子目录仍为空；加 --force
可删除当前阶段的旧子目录及其采样文件后原地重跑，run-config.json 和 stages.jsonl
会保留。也可换一个新的 --output-dir 并先执行 build，或手工移走旧子目录。

产物
====
单模式的以下产物位于 R/<mode>/；ab 的两组产物同样分别位于 R/ublk 与 R/pmem。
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
ublk/ 与 pmem/                  ab 两组独立 run 目录（仅 ab）
comparison.json / comparison.md ab 同并发批次的内存差值与百分比（仅 ab）
comparison.html / charts/       ab 各指标随并发变化的 ublk/pmem 折线对比图（仅 ab）

采样口径
========
* guest：runner 通过 envd GET /metrics 每 0.5 秒采样一次，并在每步前后采样；
  envd-metrics.csv 的 mem_used_gib/mem_cache_gib 来自 guest /proc。原始数据也嵌在
  replay-result.json 的 envd_metrics 中，单位是 bytes。mem_used = MemTotal -
  MemAvailable：内核 si_mem_available() 只扣除 min(文件页缓存/2, wmark_low)
  （4G guest 的 wmark_low 约 55 MiB）与一半 SReclaimable，因此 mem_used 已排除
  绝大部分可回收文件页缓存，近似匿名页 + shmem + Slab + 页表 + vmemmap 等不可
  回收占用，不能再减 mem_cache。mem_cache = Cached + SReclaimable（含
  tmpfs/shmem 与非 DAX 文件页缓存）；ublk 把文件缓存留在 guest RAM，pmem 则
  主要放在宿主机 pmem 映射中，两者不能当作同一物理池直接相减，跨模式物理
  占用以 QEMU 总 PSS 为准。
* host：每 2 秒读取 /proc/meminfo 和本模板 QEMU 的完整 smaps，按命令行中的
  mem/pmem/upmem backend 路径分类 VMA；内存字段单位是 KiB。summary 的 host used =
  MemTotal - MemAvailable，另保留 MemTotal - MemFree。RSS 会重复计算共享页，PSS
  按比例分摊共享页；跨 QEMU 合计 RAM PSS 才是这些 VM 的 RAM 物理页分摊总量。
* pagecache：fincore 单位是 bytes。pmem_lower/upper 是 rootfs.erofs 和每沙箱
  upper-pmem.ext4；ublk_rootfs/rootfs_cow 是单层 rootfs.ext4 和每沙箱
  rootfs-cow.raw；ublk_memory_base 是模板 memory.raw。ublk rootfs/cow 的
  COW 设备由 daemon 以 buffered I/O 打开（不再 O_DIRECT），fincore 反映
  backing 文件的真实驻留；ublk/pmem 都使用共享 buffered loop + MAP_PRIVATE RAM，没有
  memory-cow.raw。块设备 page cache 不通过 backing
  文件 fincore 推断，而以 RAM VMA smaps 为准。pagecache-metrics.csv 用
  kind/sandbox_id/path 区分来源。
* guest 和 host 文件都有 wall_ts，host 另有 Unix timestamp；可按时间对齐。
  summary.json/md 汇总三类样本数、首尾值、峰值和 envd 采样错误。

只有当前请求的阶段全部成功才返回 0；all 还要求真实回放成功且 HTML 报告生成。
非零命令退出不必然代表轨迹失败，以 replay-result.json 顶层 succeeded 为准。

可选覆盖（分阶段复用输出目录时必须保持一致）
============================================
OSWORLD_MODE / --mode           pmem、ublk 或 daxfs，默认 pmem
OSWORLD_AB_MODES / --ab-modes   ab 的 基线,实验组 模式对，默认 ublk,pmem；
                               例如 pmem,daxfs 表示节省 = pmem − daxfs
OSWORLD_TEMPLATE               模板名，默认按模式为 osworld-smoke[-ublk|-daxfs]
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
MODES = ("pmem", "ublk", "daxfs")
DEFAULT_TEMPLATES = {
    "pmem": "osworld-smoke",
    "ublk": "osworld-smoke-ublk",
    "daxfs": "osworld-smoke-daxfs",
}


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


def parse_ab_modes(value: str) -> tuple[str, str]:
    modes = tuple(item.strip() for item in value.split(",") if item.strip())
    if len(modes) != 2 or any(mode not in MODES for mode in modes) or modes[0] == modes[1]:
        raise ValueError(
            f"ab-modes must be two distinct modes from {','.join(MODES)}, got {value!r}"
        )
    return modes[0], modes[1]


def command_routes(log_path: Path) -> dict[str, int]:
    """Count hostexec routing decisions recorded by asdax serve."""
    routes: dict[str, int] = {}
    if not log_path.is_file():
        return routes
    marker = "host file command observed"
    for line in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
        if marker not in line:
            continue
        for field in line.split():
            if field.startswith("route="):
                route = field.split("=", 1)[1].strip('"')
                routes[route] = routes.get(route, 0) + 1
    return routes


def positive_int(value: str) -> int:
    parsed = int(value)
    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be positive")
    return parsed


def prepare_failure(document: dict) -> str | None:
    """Return why the OSWorld prepare step failed, or None when it succeeded.

    The suite marks a trajectory succeeded once every step ran, even when
    prepare.sh timed out waiting for osworld-desktop.service and every GUI
    step then failed on a missing X display.
    """
    steps = document.get("steps") or []
    prepare = next(
        (step for step in steps if "prepare.sh" in str(step.get("action", ""))),
        steps[0] if steps else None,
    )
    if prepare is None:
        return "no prepare step recorded"
    if prepare.get("return_code") != 0:
        return f"prepare exited with {prepare.get('return_code')}"
    if "OSWORLD_TASK_PREPARED" not in str(prepare.get("stdout", "")):
        return "prepare did not print OSWORLD_TASK_PREPARED"
    return None


class StageError(RuntimeError):
    pass


QEMU_MEMORY_FIELDS = (
    "qemu_rss_kib",
    "qemu_pss_kib",
    "qemu_ram_rss_kib",
    "qemu_ram_pss_kib",
    "qemu_ram_private_kib",
    "qemu_ram_shared_kib",
    "qemu_pmem_lower_rss_kib",
    "qemu_pmem_lower_pss_kib",
    "qemu_pmem_upper_rss_kib",
    "qemu_pmem_upper_pss_kib",
    "qemu_pmem_backing_rss_kib",
    "qemu_pmem_backing_pss_kib",
    "qemu_pmem_pss_kib",
    "qemu_other_pss_kib",
)

AB_CHART_SCRIPT = r'''
"""Render baseline-vs-experiment A/B SVG charts from comparison.json (runs in the venv)."""

import csv
import json
import sys
from datetime import datetime
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt

BASE_COLOR = "#c0392b"
EXP_COLOR = "#1f6fb2"
GOOD_COLOR = "#2e8b57"
BAD_COLOR = "#c0392b"


def series_by_concurrency(batches, mode, group, field, scale):
    grouped = {}
    for batch in batches:
        value = ((batch.get(mode) or {}).get(group) or {}).get(field)
        if isinstance(value, (int, float)):
            grouped.setdefault(int(batch["concurrency"]), []).append(value / scale)
    return {
        conc: sum(values) / len(values)
        for conc, values in sorted(grouped.items())
        if values
    }


def savings_series(batches, name, scale):
    grouped = {}
    for batch in batches:
        value = (batch.get("savings") or {}).get(name)
        if isinstance(value, (int, float)):
            grouped.setdefault(int(batch["concurrency"]), []).append(value / scale)
    return {
        conc: sum(values) / len(values)
        for conc, values in sorted(grouped.items())
        if values
    }


def plot_pair(ax, base, exp, base_mode, exp_mode, title, ylabel):
    xs = sorted(set(base) | set(exp))
    if not xs:
        ax.set_visible(False)
        return
    bx = [c for c in xs if c in base]
    by = [base[c] for c in bx]
    ex = [c for c in xs if c in exp]
    ey = [exp[c] for c in ex]
    ax.plot(bx, by, color=BASE_COLOR, linestyle="--", marker="o", linewidth=2, label=base_mode)
    ax.plot(ex, ey, color=EXP_COLOR, linestyle="-", marker="s", linewidth=2, label=exp_mode)
    common = [c for c in xs if c in base and c in exp]
    if common:
        ax.fill_between(
            common,
            [base[c] for c in common],
            [exp[c] for c in common],
            where=[exp[c] <= base[c] for c in common],
            color=GOOD_COLOR,
            alpha=0.12,
            interpolate=True,
        )
        ax.fill_between(
            common,
            [base[c] for c in common],
            [exp[c] for c in common],
            where=[exp[c] > base[c] for c in common],
            color=BAD_COLOR,
            alpha=0.12,
            interpolate=True,
        )
    all_y = by + ey
    span = max(all_y) - min(all_y)
    pad = span * 0.16 if span > 0 else max(abs(all_y[0]) * 0.16, 1.0)
    for cx, cy in zip(bx, by):
        ax.annotate(
            f"{cy:.1f}", (cx, cy), textcoords="offset points", xytext=(0, 7),
            ha="center", fontsize=8, color=BASE_COLOR,
        )
    for cx, cy in zip(ex, ey):
        ax.annotate(
            f"{cy:.1f}", (cx, cy), textcoords="offset points", xytext=(0, -13),
            ha="center", fontsize=8, color=EXP_COLOR,
        )
    xlabel = "Concurrency"
    if common:
        last = common[-1]
        bval = base[last]
        if bval > 0 and exp[last] != bval:
            saved_pct = (bval - exp[last]) / bval * 100
            verb = "saves" if saved_pct >= 0 else "costs"
            xlabel = f"Concurrency   (at conc {last}: {exp_mode} {verb} {abs(saved_pct):.1f}%)"
    ax.set_ylim(min(all_y) - pad, max(all_y) + pad)
    ax.set_xticks(xs)
    ax.set_xlabel(xlabel)
    ax.set_ylabel(ylabel)
    ax.set_title(title, fontsize=11)
    ax.grid(True, alpha=0.3)
    ax.legend(loc="best", fontsize=9)


def save_savings(batches, path, base_mode, exp_mode):
    metrics = (
        ("qemu_pss_peak_kib", "QEMU Total PSS Saved", 1024),
        ("qemu_ram_pss_peak_kib", "Guest RAM PSS Saved", 1024),
        ("host_mem_used_peak_kib", "Host Used Saved", 1024),
    )
    colors = ["#1f6fb2", "#2e8b57", "#8e44ad"]
    fig, (ax_mib, ax_pct) = plt.subplots(1, 2, figsize=(12, 4.6))
    xs = sorted({int(b["concurrency"]) for b in batches})
    for (field, label, scale), color in zip(metrics, colors):
        mib = savings_series(batches, field, scale)
        pct = savings_series(batches, f"{field}_percent", 1)
        offset = (0, -16) if field == "host_mem_used_peak_kib" else (0, 8)
        for ax, data, suffix in ((ax_mib, mib, ""), (ax_pct, pct, "%")):
            cx = [c for c in xs if c in data]
            cy = [data[c] for c in cx]
            if not cy:
                continue
            ax.plot(cx, cy, marker="o", linewidth=2, color=color, label=label)
            for x, y in zip(cx, cy):
                ax.annotate(
                    f"{y:.1f}{suffix}", (x, y), textcoords="offset points",
                    xytext=offset, ha="center", fontsize=8, color=color,
                    bbox={"boxstyle": "square,pad=0.1", "fc": "white", "ec": "none", "alpha": 0.8},
                )
    ax_mib.axhline(0, color="#888888", linewidth=0.8)
    ax_pct.axhline(0, color="#888888", linewidth=0.8)
    ax_mib.margins(y=0.22)
    ax_pct.margins(y=0.22)
    for ax, title, ylabel in (
        (ax_mib, f"{exp_mode} Savings vs {base_mode} ({base_mode} - {exp_mode})", f"Saved MiB (positive = {exp_mode} uses less)"),
        (ax_pct, f"{exp_mode} Savings Percentage", "Saved %"),
    ):
        ax.set_title(title, fontsize=11)
        ax.set_xlabel("Concurrency")
        ax.set_ylabel(ylabel)
        ax.set_xticks(xs)
        ax.grid(True, alpha=0.3)
        ax.legend(fontsize=9)
    fig.tight_layout()
    fig.savefig(path, format="svg")
    plt.close(fig)


def save_timeseries(run_dirs, batches, out_dir, base_mode, exp_mode):
    generated = []
    run_batches = {}
    for mode, run_dir in run_dirs.items():
        summary_path = run_dir / "summary.json"
        if not summary_path.is_file():
            continue
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
        for item in (summary.get("benchmark") or {}).get("batches") or []:
            run_batches[(mode, int(item["ratio"]), int(item["repeat"]))] = item
    by_conc = {}
    for batch in batches:
        by_conc.setdefault(int(batch["concurrency"]), []).append(batch)
    for conc, items in sorted(by_conc.items()):
        fig, axes = plt.subplots(1, 2, figsize=(12, 4.2))
        has_data = False
        for mode, color, ls in (
            (base_mode, BASE_COLOR, "--"),
            (exp_mode, EXP_COLOR, "-"),
        ):
            csv_path = run_dirs[mode] / "benchmark-host-metrics.csv"
            if not csv_path.is_file():
                continue
            with csv_path.open(encoding="utf-8", newline="") as stream:
                rows = list(csv.DictReader(stream))
            for batch in items:
                info = run_batches.get((mode, int(batch["ratio"]), int(batch["repeat"])))
                if not info or not info.get("started_at") or not info.get("completed_at"):
                    continue
                started = datetime.fromisoformat(info["started_at"]).timestamp()
                completed = datetime.fromisoformat(info["completed_at"]).timestamp()
                window = [r for r in rows if started <= float(r["timestamp"]) <= completed]
                if not window:
                    continue
                has_data = True
                t0 = float(window[0]["timestamp"])
                rel = [float(r["timestamp"]) - t0 for r in window]
                axes[0].plot(
                    rel, [float(r["qemu_pss_kib"]) / 1024 for r in window],
                    color=color, linestyle=ls, linewidth=1.8, label=mode,
                )
                axes[1].plot(
                    rel, [float(r["qemu_ram_pss_kib"]) / 1024 for r in window],
                    color=color, linestyle=ls, linewidth=1.8, label=mode,
                )
        if not has_data:
            plt.close(fig)
            continue
        for ax, title in zip(
            axes,
            (f"Concurrency {conc}: QEMU Total PSS", f"Concurrency {conc}: Guest RAM PSS"),
        ):
            ax.set_title(title, fontsize=11)
            ax.set_xlabel("Elapsed seconds in batch")
            ax.set_ylabel("MiB")
            ax.grid(True, alpha=0.3)
            ax.legend(fontsize=9)
        fig.tight_layout()
        name = f"timeseries-conc{conc}.svg"
        fig.savefig(out_dir / name, format="svg")
        plt.close(fig)
        generated.append(name)
    return generated


def main():
    comparison_path, out_dir = map(Path, sys.argv[1:3])
    base_dir, exp_dir = map(Path, sys.argv[3:5])
    base_mode, exp_mode = sys.argv[5:7]
    comparison = json.loads(comparison_path.read_text(encoding="utf-8"))
    batches = comparison["batches"]
    out_dir.mkdir(parents=True, exist_ok=True)
    generated = []

    save_savings(batches, out_dir / "savings.svg", base_mode, exp_mode)
    generated.append("savings.svg")

    grids = (
        (
            "host-qemu-memory.svg",
            "Host / QEMU Physical Memory (batch peak)",
            (
                ("QEMU Total PSS", "memory", "qemu_pss_peak_kib", 1024, "MiB"),
                ("Guest RAM PSS", "memory", "qemu_ram_pss_peak_kib", 1024, "MiB"),
                ("pmem Host PSS (all virtio-pmem VMAs)", "memory", "qemu_pmem_pss_peak_kib", 1024, "MiB"),
                ("Host Used (MemTotal - MemAvailable)", "memory", "host_mem_used_peak_kib", 1024, "MiB"),
            ),
        ),
        (
            "per-vm-memory.svg",
            "Per-VM Scaling and Private Memory (batch peak)",
            (
                ("QEMU Total PSS per VM", "memory", "qemu_pss_per_vm_peak_kib", 1024, "MiB / VM"),
                ("Guest RAM PSS per VM", "memory", "qemu_ram_pss_per_vm_peak_kib", 1024, "MiB / VM"),
                ("Guest RAM Private RSS (total)", "memory", "qemu_ram_private_peak_kib", 1024, "MiB"),
                ("QEMU Other PSS (total)", "memory", "qemu_other_pss_peak_kib", 1024, "MiB"),
            ),
        ),
        (
            "guest-memory.svg",
            "Guest envd Memory and Rootfs Pagecache (batch peak)",
            (
                ("Guest mem_used (Total - Available)", "guest_metrics", "mem_used_peak_bytes", 2**20, "MiB"),
                ("Guest mem_used Growth (peak - first)", "guest_metrics", "mem_used_growth_bytes", 2**20, "MiB"),
                ("Guest mem_cache (Cached + SReclaimable)", "guest_metrics", "mem_cache_peak_bytes", 2**20, "MiB"),
                ("Rootfs Shared Base fincore", "memory", "rootfs_lower_fincore_peak_bytes", 2**20, "MiB"),
            ),
        ),
    )
    for filename, suptitle, panels in grids:
        fig, axes = plt.subplots(2, 2, figsize=(12, 8.5))
        for ax, (title, group, field, scale, ylabel) in zip(axes.flat, panels):
            plot_pair(
                ax,
                series_by_concurrency(batches, base_mode, group, field, scale),
                series_by_concurrency(batches, exp_mode, group, field, scale),
                base_mode,
                exp_mode,
                title,
                ylabel,
            )
        fig.suptitle(suptitle, fontsize=13)
        fig.tight_layout(rect=(0, 0, 1, 0.96))
        fig.savefig(out_dir / filename, format="svg")
        plt.close(fig)
        generated.append(filename)

    generated.extend(
        save_timeseries(
            {base_mode: base_dir, exp_mode: exp_dir},
            batches,
            out_dir,
            base_mode,
            exp_mode,
        )
    )
    print(json.dumps(generated))


if __name__ == "__main__":
    main()
'''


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
    ):
        self.image = image
        self.output = output
        self.pagecache_output = pagecache_output
        self.sandboxes_dir = sandboxes_dir
        self.interval_sec = interval_sec
        self.mode = mode
        self.service_pid = service_pid
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)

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
            "daxfs_backing_fincore_bytes,daxfs_region_cow_fincore_bytes\n",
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
                        "ublk_rootfs",
                        "ublk_rootfs_cow",
                        "ublk_memory_base",
                        "ublk_memory_cow",
                        "daxfs_backing",
                        "daxfs_region_cow",
                    )
                }
                meminfo = self._meminfo()
                qemu_memory = self._qemu_memory(processes)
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

    @staticmethod
    def _parent_pid(pid: int) -> int | None:
        try:
            stat = Path(f"/proc/{pid}/stat").read_text()
            fields = stat[stat.rfind(") ") + 2 :].split()
            return int(fields[1])
        except (OSError, ValueError, IndexError):
            return None

    def _belongs_to_service(self, pid: int) -> bool:
        seen = set()
        while pid > 1 and pid not in seen:
            if pid == self.service_pid:
                return True
            seen.add(pid)
            parent = self._parent_pid(pid)
            if parent is None:
                return False
            pid = parent
        return False

    def _qemu_processes(self) -> list[tuple[int, bytes]]:
        processes = []
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            try:
                cmdline = (entry / "cmdline").read_bytes()
                executable = os.path.basename(os.readlink(entry / "exe"))
            except OSError:
                continue
            if executable == "qemu-system-aarch64" and self._belongs_to_service(pid):
                processes.append((pid, cmdline))
        return processes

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
        rows = [(lower_kind, "", str(self.image), self._fincore_bytes(self.image))]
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


class Smoke:
    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.requested_stage = args.stage
        self.suite = args.suite.expanduser().resolve()
        self.image = args.image
        self.mode = args.mode or os.environ.get("OSWORLD_MODE", "pmem")
        if self.mode not in MODES:
            raise ValueError(f"OSWORLD_MODE must be one of {', '.join(MODES)}")
        self.ab_modes = parse_ab_modes(
            args.ab_modes or os.environ.get("OSWORLD_AB_MODES", "ublk,pmem")
        )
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
        self.benchmark_host_metrics = self.run_dir / "benchmark-host-metrics.csv"
        self.benchmark_pagecache_metrics = (
            self.run_dir / "benchmark-pagecache-metrics.csv"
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

    def configuration(self) -> dict:
        return {
            "suite": str(self.suite),
            "image": self.image,
            "mode": self.mode,
            "template": self.template,
            "lower": self.lower_fs,
            "upper_pmem": self.mode == "pmem",
            "backing_pmem": self.mode == "daxfs",
            "accel": self.accel,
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

    def is_ab_report_root(self) -> bool:
        return self.requested_stage == "report" and all(
            (self.run_dir / mode / "summary.json").is_file()
            and (self.run_dir / mode / "run-config.json").is_file()
            for mode in self.ab_modes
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
            self.suite / "artifacts/osworld/traces/dataset.yaml",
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
        if self.mode == "daxfs" and not Path("/sys/module/daxfs").is_dir():
            raise StageError(
                "host daxfs module is not loaded; run dev/host-daxfs-module.sh load first"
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

    def cleanup(self) -> None:
        self.stop_host_sampler()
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
        lower = series(self.lower_fincore_column())
        return {
            "samples": len(rows),
            "host_mem_used_first_kib": used[0],
            "host_mem_used_last_kib": used[-1],
            "host_mem_used_peak_kib": max(used),
            "host_mem_available_first_kib": available[0],
            "host_mem_available_last_kib": available[-1],
            "host_mem_available_min_kib": min(available),
            "host_mem_total_minus_free_peak_kib": max(
                whole - free
                for whole, free in zip(total, series("host_mem_free_kib"))
            ),
            "host_cached_peak_kib": max(series("host_cached_kib")),
            "qemu_count_peak": max(series("qemu_count")),
            "qemu_rss_peak_kib": max(series("qemu_rss_kib")),
            "qemu_pss_peak_kib": max(series("qemu_pss_kib")),
            "qemu_ram_rss_peak_kib": max(series("qemu_ram_rss_kib")),
            "qemu_ram_pss_peak_kib": max(series("qemu_ram_pss_kib")),
            "qemu_ram_private_peak_kib": max(series("qemu_ram_private_kib")),
            "qemu_ram_shared_peak_kib": max(series("qemu_ram_shared_kib")),
            "qemu_pmem_lower_rss_peak_kib": max(series("qemu_pmem_lower_rss_kib")),
            "qemu_pmem_lower_pss_peak_kib": max(series("qemu_pmem_lower_pss_kib")),
            "qemu_pmem_upper_rss_peak_kib": max(series("qemu_pmem_upper_rss_kib")),
            "qemu_pmem_upper_pss_peak_kib": max(series("qemu_pmem_upper_pss_kib")),
            "qemu_pmem_backing_rss_peak_kib": max(
                series("qemu_pmem_backing_rss_kib")
            ),
            "qemu_pmem_backing_pss_peak_kib": max(
                series("qemu_pmem_backing_pss_kib")
            ),
            "qemu_pmem_pss_peak_kib": max(series("qemu_pmem_pss_kib")),
            "qemu_other_pss_peak_kib": max(series("qemu_other_pss_kib")),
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
            summary[f"{name}_growth_bytes"] = (
                max(items) - items[0] if items else None
            )
        return summary

    def lower_fincore_column(self) -> str:
        return {
            "pmem": "pmem_lower_fincore_bytes",
            "ublk": "ublk_rootfs_fincore_bytes",
            "daxfs": "daxfs_backing_fincore_bytes",
        }[self.mode]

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
        per_vm_ram_pss = [
            int(row["qemu_ram_pss_kib"]) / int(row["qemu_count"])
            for row in rows
            if int(row["qemu_count"]) > 0
        ]
        lower_column = self.lower_fincore_column()
        return {
            "samples": len(rows),
            "host_mem_used_peak_kib": max(
                int(row["host_mem_total_kib"]) - int(row["host_mem_available_kib"])
                for row in rows
            ),
            "host_mem_total_minus_free_peak_kib": max(
                int(row["host_mem_total_kib"]) - int(row["host_mem_free_kib"])
                for row in rows
            ),
            "qemu_count_peak": peak("qemu_count"),
            "qemu_rss_peak_kib": peak("qemu_rss_kib"),
            "qemu_pss_peak_kib": peak("qemu_pss_kib"),
            "qemu_pss_per_vm_peak_kib": max(per_vm_pss) if per_vm_pss else None,
            "qemu_ram_rss_peak_kib": peak("qemu_ram_rss_kib"),
            "qemu_ram_pss_peak_kib": peak("qemu_ram_pss_kib"),
            "qemu_ram_pss_per_vm_peak_kib": (
                max(per_vm_ram_pss) if per_vm_ram_pss else None
            ),
            "qemu_ram_private_peak_kib": peak("qemu_ram_private_kib"),
            "qemu_ram_shared_peak_kib": peak("qemu_ram_shared_kib"),
            "qemu_pmem_lower_rss_peak_kib": peak("qemu_pmem_lower_rss_kib"),
            "qemu_pmem_lower_pss_peak_kib": peak("qemu_pmem_lower_pss_kib"),
            "qemu_pmem_upper_rss_peak_kib": peak("qemu_pmem_upper_rss_kib"),
            "qemu_pmem_upper_pss_peak_kib": peak("qemu_pmem_upper_pss_kib"),
            "qemu_pmem_backing_rss_peak_kib": peak("qemu_pmem_backing_rss_kib"),
            "qemu_pmem_backing_pss_peak_kib": peak("qemu_pmem_backing_pss_kib"),
            "qemu_pmem_pss_peak_kib": peak("qemu_pmem_pss_kib"),
            "qemu_other_pss_peak_kib": peak("qemu_other_pss_kib"),
            "rootfs_lower_fincore_peak_bytes": peak(lower_column),
            "pmem_lower_fincore_peak_bytes": peak("pmem_lower_fincore_bytes"),
            "pmem_upper_fincore_peak_bytes": peak("pmem_upper_fincore_bytes"),
            "ublk_rootfs_fincore_peak_bytes": peak("ublk_rootfs_fincore_bytes"),
            "ublk_rootfs_cow_fincore_peak_bytes": peak(
                "ublk_rootfs_cow_fincore_bytes"
            ),
            "ublk_memory_base_fincore_peak_bytes": peak(
                "ublk_memory_base_fincore_bytes"
            ),
            "ublk_memory_cow_fincore_peak_bytes": peak("ublk_memory_cow_fincore_bytes"),
            "daxfs_backing_fincore_peak_bytes": peak("daxfs_backing_fincore_bytes"),
            "daxfs_region_cow_fincore_peak_bytes": peak(
                "daxfs_region_cow_fincore_bytes"
            ),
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
                    "prepare_failed": sum(
                        prepare_failure(document) is not None
                        for document in batch_documents
                    ),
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
            "prepare_failed": sum(
                prepare_failure(document) is not None for document in documents
            ),
            "commands": sum(document.get("commands") or 0 for document in documents),
            "command_routes": command_routes(self.log_dir / "benchmark-serve.log"),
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
            replay["prepare_error"] = prepare_failure(self.result)
        guest_metrics = self.guest_summary()
        host_metrics = self.host_summary()
        pagecache_metrics = self.pagecache_summary()
        benchmark = self.benchmark_summary()
        template_parameters = {
            "mode": self.mode,
            "lower": self.lower_fs,
            "upper_pmem": self.mode == "pmem",
            "backing_pmem": self.mode == "daxfs",
            "memory": self.memory,
            "smp": self.smp,
            "disk": self.disk,
            "customize": str(self.customize) if self.customize else None,
        }
        if self.requested_stage == "ab":
            template_parameters["ab_modes"] = list(self.ab_modes)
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
            "mode": self.mode,
            "template_parameters": template_parameters,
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
            "comparison": self.comparison,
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
                "comparison_json": str(self.comparison_json),
                "comparison_md": str(self.comparison_md),
                "comparison_html": str(self.comparison_html),
                "comparison_charts_dir": str(self.comparison_charts_dir),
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
            (
                f"- 模板：{self.ab_modes[0]} vs {self.ab_modes[1]}，{self.accel}"
                if self.requested_stage in {"ab", "report"} and self.is_ab_report_root()
                else f"- 模板：`{self.template}`（{self.mode_description()}，{self.accel}）"
            ),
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
                    f"- hostexec 路由：`{command_routes(self.log_dir / 'serve.log')}`",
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
                    f"- hostexec 路由：`{benchmark.get('command_routes', {})}`",
                    "",
                ]
            )
            for batch in benchmark["batches"]:
                memory = batch["memory"]
                lines.append(
                    f"- ratio={batch['ratio']} repeat={batch['repeat']} "
                    f"concurrency={batch['concurrency']} running_peak={batch['running_peak']}："
                    f"QEMU 总 PSS 峰值 {kib_mib(memory.get('qemu_pss_peak_kib'))} MiB；"
                    f"RAM PSS {kib_mib(memory.get('qemu_ram_pss_peak_kib'))} MiB"
                    f"（private {kib_mib(memory.get('qemu_ram_private_peak_kib'))} / "
                    f"shared RSS {kib_mib(memory.get('qemu_ram_shared_peak_kib'))}）；"
                    f"pmem host PSS {kib_mib(memory.get('qemu_pmem_pss_peak_kib'))} MiB；"
                    f"其他 PSS {kib_mib(memory.get('qemu_other_pss_peak_kib'))} MiB；"
                    f"每 VM RAM PSS 峰值 {kib_mib(memory.get('qemu_ram_pss_per_vm_peak_kib'))} MiB；"
                    f"{self.mode} lower fincore 峰值 {bytes_mib(memory.get('rootfs_lower_fincore_peak_bytes'))} MiB"
                )
            lines.append("")

        if self.comparison:
            base_mode = self.comparison.get("baseline_mode", "ublk")
            exp_mode = self.comparison.get("experiment_mode", "pmem")
            lines.extend(
                [
                    f"## {base_mode} / {exp_mode} A/B",
                    "",
                    f"- 对比报告：`{self.comparison_md}`",
                    f"- 折线对比图报告：`{self.comparison_html}`",
                    f"- 节省 = {base_mode} − {exp_mode}；正数表示 {exp_mode} 占用更少。",
                ]
            )
            for batch in self.comparison["batches"]:
                savings = batch["savings"]
                lines.append(
                    f"- 并发 {batch['concurrency']}：host used 节省 "
                    f"{kib_mib(savings.get('host_mem_used_peak_kib'))} MiB；"
                    f"RAM PSS 节省 {kib_mib(savings.get('qemu_ram_pss_peak_kib'))} MiB；"
                    f"pmem host PSS 节省 {kib_mib(savings.get('qemu_pmem_pss_peak_kib'))} MiB；"
                    f"其他 QEMU PSS 节省 {kib_mib(savings.get('qemu_other_pss_peak_kib'))} MiB；"
                    f"QEMU 总 PSS 节省 {kib_mib(savings.get('qemu_pss_peak_kib'))} MiB"
                )
            lines.append("")

        pmem_upper = pagecache_metrics.get("pmem_upper", {})
        ublk_rootfs = pagecache_metrics.get("ublk_rootfs", {})
        ublk_rootfs_cow = pagecache_metrics.get("ublk_rootfs_cow", {})
        ublk_base = pagecache_metrics.get("ublk_memory_base", {})
        ublk_cow = pagecache_metrics.get("ublk_memory_cow", {})
        daxfs_backing = pagecache_metrics.get("daxfs_backing", {})
        daxfs_region_cow = pagecache_metrics.get("daxfs_region_cow", {})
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
                    f"总 PSS 峰值 {kib_mib(host_metrics.get('qemu_pss_peak_kib'))}；"
                    f"RAM PSS {kib_mib(host_metrics.get('qemu_ram_pss_peak_kib'))}；"
                    f"pmem host PSS {kib_mib(host_metrics.get('qemu_pmem_pss_peak_kib'))}；"
                    f"其他 PSS {kib_mib(host_metrics.get('qemu_other_pss_peak_kib'))}"
                ),
                (
                    f"- Guest RAM host 映射：private RSS 峰值 "
                    f"{kib_mib(host_metrics.get('qemu_ram_private_peak_kib'))}；shared RSS 峰值 "
                    f"{kib_mib(host_metrics.get('qemu_ram_shared_peak_kib'))}；"
                    "共享页的实际物理内存分摊以 RAM PSS 为准"
                ),
                (
                    f"- {self.mode} lower fincore 峰值：{bytes_mib(host_metrics.get('fincore_peak_bytes'))}；"
                    f"pmem upper：{bytes_mib(pmem_upper.get('fincore_peak_bytes'))}"
                ),
                (
                    f"- ublk rootfs fincore 峰值：{bytes_mib(ublk_rootfs.get('fincore_peak_bytes'))}；"
                    f"ublk rootfs cow：{bytes_mib(ublk_rootfs_cow.get('fincore_peak_bytes'))}"
                ),
                (
                    f"- ublk memory base fincore 峰值：{bytes_mib(ublk_base.get('fincore_peak_bytes'))}；"
                    f"memory COW：{bytes_mib(ublk_cow.get('fincore_peak_bytes'))}"
                ),
                (
                    f"- daxfs backing fincore 峰值：{bytes_mib(daxfs_backing.get('fincore_peak_bytes'))}；"
                    f"daxfs region COW fincore 峰值：{bytes_mib(daxfs_region_cow.get('fincore_peak_bytes'))}"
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
        if self.comparison:
            lines.extend(
                [
                    "",
                    f"- A/B 机器可读对比：`{self.comparison_json}`",
                    f"- A/B Markdown 对比：`{self.comparison_md}`",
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

    def mode_description(self) -> str:
        if self.mode == "pmem":
            return "pmem + erofs + pmem upper"
        if self.mode == "daxfs":
            return "daxfs split（pmem0 每沙箱 COW region + pmem1 共享只读 backing_phys=）"
        return "ublk + ext4 + 单层 COW rootfs"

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
            "daxfs": {"daxfs_backing", "daxfs_region_cow", "ublk_memory_base"},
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
            (self.host_metrics, self.pagecache_metrics),
        )
        self.start_service()
        self.service_check()
        self.start_host_sampler(self.host_metrics, self.pagecache_metrics)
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
            (self.benchmark_host_metrics, self.benchmark_pagecache_metrics),
        )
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
        self.start_host_sampler(
            self.benchmark_host_metrics, self.benchmark_pagecache_metrics
        )
        arguments = [
            "bench",
            "--mode",
            "continuous",
            "--trajectory-dir",
            str(self.suite / "artifacts/osworld/traces"),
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

    @staticmethod
    def compare_benchmarks(
        base_doc: dict, exp_doc: dict, base_mode: str, exp_mode: str
    ) -> dict:
        base_benchmark = base_doc.get("benchmark")
        exp_benchmark = exp_doc.get("benchmark")
        if not base_benchmark or not exp_benchmark:
            raise StageError(
                "A/B comparison needs benchmark results in both run directories"
            )

        def batches_by_key(document: dict) -> dict[tuple[int, int], dict]:
            return {
                (int(batch["ratio"]), int(batch["repeat"])): batch
                for batch in document["batches"]
            }

        base_batches = batches_by_key(base_benchmark)
        exp_batches = batches_by_key(exp_benchmark)
        if base_batches.keys() != exp_batches.keys():
            raise StageError("A/B benchmark ratio/repeat batches do not match")

        comparisons = []
        for key in sorted(base_batches):
            baseline = base_batches[key]
            experiment = exp_batches[key]
            for field in ("concurrency", "total"):
                if baseline.get(field) != experiment.get(field):
                    raise StageError(
                        f"A/B batch {key} has different {field}: "
                        f"{baseline.get(field)} vs {experiment.get(field)}"
                    )
            savings = {}
            metrics = (
                ("host_mem_used_peak_kib", "memory", "host_mem_used_peak_kib"),
                (
                    "host_mem_total_minus_free_peak_kib",
                    "memory",
                    "host_mem_total_minus_free_peak_kib",
                ),
                ("qemu_rss_peak_kib", "memory", "qemu_rss_peak_kib"),
                ("qemu_pss_peak_kib", "memory", "qemu_pss_peak_kib"),
                (
                    "qemu_pss_per_vm_peak_kib",
                    "memory",
                    "qemu_pss_per_vm_peak_kib",
                ),
                ("qemu_ram_rss_peak_kib", "memory", "qemu_ram_rss_peak_kib"),
                ("qemu_ram_pss_peak_kib", "memory", "qemu_ram_pss_peak_kib"),
                (
                    "qemu_ram_pss_per_vm_peak_kib",
                    "memory",
                    "qemu_ram_pss_per_vm_peak_kib",
                ),
                (
                    "qemu_ram_private_peak_kib",
                    "memory",
                    "qemu_ram_private_peak_kib",
                ),
                (
                    "qemu_ram_shared_peak_kib",
                    "memory",
                    "qemu_ram_shared_peak_kib",
                ),
                (
                    "qemu_pmem_lower_rss_peak_kib",
                    "memory",
                    "qemu_pmem_lower_rss_peak_kib",
                ),
                (
                    "qemu_pmem_lower_pss_peak_kib",
                    "memory",
                    "qemu_pmem_lower_pss_peak_kib",
                ),
                (
                    "qemu_pmem_upper_rss_peak_kib",
                    "memory",
                    "qemu_pmem_upper_rss_peak_kib",
                ),
                (
                    "qemu_pmem_upper_pss_peak_kib",
                    "memory",
                    "qemu_pmem_upper_pss_peak_kib",
                ),
                (
                    "qemu_pmem_backing_rss_peak_kib",
                    "memory",
                    "qemu_pmem_backing_rss_peak_kib",
                ),
                (
                    "qemu_pmem_backing_pss_peak_kib",
                    "memory",
                    "qemu_pmem_backing_pss_peak_kib",
                ),
                ("qemu_pmem_pss_peak_kib", "memory", "qemu_pmem_pss_peak_kib"),
                ("qemu_other_pss_peak_kib", "memory", "qemu_other_pss_peak_kib"),
                (
                    "guest_mem_used_first_bytes",
                    "guest_metrics",
                    "mem_used_first_bytes",
                ),
                (
                    "guest_mem_used_peak_bytes",
                    "guest_metrics",
                    "mem_used_peak_bytes",
                ),
                (
                    "guest_mem_used_growth_bytes",
                    "guest_metrics",
                    "mem_used_growth_bytes",
                ),
                (
                    "guest_mem_cache_first_bytes",
                    "guest_metrics",
                    "mem_cache_first_bytes",
                ),
                (
                    "guest_mem_cache_peak_bytes",
                    "guest_metrics",
                    "mem_cache_peak_bytes",
                ),
                (
                    "guest_mem_cache_growth_bytes",
                    "guest_metrics",
                    "mem_cache_growth_bytes",
                ),
            )
            for output_name, section, field in metrics:
                baseline_value = baseline.get(section, {}).get(field)
                experiment_value = experiment.get(section, {}).get(field)
                if not isinstance(baseline_value, (int, float)) or not isinstance(
                    experiment_value, (int, float)
                ):
                    savings[output_name] = None
                    savings[f"{output_name}_percent"] = None
                    continue
                difference = baseline_value - experiment_value
                savings[output_name] = difference
                savings[f"{output_name}_percent"] = (
                    difference / baseline_value * 100 if baseline_value > 0 else None
                )
            comparisons.append(
                {
                    "ratio": baseline["ratio"],
                    "repeat": baseline["repeat"],
                    "concurrency": baseline["concurrency"],
                    "total": baseline["total"],
                    base_mode: {
                        "running_peak": baseline.get("running_peak"),
                        "succeeded": baseline.get("succeeded"),
                        "failed": baseline.get("failed"),
                        "elapsed_sec": baseline.get("elapsed_sec"),
                        "memory": baseline.get("memory"),
                        "guest_metrics": baseline.get("guest_metrics"),
                    },
                    exp_mode: {
                        "running_peak": experiment.get("running_peak"),
                        "succeeded": experiment.get("succeeded"),
                        "failed": experiment.get("failed"),
                        "elapsed_sec": experiment.get("elapsed_sec"),
                        "memory": experiment.get("memory"),
                        "guest_metrics": experiment.get("guest_metrics"),
                    },
                    "savings": savings,
                }
            )
        return {
            "schema_version": "1.0",
            "baseline_mode": base_mode,
            "experiment_mode": exp_mode,
            "definition": f"savings = {base_mode} - {exp_mode}; positive values mean {exp_mode} uses less",
            "base_count": base_benchmark.get("base_count"),
            "ratios": base_benchmark.get("ratios"),
            "repeats": base_benchmark.get("repeats"),
            "total_multiplier": base_benchmark.get("total_multiplier"),
            "command_routes": {
                base_mode: base_benchmark.get("command_routes", {}),
                exp_mode: exp_benchmark.get("command_routes", {}),
            },
            "batches": comparisons,
        }

    def write_comparison(self, base_dir: Path, exp_dir: Path) -> None:
        base_mode, exp_mode = self.ab_modes
        base_summary = json.loads((base_dir / "summary.json").read_text(encoding="utf-8"))
        exp_summary = json.loads((exp_dir / "summary.json").read_text(encoding="utf-8"))
        self.comparison = self.compare_benchmarks(
            base_summary, exp_summary, base_mode, exp_mode
        )
        self.comparison.update(
            {
                "baseline_run_dir": str(base_dir),
                "experiment_run_dir": str(exp_dir),
            }
        )
        self.comparison_json.write_text(
            json.dumps(self.comparison, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

        def kib_mib(value: float | None) -> str:
            return "n/a" if value is None else f"{value / 1024:.1f}"

        def percent(value: float | None) -> str:
            return "n/a" if value is None else f"{value:.1f}%"

        def bytes_mib(value: float | None) -> str:
            return "n/a" if value is None else f"{value / 2**20:.1f}"

        def saving_cell(savings: dict, name: str) -> str:
            return (
                f"{kib_mib(savings.get(name))} "
                f"({percent(savings.get(f'{name}_percent'))})"
            )

        def byte_saving_cell(savings: dict, name: str) -> str:
            return (
                f"{bytes_mib(savings.get(name))} "
                f"({percent(savings.get(f'{name}_percent'))})"
            )

        def guest_span(metrics: dict, name: str) -> str:
            first = metrics.get(f"{name}_first_bytes")
            peak = metrics.get(f"{name}_peak_bytes")
            if first is None or peak is None:
                return "n/a"
            return f"{bytes_mib(first)}→{bytes_mib(peak)}"

        routes = self.comparison.get("command_routes", {})
        lines = [
            f"# {base_mode} vs {exp_mode} 多沙箱内存 A/B",
            "",
            f"- {base_mode} 基线：`{base_dir}`",
            f"- {exp_mode} 实验组：`{exp_dir}`",
            f"- 节省 = {base_mode} − {exp_mode}；正数表示 {exp_mode} 占用更少，负数表示 {exp_mode} 占用更多。",
            "- 以下为各批采样窗口内的独立峰值差；各列可能来自不同采样时刻，不能把不同列直接相加。",
            "- RAM PSS 是 guest RAM VMA 在 host 上的实际物理页分摊；pmem host PSS 是所有 virtio-pmem VMA 的分摊（pmem: lower+upper；daxfs: pmem0 region + pmem1 backing）。",
            "- host used = MemTotal - MemAvailable；它把大部分可回收 page cache 视为可用，不等于全部驻留物理页。",
            f"- hostexec 路由计数：{base_mode} `{routes.get(base_mode, {})}`；{exp_mode} `{routes.get(exp_mode, {})}`。",
            "",
            "| ratio/repeat | 并发 | RAM PSS 节省 MiB (%) | pmem lower/region PSS 节省 MiB (%) | pmem upper PSS 节省 MiB (%) | pmem backing PSS 节省 MiB (%) | pmem host PSS 节省 MiB (%) | 其他 PSS 节省 MiB (%) | QEMU 总 PSS 节省 MiB (%) | host used 节省 MiB (%) |",
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
        for batch in self.comparison["batches"]:
            savings = batch["savings"]
            cells = [
                saving_cell(savings, name)
                for name in (
                    "qemu_ram_pss_peak_kib",
                    "qemu_pmem_lower_pss_peak_kib",
                    "qemu_pmem_upper_pss_peak_kib",
                    "qemu_pmem_backing_pss_peak_kib",
                    "qemu_pmem_pss_peak_kib",
                    "qemu_other_pss_peak_kib",
                    "qemu_pss_peak_kib",
                    "host_mem_used_peak_kib",
                )
            ]
            lines.append(
                f"| {batch['ratio']}/{batch['repeat']} | {batch['concurrency']} | "
                + " | ".join(cells)
                + " |"
            )
        lines.extend(
            [
                "",
                "## Guest envd 内存（MiB）",
                "",
                "- guest mem_used = MemTotal - MemAvailable：内核仅保留 min(文件缓存/2, wmark_low)（约 55 MiB）与一半 SReclaimable，已排除绝大部分文件页缓存，不能再减 mem_cache。",
                "- guest mem_cache = Cached + SReclaimable（含 tmpfs/shmem 与非 DAX 文件缓存）；ublk 的 guest cache 对应 pmem/daxfs 的宿主机 pmem 页，不是额外开销，跨模式物理总量以 QEMU 总 PSS 为准。",
                "",
                f"| ratio/repeat | 并发 | {base_mode} used 首→峰 | {exp_mode} used 首→峰 | used 峰值节省 | {base_mode} cache 首→峰 | {exp_mode} cache 首→峰 | cache 峰值节省 |",
                "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for batch in self.comparison["batches"]:
            savings = batch["savings"]
            base_guest = batch[base_mode].get("guest_metrics") or {}
            exp_guest = batch[exp_mode].get("guest_metrics") or {}
            lines.append(
                f"| {batch['ratio']}/{batch['repeat']} | {batch['concurrency']} | "
                f"{guest_span(base_guest, 'mem_used')} | {guest_span(exp_guest, 'mem_used')} | "
                f"{byte_saving_cell(savings, 'guest_mem_used_peak_bytes')} | "
                f"{guest_span(base_guest, 'mem_cache')} | {guest_span(exp_guest, 'mem_cache')} | "
                f"{byte_saving_cell(savings, 'guest_mem_cache_peak_bytes')} |"
            )
        lines.extend(
            [
                "",
                "各组绝对值、每 VM RAM/总 PSS、RAM private/shared、QEMU RSS、guest mem_used/mem_cache 首末峰值与增长量及 host MemTotal-MemFree 差值见 comparison.json。",
                "各组完整的 lower/upper/backing、memory.raw fincore 见各自 pagecache CSV；块设备 page cache 以 QEMU 对应 VMA 的 smaps 为准。",
                "TCG 可做内存结构对照；耗时与性能结论必须在 KVM 上复测。",
            ]
        )
        charts = self.write_comparison_charts(base_dir, exp_dir)
        if charts:
            titles = {
                "savings.svg": f"{exp_mode} 收益随并发变化",
                "host-qemu-memory.svg": "宿主机 / QEMU 物理内存随并发变化",
                "per-vm-memory.svg": "每 VM 扩展性与私有内存随并发变化",
                "guest-memory.svg": "Guest 内部内存与 Pagecache 随并发变化",
            }
            lines.extend(
                [
                    "",
                    "## 折线对比图",
                    "",
                    f"- 自包含 HTML 报告：[comparison.html]({self.comparison_html.name})",
                    "",
                ]
            )
            for name in charts:
                title = titles.get(name, f"批次时序对比（{name}）")
                lines.extend([f"### {title}", "", f"![{title}](charts/{name})", ""])
        self.comparison_md.write_text("\n".join(lines) + "\n", encoding="utf-8")
        if charts:
            self.write_comparison_html(base_dir, exp_dir, charts)

    def write_comparison_charts(self, base_dir: Path, exp_dir: Path) -> list[str]:
        if not self.python.is_file():
            self.log(f"missing {self.python}; skipping A/B charts (run --stage build first)")
            return []
        self.stage = "ab-charts"
        if self.comparison_charts_dir.exists():
            shutil.rmtree(self.comparison_charts_dir)
        result = subprocess.run(
            [
                str(self.python),
                "-c",
                AB_CHART_SCRIPT,
                str(self.comparison_json),
                str(self.comparison_charts_dir),
                str(base_dir),
                str(exp_dir),
                *self.ab_modes,
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode:
            raise StageError(f"A/B chart generation failed: {result.stderr.strip()}")
        return json.loads(result.stdout)

    def write_comparison_html(
        self, base_dir: Path, exp_dir: Path, charts: list[str]
    ) -> None:
        self.stage = "ab-html"
        comparison = self.comparison
        base_mode, exp_mode = self.ab_modes
        batches = comparison["batches"]
        last = batches[-1]
        last_savings = last["savings"]

        def card(title: str, field: str, unit: str, scale: float) -> str:
            value = last_savings.get(field)
            pct = last_savings.get(f"{field}_percent")
            if value is None:
                return ""
            pct_text = f"{pct:.1f}%" if isinstance(pct, (int, float)) else "n/a"
            css = "good" if value >= 0 else "bad"
            verb = "节省" if value >= 0 else "多出"
            return (
                f'<div class="card"><div class="card-title">{title}（并发 {last["concurrency"]}）</div>'
                f'<div class="card-value {css}">{abs(value) / scale:,.1f} {unit}</div>'
                f'<div class="card-sub">{verb} {pct_text}（{base_mode} − {exp_mode}）</div></div>'
            )

        cards = "".join(
            (
                card("QEMU 总 PSS", "qemu_pss_peak_kib", "MiB", 1024),
                card("Guest RAM PSS", "qemu_ram_pss_peak_kib", "MiB", 1024),
                card("Host Used", "host_mem_used_peak_kib", "MiB", 1024),
                card("Guest mem_cache 峰值", "guest_mem_cache_peak_bytes", "MiB", 2**20),
            )
        )
        titles = {
            "savings.svg": f"1. {exp_mode} 收益随并发变化",
            "host-qemu-memory.svg": "2. 宿主机 / QEMU 物理内存随并发变化",
            "per-vm-memory.svg": "3. 每 VM 扩展性与私有内存随并发变化",
            "guest-memory.svg": "4. Guest 内部内存与 Pagecache 随并发变化",
        }
        chart_sections = []
        for name in charts:
            heading = titles.get(name, f"5. 批次时序对比（{name}）")
            svg = (self.comparison_charts_dir / name).read_text(encoding="utf-8")
            svg = svg[svg.find("<svg") :]
            chart_sections.append(f"<section><h2>{heading}</h2>{svg}</section>")

        def mib(value: float | None) -> str:
            return "n/a" if value is None else f"{value / 1024:,.1f}"

        def bmib(value: float | None) -> str:
            return "n/a" if value is None else f"{value / 2**20:,.1f}"

        rows = []
        for batch in batches:
            bm = batch[base_mode].get("memory") or {}
            em = batch[exp_mode].get("memory") or {}
            bg = batch[base_mode].get("guest_metrics") or {}
            eg = batch[exp_mode].get("guest_metrics") or {}
            rows.append(
                "<tr>"
                f"<td>{batch['ratio']}/{batch['repeat']}</td><td>{batch['concurrency']}</td>"
                f"<td>{mib(bm.get('qemu_pss_peak_kib'))}</td><td>{mib(em.get('qemu_pss_peak_kib'))}</td>"
                f"<td>{mib(bm.get('qemu_ram_pss_peak_kib'))}</td><td>{mib(em.get('qemu_ram_pss_peak_kib'))}</td>"
                f"<td>{mib(em.get('qemu_pmem_pss_peak_kib'))}</td>"
                f"<td>{mib(bm.get('host_mem_used_peak_kib'))}</td><td>{mib(em.get('host_mem_used_peak_kib'))}</td>"
                f"<td>{bmib(bg.get('mem_used_peak_bytes'))}</td><td>{bmib(eg.get('mem_used_peak_bytes'))}</td>"
                f"<td>{bmib(bg.get('mem_cache_peak_bytes'))}</td><td>{bmib(eg.get('mem_cache_peak_bytes'))}</td>"
                "</tr>"
            )
        config = {
            key: comparison.get(key)
            for key in ("base_count", "ratios", "repeats", "total_multiplier")
        }
        routes = comparison.get("command_routes", {})
        accel = json.loads((base_dir / "summary.json").read_text(encoding="utf-8")).get(
            "host", {}
        ).get("accel", "unknown")
        html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{base_mode} vs {exp_mode} 多沙箱内存 A/B</title>
<style>
body {{ font-family: -apple-system, "Noto Sans CJK SC", "Segoe UI", sans-serif; margin: 0; background: #f6f8fa; color: #1f2328; }}
main {{ max-width: 1280px; margin: 0 auto; padding: 24px; }}
h1 {{ margin-bottom: 4px; }} h2 {{ margin-top: 32px; font-size: 18px; }}
.meta, .note {{ color: #57606a; font-size: 13px; line-height: 1.6; }}
.cards {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: 12px; margin: 20px 0; }}
.card {{ background: #fff; border: 1px solid #d0d7de; border-radius: 8px; padding: 14px 16px; }}
.card-title {{ font-size: 13px; color: #57606a; }}
.card-value {{ font-size: 26px; font-weight: 700; margin: 6px 0; }}
.card-sub {{ font-size: 12px; color: #57606a; }}
.good {{ color: #1a7f37; }} .bad {{ color: #cf222e; }}
section {{ background: #fff; border: 1px solid #d0d7de; border-radius: 8px; padding: 16px; margin-bottom: 20px; }}
section svg {{ width: 100%; height: auto; }}
table {{ width: 100%; border-collapse: collapse; background: #fff; font-size: 13px; }}
th, td {{ border: 1px solid #d0d7de; padding: 6px 8px; text-align: right; }}
th {{ background: #f0f3f6; }} td:nth-child(-n+2), th:nth-child(-n+2) {{ text-align: center; }}
a {{ color: #0969da; }}
</style>
</head>
<body><main>
<h1>{base_mode} vs {exp_mode} 多沙箱内存 A/B</h1>
<div class="meta">
生成时间：{now_iso()}；加速方式：{accel}；并发参数：{config}；repeat 批次取均值。<br>
{base_mode} 基线：<code>{base_dir}</code>（<a href="{base_mode}/benchmark/index.html">{base_mode} 单组报告</a>）；
{exp_mode} 实验组：<code>{exp_dir}</code>（<a href="{exp_mode}/benchmark/index.html">{exp_mode} 单组报告</a>）。<br>
hostexec 路由：{base_mode} <code>{routes.get(base_mode, {})}</code>；{exp_mode} <code>{routes.get(exp_mode, {})}</code>。
</div>
<div class="cards">{cards}</div>
<div class="note">
口径：各点为批次采样窗口内峰值的均值；guest mem_used = MemTotal − MemAvailable（已排除绝大部分可回收文件页缓存，不能再减 mem_cache）；
guest mem_cache = Cached + SReclaimable（ublk 把文件缓存放在 guest RAM，pmem/daxfs 主要放在宿主机 pmem 映射中），跨模式物理总量以 QEMU 总 PSS 为准。
TCG 仅用于功能与内存结构验证，性能结论请在 KVM 复测。
</div>
{''.join(chart_sections)}
<section>
<h2>6. 峰值数据汇总（MiB）</h2>
<table>
<thead><tr>
<th>ratio/repeat</th><th>并发</th>
<th>{base_mode} QEMU PSS</th><th>{exp_mode} QEMU PSS</th>
<th>{base_mode} RAM PSS</th><th>{exp_mode} RAM PSS</th><th>{exp_mode} host PSS</th>
<th>{base_mode} host used</th><th>{exp_mode} host used</th>
<th>{base_mode} mem_used</th><th>{exp_mode} mem_used</th>
<th>{base_mode} mem_cache</th><th>{exp_mode} mem_cache</th>
</tr></thead>
<tbody>{''.join(rows)}</tbody>
</table>
</section>
</main></body></html>
"""
        self.comparison_html.write_text(html, encoding="utf-8")

    def ab_child(self, name: str, stage: str, mode: str) -> None:
        command = [
            sys.executable,
            str(Path(__file__).resolve()),
            str(self.suite),
            self.image,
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
        env = os.environ.copy()
        env["OSWORLD_MODE"] = mode
        env["OSWORLD_CUSTOMIZE"] = str(self.customize) if self.customize else ""
        if env.get("OSWORLD_TEMPLATE"):
            env["OSWORLD_TEMPLATE"] = f"{env['OSWORLD_TEMPLATE']}-{mode}"
        self.run_command(name, command, env=env)

    def ab_stage(self) -> None:
        base_mode, exp_mode = self.ab_modes
        self.ab_config_path.write_text(
            json.dumps({"ab_modes": list(self.ab_modes)}, indent=2) + "\n",
            encoding="utf-8",
        )
        for mode in self.ab_modes:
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
        "suite", type=Path, help="agent-workload-benchmark-suite checkout"
    )
    parser.add_argument("image", help="aarch64 OSWorld OCI/Docker image reference")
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
            "baseline,experiment mode pair for --stage ab "
            "(default: OSWORLD_AB_MODES or ublk,pmem; e.g. pmem,daxfs)"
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
        help="discard existing output and samples before rerunning mock, replay or bench",
    )
    args = parser.parse_args()
    if args.force and args.stage not in {"mock", "replay", "bench"}:
        parser.error("--force is only valid with --stage mock, replay or bench")
    return Smoke(args).run()


if __name__ == "__main__":
    sys.exit(main())
