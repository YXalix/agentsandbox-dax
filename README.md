# agentsandbox-dax

`agentsandbox-dax` 是一个用于验证沙箱内存与文件页共享收益的独立 Rust 项目。它使用 QEMU、ublk、ext4、overlayfs、virtio-pmem 和 daxfs，提供兼容 E2B SDK 2.46.0 的沙箱创建、命令执行和销毁接口，命令行工具名为 `asdax`。

当前目标是验证：多个沙箱从同一个模板恢复时，能否通过共享宿主机 page cache（virtio-pmem FS-DAX 或 daxfs），减少各 guest 重复保存 rootfs、可执行文件和动态库页面所产生的内存开销。

详细设计见下文「工作模式」一节与 [daxfs 架构图](docs/design/daxfs-backing-pmem-architecture.svg)。

## 工作模式

| 模式 | rootfs lower | 模板内存 | 用途 |
| --- | --- | --- | --- |
| `ublk` | 每沙箱一个 COW ublk 设备（稀疏 `rootfs-cow.raw`）叠加在模板共享的 `rootfs.ext4` 上，guest 直接 rw 挂载、无 overlayfs | server 共享 buffered ublk，各 QEMU 使用 `MAP_PRIVATE` | 纯块设备对照组 |
| `pmem` | 同模板共享的 `rootfs.erofs` 文件，经 virtio-pmem 暴露给 guest（`dax=always` 挂载） | 与 `ublk` 相同：server 共享 buffered ublk，各 QEMU 使用 `MAP_PRIVATE` | 宿主机 page cache 跨 guest 共享 |
| `daxfs` | daxfs split 镜像作完整 rootfs。默认：每沙箱拷贝 region（super+base 元数据+overlay+pcache），`backing.img` 经共享只读 ublk loop → 只读 virtio-blk。`--backing-pmem`：双 virtio-pmem 均走 ublk——pmem0 **每沙箱 COW**（元数据+overlay+**私有 pcache**，模板 origin 只读）、pmem1 **共享只读 loop**（base 数据） | 与 `ublk` 相同 | guest rootfs 的 daxfs split 镜像（guest `phys=`+`backing=`/`backing_phys=`） |

除 `ublk` 外的模式都在 guest 内用每沙箱 ext4 upper 组成 overlayfs，沙箱写入互不影响，销毁后 upper 被删除。`ublk` 模式是单层 rootfs（AgentENV 风格）：COW 在宿主机块设备层完成，guest 直接读写挂载唯一的一块 virtio-blk。`pmem` 的共享 lower 由 QEMU 以 `readonly=on` 映射，guest 侧也只读挂载；`--upper-pmem` 的可写 upper 则是每沙箱私有文件。这个权限模型面向可信沙箱验证。

`pmem` 模式必须 `--lower erofs`：`mkfs.erofs` 使用 `-Enoinline_data` 关闭尾块内联（`FLAT_INLINE` inode 在 guest 内没有 `S_DAX`，会让大文件退回 guest page cache），模板的 `rootfs.erofs` 在构建时补齐到 128 MiB 边界并记录大小（`backing_size`，同时满足 QEMU pmem 2 MiB 映射与 guest 共享 FS-DAX vmemmap 的 `MIN_MEMORY_BLOCK_SIZE` 对齐要求），每台沙箱的 QEMU 以 `memory-backend-file share=on,readonly=on` 直接映射同一个镜像文件作为 virtio-pmem 设备；guest 把 `/dev/pmem0` 以 `erofs -o ro,dax=always` 挂到 overlayfs 下面。FS-DAX 读取直接落在 QEMU 映射的宿主机 page cache 页上，因此同一模板的 N 台沙箱只付一份文件页。`dev/pmem-shared-smoke.sh [名字]` 用两台沙箱验证这一点：fincore 显示镜像只驻留一份、两台 QEMU 的 pagemap 在 pmem 后端 VMA 上解析出相同 PFN、guest `Cached` 读取前后保持不变。

`pmem` 模式加 `--upper-pmem` 时，每台沙箱的可写 upper 也放进自己的第二块 virtio-pmem（`share=on,readonly=off` 的私有文件，尺寸按 128 MiB 对齐 `--disk`）：guest 把 `/dev/pmem1` 以 `ext4 -o rw,dax=always` 挂为 overlay upper，overlay 写入同样直接落在文件页上，全程没有 virtio-blk。恢复后的 virtio-pmem flush 依赖 `patches/qemu/0002`（上游 virtio-pmem 没有注册 vmstate，快照恢复后第一次 flush 会因 vring 序号失配而 EIO）。

### daxfs 模式

完整架构图（每沙箱 COW pmem0 + 共享只读 pmem1）：[docs/design/daxfs-backing-pmem-architecture.png](docs/design/daxfs-backing-pmem-architecture.png)（[SVG](docs/design/daxfs-backing-pmem-architecture.svg)）。

