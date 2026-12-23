# 验证 playbook

回归、基准与 A/B 对比的统一手册：入口、各套件断言、写法约定与已知坑。
AGENTS.md 只保留入口指针，细节以本文为准。

## 统一回归入口

`make smoke`（免 root 快集）/ `make smoke-all`（追加 root 集）= `python3 -m lab test [--all]`。

- 每套是 `lab/tests/<name>.py` 的 `run(argv)`，runner 把它当独立进程跑、**只看退出码**（`0`=过、`97`=前置缺失 SKIP+HINT、其余=FAIL），日志在 `build/selftest/last/<suite>.log`。
- root 套件由 runner 自动 `sudo -n -E` 重入，并把 `target/debug`、`build/lab`、`build/selftest` 属主改回调用者。
- 单套：`python3 -m lab test <name> [-- --keep]`（失败时保留 guest 供 `python3 -m lab console|exec <name>` 查看），或直接 `python3 -m lab.tests.<module> [参数]`。
- `--list` 自描述；注册表在 `lab/tests/__init__.py`（新增套件 = 新模块 + 一行 `Suite`）。
- **Firecracker 后端**：`LAB_VMM=firecracker python3 -m lab test` 让全部 fast 套件改用 Firecracker（KVM + 静态 musl 二进制，经宿主 vsock UDS 连 agent，无需 `/dev/vhost-vsock`）；手工起 guest 用 `python3 -m lab up --vmm firecracker`。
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

- **pmem 共享 vmemmap**（`pmem_vmemmap.py`）：同一内核下 2 GiB vs 6 GiB pmem 的 MemFree 差 = 每 GiB struct page 开销（共享内核 ≈0，经典 16 KiB/MiB；阈值 16 MiB 余量大，不抖）。物化断言**不看 MemFree**——补丁 0007 给每次真实 vmemmap 物化加了 `/proc/vmstat` 计数器 `vmemmap_materialized`，断言直接落在机制上（无采样、无中位）：建 256 MiB 文件 ≤8 页（仅 ext2 元数据块被块设备 page cache 弄脏时物化；数据直拷不物化）、整文件首遍 mmap 恰为 1024（= 256 MiB / 256 KiB-per-vmemmap-page）+ ≤8 页元数据、二遍 +0、原地覆盖（conv=notrunc）+0；阶段间用 `sync` 框住回写使计数确定。原「boot→write <8 MiB」MemFree 单点断言已删除（2026-12-21 观测到同二进制 FAIL↔PASS 翻转，stash 回退证实与代码无关）。基线内核用 `scripts/kernel-ab.sh 0005` 生成后 `make pmem-smoke PMEM_ARGS="--baseline <Image>"`。
- **erofs 页缓存共享**（`erofs_ishare.py`）：三块同内容盘（vda/vdb 带 `--xattr-inode-digest`、`inode_share,domain_id=t1` 挂载；vdc 无 digest 普通挂载作对照），看 drop_caches 后的 `Cached` 增量：单文件 ≈8 MiB、同挂载第二份 ≈0、跨镜像 ≈0、普通挂载两份 ≈16 MiB；O_DIRECT 在共享挂载被拒、普通挂载可用；各挂载 md5 与 host 一致。需要 mkfs.erofs ≥ 1.9（`make erofs`）。
- **两 guest 共享只读 lower**（`daxfs_share.py [erofs|daxfs]`）：两台 VM 映射同一 virtio-pmem 文件各读 80 MiB + mmap 48 MiB；断言 host 单份驻留、`sharing()` 成立、guest `Cached` 不涨、md5 与 host 一致。EROFS FS-DAX 会物化 vmemmap、DAXFS 不会——这项成本只打印不断言。
- **daxfs 双 pmem**（`daxfs_backing_pmem.py`）：pmem0=region、pmem1=backing.img，`backing_phys=` 直读——读 80 MiB + mmap + 从镜像执行程序后 `Cached`/`Buffers`/`nr_file_pages` 增量为 0、MemFree 掉幅 <4 MiB；并回归烤前 md5 对拍、`MAP_PRIVATE` COW 隔离、非对齐部分页写的 COW 播种、base 目录 `/etc` 上叠挂 tmpfs、`utimensat`（setattr 自死锁回归）。另起第二台 guest 共享同一可写 region，验证本地与跨 guest copy-up 都会让已缓存 base-PFN 的 mmap 读到新内容。
- **daxfs split 作 guest 根**（`daxfs_split_rootfs.py`，root）：pmem0=region + `/dev/vda`（`lab.ublk` 起私有 daemon，建只读 O_DIRECT loop over backing.img），命令全部以镜像为 root；验证 base 读（marker/seed/busybox）、daxfs 根上挂 proc 与 tmpfs、write()/mmap 写/删除/嵌套目录（guest 报告的 md5 vs `agent.get` 拉回后 host 算的 md5）、全树 md5 列表。
- **产品路径**（root，`crates/asdax/tests/{cow_isolation_smoke,agent_smoke,firecracker_smoke}.rs`，`#[ignore]`，runner 以 `cargo test … --ignored` 跑；共用脚手架 `crates/asdax/tests/common/`：私有 state/runtime、`Env` 的 `Drop` 兜底防 panic 泄漏 root 进程）：
  - cow（`product-cow-isolation`）：COW 隔离、直接写 `/dev/pmem0` 投毒不污染模板与邻沙箱、teardown 零 STOP_DEV 超时。
  - agent（`product-agent`）：模板带 vsock 设备、恢复 VM 的 cid=端口、中继+404、exec/push/pull、超时、双沙箱互不串线。
  - firecracker（`product-firecracker`）：`--vmm firecracker` 在 `ublk` / `pmem --upper-pmem` / `daxfs --backing-pmem` 三种模式下建模板、双沙箱恢复快照；断言 guest `eth0` 只有本沙箱 `/30`（与宿主 TAP 一致，不残留模板 VM 的 `ip=`）、vsock UDS 中继 PING/exec/push/pull、写隔离、`pmem` 双沙箱共享同一 `rootfs.erofs` inode 与同一 `MAP_PRIVATE` 内存 loop、`template delete` 在使用中拒绝、销毁后 TAP 无残留；缺 `build/bin/firecracker` 或非 root/无 KVM 时退出 97 SKIP。

## daxfs 性能基准

`make bench-daxfs`（= `python3 -m lab bench`，`lab/bench.py` 驱动；`BENCH_LABEL=<名字>`/`--label` 打标签，`BENCH_MODE`/`--mode` = `backing-pmem|ublk|pmem-ext4-dax` 选形态，结果写 `build/bench/daxfs-bench-<label>-<ts>.{json,log}`，JSON schema 与旧 bash 驱动一致）。

