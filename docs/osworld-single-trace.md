# OSWorld 轨迹回放 runbook（asdax 后端：单条 / 多条 + ublk 基线对比）

本文分两部分：

- **第一部分 · 操作步骤**：可直接复制执行的命令序列，每步只带一行预期结果。
- **第二部分 · 背景与说明**：每一步背后的机制、参数口径、判读方法与常见坑。
  按 `B0`–`B8` 编号，与步骤内的「见 B#」引用对应。

| 目的 | 步骤序列 |
| --- | --- |
| 只跑通单条轨迹 | 0 → 1 → 2.1 → 3 →（4）→ 5 → 8 → 9 |
| 覆盖多条 / 超分 | 上行基础上 + 6 |
| ublk 基线对比 | 上行基础上 + 2.2、7 |

---

# 第一部分 · 操作步骤

## 一键入口：检查 → mock → 单条回放 → 报告与 summary

只需要提供 **suite 仓库位置**一个必填参数（suite 仅提供 `agent_replay` runner 代码），
在 `dax` 仓库根目录执行。轨迹默认读仓库自带的 `traces/osworld/`（x86_64 选
`replays-x86`，aarch64 选 `replays-arm`），镜像名可省略，缺省按 guest 架构取
`traces/osworld/manifest.json`（x86_64 用 `-amd64`，aarch64 用 `-arm64`），也可作为
第二个位置参数显式传入：

```bash
dev/osworld-smoke.py /path/to/agent-workload-benchmark-suite
```

脚本自动完成：宿主与 suite 前置检查、`make artifacts release`、pmem 模板构建、独立
`asdax serve` 启停、runner `check`、mock 冒烟、真实单条回放、guest/宿主机/QEMU
内存采样、guest agent（vsock）采样、pmem/ublk pagecache 采样、CSV 与 HTML 报告，
以及成功/失败都落盘的 summary。镜像仍按 runbook 的方式由 `regctl` 直拉，不需要
Docker；root、x86_64（guest 只支持 KVM，需可用 `/dev/kvm`）或 aarch64、构建工具和
registry 凭据（如需）是宿主前提，不需要额外命令行参数。

默认行为面向快速功能冒烟：选择当前架构轨迹池中**步骤最少**的一条，加 `--skip-delays`，按
`/dev/kvm` 自动选择 `--accel kvm/tcg`（x86_64 guest 只支持 kvm），模板名为 `osworld-smoke`
（每次 `--force` 重建并保留），
API 使用随机空闲端口。首次运行可能包含完整编译和镜像拉取。需要保留录制等待时设
`OSWORLD_KEEP_DELAYS=1`；也可用 `OSWORLD_TRACES_DIR`（或 `--traces-dir`）、
`OSWORLD_IMAGE`、`OSWORLD_MODE`、`OSWORLD_TEMPLATE`、`OSWORLD_MEMORY`、`OSWORLD_SMP`、
`OSWORLD_DISK`、`OSWORLD_API_PORT`、`OSWORLD_PORT_RANGE`、
`OSWORLD_REQUEST_TIMEOUT_SEC`、`OSWORLD_COMMAND_TIMEOUT_SEC` 覆盖对应默认值；采样间隔
可用 `OSWORLD_GUEST_SAMPLE_INTERVAL_SEC`（默认 0.5 秒）和
`OSWORLD_HOST_SAMPLE_INTERVAL_SEC`（默认 2 秒）调整。

也可分阶段执行。给同一轮实验固定一个 `--output-dir` 作为实验根目录，单模式自动
写入其 `pmem/` 或 `ublk/` 子目录。各模式独立用 `run-config.json` 校验 suite、镜像
和模板参数，并把每次状态追加到对应子目录的 `stages.jsonl`：

```bash
S=/path/to/agent-workload-benchmark-suite
I='swr.cn-north-4.myhuaweicloud.com/kunpeng-ai/osworld-official-amd64:latest'  # aarch64 宿主换 -arm64:no-opencv
R=build/osworld-smoke/runs/osworld-demo
MODE=pmem  # 改成 ublk 即走单层 ublk rootfs，五阶段复用同一个 R

dev/osworld-smoke.py --stage check  "$S" "$I" -o "$R" --mode "$MODE"  # 只检查，不编译/拉镜像
dev/osworld-smoke.py --stage build  "$S" "$I" -o "$R" --mode "$MODE"  # 编译、模板、依赖、选轨迹
dev/osworld-smoke.py --stage mock   "$S" "$I" -o "$R" --mode "$MODE"  # 服务预检 + mock，结束停服务
dev/osworld-smoke.py --stage replay "$S" "$I" -o "$R" --mode "$MODE"  # 真实回放，结束停服务
# replay 失败后原地重跑：加 --force，删除旧 replay/ 与本次采样，保留配置和阶段历史
dev/osworld-smoke.py --stage report "$S" "$I" -o "$R" --mode "$MODE"  # 离线 CSV/HTML/summary
```

一键单轨迹也支持 `dev/osworld-smoke.py --stage all "$S" "$I" --mode ublk`。
上述命令实际读写 `R/$MODE/`，同一个 `R` 可分别保留各模式完整实验（2..3 个模式
并存，`ab` 一次全部对比）。传入已含
`run-config.json` 的旧单模式目录时继续原地读写；直接传 `R/ublk` 或 `R/pmem` 也可以。

`mock`/`replay` 可单独执行，但依赖 `build` 的模板和 Python 环境；`report` 不需要
root、模板、服务或网络。各阶段详细约定也写在脚本头部 docstring，可用
`dev/osworld-smoke.py --help` 查看选项。

`build` 默认通过 `asdax template build --customize` 执行
`dev/osworld-customize-rootfs.sh`：删掉镜像自带的 4.4 GiB `/swapfile` 并 mask
`swapfile.swap`（否则 pmem 下 `swapon` 触发 overlayfs 全量 copy-up，堵死
journal-flush 和桌面启动），并把 `osworld-desktop.service` 的 `TimeoutStartSec`
与 `prepare.sh` 等待 systemd 的上限放宽到 300 s（TCG 冷启动）；设
`OSWORLD_CUSTOMIZE=''` 可关闭。`replay`/`bench`/`report` 会把 prepare 步返回码
非 0 或 stdout 缺少 `OSWORLD_TASK_PREPARED` 判为失败，即使 runner 顶层
`succeeded=true`（否则 prepare 超时后 GUI 步全挂也会被统计成成功）。

### 多轨迹与不同并发