`--mode daxfs` 把 daxfs split 镜像直接作为 guest 的完整 rootfs（支持 `--rootfs` 本地目录与 `--image` OCI 镜像）：`mkdaxfs -d <rootfs> -D <region> -o <backing>` 产出 region（super+base 元数据+overlay+pcache，省略 `-s` 时按实际布局分配，再按 128 MiB 稀疏对齐记作 `backing_size`）和共享只读的 `backing.img`（文件数据）。`--image` 路径直接构建或复用未压缩 EROFS lower（与 `pmem` 共享 `pmem-noinline` 缓存），以只读 loop 挂载后交给 `mkdaxfs`，不再额外解包一份完整 rootfs。默认模式下每台沙箱创建时拷贝模板 region（写操作各自落在自己的 overlay），backing 则由 server 的 ublk 设备池以 direct-I/O 只读 loop 全沙箱共享（guest 经只读 virtio-blk `/dev/vda` 读取，`guest/initramfs/init` 的 `aenv_root=daxfs` 以 `phys=...,size=...,backing=/dev/vda` 挂载）。guest 引导与快照流程与其他模式一致（gate 在挂载 rootfs 前停下快照，恢复后照常启动 envd）。

加 `--backing-pmem` 时，运行期使用两块以 ublk 为后端的 virtio-pmem：

- **pmem0（`addr=0x2`，每沙箱私有 COW ublk over `region.raw`）**：存 superblock、base 元数据、overlay 和 **本沙箱私有 pcache**。daemon 以只读打开模板 `region.raw`，所有写操作（overlay 写入与 pcache 填充）按需落入本沙箱稀疏 `region-cow.raw`——既免去了整份 region 拷贝，又保证**即使 guest root 绕过 daxfs 直接 `dd` 写 `/dev/pmem0`，也只能篡改自己的 COW 副本，无法投毒其他沙箱或模板**。共享物理页对 guest 可写与跨沙箱可信不可兼得，因此可写区绝不跨沙箱共享。
- **pmem1（`addr=0x4`，池化共享只读 direct-I/O ublk loop over `backing.img`）**：存 base 文件原始数据，guest 通过 `backing_phys=` 挂载。guest 内核侧（`kernel/daxfs/`）让 base 文件读**跳过 pcache 槽位、直接从共享 `backing_mem` 拷到用户态**（base 数据不可变，无需槽位固定），`MAP_SHARED` 读缺页对页对齐数据直接插入 pmem1 的 PFN（同时把 `daxfs_file_mmap` 的判断从 `VM_SHARED` 修正为 `VM_MAYSHARE`：只读 `O_RDONLY + PROT_READ` 的 `MAP_SHARED` 会被内核清除 `VM_SHARED` 只留 `VM_MAYSHARE`，上游判断导致只读共享映射一直走私有拷贝）——既省掉一次 4 KiB 拷贝，又让纯读操作**完全不写 `region-cow.raw`（零 COW 写放大）**，guest 内 `Cached`/`Buffers` 零增长、16 MiB `MAP_SHARED` 读缺页 `MemFree` 仅降约 0.3 MiB（修复前约 16 MiB）（若只把 `backing=` 指到 `/dev/pmemN` 走 buffered 块读，仍会产生 guest 块设备缓存，计入 `/proc/meminfo` 的 `Buffers`）。

**为什么 pcache 不做跨沙箱共享**：在 `--backing-pmem` 下，base 文件数据本身已经在全沙箱共享只读的 `backing.img` 里，daxfs pcache 只是它的二级副本——共享 pcache 只能省下「每沙箱一次 4 KiB 内存拷贝 + 本地缓存命中」，并不能减少底层数据副本（`backing.img` 本来就只有一份），却要引入「guest 可写共享元数据」的投毒面。只有 backing 是慢速块设备或远端懒加载存储时，pcache 才有明显的去重收益。

daxfs 是**纯 guest 单写者**模型：每个沙箱持有自己的 region（COW 私有），base 数据只读共享，宿主机不再挂载 daxfs（out-of-tree host 模块与配套的跨侧 `d_revalidate`/mutation-epoch 机制已整体移除，对应旧 kernel 补丁 0007/0010 一并删除——该机制原为 host↔guest open-to-open 一致性设计，单写者模型下 VFS 自身的 dcache 维护足够，且 epoch 误失效曾是 base 目录上挂载点被盖住的根因）。`--backing-pmem` 模板构建用 `-C 16384` 把 pcache 限制为 64 MiB（guest `backing_phys=` 读已绕过 pcache，避免大镜像自动分配数 GiB 槽位）。

面向 OSWorld 这类大型桌面 rootfs（约 36 万 inode、18 GiB 数据），guest 内核侧 `kernel/daxfs/`（`pcache.c`）与 `patches/mkdaxfs/0002` 解除了 split 模式的 4 GiB 上限并优化了构建扩展性：pcache tag 从 `(ino << 20) | pgoff20` 扩为 `(ino << 32) | pgoff32`（backing 上限 4 GiB → 16 TiB，ino 支持 64M-1，槽位磁盘布局不变；overlay 单文件 DATA key 仍用 per-file pgoff）；`mkdaxfs` 修复 `ALIGN` 32 位掩码截断 ≥4 GiB 文件的问题，用路径/硬链接哈希索引和按 inode 子项链表替换 O(N²) 链表扫描，backing 写出改为 `ftruncate` + 1 MiB 分块 `pread/pwrite`（不再对 18 GiB `MAP_SHARED` 做 `memset` 制造双倍脏页写回）。

