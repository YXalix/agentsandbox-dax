# AGENTS.md

面向在本仓库工作的 AI agent。只记"高频、稳定、能省一次探索"的事实；用户流程和设计看 README.md。

## 环境事实

- 本机 aarch64，**无 /dev/kvm**：TCG 能做功能验证和内存测量（单轮 guest 冒烟约 1–2 分钟，适合 run_in_background）；性能数字必须到 KVM 机器复测。
- shell 中 `rm`/`cp` 被 alias 成 `-i`：脚本与自动化一律 `rm -f` / `\cp -f`，否则会静默卡在交互确认。
- `make` 用 `make -C <仓库根> <目标>` 从任意目录调用（recipe 已带 ROOT 防护）；GNU make 不向上搜 Makefile——在无 Makefile 的子目录里裸跑 `make <目标>` 会报 no rule，在 `build/linux-7.3.8` 里裸跑会调到内核自己的 Makefile（报 `.config not found`），都不要做。
- 产物位置：`build/kernel/Image`、`build/bin/{qemu-system-aarch64,virtiofsd,envd,asdax-ublk-daemon,mkfs.erofs,regctl}`、源码树 `build/linux-7.3.8{,-build}`、`build/qemu-11.1.4{,-build}`、tarball/busybox 在 `build/dl/`。
- 所有 asdax loop/COW 设备由单个 `asdax-ublk-daemon` 管理；serve/template build 自动启动或复用 `build/state/ublk-daemon.sock`。删除顺序固定为 STOP_DEV → 等 queue worker → 关闭 ublkc/ring → DEL_DEV，不再调用外部 `ublk add/del`，也不要恢复 `Device::drop` 后台删除。
- `asdax template build --image` 不走 Docker：`regctl` 直拉 OCI blob，lower 按 manifest digest + 模式 scope 缓存在 `build/state/cache/`（普通文件，可整目录删除）；`--lower erofs` 用 `mkfs.erofs -Enoinline_data`（避免 `FLAT_INLINE` 丢失 `S_DAX` 导致大文件进 guest page cache），缓存 scope 带 `-noinline` 后缀；默认仍是 ext4。pmem lower/upper 镜像统一按 128 MiB（`PMEM_ALIGN`）补齐，保证 guest 共享 FS-DAX vmemmap（要求 128 MiB `MIN_MEMORY_BLOCK_SIZE` 对齐）生效。

## 构建与补丁机制

- guest 内核源码树是本地 git 仓库：`linux-7.3.8` pristine tarball 解压后提交为 `pristine` tag，`patches/kernel/*.patch` 按文件名顺序 `git am` 叠加。补丁统一直走 `scripts/apply-patches.sh <src> <patches-dir> <stamp-file>`，QEMU（qemu-11.1.4）同机制（stamp 在 `build/.kernel-patch-stamp` / `build/.qemu-patch-stamp`，两字段「补丁集 sha256（文件内容+路径）+ 上次同步后的 HEAD sha」）：补丁集一致 + HEAD 等于记录值 + 树 `git status --porcelain` 干净 → 静默跳过；否则打一行原因、`git am --abort` + 清 `.git/rebase-{apply,merge}` 残留 + `reset --hard pristine` + `clean -fdq` + 全量重放并写 stamp。HEAD 字段保证重放半途失败（HEAD 停在中间）、外部手工 reset、手改脏树都不会被误判为「一致」而跳过。改补丁、删补丁（含其新增文件）触发 reset 被无条件抹平；重放中 `git am` 失败 = 补丁对系列 stale，带文件名报错退出且**不写 stamp**（下次构建自动重试）。`compile_commands.json` 已被 helper 写进源码树 `.git/info/exclude`，不算脏、不会被 clean 删掉。改完源码出补丁：源码树里 `git commit` 后 `git format-patch` 到 `patches/<kernel|qemu>/`（下次构建 stamp 变化即重放生效），或直接 `git diff pristine` 查看。
- **做 A/B 基线内核用 `dev/kernel-ab.sh <补丁号>`**（如 `dev/kernel-ab.sh 0006`）：自动移补丁、重建（补丁集变化 → stamp 失配 → reset+全量重放，被移补丁的改动真正消失）、把基线存到 `build/ab/<slug>/Image`、再还原规范内核。不要手工搬补丁文件——曾因"移除补丁不回退已应用改动"浪费过一轮构建。
- 同源码重复构建 Image md5 也会变（UTS_VERSION 时间戳）；只有 md5 **相同**才能断言源码没变。
- `kernel/aarch64-dax.config` 是完整 config：olddefconfig 新增的符号要手工补回该文件（对照 `build/linux-7.3.8-build/.config`），保持可复现。新 Kconfig 符号在里面 grep 确认。
- 补丁文件格式：`From:` / `Subject: [PATCH n/m] 标题` / 正文（对 7.3.8 的适配点写在正文末尾）/ `---` / diff（可选 diffstat）——即 format-patch 格式，脚本用 `git am` 消费，diff 必须是 `git apply` 能严格接受的完整 hunk（上下文行数与 `@@` 声明一致，GNU `patch` 的宽容不适用）；命名 `NNNN-slug.patch`。上游系列来源附 patchwork 链接。