- `backing-pmem` 免 root（daxfs 双 pmem 直映射）；`ublk` 需 root（**产品 ublk 基线**：单层可写 ext4 根直接挂 /dev/vda，无 daxfs 无 pmem，`mkfs.ext4 -d` 灌树、daemon `create_loop read_only:false`）；`pmem-ext4-dax` 免 root（**内核 DAX 框架对等基线**：同一 `mkfs.ext4 -d` 灌树，镜像作 virtio-pmem namespace、guest `mount -t ext4 -o dax /dev/pmem0`——同 inode 操作走 DAX core 的 fsdax/PMD）。各模式同 workload 同测试直接对拍；bench 的 `ublk` 与 OSWorld 的 `--mode ublk` 同义。
- 旧 bench 形态 `ublk`（daxfs + backing 走只读 O_DIRECT loop + pcache/kernel_read）已删除，名字现指产品 ublk 基线；bench 产物在 `build/` 下不入库，仓库内不存在历史 JSON 歧义。
- 镜像构建在 host 侧（busybox 树 + 数据 + `mkdaxfs`/`mkfs.ext4`），guest 用 lab `Vm` 启动后 image 挂 `/mnt/root`、bench 经 agent 以 `root=/mnt/root` chroot 执行；`### BENCH` 输出走 vsock 流回并解析，console 不再是传输介质（dmesg 戳串行问题消失）。
- guest 端微基准在 `guest/helpers/daxfs-bench.c`（经 `lab.tools.helper` 编译，helper 已加 `-pthread`）：seqread（base read()）、mmapread/mmappriv（MAP_SHARED PFN 直插 vs MAP_PRIVATE 真 page PTE 直插（Step C1 起 COW 交给通用 mm）的 faults/s，**并报 `minflt` = 每轮真实 fault 次数**——判 PMD/fault-around 有没有 engage：256 MiB 应为 65536（全 4K）vs ~4096（16 页 fault-around）vs ~128（PMD）vs ~128+杂（mTHP 大 folio））、seqwrite（新文件 copy-up）、overwrite（base 文件写覆盖）、concwrite（多线程写不同文件 + 读回校验，`BENCH_CONC_THREADS`/`--conc-threads` 可调；可选 `[rounds]` 内部轮次，每轮写→校验→unlink 归还池页，存活集恒为 `threads × mib`，CLI 缺省 1 轮、`lab bench` 传 8 轮）、recycle（`lab bench` 传 48 轮建/写/删同一池预算，每轮存活 64 MiB，无回收会 ENOSPC）、statwalk（open+fstat+close）、exec-cold（固定 ELF 冷 exec，每 iter drop_caches，报 wall ms + 子进程 min_flt/maj_flt；`### BENCH-EC-COLD` 标记本次是否真冷）、open-tree（readdir 全树逐文件 open+fstat，报 files/s + 自身 fault 增量），并采样读后 guest page cache 增量（采样点在 mmappriv 之后——exec-cold/open-tree 排在 runs 末尾，exec-cold 的 drop_caches 会清掉热态，曾把读后缓存增量打成假 0）。
- **baseline 与对拍**：`python3 -m lab bench pin <run.json>`（`--force` 重钉）把一次 run 钉成该 label+mode 的基线（`build/bench/baselines/<label>-<mode>.json`）；`python3 -m lab bench compare <baseline|slug> <run.json>` 按基准逐项对拍：噪声带 = 基线自身重复次的极差/中位数（无手工阈值），超带的不利移动判 regressed（**exit 1，可作门禁**）、有利移动 improved、带内 flat；单次型基准（concwrite/overwrite/recycle）无重复次标 `no-band`、未知方向（`flt`）标 `info`，只报告不判定；schema 不一致（任一侧缺基准）直接 fail。钉住的基线 Image md5 与当前 `build/kernel/Image` 不一致时打提示——kernel A/B 属预期，否则 re-pin（基线随 Image 重建重钉）。
- **判定只看退出码**（缺数据/命令失败/verify 失败才失败），数值是测量不是断言；对比时注意 ext4 基线的读写大数字是 guest page cache 现象（稳态读要常驻 cache、写延迟回写，memory 代价见读后增量采样），daxfs 的数字是零缓存直通的真实代价。

### 最新性能对比（持续更新）

**当前状态：Step C3 完成（2026-12-21 傍晚，写路径批量引擎 + flushcache NT stores）；recycle/concwrite 短突发方差治理已完成（同日下午加长至 8×/48× 轮次，基线重钉为 `c2-burst8x-*`），共享可写 VMA 遗留调查已核实关闭（mm 已有 `vma_wants_writenotify` 保护，非 bug）。下一项候选：剩余差距（seqwrite 4.4 GiB/s vs ublk 10.4 GiB/s 的 page-cache 吸收差；overwrite/seqwrite 的 insert+freelist 回收成本）的归因、OSWorld 验证。** 每个优化步骤完成 A/B 后必须更新本节的「最新」列、相邻增量、e2e 表和 run 索引；保留此前步骤列，重钉 ext4-DAX/ublk 基线时同步更新参照列。下表均为 x86_64 KVM、governor=performance；重复项取 ×5 中位数，单次型取该 run 数值。K/M 分别表示 10³/10⁶。`B vs A` / `C1 vs B` / `C2 vs C1` 来自 `lab bench compare`（历史增量见 git），单次型 `no-band` 项只列数值变化，不作回归判定。Step 0/A 的 mmapread 受后来发现的 PFN 编码问题影响，只作历史迭代记录；Step B 已修复并增加重复映射内容断言。recycle/concwrite 原为 40-80 ms 级短突发 + 锁密集的单次型项，会话级方差极大（见 Step C2 条目的调查链），跨会话数值只作方向参考；同日下午已加长为 8×/48× 轮次，**Step C2、C3（最新）、ext4-DAX、ublk 四列的 recycle/concwrite 已更新为加长突发同口径数值**（`c2-burst8x-*` / `c3-nt-2-*` 基线，daxfs Image 为 `c644a27983af` / `4fe45cab9de4`），Step 0–C1 列保留当时的短突发历史值。

| 指标（单位） | Step 0 daxfs | Step A | Step B | Step C1 | Step C2 | **Step C3（最新）** | C3 vs C2 | ext4-DAX | ublk / mTHP |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| seqread（MiB/s） | 23399.0 | 22850.9 | 22837.9 | 22638.9 | 22960.3 | **22849.6** | −0.5% flat | 22199.7 | 18022.2 |
| mmapread（Kpages/s） | 430.5 | 436.3 | 12577.8 | 12530.8 | 16686.0 | **17482.9** | −2.7% flat | 1746.8 | 80027.2 |
| mmapread minflt（flt） | 65536 | 65536 | 4097 | 4097 | **129** | **129** | info | 65536 | 377 |
| mmappriv（Kpages/s） | 1039.2 | 1072.5 | 1066.1 | 12427.3 | 19348.8 | **18777.0** | −2.9% flat | 1766.5 | 49075.2 |
| mmappriv minflt（flt） | 16384 | 16384 | 16384 | 1025 | **33** | **33** | info | 16384 | 281 |
| overwrite（MiB/s） | 1758.8 | 1784.7 | 1756.9 | 1764.7 | 1788.9 | **3734.7** | +109.2% no-band | 3462.0 | 8537.1 |
| seqwrite（MiB/s） | 3267.5 | 3224.3 | 3221.3 | 3196.1 | 3119.6 | **4384.7** | **+38.0% improved** | 476.6 | 10407.9 |
| concwrite（MiB/s，8 轮） | 7025.0 | 7357.8 | 7082.4 | 7441.9 | 7208.7 | **13025.3** | +80.7% no-band | 1117.5 | 5027.5 |
| recycle（MiB/s，48 轮） | 9959.1 | 9544.0 | 9728.4 | 9306.2 | 9389.7 | **22181.7** | +136.2% no-band | 479.1 | 9152.3 |
| statwalk（Kops/s） | 2036.0 | 1981.8 | 1983.8 | 1989.9 | 1890.4 | **1671.4** | −6.2% flat | 1991.5 | 2036.0 |
| exec-cold（ms） | 0.1 | 0.1 | 0.1 | 0.1 | 0.1 | **0.1** | +0.0% | 0.1 | 1.0 |
| exec-cold minflt（flt） | 50 | 50 | 51 | 29 | 18 | **21** | info | 49 | 28 |
| exec-cold majflt（flt） | 0 | 0 | 0 | 0 | 0 | **0** | info | 0 | 1 |
| open-tree（Kfiles/s） | 1659.0 | 1658.5 | 1697.5 | 1663.7 | 1617.2 | **1335.0** | −17.4% flat | 1982.6 | 1980.5 |
| open-tree minflt / majflt（flt） | 0 / 0 | 0 / 0 | 0 / 0 | 0 / 0 | 1 / 0 | **1 / 0** | info | 0 / 0 | 0 / 0 |