`all` 固定保持单轨迹流程；多轨迹用独立 `bench` 阶段。建议单轨迹确认镜像兼容后，
换一个输出目录构建，再一轮跑多个并发比：

```bash
R=build/osworld-smoke/runs/osworld-multi
dev/osworld-smoke.py --stage build "$S" "$I" -o "$R"
dev/osworld-smoke.py --stage bench "$S" "$I" -o "$R" \
  --base-count 2 --ratios 1,2,4 --repeats 1 --total-multiplier 1
dev/osworld-smoke.py --stage report "$S" "$I" -o "$R"
```

要直接测量 virtio-pmem 相对普通块设备 rootfs 的多沙箱内存收益，用 `ab` 一键跑两组：

```bash
R=build/osworld-smoke/runs/osworld-ab
dev/osworld-smoke.py --stage ab "$S" "$I" -o "$R" \
  --base-count 2 --ratios 1,2,4 --repeats 1 --total-multiplier 1
```

`ab` 自动构建并依次运行 `ublk` 基线和 `pmem` 实验组，runner 与并发参数完全一致。
ublk 将 OCI 各层扁平化为**单个 `rootfs.ext4`**，每沙箱一个 COW ublk 设备（稀疏
`rootfs-cow.raw`）叠加其上，guest 直接 rw 挂载、无 overlayfs，`--disk` 容量预留进
ext4；pmem 仍为 `rootfs.erofs + upper-pmem.ext4`。两组完整结果
分别在 `R/ublk/`、`R/pmem/`。两组 RAM 都使用同一个共享 buffered loop 块设备上的
`MAP_PRIVATE` 映射，避免把 RAM 后端差异混入 rootfs 收益。`R/comparison.md` 除各
模式峰值绝对值表外，按实验组分列 guest RAM PSS、pmem lower/upper/host PSS、
QEMU other/总 PSS 与 host used 差值，`comparison.json` 另含各项绝对值、RSS、
每 VM PSS、guest used/cache 首末峰值与增长量。`R/comparison.html`（自包含）与
`R/charts/*.svg` 用 venv 中的 matplotlib 生成各指标随并发变化的多模式折线对比图
（基线红色虚线，实验组实线）：收益 MiB 与百分比、宿主机/QEMU PSS、每 VM PSS、
guest mem_used/mem_cache 以及各并发批次的 PSS 时序叠加。
对 ab 根目录执行 `dev/osworld-smoke.py --stage report "$S" "$I" -o "$R"` 会重新
生成各组单模式报告并刷新上述对比图。默认对比（`--ab-modes ublk,pmem`）的节省定义为
**ublk − pmem**，正数表示 pmem 占用更少；`--ab-modes` 也接受三个模式
（如 `ublk,pmem,daxfs`，首个为基线，节省按实验组分别计算）。默认模板名为
`osworld-smoke-ublk` 和 `osworld-smoke`；显式 `OSWORLD_TEMPLATE` 在 ab 中作为
前缀并自动追加模式后缀。

也可单独运行基线，在其他阶段后加 `--mode ublk`（或设 `OSWORLD_MODE=ublk`）：

```bash
dev/osworld-smoke.py --stage build "$S" "$I" -o "$R" --mode ublk
dev/osworld-smoke.py --stage bench "$S" "$I" -o "$R" --mode ublk \
  --base-count 2 --ratios 1,2,4 --repeats 1 --total-multiplier 1
dev/osworld-smoke.py --stage report "$S" "$I" -o "$R" --mode ublk
```

`base-count=N`、`ratio=k` 表示 k 个执行进程、每进程最多 N 个 worker，RUNNING 上限
为 k×N；默认任务数也是 k×N，可用 total-multiplier 放大。默认 `N=2、ratios=1,2`，
TCG 不宜直接提高并发，耗时结论必须到 KVM 复测。脚本自动生成全部指向当前模板的
`benchmark-image-map.json`，不依赖 suite 原图里的 `osworld` 模板名。

`summary.json` 的 `benchmark.batches[]` 按每批 `started_at/completed_at` 对齐宿主采样，
给出 concurrency、running_peak、QEMU 总 RSS/PSS、guest RAM PSS/private/shared、
pmem lower/upper RSS/PSS、QEMU other PSS、每 VM RAM/总 PSS、host used 与各 backing
fincore 峰值；每批和全局均有 guest 汇总。跨 QEMU 合计 RAM PSS 表示 guest RAM 在
host 上的实际物理页分摊，pmem host PSS 表示 lower+upper 的 host 侧分摊；guest
envd used 则是 guest 内部逻辑用量。RSS 重复计算共享页，不能单独判收益。`ab` 按
ratio/repeat 对齐各组批次，按实验组分别输出「基线 − 实验组」的峰值差与百分比
（默认 ublk − pmem）；各项是独立峰值，
可能来自不同采样时刻，不能直接相加。正式容量结论应增加 repeats 并交替执行顺序。

单模式结果默认写到 `build/osworld-smoke/runs/<时间戳>-<pid>/<mode>/`（可用
`--output-dir` 指定实验根目录；`all` 要求模式子目录为空，分阶段调用复用同一模式
子目录）。以下产物均相对于该模式目录：

```text
run-config.json                 # 跨阶段输入、模板参数与轨迹选择
stages.jsonl                    # 每次阶段执行的历史
summary.json / summary.md       # 最近状态、失败阶段、回放计数、耗时与产物路径
logs/                          # 各阶段日志与 serve.log
mock/                          # 不起沙箱的解析与产物冒烟
replay/tasks/<任务>/replay-result.json
replay/command-timing.csv       # 每步耗时与 guest 内存变化
replay/envd-metrics.csv         # guest 周期 + 每步边界 mem_used/mem_cache
replay/index.html               # 自包含指标报告
host-metrics.csv                # 单轨迹 host/QEMU/fincore 总量
pagecache-metrics.csv           # 单轨迹 backing fincore 明细
benchmark/                     # 多轨迹 ratio/repeat、任务、CSV 与 HTML
benchmark-host-metrics.csv      # 多轨迹 host/QEMU 时序
benchmark-pagecache-metrics.csv # 多轨迹 backing fincore 明细
benchmark-image-map.json        # 全部指向当前模板的映射
ublk/ 与 pmem/                  # ab 各组独立完整结果（仅 ab，2..3 个模式目录并存）
comparison.json / comparison.md # ab 同并发各模式绝对值与逐实验组差值百分比（仅 ab）
comparison.html / charts/       # ab 各指标随并发的多模式折线对比图（仅 ab）
```

