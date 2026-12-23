# 统一回放 / 压测 / A/B 对比框架（OSWorld 与 SWE-bench）

仓库的回放压测 harness 抽成了**数据集无关引擎 + 数据集 Profile** 两层，OSWorld 与
SWE-bench 共用同一套阶段编排、serve 生命周期、模板复用检查、采样器与对比报告。
外部 `agent-workload-benchmark-suite`（下称 `$S`）只提供 `benchmark/agent_replay`
runner 代码与报告生成模块，模板、轨迹、image map、采样与 A/B 报告全部来自本仓库。

## 入口

- 统一入口：`dev/replay-bench.py --dataset {osworld,swe-bench} "$S" ...`（默认 `--dataset osworld`）。
- 旧入口兼容：`dev/osworld-smoke.py` 等价于 `dev/replay-bench.py --dataset osworld`，保留全部
  `OSWORLD_*` 环境变量、默认模板名、默认 customize 脚本与产物目录。
- 代码位置：`dev/replaybench/`：
  - `common.py`：常量、解析器、`prepare_failure`（OSWorld `prepare.sh` 验收）。
  - `sampler.py`：宿主 `/proc/meminfo`、`/proc/stat`、QEMU 分 VMA RSS/PSS（按 `memory-backend-file`
    的 `id` 映射 `pmem_lower`/`pmem_upper`/`pmem_backing`）、ublk daemon CPU、模板/沙箱 COW 文件 fincore。
  - `agent_sampler.py`：经 asdax `/sandboxes/{id}/agent` vsock 通道在 guest 内读
    `/proc/meminfo /proc/vmstat /proc/stat`，不依赖镜像是否安装 OSWorld。
  - `stages.py`：`check/build/mock/replay/bench/ab/report` 阶段与模板新鲜度检查（`StageMixin`）。
  - `report.py`：单模式汇总与 A/B 对比报告 `comparison.json/md/html` 与 SVG 折线图（`ReportMixin`，
    只读产物可离线重算）。
  - `profiles/`：`base.py`（`DatasetProfile` 接口与 `TemplateSpec`）、`osworld.py`、`swebench.py`。

## 两个数据集的差异（全部封装在 Profile 内）

| 维度 | `osworld` | `swe-bench` |
| --- | --- | --- |
| 轨迹池 | `traces/osworld/`，`dataset.yaml` `trajectory_dirs` 按架构选 `replays-x86` / `replays-arm` | `traces/swe-bench/replays/`（仅 x86_64），`manifest.json` 逐轨迹绑定镜像 |
| 模板数量 | 每模式 1 个模板，所有轨迹共用 | 每条选中轨迹每模式 1 个模板（55 条 × N 模式） |
| 默认模板名 | `osworld-smoke`（pmem）/ `osworld-smoke-ublk` / `osworld-smoke-daxfs` | `manifest` 的 `name`（daxfs）/ `<name>-ublk` / `<name>-pmem` |
| 默认模式 / ab 默认模式 | `pmem` / `ublk,pmem` | `daxfs` / `ublk,daxfs` |
| daxfs 构建参数 | `--lower erofs --backing-pmem`（overlay pool 用 asdax 默认） | `--lower erofs --backing-pmem --overlay-pool <manifest 值>` |
| ublk / pmem 构建参数 | ublk `--lower ext4`；pmem `--lower erofs --upper-pmem` | 同左（可用 `--customize` 覆盖默认 customize） |
| virtio-balloon / FPR（QEMU / Firecracker） | 默认关闭；加 `--balloon` 开启，`--fpr-order` 默认 6 | 同左 |
| 默认 customize | `dev/osworld-customize-rootfs.sh`（去 swap、放宽桌面/prepare 超时） | 无（`--customize` 或 `SWB_CUSTOMIZE` 指定） |
| 默认 guest 资源 | 4G / smp 2 / disk 8G | memory 取 manifest（默认 4G）/ smp 2 / disk 20G |
| 默认 bench 子命令 | `--bench-kind bench` | `--bench-kind developer` |
| 默认跳过录制延迟 | `skip-delays`（`OSWORLD_KEEP_DELAYS=1` 关闭） | `mock/replay/all` 默认跳过；`bench`/`ab` 默认保留 `delay_time` 实时放样（可 `--skip-delays`/`--keep-delays` 显式指定） |
| 单轨迹验收 | `succeeded` + `prepare.sh` rc=0 且输出 `OSWORLD_TASK_PREPARED` | runner 顶层 `succeeded`（探索性命令非零退出码属正常，不参与判失败） |
| guest 内存通道 | `bench`/`replay` 传 `--sandbox-metrics` 收 envd `/metrics` + agent vsock 双通道；`developer` 只用 agent vsock | 同左（`bench`/`replay` 双通道，`developer` 用 **agent vsock `/proc`**） |