## 已踩过的坑（一次性教训，勿重复探索）

- 自建 QEMU 的 option ROM 由 build-qemu.sh 装在 `build/share/qemu/`（QEMU 以可执行文件位置推算 datadir），默认设备不再报 `failed to find romfile`；手写命令行仍建议 `-nodefaults`（显式设备）或让 `dev/guest-boot.sh` 代劳。
- guest 挂 memory device（virtio-pmem 等）需要 `-m 1G,slots=4,maxmem=8G`。
- BusyBox 的 `mke2fs` 不支持 `-t ext4`，只建 ext2；guest 内核 `EXT4_USE_FOR_EXT2=y`，用 `-t ext2 -o dax` 挂载即可走 FS-DAX。
- virtio-pmem 在 aarch64 可用靠 `patches/qemu/0003`（上游只给 i386/pc select 了 `VIRTIO_PMEM_SUPPORTED`）；`nvdimm` 设备走 ACPI NFIT，`-kernel` 直启（无 UEFI）用不了。上游 virtio-pmem 没注册 vmstate（`patches/qemu/0005` 补上）：快照恢复后第一次 DAX flush 必然 `virtio pmem device needs a reset` + 写 EIO——只读 erofs 挂载永不 flush 所以旧模板发现不了；诊断时手动复现 restore 要三件事齐备：`migrate-set-capabilities x-ignore-shared` → `migrate-incoming` → RAM backend 文件必须预填模板 `memory.raw` 内容（x-ignore-shared 会跳过迁移流里的共享页，空文件直接 FPAC Oops）。
- 测内存增量：`MemFree` 净值会被回写/回收噪声抵消；读数前 `sync; echo 3 > /proc/sys/vm/drop_caches`，定量结论用 dmesg 计数（如 vmemmap `materialized` 条数）。块 IO 不走 fault 路径，验证 FS-DAX 物化必须 mmap 触发。
- 在仓库子目录（如 `build/` 下的工作树）里跑 `git apply` 会按仓库根解析补丁路径、目标不存在时**静默跳过**并返回 0（`--verbose` 才显示 `Skipped patch`）。对仓库内未跟踪工作树打补丁要带 `GIT_CEILING_DIRECTORIES=<仓库根>`（见 `dev/host-daxfs-module.sh`）。

## 模板约束

- 模板快照绑定内核 Image 与 QEMU 参数：内核或 QEMU 变更后模板必须 `--force` 重建，旧快照不可复用。
- `asdax template build --image ... --customize <脚本>` 在解层后、`mkfs` 前对暂存 rootfs 执行脚本（`$1` 为 rootfs 路径；脚本路径+内容纳入 lower 缓存键）。OSWorld 镜像是从 VM 安装盘打包的，自带 4.4 GiB `/swapfile`：在 pmem overlayfs 下 `swapon` 会全量 copy-up 进 upper 堵死启动，`dev/osworld-smoke.py` 默认用 `dev/osworld-customize-rootfs.sh` 去 swap、mask `swapfile.swap` 并把桌面/prepare 等待放宽到 300 s，同时把 prepare 步缺少 `OSWORLD_TASK_PREPARED` 判为失败。

## 验证 playbook