`pagecache-metrics.csv` 的 `kind` 区分 `pmem_lower`（共享 `rootfs.erofs`）、
`pmem_upper`（每沙箱 `upper-pmem.ext4`）、`ublk_rootfs`（单层 `rootfs.ext4`）、
`ublk_rootfs_cow`（每沙箱 `rootfs-cow.raw`）和 `ublk_memory_base`（模板 `memory.raw`）；
以 `sandbox_id/path` 追溯对象。ublk rootfs/cow direct-I/O 的 fincore 接近 0
是预期；ublk/pmem RAM 都没有 memory-cow 通道。host used 按
`MemTotal - MemAvailable` 汇总，另有 `MemTotal - MemFree`。QEMU 按本次服务的
进程树识别，并按 mem/pmem/upmem backend 拆出 RAM、pmem lower/upper 和 other 的
RSS/PSS；三类时序可用 `wall_ts` 对齐。summary 中直接看样本数、首尾值和峰值。
缺少 guest 周期样本、host 样本或当前模式必需的 pagecache 通道时，replay/bench
阶段都会明确失败，而不是静默产出空数据。

单阶段成功即返回 0；`all` 仅在真实回放成功且 HTML 报告生成后返回 0。TCG 结果仍只作
功能验证。下面的分步命令用于多轨迹、ublk A/B、双沙箱共享验证或单独排查某一阶段。

**执行目录约定**：两个仓库的 checkout 位置因机器而异，本文不写死任何绝对路径——
每个步骤标注了执行目录，命令一律用相对该目录的相对路径：

- 标注 **`dax`** 的步骤：在 agentsandbox-dax 仓库根目录执行（涉及 `target/…`、
  `build/…`、`dev/…`）。
- 标注 **`suite`** 的步骤：在 agent-workload-benchmark-suite 仓库根目录执行（只调
  `benchmark/…` runner；轨迹与 image-map 用 `D=/path/to/agentsandbox-dax` 指向
  `dax` 仓库自带的 `traces/osworld/`）。

## 步骤 0：前置检查（dax）

```bash
id -u                                        # 需 root（ublk / 挂载 / pagemap）
df -h . | tail -1                            # OSWorld 镜像大，确认仓库所在盘余量
command -v fincore ublk                      # 观测与 ublk 模式依赖
ls /dev/kvm 2>/dev/null && echo KVM || echo TCG   # 决定模板的 --accel
```

有 `/dev/kvm` 时，下文所有 `template build` 统一追加 `--accel kvm`（说明见 B3）。

## 步骤 1：编译（dax）

```bash
make artifacts    # qemu kernel initramfs ublk-daemon regctl erofs daxfs；首次含内核+QEMU 全量编译
make release      # target/release/asdax
```

预期：`. scripts/arch.sh` 后，`ls target/release/asdax build/bin/{$QEMU_EXE,envd-$ARCH_VARIANT,asdax-ublk-daemon,mkfs.erofs,mkdaxfs,regctl} build/kernel/Image build/initramfs.cpio.gz` 全部存在（`daxfs` 目标只编用户态 `mkdaxfs`，无需宿主内核头文件）。

## 步骤 2：制作模板（dax）

以下手工步骤用 `scripts/arch.sh` 按 guest 架构选择镜像、轨迹池与加速器
（x86_64 guest 只支持 KVM；aarch64 有 `/dev/kvm` 用 KVM，否则 TCG）：

```bash
. scripts/arch.sh
if [ "$GUEST_ARCH" = x86_64 ]; then
  OSW_IMAGE='swr.cn-north-4.myhuaweicloud.com/kunpeng-ai/osworld-official-amd64:latest'
  OSW_POOL=replays-x86
else
  OSW_IMAGE='swr.cn-north-4.myhuaweicloud.com/kunpeng-ai/osworld-official-arm64:no-opencv'
  OSW_POOL=replays-arm
fi
ACCEL=$([ -w /dev/kvm ] && echo kvm || echo tcg)
```

### 2.1 实验组（pmem 共享）

```bash
target/release/asdax template build \
  --image "$OSW_IMAGE" \
  --name osworld \
  --mode pmem --lower erofs --upper-pmem --accel "$ACCEL" \
  --memory 4G --smp 2 --disk 8G
```

### 2.2 基线组（ublk，做对比时才需要）

```bash
target/release/asdax template build \
  --image "$OSW_IMAGE" \
  --name osworld-ublk --mode ublk --accel "$ACCEL" \
  --memory 4G --smp 2 --disk 8G
```

### 2.3 核对

```bash
target/release/asdax template list
ls build/state/templates/osworld/        # meta.json memory.raw snapshot.vmstate rootfs.erofs
ls build/state/templates/osworld-ublk/   # 同上，lower 文件为 rootfs.ext4
```

## 步骤 3：启动服务（dax）

```bash
export NO_PROXY=localhost,127.0.0.1,::1 no_proxy="$NO_PROXY"
RUST_LOG=info target/release/asdax serve \
  --listen 127.0.0.1:8000 \
  --port-range 22000-24000
```

另开终端确认：

```bash
curl --noproxy '*' -fsS http://127.0.0.1:8000/health
```

## 步骤 4：预检（可选，suite）

```bash
D=/path/to/agentsandbox-dax
. "$D/scripts/arch.sh"
OSW_POOL=replays-$([ "$GUEST_ARCH" = x86_64 ] && echo x86 || echo arm)
E2B_API_KEY=local benchmark/agent_replay/.venv/bin/python \
  -m benchmark.agent_replay.runner check \
  --api-url http://127.0.0.1:8000 --template osworld

# mock 冒烟：不起沙箱，验证轨迹解析与产物生成
E2B_API_KEY=local benchmark/agent_replay/.venv/bin/python \
  -m benchmark.agent_replay.runner run --mode continuous \
  --trajectory "$D/traces/osworld/$OSW_POOL/af630914-714e-4a24-a7bb-f9af687d3b91.replay.json" \
  --template osworld --mock --event-loop asyncio --skip-delays \
  --output-dir benchmark/agent_replay/report/runs/osworld-mock
```

## 步骤 5：跑单条轨迹（suite）

