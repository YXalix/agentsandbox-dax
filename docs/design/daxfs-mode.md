# daxfs 模式（`--mode daxfs`）设计与机制

daxfs split 镜像直接作为 guest 的完整 rootfs（支持 `--rootfs` 本地目录与 `--image` OCI 镜像）。
架构图（每沙箱 COW pmem0 + 共享只读 pmem1）：
[daxfs-backing-pmem-architecture.png](daxfs-backing-pmem-architecture.png)（[SVG](daxfs-backing-pmem-architecture.svg)）。

## 镜像与拓扑

`mkdaxfs -d <rootfs> -D <region> -o <backing>` 产出 region（super+base 元数据+overlay+pcache，省略 `-s` 时按实际布局分配，再按 128 MiB 稀疏对齐记作 `backing_size`）和共享只读的 `backing.img`（文件数据）。

- `--image` 路径直接构建或复用未压缩 EROFS lower（与 `pmem` 共享 `pmem-noinline` 缓存），以只读 loop 挂载后交给 `mkdaxfs`，不再额外解包一份完整 rootfs。
- **默认模式**：每台沙箱创建时拷贝模板 region（写操作各自落在自己的 overlay），backing 由 server 的 ublk 设备池以 direct-I/O 只读 loop 全沙箱共享（guest 经只读 virtio-blk `/dev/vda` 读取，`guest/initramfs/init` 的 `aenv_root=daxfs` 以 `phys=...,size=...,backing=/dev/vda` 挂载）。
- **`--backing-pmem`**：运行期使用两块以 ublk 为后端的 virtio-pmem。
  模板构建时额外传 `-C 16384` 把 pcache 限制为 64 MiB（guest `backing_phys=` 读已绕过 pcache，避免大 rootfs 按 backing_pages 自动分出数 GiB 槽位）。
  - **pmem0（root 槽位：aarch64 `addr=0x2`、x86_64 `0x3`，每沙箱私有 COW ublk over `region.raw`）**：存 superblock、base 元数据、overlay 和**本沙箱私有 pcache**。daemon 以只读打开模板 `region.raw`，所有写操作（overlay 写入与 pcache 填充）按需落入本沙箱稀疏 `region-cow.raw`——既免去整份 region 拷贝，又保证即使 guest root 绕过 daxfs 直接 `dd` 写 `/dev/pmem0`，也只能篡改自己的 COW 副本，无法投毒其他沙箱或模板。共享物理页对 guest 可写与跨沙箱可信不可兼得，可写区绝不跨沙箱共享。
  - **pmem1（backing 槽位：aarch64 `addr=0x4`、x86_64 `0x5`，池化共享只读 direct-I/O ublk loop over `backing.img`）**：存 base 文件原始数据，guest 通过 `backing_phys=` 挂载（`aenv_daxfs_backing=pmem`）。guest 内核侧（`kernel/daxfs/`）让 base 文件读跳过 pcache 槽位、直接从共享 `backing_mem` 拷到用户态（base 数据不可变，无需槽位固定），`MAP_SHARED` 读缺页对页对齐数据直接插入 pmem1 的 PFN（同时把 `daxfs_file_mmap` 的判断从 `VM_SHARED` 修正为 `VM_MAYSHARE`：只读 `O_RDONLY + PROT_READ` 的 `MAP_SHARED` 会被内核清除 `VM_SHARED` 只留 `VM_MAYSHARE`，上游判断导致只读共享映射一直走私有拷贝）——既省掉一次 4 KiB 拷贝，又让纯读操作完全不写 `region-cow.raw`（零 COW 写放大），guest 内 `Cached`/`Buffers` 零增长、16 MiB `MAP_SHARED` 读缺页 `MemFree` 仅降约 0.3 MiB（修复前约 16 MiB）。若只把 `backing=` 指到 `/dev/pmemN` 走 buffered 块读（`kernel_read()`），仍会产生 guest 块设备缓存，计入 `/proc/meminfo` 的 `Buffers`。

**为什么 pcache 不做跨沙箱共享**：在 `--backing-pmem` 下，base 文件数据本身已经在全沙箱共享只读的 `backing.img` 里，daxfs pcache 只是它的二级副本——共享 pcache 只能省下「每沙箱一次 4 KiB 内存拷贝 + 本地缓存命中」，并不能减少底层数据副本（`backing.img` 本来就只有一份），却要引入「guest 可写共享元数据」的投毒面。只有 backing 是慢速块设备或远端懒加载存储时，pcache 才有明显的去重收益。

