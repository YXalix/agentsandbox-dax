# Handoff: agentsandbox-dax — Phase 2 Step 0/Step A/Step B 完成，Step C 待开工

- 更新于 2026-12-21 10:09 CST；仓库 `/home/nashzhou/code/agentsandbox-dax`，分支 `main`。
- **接手先核实**：`git status`、`python3 -m lab ls`、`build/state/ublk-daemon.pid`、cpu governor。
- 写时状态：工作树有本文件及下列 10 个实现/测试/文档文件未提交；无 lab guest、无 qemu/asdax/ublk-daemon 残留；20 个 CPU 均为 `powersave`。
- 当前候选内核 `build/kernel/Image` md5 `bd039cedba8d9c156fc4dc5dfa7d321a`；备份在 `build/ab/daxfs-stepb/Image`。Step B 的 Step A 配对基线 Image 在 `build/ab/daxfs-stepa/Image`（md5 `b129324d8ce524ce930c23dbaa19c01b`）。
- 用户全程用中文；回复用中文。

## 本会话完成的工作

### 1. Step 0：×5 基线与 ftrace duration 归因

- daxfs/ext4-DAX 都已用 `--iters 5` 重跑并 `lab bench pin --force`：
  - `build/bench/daxfs-bench-mflt-daxfs-20261221-091257.json` → `mflt-daxfs-backing-pmem`：mmapread **430.5K faults/s**。
  - `build/bench/daxfs-bench-mflt-ext4dax-20261221-091307.json` → `mflt-ext4dax-pmem-ext4-dax`：mmapread **1746.8K faults/s**。
  - 两者 `mmapread-minflt=65536`，仍是 256 MiB 全 4K fault；ublk 原 ×5 基线未动。
- **重要异常**：daxfs mmapread 首轮 1756.8K/s，后续四轮约 412–431K/s；中位数仍约 0.43M，但噪声带膨胀到 ±312%。ftrace 显示 cold 比 warm 慢，不能把首轮快解释成缓存冷/热收益；该现象待查，现有 compare 对这项的噪声带很宽。
- `lab/bench.py` 的 `--perf` 已从只抓 write_iter 扩成：
  - `function_graph` 过滤 `daxfs_*`、`overlay_lookup*`、`vmf_insert_pfn_prot`、xarray 函数；符号先从 guest `available_filter_functions` 求交集（直接写 glob 曾因实际符号是 `overlay_lookup.isra.0` 而失败）。
  - 独立 `data/fault.bin` 连采 cold/warm 各 1024 次 fault；完整 trace 写 `build/bench/ftrace-mmapread-{cold,warm}.txt`，日志输出 `### FTRACE-DUR-{COLD,WARM}` 的 n/total/avg/med/p95。
  - **不要用 `drop_caches` 当 base_pfns 冷态保证**：它不会清掉 inode 内 xarray；独立、此前未 mmap 的 `fault.bin` 才是可靠 cold。
- Step 0 原始归因（`daxfs_dax_fault` 中位）：cold **1.670 µs**、warm **0.728 µs**；warm 每次仍先付 `daxfs_overlay_get_page` **0.328 µs**，cold 还在 `daxfs_base_file_data` 内重复做一次 overlay miss。
- 原始 trace 已另存 `build/bench/ftrace-step0-mmapread-{cold,warm}.txt`；通用文件名会被后续 `--perf` 覆盖。

### 2. Step A：base-PFN 快路径与跨 guest 失效

实现位于 `kernel/daxfs/`，不走补丁：

- `file.c`：base-PFN 命中前移到 overlay hash 前；新增 `daxfs_base_file_data_impl(..., overlay_done)`，cold fault 已完成 overlay 查询后不再重复 miss。
- `daxfs_format.h`：overlay header 原保留区取 8 字节为 `data_epoch`，reserved 从 `4096-72` 改为 `4096-80`；**布局大小和格式版本不变**，mkdaxfs 对整个 overlay 清零，所以旧/新镜像初值都为 0，无需 mkdaxfs 新补丁。
- `overlay.c`：每次成功发布 data page 后用共享 CAS 递增 `data_epoch`；必须 CAS，其他 kernel 不持有本机 `ovl_lock`。
- `daxfs.h`/`inode.c`：per-inode `base_pfns_lock`（rwlock）+ `base_pfns_epoch`。epoch 改变时整棵 base-PFN xarray 失效；命中与填充都复查共享 epoch，避免跨 guest copy-up 后长期映射旧 base 页。
- 锁内 `xa_store` 用 `GFP_ATOMIC`；truncate shrink 的 `xa_erase(base_pfns)` 也纳入同一把锁。
- 没有采用 open/mmap 批量预热：当前 bench 计时从 mmap 后开始，只把成本挪到 mmap 会制造虚假吞吐提升；Step B 应做真正的批量 PTE 插入。