```bash
D=/path/to/agentsandbox-dax
OSW_POOL=replays-$([ "$(uname -m)" = x86_64 ] && echo x86 || echo arm)
E2B_API_KEY=local benchmark/agent_replay/.venv/bin/python \
  -m benchmark.agent_replay.runner run \
  --mode continuous \
  --trajectory "$D/traces/osworld/$OSW_POOL/af630914-714e-4a24-a7bb-f9af687d3b91.replay.json" \
  --template osworld \
  --api-url http://127.0.0.1:8000 \
  --request-timeout-sec 300 --command-timeout-sec 600 \
  --no-observability \
  --sandbox-metrics \
  --output-dir benchmark/agent_replay/report/runs/osworld-single
```

预期：`tasks/<编号>-<轨迹名>/replay-result.json` 顶层 `succeeded=true`；输出根下有
`command-timing.csv`、`envd-metrics.csv`；每个 flag 的取舍见 B4。

## 步骤 6：跑多条轨迹（bench，suite）

```bash
D=/path/to/agentsandbox-dax
E2B_API_KEY=local benchmark/agent_replay/.venv/bin/python \
  -m benchmark.agent_replay.runner bench \
  --mode continuous \
  --trajectory-dir "$D/traces/osworld" \
  --image-map "$D/traces/osworld/image-map.json" \
  --api-url http://127.0.0.1:8000 \
  --request-timeout-sec 300 --command-timeout-sec 600 \
  --no-observability --sandbox-metrics \
  --base-count 4 \
  --output-dir benchmark/agent_replay/report/runs/osworld-bench
```

预期：实验目录含 `trajectory-selection.json` 与 `ratio-01/repeat-01/{task-plan.json,
batch-summary.json, tasks/…}`，结束自动汇总 `benchmark-report.json`、
`ratio-summary.csv`、`trajectory-detail.csv`。规模参数见 B5；`--base-count 18` 一轮
覆盖全池。

## 步骤 7：基线对比（A/B 两组，suite）

### 7.1 单条 A/B

```bash
D=/path/to/agentsandbox-dax
OSW_POOL=replays-$([ "$(uname -m)" = x86_64 ] && echo x86 || echo arm)
R="benchmark/agent_replay/.venv/bin/python -m benchmark.agent_replay.runner run"
T="$D/traces/osworld/$OSW_POOL/af630914-714e-4a24-a7bb-f9af687d3b91.replay.json"

E2B_API_KEY=local $R --mode continuous --trajectory "$T" \
  --template osworld-ublk --api-url http://127.0.0.1:8000 \
  --request-timeout-sec 300 --command-timeout-sec 600 --no-observability --sandbox-metrics \
  --output-dir benchmark/agent_replay/report/runs/osworld-single-ublk

E2B_API_KEY=local $R --mode continuous --trajectory "$T" \
  --template osworld --api-url http://127.0.0.1:8000 \
  --request-timeout-sec 300 --command-timeout-sec 600 --no-observability --sandbox-metrics \
  --output-dir benchmark/agent_replay/report/runs/osworld-single-pmem
```

### 7.2 多沙箱 A/B（同一工作集 × N 台）

```bash
D=/path/to/agentsandbox-dax
OSW_POOL=replays-$([ "$(uname -m)" = x86_64 ] && echo x86 || echo arm)
W=/tmp/osw-one; mkdir -p "$W"
\cp -f "$D/traces/osworld/$OSW_POOL/af630914-714e-4a24-a7bb-f9af687d3b91.replay.json" "$W/"
B="benchmark/agent_replay/.venv/bin/python -m benchmark.agent_replay.runner bench"

# 实验组：绑 osworld（pmem）
echo '{"af630914-714e-4a24-a7bb-f9af687d3b91.replay.json": "osworld"}' > "$W/image-map.json"
E2B_API_KEY=local $B --mode continuous --base-count 4 \
  --trajectory-dir "$W" --image-map "$W/image-map.json" \
  --api-url http://127.0.0.1:8000 --request-timeout-sec 300 --command-timeout-sec 600 \
  --no-observability --sandbox-metrics \
  --output-dir benchmark/agent_replay/report/runs/osw-n4-pmem

# 基线组：只换 image-map 里的模板名，其余逐字不动
echo '{"af630914-714e-4a24-a7bb-f9af687d3b91.replay.json": "osworld-ublk"}' > "$W/image-map.json"
E2B_API_KEY=local $B --mode continuous --base-count 4 \
  --trajectory-dir "$W" --image-map "$W/image-map.json" \
  --api-url http://127.0.0.1:8000 --request-timeout-sec 300 --command-timeout-sec 600 \
  --no-observability --sandbox-metrics \
  --output-dir benchmark/agent_replay/report/runs/osw-n4-ublk
```

对齐要求（两组必须逐字一致的部分）见 B6；跑完后按 B6 的读数表核对。

## 步骤 8：观测采集

### 8.1 宿主采样循环（dax；run 期间在另一个终端后台跑）

```bash
. scripts/arch.sh
IMG=build/state/templates/osworld/rootfs.erofs
LOG=/tmp/osworld-host-mem.log
while :; do
  ts=$(date +%s)
  fc=$(fincore -n -b "$IMG" | awk '$1 ~ /^[0-9]+$/ {print $1}')
  rss=$(for p in $(pgrep -f "$QEMU_EXE.*rootfs.erofs"); do
          awk '/^Rss:/ {print $2}' /proc/$p/smaps_rollup 2>/dev/null
        done | awk '{s+=$1} END {print s+0}')
  echo "$ts fincore_bytes=$fc qemu_rss_total_kib=$rss" >> "$LOG"
  sleep 2
done
```

结束 `Ctrl-C`；日志按时间戳与 runner 的 `envd-metrics.csv`（`wall_ts` 列）对齐，
判读见 B7.2。

### 8.2 fincore 冷 / 热检查（dax）

```bash
IMG=build/state/templates/osworld/rootfs.erofs
python3 -c "import os,sys; fd=os.open(sys.argv[1],os.O_RDONLY); os.posix_fadvise(fd,0,0,os.POSIX_FADV_DONTNEED); os.close(fd)" "$IMG"
fincore -n -b "$IMG"    # before：应≈0
# … guest 读过之后（步骤 5 / 8.3 / 8.4）：
fincore -n -b "$IMG"    # after：≈ 被读工作集；第二台 guest 读后不再增长
```

### 8.3 双沙箱共享检查（dax；pagemap PFN 交集，需 root）