- pmem FS-DAX 共享 vmemmap A/B：`make pmem-smoke`（= `dev/pmem-smoke.sh [Image]`）跑规范内核；基线用 `dev/kernel-ab.sh 0006` 生成后在 `build/ab/0006-*/Image`。期望：共享内核注册后 `MemFree` 比基线高约 32 MiB（2 GiB pmem），缺页 64 MiB 在带 trace 内核上对应 256 次 materialized。
- 新增 guest 冒烟时复用 `dev/guest-boot.sh <workdir> <image> <initrd> <append> <timeout> <marker> [extra qemu args...]`（成功标记与显示行由 MARKER/SHOW_RE 分开控制），不要重抄 QEMU 样板。
- virtiofs DAX 冒烟：`dev/dax-smoke.sh [dax|nodax]`（需要宿主机 ublk 与 ext4 挂载）。
- DAXFS 对比冒烟：`dev/daxfs-smoke.sh [erofs|daxfs] [Image]`——两台 guest 共享同一 virtio-pmem backing，分别以 `erofs ro,dax=always` 与内置 DAXFS（`patches/kernel/0007`，挂载点用 `/sys/bus/nd/devices/namespace0.0/{resource,size}` 的物理地址，区域在 iomem 里叫 `namespace0.0` 不含 "pmem"）挂载。期望：两台 md5 与 host 一致、host `fincore` 单份驻留、双 QEMU（按 exe 识别，cmdline 匹配会把 timeout 包装进程也算进来）pagemap PFN 交集 > 0——本机内核把 pagemap PFN 清零（跨 user namespace 判定），此时脚本退回 smaps 驻留 + MAP_SHARED 语义作共享证明；daxfs static 模式 read() 零缓存直拷，但 base 页的 mmap fault 走 per-guest page cache（其共享 pcache 需要 split 模式）。
- 测试 rootfs：`dev/mk-testroot.sh`（busybox 全 applet + PID 1）；initramfs 入口解析 `aenv_root=|aenv_dax=|aenv_gate=`。
- daxfs guest+host 双侧读写一致性：`dev/daxfs-rw-smoke.sh [Image]`——empty 模式可写 region 同时给 guest（virtio-pmem，phys= 挂载）与 host（`dev/host-daxfs-module.sh` 构建 out-of-tree 模块并以 `path=` 挂载同一 backing 文件，vmap page-cache 页与 QEMU MAP_SHARED 别名同一物理页）；握手文件驱动写/覆盖/删/mmap 写/并发插入，终局全树 md5 对比，**不做任何 remount/刷缓存**（跨侧可见性直接回归 d_revalidate）。host 模块补丁在 `patches/host-daxfs/`（0001 path= 挂载源、0002 d_revalidate+mut_epoch，由该构建脚本消费，不走 apply-patches.sh）；guest 侧同机制在 `patches/kernel/0008`。语义：跨侧一致性是 **open-to-open 粒度**（d_revalidate + overlay 头部 mut_epoch，7.3.8 的 d_revalidate 带 dir/name 参数、s_d_op 已改 `set_default_d_op`）；仍存边界——已建立的 mmap PTE 在外部 COW 换页后保持旧页直到本侧 fault/remap（同页 store 天然一致）。
- daxfs split 模式作 guest rootfs：`dev/daxfs-split-smoke.sh [Image]`——patched mkdaxfs（`dev/host-daxfs-module.sh tools` 构建，`patches/mkdaxfs/0001` 让 `-D` 接受普通文件：预 truncate + mmap offset 0，上游 `-p 0` 因 falsy 落入 lazy_cma ioctl 而不可用）产出 split 镜像：super+base 元数据+overlay+pcache 在 virtio-pmem region（guest phys= / host path= 共享），**文件数据在 backing.img**——host 挂载用 `backing=<文件>`，guest 侧经 **ublk daemon（JSON-unix-socket 协议，`dev/daxfs-split-smoke.sh` 内嵌 python 客户端）→ `/dev/ublkbN` → QEMU readonly virtio-blk → guest `backing=/dev/vda`**；guest `switch_root` 进镜像（init2/binary 全部来自共享 rootfs，base 读经 pcache 回填），双侧握手+全树 md5 比对同 rw 冒烟。已知坑：上游 tools/ 里带预编译 mkdaxfs，`git apply` 不改 mtime 导致 make 认为最新——tools() 删预编译二进制再编（另有主仓库内 apply 静默跳过的 GIT_CEILING_DIRECTORIES 坑，见上）；7.3.8 上 daxfs（get_tree_nodev）挂载后再 mount procfs/devtmpfs 会 **rc=0 但静默无效**（umount 报 EINVAL）——rootfs 工作负载里避开伪 fs 依赖（init2 无 /dev，熵由 initramfs 预写 /.rand）。