Step C1 的 mmappriv 逐轮值为 **9.005 / 12.936 / 12.427 / 12.415 / 12.799 Mpages/s**（首轮 cold），minflt 稳定 1025（64 MiB / 16 页 fault-around ≈ 1024 + 杂项）；mmapread 与 mmappriv 同路径同速度。`C1 vs B` compare exit 0：**mmappriv improved，0 regressed**（首次 run 的 seqwrite −2.9% 复跑回到带内 −0.8%，判为漂移不作结论）。

Step C2 的 minflt 打到 PMD 地板：mmapread 129（256 MiB / 2 MiB = 128 窗 + 杂项）、mmappriv 33（64 MiB / 2 MiB = 32 窗 + 杂项）、smoke 16 MiB 场景实测 9 fault（8 窗 + 杂项）。mmapread 吞吐 ×4 run 稳定在 16.7–17.7M（首轮 cold 6.1M，PMD 首建 + 窗口缓存填充）；mmappriv 18.4–19.3M。`C2 vs C1` compare exit 0：**mmappriv improved，0 regressed**；recycle 原始 C2 run 的 −26.4% 为 no-band 环境漂移（调查链见下文 C2 条目，AB 内核复现）。

**recycle/concwrite 突发加长（2026-12-21 14:27，同一 Image `c644a27983af`，governor=performance）**：`concwrite` 由 1 轮 × 4 线程 × 32 MiB 改为 **8 轮**（每轮 unlink 归还池页，存活集仍 128 MiB，突发 ~40-80 ms → ~145 ms），`recycle` 由 6 轮 × 4 × 16 MiB 改为 **48 轮**（每轮存活 64 MiB，~40-55 ms → ~330 ms）。同日下午背靠背各 8 连跑：concwrite 极差 **37.0% → 7.0%**（旧 4933.0–7486.4 vs 新 7081.7–7589.0 MiB/s），recycle 极差 **2.7%**（9182.1–9431.6 MiB/s，且未再出现下午 6.7k 档的低位漂移）。与 `c2-pmd-backing-pmem` 对拍 exit 0、0 regressed，其余重复项全 flat（Image 未变）。后续对拍请用 `c2-burst8x-*` slug，避免与旧短突发基线在 `no-band` 项上产生口径差。

| SWE-bench vaskoz e2e | ublk wall | daxfs wall | 正确性 | 场景结论 |
|---|---:|---:|---|---|
| Step A | 3.755 s | 4.467 s | 33 步，硬差异 0，PASS | 单次冒烟 |
| Step B | 3.68 s | 4.48 s | 33 步，硬差异 0，PASS | 与 Step A 持平，未体现加速 |
| Step C1 | 3.748 s | 4.539 s | 33 步，硬差异 0，PASS | micro +11.7x；e2e 与 Step B 持平，收益待 OSWorld/更重轨迹验证 |
| Step C2 | 3.807 s | 5.203 s | 33 步，硬差异 0，PASS | micro minflt 打到 PMD 地板（−97%）；e2e 仍在带内持平（4.48/4.54/5.20 为同轨迹 run 间噪声），收益待 OSWorld/更重轨迹验证 |
| **Step C3（最新）** | **3.685 s** | **4.457 s** | **33 步，硬差异 0，PASS** | **micro 写路径 +38~136%；e2e 与 Step B/C1/C2 带内持平，收益待 OSWorld/更重轨迹验证** |

数据索引（性能和结论必须能回查到原始 run）：

| 列 / 场景 | 原始 run 或 pinned slug | Image md5 |
|---|---|---|
| Step 0 daxfs | `build/bench/daxfs-bench-mflt-daxfs-20261221-091257.json` | `15ced3e74ab2` |
| Step A | `build/bench/daxfs-bench-stepa-pfn-epoch-20261221-092957.json` | `b129324d8ce5` |
| Step B | `build/bench/daxfs-bench-stepb-fault-around-fixed-20261221-100711.json`；slug `stepb-fault-around-fixed-backing-pmem` | `bd039cedba8d` |
| Step C1 | `build/bench/daxfs-bench-c1-page-pte-rerun-20261221-115413.json`；slug `c1-page-pte-rerun-backing-pmem` | `b560c966dfce` |
| Step C2（最新） | `build/bench/daxfs-bench-c2-pmd-20261221-133514.json`（slug `c2-pmd-backing-pmem`，除 recycle/concwrite 外各项）；recycle/concwrite 加长突发取 `build/bench/daxfs-bench-c2-burst8x-20261221-142659.json`（slug `c2-burst8x-backing-pmem`） | `c644a27983af` |
| **Step C3（最新）** | `build/bench/daxfs-bench-c3-nt-{1,2,3}-20261221-1506*.json`（已 pin 为 `c3-nt-2-backing-pmem`，对拍基线 `c2-burst8x-backing-pmem`） | `4fe45cab9de4` |
| ext4-DAX | `build/bench/daxfs-bench-mflt-ext4dax-20261221-091307.json`（除 recycle/concwrite 外各项，`15ced3e74ab2`）；recycle/concwrite 取 `build/bench/daxfs-bench-c2-burst8x-ext4dax-20261221-142748.json`（slug `c2-burst8x-ext4dax-pmem-ext4-dax`，`c644a27983af`） | `15ced3e74ab2` / `c644a27983af` |
| ublk / mTHP | slug `mflt-ublk-ublk`（除 recycle/concwrite 外各项，`15ced3e74ab2`）；recycle/concwrite 取 `build/bench/daxfs-bench-c2-burst8x-ublk-20261221-142758.json`（slug `c2-burst8x-ublk-ublk`，`c644a27983af`） | `15ced3e74ab2` / `c644a27983af` |
| Step C1 e2e | `build/replay/c1-vaskoz-driver.log` | `b560c966dfce` |
| Step C2 e2e | `build/replay/runs/vaskoz__dailycodingproblem-go-763-20261221-133444/`（compare.csv + 各 kernel replay-result.json） | `c644a27983af` |
| **Step C3 e2e** | `build/replay/runs/vaskoz__dailycodingproblem-go-763-20261221-151458/`（compare.csv + replay-result.json，模板 --force-rebuild） | `9593d35c8dad`（与 `4fe45cab9de4` 同源码，UTS 时间戳 md5 差异） |

### profiling kit