```bash
uv run --with e2b==2.46.0 python3 - <<'EOF'
import importlib.util, os
from pathlib import Path
spec = importlib.util.spec_from_file_location(
    "smoke", Path("dev/pmem-shared-smoke.py").resolve())
smoke = importlib.util.module_from_spec(spec); spec.loader.exec_module(smoke)
from e2b import Sandbox

tpl = "osworld"
img = Path("build/state/templates") / tpl / "rootfs.erofs"
URL = "http://127.0.0.1:8000"
OPTS = dict(api_key="local", api_url=URL, sandbox_url=URL, timeout=3600)
WORKLOAD = "cat /usr/bin/* > /dev/null; grep -E '^(Cached|MemFree):' /proc/meminfo"

fd = os.open(img, os.O_RDONLY); os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED); os.close(fd)
print(f"fincore before: {smoke.fincore_mib(img):.1f} MiB")

boxes = []
try:
    for name in ("A", "B"):
        sb = Sandbox.create(template=tpl, **OPTS)
        boxes.append(sb)
        out = sb.commands.run(WORKLOAD, user="root", timeout=600).stdout
        print(f"guest {name}:", out.replace("\n", " | "))
        print(f"fincore after {name}: {smoke.fincore_mib(img):.1f} MiB")
    pids = smoke.qemu_pids(img)
    print("qemu pids:", pids)
    a, b = (smoke.pmem_pfns(p, img) for p in pids[:2])
    shared = sum((a & b).values()) * os.sysconf("SC_PAGE_SIZE") / 2**20
    print(f"shared PFN bytes: {shared:.1f} MiB")
finally:
    for sb in boxes:
        sb.kill()
EOF
```

预期：`fincore after A ≈ after B`（不再增长）、`shared PFN bytes > 0`。判读见 B7.2。

### 8.4 guest 内存读数（dax）

```bash
uv run --with e2b==2.46.0 python3 - <<'EOF'
from e2b import Sandbox
URL = "http://127.0.0.1:8000"
sb = Sandbox.create(template="osworld", timeout=3600,
                    api_key="local", api_url=URL, sandbox_url=URL)
for cmd in ("grep -E '^(MemTotal|MemFree|Cached):' /proc/meminfo",
            "cat /usr/bin/* > /dev/null; grep Cached: /proc/meminfo",
            "dmesg | grep -c materialized"):
    print("$", cmd)
    print(sb.commands.run(cmd, user="root", timeout=600).stdout)
sb.kill()
EOF
```

预期：`Cached` 读取前后基本不动、`materialized` ≈ 触达字节 ÷ 256 KiB。判读见 B7.3。

### 8.5 出报告（suite）

```bash
V=benchmark/agent_replay/.venv/bin/python
# 新跑的 run 已自动生成 command-timing.csv / envd-metrics.csv；历史目录可补生成：
$V -m benchmark.agent_replay.report.command_timing <run-dir>
$V -m benchmark.agent_replay.report.envd_metrics_csv <run-dir>
# 汇总为自包含 HTML（内存/CPU 时序、逐命令柱状、跨 run 聚合）：
$V -m benchmark.agent_replay.runner metrics-report <run-dir>
```

## 步骤 9：清理（dax）

```bash
target/release/asdax sandbox list
target/release/asdax sandbox delete <sandbox-id>            # kill 同一命令
target/release/asdax template delete osworld osworld-ublk   # 沙箱仍在用时会拒绝
```

run/bench 产物（`benchmark/agent_replay/report/runs/<dir>/`）保留备查；复跑用新
目录或 `--reuse` 匹配既有计划。

---

# 第二部分 · 背景与说明

## B0 全景：两个仓库与数据流

| 仓库 | 角色 |
| --- | --- |
| `agentsandbox-dax`（本仓库，`dax`） | `asdax`：E2B 兼容沙箱服务（QEMU 快照模板 + 跨沙箱共享宿主机 page cache 的 rootfs），本 runbook 的**后端** |
| `agent-workload-benchmark-suite`（`suite`） | `benchmark/agent_replay` runner：按轨迹 JSON 逐条向 E2B SDK 发命令（轨迹池与 image-map 自带在 `dax` 仓库的 `traces/osworld/`，与 suite 的 `artifacts/osworld/traces/` 一致） |

数据流：`runner run/bench` → E2B SDK 2.46.0 → `asdax serve`（127.0.0.1:8000）→
恢复模板快照的 QEMU → guest 内 envd 执行命令。

前提与边界：

- 本机 aarch64、无 `/dev/kvm` → 默认 TCG，只做**功能验证**；内存与耗时结论必须到
  KVM 机器上按 `--accel kvm` 重建模板复测（快照与加速器绑定，不可复用）。
- asdax 只支持 continuous 生命周期；`pause-resume` 模式不可用。
- OSWorld 这类大型桌面镜像在 asdax 上**尚未做过兼容性专项验证**（见 README「当前能力
  与限制」）——步骤 5 的单条回放本身就是验证手段，第一步 `prepare.sh` 不通即镜像
  init/桌面环境不兼容。

## B1 负载特征与判定口径

（按 18 条 ARM 轨迹实测）

- 每条轨迹第一步是 `bash /opt/osworld/prepare.sh --task <uuid>`（准备任务环境），
  其后每步是打在沙箱自己 `:0` 桌面上的 `runuser -u user -- python3 <pyautogui 脚本>`。
  负载不访问外部服务，**不需要** `--target-host`。
- 单条 **8–42 步**（18 条合计 342 步；套件 `artifacts/osworld/README-zh.md` 写的
  「每条 342 步」实为合计数），录制思考时间每条 **7–14 分钟**（轨迹内 `delay_time`）。
- 判定是 `exit_code == 0 and not timed_out`（性能压测负载，不校验任务对错，不跑 LLM）。
- 轨迹池在 `traces/osworld/`，由 runner 按本机 `platform.machine()` 依 `dataset.yaml`
  选 `replays-arm` / `replays-x86`，本机架构无对应池直接报错。

## B2 编译说明

- `make artifacts` 覆盖 `qemu kernel initramfs ublk-daemon regctl erofs daxfs`
  七个目标（`daxfs` 为 patched 用户态 `mkdaxfs`，无需宿主内核头文件），
  `make release` 出 `target/release/asdax`；首次构建含内核 + QEMU 全量编译。
- 快速自检：`make check-workspace && make test-workspace`。
- `scripts/mk-testroot.sh` 的 BusyBox 根只在做最小冒烟时才需要，OSWorld 流程用不到。
- 用 `make -C <agentsandbox-dax 根目录> <target>` 从任意目录调用；在子目录裸跑
  `make` 会报 no rule（内核源码树里更会调到内核自己的 Makefile）。

## B3 模板与两种模式