### 3. Step A 实测结果

- 配对基线：`build/bench/daxfs-bench-stepa-base-daxfs-20261221-092211.json`，pinned slug `stepa-base-daxfs-backing-pmem`。
- 候选：`build/bench/daxfs-bench-stepa-pfn-epoch-20261221-092957.json`，label `stepa-pfn-epoch`。
- ftrace（候选日志 `build/bench/stepa-pfn-ftrace-driver.log`）：
  - cold med **1.670 → 1.352 µs**；
  - warm med **0.728 → 0.313 µs**。
- 端到端 micro ×5：mmapread **426.7K → 436.3K faults/s（+2.3%）**；`lab bench compare` exit 0，seqwrite −0.6%，其余无判定回归。结论：**overlay hash 已不是剩余约 4 倍差距的主因，通用 mm/fault 路径与逐页插入才是 Step B 的目标**。
- compare 输出中的 Image md5 不同是预期 A/B 注记，不是 stale baseline。

### 4. 正确性与 e2e 验证

- `make kernel` 通过。
- `make smoke` 曾在候选内核上 5/5 通过；新增测试后 `python3 -m lab test daxfs-backing-pmem` 通过。
- `guest/helpers/faultfile.c` 新增可选 `<offset> <text>` mmap 内容校验；原两参数调用不变。
- `lab/tests/daxfs_backing_pmem.py` 新增：
  - 本地先填 base-PFN → copy-up → mmap 读到新内容；
  - 第二台 guest 共享同一可写 region 执行 copy-up → 第一台 guest 的已缓存 mmap 读到新内容。
- SWE-bench 短轨迹 `vaskoz__dailycodingproblem-go-763` 已用 `--force-rebuild` 重建两份模板并回放：
  - 33/33 步完成，32 IDENTICAL + 1 STDOUT_DIFF；唯一差异是 `ls -la` 的 `total 16`/`total 99` 块统计，**硬差异 0，verdict PASS**。
  - 单次 wall：ublk 3.755 s、daxfs 4.467 s；仅作冒烟，不作 L3 性能结论。
  - 日志 `build/replay/stepa-vaskoz-driver.log`。
- **当前唯一未绿项**：最终两次完整 `make smoke` 都是 `pmem-vmemmap` 的 EROFS「mkfs、mount、DAX write >8 MiB」MemFree 阈值失败，其余 4 套通过；`python3 -m lab test pmem-vmemmap` 单跑通过。该点不经过 daxfs 改动，按无关瞬态失败保留，未为凑绿修改测试；当前 `build/selftest/last/pmem-vmemmap.log` 仍是 FAIL，接手时如实复核。
- 结论与 profiling 新口径已回填 `docs/verification-playbook.md`，ctFS 映射更新在 `docs/pmem-fs-survey.md`。

## 本会话追加：Step B fault-around 批量插入完成