`BENCH_PERF=1`/`--perf` 把宿主 perf 二进制带进镜像、loader/依赖库经 `Vm(files=…)` 放进 initramfs **全局命名空间**（perf 从 guest 全局命名空间跑、指向 `/mnt/root` 下路径，perf 输出不落在被测文件系统里；ELF 解释器按 PT_INTERP 绝对路径在全局根解析——曾因 loader 行被 ldd 的 `=>` 格式吞掉而从未真正跑通，rc=127，已修：ld- 前缀行按 `=>` 两侧分别取 PT_INTERP 路径与实际文件）。跑完常规指标后对写/读故障路径做 `perf stat`（无 PMU 时回退 `cpu-clock,context-switches,page-faults`）+ `perf record -g` + ftrace `function_graph`（过滤 `daxfs_*`、`overlay_lookup*`、`vmf_insert_pfn_prot` 与 xarray 函数，先预热清缓冲再采，避开 exec 自身的缺页流量）。读故障用独立 `fault.bin` 连采 cold/warm 两轮，完整 trace 写 `build/bench/ftrace-mmapread-{cold,warm}.txt`，日志的 `### FTRACE-DUR-{COLD,WARM}` 给每个函数的 n/total/avg/med/p95（函数时长含子调用，且有 ftrace 自身开销）。其余热点表打进日志（`### PSTAT/PREPORT/FTRACE`），`perf.data` 经 `agent.get` 拉回 `build/bench/perf-<tag>.data`。profiling workload 已放大到 256 MiB×4——cpu-clock 997 Hz 下 64 MiB×1 只有 ~10 个样本，表不可信。内核侧已开 `CONFIG_FTRACE/DYNAMIC_FTRACE/FUNCTION_GRAPH_TRACER/KPROBES/KPROBE_EVENTS/UPROBE_EVENTS`（x86_64-dax.config 已回填）。

**宿主注意**：vPMU 需 `kvm` 模块参数 `enable_pmu=1`（默认 N、sysfs 0444 只能改后重载：`modprobe -r kvm_intel kvm && modprobe kvm enable_pmu=1 && modprobe kvm_intel`，重启失效）；且混合架构 CPU（Alder/Raptor Lake，`X86_FEATURE_HYBRID_CPU`）被内核**无条件强制关 vPMU**（`kvm_init_pmu_capability`），此时只能用软件事件采样——cpu-clock + callchain 足够做热点归因。

已有结论（2026-12-21 重测，×5 中位、governor=performance、perf 采样已放大；**旧「写 83% overlay 结构操作 / 读故障 41.7% overlay_lookup」是旧内核与旧采集口径的结论，勿再引用**）：

- **读 fault 路径**：Step 0 已把 daxfs/ext4-dax 基线重跑 ×5 并 re-pin（同一 Image `15ced3e7`）：中位数 daxfs 0.430M pages/s vs ext4-dax 1.747M，minflt 两者都是 65536（256 MiB 全 4K 逐页 fault）。daxfs 首轮为 1.757M、后续四轮约 0.43M；Step B 已查明这是 base-PFN xarray 读取漏掉 `xa_to_value()` 导致后续轮映射错误物理页，并非缓存冷热现象。Step 0 ftrace（1024 次 fault）当时的归因：cold `daxfs_dax_fault` med 1.670 µs，warm 0.728 µs；warm 每次仍先付 `daxfs_overlay_get_page` 0.328 µs，cold 还在 `daxfs_base_file_data` 内重复做一次 overlay miss。
- **对手基线的数量级例证**：ublk（buffered ext4）mmapread 80.0M pages/s，minflt 仅 377——page cache 的 mTHP 2M 大 folio 一次 fault 插 512 页。这是批量插入收益的直接标价。
- **写路径热点**（perf 采样，**Step C3 已取代本结论**）：`_copy_from_iter` 46%（拷贝下限）、`mutex_lock` 23%（ovl 主锁，单线程下占比过高待查）、`overlay_lookup` 7%、`overlay_pool_free_batch` 5%、xas 3%。`write_prealloc` >256 页退化逐页仍成立。overwrite 上 ext4-dax 快 2.1 倍（原地写 vs copy-up）；seqwrite/recycle daxfs 反超 ext4-dax 6.5/19.6 倍（无 journal，按加长突发同口径数值）。
- **exec 冷启动不是短板**：exec-cold daxfs 0.1 ms vs ublk 1.1 ms（pmem 直映射 exec 快 10 倍）；e2e 的裁判是 OSWorld（gnome-shell 冷启动 50-80 s 是 ARM TCG 旧数据，x86 待测）。
- **Step A（2026-12-21，PFN 缓存快路径）**：`base_pfns` 热命中前移到 overlay hash 之前；overlay header 的保留 8 字节作为共享 `data_epoch`（格式版本不变，mkdaxfs 零初始化），每次成功发布 copy-up 用跨内核 CAS 递增，per-inode 读写锁负责整棵缓存的失效；cold 路径复用已完成的 overlay 查询，不再重复 miss。候选 ftrace：cold med 1.670→1.352 µs，warm 0.728→0.313 µs；配对 ×5 的端到端 mmapread 426.7K→436.3K faults/s（+2.3%，compare flat），seqwrite −0.6% 且其余项无回归。说明 overlay hash 已不是剩余 4 倍差距的主因，下一步是通用 mm 路径的批量插入。验证：5/5 smoke、跨 guest copy-up 新断言、33 步 SWE-bench 回放硬差异 0（单次 wall 只冒烟不判性能）。
- **Step B（2026-12-21，fault-around 批量插入）**：共享只读 VMA 新增 `->map_pages`，默认 16 页一批，在一个 PTE 锁区间内直接插入 overlay/base PFN；单页 `->fault` 与批量路径共用 `daxfs_resolve_read`，pcache/非对齐页保留单页 fallback。同步修复 Step A 的 `xa_mk_value`/`xa_to_value` 不对称：旧代码第二轮起把编码值当 PFN（实测 `0x122d00` 变成 `0x245a01`），造成错误物理映射、零校验和和首轮离群。最终 ×5：mmapread **436.3K→12.578M pages/s（+2782.7%，compare improved）**，minflt **65536→4097（−93.7%）**，cold 首轮 5.093M、后四轮 12.0–12.8M，五轮内容校验和一致；已超过 ext4-DAX 的 1.747M，mTHP 的 80.0M 仍是下一数量级参照。回归新增 16 MiB mmap ≤272 faults 与同一 base 文件重复映射内容断言；5/5 smoke、跨 guest copy-up 全绿。SWE-bench vaskoz 33 步回放硬差异 0、PASS，ublk 3.68 s / daxfs 4.48 s（Step A 为 3.755/4.467 s），**此 e2e 未体现加速，不能仅凭 micro 宣称场景收益**。正式 run：`build/bench/daxfs-bench-stepb-fault-around-fixed-20261221-100711.json`，已 pin 为 `stepb-fault-around-fixed-backing-pmem`。
- **Step C1（2026-12-21，MAP_PRIVATE 真 page PTE）**：private 映射恒带 `VM_MAYWRITE`（mprotect 可后补写），mm 核心禁止在 COW VMA 上插 special PFN PTE，故对齐 fs/dax.c 的现代做法：private 读 fault 经 `vmf_insert_page_mkwrite` 插 backing 设备页（refcount 每 PTE 一份、file rmap、先 `vmemmap_materialize_page`），写 fault 走 `do_cow_fault` 的 `cow_page` 直接填页 + `finish_fault` + `VM_FAULT_DONE_COW`（顺带消掉旧路径的双拷贝），写写 COW 交给通用 `do_wp_page`；`daxfs_dax_map_pages` 对 private 分支在同一 PTE 锁内批量插页 PTE（16 页/fault），`daxfs_page_immutable`/`daxfs_private_fault`（page-cache 私有路径）整体删除。实现踩了四个坑，均已修复并写入回归：①只读 MAP_SHARED 会清 `VM_SHARED` 只留 `VM_MAYSHARE`，判别器必须用 `VM_MAYSHARE`，否则共享只读映射误入 page 插入分支 SIGBUS；②backing 设备页 refcount 平时为 0，插页前必须 `folio_get`（`validate_page_before_insert` 拒绝 refcount=0）；③共享 FS-DAX vmemmap 按需物化，先 `vmemmap_materialize_page` 再碰 struct page（否则 vmemmap 地址 Oops）；④cow 分支绝不能用 `daxfs_resolve_read` 取数据指针——base-PFN 缓存命中时它只返回 PFN、`data=NULL`，`daxfs_copy_page(dst,NULL,0)` 会把 COW 页清零，表现为 chroot 下 image busybox 随机 GP fault/printf 无输出。×5：mmappriv **1066.1K→12.427M pages/s（+1065.7%，compare improved，0 regressed）**，minflt **16384→1025（−93.7%）**，与 mmapread 同路径同速度；exec-cold minflt 51→29（.text 也吃到 fault-around）；seqwrite 首跑 −2.9% 复跑回带内 −0.8%，判漂移。回归新增 `/faultfile -private`（16 MiB private mmap ≤272 faults、重复映射保字节、跨 guest copy-up 对新 private 映射可见）；5/5 smoke。SWE-bench vaskoz 硬差异 0、PASS，ublk 3.748 s / daxfs 4.539 s。正式 run：`build/bench/daxfs-bench-c1-page-pte-rerun-20261221-115413.json`，已 pin 为 `c1-page-pte-rerun-backing-pmem`。与 mTHP 仍有 3.9x 差距，路径在 Step C2 大 folio。

