# 验证 playbook

回归、基准与 A/B 对比的统一手册：入口、各套件断言、写法约定与已知坑。
AGENTS.md 只保留入口指针，细节以本文为准。

## 统一回归入口

`make smoke`（免 root 快集）/ `make smoke-all`（追加 root 集）= `python3 -m lab test [--all]`。

- 每套是 `lab/tests/<name>.py` 的 `run(argv)`，runner 把它当独立进程跑、**只看退出码**（`0`=过、`97`=前置缺失 SKIP+HINT、其余=FAIL），日志在 `build/selftest/last/<suite>.log`。
- root 套件由 runner 自动 `sudo -n -E` 重入，并把 `target/debug`、`build/lab`、`build/selftest` 属主改回调用者。
- 单套：`python3 -m lab test <name> [-- --keep]`（失败时保留 guest 供 `python3 -m lab console|exec <name>` 查看），或直接 `python3 -m lab.tests.<module> [参数]`。
- `--list` 自描述；注册表在 `lab/tests/__init__.py`（新增套件 = 新模块 + 一行 `Suite`）。
- guest 侧 C 小工具在 `guest/helpers/*.c`（`lab.tools.helper(name)` 按 guest arch 静态编译到 `build/lab/helpers/<arch>/`）。

### lab 测试写法

```python
from lab.tests.common import guest

with guest(name, memory=..., pmem=[(path, ro)], disks=[...], files={...}) as vm:
    vm.agent.check(...)
```

- `guest(...)` 起临时 VM（busybox+agent initramfs）；guest 内一律 `vm.agent.check(...)`（参数不做 glob，要 shell 特性就传 `sh -c`；以镜像为 root 用 `root=`）。
- host 侧证明用 `lab.host`：`resident` = mincore 驻留字节数；`sharing` = 两个 QEMU 的 pagemap PFN 交集，本机内核隐藏 PFN 时退回「两边 smaps Rss 之和远大于文件单份驻留」。
- ublk 设备用 `lab.ublk.UblkDaemon`。测量不符抛 `Failure`，前置缺失抛 `Skip(what, hint)`；各套断言与阈值见模块 docstring。
- 测试 rootfs：`scripts/mk-testroot.sh`（busybox 全 applet + PID 1）；initramfs 入口解析 `aenv_root=|aenv_gate=`（缺省 `pmem`）。

## 各套件

- **pmem 共享 vmemmap**（`pmem_vmemmap.py`）：同一内核下 2 GiB vs 6 GiB pmem 的 MemFree 差 = 每 GiB struct page 开销（共享内核 ≈0，经典 16 KiB/MiB）；再量 DAX mmap 缺页 256 MiB 的按需物化（≈4 MiB，二次缺页 ≈0）。基线内核用 `scripts/kernel-ab.sh 0005` 生成后 `make pmem-smoke PMEM_ARGS="--baseline <Image>"`。
- **erofs 页缓存共享**（`erofs_ishare.py`）：三块同内容盘（vda/vdb 带 `--xattr-inode-digest`、`inode_share,domain_id=t1` 挂载；vdc 无 digest 普通挂载作对照），看 drop_caches 后的 `Cached` 增量：单文件 ≈8 MiB、同挂载第二份 ≈0、跨镜像 ≈0、普通挂载两份 ≈16 MiB；O_DIRECT 在共享挂载被拒、普通挂载可用；各挂载 md5 与 host 一致。需要 mkfs.erofs ≥ 1.9（`make erofs`）。
- **两 guest 共享只读 lower**（`daxfs_share.py [erofs|daxfs]`）：两台 VM 映射同一 virtio-pmem 文件各读 80 MiB + mmap 48 MiB；断言 host 单份驻留、`sharing()` 成立、guest `Cached` 不涨、md5 与 host 一致。EROFS FS-DAX 会物化 vmemmap、DAXFS 不会——这项成本只打印不断言。
- **daxfs 双 pmem**（`daxfs_backing_pmem.py`）：pmem0=region、pmem1=backing.img，`backing_phys=` 直读——读 80 MiB + mmap + 从镜像执行程序后 `Cached`/`Buffers`/`nr_file_pages` 增量为 0、MemFree 掉幅 <4 MiB；并回归烤前 md5 对拍、`MAP_PRIVATE` COW 隔离、非对齐部分页写的 COW 播种、base 目录 `/etc` 上叠挂 tmpfs、`utimensat`（setattr 自死锁回归）。
- **daxfs split 作 guest 根**（`daxfs_split_rootfs.py`，root）：pmem0=region + `/dev/vda`（`lab.ublk` 起私有 daemon，建只读 O_DIRECT loop over backing.img），命令全部以镜像为 root；验证 base 读（marker/seed/busybox）、daxfs 根上挂 proc 与 tmpfs、write()/mmap 写/删除/嵌套目录（guest 报告的 md5 vs `agent.get` 拉回后 host 算的 md5）、全树 md5 列表。
- **产品路径**（root，`crates/asdax/tests/{cow_isolation_smoke,agent_smoke}.rs`，`#[ignore]`，runner 以 `cargo test … --ignored` 跑；共用脚手架 `crates/asdax/tests/common/`：私有 state/runtime、`Env` 的 `Drop` 兜底防 panic 泄漏 root 进程）：
  - cow：COW 隔离、直接写 `/dev/pmem0` 投毒不污染模板与邻沙箱、teardown 零 STOP_DEV 超时。
  - agent：模板带 vsock 设备、恢复 VM 的 cid=端口、中继+404、exec/push/pull、超时、双沙箱互不串线。