**asdax 构建不走 Docker、不走 AENV**：`regctl` 直接从 registry 拉该平台 manifest 与
层 blob（认证沿用 docker 凭据配置），逐层应用（含 OCI whiteout）后按 `--lower` 指定
格式做只读 lower。套件里的
`artifacts/osworld/images/{download-images.sh,build-template.py}` 是 AgentENV 服务的
模板路径（docker tag/push + `aenv pull`），本流程不要执行它们。

参数口径：

- **镜像与 guest 必须同架构**：guest 架构跟随宿主（`ASDAX_GUEST_ARCH` 可覆盖），
  x86_64 宿主用 `osworld-official-amd64:latest`，aarch64 宿主用
  `osworld-official-arm64:no-opencv`；两池轨迹（`replays-arm` / `replays-x86`）
  与镜像架构必须配套。
- `--smp 2 --memory 4G` 对齐 AENV 模板默认（`build-template.py` 的 `--cpu 2
  --memory 4096`）；`--disk 8G` 是每沙箱可写 upper 的容量，稀疏文件，只按内容占空间。
- 手工流程模板名固定用 `osworld`，与 `traces/osworld/image-map.json` 一致——单条
  `run` 显式传 `--template` 不强求同名，但 `bench` 绑定全靠 image-map，必须同名；
  用 `dev/osworld-smoke.py` 时模板名默认 `osworld-smoke[-ublk|-daxfs]`，image-map 自动改写。
- 镜像大：首次构建要拉全部层 + `mkfs.erofs`；镜像按 manifest digest 缓存在
  `build/state/cache/`，同镜像重建直接链缓存 lower。
- 快照绑定内核 Image 与 QEMU 参数：改动内核/QEMU 后模板必须 `--force` 重建；TCG 与
  KVM 快照互不兼容，换机器（或本机出现 `/dev/kvm`）要重建，届时两个模板都加
  `--accel kvm`。

两种模式的机制差异（基线对比的物理基础，详见 B6）：

- **pmem（实验组）**：rootfs 做成 `rootfs.erofs`，N 台沙箱的 QEMU 以
  `share=on,readonly=on` 共享映射同一文件作 virtio-pmem0（guest 以
  `erofs -o ro,dax=always` 挂载，FS-DAX 读直接落宿主机 page cache，单份驻留）；
  每台沙箱的写入落在自己私有的第二块 pmem1（`share=on,readonly=off`，guest 以
  `ext4 -o rw,dax=always` 挂为 overlay upper）；guest 内 overlayfs 组合，全程无
  virtio-blk。
- **ublk（基线组）**：单层 rootfs（AgentENV 风格）——每沙箱一个 COW ublk 设备
  （稀疏 `rootfs-cow.raw`）叠加在模板共享的 `rootfs.ext4` 上，guest 直接
  `mount -o rw /dev/vda`，无 lower/upper、无 overlayfs；`--disk` 容量已预留进
  模板 ext4 的空闲空间。

## B4 单条回放参数与结果判读

| flag | 为什么 |
| --- | --- |
| `--mode continuous` | asdax 未实现 pause/resume，只能 continuous |
| `--command-timeout-sec 600` | 套件默认 300s 已按该负载验证；TCG 下桌面操作慢，按需再上调。0 关闭超时 |
| `--no-observability` | runner 默认启动的宿主机监控（`spotbox_monitor.py`）面向 AgentENV/Firecracker（`fc_*` 序列、`SNAP_BASE` 快照目录、overlaybd），对 asdax 只有 host 级指标有意义；宿主侧观测改用步骤 8 的采样 |
| `--sandbox-metrics` | 打开 guest 侧观测（B7.1），不影响计时口径 |
| `--skip-delays`（可选） | 去掉录制思考时间，把单条从 ≈7 分钟压到纯执行时长；改变请求密度，对比实验两组必须一致 |
| `--drop-caches-every N`（可选） | 每第 1、N+1、2N+1… 条命令前在 guest 内 `sync; echo 1 > /proc/sys/vm/drop_caches`，做冷缓存对照；成本单独记在 `steps[i].drop_caches_sec`，不进命令耗时 |
| `--request-timeout-sec` | 单次 API 请求（含创建）的超时；创建 >180s 服务端会主动报错并清理 |

期望结果与产物：

- 任务目录 `tasks/<编号>-<轨迹名>/replay-result.json` 顶层 `succeeded=true`（= 回放
  完成，不等价于每条命令零退出；pyautogui 步骤的正常非零退出会原样记录）。
- `tasks/<…>/run.log`、批级 `job.log`；开 `--sandbox-metrics` 时输出根下自动生成
  `command-timing.csv` 与 `envd-metrics.csv`。
- 时长预期：录制延迟 ≈7 分钟 + TCG 每步数秒到数十秒的执行开销；KVM 机器另测。
- **第一次跑即镜像兼容性验证**：卡在第一步 `prepare.sh` 或桌面无响应时，看任务
  `run.log` 的步骤 stdout/stderr，以及沙箱串口日志 `console.log`（guest 内核/PID 1 侧：
  存活沙箱在 `build/state/sandboxes/<id>/console.log`，沙箱删除后移到
  `build/state/sandbox-logs/<id>/console.log`）。

## B5 bench 参数与并发约束

规模参数（可省，默认 `--ratios 1 --repeats 1`）：

| 参数 | 语义 |
| --- | --- |
| `--base-count N` | 槽位数：取自然排序前 N 条轨迹（不足循环补齐），任务并发与 RUNNING 沙箱上限均为 N；`--base-count 18` 一轮覆盖全池 |
| `--ratios 1,2,4` | 超分倍数列表，每个倍数一轮；ratio k 启动 k 个执行进程、每进程 ≤N 个 worker，并发与 RUNNING 上限 k×N |
| `--repeats R` | 每个倍数重复 R 轮 |
| `--total-multiplier M` | 每轮任务数 = M×k×N（默认 M=1），不足循环补齐 |
| `--cooldown-sec` / `--launch-interval-sec` | 轮间冷却 / 全局任务启动准入间隔 |
| `--dry-run` / `--reuse` | 只校验输入并落盘实验计划，不连服务 / 按匹配的既有计划续跑 |

产物按实验目录组织：`trajectory-selection.json` →
`ratio-XX/repeat-YY/{task-plan.json, batch-summary.json, tasks/<任务>/…}`，结束时
自动汇总 `benchmark-report.json`、`ratio-summary.csv`、`trajectory-detail.csv`；
开了 `--sandbox-metrics` 时 `command-timing.csv` / `envd-metrics.csv` 覆盖全部
ratio/repeat 任务。实验身份含 mock/loop/delay 设置，不同设置的结果不能 `--reuse`。