- **Step C2（2026-12-21，PMD fault + 整窗 sweep + 2 MiB 布局对齐）**：mm 核心在 `handle_pte_fault` 特意把 `__pte_alloc` 推迟到 `->fault` 之后（注释原文 "vm_ops->fault may want to allocate huge page"），所以 FS 在 `->fault`/`->map_pages` 里自行装 PMD 是 filemap `finish_fault`/`do_set_pmd` 同款的一等路径、不受 THP madvise 策略门控——这是本步的机制基础。两条探察结论对后来者值钱：① `.huge_fault` 派发被 `thp_vma_allowable_order(TVA_PAGEFAULT)` 门控（本内核 THP=madvise、bench 不 madvise → 永不触发），**这正是 ext4-DAX 实测 minflt=65536、PMD 从不 engage 的完整解释**；② 本环境 pmem `vmemmap_shift=0`（`drivers/dax/fsdev.c` 注释明示 folios remain order-0），struct page 恒 order-0 非 compound → fs/dax 的 PMD 路径（`vmf_insert_folio_pmd` 要求 order-9）在本树根本跑不通 → 私有映射放弃真 folio PMD。落地形态：`daxfs_try_pmd`——共享只读 VMA（`VM_PFNMAP` 已由 mmap 设置、`VM_MAYWRITE` 是 mprotect 上限故无 COW 破坏面）且 2 MiB 窗口完整落在 VMA 与 i_size 内、512 页物理连续且 2 MiB 对齐时，一次 `vmf_insert_pfn_pmd` 插单张 special PFN PMD；`daxfs_sweep_window`——其余读 fault 在一个 PTE 锁段内装满整个 PT（≤512 张 PTE，跳过已 present），私有映射保持 C1 的逐页真 page PTE 语义（写走 `do_wp_page` COW）。`map_pages` 对读 fault 让位（16 页批会以 NOPAGE 抢占 fault 使 sweep 永不运行），只给写 fault 保留预热批。`base_pmds` 窗口级 PFN 缓存（与 `base_pfns` 同把读写锁、同 `data_epoch` 失效）把每 fault 的 512 页连续性游走塌缩成一次 `xa_load`。布局前提：overlay 池 ≥512 页的批量 bump 先对齐到 2 MiB（bump 分配器天然吞掉 slack，purge 逐页回 free list 只降级 sweep 不破坏正确性）；**mkdaxfs 0006 把 ≥2 MiB 的烤入文件 extent 起止对齐到 2 MiB**——bench 的 seq.bin/over.bin 是烤入文件，mmapread 的 PMD 资格来自这里而非 overlay 对齐。顺带修复 C1 遗留：fault-around 私有分支在 PTE 锁内调 `vmemmap_materialize_page`（内部 `GFP_KERNEL` 可睡眠），materialize+pin 全部移到锁外。×5 正式 run：mmapread **12530.8→16686.0 Kpages/s（+33.2% flat；×4 run 16.7–17.7M）**，minflt **4097→129（−96.9%）**；mmappriv **12427.3→19348.8（+55.7% improved）**，minflt **1025→33（−96.8%）**；exec-cold minflt 29→18；compare exit 0（0 regressed）。smoke 断言 16 MiB mmap ≤272→≤16（实测 9 = 8 窗 + 杂项），新增 overlay 写入文件的 shared/private mmap 用例与内容回读断言；5/5 fast smoke + 8/8 smoke-all（root 集需 `sudo -n env "PATH=$PATH" "HOME=$HOME"`：secure_path 缺 cargo、root 的 rustup 无 default toolchain）。**recycle −26.4% 调查链**（no-band，不判回归）：`kernel-ab.sh daxfs:56e0b4b` 的 AB 内核（C1 代码）下午同样 6786 → 非 C2；逐项排除——池对齐（bench 全部 1 MiB 写 = 256 页/批 < 512，对齐根本不触发）、镜像布局（新旧 mkdaxfs 各建镜像跑最小 recycle 复现序列：4928 vs 4963 等值）、E-core 调度（taskset P 核不变）、宿主 page cache / THP compaction / KVM 重载 / 残留 root 进程均无效。上午 4 个 run（9306–10080）vs 下午 6 个 run（6671–6897）横跨 4 个不同内核代码，定性为 **40-80 ms 短突发锁密集微基准的会话级方差 + 宿主环境漂移**；已由同日下午的 8×/48× 加长突发治理（concwrite 8 连跑极差 37.0%→7.0%，见上文「recycle/concwrite 突发加长」）。e2e：vaskoz 回放 PASS 硬差异 0，ublk 3.807 s / daxfs 5.203 s（与 B 4.48 / C1 4.54 带内持平，micro 收益仍未在该轨迹体现）。正式 run：`build/bench/daxfs-bench-c2-pmd-20261221-133514.json`，已 pin 为 `c2-pmd-backing-pmem`。剩余差距（mmappriv 2.5x / mmapread 4.8x vs ublk）已不在 fault 次数（PMD 地板），在每页/每窗成本——下一步 `BENCH_PERF=1` 放大采样归因。**共享可写 VMA 遗留调查（2026-12-21 下午复核：误报，已关闭，内核未改）**：此前担心「共享可写 VMA 读 fault 以含 RW 的 `vma->vm_page_prot` 插 base PTE，后续写绕过 copy-up」——实际上 `daxfs_file_mmap` 在 `__mmap_setup` 阶段就挂上了含 `.pfn_mkwrite` 的 `vm_ops`，随后 `__mmap_complete`（`mm/vma.c:2833`）调 `vma_set_page_prot()` 时，`vma_wants_writenotify()`（`mm/vma.c:2241,2295`）见到共享可写 VMA 带 `->pfn_mkwrite` 就会自动把 `vm_page_prot` 降级为只读 `PAGE_COPY`；`mprotect` 补写时 `can_change_shared_pte_writable()`（`mm/mprotect.c:79`）也要求 `pte_dirty` 才直接改可写，干净的 base PFN PTE 仍保持只读。因此读 fault（sweep/单页）插的本就是只读 base PTE，首次写正常进入 `wp_pfn_shared` → `daxfs_dax_pfn_mkwrite` 做 overlay copy-up（未修复内核实测：宿主 `backing.img` 为 `r--s` 且 md5 不变、`region.raw` 更新、`pread` 与新 mmap 均读到新值）。已在 `daxfs-backing-pmem` 落地 `guest/helpers/shcow.c` 回归锁（直接 `PROT_READ|PROT_WRITE` 先读后写、`PROT_READ`+`mprotect`、跨 guest `pfn_mkwrite` copy-up 的 `data_epoch` 失效），8/8 smoke-all 通过。