`mkdaxfs` 由 `scripts/build-mkdaxfs.sh` 构建：`build/dl/daxfs` 缺失时自动从 GitHub 浅拉取固定 commit `4831cfde`（可用 `DAXFS_REPO=<镜像地址>` 覆盖，走标准 `https_proxy` / git 代理配置）并打 `pristine` tag，`build/daxfs-tools` 是它的 git worktree，经 `scripts/apply-patches.sh` 叠加 `patches/mkdaxfs/0001..0005`，与内核/QEMU 共用同一套 stamp 校验与 reset+重放机制，`cmp -s` 幂等安装为 `build/bin/mkdaxfs`（无需宿主内核头文件）。mkdaxfs 的 `include/daxfs_format.h` 与 guest 内置 `fs/daxfs` 的 `daxfs_format.h`（源码在 `kernel/daxfs/`）是同一盘上布局的两份拷贝，格式字段需保持一致。

验证：
- `dev/daxfs-split-smoke.sh`：split 镜像直接作 guest rootfs（ublk loop → 只读 virtio-blk `backing=/dev/vda`），`switch_root` 后 base 读（marker/seed/busybox exec）正确，guest 内 write/mmap 写、tombstone 删、嵌套目录一致，并回归 daxfs base 目录上叠挂 tmpfs（`MOUNTPOINT-OK`）。
- `dev/daxfs-backing-pmem-smoke.sh`：单 guest 双 pmem 直读（读 80 MiB 后 `Cached`/`Buffers`/`nr_file_pages` 增量均为 0，base 文件烤前 md5 与 guest 读回 md5 对拍一致），并回归 base 目录叠挂 tmpfs 存活（`G-MOUNTPOINT-OK`）与 base 文件 `MAP_PRIVATE` 可写映射的写时复制隔离（`PRIVATE-COW-OK`）。
- `crates/asdax/tests/cow_isolation_smoke.rs`（product-cow-isolation 套件，Rust 自测试）：双沙箱安全回归——沙箱 A 直接 `pwrite` 篡改 `/dev/pmem0`（超级块+base inode+4 MiB pcache/overlay）后，沙箱 B 与新建沙箱 C 读取完全正常、模板 `region.raw` sha256 不变；overlay 写隔离（B 的 COW region 块数不受 A 影响）；销毁零 ublk 超时。

注意 daxfs overlay 对「baked 符号链接被替换」会丢条目（模板布局用真目录规避）。

`ublk` 和 `pmem` 都通过 server 的共享内存设备池共享模板 RAM 的宿主 page cache：各 QEMU 以 `MAP_PRIVATE` 映射同一个 buffered loop 块设备，写入后才产生各 VM 的私有匿名页。内存设备按 backing 文件和 I/O 模式复用，最后一个沙箱退出时回收；模板本身不再持久占用 ublk。`pmem` 相对 `ublk` 的内存差异因此可归到 rootfs 通道，不会再混入不同的 RAM COW 后端。

### DAXFS 对照组（dev 层面）