两种数据集的 `daxfs` 现在都默认 `--backing-pmem`：base 文件读取经共享只读 virtio-pmem
`backing.img` 直拷用户态、绕过 guest page cache，guest 写入落在每沙箱 COW `region.raw` 内的
overlay 池。`--overlay-pool` 决定 overlay 池大小（`mkdaxfs -O`），即使启用 `--backing-pmem` 也仍需
按写入量配置——SWE-bench 沿用 `manifest.json` 逐条目的 `overlay_pool`（2G/4G），避免工具链构建
ENOSPC。`dev/replay.py`（跨模式逐步对拍 rc/stdout/stderr）和 `dev/swb-templates.py` 构建 `daxfs`
模板时同样带 `--backing-pmem`。

`--balloon`（环境变量 `BALLOON=1`）在 QEMU 和 Firecracker 下均可用，guest 侧 FPR 策略统一从内核
cmdline 出发：两个 VMM 都在内核 cmdline 追加 `page_reporting.page_reporting_order=<fpr_order>`
（默认 6，即按 2^6=64 页=256 KiB 块起报，覆盖内核默认的 pageblock_order；`--fpr-order` / `FPR_ORDER`
可配，范围 0–10）。VMM 设备只负责提供 `VIRTIO_BALLOON_F_FREE_PAGE_REPORTING` 能力：QEMU 加固定 PCI
槽位的 `virtio-balloon-pci,id=balloon0,free-page-reporting=on`（x86 `addr=0x7`、arm64 `addr=0x6`，紧跟
agent vsock 槽位之后），Firecracker 在 `InstanceStart` 前 `PUT /balloon`（`amount_mib=0`、
`free_page_reporting=true`、不开启 hinting/stats），设备随快照保存并在 `/snapshot/load` 时自动恢复。
只启用 free page reporting 让 guest 主动上报空闲页，asdax 不做 balloon inflation，因此 guest
`MemTotal` 不变。宿主侧回收路径不同：QEMU 沙箱是 `share=off,readonly=on` 私有映射，依赖补丁 `0003`
落到 `MADV_DONTNEED` 才能释放 COW 页；Firecracker 沙箱快照内存是 `MAP_PRIVATE` 文件映射，原生
`discard_range` 已走 `remap_anonymous_range`（匿名映射覆盖），无需补丁。默认模板名自动加 `-balloon`
后缀（如 `osworld-smoke-balloon`、`osworld-smoke-daxfs-balloon`），不覆盖无 balloon 模板；`--template`
显式给全名时按原名使用。

## 快速开始

环境前提与 OSWorld harness 相同：root（除 `--stage report` 外）、`make artifacts release` 产物或让
`build` 阶段自动执行（`build` 每次先跑 `make artifacts release`）、`uv` 与常规编译依赖。SWE-bench
模板按 manifest 从 registry 直拉，凭据沿用 `docker config`，用 `sudo -E` 保留环境。

```bash
S=/path/to/agent-workload-benchmark-suite

# 1) SWE-bench：2 条不同镜像轨迹，developer bench 固定窗口 A/B（ublk 基线 vs daxfs backing-pmem）
sudo -E python3 dev/replay-bench.py --dataset swe-bench "$S" \
  --stage ab --ab-modes ublk,daxfs --bench-kind developer \
  --only vaskoz__dailycodingproblem-go-763 --only vaskoz__dailycodingproblem-go-562 \
  --base-count 2 --ratios 1,2 --repeats 3 --duration 10m --warmup 30s \
  -o build/swe-bench/runs/swb-ab-demo

# 2) SWE-bench：前 4 条轨迹（--limit），同一进程内并行建模板（--jobs 2）
sudo -E python3 dev/replay-bench.py --dataset swe-bench "$S" \
  --stage ab --ab-modes ublk,daxfs --limit 4 --jobs 1 \
  --base-count 2 --ratios 1,2 --repeats 1 --duration 5m \
  -o build/swe-bench/runs/swb-ab-l4

# 3) SWE-bench：整轨迹批式 bench（runner bench，逐任务 replay-result.json）
sudo -E python3 dev/replay-bench.py --dataset swe-bench "$S" \
  --stage build --mode ublk --limit 2 -o build/swe-bench/runs/swb-batch-demo
sudo -E python3 dev/replay-bench.py --dataset swe-bench "$S" \
  --stage bench --mode ublk --bench-kind bench --limit 2 --skip-delays \
  --base-count 2 --ratios 1 --repeats 1 -o build/swe-bench/runs/swb-batch-demo

# 4) OSWorld：原有用法完全不变
sudo -E python3 dev/osworld-smoke.py --stage ab "$S" \
  -o build/osworld-smoke/runs/os-ab --ab-modes ublk,pmem,daxfs \
  --base-count 1 --ratios 1,2 --repeats 1
```