daxfs 是**纯 guest 单写者**模型：每个沙箱持有自己的 region（COW 私有），base 数据只读共享，宿主机不再挂载 daxfs（out-of-tree host 模块与配套的跨侧 `d_revalidate`/mutation-epoch 机制已整体移除，对应旧 kernel 补丁 0007/0010 一并删除——该机制原为 host↔guest open-to-open 一致性设计，单写者模型下 VFS 自身的 dcache 维护足够，且 epoch 误失效曾是 base 目录上挂载点被盖住的根因）。

guest 引导与快照流程与其他模式一致（gate 在挂载 rootfs 前停下快照，恢复后照常启动 envd）。

## 大镜像扩展性（OSWorld：约 36 万 inode、18 GiB 数据）

guest 内核侧 `kernel/daxfs/`（`pcache.c`）与 `patches/mkdaxfs/0002` 解除了 split 模式的 4 GiB 上限并优化了构建扩展性：pcache tag 从 `(ino << 20) | pgoff20` 扩为 `(ino << 32) | pgoff32`（backing 上限 4 GiB → 16 TiB，ino 支持 64M-1，槽位磁盘布局不变；overlay 单文件 DATA key 仍用 per-file pgoff）；`mkdaxfs` 修复 `ALIGN` 32 位掩码截断 ≥4 GiB 文件的问题，用路径/硬链接哈希索引和按 inode 子项链表替换 O(N²) 链表扫描，backing 写出改为 `ftruncate` + 1 MiB 分块 `pread/pwrite`（不再对 18 GiB `MAP_SHARED` 做 `memset` 制造双倍脏页写回）。

`mkdaxfs` 由 `make daxfs`（`scripts/build-mkdaxfs.sh`）构建：`build/dl/daxfs` 缺失时自动从 GitHub 浅拉取固定 commit `4831cfde`（`DAXFS_REPO=<镜像地址>` 可覆盖，走标准 `https_proxy`/git 代理）并打 `pristine` tag，`build/daxfs-tools` 是它的 git worktree，经 `scripts/apply-patches.sh` 叠加 `patches/mkdaxfs/0001..0005`，与内核/QEMU 共用同一套 stamp 校验与 reset+重放机制，`cmp -s` 幂等安装为 `build/bin/mkdaxfs`（无需宿主内核头文件）。mkdaxfs 的 `include/daxfs_format.h` 与 guest 内置 `fs/daxfs` 的 `daxfs_format.h`（源码在 `kernel/daxfs/`）是同一盘上布局的两份拷贝，格式字段需保持一致。

## guest 内核侧机制（`kernel/daxfs/`）

- **并发安全 `ovl_lock`**：给 overlay 的非事务多字序列（pool freelist pop/push、hash insert、alloc→publish 链、目录删除链）加每-superblock 互斥锁，按路径分锁粒度：目录 op（create/mkdir/unlink/rmdir/rename/symlink/link）与 `->setattr` 整段持锁，`write()` 用 `inode_lock`(i_rwsem) 串行化同文件写、只在 pool alloc 与 publish 两窄段持 `ovl_lock`（memcpy/COW 在锁外，跨文件写并行），页故障 copy-up（`daxfs_dax_fault` 写故障与 `->pfn_mkwrite`，原先完全无锁）同样持窄段；rmdir/rename 经 `__daxfs_unlink` 复用不重入（曾因加锁 wrapper 套 wrapper 自死锁）。单内核并发 copy-up 下无锁 freelist 曾被文件内容污染（pop 把数据当偏移解引用 → oops/挂死，呈间歇性）。
- **哈希桶混布（`overlay.c` + `patches/mkdaxfs/0004`，overlay 版本 2→3，旧镜像挂载显式拒绝）**：桶下标从 key 恒等映射改为 `hash_64` 混布——`DAXFS_OVL_KEY_DATA` 把 per-file pgoff 放低位，恒等映射使每个文件的 page0 都撞 bucket 0、顺序页挤满同一条簇，而 unlink 只 tombstone 不回收 hash 条目/pool 页，后续文件每次插入都线性扫过前序文件的簇（二次方退化：seqwrite 迭代 995→295→172 MiB/s、statwalk 9.4K ops/s）；修复后 seqwrite 持平 ~493 MiB/s、statwalk ~1.2M ops/s。
- **回收（`kernel/daxfs/` + `patches/mkdaxfs/0005`，overlay 版本 4）**：桶状态扩 2 bit 加 `DELETED` tombstone（开放寻址不能直接置 FREE——lookup 在 FREE 终止，会把探测链穿过的存活条目判死并静默回落 base 旧数据；tombstone 保持链可走、lookup 跳过、insert 可复用），键缩到 62 bit；回收挂在 `->destroy_inode`（VFS 对 nlink==0 的 inode 最后一个引用 drop 即 evict，POSIX open-fd 语义保住）+ `->setattr` 收缩释放高位页，tombstone DATA/INODE 条目并把 pool 页推回 freelist。mkdaxfs 0005 还修了 mkfs 时 root INODE 条目仍按恒等下标放置、与 guest 侧哈希放置不匹配导致挂载后找不到的问题（放置必须复刻 kernel `hash_64` 黄金比例乘法）。回收使 concwrite 降 ~40%（purge 串行扫页进了 unlink 路径，可接受）。
- **readdir 遮蔽**：guest 侧 `kernel/daxfs/dir.c` 的 readdir 对 copy-up 的 base 条目做遮蔽（否则同名吐两次，go build 报 "case-insensitive file name collision"）。

