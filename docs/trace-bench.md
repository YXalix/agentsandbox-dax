# 并发轨迹回放基准（tracebench：SWE-bench 与 OSWorld）

`tracebench` 是本仓库唯一保留的端到端性能/内存基准，支持两个数据集场景：

- `--dataset swe-bench`（默认）：`traces/swe-bench/replays/` 下的 55 条 SWE-bench 轨迹（逐轨迹独立 OCI 镜像）。
- `--dataset osworld`：`traces/osworld/replays-x86/`（或 arm64 对应 `replays-arm/`）下的 18 条 OSWorld
  桌面 GUI 轨迹（共享同一个 OSWorld OCI 镜像；首步 `prepare.sh` 等桌面就绪，后续为 `pyautogui` GUI 动作与
  `OSWORLD_WAIT`/`OSWORLD_DONE` 标记步）。

两种数据集都在指定后端上**同时启动 N 个同规格沙箱**完整回放轨迹，**只在宿主机侧**采样各 VMM 进程的
内存（RSS/PSS 及分类明细）与 CPU 时间，自动生成论文风格的 HTML + SVG + 2x PNG 报告，并附带跨后端
一致性与各自的数据集验收校验。

旧的 guest 内微基准（`lab bench`）和基于外部 suite runner 的 `replay-bench` / OSWorld ab /
`dev/replay.py` 回放驱动已全部移除。产品自身的单元测试与 `make smoke` / `make smoke-all` 回归套件
保留，用于功能正确性验证（与性能基准解耦）。

## 设计解耦

代码位于仓库根目录的 `tracebench/` Python 包，不依赖 `lab/` 或外部 `agent-workload-benchmark-suite`
runner 代码。asdax 模板新鲜度与复用由 `asdax` 自身判定，沙箱 pid 与 VMA 角色由 `asdax` 写出的
`state/sandboxes/<sid>/asdax.json` 直接提供：

- `datasets.py`：数据集 Profile（轨迹池目录解析、默认轨迹子集、镜像/内存/vCPU/disk/overlay-pool/customize
  默认值、共享模板 key、工作量类型标签）。新增数据集只需在这里注册一个 `DatasetSpec` 并在验收处加钩子。
- `cli.py`：命令行参数、CPU governor 临时切换与恢复、模板预构建、`asdax serve` 生命周期、逐组串行调度。
- `backends.py`：后端适配层（`BackendSpec`、会话生命周期、VMM PID 发现、`smaps` 分类规则、辅助守护进程
  计数）。新增后端只需实现同样的会话接口（`start` / `exec_command` / `make_monitor` / `alive` /
  `cleanup`），不需要改动 runner 或报告代码。
- `runner.py`：并发组执行、共同屏障放行、逐副本精确 CPU 差值与组级汇总、跨后端一致性/分叉检测。
- `proc.py`：纯宿主机 `/proc/<pid>/{stat,status,smaps}` 采样。主进程以普通用户运行；遇到 root 拥有的
  VMM `smaps` 或 picobox `HUGE_PAGES` 分配计数时，复用**一个**常驻 `sudo -n python3` 采样助手批量读取，
  跑完即关。绝不在 guest 内执行任何采样命令。
- `agent_client.py`：纯标准库 guest agent 客户端，经 `asdax serve` 的 `POST /sandboxes/{id}/agent` 中继
  收发 agent 帧（`EXEC`/`O`/`E`/`RC`，超时由 guest agent 杀进程组并回 `rc=124`）。asdax 会话用它建沙箱
  （`POST /sandboxes`）和执行每步命令，**不需要安装 `e2b` Python 包，也不起 E2B worker 子进程**。
- `e2b_worker.py`：只服务 AgentENV 后端，在子进程里 import `e2b`（2.46.0，`--e2b-python` 指定解释器），
  AgentENV 会话走 `/sandboxes-cold` + `Sandbox.connect`；picobox 会话走 `pbox run` / `pbox exec` CLI。
- `report.py`：自包含 SVG 绘图与 HTML 渲染，调 `rsvg-convert -z 2` 输出 2x PNG；可离线 `--report-only` 重出。

## 沙箱规格对齐与后端规格语法

所有后端在同一场景下使用完全相同的 guest RAM、目标 vCPU 与 OCI 镜像（picobox 固定 1 vCPU，若 `--vcpus`
不为 1 会打印警告）。不同后端**逐组先后串行**执行（避免跨后端互抢 CPU），同一条轨迹内各后端执行次序按
`trace_idx` 轮转以抵消缓存/顺序偏差。