## 子集与全量选择

- `--only <stem>`：可重复指定轨迹 stem（不带 `.replay.json`，也可写带后缀的文件名；顺序保留）。
- `--limit N`：在选中集合上再截前 N 条。两者都不传时选中该 profile 全池。
- `image-map`：引擎每次 `bench` 在 `R/<mode>/benchmark-image-map.json` 写出当前模式的映射。
  OSWorld 全部轨迹文件指向该模式唯一模板；SWE-bench 每条 `<stem>.replay.json` 指向该轨迹对应模板。
- **子集轨迹目录**：suite runner 要求 image map 覆盖传入池的每条轨迹。全量池时 SWE-bench 直接传
  `--trajectory-dir traces/swe-bench`；子集（`--only`/`--limit`）时自动在 `run_dir/bench-trajectories/`
  生成 `replays/` 符号链接子集与不含 `trajectory_dirs` 的 `dataset.yaml`（runner 解析到 `replays/`
  子目录、忽略同层 `dataset.yaml`），保证 runner 看到的池与 image map 严格一致。
- `--jobs N`：`build` 或 `ab` 自动构建模板时的并行度（每个子进程日志在 `logs/template-<name>.log`）。
  默认均为 1。**不要轻率调大**：`template build` CLI 拉起的 ublk-daemon 绑定该 CLI 父进程生命周期，
  并发多个 `template build` 进程会复用并在退出时关闭同一个 daemon（实测报
  `connect .../ublk-daemon.sock: Connection refused` 或 daemon `bind ... Address already in use`）。

## 两种 bench 模式（`--bench-kind`）

两种模式都可以搭配任意数据集使用，runner 子命令与产物不同，报告层统一归一到同一套
`benchmark.batches` 内存/CPU 字段：

### `--bench-kind bench`（suite `bench`，整轨迹批次）
- 每个并发档位（`ratio`）跑 `repeats` 轮，每轮 `total` 个整轨迹任务（`base_count × total_multiplier`
  规模参数），任务完整跑完才算 `succeeded`。
- 产物：`batch-summary.json`、`replay/tasks/.../replay-result.json`、`command-timing.csv`、
  `envd-metrics.csv` 和 suite `index.html`。验收要求所有 `replay-result.json` `succeeded=true`
  且 profile `trajectory_error` 为 None（OSWorld 另查 prepare 标记）。
- `guest_metrics` 来自 envd 周期样本；`elapsed_sec` 为批次墙钟耗时；`throughput_tasks_per_sec`
  为完成任务数 / `elapsed_sec`。
- `trajectory_elapsed_sec_mean` 为批次内各任务 `replay-result.json` `elapsed_sec` 均值
  （单任务端到端墙钟，含沙箱创建与删除清理）；`first_command_to_last_command_sec_mean` 为
  `first_command_to_last_command_sec` 均值（纯命令回放窗口，不含建/删沙箱）。两者都写入
  `benchmark` 顶层（跨任务汇总）和 `benchmark.batches[*]`，并进入 `summary.md` 表格、
  `comparison.json/md/html` 与 `charts/trajectory-time.svg`；时间项也按
  `savings = 基线 − 实验组` 计算（正数 = 实验组更快）。

### `--bench-kind developer`（suite `developer bench`，固定时长稳态窗口）
- 首轮沙箱先 fast-forward 到随机中轨迹步（前缀命令真实执行、跳过思考延迟），所有首轮沙箱就位后
  经 0–30s 错锋 + `--warmup` 沉淀打开固定 `--duration` 测量窗口。窗口内按记录的 `delay_time`
  实时放命令，完成一条轨迹循环接下一条；关窗时未跑完的任务记 `interrupted` 属**预期行为**，不是失败。