asdax 侧的并发约束：

- **端口段**：每台沙箱占一个 envd 转发端口，`serve --port-range` 要 ≥ 峰值并发
  （RUNNING 上限 k×N）。步骤 3 的 `22000-24000` 够约 2000 台，超分前按需再放大。
- **宿主资源**：每台沙箱是一台 QEMU（guest RAM 4G 以共享块设备的私有映射实现
  COW，干净 base 页共享、写入页为各 VM 私有匿名页；upper-pmem 8G 稀疏）。本机
  TCG 每台 2 个 vCPU 全靠宿主核模拟，实际并发
  2–4 台为宜；384 槽这类规模必须到 KVM 机器跑。
- 模板可被任意多台沙箱同时使用；`template delete` 在还有沙箱占用时会被拒绝
  （`bench` 收尾会清理自己创建的沙箱）。
- 判定与单条一致：任务 `succeeded` = 回放完成；排查先看 `tasks/<…>/run.log` 与
  对应沙箱 `console.log`（沙箱删除前在 `build/state/sandboxes/<id>/`，删除后在
  `build/state/sandbox-logs/<id>/`，默认保留最新 200 份）。

## B6 基线对比原理与预期

要回答的问题是「rootfs 文件页跨沙箱共享到底省多少」。

- **基线组 `--mode ublk`（单层 COW rootfs）**：每沙箱一个 COW ublk 设备叠加在同
  模板共享的 `rootfs.ext4` 上（ublk server 对 origin/cow 走 O_DIRECT），guest 直接
  rw 挂载这唯一的一块盘，**guest 自己维护 page cache**——每个 guest 读过的文件页
  都填在各自 guest RAM 里（写入触发 COW，落在每沙箱私有的稀疏 cow 文件），N 台沙箱
  读同一份文件就是 N 份。宿主 page cache 不参与，`fincore` 恒 ≈0。
- **实验组 `--mode pmem`**：文件页留在宿主机 page cache（QEMU 共享映射 `rootfs.erofs`），
  全组只付一份，guest 只付 vmemmap 物化。

两组共享同一内核/QEMU 构建与镜像；模板 RAM 都复用同一个 buffered loop 块设备，
各 QEMU 以 `MAP_PRIVATE` 映射，干净 base 页共享、写入后产生私有匿名页。RAM 后端
不再是 A/B 变量，内存差按 RAM、pmem lower/upper 和 QEMU other 分项解释。

步骤 7 的对齐清单依据：

- 同 `--accel`、两套模板资源参数一致：快照与资源都在模板里锁定，任何一项不同都会
  混入非 rootfs 因素。
- runner flags 一致（`--skip-delays`、`--drop-caches-every`、`--sandbox-metrics`）：
  它们改变负载模型与观测口径。
- 每轮沙箱都是快照新建，guest 侧天然冷启动；宿主侧跑前对各自 lower 文件做 fadvise
  驱逐，保证 fincore 基线同为 ≈0。
- 内存测量（fincore / PFN / COW 增量这类结构性指标）TCG 上即可做；步耗时类性能
  数字必须 `--accel kvm` 重建两套模板后复测。

读数与预期：

| 指标 | ublk 基线预期 | pmem 预期 | 采集 |
| --- | --- | --- | --- |
| host `fincore`（lower 文件） | ≈0 且不随读取增长（O_DIRECT 绕过宿主 page cache） | ≈ 工作集 W 单份驻留；第二台读后不再增长 | 步骤 8.2 / 8.3 |
| guest `Cached` 增量 | ≈ 读取量，每台各自涨 | ≈0（平坦） | 步骤 8.4 / B7.1 的 `mem_cache_*` 列 |
| Σ QEMU RAM private RSS 增量 | ≈ N×W（page cache 填进各自 guest RAM） | ≈ N×(触达 pmem × 16 KiB/MiB) + 噪声 | host CSV 的 RAM VMA 分项 |
| Σ QEMU pmem host PSS | 0 | 共享 lower 约 W，私有 upper 按实际写入增长 | host CSV 的 pmem VMA 分项 |
| 跨 QEMU pagemap PFN 交集 | 无 rootfs 文件 VMA，交集 0 | >0 | 步骤 8.3 |
| guest dmesg `materialized` | 0 | = 触达字节 ÷ 256 KiB | 步骤 8.4 |

- 收益口径：`N×W −（W + N×vmemmap 物化）`。N 越大、工作集越重叠，差距越大；
  N=1 时总量近似持平（文件页从 guest RAM 挪到宿主 page cache），变化是 guest RAM
  余量变大。
- 工作集 W 不要逼近 guest RAM（4G）：页回收会把两组差异一起抹掉；用较小的读取集
  或 `--drop-caches-every` 控制增长。
- 本仓库 busybox 冒烟的参照值：2 GiB pmem 注册即省 ≈32 MiB vmemmap；256 MiB 缺页
  付 ≈4 MiB 物化 + 页表、dmesg 256 次 `materialized`。OSWorld 桌面镜像工作集大且
  重叠度高（同一套桌面与库），预期差距更显著。

## B7 观测判读详解

### B7.1 runner 自动落盘的 guest 观测（`--sandbox-metrics`）

随步骤 5/6/7 的 run/bench 自动产生，产物都在输出目录里：

- 每步 `replay-result.json` 的 `steps[i].sandbox`：`guest_wall_sec` vs 宿主侧
  `elapsed_sec`（差值大 = 慢在 API/envd 下发，不在 guest）；action 子树
  `cmd_cpu_sec`；`cpu_pct` 里 `steal`（宿主 vCPU 超分挤占）、`iowait`（存储争用）；
  `load1`/`procs_running`。
- 每步 `steps[i].envd_metrics = {pre, post}` + 周期层（默认 0.5s）：guest `/proc`
  口径的 `mem_used` / `mem_cache` 字节序列，两个时钟（guest `envd_ts` 与 runner
  `wall_ts`）可与宿主侧采样对齐。
- `command-timing.csv`：每步一行，含 `mem_used_pre/post/delta/peak_gib` 与
  `mem_cache_pre/post/delta/peak_gib`——drop-caches 步后 cache 列应见塌陷再回升；
  `mem_used_delta` 连续为正 = 累积/泄漏；`peak` 明显大于 `post` = 步内冲高回落。