两个数据集的默认参数差异（全部可用 CLI 参数显式覆盖）：

| 维度 | `swe-bench`（默认） | `osworld`（`--dataset osworld`） |
| --- | --- | --- |
| 轨迹目录与池 | `traces/swe-bench/replays/`（55 条） | `traces/osworld/manifest.json` 的 `trajectory_dirs` 按宿主架构选 `replays-x86` / `replays-arm`（各 18 条） |
| 默认轨迹子集 | 干净 5 条（`--all-traces` 跑全池） | 步数分布不同的 5 条非 arch_specific 轨迹（`--all-traces` 跑该池全部 18 条） |
| OCI 镜像来源 | 逐条 `manifest.trajectories.<stem>.image` | `manifest.images["x86_64"]`（或 `aarch64`），所有轨迹共享；`--image` 可覆盖 |
| 默认内存 / vCPU | 4G / 1 vCPU | 4G / manifest `smp`（2 vCPU） |
| 默认 disk | 20G | manifest `disk`（8G） |
| 默认 `--command-timeout` | 300 s | 600 s（`prepare.sh` 等桌面就绪最长 300 s） |
| `--customize` | 默认无 | 默认 `tracebench/customize/osworld-rootfs.sh`（去 swap、放宽桌面/prepare 超时；传 `--customize ''` 关闭） |
| daxfs `overlay_pool` | 逐条 manifest（2G/4G），默认兜底 4G | 默认 64M（与 asdax 默认一致）；`--overlay-pool` 可覆盖 |
| asdax 模板粒度 | 每条轨迹每后端 1 个模板 | 同一镜像每后端共享 1 个模板（键名 `osworld`，避免 18 次重复构建） |
| 录制延迟默认 | 跳过（`--keep-delays` 开启） | 跳过（`--keep-delays` 开启；注意 OSWorld 每条轨迹原始 `delay_time` 总和约 400–838 秒） |

AgentENV / picobox 跑 OSWorld 的注意点：这两个后端用自己的 guest init 拉起镜像，桌面
`osworld-desktop.service` 是否自动启动取决于其运行时 init 路径（尚未在 OSWorld 上实测这两个后端）；
asdax VM 模板恢复快照后是完整 OSWorld systemd 桌面环境，GUI 轨迹已按此路径验收。

`--backends` 用英文逗号分隔下列规格（也可多次追加 `--backend SPEC`）：

| 写法 | 含义 |
| --- | --- |
| `daxfs`（默认之一） | asdax `daxfs` 模式，QEMU + KVM，`--lower erofs --backing-pmem --overlay-pool <manifest>`（默认 4G） |
| `pmem` | asdax `pmem` 模式，QEMU + KVM，`--lower erofs --upper-pmem` |
| `ublk` | asdax `ublk` 模式（单层 ext4 COW rootfs，AgentENV 风格基线），`--lower ext4` |
| `'asdax:<mode>?k=v&...'` | 自定义 asdax 参数。`mode` ∈ `daxfs/pmem/ublk`；可选键：`vmm`（`qemu`/`firecracker`）、`backing_pmem`（0/1）、`upper_pmem`（0/1，仅 pmem）、`balloon`（0/1）、`fpr_order`（默认 6）、`lower`（`ext4`/`erofs`）、`label`（自定义图例标签，≤40 字符） |
| `agentenv` | AgentENV 基线（需外部 AgentENV server 已在运行，默认读 `~/.config/aenv/credentials` 或 `--aenv-url`） |
| `picobox` | 本机 picobox（`pbox` CLI，默认自动探测 `../picobox/target/release/pbox` 或 `PATH` 上的 `pbox`；缺镜像时自动用 `regctl` + `pbox load` 导入） |

不带 `label=` 的自定义 asdax 标签自动生成（例如 `asdax:daxfs?vmm=firecracker` → `daxfs-fc`，
`daxfs?backing_pmem=0` → `daxfs-nobp`，加 `balloon=1` 追加 `-bln`）。同一批次内标签必须唯一；
`--baseline LABEL` 指定对比基线（默认优先 `ublk`，其次 `agentenv`，否则第一个后端）。