## daxfs 性能基准

`make bench-daxfs`（= `python3 -m lab bench`，`lab/bench.py` 驱动；`BENCH_LABEL=<名字>`/`--label` 打标签，`BENCH_MODE`/`--mode` = `backing-pmem|ublk-rootfs` 选形态，结果写 `build/bench/daxfs-bench-<label>-<ts>.{json,log}`，JSON schema 与旧 bash 驱动一致）。

- `backing-pmem` 免 root（daxfs 双 pmem 直映射）；`ublk` 需 root（**产品 ublk 基线**：单层可写 ext4 根直接挂 /dev/vda，无 daxfs 无 pmem，`mkfs.ext4 -d` 灌树、daemon `create_loop read_only:false`）。两模式同 workload 同测试直接对拍；bench 的 `ublk` 与 OSWorld 的 `--mode ublk` 同义。
- 旧 bench 形态 `ublk`（daxfs + backing 走只读 O_DIRECT loop + pcache/kernel_read）已删除，名字现指产品 ublk 基线；bench 产物在 `build/` 下不入库，仓库内不存在历史 JSON 歧义。
- 镜像构建在 host 侧（busybox 树 + 数据 + `mkdaxfs`/`mkfs.ext4`），guest 用 lab `Vm` 启动后 image 挂 `/mnt/root`、bench 经 agent 以 `root=/mnt/root` chroot 执行；`### BENCH` 输出走 vsock 流回并解析，console 不再是传输介质（dmesg 戳串行问题消失）。
- guest 端微基准在 `guest/helpers/daxfs-bench.c`（经 `lab.tools.helper` 编译，helper 已加 `-pthread`）：seqread（base read()）、mmapread/mmappriv（MAP_SHARED PFN 直插 vs MAP_PRIVATE 每故障拷贝的 faults/s）、seqwrite（新文件 copy-up）、overwrite（base 文件写覆盖）、concwrite（多线程写不同文件 + 读回校验，`BENCH_CONC_THREADS`/`--conc-threads` 可调）、recycle（6 轮建/写/删同一池预算，无回收会 ENOSPC）、statwalk（open+fstat+close），并采样读后 guest page cache 增量。
- **判定只看退出码**（缺数据/命令失败/verify 失败才失败），数值是测量不是断言；对比时注意 ext4 基线的读写大数字是 guest page cache 现象（稳态读要常驻 cache、写延迟回写，memory 代价见读后增量采样），daxfs 的数字是零缓存直通的真实代价。

### profiling kit

