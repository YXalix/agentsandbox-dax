# 内核与 QEMU 补丁说明

`patches/kernel/`（上游系列 0001–0005 + daxfs 挂接 0006 + vmemmap 物化计数 0007 + arm64 只读 FS-DAX `PG_dcache_clean` 0008）与 `patches/qemu/` 的内容、适配点与验证方法。补丁机制本身（stamp、reset+重放、格式要求）见 AGENTS.md「构建与补丁机制」。

## FS-DAX pmem 共享 vmemmap（上游系列 1157080）

`patches/kernel/0002` 到 `0005` 是上游系列 “mm: Reduce struct page overhead for FS-DAX pmem”（Muchun Song, [patchwork 1157080](https://patchwork.kernel.org/series/1157080/)），面向 `VIRTIO_PMEM + FS_DAX` 的 pmem 设备：注册时把整段 vmemmap 映到一页共享只读元数据（`0004`，含把 `ARCH_WANT_OPTIMIZE_HUGETLB_VMEMMAP` 改名为 `ARCH_SUPPORTS_VMEMMAP_REMAP` 的 `0002`），DAX 缺页时再把命中的元数据页物化成私有可写副本（`0005`），`0003` 则避免干净页上无意义的 PG_hwpoison 原子清位。struct page 开销因此从“整个 pmem 设备”变为“实际缺页的工作集”。

对 7.3.8 的适配点：arm64 原本没有 vmemmap 运行时 remap 的 opt-in，`0002` 额外让 arm64 select `ARCH_SUPPORTS_VMEMMAP_REMAP`（否则共享模式在 guest 上静默不生效）；`pmem_attach_disk()` 的 nd_pfn 命名空间分支也打开 `PGMAP_VMEMMAP_OPTIMIZATION`（virtio-pmem 走的就是这条路径）。副作用是 arm64 的 HugeTLB vmemmap 优化随同一依赖变为可用——沙箱 guest 不使用 hugetlbfs，仅编译可见。范围未按 memory block 对齐时自动回退到经典模式。

x86_64 侧：`0002` 内置 `select ARCH_SUPPORTS_VMEMMAP_REMAP if X86_64`，`0004`/`0005` 共享 vmemmap 在 x86 全通用（x86 与 arm64 的 `SECTION_SIZE_BITS` 都是 27，128 MiB memory block 对齐满足）。

`0004` 本地修复（并发私有 fault 偶发 Oops）：`__vmemmap_materialize_page()` 原先在加锁前检查 `pte_page != template` 就直接返回，此时另一 CPU 可能已写好可写 PTE 但仍在 `flush_tlb_kernel_range()` 中，返回方 CPU 的 TLB 还残留旧的只读模板映射，紧接着 daxfs 私有路径 `folio_get()` 原子加引用计数即触发写权限 fault（PTE 内存里却已是 `PAGE_KERNEL`）。现在该提前返回路径先对 `init_mm.page_table_lock` 做一次 lock/unlock 同步，确保替换方的 TLBI+DSB 已完成；稳态已物化页不额外触发 TLB shootdown。

### 验证

需要 QEMU 侧有 virtio-pmem 设备：`patches/qemu/0001-arm-virt-select-virtio-pmem-supported.patch` 给 `virt` 机器补上 `VIRTIO_PMEM_SUPPORTED`（上游只有 i386/pc 选了它），否则 aarch64-softmmu 编不出 `virtio-pmem-pci`。改完跑 `make qemu` 重建。

用 `make pmem-smoke`（= `python3 -m lab test pmem-vmemmap`）对比：guest 挂 2 GiB virtio-pmem，mkfs 后 `-o dax` 挂载 ext2（busybox 无 ext4 mkfs；内核 `EXT4_USE_FOR_EXT2` 让 ext4 驱动接管），先量注册后的 `MemFree`，再用 mmap 触发 256 MiB 的 DAX 缺页（块 IO 不走 fault 路径，不物化 vmemmap）。TCG 实测：共享内核注册后比经典内核多出约 32 MiB 空闲内存（等于 2 GiB pmem 的 struct page 全量 vmemmap），256 MiB 缺页时共享内核额外付出约 4 MiB 元数据物化加页表，基线为 0；两个内核的 256 MiB 读写 md5 一致，无内核告警。`MemFree` 净值会被并发回写/回收噪声抵消，做定量时用 0007 加的 `/proc/vmstat` 计数器 `vmemmap_materialized`（每次真实物化 +1，无采样抖动）。基线内核用 `scripts/kernel-ab.sh 0005` 一键生成（存于 `build/ab/0005-*/Image`，随后自动还原规范内核）。收益取决于工作集稀疏程度：不缺页的部分不付 struct page 成本，每 guest 最多省 16 KiB/MiB × pmem 大小。

## vmemmap 物化计数（0007）

`patches/kernel/0007` 给补丁 0004 的 `__vmemmap_materialize_page()` 挂了一个 vm_event 计数器（`/proc/vmstat` 的 `vmemmap_materialized`）：只有真正替换共享只读 vmemmap PTE（分配私有页 + set_pte）才计数，CAS 竞争失败/已物化早退不计。为什么值得一个补丁：物化页永不释放，但此前唯一可观测效果是全局 MemFree 几 MiB 的抖动——与 KASLR/slab 噪声不可区分，pmem-vmemmap 套件只能靠带阈值的 MemFree 采样凑合（出现过同二进制 FAIL↔PASS 翻转）。有了精确计数后断言直接落在机制上：写路径 0 物化（数据直拷进 pmem；只有 ext2 元数据块走块设备 page cache 被弄脏时才物化其 struct page，同步后单文件 ≤ 8 页）、整文件首遍 mmap 恰为 文件大小/256 KiB（+ ≤8 页元数据，首文件 +1）、二遍 +0、原地覆盖 +0。TCG/x86 均可用。

## openEuler 6.6 实验开关移植（`patches/oe-6.6-vmemmap/`）

openEuler 6.6 移植单独维护在本仓库 `patches/oe-6.6-vmemmap/` 的 5 个 format-patch 文件中（不在 `patches/kernel/` 中维护，避免污染本仓库 7.3.8 的补丁重放；同一组改动也镜像在 `/home/nashzhou/code/kernel` 分支 `fsdax-shared-vmemmap` 上）。基于 OLK-6.6（验证基线 `4c8e03836216ddfa8704b56317238f201cf02e8f`），5 个补丁依次是：`ARCH_SUPPORTS_VMEMMAP_REMAP` 能力位（不动 HVO 旧符号）、`pmem` HWPoison 判断、共享只读 vmemmap 核心 + `CONFIG_FS_DAX_SHARED_VMEMMAP` Kconfig 开关、DAX fault 物化、vmstat 计数器。提交说明按 OLK-6.6 惯例写：上游衍生补丁用 `maillist inclusion`（`category: feature`、`Reference:` 指向上游封面 msgid / patchwork series / LWN、分隔线、上游原文正文、上游 `Signed-off-by`、`[OLK-6.6 adaptation]` 与详细实测数据块、移植者 `Signed-off-by`），本地计数器补丁用 `openEuler inclusion`；5 封 `format-patch` 全部通过 `checkpatch.pl` 0 errors / 0 warnings。开关为 `CONFIG_FS_DAX_SHARED_VMEMMAP`（bool，`default n`，`depends on FS_DAX && ZONE_DEVICE && SPARSEMEM_VMEMMAP && ARCH_SUPPORTS_VMEMMAP_REMAP`）：

- 与仓库 7.3.8 系列不同，6.6 分支中**共享机制实现与 `0007` 的 `vmemmap_materialized` 计数器全部随该开关条件编译**：config=n 时 `vmemmap_materialize_page` 只是 `memremap.h` 里的 `static inline` 返回 0 空桩，enum 项、`vmstat_text[]` 字符串、`count_vm_event` 与物化函数体都不编进内核，`/proc/vmstat` 没有该键。`pgmap_vmemmap_optimizable()` 和 `pmem.c` 的 flag 赋值用 `IS_ENABLED` 编译期折叠。`dev_pagemap.vmemmap_shared_page` 用 `KABI_USE(1, ...)` 替换第一个 `KABI_RESERVE(1)` 保持 KABI 布局。
- 6.6 适配点：保留 `ARCH_WANT_OPTIMIZE_HUGETLB_VMEMMAP` 原名，仅新增 `ARCH_SUPPORTS_VMEMMAP_REMAP`（x86_64 全选、arm64 `!PREEMPT_RT`）；`KABI_USE` 字段；`vmemmap_pte_populate` 公开签名不变，内部加 `pgprot` 传递 `PAGE_KERNEL_RO` 并走 base-PTE `vmemmap_populate_range_prot`；`page_init_poison` 在 `mm/sparse.c` 跳过；`memmap_init_zone_device` 用 3 参数 `pageblock_migratetype_init_range`；`fs/dax.c` 的 `pfn` 是 `pfn_t` 需 `pfn_t_to_pfn`；`move_pfn_range_to_zone` 和 `arch_remove_memory` 在共享模式下传 `NULL` altmap（避免 `memmap_init_range` 写 altmap 区只读页，以及 arm64 `free_hotplug_page_range` 只 `vmem_altmap_free` 不 `free_pages`）；物化加解锁用 `spin_lock_irqsave` 兼容 arm64 irqsave 持锁路径。不移植 7.x 的 `0001`/`0008` 与 `0006`（daxfs）。
- **6.x 启动 pivot 兼容**：6.6 的 `init_mount_tree` 直接以 `rootfs` 为命名空间根挂载（`mnt_parent` 指向自己，mountinfo `1 1`），而上游 `pivot_root(2)` 自 2011 年起要求当前根挂载 `mnt_has_parent(root_mnt)`，因此在 6.6 initramfs 里直接 `pivot_root . .pivot_old` 必返 `EINVAL`（7.3 有 `nullfs` 垫底挂载 `rootfs` 所以能过）。`guest/initramfs/init` 的切根段已改为先 `chroot` 到 `/mnt/user`（使当前根成为已挂载子挂载），在新根内自 bind 到 `/newroot` 并在 `/newroot/...` 上预挂 `/agentenv`、`proc`、`sys`、`devtmpfs`（挂载父挂载为自 bind 挂载），再执行 `pivot_root /newroot /newroot/pivot_old`、卸载 `/pivot_old` 并 `exec /agentenv/pivot-init`。同一套逻辑在 7.3 与 6.6 的 `ublk`/`pmem` 下都验证通过。
- 构建验证内核：`bash scripts/build-oe-vmemmap-kernels.sh`（可用 `OE_KERNEL_SRC`、`OE_KERNEL_REF`、`OE_VMEMAP_PATCHES_DIR` 覆盖，默认源 `OE_KERNEL_SRC=/home/nashzhou/code/kernel` 的基线 ref `OE_KERNEL_REF=OLK-6.6`，补丁目录默认 `patches/oe-6.6-vmemmap`）。脚本在 `build/oe-kernel-src` 建 `git clone --shared` 干净副本（原树常有树内 `.config`/`include/generated` 导致 `make O=` 拒绝构建，克隆副本不影响原树），把 `pristine` tag 指到基线 commit 后经 `scripts/apply-patches.sh` 重放这 5 个补丁（stamp `build/.oe-6.6-vmemmap-patch-stamp`），以本仓库 `kernel/x86_64-dax.config` 为底用 `merge_config.sh` 合入 `VIRTIO_PMEM=y` 等必需内置符号，分别在 `build/oe-6.6-vmemmap-{off,on}-build` 编译并输出 `build/ab/oe-vmemmap-{off,on}-x86_64/{Image,config}`，同时用 `System.map` 和 `strings vmlinux` 断言 `off` 内核里没有 `vmemmap_materialize_page` 符号与 `vmemmap_materialized` 字符串、`on` 内核两者都有。

## arm64 只读 FS-DAX 的 `DC CVAU` NISV（0008）

`patches/kernel/0008` 在 `mm/memory.c` 的 `insert_page_into_pte_locked`（`set_pte_at` 前一行）和 `mm/huge_memory.c` 的 `insert_pmd`（`set_pmd_at` 前一行）对 `!mkwrite`/`!write && folio_is_fsdax(folio) && sb_rdonly(file_inode(vma->vm_file)->i_sb)` 的 folio 置 `PG_dcache_clean`（仅 `#ifdef CONFIG_ARM64`）。注意不能只在 `fs/dax.c` 的 `dax_fault_iter` 里、`vmf_insert_page_mkwrite` 之前置位：`insert_page` 内部的 `validate_page_before_insert` 会调 `flush_dcache_folio` 把该位清掉（arm64 的 `flush_dcache_folio` 只清标志不刷缓存），随后 `__sync_icache_dcache` 仍发 `dc cvau`；放在 `set_pte_at`/`set_pmd_at` 紧前面则之后无任何代码清它。背景：`pmem` 模式的 lower 是 QEMU `readonly=on` virtio-pmem 上的 `erofs -o ro,dax=always`，上游 FS-DAX 用 `insert_page` 建非 special PTE（PMD 同理），exec 映射在 `set_pte_at` → `__sync_icache_dcache` 里因 `PG_dcache_clean=0` 对线性映射地址发 `dc cvau`，触发 ARM64 KVM 只读 memslot NISV → QEMU 注入 external abort（ESR `0x96000010`）panic。只读 superblock 的页不会被内核经线性映射写脏，标 clean 语义成立；只写 `struct page` 标志位（已物化的 vmemmap 元数据，非 pmem 数据），对 QEMU 和 Firecracker 都生效，不依赖用户态 NISV 处理。根因细节见 `docs/troubleshooting.md`。

## DAX invalidate refcount 告警

如果 guest 在执行 DAX 映射的文件时打印 `WARNING: fs/dax.c:452 at dax_disassociate_entry`，这是 DAX 页引用计数改造（`fs/dax: properly refcount fs dax pages`）的已知排序问题：`invalidate_inode_pages2_range()` 先失效 DAX entry、之后才 unmap PTE，而失效最后一个关联会拆分/释放 folio。`invalidate_inode_pages2()` 在截断/失效路径上被调用时，可能在文件仍被执行映射时触发它。PTE 场景只是误报，PMD DAX folio 场景还可能破坏原 tail page 元数据。

`patches/kernel/0001-mm-truncate-unmap-dax-entries-before-invalidating.patch` 是上游修复（Zi Yan, `mm/truncate: unmap DAX entries before invalidating them`）：先 unmap DAX 范围，再失效 entry；若仍有并发引用则跳过并返回 `-EBUSY`，交由调用方重试。

## QEMU 补丁

- `patches/qemu/0001`：aarch64 `virt` 机型 select `VIRTIO_PMEM_SUPPORTED`（见上）。
- `patches/qemu/0002`：上游 virtio-pmem 没有注册 vmstate，补上——快照恢复后第一次 DAX flush 否则会因 vring 序号失配报 `virtio pmem device needs a reset` + 写 EIO。只读 erofs 挂载永不 flush，所以旧模板（`pmem` 只读 lower）发现不了这个问题；`--upper-pmem` 与 daxfs COW region 这类可写 pmem 必须依赖它。改完 QEMU 后所有模板必须 `--force` 重建。
- `patches/qemu/0003`：沙箱 RAM 后端是 `memory-backend-file,share=off,readonly=on`（MAP_PRIVATE 映射在只读 ublk/loop 块设备上），上游 `ram_block_discard_shared_range()` 只要 `rb->fd != -1` 就优先 `fallocate(FALLOC_FL_PUNCH_HOLE)`，遇到 `RAM_READONLY_FD` 或块设备直接报错跳到 `err`，永远走不到 `madvise`——导致 virtio-balloon / free-page-reporting 完全释放不了页。0003 对私有只读 fd 映射关闭 `need_fallocate`、落到原有 `MADV_DONTNEED` 分支：COW 匿名页直接还给宿主、干净文件页只解本地 PTE，绝不写穿共享模板文件。QEMU 下 `asdax template build --balloon`（挂 `virtio-balloon-pci,free-page-reporting=on` 并在 cmdline 传 `page_reporting.page_reporting_order`）依赖此补丁；Firecracker 沙箱 RAM 为 `MAP_PRIVATE` 文件映射，上游 `discard_range` 已用匿名映射重映射回收，不依赖此补丁。改完 QEMU 后旧模板快照若因 `snapshot.vmstate` 早于 QEMU mtime 被 `template_status` 判过期会自动重建。
- 诊断时手动复现 restore 要三件事齐备：`migrate-set-capabilities x-ignore-shared` → `migrate-incoming` → RAM backend 文件必须预填模板 `memory.raw` 内容（x-ignore-shared 会跳过迁移流里的共享页，空文件直接 FPAC Oops）。

## Firecracker 补丁

Firecracker 与 QEMU 共用同一套源码+补丁机制：`make firecracker`（`scripts/build-firecracker.sh`）浅拉 `FIRECRACKER_REPO`（默认 `https://github.com/firecracker-microvm/firecracker`）的 `FIRECRACKER_REF`（默认 `v1.19.0`）到 `build/dl/firecracker.git` 并打 `pristine` tag，`build/firecracker` worktree 经 `scripts/apply-patches.sh` 叠加 `patches/firecracker/*.patch`（stamp 在 `build/.firecracker-patch-stamp`），编译静态 musl 二进制（缺 musl 工具链时自动拉 Bootlin 到 `build/toolchain/musl-<arch>`，无需 Docker，保留官方默认 seccomp 策略），按内容比较安装到 `build/bin/firecracker`。

- `patches/firecracker/0001`：`PmemMmap::new` 改用 `lseek(SEEK_END)` 取代 `fstat` 获取后端大小。块设备（ublk/loop）的 `st_size` 恒为 0，上游因此拒绝把块设备作 virtio-pmem 后端（`daxfs --backing-pmem` 的 pmem0/pmem1 都是 ublk 设备）。上游 v1.19.0 的 virtio-blk 与快照内存文件已经用 `lseek`，唯独漏了 pmem。
- `patches/firecracker/0002`：当所有 DRAM 都位于 256 GiB（`MEM_64BIT_DEVICES_START`）以下时，把 `past_mmio64_memory` 的起点从默认的 512 GiB 移到 DRAM 末尾并按 128 MiB 对齐。上游 x86_64/aarch64 布局把 256–512 GiB 留作 MMIO64 窗口，pmem 从 512 GiB 开始分配；而 39 位物理地址的 x86_64 桌面 CPU（如 i5-14600KF，`1 << 39` = 512 GiB 为排他上限）会被 `KVM_SET_USER_MEMORY_REGION` 以 `EINVAL` 拒绝。128 MiB 对齐同时保证 guest 共享 FS-DAX vmemmap 按 memory section 对齐生效。快照恢复仍使用快照内保存的 `ResourceAllocatorState`，不受影响。

改完 Firecracker 或补丁后，Firecracker 模板同样需 `--force` 重建（或 `make rebuild-templates`）。

## 补丁工作流（重做系列补丁、文件格式）

重做系列中间/末尾补丁的固定流程（删 0007/0010 时验证过；daxfs 已不在补丁系列里，只用于核心内核
补丁与 `patches/mkdaxfs`）：

1. 把要重做的补丁移出补丁目录 → `apply-patches.sh` 全量重放；
2. 在源码树手工重表达改动：`patch -p1 --fuzz=3 < 旧补丁` 能自动落位大部分 hunk，但 **fuzz 命中的
   hunk 必须逐个核对落点**——曾把前向声明块插进 lookup 函数体内部；
3. 源码树 `git commit` 后 `git format-patch` 生成新补丁；
4. 再跑一次 `apply-patches.sh` 验证 stamp 全量重放。

补丁文件格式：`From:` / `Subject: [PATCH n/m] 标题` / 正文（对 7.3.8 的适配点写在正文末尾）/
`---` / diff（可选 diffstat）——即 format-patch 格式，脚本用 `git am` 消费，diff 必须是
`git apply` 能严格接受的完整 hunk（上下文行数与 `@@` 声明一致，GNU `patch` 的宽容不适用）；命名
`NNNN-slug.patch`，上游系列来源附 patchwork 链接。`kernel/aarch64-dax.config` 是完整 config：
olddefconfig 新增的符号要手工补回该文件（对照 `build/linux-7.3.8-build/.config`），保持可复现。