## 验证

- `python3 -m lab test daxfs-backing-pmem`：单 guest 双 pmem 直读（读 80 MiB 后 `Cached`/`Buffers`/`nr_file_pages` 增量均为 0，base 文件烤前 md5 与 guest 读回 md5 对拍一致），并回归 base 目录叠挂 tmpfs 存活与 base 文件 `MAP_PRIVATE` 可写映射的写时复制隔离。
- `python3 -m lab test daxfs-split-rootfs`（root）：split 镜像直接作 guest rootfs（ublk loop → 只读 virtio-blk `backing=/dev/vda`），`switch_root` 后 base 读（marker/seed/busybox exec）正确，guest 内 write/mmap 写、删除、嵌套目录一致，并回归 daxfs base 目录上叠挂 tmpfs。
- `python3 -m lab test product-cow-isolation`（root，Rust 自测试）：双沙箱安全回归——沙箱 A 直接 `pwrite` 篡改 `/dev/pmem0`（超级块+base inode+4 MiB pcache/overlay）后，沙箱 B 与新建沙箱 C 读取完全正常、模板 `region.raw` sha256 不变；overlay 写隔离（B 的 COW region 块数不受 A 影响）；销毁零 ublk 超时。
- `python3 -m lab test daxfs-share`：两 guest 共享同一 daxfs virtio-pmem 镜像的页共享证明（与 `erofs-daxfs-share` 同模块两种 FS）。
- 端到端性能与内存对比：`python3 -m tracebench`（`make trace-bench`）SWE-bench 并发轨迹回放基准，见 [../trace-bench.md](../trace-bench.md)。

已知限制：daxfs overlay 对「baked 符号链接被替换」会丢条目（模板布局用真目录规避）。

## DAXFS 对照组（erofs vs daxfs 同通道）

guest 内置的 `fs/daxfs` 把上游 [DAXFS](https://github.com/multikernel/daxfs)（commit 4831cfde，GPL-2.0）vendor 成内置文件系统（`CONFIG_DAXFS_FS`）——源码是仓库内的 `kernel/daxfs/`，`patches/kernel/0006` 只负责在 `fs/Kconfig`/`fs/Makefile` 挂接。它不经过 DAX 框架，直接 `memremap` 物理地址、地址写死在 on-media inode。

`python3 -m lab test erofs-daxfs-share` / `daxfs-share` 用与 `pmem` 模式相同的共享 virtio-pmem 通道做两 guest A/B：两台 guest 分别以 `erofs ro,dax=always` 和 `mount -t daxfs -o phys=...,size=...`（物理地址取自 `/sys/bus/nd/devices/namespace0.0/{resource,size}`）挂载同一份镜像，验证读正确性、host 单份驻留和跨 guest 页共享（pagemap 被内核清零时退回 smaps 驻留 + MAP_SHARED 语义）。结论速览：read() 路径两者都不占 per-guest page cache；DAXFS static 模式的 base 页 mmap fault 走 per-guest page cache（其合作式共享 pcache 需要 split 模式镜像），EROFS FS-DAX 则连 mmap fault 都直接落 pmem 页、guest RAM 只付少量 vmemmap 元数据。