- **持续迭代的最新性能总表在 `docs/verification-playbook.md` 的「最新性能对比（持续更新）」**：含 Step 0/A/B、ext4-DAX、ublk/mTHP 全 micro 指标、B vs A、SWE-bench e2e 与 run/Image 索引；后续步骤必须更新该表。
- `kernel/daxfs/file.c` 新增共享只读 `daxfs_dax_map_pages`：默认 16 页一批，解析阶段复用 Step A epoch/PFN 逻辑，随后在一个 PTE 锁区间内插入整批；原始页由批量映射覆盖时返回 `VM_FAULT_NOPAGE`，pcache 与不能直接 PFN 插入的页保留 `->fault` fallback。`daxfs_resolve_read` 是单页/批量共同入口。
- **关键修复**：Step A 的 base-PFN xarray 写入用 `xa_mk_value`，读取漏了 `xa_to_value`。实测首轮 PFN `0x122d00`，第二轮变成编码值 `0x245a01`，映射错误物理页，表现为零校验和、用户态读取极慢以及首轮 1.75M/后续 0.43M 的离群。修正后五轮校验和一致，异常消失。
- 正式 Step B ×5：`build/bench/daxfs-bench-stepb-fault-around-fixed-20261221-100711.json`，已 pin 为 `stepb-fault-around-fixed-backing-pmem`。与包含 Step A 的 `daxfs-bench-stepa-pfn-epoch-20261221-092957.json` 对拍：mmapread **436.3K→12.578M pages/s（+2782.7%，improved）**，minflt **65536→4097**；cold 首轮 5.093M，后四轮 12.0–12.8M。其余项 compare 无判定回归。早期未修 `xa_to_value` 的 `stepb-fault-around{,-perf}` 和 `stepb-debug-pfn` run 只作归因，勿用于性能结论。
- 验证：`make kernel`、两次 `make smoke` 均 5/5；`daxfs-backing-pmem` 新增 16 MiB mmap ≤272 faults、同一 base 文件重复映射内容断言，本地/跨 guest copy-up 均通过。
- SWE-bench vaskoz 已 `--force-rebuild` 重建双模板并回放：33/33 步，32 IDENTICAL + 1 个既有 `ls total` STDOUT_DIFF，硬差异 0、PASS。ublk 3.68 s、daxfs 4.48 s，与 Step A 基本相同；**micro 收益明确，但此 e2e 未体现加速**。日志 `build/replay/stepb-vaskoz-driver.log`。
- root 下 `uv` 不在 PATH，回放使用 `sudo -E /home/nashzhou/.local/bin/uv run ...`；首次 `sudo -E uv` 仅报 command not found，未启动 guest。

## 下一步：Step C PMD / 大页

1. 先查 daxfs 与 ext4-DAX 两个形态 PMD 都不 engage 的条件（文件偏移、VMA 地址、extent/物理连续性、`FS_DAX_PMD`），再决定 daxfs 自实现 PMD；Step B 已超过 DAX core 1.75M，但 mTHP 77M 仍高一个数量级。
2. 配对基线使用上述 Step B run/Image；micro 走 `lab bench compare`，收益验收只认 e2e。
3. 旧待查：单线程 seqwrite `mutex_lock` 高占比；OSWorld mmap 占比仍只是假设，可用 agent 通道采 `/proc/vmstat` pgfault 定量。

### kernel-ab 本次踩点

`scripts/kernel-ab.sh daxfs:HEAD` 在「working tree 与 HEAD 完全相同」时能保存 `build/ab/daxfs-053e51f/Image`，但 canonical rebuild 什么也没做，最后按脚本的 md5 检查报 `canonical kernel was not rebuilt`。**这次基线文件有效且已实际用于 ×5**；若 ref 与候选源码相同，不要把该报错误判成基线缺失。

## 未提交状态（写完本 handoff 后）

- `M handoff-agentsandbox-dax-20261221.md`
- Step A+B：`M kernel/daxfs/{daxfs.h,daxfs_format.h,file.c,inode.c,overlay.c}`
- ftrace：`M lab/bench.py`
- 回归：`M guest/helpers/faultfile.c`、`M lab/tests/daxfs_backing_pmem.py`
- 文档：`M docs/verification-playbook.md`、`M docs/pmem-fs-survey.md`
- 本会话未做任何 commit（用户未要求）。建议提交分组：Step 0 ftrace / Step A 内核+回归 / 文档+handoff。

## 环境与产物索引

- x86_64 + KVM；测量时 governor 固定 `performance`，结束已恢复 `powersave`；sudo -n 可用。
- root replay 后已 chown 回 `build/{lab,bench,state,replay}`，清理 `build/state/ublk-daemon.{pid,sock}`；无残留 guest/daemon。
- 仅 SWE-bench vaskoz 两个模板已强制重建到候选内核；其他模板在内核变更后仍应视为过期，使用前按 `make rebuild-templates` 或对应 `--force-rebuild` 处理。
- 详细构建/补丁规程看 `AGENTS.md`；各套件与性能结论唯一真源看 `docs/verification-playbook.md`。