模板与快照管理：
- 模板名 `stb-<label>-<key_stem>-<config_hash8>`（≤64 字符；`key_stem` 在 SWE-bench 为轨迹 stem，在
  OSWorld 固定为 `osworld` 以共享模板），hash 覆盖 `daxfs`/`vmm`/`backing_pmem`/`memory`/`smp`/`disk`/
  `image`/`overlay_pool`/`customize` 以及 guest 内核路径与 sha256 指纹（`--kernel`，默认
  `<asdax-repo>/build/kernel/Image`）与 initramfs sha256 指纹等完整配置，不同内核或 initramfs 的模板名互不重叠、恢复快照不会串内核或旧 init，
  不会覆盖仓库原有 `swb-*` 或 `osworld-smoke*` 模板。`template build` 与 `serve` 都会显式收到
  `--kernel`（不依赖 `ASDAX_KERNEL`，因为 `sudo -n env PATH=... HOME=...` 会剥掉它）。
- 模板构建在 `asdax serve` 启动前**串行**完成（避免并发 `template build` 争用 ublk daemon），构建时复用
  `build/state/cache` 的 OCI/lower 缓存。命中缓存时单个模板约数秒到十几秒；首次拉新 SWR 镜像时只有
  首次下载较慢。OSWorld 同一后端的所有选中轨迹共用一个模板，只建一次。
- 复用由 `asdax template build --if-fresh --json` 在 Rust 侧判定：已存在模板记录的 `build.argv` 与本次
  参数生成的规范化 argv 完全一致，且 `snapshot.vmstate` 新于 `kernel`、模板自身架构/VMM 对应二进制与
  `--customize` 脚本时才复用（复用时不启动 ublk daemon、不删目录）；否则带 `--force` 重建。
  `--rebuild-templates` 跳过 `--if-fresh` 强制重建。也可运行 `make rebuild-templates` 重放记录参数。
- asdax 沙箱用 `POST /sandboxes` 创建、命令经 `POST /sandboxes/{id}/agent` guest agent 中继执行（超时
  `rc=124`、`timed_out=true`；非 `--user root` 时用 `su` 包装）。VMM PID 与 VMA 角色直接读沙箱目录
  `asdax.json`（`pid`、`ram`、`shared_file`、`priv_pmem`）。

## 指标口径（重要）

### CPU
- **主口径 `traj_cpu_total_sec_sum`（全程 VMM CPU 时间总和）**：8 个沙箱全部就绪后同时放行，各副本从
  自己的轨迹开始到轨迹结束读取 `/proc/<vmm_pid>/stat` 的 `utime+stime` 差值（含该 VMM 全部线程，100%
  等于占满 1 个宿主核 1 秒），再对 N 个副本求和。它排除了副本之间先后结束的时间差，且不会因为
  sleep/思考延迟里墙钟拉长而虚增。
- `group_wall_sec`：共同放行时刻到最慢副本完成最后一条命令的 makespan 墙钟秒数。
- 补充参考：各组 `group_samples.jsonl` 还记录共享 `asdax-ublk-daemon`（或 `uvm-ublk-daemon`）和
  `asdax serve` 的 CPU 时间累计值，窗口差值写入 `ublk_cpu_delta_sec` / `serve_cpu_delta_sec`，以及
  `total_host_cpu_incl_io_sec`（VMM CPU + 窗口内守护进程 CPU）供排查块 I/O 开销。
- 详情页时间序列图 (c) 是累计 VMM CPU 曲线：思考延迟期间如果某后端微 VM 仍有后台 CPU 消耗，曲线会
  持续爬升，而空闲干净的后端呈水平线。

### 内存（所有数值均为宿主机视角）
通用总量：
- `rss_total_sum_bytes`（ΣRSS）：N 个 VMM 进程各自 `smaps` 的 RSS 总和（共享页在每个映射者都计一次）。
- `pss_total_sum_bytes`（ΣPSS）：N 个 VMM 进程的 PSS 总和（跨进程共享页按 `1/共享者数` 分摊，衡量各
  沙箱应承担的物理内存份额）。
- `host_mem_used_peak_delta_mib`：组运行窗口内宿主整机 `MemTotal − MemAvailable` 相对组启动前基线的最大
  增量。它包含**未映射进 VMM 地址空间的块设备 page cache 与 ublk daemon 内存**——比较 ublk（virtio-blk）
  与 pmem（DAX 直映射）时这一项能避免漏算块缓存。