- 参数：`--duration`（默认 `10m`）、`--warmup`（默认 `30s`）、`--prewarm-concurrency`（默认 2）、
  `--prewarm-timeout`（默认 `3600s`，要覆盖首轮快进最坏耗时）、`--destroy-batch-size`（默认 64）。
- 强制附加 `--no-observability --no-observability-per-vm`：不用 suite 的 Firecracker per-VM 监控，
  内存/CPU 由本框架 `HostSampler` + `AgentSampler` 采集；**不传 `--sandbox-metrics`**（它的
  per-step 包装开销不会导出到 developer bench 产物，且 envd 代理路径在 asdax 上不适用）。
- 产物与验收：根目录 `ratio-summary.csv`（每 `ratio/repeat` 一行），各档位目录
  `benchmark/ratio-XX/repeat-YY/` 下有 `step-samples.csv`、`step-latency.csv`、`task-outcomes.csv`。
  验收要求 `ratio-summary.csv` 非空、runner 退出码 0、每行 `error_status == "ok"`、宿主/QEMU/fincore
  采样齐全且窗口内有 agent vsock 样本。
- 指标口径（写入 `benchmark.batches[*]`）：
  - `elapsed_sec` 取固定测量窗口 `requested_duration_sec`（同组各模式相等，savings 接近 0）；
  - `trajectory_elapsed_sec_mean` 取 `trajectory-latency.csv` 各轨迹 `avg_sec` 按 `run_count`
    加权的均值（只统计完成运行，不含录制思考延迟的墙钟），`first_command_to_last_command_sec_mean` 为 `null`；
  - `guest_metrics` 由窗口内 agent vsock `/proc` 样本聚合（`mem_used_first/peak/growth_bytes`、
    `mem_cache_*` 等），`envd` 专属字段（`cpu_used_pct_*`）为 `null`；
  - `mode_entry` 额外带 `completed_tasks` / `interrupted_tasks` / `sample_commands` /
    `throughput_commands_per_sec`，`savings` 里同样带后两者的差值。

## 阶段、产物与模板复用

`--stage` 可选：`all`（单模式 `build → mock → replay → report`）、`check`（只跑 preflight）、
`build`、`mock`、`replay`、`bench`、`ab`、`report`（离线，免 root，重算 `summary.json/md` 并在
`ab` 根目录重出 `comparison.*` 与 `charts/`）。离线 `report` 不需要重传 `--only`/`--limit`/
`--skip-delays`/`--bench-kind`（自动沿用 `run-config.json` 与 `ab-config.json` 里保存的子集与参数）；
若产物目录是之前用 `sudo` 跑出来的（目录内文件属 root），离线重算也要用 `sudo`（或先改属主）以便覆盖写入。

单模式目录（`R/<mode>/`）主要文件：
- `run-config.json`：跨阶段一致性校验（改轨迹池/模板/镜像/资源/customize 会拒绝混用；
  并发与窗口参数 `base_count/ratios/repeats/duration/warmup/prewarm_*` 与派生的 `lower`/`bench_kind`
  允许跨阶段变化）。`stages.jsonl` 记录每次阶段状态与耗时。
- `summary.json` / `summary.md`：单模式汇总（`dataset`、`bench_kind`、单轨迹 `replay`、多轨迹
  `benchmark`、host/guest/pagecache/agent 聚合）。
- `host-metrics.csv` / `benchmark-host-metrics.csv`：2s（可调）宿主 meminfo + QEMU smaps VMA PSS/RSS +
  宿主/QEMU/ublk CPU + 聚合 fincore。SWE-bench 多模板时各 lower fincore 列是**所有选中模板对应文件的
  合计**，明细在 `pagecache-metrics.csv`（按 `kind/sandbox_id/path` 分行）。
- `agent-guest-metrics.csv` / `benchmark-agent-guest-metrics.csv`：0.5s vsock `/proc` 采样。

`ab` 模板复用（`template_status`）：对 `--ab-modes` 每个模式检查该模式所需**全部** `TemplateSpec`：
- 模板目录必要文件齐全（daxfs 还需 `region.raw`+`backing.img`）；
- `meta.json` 的 `mode/memory_mib/smp/disk/accel/upper_pmem/backing_pmem/balloon` 与 spec 一致（balloon 开启时
  `fpr_order` 也须一致），daxfs 的 `meta.build.argv` 里 `--overlay-pool` 也与 spec 一致（所以旧的非
  backing-pmem `swb-*` daxfs 模板会被自动识别并重建）；