- **Step C3（2026-12-21，写路径批量引擎 + flushcache NT stores）**：ftrace/perf 复查写路径时发现两个叠加问题：① 旧 `daxfs_write_prealloc` 批量路径是**死代码**——`daxfs_overlay_alloc_pages_batch` 只走 bump 且高水位永不回溯，bench 写入量（含 perf 的 1 GiB）一旦超过 384 MiB 池，批量预留每次都失败，所有写永久退回逐页路径；此前 pinning 表里的写数字全部是逐页路径数字。② 逐页路径每 4 KiB 页付：miss-probe 的 DAX 哈希探测（ftrace med 0.35 µs，perf 22.6%）、**两对 ovl_lock**（perf mutex_lock 13-23% 之谜即此，lock/unlock 的 barrier 语义在单线程下也是真实开销）、整页 COW 预填（随即被整页写覆盖的 memset/memcpy）、4 KiB 粒度的 copy_from_iter + drop_private_copies。落地（`kernel/daxfs/file.c` 新批量引擎 + `overlay.c`）：整段全新房**一次性 reserve**（bump 优先、耗尽后批量 pop freelist——旧批量路径因此复活为稳态）→ 只向端页写未覆盖区填 base 数据（整页覆盖页一次都不多写）→ 连续 run 单次 copy → **单锁批量 publish + 每 slice 一次 data_epoch + 一次 drop_private**（发布前内容已最终：并发读者见到的是 base  pre-write 态而非池内垃圾，比旧 publish-before-fill 语义更严；EEXIST 按写范围 memcpy 合并、ENOSPC/EFAULT 回卷 iov_iter 交回逐页路径兜底）+ 逐页 fallback 改裸 `xa_load`（miss 不再探测哈希，跨内核竞争交给 publish 的 EEXIST 收养）。随后 copy 占比反升到 68%（其余开销已除），上 **flushcache NT copies**（`_copy_from_iter_flushcache`/`memcpy_flushcache` 写池页免 RFO；`daxfs_write_fence()`=x86 sfence 并入 publish 前序保序，COHERENT 模型的跨 guest 一致性由宿主物理 cache 一致性保证，仅弱序需 sfence）。×3 正式 run 对拍 `c2-burst8x-backing-pmem`：**overwrite +106~112%、seqwrite +34~40%（compare 判 improved）、concwrite +77~84%、recycle +111~138%，三次 0 regressed**（overwrite/seqwrite 已反超 ext4-DAX 3.5 倍、ublk 的 recycle/concwrite 参照）。C3 后 profile：NT copy 64%（真实数据搬运地板）+ insert 6% + xa_store 4% + **freelist 回收生命周期 22%**（`overlay_pool_free_batch`/pop/`overlay_remove`，主要在 untimed unlink 阶段）。5/5 fast smoke；root 集全 PASS（含 daxfs-split-rootfs/cow/agent）。**pmem-vmemmap 套件 MemFree 抖动根治（当日傍晚，补丁 0007）**：当日该套件 `boot→write<8 MiB` MemFree 单点断言呈同二进制 FAIL↔PASS 翻转（stash 回退 C2 源码复现失败，证实与代码无关）——根因是物化页永不释放但全局 MemFree 有 ±1-2 MiB 的 KASLR/slab 抖动。不再用「多采样取中位」的统计绷带，而是给 `__vmemmap_materialize_page()` 加 vm_event 计数器（补丁 0007，`/proc/vmstat` 的 `vmemmap_materialized`，仅真实替换共享 PTE 才 +1），套件断言全部改为机制计数：建 256 MiB 文件 ≤8 页（数据直拷不物化；只有 ext2 元数据块走块设备 page cache 被弄脏才物化其 struct page）、首遍 mmap 恰 1024（=256 MiB/256 KiB-per-vmemmap-page）+ ≤8 页元数据、二遍 +0、原地覆盖 +0，阶段间 `sync` 框住异步回写；5/5 连跑值完全恒定，smoke-all 8/8。SWE-bench vaskoz：33 步硬差异 0 PASS，ublk 3.685 s / daxfs 4.457 s（模板 --force-rebuild，绑定新内核），e2e 带内持平。剩余候选：freelist 批量 pop（Schnorr 式一次 CAS 抓 N 节点）、insert 哈希成本。

已知约束：concwrite 的墙钟聚合在 pthread create 前后取时间（按线程时长差算会虚高）；vCPU 数默认 4，与线程数匹配，否则量的是 KVM futex 交接不是内核锁；recycle/concwrite 自 `c2-burst8x` 起为 ~145 ms / ~330 ms 突发（此前 40-80 ms 短突发同会话极差可达 37%，见 Step C2 条目调查链），跨会话漂移仍只看方向不看绝对值；root 集 smoke 需保留用户 PATH/HOME（cargo/rustup）；**SWE-bench 回放用 root 跑完会留 root 属主的 `build/state/ublk-daemon.sock`，会挡住普通用户的 serve——记得 `sudo rm -f build/state/ublk-daemon.sock build/state/ublk-daemon.pid`（daemon 已随 serve 退出，只残 socket）**。

## 性能基线与优化方案

daxfs 长期性能工作的统一方案。约束背景：agent 沙箱时代一致性要求弱，要的是**执行效率 + 低内存占用**（原生 overlay 扩展方向）；关键事实：`kernel/daxfs/` **不走内核 DAX 框架**（无 iomap/`dax_direct_access`，`memremap` + 自实现 `vmf_insert_pfn_prot`，4K-only、无 readahead、无 PMD 大页 fault），因此缺 DAX 框架多年打磨的机制，需要一个 DAX 框架对等基线来定标。领域全景与「论文 → 机制 → 落点」索引见 [pmem-fs-survey.md](pmem-fs-survey.md)。

### 纪律（所有测量与对比的统一规则）

