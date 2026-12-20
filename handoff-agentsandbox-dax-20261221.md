# Handoff: agentsandbox-dax — Phase 1 评测固化完成，Phase 2 项 1 待开工

- 写于 2026-12-21 00:15 CST；仓库 `/home/nashzhou/code/agentsandbox-dax`，分支 `main`。
- **每个断言在写时为真，但接手前先核实**：git status、`python3 -m lab ls`、`build/state/ublk-daemon.pid`、cpu governor（本会话期间反复在 performance/powersave 间切换，收尾时已恢复 powersave）。
- 用户全程用中文；回复用中文。

## 本会话做了什么（全部实机验证）

1. **Phase 1 评测固化完成**（playbook 定义的四件事）：
   - ① `lab/bench.py` 加 `pmem-ext4-dax` 形态：host `mkfs.ext4 -d` 灌树 → virtio-pmem → guest `mount -t ext4 -o dax /dev/pmem0`，免 root。内核 `EXT4_FS=y` + `FS_DAX=y` + `FS_DAX_PMD=y` 已具备。
   - ② `guest/helpers/daxfs-bench.c` 加 `exec-cold`（每 iter drop_caches 的冷 exec，wall ms + 子进程 min_flt/maj_flt，`### BENCH-EC-COLD` 标记是否真冷）和 `open-tree`（readdir 全树 open+fstat，files/s + 自身 fault 增量）；后来又给 mmapread/mmappriv 加了 **minflt 真实 fault 计数**（rusage 差值，`### BENCH-MMFLT` + `mmapread-minflt` 等 EXPECTED 键）——这是判 PMD/mTHP 有没有 engage 的决定性信号。
   - ③ `lab bench pin|compare` 子命令：pin 把 run 钉成 label+mode 基线（`build/bench/baselines/<slug>.json`，--force 重钉）；compare 逐项对拍，噪声带=基线自身重复次极差/中位数，超带不利移动→regressed（exit 1 可作门禁），单次型标 no-band、未知方向标 info 只报告不判定，schema 不一致 fail，钉住基线与当前 Image md5 不符时打提示。已验证：跨模式对拍、slug 查找、陈旧注记、mismatch exit 1、自比 exit 0、复跑 exit 0。
   - ④ `docs/verification-playbook.md` 全部口径同步（模式列表、微基准清单、baseline 与对拍用法、金字塔、Phase 0/1 状态、已有结论回填、Phase 2 重排）。