- `snapshot.vmstate` 不旧于 `build/kernel/Image` 与 `build/bin/<guest 架构 QEMU>`；
- 若 `R/<mode>/run-config.json` 已存在，关键配置一致。
全部满足直接复用；`--rebuild` 强制重建模板并连带清理旧 bench，`--force` 只清理重跑 bench。

## 对比报告口径（schema 2.0）

`comparison.json` 与历史 OSWorld 报告 schema 保持一致（schema 版本仍为 `"2.0"`）：
`modes` 首个为基线，其余各实验组分别计算 `savings = 基线 − 实验组` 与 `*_percent`。
- 内存指标正数节省 = 实验组占用更少；`guest_mem_*` 在 developer 模式下来自 vsock agent 聚合。
- **吞吐指标方向相反**：`throughput_tasks_per_sec`、`throughput_commands_per_sec` 越高越好，
  沿用统一减法 `基线 − 实验组`，因此**负值才表示实验组吞吐更高**。比较吞吐请直接看各模式绝对值
  或带 `+/-` 读 savings 符号，不要套用「正数=省资源」的直觉。
- 精简对比报告（`comparison.md` / `comparison.html`）：聚焦 **daxfs 相对其它模式（ublk/pmem）的收益**，
  只展开三节，每节配一张对应折线图（`memory-savings.svg`、`execution-efficiency.svg`、
  `cpu-usage.svg`），`comparison.html` 自包含内嵌 SVG，表格与折线图各点数值严格一致：
  1. **内存节省**：主指标为满并发窗口（批次内采样时 `qemu_count == 并发数` 的样本点）内 QEMU 总 PSS 的均值，
     再对同并发各批次取均值；附同窗口 Host Used（`MemTotal − MemAvailable`）均值参考。折线右图的节省 %
     由同一组均值序列计算。批次内同时保存峰值字段（`qemu_pss_peak_kib` 等）供 `comparison.json` 使用。
  2. **执行效率**：平均轨迹完成时间（各批次任务 `elapsed_sec` 均值的批次均值）、中位轨迹完成时间
     （各批次任务 `elapsed_sec` 中位数的中位数，抗单任务长尾毛刺）、聚合吞吐（同并发 `Σ 完成任务数 / Σ 批次墙钟`，
     避免单批墙钟突刺造成单批 tps 均值非线性失真）。折线图画中位轨迹时间与聚合吞吐。
  3. **CPU 占用**：Host CPU busy、QEMU CPU、ublk daemon CPU 均只取满并发窗口（`qemu_count == 并发数` 的样本区间）
     内累计 jiffies 的加权均值，排除部分 VM 已提前退出后空等拖尾窗口对 CPU 均值的稀释。
  - 报告 meta 行会标明 `skip_delays` 与 `balloon`（及 `fpr_order`），来自 `run-config.json`；差值方向不变
    （对比对象 − daxfs，正数为收益；吞吐为相对提升 %）。`comparison.json`（schema 2.0，仍以 `modes[0]`
    为基线算 savings）与各模式 `summary.json` 保留全部字段（含整窗峰值/均值、满员窗口均值与中位数）供细查。

## 参数与环境变量优先级

命令行显式参数 > 通用 `REPLAYBENCH_<SUFFIX>` > profile 前缀环境变量（OSWorld 为 `OSWORLD_<SUFFIX>`，
SWE-bench 为 `SWB_<SUFFIX>`）> profile 默认值。

支持的后缀：`MODE`、`AB_MODES`、`TEMPLATE`、`TRACES_DIR`、`IMAGE`（仅 OSWorld）、`BALLOON`、`FPR_ORDER`、`CUSTOMIZE`
（设为 `""` 关闭默认 customize）、`REBUILD=1`、`MEMORY`、`SMP`、`DISK`、`BENCH_KIND`、
`PORT_RANGE`、`API_PORT`、`REQUEST_TIMEOUT_SEC`（默认 300）、`COMMAND_TIMEOUT_SEC`
（OSWorld 默认 600 / SWE-bench 默认 900）、`GUEST_SAMPLE_INTERVAL_SEC`（默认 0.5）、
`HOST_SAMPLE_INTERVAL_SEC`（默认 2）、`BASE_COUNT`（默认 2）、`RATIOS`（默认 `1,2`）、
`REPEATS`（默认 1）、`TOTAL_MULTIPLIER`（默认 1）、`DURATION`（默认 `10m`）、`WARMUP`
（默认 `30s`）、`PREWARM_CONCURRENCY`（默认 2）、`PREWARM_TIMEOUT`（默认 `3600s`）、
`DESTROY_BATCH_SIZE`（默认 64）、`BUILD_JOBS`（OSWorld 1 / SWE-bench 2）、`KEEP_DELAYS=1`
（保留录制等待；显式 `--skip-delays`/`--keep-delays` 优先）、`AGENT_SAMPLE=0`（关闭 vsock 采样）、
`VENV`。