- **单一 harness、单一 schema**：一切测量走 `python3 -m lab bench`（agent vsock 回传，不走 console）；结果 JSON 统一含 `label / arch / accel / mode / kernel / Image md5 / 逐次原始值`。任意两个 run 直接对拍，不给单个优化手写对比脚本。
- **对比必须成对**：每个优化项带配对基线——内核级用 `scripts/kernel-ab.sh daxfs:<ref>` 出基线内核，daxfs 侧同 Image 双 label。
- **噪声带自推**：重复次数 L1 微基准 ×5、L2 场景 ×5、L3 e2e ×3，报 median；噪声带由同配置基线重跑推导，不用手工阈值（`lab bench compare` 已把这一步自动化：基线自身重复次的极差/中位数）。冷态（guest `drop_caches`）与热态分开记录；x86 host 固定 cpu governor；Image 判等只看 md5（同源重建 md5 也会变，只判"变/没变"）。
- **两层结论分开**：micro/L4 资源层只做归因，e2e（SWE-bench replay / OSWorld ab）判定收益；优化验收只认 e2e。

### workload 金字塔 × 形态矩阵

| 层 | 内容 | 状态 | 指标 |
|---|---|---|---|
| L1 微基准 | seqread / mmapread / mmappriv / seqwrite / overwrite / concwrite / recycle / statwalk / exec-cold / open-tree | 已有（`guest/helpers/daxfs-bench.c`） | ops/s、faults/s、MiB/s、wall + min_flt/maj_flt |
| L2 场景 | bash/python 冷启动、单次 agent exec 回环（vsock RTT + 命令耗时） | 待加（脚本编排 L1 即可；内核侧归因已由 exec-cold/open-tree 覆盖） | wall + 分解到 fault/lookup |
| L3 e2e | SWE-bench replay、OSWorld ab、多沙箱 memory-bench | 已有全套 | 轨迹 wall、每沙箱 RAM、吞吐 |
| L4 资源 | 读后 page cache 增量（bench 已采样）、vmemmap materialized 计数、MemFree 差、host 单份驻留 | 方法论已有（`pmem_vmemmap`/`daxfs_share` 套件） | MiB / 计数 |

形态（`--mode`，同一套 workload 打全部形态；**`ublk` = 产品 ublk 基线**，与 OSWorld 同义）：

- `backing-pmem`：daxfs 双 pmem 直映射，免 root——daxfs 本征性能。
- `ublk`：产品 ublk 基线，page-cache 型 ext4——读写大数字含缓存现象，内存代价看 L4 读后增量。
- `pmem-ext4-dax`：ext4 `-o dax` on pmem——**内核 DAX 框架对等基线**；daxfs 缺的同口径对手已就位。

跨架构：性能判定只在 x86_64 KVM 做；aarch64 TCG 全套照跑但只验"不回归、不崩"（tcg 绝对值无意义，相对 A/B 有效）。

### 阶段

- **Phase 0（不改代码，现有工具直接跑）**：`make bench-daxfs` 跑 `backing-pmem` vs `ublk` × `--perf`；再手工挂 ext4 `-o dax` on pmem 对照一轮。产出第一张归因表。已有结论（上文）覆盖了写路径与读故障；exec/mmap 冷启动盲区已由 `exec-cold` 补上（初测 daxfs 与 pmem-ext4-dax 均 ~0.2 ms、~50 min_flt、0 maj_flt，正式结论待纪律重复次数 ×5）。
- **Phase 1（评测固化，代码只动 bench 侧；2026-12-20 完成）**：① `lab/bench.py` 的 `pmem-ext4-dax` 形态；② `daxfs-bench.c` 的 `exec-cold`/`open-tree`；③ `lab bench compare`/`pin`（用法见 daxfs bench 节「baseline 与对拍」）；④ 本节即文档。L2 场景编排（bash/python 冷启动、agent exec 回环）仍待做，但其内核侧归因已由 exec-cold/open-tree 覆盖。
- **Phase 2（优化主战场，每项一个完整 A/B 周期）**，按 2026-12-21 证据与产品场景（agent 沙箱 mmap 占比大）排序：
  1. **读 fault 路径**（第一优先）：mmapread 每页 4K fault 全走 overlay fault 回调，0.43M pages/s 只有 DAX core 的 1/4——(a) **Step A 已完成**：base 页 PFN 缓存层（ctFS 式翻译替代 `overlay_lookup`，共享 epoch 失效；结果见上文，open/mmap 预热未采用，因为不能只把成本挪到计时点之外）；(b) **Step B 已完成**：fault-around 式批量插入（16 页一批、单次 PTE 锁；结果见上文）；(c) **Step C1 已完成**：MAP_PRIVATE 的每 fault 拷贝换成真 page PTE 直插 + 批量插入（结果见上文，mmappriv 1066K→12.4M，与 mmapread 持平）；(d) **Step C2 已完成**：PMD fault + 整窗 sweep + 2 MiB 布局对齐（minflt 打到 PMD 地板，结果与两条 mm 机制探察结论见上文）。
  2. **写路径**：**Step C3 已完成**（`kernel/daxfs/file.c` 批量引擎 + `overlay.c` freelist 批量回收 + flushcache NT copies；根因、设计、A/B 与验证见上文 Step C3 条目）。旧疑点随之关闭：`mutex_lock` 23% 即逐页路径的两对 ovl_lock，miss-probe 哈希探测 22.6%，旧 prealloc 批量路径为死代码。剩余：freelist 批量 pop（一次 CAS 抓 N 节点）、insert 哈希成本。
  3. **2MB extent 对齐 + PMD fault**：**Step C2 已完成**（结果见上文）。engage 条件已查明：mm 的 `.huge_fault` 派发被 `thp_vma_allowable_order` 策略门控（madvise 模式下普通 mmap 不触发，DAX core 因此从未 engage），daxfs 改走 `->fault` 内自装 PMD 的 filemap 式路径绕开该门控；物理前提是 extent/pool 的 2 MiB 对齐（mkdaxfs 0006 + overlay 池批量对齐）。
  4. （可选，弱一致授权下）写路径 SplitFS 式去日志——seqwrite 已比 ext4-dax 快 6.8 倍，此项空间有限，排最后。
  每项流程：改 daxfs → `kernel-ab.sh daxfs:<ref>` 配对 → smoke（只看退出码）→ bench compare → replay/OSWorld 抽查 → 更新上文"最新性能对比"表并回填"已有结论"。基线：`build/bench/baselines/c3-nt-2-backing-pmem.json`（Step C3 内核 + 8×/48× 加长突发，当前参照）；历史基线 `c2-burst8x-*`、`c2-pmd-backing-pmem`、`mflt-*` 保留作追溯，跨内核 A/B 对拍仍用 `lab bench compare c2-burst8x-backing-pmem <新run>` 出门禁。
- **Phase 3（长期运转）**：优化 PR 必附 compare 输出并更新"最新性能对比"表；baseline 随模板重建重钉；轨迹池按季度扩充，防 workload 过拟合。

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

同轨迹在 ublk 基线与 daxfs 各跑一遍逐步对拍（rc/stdout/stderr），输出 `build/replay/runs/<轨迹>-<时间戳>/<mode>/replay-result.json` + `compare.csv`；模板缺失时按 manifest 自动构建（模板自身 build 记录见模板约束，`traces/swe-bench/README.md` 有 55 条轨迹的模板对照表）。