- `envd-metrics.csv`：全分辨率原始序列（每样本一行）。

历史目录补生成与汇总命令见步骤 8.5。

### B7.2 宿主机 pagecache 共享观测

观测对象是模板 lower 镜像 `build/state/templates/osworld/rootfs.erofs`——pmem 模式
下 guest FS-DAX 的读写直接落在这份文件被 QEMU 映射的宿主机 page cache 页上。

- **fincore 判据**（步骤 8.2）：冷基线 ≈0 → 第一台 guest 读完 ≈ 被读工作集 →
  第二台 guest 读完 `after_B < after_A + 4MiB` = 镜像只驻留一份，不是每 guest 一份。
- **pagemap 判据**（步骤 8.3）：按「可执行文件为当前 guest 架构的 `qemu-system-*` 且 cmdline 含镜像路径」
  定位 QEMU pid（`qemu_pids()`），读 pmem backend VMA（`/proc/<pid>/maps` 中路径
  等于镜像文件的行），逐页查 `/proc/<pid>/pagemap` 取 PFN（`pmem_pfns()`），两台的
  PFN 交集字节数 > 0 即共享成立。这套函数在 `dev/pmem-shared-smoke.py` 里；
  `dev/pmem-shared-smoke.sh` 是同一套判据的最小完整样例（自建 busybox 模板演示
  全流程）。本机内核把 pagemap PFN 清零（跨 user namespace 判定）时退回判据：
  两台 QEMU 在该 VMA 上的 smaps 驻留一致 + 映射为 `MAP_SHARED`（`rw-s`/`r--s`）。
- **采样循环期望形态**（步骤 8.1）：`fincore_bytes` 随 guest 读取爬升后**不随第二台
  沙箱启动再翻倍**；`qemu_rss_total_kib` 的增量主要是模板 RAM 与每沙箱脏页，而不是
  重复的文件页。
- **每沙箱私有账本**：
  - guest RAM：ublk/pmem 不创建 `memory-cow.raw`；host CSV 的 RAM VMA PSS 看实际
    物理页分摊，private/shared RSS 分别看私有写页与共享 base 页。
  - `build/state/sandboxes/<id>/upper-pmem.ext4`（`--upper-pmem` 时）：该沙箱私有
    pmem1 的 backing，overlay 写入直接落在这份文件的页上，天然按沙箱隔离。

### B7.3 guest 内存与 vmemmap 细账

- **guest page cache 应保持平坦**：FS-DAX 读不填 guest 自己的 page cache（步骤 8.4
  的两次 `Cached` 读数）。
- **定量内存读数前先压噪声**：`MemFree` 净值会被回写/回收抵消，读数前在 guest 内
  `sync; echo 3 > /proc/sys/vm/drop_caches`，定量结论改用 dmesg 计数。
- **vmemmap 物化计数**（内核 `patches/kernel/0002–0005`，pmem 共享 vmemmap）：
  `dmesg | grep -c materialized`——共享模式下 DAX 缺页按 256 KiB/次物化私有
  struct page 元数据；「缺页字节数 ÷ 256 KiB」应与计数一致，经典内核恒为 0。
- 对照基线的 A/B 生成用 `scripts/kernel-ab.sh 0005`（基线 Image 存
  `build/ab/0005-*/Image`，跑完自动还原规范内核）；TCG 即可做功能级 A/B，数字上
  KVM 机器复测。

## B8 常见坑

| 坑 | 处理 |
| --- | --- |
| 代理环境劫持 127.0.0.1 | `export NO_PROXY=localhost,127.0.0.1,::1 no_proxy="$NO_PROXY"`；curl 加 `--noproxy '*'` |
| `bench` 高并发时创建沙箱报端口相关错误 | 每台沙箱占一个 envd 转发端口，`serve --port-range` 要 ≥ 峰值并发（k×N），如 `--port-range 22000-24000` |
| 基线 bench 跑到了 pmem 模板（或反之） | `bench` 没有 `--template`，绑定全靠 `--image-map`；基线组必须用换成 `osworld-ublk` 的 image-map 副本，输出目录分开 |
| 两组对比数字不可比 | 模板资源参数（`--accel/--memory/--smp/--disk`）与 runner flags（`--skip-delays`、`--drop-caches-every`）逐字一致；宿主侧先 fadvise 驱逐 lower 文件；步耗时结论只能在 KVM 上出 |
| bench 中途失败留下残留沙箱 | `asdax sandbox list` 逐个 `delete`；模板被占用时 `template delete` 会拒绝，先清沙箱 |
| 创建沙箱超 180 s 报错 | 服务端有硬超时并清理资源；`RUST_LOG=debug asdax serve` 看卡在 devices/QMP/snapshot/envd 哪一段 |
| `bench` 报模板不存在 | `--image-map` 绑定的模板名必须恰好是 `osworld`；单条 `run` 不受限 |
| runner 报本机架构无轨迹池 | 池按 `platform.machine()` 选（runner 与本工具的 `select_trajectory` 同映射），x86_64 宿主走 `replays-x86`、aarch64 走 `replays-arm`；`traces/osworld/dataset.yaml` 缺对应池会直接报错 |
| 换了内核/QEMU 后沙箱起不来或行为怪 | 快照绑定内核与 QEMU 参数，模板 `--force` 重建；TCG/KVM 快照互不通用 |
| `prepare.sh` 卡在 100 s 超时、pmem `df /` 多出 4.2 GiB | 镜像自带 `/swapfile` 在 pmem overlayfs 下被 `swapon` 全量 copy-up；用默认的 `dev/osworld-customize-rootfs.sh` 重建模板，勿用 `OSWORLD_CUSTOMIZE=''` |
| TCG 跑完的耗时/内存数字 | 只能当功能验证；性能结论必须 `--accel kvm` 重建模板后重测 |
| `--skip-delays` 后与旧结果不可比 | 它改变负载模型；对比实验两组设置必须一致，且用新输出目录（实验身份含 mock/loop/delay 设置） |
| 套件 README 里的 AENV 命令 | `aenv pull`、`build-template.py`、`sites.sh` 等都是 AgentENV 路径；asdax 流程只用到第一部分列出的命令 |
| shell 里 `rm`/`cp` 卡住 | 本机 alias 带 `-i`，脚本一律 `rm -f` / `\cp -f` |
| 在子目录裸跑 `make` | 用 `make -C <agentsandbox-dax 根目录> <target>`；内核源码树里裸跑会调到内核自己的 Makefile |