`BENCH_PERF=1`/`--perf` 把宿主 perf 二进制+依赖库带进镜像（guest arch 随宿主，二进制直接可用；perf 从 guest 全局命名空间跑、指向 `/mnt/root` 下路径，perf 输出不落在被测文件系统里），跑完常规指标后对写/读故障路径做 `perf stat`（无 PMU 时回退 `cpu-clock,context-switches,page-faults`）+ `perf record -g` + ftrace `function_graph`（过滤 `daxfs_*`，先预热清缓冲再采，避开 exec 自身的缺页流量），热点表打进日志（`### PSTAT/PREPORT/FTRACE`），`perf.data` 经 `agent.get` 拉回 `build/bench/perf-<tag>.data`。内核侧已开 `CONFIG_FTRACE/DYNAMIC_FTRACE/FUNCTION_GRAPH_TRACER/KPROBES/KPROBE_EVENTS/UPROBE_EVENTS`（x86_64-dax.config 已回填）。

**宿主注意**：vPMU 需 `kvm` 模块参数 `enable_pmu=1`（默认 N、sysfs 0444 只能改后重载：`modprobe -r kvm_intel kvm && modprobe kvm enable_pmu=1 && modprobe kvm_intel`，重启失效）；且混合架构 CPU（Alder/Raptor Lake，`X86_FEATURE_HYBRID_CPU`）被内核**无条件强制关 vPMU**（`kvm_init_pmu_capability`），此时只能用软件事件采样——cpu-clock + callchain 足够做热点归因。

已有结论：写路径 ~83% 时间在 overlay 结构操作（unlink 回收 43%、publish 17%、lookup 10%、alloc 10%，拷贝仅 16%）；`daxfs_write_prealloc` 超 256 页直接跳过批量化（大写全退化逐页）；读故障 41.7% 在 `overlay_lookup`（base 页无 PFN 缓存层）。已知约束：concwrite 的墙钟聚合在 pthread create 前后取时间（按线程时长差算会虚高）；vCPU 数默认 4，与线程数匹配，否则量的是 KVM futex 交接不是内核锁。

## 性能基线与优化方案

daxfs 长期性能工作的统一方案。约束背景：agent 沙箱时代一致性要求弱，要的是**执行效率 + 低内存占用**（原生 overlay 扩展方向）；关键事实：`kernel/daxfs/` **不走内核 DAX 框架**（无 iomap/`dax_direct_access`，`memremap` + 自实现 `vmf_insert_pfn_prot`，4K-only、无 readahead、无 PMD 大页 fault），因此缺 DAX 框架多年打磨的机制，需要一个 DAX 框架对等基线来定标。领域全景与「论文 → 机制 → 落点」索引见 [pmem-fs-survey.md](pmem-fs-survey.md)。

### 纪律（所有测量与对比的统一规则）

- **单一 harness、单一 schema**：一切测量走 `python3 -m lab bench`（agent vsock 回传，不走 console）；结果 JSON 统一含 `label / arch / accel / mode / kernel / Image md5 / 逐次原始值`。任意两个 run 直接对拍，不给单个优化手写对比脚本。
- **对比必须成对**：每个优化项带配对基线——内核级用 `scripts/kernel-ab.sh daxfs:<ref>` 出基线内核，daxfs 侧同 Image 双 label。
- **噪声带自推**：重复次数 L1 微基准 ×5、L2 场景 ×5、L3 e2e ×3，报 median；噪声带由同配置基线重跑推导，不用手工阈值。冷态（guest `drop_caches`）与热态分开记录；x86 host 固定 cpu governor；Image 判等只看 md5（同源重建 md5 也会变，只判"变/没变"）。
- **两层结论分开**：micro/L4 资源层只做归因，e2e（SWE-bench replay / OSWorld ab）判定收益；优化验收只认 e2e。

### workload 金字塔 × 形态矩阵

| 层 | 内容 | 状态 | 指标 |
|---|---|---|---|
| L1 微基准 | seqread / mmapread / mmappriv / seqwrite / overwrite / concwrite / recycle / statwalk | 已有（`guest/helpers/daxfs-bench.c`） | ops/s、faults/s、MiB/s |
| L1 缺口 | `exec-cold`（固定 ELF 冷启动 N 次）、`open-tree`（小文件树全量 open+fstat） | 待加（同一 helper 内） | wall、min_flt/maj_flt |
| L2 场景 | bash/python 冷启动、单次 agent exec 回环（vsock RTT + 命令耗时） | 待加（脚本编排 L1 即可） | wall + 分解到 fault/lookup |
| L3 e2e | SWE-bench replay、OSWorld ab、多沙箱 memory-bench | 已有全套 | 轨迹 wall、每沙箱 RAM、吞吐 |
| L4 资源 | 读后 page cache 增量（bench 已采样）、vmemmap materialized 计数、MemFree 差、host 单份驻留 | 方法论已有（`pmem_vmemmap`/`daxfs_share` 套件） | MiB / 计数 |