高并发性能测试（吞吐 / ublk vs daxfs / 共享 page cache 超分收益）优先用统一 harness：
`dev/replay-bench.py --dataset swe-bench <SUITE> --stage ab --ab-modes ublk,daxfs`（模板自动建/复用，daxfs 默认 `--backing-pmem` + manifest `overlay_pool`，支持 `--only`/`--limit` 子集与 `--jobs` 并行构建；`--bench-kind developer` 固定测量窗口与 `--bench-kind bench` 整轨迹批次都支持，自动采集 vsock guest `/proc`、QEMU 分 VMA PSS/fincore 并输出 `comparison.json/md/html` 与图表）。完整 runbook 见 [swebench-replay.md](swebench-replay.md) 与统一手册 [replay-bench.md](replay-bench.md)。`dev/swb-templates.py` 与 `dev/swb-image-maps.py` 保留为 Profile 薄壳供手工流程使用；逐步 stdout 对拍正确性验证仍用 `dev/replay.py`。OSWorld 侧的对应入口是 `dev/osworld-smoke.py --stage ab --ab-modes ublk,daxfs` 或 `dev/replay-bench.py --dataset osworld --stage ab --ab-modes ublk,daxfs`（协议见 [osworld-memory-bench.md](osworld-memory-bench.md)）。

## OSWorld 模式对比（ab 阶段）

`dev/osworld-smoke.py --stage ab --ab-modes pmem,daxfs ...`（与统一 harness `dev/replay-bench.py --dataset osworld` 共用代码包 `dev/replaybench/`：common/sampler/agent_sampler/report/stages/smoke + `profiles/{osworld,swebench}.py`，`dev/osworld-smoke.py` 是薄壳入口兼使用手册，ab 子阶段经 `dev/replay-bench.py` 重入；report 半边 ReportMixin 只读产物可独立复用）。

- 支持 `pmem|ublk|daxfs` 中任意 2..3 个模式同参数 A/B（`--ab-modes 基线,实验组[,实验组2]`，默认 `ublk,pmem`；首个模式是基线，节省 = 基线 − 实验组、按实验组分别计算，comparison.json 为 schema 2.0：批次按模式名存绝对值、savings 按实验组嵌套），自动写 `<输出根>/ab-config.json` 供 `--stage report` 离线重算。
- `ab` 默认复用配置匹配且 `snapshot.vmstate` 未旧于 `build/kernel/Image` 与 `build/bin/<guest 架构 QEMU>` 的模板（先单模式 `build`+`replay` 冒烟后可直接跑 `ab` 不再重建），`--force` 只重跑 bench，`--rebuild` 强制重建模板并连带清理旧 bench。单轨迹 runbook 见 [osworld-single-trace.md](osworld-single-trace.md)，多沙箱 bench 协议见 [osworld-memory-bench.md](osworld-memory-bench.md)。x86_64 与 aarch64 宿主都可用（x86_64 guest 只支持 KVM）；轨迹池自带在 `traces/osworld/`（`replays-x86`/`replays-arm` 各 18 条，与 suite 逐字节一致，`--traces-dir` 可覆盖），默认镜像按 guest 架构取 `traces/osworld/manifest.json`，外部 suite 只提供 `agent_replay` runner 代码。
- 采样口径：QEMU `id=pmem` 归入 `pmem_lower`（daxfs 下为 pmem0 region），`id=daxdata` 归入 `pmem_backing`（daxfs pmem1 共享 backing），`qemu_pmem_pss = lower + upper + backing`；daxfs `backing.img` 走 daemon `O_DIRECT`，host 文件 `fincore` 恒近 0，共享驻留看 `pmem_backing` VMA PSS；`region-cow.raw` 为 buffered COW，fincore 反映元数据+overlay+pcache 驻留。CPU 同周期采宿主 `/proc/stat`、全部 QEMU 与 `asdax-ublk-daemon` 的 `/proc/<pid>/stat`，以占整机 CPU 容量百分比（0–100% 同分母）区分 vCPU 与宿主块 I/O 开销。
- guest 采样双通道：envd `GET /metrics`（runner 侧，主通道，含 `mem_used`/`mem_cache` 与 `cpu_used_pct`）+ guest agent vsock 通道（本工具经 `POST /sandboxes/{id}/agent` 并发直读 `/proc/meminfo /proc/vmstat /proc/stat`，写 `agent-guest-metrics.csv`，含 `guest_cpu_*_jiffies` / steal / iowait，`OSWORLD_AGENT_SAMPLE=0` 关闭，失败不阻塞阶段）；summary 把两通道按 `wall_ts` 最近邻对齐作等价性证据（MemTotal 应逐对相等；`mem_used` 差值随采样间隔增长属正常时间漂移，churn 约 100-200 MiB/s 的负载下 gap≈0 的对齐对差值应在个位 MiB）。ab 精简对比报告聚焦 daxfs 相对其它模式的内存节省、执行效率与 CPU 占用，输出 `charts/memory-savings.svg`、`execution-efficiency.svg`、`cpu-usage.svg`；内存与 CPU 采用满并发窗口（`qemu_count == 并发数`）均值，执行效率并列批次均值、中位数的中位数与聚合吞吐（总完成任务/总墙钟），精确口径见 `replay-bench.md`「对比报告口径」。
- 注意全部 18 条 OSWorld 轨迹（x86/ARM 两池同构）都是 `prepare.sh` + `runuser ... python3 pyautogui` GUI 操作。TCG 下 OSWorld GUI 镜像在 daxfs rootfs 上能进 systemd/GNOME，但 `gnome-shell` 冷启动到 `"GNOME Shell started at "` 需 50–80s（pmem 约 13s），会撞 `/opt/osworld/start-desktop.sh` 内写死的 `timeout 40`（exit 124 触发服务反复重启）；单轨迹实测 daxfs guest `mem_cache` 峰值约 90 MiB（pmem 约 1043 MiB、ublk 约 2301 MiB），`mem_used` 峰值约 1215 MiB（pmem 约 1581 MiB）。
- daxfs root 上跑 OSWorld 的 prepare.sh 依赖 unix socket 创建（Xorg bind `/tmp/.X11-unix/X0`）；daxfs 旧内核无 `->mknod`，bind 得 EPERM、Xorg 无 X socket，prepare.sh 在 `test -S /tmp/.X11-unix/X0`（`set -e`）处无声 exit 1（rc=1、stdout/stderr 全空，易误判为环境抖动）。2026-12-21 已修：`daxfs_mknod` 允许 S_IFSOCK/S_IFIFO 惰性标记 inode（无 rdev 字段，块/字符设备仍 EPERM），iget 对二者走 `init_special_inode`；回归锁在 `daxfs-backing-pmem`（`guest/helpers/usock.c`）。修复后 x86/KVM 实测 ublk prepare 中位 5.17 s vs daxfs 5.63 s（轨迹 `0e763496`，×5 轮交替，两模式 stdout 均含 `OSWORLD_TASK_PREPARED`）。
- 另：`mm/memory.c` 的 `vmf_insert_pfn_prot` 有 `BUG_ON((VM_PFNMAP) && vma_is_cow_mapping)`，**不能**给 `MAP_PRIVATE` 文件映射直插 PFN；`cleanup_stale` 会先 `umount` 残留挂载再 `delete_stale_devices`，否则挂载句柄会让 `STOP_DEV` 每次阻塞 15s。