## 兼容与周边脚本

- `dev/osworld-smoke.py`：薄壳转调 `replaybench.osworld_main`，保留 `OSWORLD_*` 环境变量、默认模板名与
  默认 customize。原 `dev/osworld/` 包已迁入 `dev/replaybench/`。离线 `report` 对 `--lower` 做了
  冗余豁免（`lower` 由 `mode` 唯一决定，兼容 `05c649c` 之前 `daxfs` 记录 `lower: ext4` 的旧目录），
  历史 OSWorld 目录重算出的 `comparison.json` 与原来一致。
- `dev/swb-templates.py`：薄壳调 `SweBenchProfile` 生成构建命令，保留 `--only/--mode/--force/--jobs/--dry-run`
  和「已存在非 force 跳过」语义。`daxfs` 命令现在带 `--backing-pmem`。
- `dev/swb-image-maps.py`：薄壳生成同名 4 份 map（`image-map-{daxfs,ublk}.json` 与 verify 两份），
  文件名和键值与以前一致，可用 `--check` 校验。手动拼 `developer bench` 流程见
  [swebench-replay.md](swebench-replay.md)；日常对比优先用统一 harness 自动出对比报告。

## 实测验证记录（2026-12-22，x86_64 + KVM）

在本机完成的端到端与回归验证：
- **OSWorld 零漂移**：把历史 2 模式（`osworld-ab-ublk-daxfs-c2-12`）与 3 模式
  （`osworld-ab-n3-live`）ab 目录复制到新位置跑 `--stage report`（`dev/osworld-smoke.py`），
  重算出的 `comparison.json` 与原始文件逐字段相等（仅 `run_dirs` 路径不同），`summary.json` 的
  `benchmark` 段亦一致；`--stage mock`（daxfs/ublk）均 RC=0。注：旧目录 `daxfs` 里遗留的
  `lower: ext4`（`05c649c` 前生成）通过将派生字段 `lower` 加入一致性忽略列表兼容。
- **SWE-bench `developer bench` A/B**：2 条不同镜像轨迹（`vaskoz__dailycodingproblem-go-763` 与
  `-562`），`--ab-modes ublk,daxfs --bench-kind developer --base-count 2 --ratios 1,2 --duration 90s
  --warmup 10s`。自动识别旧非 `backing-pmem` 的 `swb-*` daxfs 模板并重建为 `backing_pmem=true`
  （`meta.build.argv` 含 `--backing-pmem --overlay-pool <manifest 值>`）；两模式构建与 4 组 trial
  （含 2 条不同 OCI 镜像子集池的 fast-forward prewarm）全通，`ratio-summary.csv` 全部 `status=ok`，
  `ab rc=0`。窗口内 vsock agent 每批采到 290–708 个 guest 样本并用于 guest CPU/内存聚合，`comparison.json`
  （schema 2.0）、`comparison.html`、三张收益折线图 SVG 生成成功。
- **复用与离线 report**：同一目录无需重传 `--only` 跑 `--stage report` RC=0 并重出 `comparison`；
  `template_status` 对 `ublk` 和 `daxfs` 两组模板均返回可复用。
- **SWE-bench `--bench-kind bench`**：同一 2 轨迹子集在 daxfs `--backing-pmem` 模板上 `--skip-delays`
  跑批式 `bench`（5.6s），2/2 任务 `succeeded`，`prepare_failed=0`，离线 `--stage report` RC=0，
  生成 `benchmark/index.html` 与 `command-timing.csv`。
- **踩坑记录**：曾以 `--jobs 2` 并发跑 `asdax template build`，触发 `template build` CLI 拉起的
  ublk-daemon 父进程看门狗/单例 socket 竞态（两个构建进程互相复用并在其中一个退出时关闭 daemon，
  留下未 unlink 的 socket 文件，后续连接报 `Connection refused`）。故两种数据集的 `default_build_jobs`
  均为 1，并在 `swb-templates.py` 与手册注明。