guest 内置的 `fs/daxfs` 把上游 [DAXFS](https://github.com/multikernel/daxfs)（commit 4831cfde，GPL-2.0）vendor 成内置文件系统（`CONFIG_DAXFS_FS`）——源码是仓库内的 `kernel/daxfs/`，`patches/kernel/0006` 只负责在 `fs/Kconfig`/`fs/Makefile` 挂接。它不经过 DAX 框架，直接 `memremap` 物理地址、地址写死在 on-media inode。`dev/daxfs-smoke.sh [erofs|daxfs]` 用与 `pmem` 模式相同的共享 virtio-pmem 通道做两 guest A/B：两台 guest 分别以 `erofs ro,dax=always` 和 `mount -t daxfs -o phys=...,size=...`（物理地址取自 `/sys/bus/nd/devices/namespace0.0/{resource,size}`）挂载同一份镜像，验证读正确性、host `fincore` 单份驻留和跨 guest 页共享（pagemap 被内核清零时退回 smaps 驻留 + MAP_SHARED 语义）。结论速览：read() 路径两者都不占 per-guest page cache；DAXFS static 模式的 base 页 mmap fault 走 per-guest page cache（其合作式共享 pcache 需要 split 模式镜像），EROFS FS-DAX 则连 mmap fault 都直接落 pmem 页、guest RAM 只付少量 vmemmap 元数据。

## 当前能力与限制

- 支持从 Docker 镜像或已有 rootfs 目录构建模板。
- 模板由 `memory.raw`、`snapshot.vmstate` 和 `rootfs.ext4` 组成，恢复快照时不重复传输整份 RAM。
- 支持 E2B SDK 创建、列表、查询、命令与文件接口、超时、kill，以及 envd 反向代理。
- `asdax sandbox` 不依赖 SDK，通过运行中的服务创建、列表、查询、设置超时和删除沙箱。
- `asdax sandbox exec|pull|push` 直接在任意沙箱里执行命令、拷入拷出文件：走 initramfs 里的 guest agent（`guest/agent.c`，virtio-vsock），命令的退出码原样返回，适合脚本与自动化验证。
- `asdax template delete` 删除模板并清理遗留的 ublk 设备和 ext4 挂载；模板仍被沙箱进程使用时拒绝删除。运行中的共享设备由 server 池管理。
- 服务端未实现 `POST /sandboxes/{id}/connect`，SDK 的 `Sandbox.connect` 无法接入已有沙箱，包括 `asdax sandbox create` 创建的。
- 仅支持 continuous 生命周期，尚未实现 pause/resume 和暂停后的持久化。
- guest 架构默认跟随宿主，`ASDAX_GUEST_ARCH=aarch64|x86_64` 可显式覆盖：x86_64 宿主构建原生 x86_64 guest（内核 config 从 Firecracker `microvm-kernel-ci-x86_64` 种子增量而来），**仅支持 `--accel kvm`**（`-M pc`）；aarch64 宿主（或强制 `ASDAX_GUEST_ARCH=aarch64` 的交叉构建，x86_64 宿主上会自动下载免安装的 Bootlin aarch64 工具链、`bc` 与 Go 到 `build/`，非 root 打包 initramfs 用 `fakeroot`）运行 `-M virt` guest，TCG 做功能验证、性能测试需要 `/dev/kvm` + `--accel kvm`。模板必须按实际加速器与架构重建（`meta.json` 记录 `arch`，旧模板按 aarch64 兼容读取）。
- `x86_64 + TCG` 会在模板构建时直接报错。
- envd 使用 `-isnotfc` 启动，不使用 Firecracker MMDS，同时不启用 AgentENV 的内存限制、OOM watcher 和 CPU manager。
- OSWorld 等大型桌面镜像需要先验证镜像 init、桌面和输入环境；小型 BusyBox 镜像不能证明这些镜像已经兼容。

## 环境要求

- Linux aarch64 或 x86_64；运行沙箱需要 root 权限（仅构建 `make artifacts` 时可用普通用户 + `fakeroot`）。
- 支持 edition 2024 的 Rust 工具链和 Cargo。
- 宿主机加载 `ublk_drv` 并支持 ext4 挂载。asdax 使用仓库内置的集中式 `asdax-ublk-daemon` 管理 loop/COW 设备，不再依赖每设备一个外部 ublksrv daemon。
- 宿主机有 `/dev/vhost-vsock`（`vhost_vsock` 模块）：每台 VM 带一个 virtio-vsock 设备，guest agent 与 `lab` 都靠它。
- 模板构建需要系统 `mke2fs`、`du`、`tar`、`gzip` 与 `zstd`，以及仓库内的 `build/bin/mkfs.erofs`（`make erofs`）和 `build/bin/regctl`（`make regctl`）；构建 QEMU、内核和 initramfs 需要相应的基础编译工具。
- 构建 envd 需要 Go；`2026.22` 源码声明 Go 1.26.3，其他 Go 版本可通过 `GOTOOLCHAIN=auto` 自动获取对应工具链。
- `make artifacts`（含 `daxfs` 目标）无需宿主内核头文件：`daxfs` 目标只构建 `mkdaxfs` 用户态工具（host 侧 daxfs 内核模块已移除）。
- 使用 `--image` 构建模板不需要 Docker：`regctl` 直接从 registry 拉取 OCI blob（认证沿用 docker 的凭据配置）；使用 `--rootfs` 时不需要网络。
- Rust 构建所需的源码均在本仓库内，不依赖相邻目录。ublk/io_uring 支撑代码内置于 `crates/asdax-ublk`（`src/ublk/`、`src/uring/`、`src/aligned_buffer.rs`，裁剪自 AgentENV 提交 `92e094ba170f79eb87ded87e52a88c93ad99751f` 的 `uvm-ublk`/`storage-util`）；MIT 许可证见 `crates/asdax-ublk/LICENSE`。

## 构建

```bash
make artifacts
make release
```

主要产物（`qemu-system-*` 与 `envd-*` 的名字跟随 guest 架构，`build/kernel/Image` 是当前架构的内核——x86_64 为 bzImage，aarch64 为 Image）：

```text
target/release/asdax
build/bin/asdax-ublk-daemon
build/bin/qemu-system-x86_64      # x86_64 宿主（aarch64 宿主为 qemu-system-aarch64）
build/bin/envd-amd64              # aarch64 为 envd-arm64
build/bin/agent-amd64             # aarch64 为 agent-arm64：guest agent，静态链接，打包进 initramfs
build/kernel/Image
build/initramfs.cpio.gz
build/bin/mkdaxfs
```

其中 `mkdaxfs` 由 `make daxfs`（`scripts/build-mkdaxfs.sh`）生成——patched 上游 daxfs 工具树，与宿主内核版本无关。

内核源码树 `build/linux-7.3.8` 由 `linux-7.3.8` tarball 解压后叠加 `patches/kernel/`（上游 FS-DAX 共享 vmemmap 系列与两行 daxfs 挂接）构成。daxfs 文件系统本身是仓库内的真实源码 `kernel/daxfs/`（vendor 自上游 DAXFS 并持续修改），`scripts/build-kernel.sh` 每次构建把它按内容比较拷进源码树的 `fs/daxfs/`：要改 daxfs 直接改 `kernel/daxfs/` 再 `make kernel`，不要改源码树里的副本（下次构建会被覆盖），也不要为它出补丁。

QEMU 和内核构建脚本还会为 clangd 生成编译数据库，并复制到各自的源码根目录；内核的 clangd 配置由 `kernel/clangd.config` 同步为源码根目录的 `.clangd`（剔除 x86 专有编译参数）：

```text
build/qemu-11.1.4/compile_commands.json
build/linux-7.3.8/compile_commands.json
build/linux-7.3.8/.clangd
```

修改构建配置或 `kernel/clangd.config` 后重新运行对应脚本即可刷新。文件名采用 clangd 标准的 `compile_commands.json`（复数）。`compile_commands.json` 与 `.clangd` 都会写入源码树的 `.git/info/exclude`，不会触发补丁重放，也不会被 `git clean` 删除。

常用检查：

```bash
make check-workspace
make test-workspace
make fmt-check
```

## 快速开始

快速开始以 `pmem` + `--upper-pmem` 方案为例（host 两块 virtio-pmem：共享 erofs-DAX lower 在 pmem0、每沙箱 ext4-DAX upper 在 pmem1，guest 内 overlay 组合，无 virtio-blk）。要对比其他模式，把示例命令里的 `--mode`/`--lower`/`--upper-pmem` 换成工作模式表中的对应组合即可，例如 `--mode ublk`。

### 1. 构建 BusyBox 测试模板

```bash
scripts/mk-testroot.sh

target/release/asdax template build \
  --rootfs build/testroot --name test-pmem-up \
  --mode pmem --lower erofs --upper-pmem \
  --memory 1G --smp 2 --disk 2G

target/release/asdax template list
```

以上默认使用 TCG（aarch64）。在 x86_64 宿主上 guest 即 x86_64，`--accel kvm` 是必需项；x86_64 的 pc 机型默认 VGA 占 PCI slot 2、PIIX3 占 slot 1，asdax 自动加 `-nodefaults` 并把钉死槽位整体上移（net=0x2、root=0x3、secondary=0x4、daxfs backing=0x5），guest 串口为 `ttyS0`（console）/`ttyS1`（快照 gate）。不要复用 TCG 或其他架构的模板快照。

从镜像构建时，把 `--rootfs build/testroot` 替换为例如 `--image alpine:3.20`。构建不经过 Docker：`regctl` 直接拉取该平台 manifest 与层 blob（镜像没有 `ENTRYPOINT`/`CMD` 也能构建，ENV/WORKDIR/USER 取自镜像 config），逐层应用（含 OCI whiteout）后按 `--lower` 指定的格式做成只读 lower：`ext4`（默认，行为同前）或 `erofs`。镜像按 manifest digest 缓存在 `build/state/cache/`：同镜像同格式重建直接链接缓存的 lower，OCI layout 也按 digest 复用；该目录是普通文件，可随时删除。

不再需要的模板用 `target/release/asdax template delete <name>` 删除，可一次给出多个名字。

### 2. 启动服务

```bash
target/release/asdax serve \
  --listen 127.0.0.1:8000 \
  --port-range 22000-22100
```

### 3. 用命令行管理沙箱

```bash
target/release/asdax sandbox create test-pmem-up --timeout 600 --env FOO=bar
target/release/asdax sandbox list
target/release/asdax sandbox list --template test-pmem-up
target/release/asdax sandbox get <sandbox-id>
target/release/asdax sandbox timeout <sandbox-id> 600
target/release/asdax sandbox delete <sandbox-id>      # kill 是同一个命令
```

在沙箱里执行命令、传文件（guest agent，退出码透传，非终端的 stdin 原样转给命令）：

```bash
target/release/asdax sandbox exec <sandbox-id> -- sh -c 'cat /etc/os-release'
echo hi | target/release/asdax sandbox exec <sandbox-id> -- cat
target/release/asdax sandbox exec <sandbox-id> --env K=v --cwd /tmp --timeout 30 -- ./bench
target/release/asdax sandbox push <sandbox-id> ./local-file /tmp/in-guest
target/release/asdax sandbox pull <sandbox-id> /tmp/out.json .
```

`sandbox` 子命令访问 `--api-url` 指向的运行中的服务（默认 `http://127.0.0.1:8000`，也可用 `ASDAX_API_URL`），接口与 E2B SDK 相同。`create` 只在标准输出打印沙箱 ID，便于脚本使用：

```bash
id=$(target/release/asdax sandbox create test-pmem-up)
target/release/asdax sandbox delete "$id"
```

这组命令只管理生命周期，执行命令和读写文件用上面的 `exec|push|pull`。SDK 只能对 `Sandbox.create` 返回的实例执行命令，`Sandbox.connect` 尚不可用；需要走 SDK/envd 的 connect 协议时，直接向服务发送带 `E2b-Sandbox-Id: <sandbox-id>` 请求头的 envd 请求。

### 4. 运行 SDK 冒烟测试

在另一个终端执行：

```bash
ASDAX_API_URL=http://127.0.0.1:8000 \
  uv run --with e2b==2.46.0 python3 dev/sdk-smoke.py test-pmem-up
```

测试覆盖创建、前后台命令、文件读写、列表分页、TTL、kill 和资源清理。

### 5. 端到端示例：回放一条 swebench 轨迹

`agent-workload-benchmark-suite` 的 swebench 集合（55 条轨迹）可以原样跑在本仓库的服务上：每条轨迹按 `image-map.json` 绑定一个 `swb-*` 模板，rootfs 即镜像本身做成的共享 erofs pmem，写入落在每沙箱的 ext4-DAX upper。以其中最短的 `vaskoz__dailycodingproblem-go-763` 为例。

构建模板（镜像从 registry 直拉，不经 Docker）：

```bash
target/release/asdax template build \
  --image 'swr.cn-north-4.myhuaweicloud.com/kunpeng-ai/swerebench-arm64-vaskoz-dailycodingproblem-go:763-75b96f3' \
  --name swb-vaskoz-dailycodingproblem-go-763 \
  --mode pmem --lower erofs --upper-pmem \
  --memory 4G --smp 2 --disk 8G
```

在套件仓库准备依赖，用 runner 对着本仓库服务回放：

```bash
cd /path/to/agent-workload-benchmark-suite
uv venv benchmark/agent_replay/.venv
uv pip install --python benchmark/agent_replay/.venv/bin/python \
  -r benchmark/agent_replay/requirements.txt

E2B_API_KEY=local benchmark/agent_replay/.venv/bin/python \
  -m benchmark.agent_replay.runner run \
  --mode continuous \
  --trajectory artifacts/swe-bench/traces/replays/vaskoz__dailycodingproblem-go-763.replay.json \
  --template swb-vaskoz-dailycodingproblem-go-763 \
  --api-url http://127.0.0.1:8000 \
  --request-timeout-sec 300 --command-timeout-sec 900 \
  --output-dir benchmark/agent_replay/report/runs/asdax-smoke
```

期望结果：沙箱亚秒就绪，33 步全部执行，任务目录 `replay-result.json` 里 `succeeded=true`。TCG 实测 213 秒完成（含轨迹原始思考时间，KVM ARM 基准 244 秒）；两条非零退出（探索尚未创建的 `day378`、go 拒绝 `*_test.go` 文件名）与原轨迹逐字一致，属于忠实回放而不是环境错误。

两点前提：恢复后的 virtio-pmem flush 依赖 `patches/qemu/0002`（改 QEMU 后模板必须 `--force` 重建）；以上是 TCG 功能验证，内存与速度对比需在 KVM 机器上按 `--accel kvm` 重建模板复测。

### 排查创建卡住

服务端会立即记录 `sandbox ... creating`，并在 `RUST_LOG=debug` 下记录 devices、QMP、snapshot 和 envd 各阶段。创建超过 180 秒会返回错误并清理资源，不再无限等待：

```bash
RUST_LOG=debug target/release/asdax serve \
  --listen 127.0.0.1:8000 \
  --port-range 22000-22100
```

如果日志里连 `creating` 都没有，说明请求未到达当前服务，应先检查监听地址和代理环境。本机测试可绕过代理：

```bash
export NO_PROXY=localhost,127.0.0.1,::1
export no_proxy="$NO_PROXY"
curl --noproxy '*' http://127.0.0.1:8000/health
```

### DAX invalidate refcount 告警

如果 guest 在执行 DAX 映射的文件时打印 `WARNING: fs/dax.c:452 at dax_disassociate_entry`，这是 DAX 页引用计数改造（`fs/dax: properly refcount fs dax pages`）的已知排序问题：`invalidate_inode_pages2_range()` 先失效 DAX entry、之后才 unmap PTE，而失效最后一个关联会拆分/释放 folio。`invalidate_inode_pages2()` 在截断/失效路径上被调用时，可能在文件仍被执行映射时触发它。PTE 场景只是误报，PMD DAX folio 场景还可能破坏原 tail page 元数据。

`patches/kernel/0001-mm-truncate-unmap-dax-entries-before-invalidating.patch` 是上游修复（Zi Yan, `mm/truncate: unmap DAX entries before invalidating them`）：先 unmap DAX 范围，再失效 entry；若仍有并发引用则跳过并返回 `-EBUSY`，交由调用方重试。

### FS-DAX pmem 共享 vmemmap（上游系列 1157080）

`patches/kernel/0002` 到 `0005` 是上游系列 “mm: Reduce struct page overhead for FS-DAX pmem”（Muchun Song, [patchwork 1157080](https://patchwork.kernel.org/series/1157080/)），面向 `VIRTIO_PMEM + FS_DAX` 的 pmem 设备：注册时把整段 vmemmap 映到一页共享只读元数据（`0004`，含把 `ARCH_WANT_OPTIMIZE_HUGETLB_VMEMMAP` 改名为 `ARCH_SUPPORTS_VMEMMAP_REMAP` 的 `0002`），DAX 缺页时再把命中的元数据页物化成私有可写副本（`0005`），`0003` 则避免干净页上无意义的 PG_hwpoison 原子清位。struct page 开销因此从“整个 pmem 设备”变为“实际缺页的工作集”。

对 7.3.8 的适配点：arm64 原本没有 vmemmap 运行时 remap 的 opt-in，`0002` 额外让 arm64 select `ARCH_SUPPORTS_VMEMMAP_REMAP`（否则共享模式在 guest 上静默不生效）；`pmem_attach_disk()` 的 nd_pfn 命名空间分支也打开 `PGMAP_VMEMMAP_OPTIMIZATION`（virtio-pmem 走的就是这条路径）。副作用是 arm64 的 HugeTLB vmemmap 优化随同一依赖变为可用——沙箱 guest 不使用 hugetlbfs，仅编译可见。范围未按 memory block 对齐时自动回退到经典模式。

验证需要 QEMU 侧有 virtio-pmem 设备：`patches/qemu/0001-arm-virt-select-virtio-pmem-supported.patch` 给 `virt` 机器补上 `VIRTIO_PMEM_SUPPORTED`（上游只有 i386/pc 选了它），否则 aarch64-softmmu 编不出 `virtio-pmem-pci`。改完跑 `make qemu` 重建。

用 `make pmem-smoke`（= `python3 -m lab.tests.pmem_vmemmap`，TCG 即可）对比：guest 挂 2 GiB virtio-pmem，mkfs 后 `-o dax` 挂载 ext2（busybox 无 ext4 mkfs；内核 `EXT4_USE_FOR_EXT2` 让 ext4 驱动接管），先量注册后的 `MemFree`，再用 mmap 触发 256 MiB 的 DAX 缺页（块 IO 不走 fault 路径，不物化 vmemmap）。TCG 实测：共享内核注册后比经典内核多出约 32 MiB 空闲内存（等于 2 GiB pmem 的 struct page 全量 vmemmap），256 MiB 缺页时共享内核额外付出约 4 MiB 元数据物化加页表（缺页 64 MiB 时 dmesg 可见 256 次 `materialized`，物化粒度 256 KiB/页），基线为 0；两个内核的 256 MiB 读写 md5 一致，无内核告警。`MemFree` 净值会被并发回写/回收噪声抵消，做定量时建议配合 `dmesg` 物化计数。基线内核用 `scripts/kernel-ab.sh 0005` 一键生成（存于 `build/ab/0005-*/Image`，随后自动还原规范内核）。收益取决于工作集稀疏程度：不缺页的部分不付 struct page 成本，每 guest 最多省 16 KiB/MiB × pmem 大小。

## 模板和运行状态

默认状态目录为 `build/state/`：

```text
build/state/templates/<name>/
  meta.json
  memory.raw
  snapshot.vmstate
  rootfs.ext4

build/state/sandboxes/<id>/
  rootfs-cow.raw         # ublk 的稀疏私有 rootfs COW（--disk 容量已预留进模板 ext4）
  upper.ext4             # pmem(非 --upper-pmem) 的可写 upper
  qemu.log
  console.log
  runtime -> /tmp/asdax/<uuid>
```

`qmp.sock` 和 `gate.sock` 位于 `runtime` 指向的短路径，不使用沙箱状态目录，因此 checkout 路径超过 Unix socket 的 `SUN_LEN` 限制也能启动。运行目录随 VM 销毁自动删除，服务重启时也会通过 `runtime` 链接清理陈旧目录。可用 `ASDAX_RUNTIME_DIR` 或全局 `--runtime-dir` 修改位置。

`asdax template delete <name>...` 先检查占用，再清理旧格式模板或 server 池遗留的 ublk 设备、卸载 `lower`，最后删除目录。ublk 模式的 rootfs 是每沙箱 COW 设备（内存设备由 server 池按需创建），最后一个沙箱退出时删除；server 重启也会按 backing 路径清理遗留设备。`meta.json` 无法读取的模板（例如中断的构建留下的）同样可以删除，但其中断前创建的设备可能残留，可用 `ublk list` 检查。有沙箱进程仍在使用模板时命令会拒绝执行并给出进程号，先删除这些沙箱：`asdax sandbox list --template <name>`。

可通过全局参数或对应 `ASDAX_*` 环境变量覆盖 QEMU、内核、initramfs、ublk 和状态目录路径，详见：

```bash
target/release/asdax --help
target/release/asdax template build --help
```

## OSWorld 内存对比实验

配套轨迹回放项目位于：

```text
/root/openEuler/agent-workload-benchmark-suite
```

其中 `artifacts/osworld/traces/` 已包含 ARM64/x86 各 18 条轨迹，`image-map.json` 默认把全部轨迹绑定到同一个 `osworld` 模板。测试时应从同一个 OSWorld Docker 镜像分别构建 `osworld-ublk` 和 `osworld-pmem`，再生成两份对应的 image map。

建议使用 suite 的 `developer bench --mode continuous`：它先把 N 个沙箱全部就位，再进入固定测量窗口，避免不同轨迹陆续结束导致实际并发数变化。基本形式为：

```bash
python -m benchmark.agent_replay.runner developer bench \
  --api-url http://127.0.0.1:8000 \
  --mode continuous \
  --base-count 4 --ratios 1 \
  --trajectory-dir artifacts/osworld/traces \
  --image-map /tmp/osworld-pmem-map.json \
  --prewarm-concurrency 2 \
  --warmup 60s --duration 10m \
  --sandbox-metrics --metrics-interval-sec 2 \
  --no-observability-per-vm \
  --output-dir benchmark/agent_replay/report/runs/osworld-pmem-n4
```

对 `ublk` 使用相同参数和独立输出目录，建议测试 `N=1,2,4,8`，每组至少重复三次并交替执行顺序。不要在测量时使用 `--drop-caches-every`。

主要比较固定窗口内的：

- `MemTotal - MemFree`：包含 page cache 的宿主机实际占用；
- `MemTotal - MemAvailable`：不可直接回收部分的近似值；
- guest `mem_used/mem_cache`；
- 随 N 增长的每沙箱边际内存，而不只是单个峰值。

当前 suite 的 per-VM 监控只识别 Firecracker，因此上面的最小流程使用 `--no-observability-per-vm`。若要分析 QEMU PSS 和共享页，需要先扩展 `benchmark/agent_replay/observability/spotbox_monitor.py`，从 `build/state/sandboxes/<id>/` 的 PID 文件采集 QEMU 和 ublk COW 进程。

不要仅凭 QEMU RSS 或宿主机 `Cached` 判断收益：共享页会重复计入各 QEMU 的 RSS，而 DAX 将缓存移到宿主机后，宿主机 `Cached` 反而可能升高。

## 开发工具

- **回归测试统一入口**：`make smoke`（免 root 快集：pmem-vmemmap / erofs-ishare / erofs-daxfs-share / daxfs-share / daxfs-backing-pmem）与 `make smoke-all`（追加 root 集：daxfs-split-rootfs / product-cow-isolation / product-agent，非 root 调用时对 root 集自动 `sudo -n -E` 重跑）。底层是 `python3 -m lab test`：`--list` 自描述，单套 `python3 -m lab test <name> -- --keep` 保留失败现场（`SMOKE_KEEP=1`），每套日志落在 `build/selftest/last/<suite>.log`，判定只看退出码（约定 `0`=通过、`97`=前置缺失跳过并打印 HINT、其余=失败），不做任何输出解析。osworld、pmem-shared、sdk-smoke 前置在仓库之外，列为 external 手工运行。
- **`lab`**（Python 包，仅标准库）：不经模板和快照直接起一台 guest，再通过 guest agent 执行命令、取文件——冒烟与基准的统一 harness。`python3 -m lab up --name t --pmem 镜像:ro --disk 磁盘.raw --append 'aenv_root=ublk'`，然后 `python3 -m lab exec t -- md5sum /file`、`python3 -m lab get t /out/result.json .`、`python3 -m lab console t`、`python3 -m lab down t`；Python 测试里 `from lab.vm import Vm`。
- `dev/osworld-smoke.py <suite目录> <OSWorld镜像>`：OSWorld 单/多轨迹回放、guest/host/pagecache 采样、HTML 报告与 summary；`--stage check|build|mock|replay|bench|ab|report|all` 支持分阶段执行，`--mode {pmem,ublk,daxfs}` 选择 rootfs 模式，结果按 `<输出根目录>/<mode>/` 隔离；`ab` 默认跑 ublk/pmem 同参数多沙箱 A/B，加 `--ab-modes pmem,daxfs` 可对比 pmem 与 daxfs（`--backing-pmem`）并输出内存节省对比图；`ab` 会校验并复用配置匹配且未旧于当前内核/QEMU 的模板（支持先单模式 `--stage replay` 冒烟再直接跑 `ab`），`--force` 仅重跑 bench，`--rebuild` 强制重建模板，详见脚本头部说明和 `docs/osworld-single-trace.md`。注意 OSWorld 轨迹全是 GUI 桌面操作，且 TCG 下 daxfs 冷启动 GNOME 超过镜像内 `start-desktop.sh` 写死的 40 s 等待上限会导致 `osworld-desktop.service` 重启循环，桌面性能对比建议在 KVM 上进行。
- `make rebuild-templates`（`scripts/rebuild-templates.sh`）：内核或 QEMU 变更后重建过期模板——每个模板的 `meta.json` 记录着自己完整的构建 argv（`asdax template build` 自动写入），重建即原参数重放；`--check` 只查快照新鲜度，`--all` 全量，需要 root。
- `scripts/kernel-ab.sh`：生成 A/B 基线内核——移除某个补丁（`scripts/kernel-ab.sh 0005`）或换用另一个 git ref 的 `kernel/daxfs/`（`scripts/kernel-ab.sh daxfs:<ref>`）来构建，基线落 `build/ab/<slug>/Image`，随后自动还原规范内核。
- `dev/sdk-smoke.py`：E2B SDK 端到端冒烟。
- `dev/tools/coredump_peek.py`：aarch64 guest coredump 摘要工具。
- `plans/handoffs/`：历史调查和交接记录，其中旧 `blk` 名称对应当前 `ublk` 模式，命令应以本 README 和当前 `--help` 为准。