2. **pmem-vmemmap 假阴性修复**（用户指出的瞬态 FAIL）：物化断言改 3 个全新 256 MiB 范围取中位数（单轮 MemFree 读数被 guest churn 吃掉过：0.2 vs 真实 ~4 MiB）；断言承诺不变，每轮明细打日志。套件 13s→24s，`make smoke` 5/5 稳定两轮。
3. **读后缓存采样点修复**（我自己引入的 bug）：exec-cold 的 drop_caches 会把 `MEM-AFTER` 采样点之前灌进 page cache 的 ~576 MiB 清掉 → 采样挪到 mmappriv 之后（`MEM-AFTER-READS`），summarize 同时报 after-benches。
4. **perf kit 修复（它从未工作过）**：`--perf` 的 perf 在 guest 里一直 rc=127——Arch 的 ldd 把 loader 行也打成 `=> ` 格式，loader 从未被解析/打包，ELF 解释器在 guest 全局命名空间缺失。已修：`_perf_kit` 按 `ld-` 前缀识别，PT_INTERP 路径（`/lib64/ld-linux-x86-64.so.2`；arm64 是 `/lib/...`，按宿主 ldd 输出取键）+ 库文件经 `Vm(files=…)` 放进 initramfs，perf exec 带 `LD_LIBRARY_PATH=/usr/lib`。现 guest 里 `perf version 7.3.9-1`，stat/record/perf.data 拉回全通。profiling workload 放大到 256 MiB×4（原 64 MiB×1 只有 ~10 个采样）。
5. **三形态 ×5 性能矩阵**（governor=performance，同一 Image `15ced3e7`）与两两 compare 全部跑完，结论已回填 playbook「已有结论」，要点：
   - 读 fault：daxfs mmapread 0.43M pages/s vs ext4-dax 1.66M vs ublk 77M；minflt 实测 65536/65536/**377**——两个 DAX 形态都全 4K（PMD 都没 engage），ublk 是 page cache mTHP 2M folio（~128 次 fault 插 256 MiB）。**daxfs 慢 4 倍是纯内核 fault 路径成本；批量插入的天花板已被 mTHP 标价**。
   - 写路径热点已变（旧「83% overlay 结构操作」作废勿引用）：`_copy_from_iter` 46%、`mutex_lock` 23%（单线程写吃这么多主锁——待查的新头号嫌疑）、overlay_lookup 7%、pool_free_batch 5%、xas 3%。
   - daxfs 对 ublk：exec-cold 快 10 倍（0.1 vs 1.1 ms）、seqread/concwrite/recycle 反超；ublk 赢的行全是热缓存现象，L4 代价 = 读后 guest 缓存 +258 MiB（daxfs +0）。OSWorld 口径：daxfs mem_cache 峰值 ~90 MiB vs ublk ~2301 MiB。
   - **用户定的 Phase 2 优先级：mmap fault 路径第一**（agent 沙箱场景 mmap 占比大，如 OSWorld）。
6. **基线**：`build/bench/baselines/mflt-{daxfs-backing-pmem,ext4dax-pmem-ext4-dax,ublk-ublk}.json`（新 schema 含全部 minflt 键）；注意 daxfs/ext4dax 是 iters=2（噪声带宽），ublk 是 ×5——**Step 0 应重跑前两个 ×5 并 re-pin**。旧 schema 基线已删。

## Plan（下一会话的主线，与 playbook Phase 2 一致）

目标：mmapread 0.43M → 追平 DAX core（1.66M），再向 mTHP 批量形态逼近。判定：micro 走 `lab bench compare` 门禁，验收只认 e2e。

- **Step 0 基线固化**：daxfs/ext4dax ×5 re-pin；ftrace duration 归因 `daxfs_dax_fault` 单次耗时（function_graph 基础设施已有，ftrace section 目前只抓 write_iter——扩 fault 抓取或手工 lab VM）；把本会话未提交改动提交掉（见下）。
- **Step A base 页 PFN 缓存层**（ctFS 式翻译替代 overlay_lookup，open/mmap 批量预热）。每项流程固定：`scripts/kernel-ab.sh daxfs:<HEAD>` 出配对基线 → 改 `kernel/daxfs/` → smoke → `lab bench compare mflt-daxfs-backing-pmem <新run>` → replay/OSWorld 抽查 → 结论回填 playbook。
- **Step B fault-around 式批量插入**（一次 fault 插一批 PTE；天花板 = mTHP 的 77M pages/s）。同流程。
- **Step C（数据支持才做）**：先查 DAX core PMD 在 bench 形态下不 engage 的原因（mmap 地址/文件偏移对齐？），再决定 daxfs 自实现 PMD 排期。
- 待查清单：单线程 seqwrite 的 `mutex_lock` 23% 占比；用户提的「OSWorld mmap 占比大」可用 OSWorld agent 采样通道加 `/proc/vmstat` pgfault 采样来定量（现为假设）。

## 未提交状态（git status，接手先处理）

- `M docs/verification-playbook.md`、`M lab/bench.py`、`M lab/cli.py`、`M guest/helpers/daxfs-bench.c`、`M lab/tests/pmem_vmemmap.py`（建议按逻辑分组提交：bench 功能 / vmemmap 修复 / perf kit 修复 / 文档）。
- `D handoff-agentsandbox-dax-20261219.md`——**不是本会话删的**（我的命令都不触碰仓库根目录；疑似用户自己清理）。提交前问用户：随删除落库 or `git checkout` 恢复。
- 本会话未做任何 commit（用户未要求）。

## 环境与规程（浓缩，细节以 AGENTS.md 为准）

- x86_64 宿主 + KVM；guest arch 随宿主。测量纪律：governor 固定 performance（跑完恢复 powersave）；只看退出码不接管道 tail（`| tail` 会吞退出码——本会话踩过）；root 跑完 `sudo chown -R` 回 build/{lab,bench,state} + 删 `build/state/ublk-daemon.{pid,sock}`；lab 的 daemon 是私有 socket 不受 build/state 残留影响；`pgrep -f` 会自匹配，用 `[a]` 括号模式。
- sudo -n 可用；root bench 命令：`sudo -n env "PATH=$PATH" "HOME=$HOME" python3 -m lab bench --mode ublk …`。

## 关键文件索引

- 模式/schema/compare：`lab/bench.py`（`compare_main`/`pin_main`/`_perf_kit`/`benches`）；CLI 帮助 `lab/cli.py`
- 微基准：`guest/helpers/daxfs-bench.c`（exec-cold/open-tree/minflt 全在这）
- 套件：`lab/tests/pmem_vmemmap.py`（中位数物化）
- 文档唯一真源：`docs/verification-playbook.md`（性能基线与优化方案 + daxfs bench + profiling kit 节均已更新到本会话口径）；仓库规约 `AGENTS.md`
- 产物：`build/bench/daxfs-bench-{m2,mflt}-*.json/log`、`build/bench/perf-{seqwrite,mmapread}.data`、`build/selftest/last/*.log`

## Suggested skills

- `handoff`（下次交接时）
- 无其他特定 skill 需求；调试 guest 用 AGENTS.md「已踩过的坑」+ 本文件规程节。