形态（`--mode`，同一套 workload 打全部形态；**`ublk` = 产品 ublk 基线**，与 OSWorld 同义）：

- `backing-pmem`：daxfs 双 pmem 直映射，免 root——daxfs 本征性能。
- `ublk`：产品 ublk 基线，page-cache 型 ext4——读写大数字含缓存现象，内存代价看 L4 读后增量。
- `pmem-ext4-dax`（Phase 1 新增）：ext4 `-o dax` on pmem——**内核 DAX 框架对等基线**；现有基线没有一条走 DAX 框架路径，daxfs 一直没有同口径的对手。

跨架构：性能判定只在 x86_64 KVM 做；aarch64 TCG 全套照跑但只验"不回归、不崩"（tcg 绝对值无意义，相对 A/B 有效）。

### 阶段

- **Phase 0（不改代码，现有工具直接跑）**：`make bench-daxfs` 跑 `backing-pmem` vs `ublk` × `--perf`；再手工挂 ext4 `-o dax` on pmem 对照一轮。产出第一张归因表。已有结论（上文）覆盖了写路径与读故障，**exec/mmap 冷启动侧仍是盲区**——由 Phase 1 的 `exec-cold` 补上。
- **Phase 1（评测固化，代码只动 bench 侧）**：① `lab/bench.py` 加 `pmem-ext4-dax` 形态；② `daxfs-bench.c` 加 `exec-cold`/`open-tree`；③ `lab bench compare <A> <B>`：统一 schema 对拍 + 噪声带 + 回归判定，baseline 存 `build/bench/baselines/<slug>.json`、随 Image 重建重钉；④ 本节即文档。
- **Phase 2（优化主战场，每项一个完整 A/B 周期）**，按已有证据排序：
  1. **overlay 热路径**：读故障 41.7% 在 `overlay_lookup`——给 base 页建 PFN 缓存层（ctFS 式翻译）、open/mmap 时批量预热；写路径 83% 在 overlay 结构操作——publish/unlink-recycle/alloc 批量化。
  2. **`write_prealloc` 批量化**：>256 页退化逐页的路径恢复批量。
  3. **2MB extent 对齐 + PMD fault + fault-around**：对 exec 冷启动预期最大，但等 `exec-cold` 数据证明收益再排期。
  4. （可选，弱一致授权下）写路径 SplitFS 式去日志。
  每项流程：改 daxfs → `kernel-ab.sh daxfs:<ref>` 配对 → smoke（只看退出码）→ bench compare → replay/OSWorld 抽查 → 结论回填上文"已有结论"。
- **Phase 3（长期运转）**：优化 PR 必附 compare 输出；baseline 随模板重建重钉；轨迹池按季度扩充，防 workload 过拟合。

### 指标 → 优化项映射（评测通用性的落点）

| e2e 症状 | 归因层 | 对应优化 |
|---|---|---|
| 冷启动 / exec 慢 | `exec-cold` 的 min_flt 量级 | PMD fault、fault-around、overlay 旁路 |
| 只读吞吐低 | mmapread faults/s、`overlay_lookup` 占比 | PFN 缓存层、extent 连续性 |
| 并发写 / 多沙箱扩展差 | concwrite + L4 内存增量 | overlay CAS 竞争、prealloc |
| 内存占用超标 | L4 page cache / vmemmap | pcache-share、noinline 大文件 |

## SWE-bench 轨迹回放

自闭环验证已入仓库：轨迹在 `traces/swe-bench/`（`manifest.json` 绑定轨迹 → 模板对/OCI 镜像/overlay-pool），驱动器 `dev/replay.py`（e2b SDK 2.46 经 `uv run --with e2b==2.46.0`，root 运行）：

```bash
sudo -E uv run --with e2b==2.46.0 python3 dev/replay.py \
    --trajectory vaskoz__dailycodingproblem-go-763
```