- 详情页图 (a) 画各后端 ΣRSS（实线）与 ΣPSS（虚线，AgentENV 只画总 RSS）；图 (b) 按后端并排小多图
  （共享同一 y 轴）展示各自内部构成：
  - **picobox**（3 条主曲线 + alloc 虚线）：guest RAM RSS、文件区域 RSS、文件区域 PSS（RSS 与 PSS 之间的
    阴影带就是跨沙箱共享的文件页收益），另附 `HUGE_PAGES` 逻辑分配 `guest RAM alloc` 虚线（显示 give-back
    回收，逻辑分配下降但宿主未立即回收时 RSS 与 alloc 会背离）。
  - **agentenv**：只画总 RSS（其 guest RAM RSS 与总 RSS 一致，不重复拆两条线）。
  - **asdax**：guest RAM RSS（`asdax.json` 的 `ram` 角色映射）、共享只读文件/pmem RSS 与 PSS（`shared_file`
    角色，如 `rootfs.erofs` lower 或 daxfs `backing.img`）、可写 pmem RSS（`priv_pmem` 角色，daxfs COW region
    或 `--upper-pmem` upper）、其余 VMM 自身 RSS。分类互不重叠且加起来严格等于总 RSS。
    ublk 模式 rootfs 走 virtio-blk，其 page cache 在宿主内核而不在 QEMU RSS 里，因此看 ublk 必须同时
    参考 Figure 3(a) 与宿主内存增量。

### 行为一致性与内存保护
- **SWE-bench**：很多 SWE 命令尾部带 `| tail` 或 `| grep`，管道退出码会掩盖内部测试进程 fork 失败，所以
  必须同时看 rc 一致率与工作量信号。报告自动比对基线与各后端 `replica_0` 逐步 stdout 中的 Maven
  `Tests run: N` 计数；若不一致则判为「工作量分叉」。原始字节全同率受文件顺序、`ls` 时间戳、测试耗时
  字符串影响，只作参考。
- **OSWorld**：`prepare.sh` 可能在桌面 X display 尚未就绪时耗尽等待并失败，而后续 `pyautogui` 步即使
  全部失败也允许跑完全程。因此沿用旧 OSWorld profile 的验收规则：**每个副本的首个 `prepare.sh` 步必须
  `rc == 0` 且 stdout 包含 `OSWORLD_TASK_PREPARED`**；任一后端任一副本未通过即判为不可比（写入
  `work_divergence`），从聚合均值排除。跨后端逐步 rc 一致率、组内 rc 一致率与字节全同率照常展示供参考。
- 出现「工作量分叉 / prepare 未通过 / 副本未完成 / 触发内存保护」的轨迹都会被黄色横幅标出并**自动排除出
  Figure 0 / 顶部卡片的几何均值与平均节省**（汇总矩阵仍保留原始数值）。
- 若组内 `MemAvailable` 低于 `--min-host-avail-mib`（默认 2048 MiB），停止派发新命令并标记
  `host_mem_guard_triggered`，该轨迹也不计入聚合。
- 默认把 CPU governor 临时切到 `performance`，`finally` 中恢复原值（`--no-set-governor` 可关闭）。首次
  沙箱并发前每个后端/镜像做一次 1 沙箱预热并销毁（AgentENV 暖 OverlayBD、asdax 暖共享内存 loop 池），
  `--skip-prewarm` 可关。

## 常用命令

普通用户直接运行即可（需要免密 `sudo -n`，机器本身支持 KVM/ublk，已 `make artifacts release`）：

