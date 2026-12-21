# PMEM 文件系统全景与论文索引

面向本仓库性能优化的参考文档：领域里有什么、各自解决了什么机制问题、
哪些机制能映射到 `kernel/daxfs/` 的优化方向。venue 均以 USENIX/ACM 官方页
面核实过（2026-12）。评测方法与阶段计划在
[verification-playbook.md](verification-playbook.md) 的「性能基线与优化方案」一节，
两份文档互相引用、不重复内容。

**本仓库的关键事实**：`kernel/daxfs/` 不走内核 DAX 框架——无 iomap/
`dax_direct_access`，`memremap` 共享内存 + 自实现 fault（`vmf_insert_pfn_prot`），
4K-only、无 readahead、无 fault-around、无 PMD 大页。领域文献的价值在于：
DAX 框架与 NVMM 文件系统十年打磨出来的机制，逐项回答了 daxfs 现在慢在哪。

## 一、经典必读（按对本仓库的用处排序）

| 论文 | 会议 | 核心机制 | 对 daxfs 的落点 |
|---|---|---|---|
| [NOVA](https://www.usenix.org/conference/fast16/technical-sessions/presentation/xu) | FAST'16 | per-inode 日志 + **索引放 DRAM**，pmem 只存数据/日志 | 弱一致授权下日志可裁剪；热路径查找放 DRAM 的组织方式 |
| [PMFS](https://courses.grainger.illinois.edu/ece598ms/fa2019/papers/paper45.pdf)（Dulloor et al., "System Software for Persistent Memory"） | EuroSys'14 | 绕开块层直达 pmem，mmap 优先 | daxfs 类设计的祖先；`read_iter` 直 memcpy 的先例 |
| [SplitFS](https://github.com/utsaslab/splitfs) | SOSP'19 | 数据操作用户态直写（fsync 级一致），元数据留 ext4-DAX | **"一致性要求不高 + 要效率"的标准答案**；写路径用户态化的选项 |
| [WineFS](https://www.cs.utexas.edu/~vijay/papers/winefs-sosp21.pdf) | SOSP'21 | **hugepage-aware**：4K 设计跑久了带宽掉一半 | daxfs 缺 PMD fault 的直接论据；2MB extent 对齐 + PMD fault |
| [ctFS](https://www.eecg.toronto.edu/~stumm/Papers/Li-FAST-21.pdf) | FAST'21 | **地址翻译替代索引查找**（fault 路径零查找） | base 页 PFN 缓存层（读故障 41.7% 在 `overlay_lookup` 的解法） |
| [Rethinking File Mapping for Persistent Memory](https://www.usenix.org/conference/fast21/technical-sessions) | FAST'21 | exec/mmap-heavy 场景的文件映射重设计 | `exec-cold` workload 补数据后评估映射结构 |
| [xJournal](https://www.usenix.org/conference/osdi21/presentation/chen-youmin) | OSDI'21 | 日志散进空闲区，无固定 journal 区 | 若保留崩溃一致，这是低开销日志形态 |
| NOVA-Fortis | SOSP'17 ([ACM](https://dl.acm.org/doi/10.1145/3132747.3132761)) | NOVA + 容错（校验/奇偶/快照回滚） | 沙箱场景可忽略，经典补全 |
| [Strata](https://github.com/ut-osa)（注意：**SOSP'17** 非 ASPLOS） | SOSP'17 | 跨介质（DRAM/PM/SSD）统一私有日志 | 分层视角；`ublk` 产品基线即"落盘层"对照 |
| Timeline | OSDI'18 | 强化学习自监督分层 | 只读参考 |
| [HiNFS](https://storage.cs.tsinghua.edu.cn/papers/eurosys16-hinfs.pdf) | EuroSys'16 | 区分阻塞/非阻塞访问路径 | 热路径/慢路径分离的早期形态 |
| [Vinter](https://www.usenix.org/conference/atc22/presentation/werling) | ATC'22 | 全系统崩溃一致性自动化测试 | 若弱一致路径改动需要语义回归 |

## 二、用户态路线（长周期选项）

| 论文 | 会议 | 核心机制 |
|---|---|---|
| [ZoFS](https://github.com/ut-osa)（U-Mich） | SOSP'19 | capability 隔离的多租户用户态 NVMM FS |
| [MadFS](https://research.cs.wisc.edu/wind/Publications)（UW-Madison） | FAST'23 | 每文件虚拟化，自适应 mmap vs syscall |
| [Trio](https://dl.acm.org/doi/10.1145/3600006.3613171) | SOSP'23 | 高性能且安全的用户态 NVM FS 架构 |
| Scalable PM FS with kernel-userspace collaboration（清华） | FAST'21 | 内核/用户态协作的可扩展 PM FS |
| HTMFS（清华） | EuroSys'21 | 硬件事务换强一致性 |

## 三、Linux 下的 DAX 内存文件系统全景

**内核态**

| FS | 状态 | DAX 用法 | 备注 |
|---|---|---|---|
| ext4-DAX | 主线（4.0+） | fsdax，`-o dax`，**支持 PMD 2MB fault** | 本栈的 `-t ext2 -o dax` 即它（EXT4_USE_FOR_EXT2） |
| XFS-DAX | 主线（~4.5+） | fsdax，PMD 支持最成熟 | `pmem-ext4-dax` 基线形态的对标 |
| ext2-DAX | 已移除 | 历史 | 被 ext4 驱动接管 |
| NOVA / NOVA-Fortis | out-of-tree（RFC 未进主线） | 自管 pmem | Utah NVSL，研究代码公共参考 |
| PMFS | out-of-tree（Intel 2014） | 自管 | 已停维护 |
| ctFS | 论文原型 | 自管 | 翻译式索引 |
| EROFS | 主线（4.19+） | fsdax 挂载 + **page cache share** | 本栈 lower 层，[ATC'22](https://erofs.docs.kernel.org)（压缩版 ATC'19） |
| daxfs（本仓库） | 私有栈 | **不走 DAX 框架**（见开头事实） | multikernel/daxfs 系 |
| tmpfs/ramfs/zram | 主线 | 非 DAX（DRAM page cache） | 内存占用对照组 |

**虚拟化 / 用户态（沙箱相关）**

| 方案 | 说明 |
|---|---|
| virtiofs DAX window | guest 不复制 host 页、经 DAX window 直映——低内存沙箱的现成替代路线 |
| SplitFS | 用户态库 + ext4-DAX 元数据 |
| ZoFS / MadFS / Trio | 纯用户态（devdax） |

**生产落地**

- [PolarFS](https://www.usenix.org/conference/fast18)（FAST'18，Alibaba）：pmem 做 WAL 的分布式 FS，云数据库落地代表作。
- [Reducing DRAM Footprint with NVM in Facebook](https://www.asafcidon.com)（EuroSys'18）："用 NVM 省内存"思想源头之一（文内 ECS = Elastic Cache，非阿里云 ECS）。

## 四、机制 → daxfs 优化映射（指导 Phase 2）

已有测量结论（详见 playbook「性能基线与优化方案」）：写路径 ~83% 在
overlay 结构操作（unlink 回收 43%、publish 17%、lookup 10%、alloc 10%），
读故障 41.7% 在 `overlay_lookup`，`write_prealloc` >256 页退化逐页。

| 症状 → 归因 | 对应机制（出处） | 落点 |
|---|---|---|
| 冷启动/exec 慢、min_flt 量级大 | PMD 大页 fault（fsdax/WineFS） | 数据 extent 2MB 对齐 + PMD fault |
| 冷路径每 4K 一次完整 fault | fault-around 批量预插（DAX core `dax_insert_entries` 思路） | open/mmap 时批量预热 PTE |
| base-PFN 热命中仍先付 overlay hash | 翻译替代查找（ctFS） | `base_pfns` xarray + 共享 `data_epoch` 失效（Step A 已落地） |
| 写路径 83% overlay 结构操作 | 批量化 + 热路径 DRAM 化（NOVA 索引思路） | publish/unlink-recycle/alloc 批处理 |
| `write_prealloc` 退化逐页 | （工程问题，无对应论文） | 恢复 >256 页批量化 |
| 写路径若要更省 | 用户态直写、fsync 级一致（SplitFS） | 可选，弱一致授权下 |

## 五、Optane 之后（2022 停产 → 研究重心迁移）

- **CXL**：[Ethane](https://github.com/dmemsys/awesome-disaggregated-memory)（ATC'24，非对称 disaggregated PM FS）、
  [FineMem](https://www.usenix.org/system/files/osdi25-wang-xiaoyang.pdf)（OSDI'25，CXL DSM）；
  论文清单入口 [awesome-disaggregated-memory](https://github.com/dmemsys/awesome-disaggregated-memory)。
- **ZNS 闪存**（pmem 的接班介质）：[ZNS](https://www.usenix.org/conference/fast21/presentation/bjorling)（FAST'21）、
  ZNS+（SOSP'21）、[ElasticLF](https://www.usenix.org/system/files/osdi23-min.pdf)（OSDI'23）、
  [Z-LFS](https://www.usenix.org/system/files/atc25-hwang.pdf)（ATC'25）。
- **闪存经典**：F2FS（FAST'15，Samsung）。
- **综述**（收录上面几乎全部系统，当索引用）：
  [Persistent Memory File Systems: A Survey](https://arxiv.org/html/2310.02880v1)（arXiv 2023）。

## 六、检索入口

- USENIX FAST/OSDI/ATC 官网（venue 与 PDF 的第一来源）；UCSD [NVSL](https://www.nvsl.io)、
  UW-Madison [ADSL](https://research.cs.wisc.edu/wind/Publications)、清华存储组（HiNFS/xJournal/HTMFS）。
- EROFS/page-cache-share 进行时：[LWN 2026-01](https://lwn.net/Articles/1054704)（v15 补丁 + 内存削减数据）、
  [LKML](https://lore.kernel.org)、LPC 2025/2026（DAXFS prototype 讨论）。

## 检索勘误记录（防再踩）

- Strata 是 **SOSP'17**；同名 NSDI'14 是另一篇（PCIe flash 存储系统）。
- "Reducing DRAM Footprint" 是 **Facebook/EuroSys'18**，不存在 ATC'18 阿里版；
  其 ECS = Elastic Cache。
- "NovaForte"（FAST'21）经 FAST'21 官方目录核对**不存在**，容错 NOVA 是
  NOVA-Fortis（SOSP'17）。