同轨迹在 ublk 基线与 daxfs 各跑一遍逐步对拍（rc/stdout/stderr），输出 `build/replay/runs/<轨迹>-<时间戳>/<mode>/replay-result.json` + `compare.csv`；模板缺失时按 manifest 自动构建（模板自身 build 记录见模板约束，`traces/swe-bench/README.md` 有模板对照表）。外部 `agent-workload-benchmark-suite` 的回放方式见 [swebench-replay.md](swebench-replay.md)。

## OSWorld 模式对比（ab 阶段）

`dev/osworld-smoke.py --stage ab --ab-modes pmem,daxfs ...`（代码在 `dev/osworld/` 包：common/sampler/report/stages/smoke 五模块，`dev/osworld-smoke.py` 是薄壳入口兼使用手册，ab 子阶段也经它重入；report 半边 ReportMixin 只读产物可独立复用）。

- 支持 `pmem|ublk|daxfs` 任意两种模式同参数 A/B（`--ab-modes 基线,实验组`，默认 `ublk,pmem`；节省 = 基线 − 实验组），自动写 `<输出根>/ab-config.json` 供 `--stage report` 离线重算。
- `ab` 默认复用配置匹配且 `snapshot.vmstate` 未旧于 `build/kernel/Image` 与 `build/bin/<guest 架构 QEMU>` 的模板（先单模式 `build`+`replay` 冒烟后可直接跑 `ab` 不再重建），`--force` 只重跑 bench，`--rebuild` 强制重建模板并连带清理旧 bench。单轨迹 runbook 见 [osworld-single-trace.md](osworld-single-trace.md)，多沙箱 bench 协议见 [osworld-memory-bench.md](osworld-memory-bench.md)。x86_64 与 aarch64 宿主都可用（x86_64 guest 只支持 KVM）；镜像与轨迹池（`replays-x86`/`replays-arm`）随 guest 架构配套。
- 采样口径：QEMU `id=pmem` 归入 `pmem_lower`（daxfs 下为 pmem0 region），`id=daxdata` 归入 `pmem_backing`（daxfs pmem1 共享 backing），`qemu_pmem_pss = lower + upper + backing`；daxfs `backing.img` 走 daemon `O_DIRECT`，host 文件 `fincore` 恒近 0，共享驻留看 `pmem_backing` VMA PSS；`region-cow.raw` 为 buffered COW，fincore 反映元数据+overlay+pcache 驻留。
- guest 采样双通道：envd `GET /metrics`（runner 侧，主通道）+ guest agent vsock 通道（本工具经 `POST /sandboxes/{id}/agent` 直读 `/proc/meminfo /proc/vmstat`，写 `agent-guest-metrics.csv`，`OSWORLD_AGENT_SAMPLE=0` 关闭，失败不阻塞阶段）；summary 把两通道按 `wall_ts` 最近邻对齐作等价性证据（MemTotal 应逐对相等；`mem_used` 差值随采样间隔增长属正常时间漂移，churn 约 100-200 MiB/s 的负载下 gap≈0 的对齐对差值应在个位 MiB）。
- 注意全部 18 条 OSWorld ARM 轨迹都是 `prepare.sh` + `runuser ... python3 pyautogui` GUI 操作。TCG 下 OSWorld GUI 镜像在 daxfs rootfs 上能进 systemd/GNOME，但 `gnome-shell` 冷启动到 `"GNOME Shell started at "` 需 50–80s（pmem 约 13s），会撞 `/opt/osworld/start-desktop.sh` 内写死的 `timeout 40`（exit 124 触发服务反复重启）；单轨迹实测 daxfs guest `mem_cache` 峰值约 90 MiB（pmem 约 1043 MiB、ublk 约 2301 MiB），`mem_used` 峰值约 1215 MiB（pmem 约 1581 MiB）。
- 另：`mm/memory.c` 的 `vmf_insert_pfn_prot` 有 `BUG_ON((VM_PFNMAP) && vma_is_cow_mapping)`，**不能**给 `MAP_PRIVATE` 文件映射直插 PFN；`cleanup_stale` 会先 `umount` 残留挂载再 `delete_stale_devices`，否则挂载句柄会让 `STOP_DEV` 每次阻塞 15s。