```bash
# 默认：干净 5 条不同类型轨迹（不含 hipparchus / ceph），daxfs vs ublk，每条 8 沙箱并发，4G / 1 vCPU，跳过思考延迟
python3 -m tracebench
# 等价 Makefile 入口（参数通过 ARGS 传）
make trace-bench ARGS="--backends daxfs,pmem,ublk --baseline ublk"

# 指定轨迹子集（位置参数为 stem 或 .replay.json 路径）
python3 -m tracebench moov-io__customers-275 alangpierce__sucrase-800 --concurrency 8

# 跑整个轨迹池（manifest 全量 55 条）并排除指定问题轨迹
python3 -m tracebench --all-traces --exclude-stems hipparchus-math__hipparchus-266,ceph__go-ceph-889

# 保留原始 delay_time 思考延迟（--delay-scale 默认 1.0；调 0.05 可做快速带延迟冒烟）
python3 -m tracebench --keep-delays --run-name with-delay
python3 -m tracebench --keep-delays --delay-scale 0.05 --limit 2 --concurrency 4 --run-name delay-smoke

# asdax 三模式对比（基线选 ublk）
python3 -m tracebench --backends daxfs,pmem,ublk --baseline ublk

# 指定 guest 内核做 A/B（例如 openEuler 6.6 CONFIG_FS_DAX_SHARED_VMEMMAP on/off）
python3 -m tracebench --kernel build/ab/oe-vmemmap-on-x86_64/Image \
  --backends 'ublk,asdax:pmem?upper_pmem=0&label=erofs-ovl,asdax:pmem?upper_pmem=1&label=pmem-upmem' \
  --baseline ublk --concurrency 4 --run-name vmemmap-oe-on-c4

# Firecracker vs QEMU 同模式对比（显式写 label 更清晰）
python3 -m tracebench \
  --backends 'asdax:daxfs?vmm=firecracker&label=daxfs-fc,daxfs?label=daxfs-qemu' \
  --baseline daxfs-qemu

# 加 virtio-balloon FPR 变体对比（需对应 balloon 模板独立构建，tag 自动含 balloon 标志）
python3 -m tracebench --backends 'daxfs?balloon=1&label=daxfs-bln',daxfs --baseline daxfs

# 与外部 AgentENV server 对比（先自行启动 AgentENV server；asdax serve 自动选空闲端口，不占 8000）
python3 -m tracebench --backends daxfs,ublk,agentenv --baseline agentenv

# 与 picobox 三方对比（picobox 镜像已就绪或自动 regctl 导入）
python3 -m tracebench --backends daxfs,agentenv,picobox --baseline agentenv

# 离线重出 HTML/SVG/PNG（可临时换基线 --baseline）
python3 -m tracebench --report-only swe-runs/latest

# OSWorld：默认 5 条轨迹 × 8 并发（4G / 2 vCPU / 8G disk），daxfs vs ublk，跳过原始思考延迟
python3 -m tracebench --dataset osworld --run-name osworld-5x8

# OSWorld：三模式对比（共享模板每后端只建一次），跑全部 18 条 x86 轨迹
python3 -m tracebench --dataset osworld --all-traces --backends daxfs,pmem,ublk --baseline ublk

# 指定多个并发数：每个并发数单独跑一轮、各出独立批次目录与报告，不做跨并发对比（比较由你自己做）
# 例如 --run-name conc-sweep 会依次产出 conc-sweep-c1/、conc-sweep-c2/、conc-sweep-c4/、conc-sweep-c8/
python3 -m tracebench --dataset osworld --concurrency 1,2,4,8 --run-name osworld-conc-sweep
python3 -m tracebench --concurrency 4 --concurrency 16 --run-name conc-4-16

# OSWorld：带思考延迟（原始 delay 每条 400–838s，可先用 --delay-scale 缩放做实验）
python3 -m tracebench --dataset osworld --keep-delays --delay-scale 0.1 --limit 2 --concurrency 4
```

## 多并发数批次（分别独立运行）

`--concurrency` 接受单个整数、逗号分隔列表（`--concurrency 1,2,4,8`）或多次追加（`--concurrency 2 --concurrency 4`）。
传多个并发数时**不做合并、也不生成跨并发对比图**，而是按给定顺序逐个并发数各执行一次完整独立运行：

- 每个并发数使用独立的批次目录、独立的 `asdax serve`（起停与沙箱清理互不干扰）、独立的 governor
  切换/恢复与独立的 `report.html` + `figures/` + `group_summary.json` 等全部原始产物。
- 目录命名：单个并发数时保持原样（`--run-name NAME` 或 `batch-<时间戳>`）；多个并发数时自动追加后缀
  `<run-name>-c<N>`（未给 `--run-name` 时为 `batch-<时间戳>-c<N>`）。
- asdax 模板与并发数无关（哈希只含内存/vCPU/disk/镜像/customize 等），多并发批次只在第一轮构建（或复用新鲜
  缓存），后续轮直接复用，即使给了 `--rebuild-templates` 也只重建一次。
- 结束时 stdout 会逐行打印 `c=N: <batch_dir> (report: ..., failures=...)` 清单，方便你自己的脚本直接收集
  各批次 `group_summary.json` / `comparisons.json` 做对比；`swe-runs/latest` 指向最后一个批次。
- 批次 `batch_meta.json` 记录本批的 `concurrency` 与完整请求列表 `concurrency_levels_requested`。

## 产物目录与报告结构

默认全部写入仓库根目录的 `swe-runs/`（已在 `.gitignore` 中加入 `/swe-runs/`），`swe-runs/latest` 软链接指向
最新批次。若跑含长延迟的批次耗时数小时，产物同样只落在这个目录内：

