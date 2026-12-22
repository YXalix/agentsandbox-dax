#!/usr/bin/env python3
"""OSWorld 单条/多轨迹回放：支持 pmem、ublk、daxfs 三种 rootfs 模式的构建、并发压测与内存 A/B 对比。

本脚本是兼容薄壳（保留全部 OSWORLD_* 环境变量与默认参数），实现位于共享引擎
`dev/replaybench/`。OSWorld 与 SWE-bench 的统一入口是 `dev/replay-bench.py`
（`--dataset osworld|swe-bench`，支持 `--only`/`--limit` 子集、`--bench-kind developer|bench`），
完整统一协议见 `docs/replay-bench.md`。

只依赖 Python 标准库；suite 只提供 benchmark/agent_replay runner 代码，其运行依赖
由 uv 安装到 build/osworld-smoke/venv。轨迹默认读仓库自带的 traces/osworld/
（x86_64 走 replays-x86，aarch64 走 replays-arm，可用 --traces-dir 覆盖）；
镜像位置参数可省略，缺省按 guest 架构取 traces/osworld/manifest.json。
必须在 agentsandbox-dax 仓库内运行本脚本（不要求当前目录是仓库根目录）。
OCI 镜像由 asdax/regctl 直接拉取，不使用 Docker。

环境前提
========
* Linux x86_64（guest 只支持 KVM，需可用 /dev/kvm）或 Linux aarch64；
  check/build/mock/replay/bench/ab/all 需要 root（ublk、loop 挂载、/proc）。
* 已安装 make、cargo、uv、curl、fincore、mke2fs、tar、gzip、zstd、gcc；
  首次全量构建还需要内核/QEMU 的常规编译依赖。
* daxfs 模式额外需要 mkdaxfs：make artifacts（含 daxfs 目标）会构建并安装到
  build/bin/mkdaxfs（scripts/build-mkdaxfs.sh，无需宿主内核头文件）。
* 私有 registry 凭据沿用 Docker 配置。report 阶段只读已有结果，不需要 root、
  模板、服务或网络。
* 有 /dev/kvm 时自动使用 KVM，否则使用 TCG（x86_64 guest 只支持 KVM，会在
  check 阶段直接报错）。TCG 仅用于功能与内存结构验证，耗时/性能结论必须在
  KVM 上复测；内核或 QEMU 变更后必须重跑 build（--force）重建模板，旧快照
  不可跨版本复用。

三种模式对照
============
三种模式的 guest 主内存（RAM）都通过每沙箱私有 COW ublk 设备（memory-cow.raw，
模板 memory.raw 由 daemon 以 buffered I/O 只读打开）映射为 QEMU id=mem VMA。
区别在 rootfs 与文件数据的存放和共享方式：

* pmem（--mode pmem，默认模板 osworld-smoke）：
  - 镜像：OCI 层扁平化为未压缩 EROFS（-Enoinline_data，保留 S_DAX），按 128 MiB
    对齐后作为只读 virtio-pmem（id=pmem → pmem_lower VMA），所有沙箱共享同一
    宿主机文件页缓存；每沙箱另有独立可写 ext4 upper-pmem.ext4（id=upmem →
    pmem_upper VMA），guest 内挂载 erofs + ext4 + overlayfs 三层。
  - guest 缓存：lower/upper 普通文件的 read() 与 mmap() 均走 FS-DAX，不占 guest
    页缓存；但 erofs 目录没有 S_DAX，find/路径解析会把目录块读入 guest 页缓存，
    且三层 VFS 的 dentry/inode slab（SReclaimable）逐层叠加。
* ublk（--mode ublk，默认模板 osworld-smoke-ublk）：
  - 镜像：OCI 层扁平化为单个可写 ext4（rootfs.ext4，--disk 容量预留进文件系统），
    每沙箱一个 COW ublk 设备（稀疏 rootfs-cow.raw）以只读 virtio-blk 挂给 guest
    直接读写挂载，guest 内无 overlayfs。
  - guest 缓存：guest 内自行缓存全部文件数据（计入 guest Cached 与 RAM PSS）；
    跨沙箱仅通过 daemon buffered I/O 共享宿主机 rootfs.ext4 / rootfs-cow.raw 页缓存。
* daxfs（--mode daxfs，默认模板 osworld-smoke-daxfs，固定启用 --backing-pmem）：
  - 镜像：OCI 层直接构建 daxfs split 镜像（复用与 pmem 相同的 pmem-noinline EROFS
    缓存，只读 loop 挂载后运行 mkdaxfs，不再解包第二份 rootfs）。文件数据写入
    backing.img，super+base 元数据+overlay+64 MiB pcache 写入 region.raw（均按
    128 MiB 稀疏对齐）。pcache tag 为 32-bit 页偏移，支持 >4 GiB 的大 rootfs。
  - 运行：两块以 ublk 为后端的 virtio-pmem——pmem0 为每沙箱私有 COW ublk
    （region-cow.raw，id=pmem → pmem_lower VMA，模板 region.raw 只读，防止 guest
    直接写 /dev/pmem0 投毒其他沙箱）；pmem1 为池化共享只读 direct-I/O ublk loop
    （id=daxdata → pmem_backing VMA），guest 以 backing_phys= 挂载。
  - guest 缓存：base 文件 read() 直接从共享 backing_mem 拷到用户态，read() 与
    MAP_SHARED mmap() 均不分配 guest 页缓存，纯读对 region-cow.raw 零写入。
    guest 内仅一层 daxfs（无 overlayfs）。

快速开始（单轨迹全流程）
========================
镜像缺省按 guest 架构取 traces/osworld/manifest.json（x86_64 用 -amd64，aarch64
用 -arm64），也可显式传第二个位置参数覆盖。

    dev/osworld-smoke.py /path/to/agent-workload-benchmark-suite --mode pmem

等价于 --stage all，依次执行 check -> build -> mock -> replay -> report（all 固定为
单轨迹，不自动启动多轨迹并发）。默认写入
build/osworld-smoke/runs/<时间戳>-<pid>/<mode>/，要求模式子目录为空。
--mode 可换成 ublk 或 daxfs。

分阶段执行
==========
建议显式指定实验根目录 R。单模式读写 R/<mode>/（支持 pmem、ublk、daxfs 三个子目录
并存），每次执行更新该目录的 summary.json/summary.md 并追加 stages.jsonl；
run-config.json 会校验跨阶段参数一致（轨迹与并发参数除外）。

    S=/path/to/agent-workload-benchmark-suite
    I='swr.cn-north-4.myhuaweicloud.com/kunpeng-ai/osworld-official-amd64:latest'
    R=build/osworld-smoke/runs/osworld-demo
    MODE=daxfs  # pmem | ublk | daxfs

    dev/osworld-smoke.py --stage check  "$S" "$I" -o "$R" --mode "$MODE"
    dev/osworld-smoke.py --stage build  "$S" "$I" -o "$R" --mode "$MODE"
    dev/osworld-smoke.py --stage mock   "$S" "$I" -o "$R" --mode "$MODE"
    dev/osworld-smoke.py --stage replay "$S" "$I" -o "$R" --mode "$MODE"
    dev/osworld-smoke.py --stage report "$S" "$I" -o "$R" --mode "$MODE"

各阶段职责：
* check：检查宿主权限/架构、suite runner 与 traces/osworld/ 完整性、外部命令与磁盘余量；
  不编译、不拉镜像、不起服务。
* build：make artifacts release（含用户态 mkdaxfs），按 --mode 强制重建模板，
  安装 Python 依赖，并选择当前架构轨迹池中步骤最少的一条轨迹。默认通过 --customize
  执行 dev/osworld-customize-rootfs.sh（去掉镜像自带 4.4 GiB /swapfile 避免 overlayfs
  copy-up 堵死启动，放宽桌面 unit / prepare.sh 等待到 300 s；OSWORLD_CUSTOMIZE='' 关闭）。
* mock：启动独立 asdax serve（仅监听 127.0.0.1 随机空闲端口），执行 runner check 和
  不创建沙箱的 mock 回放，随后停止服务。需要 build 产物。
* replay：启动独立服务，周期采集 guest envd、宿主机 /proc/meminfo、QEMU 分 VMA
  RSS/PSS 与各 backing 文件 fincore，执行真实单条回放并读取 replay-result.json，
  随后停止服务。可不经 mock，但必须有 build 产物。prepare 步返回码非 0、缺少
  OSWORLD_TASK_PREPARED、缺少 guest 周期样本、host 样本或任一该模式必需的
  pagecache 通道时，即使轨迹顶层 succeeded=true 也判为失败（bench 同样检查）。
* bench：运行多轨迹 runner bench，按 ratios 逐批改变并发，采集全部 guest、host、
  QEMU 与 pagecache 时序。需要 build 产物，可不经 mock/replay。
* ab：自动构建基线与各实验组模板，以相同参数依次执行各组 bench，输出各组 HTML 报告、
  comparison.json/md、charts/*.svg 折线图与自包含 comparison.html（2..3 个模式，
  首个模式为基线，其余实验组分别与基线对比）。
* report：离线重建 command-timing.csv、envd-metrics.csv 和 index.html，并汇总
  replay/ 与 benchmark/ 中已有的 replay-result.json。不需要重复并发参数，自动沿用
  run-config.json；对 ab 根目录执行 --stage report 会读取 ab-config.json，刷新各组
  单模式报告并重新生成 comparison.md / comparison.html / charts/。

多轨迹并发与 A/B 对比
====================
    R=build/osworld-smoke/runs/osworld-ab
    # 默认对比 ublk（基线）与 pmem（实验组）
    dev/osworld-smoke.py --stage ab "$S" "$I" -o "$R" \
        --base-count 2 --ratios 1,2,4 --repeats 1 --total-multiplier 1

    # 对比 pmem（基线）与 daxfs（实验组）
    dev/osworld-smoke.py --stage ab "$S" "$I" -o "$R-pmem-daxfs" \
        --ab-modes pmem,daxfs --base-count 1 --ratios 1,2 --repeats 1

    # 三个模式一次跑全：ublk（基线）、pmem、daxfs 各自与 ublk 对比
    dev/osworld-smoke.py --stage ab "$S" "$I" -o "$R-all" \
        --ab-modes ublk,pmem,daxfs --base-count 1 --ratios 1,2 --repeats 1

    # 原地重跑已有 ab 目录的 bench 并重新出图（复用模板，不重建）
    dev/osworld-smoke.py --stage ab "$S" "$I" -o "$R-pmem-daxfs" \
        --ab-modes pmem,daxfs --force

    # 强制重新构建各组模板后再跑 bench（自动清理旧 bench 产物）
    dev/osworld-smoke.py --stage ab "$S" "$I" -o "$R-pmem-daxfs" \
        --ab-modes pmem,daxfs --rebuild

模板复用（先冒烟、再 ab 无需重复 build）：
* ab 默认不会无条件重建模板。对每个模式依次检查：R/<mode>/run-config.json（若
  存在）与当前 suite/镜像/模板名/资源/customize 一致、模板文件齐全、meta.json
  的 mode/memory/smp/disk/accel/upper_pmem/backing_pmem 匹配，且 snapshot.vmstate
  不旧于当前 build/kernel/Image 与 build/bin/<guest 架构 QEMU>；全部满足则直接
  复用并跳过 build，否则自动构建该模式。
* 因此推荐先对各模式分别执行 --stage build 与 --stage replay 完成单轨迹冒烟，
  再直接运行 --stage ab --ab-modes <m1>,<m2>[,<m3>] -o "$R"：各组冒烟产物保留在
  R/<mode>/replay/，ab 只跑多轨迹 bench 与对比报告，不再重复拉镜像/格式化 rootfs。
* --force 只清理旧 bench 产物与采样后重跑；--rebuild（或 OSWORLD_REBUILD=1）
  强制重建模板并自动连带 --force 清理旧 bench 产物。

--ab-modes 接受 pmem、ublk、daxfs 中任意 2..3 个互不相同的模式，格式为
基线,实验组[,实验组2]（默认 ublk,pmem；三模式即 ublk,pmem,daxfs）。首个模式是
基线，节省 = 基线 − 实验组、按实验组分别计算：正数表示该实验组占用更少，负数
表示占用更多。comparison.json（schema 2.0）按模式名存各批绝对值、savings 按实验
组嵌套；折线图基线恒为红色虚线，各实验组实线。ab 根目录写入 ab-config.json 记录
模式列表与镜像参数，重复执行或离线 report 时会校验一致性；也兼容事先只含
R/<mode>/ 单模式冒烟产物的目录（子目录须为 --ab-modes 的子集）。

ratio=k 时启动 k 个执行进程、每进程最多 N=base-count 个 worker，RUNNING 上限和每批
任务数（total-multiplier=1 时）都是 k*N；重复次数由 repeats 控制。默认 N=2、
ratios=1,2、repeats=1，TCG 上不要盲目提高并发。

只跑一种模式的多轨迹并发：
    dev/osworld-smoke.py --stage build "$S" "$I" -o "$R" --mode ublk
    dev/osworld-smoke.py --stage bench "$S" "$I" -o "$R" --mode ublk \
        --base-count 2 --ratios 1,2,4 --repeats 1
    dev/osworld-smoke.py --stage report "$S" "$I" -o "$R" --mode ublk

mock/replay/bench 在阶段结束或失败时自动停止服务并清理沙箱。模板在阶段结束后保留，
后续阶段和复跑无需重复拉镜像；显式重跑 build 才会重建模板。默认加 --skip-delays，
保留录制等待设 OSWORLD_KEEP_DELAYS=1。重复执行 mock/replay/bench/ab 要求对应输出
目录为空，或加 --force 删除旧阶段产物后原地重跑（run-config.json 与 stages.jsonl 保留；
ab 复用模板时同理，需强制重建模板用 --rebuild）。

产物布局
========
单模式产物位于 R/<mode>/（pmem、ublk 或 daxfs，ab 各模式的子目录并存）；ab 根目录
额外包含 ab-config.json、comparison.* 和 charts/：
  run-config.json                   跨阶段一致的输入、模板参数与轨迹选择
  stages.jsonl                      每次阶段执行的状态、耗时和错误
  summary.json / summary.md         最近一次执行及已有回放/并发的汇总
  logs/                             各阶段命令日志、serve.log、benchmark-serve.log
  mock/                             mock 的批次、任务与调度产物
  replay/tasks/<任务>/replay-result.json
  replay/command-timing.csv         每步耗时、CPU 与 guest 内存变化
  replay/envd-metrics.csv           guest 内存原始序列（mem_used_gib/mem_cache_gib）
  agent-guest-metrics.csv           guest /proc 表采样（agent vsock 通道）
  benchmark-agent-guest-metrics.csv 多轨迹 guest agent 采样
  replay/index.html                 自包含单轨迹指标报告（report 阶段生成）
  host-metrics.csv                  单轨迹宿主机 meminfo、QEMU 分 VMA RSS/PSS 与 fincore 总量
  pagecache-metrics.csv             单轨迹各 backing 文件的 fincore 明细
  benchmark/                        多轨迹 ratio/repeat、任务、CSV 与 HTML
  benchmark-host-metrics.csv        多轨迹 host/QEMU 时序，不覆盖单轨迹文件
  benchmark-pagecache-metrics.csv   多轨迹 backing fincore 明细
  benchmark-image-map.json          全部指向当前模板的 bench 映射
  ab-config.json                    ab 模式列表与公共参数（仅 ab 根目录）
  comparison.json / comparison.md   ab 同并发批次的各模式绝对值与逐实验组差值百分比（仅 ab 根目录）
  comparison.html / charts/         ab 自包含对比报告与各指标随并发变化折线图（仅 ab 根目录）

采样口径
========
* guest：runner 通过 envd GET /metrics 每 0.5 秒采样一次，并在每步前后采样；原始数据
  嵌在 replay-result.json 的 envd_metrics 中（bytes），并导出到 envd-metrics.csv。
  - mem_used = MemTotal - MemAvailable：内核 si_mem_available() 只扣除
    min(文件页缓存/2, wmark_low)（4G guest 的 wmark_low 约 55 MiB）与一半
    SReclaimable，因此 mem_used 已排除绝大部分可回收文件页缓存，近似匿名页 +
    shmem + 不可回收 Slab + 页表 + vmemmap 物化等占用，不能再减 mem_cache。
  - mem_cache = Cached + SReclaimable：包含 tmpfs/shmem（如 initramfs /agentenv、
    /run、/dev/shm）、非 DAX 页缓存（如 pmem 模式下无 S_DAX 的 erofs 目录块）、
    以及可回收 VFS slab（dentry/inode；pmem 为 overlayfs+erofs+ext4 三层，daxfs
    为一层）。三种模式的缓存归属不同，跨模式物理总量以 QEMU 总 PSS 为准。
* host：每 2 秒读取 /proc/meminfo 和本服务所有 QEMU 的完整 smaps，按命令行中
  memory-backend-file 的 id 与 mem-path 分类 VMA（内存字段单位 KiB）：
  - id=mem     → qemu_ram_*（guest RAM；private/shared RSS 与 PSS）
  - id=pmem    → qemu_pmem_lower_*（pmem 模式为共享 rootfs.erofs；daxfs 模式为每沙箱 COW pmem0 region）
  - id=upmem   → qemu_pmem_upper_*（pmem --upper-pmem 的每沙箱 upper-pmem.ext4）
  - id=daxdata → qemu_pmem_backing_*（daxfs --backing-pmem 的共享只读 pmem1 backing）
  - qemu_pmem_pss_kib = lower + upper + backing；其余 VMA 计入 qemu_other_pss_kib。
  RSS 会重复计算共享页，PSS 按比例分摊共享页；跨 QEMU 合计 RAM PSS 才是这些 VM 的
  RAM 物理页分摊总量。summary 的 host used = MemTotal - MemAvailable（把大部分可
  回收缓存视为可用），另保留 MemTotal - MemFree。
  CPU 列（host_cpu_* / qemu_cpu_* / ublk_cpu_*）：每 2 秒读取宿主 /proc/stat、全部
  QEMU 与 asdax-ublk-daemon 的 /proc/<pid>/stat，记录相邻样本的 jiffies 差值与占
  整机 CPU 容量的百分比（0–100%，同分母）。报告按 jiffies 加权求批次均值与峰值，
  区分 guest vCPU（QEMU）与宿主块设备 I/O（ublk daemon）的 CPU 开销。
* pagecache（fincore，单位 bytes）：pagecache-metrics.csv 以 kind/sandbox_id/path
  区分来源，各模式 kind 如下：
  - pmem：pmem_lower（模板 rootfs.erofs）、pmem_upper（每沙箱 upper-pmem.ext4）
  - ublk：ublk_rootfs（模板 rootfs.ext4）、ublk_rootfs_cow（每沙箱 rootfs-cow.raw）
  - daxfs：daxfs_backing（模板 backing.img）、daxfs_region_base（模板 region.raw，
    COW origin）、daxfs_region_cow（每沙箱 region-cow.raw）
  - 通用：ublk_memory_base（模板 memory.raw）、ublk_memory_cow（每沙箱 memory-cow.raw）
  COW 设备（rootfs/region/memory）由 daemon 以 buffered I/O 打开，fincore 反映
  backing 文件的真实宿主机驻留；daxfs 的 backing.img 由 daemon 以 O_DIRECT 只读
  loop 打开，文件本身 fincore 恒接近 0，共享驻留应看 QEMU 的 pmem_backing VMA PSS。
* TCG 下 daxfs 冷启动 GNOME 可能超过镜像内 start-desktop.sh 写死的 40 s 等待
  上限导致桌面服务重启，OSWorld GUI 对比建议在 KVM 上进行。
* guest 和 host 文件都有 wall_ts，host 另有 Unix timestamp；summary.json/md 汇总
  三类样本数、首尾值、峰值与采样错误。非零命令退出不必然代表轨迹失败，以
  replay-result.json 顶层 succeeded 为准；只有当前请求的阶段全部成功才返回 0。
* agent（vsock 通道，默认开，OSWORLD_AGENT_SAMPLE=0 关闭）：本工具经
  POST /sandboxes/{id}/agent 直达 guest agent 并发执行 cat /proc/meminfo
  /proc/vmstat /proc/stat，按 guest 采样间隔写 agent-guest-metrics.csv
  （meminfo 字段 + vmstat 计数 + guest_cpu_*_jiffies / procs_running /
  procs_blocked / ctxt，envd 不暴露的原始口径）；报告按批次聚合 guest 整机
  CPU busy / steal / iowait 与每 VM busy 均值/峰值，并与 envd 的 cpu_used_pct
  及 wall_ts 最近邻对齐（used/cache 差值）作为两通道等价性证据。通道失败只
  计数，不影响阶段成败。ab 对比报告精简为 daxfs 相对其它模式的内存节省、执行效率与 CPU
  占用三节，并各配一张随并发变化的折线图（memory-savings.svg、execution-efficiency.svg、
  cpu-usage.svg）。

可选覆盖（分阶段复用输出目录时必须保持一致）
============================================
OSWORLD_MODE / --mode           pmem、ublk 或 daxfs，默认 pmem
OSWORLD_AB_MODES / --ab-modes   ab 的 基线,实验组[,实验组2] 模式列表，默认 ublk,pmem
OSWORLD_REBUILD=1 / --rebuild   ab 强制重建模板（默认复用兼容且未过期的模板）
OSWORLD_TEMPLATE               模板名，默认 osworld-smoke[-ublk|-daxfs]；
                               在 ab 中作为前缀自动追加 -<mode>
OSWORLD_TRACES_DIR / --traces-dir
                               轨迹数据集目录（含 dataset.yaml / image-map.json），
                               默认仓库内 traces/osworld/
OSWORLD_IMAGE                  OSWorld OCI 镜像，默认取 traces/osworld/manifest.json
                               中当前 guest 架构对应的镜像
OSWORLD_MEMORY / OSWORLD_SMP / OSWORLD_DISK
                               guest 资源，默认 4G / 2 / 8G
OSWORLD_API_PORT               API 端口，默认随机空闲端口
OSWORLD_PORT_RANGE             envd 转发端口段，默认 22000-24000
OSWORLD_REQUEST_TIMEOUT_SEC    API 请求超时，默认 300
OSWORLD_COMMAND_TIMEOUT_SEC    单命令超时，默认 600
OSWORLD_GUEST_SAMPLE_INTERVAL_SEC
                               guest envd 采样间隔（秒），默认 0.5，最小 0.1
OSWORLD_HOST_SAMPLE_INTERVAL_SEC
                               host/QEMU/pagecache 采样间隔（秒），默认 2
OSWORLD_BASE_COUNT / OSWORLD_RATIOS / OSWORLD_REPEATS
                               bench 并发参数，默认 2 / 1,2 / 1
OSWORLD_TOTAL_MULTIPLIER       每并发槽任务倍数，默认 1
OSWORLD_KEEP_DELAYS=1          保留轨迹录制等待，默认跳过
OSWORLD_AGENT_SAMPLE=0         关闭 guest agent（vsock）采样通道，默认开
"""


# The code lives in dev/replaybench/ (shared with SWE-bench via
# dev/replay-bench.py); this shim keeps the documented OSWorld invocation
# and the OSWORLD_* environment overrides.
import sys

from replaybench import osworld_main

if __name__ == "__main__":
    sys.exit(osworld_main())