```
swe-runs/<run-name>/
├── batch_meta.json          # 批次规格、governor 前后快照、模板记录
├── report.html              # 总览页（汇总矩阵带筛选框 + 各后端卡片 + Figure 0–3）
├── comparisons.json         # 逐轨迹指标、相对基线比值与一致性/分叉结论
├── groups_index.json
├── figures/                 # 所有独立 Figure 的 .svg 与 2x .png（可直接插入论文/PPT）
│   ├── fig0_geomean_summary.{svg,png}
│   ├── fig1_wall_cpu[_partN].{svg,png}
│   ├── fig2_memory[_partN].{svg,png}
│   └── fig3_host_sustained[_partN].{svg,png}
├── traces/<stem>.html       # 单轨迹详情页（时间序列大图、辅助进程与宿主内存参考、8 副本表、逐步表）
└── <backend_label>/<stem>-<label>-x<N>/
    ├── group_summary.json   # 该组聚合指标 + 紧凑副本/逐步数据
    ├── group_samples.jsonl  # 对齐时间戳的组级内存/CPU/宿主 meminfo 时间序列
    └── replica_<i>/
        ├── summary.json     # 每步 wall/CPU/delay/rc/输出哈希与窗口内内存统计
        ├── samples.jsonl    # 单 VMM 每次采样明细
        ├── samples.csv
        └── steps/           # 每步原始 stdout/stderr（保留以支持 Tests run 核查）
```

报告针对多轨迹（例如 53 条）做了可扩展设计：
- **Figure 0**（跨轨迹几何均值聚合 + 平均峰值 PSS 节省）只画各后端一根柱，图的大小与轨迹条数无关。
- **汇总矩阵**支持关键字过滤、固定表头纵向滚动，每个指标只有一列（非基线单元格下方附小字比值/节省）。
- **Figure 1–3** 每 10 条轨迹自动分页成独立 SVG/PNG，浏览器里图片按原始像素宽度显示、横向滚动而不压缩
  变形，论文里也能直接取用单页图。
- **单轨迹详情页**用三行时序图（ΣRSS/ΣPSS → 各后端内部内存构成小多图 → 累计 VMM CPU）展示过程曲线。

## 离线自测

修改 `tracebench` 代码后可运行无需 root、不起虚拟机的离线自测（覆盖规格解析、asdax 分类互斥与求和、
刻度、数据集 Profile 解析与 OSWorld 共享模板 key、SWE `Tests run` 与 OSWorld prepare 分叉排除、多页图报告生成）：

```bash
python3 -m tracebench.selftest
# 或随免 root 回归一起跑：python3 -m lab test tracebench-selftest
```

## 依赖与常见问题

- `make artifacts release` 已跑过（`target/release/asdax`、`build/kernel/Image`、`build/initramfs.cpio.gz`、
  `build/bin/qemu-system-x86_64` 或 `build/bin/firecracker`、`build/bin/regctl`、`build/bin/asdax-ublk-daemon`）。
- Python 侧：主进程 Python ≥3.11（`tomllib`）且**只需标准库**。只有跑 `--backends agentenv` 时才需要能
  `import e2b==2.46.0` 的 Python（默认 `sys.executable` / `PATH` 上的 `python3`，可用 `--e2b-python` 指定）。
  出 PNG 需要 `rsvg-convert`；没有时仍输出 HTML 与 SVG。
- `sudo -n` 必须可用。`asdax serve` 以 root 在 `build/state` 运行并监听自动分配的空闲端口（可用
  `--asdax-port` 固定、`--asdax-port-range` 改 hostfwd 端口段，默认 `24600-25600`），收到 SIGTERM 会先
  销毁全部沙箱再退出；脚本退出时会清理自己启动的 serve。不要与另一个正在使用同一 `state-dir` 的
  `asdax serve` 同时跑（`serve` 启动时的 `cleanup_stale` 会清理该 state-dir 下的残留沙箱目录）。
- 带长 `delay_time` 的完整轨迹组可能跑几十分钟到数小时，默认 `--sandbox-timeout 7200` 秒，
  `--command-timeout` 默认 SWE-bench 300 秒、OSWorld 600 秒；若轨迹单步编译/测试更久可调大
  `--command-timeout`。
- OSWorld 桌面沙箱内存开销比纯 shell 构建大，且 8 个 4G 桌面并发在 31 GiB 宿主上容易触碰
  `--min-host-avail-mib`（默认 2048 MiB）保护阈值导致轨迹被排除；内存较小的宿主跑 OSWorld 可适当调低
  `--concurrency`（如 2–4）或调小 `--memory`（各后端保持一致）。
