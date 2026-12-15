# agentsandbox-dax

`agentsandbox-dax` 是一个用于验证沙箱内存与文件页共享收益的独立 Rust 项目。它使用 QEMU、ublk、ext4、overlayfs 和 virtiofs DAX，提供兼容 E2B SDK 2.46.0 的沙箱创建、命令执行和销毁接口，命令行工具名为 `asdax`。

当前目标是验证：多个沙箱从同一个模板恢复时，virtiofs DAX 能否通过共享宿主机 page cache，减少各 guest 重复保存 rootfs、可执行文件和动态库页面所产生的内存开销。

详细设计见 [QEMU + ublk COW + ext4/overlayfs 沙箱](docs/design/qemu-virtiofs-dax-poc.md)。

## 工作模式

| 模式 | rootfs lower | 模板内存 | 用途 |
| --- | --- | --- | --- |
| `ublk` | 每沙箱一个 COW ublk 设备（稀疏 `rootfs-cow.raw`）叠加在模板共享的 `rootfs.ext4` 上，guest 直接 rw 挂载、无 overlayfs | server 共享 buffered ublk，各 QEMU 使用 `MAP_PRIVATE` | 纯块设备对照组 |
| `dax` | 宿主机可写挂载 ext4，经 virtiofs DAX 暴露给 guest 的只读 lower | 每沙箱 direct-I/O ublk COW，QEMU 共享映射 | 验证宿主机文件 page cache 跨 guest 共享 |
| `nodax` | 与 `dax` 相同，但不启用 DAX | 与 `dax` 相同 | virtiofs 无 DAX 对照组；仅支持 KVM |
| `pmem` | 同模板共享的 `rootfs.erofs` 文件，经 virtio-pmem 暴露给 guest（`dax=always` 挂载） | 与 `ublk` 相同：server 共享 buffered ublk，各 QEMU 使用 `MAP_PRIVATE` | 不经 FUSE/virtiofsd 的宿主机 page cache 跨 guest 共享 |

除 `ublk` 外的模式都在 guest 内用每沙箱 ext4 upper 组成 overlayfs，沙箱写入互不影响，销毁后 upper 被删除。`ublk` 模式是单层 rootfs（AgentENV 风格）：COW 在宿主机块设备层完成，guest 直接读写挂载唯一的一块 virtio-blk。`dax/nodax` 的宿主机 ext4 lower 使用 `rw,noatime` 挂载，仅用于让 DAX `setupmapping` 能以 `O_RDWR` 打开文件并建立可写共享 memslot；guest 中的 lower 仍为只读。这个权限模型面向可信沙箱验证，不适用于需要防止 guest 或 virtiofsd 篡改共享 lower 的不可信租户。

`pmem` 模式必须 `--lower erofs`：`mkfs.erofs` 使用 `-Enoinline_data` 关闭尾块内联（`FLAT_INLINE` inode 在 guest 内没有 `S_DAX`，会让大文件退回 guest page cache），模板的 `rootfs.erofs` 在构建时补齐到 128 MiB 边界并记录大小（`backing_size`，同时满足 QEMU pmem 2 MiB 映射与 guest 共享 FS-DAX vmemmap 的 `MIN_MEMORY_BLOCK_SIZE` 对齐要求），每台沙箱的 QEMU 以 `memory-backend-file share=on,readonly=on` 直接映射同一个镜像文件作为 virtio-pmem 设备；guest 把 `/dev/pmem0` 以 `erofs -o ro,dax=always` 挂到 overlayfs 下面。FS-DAX 读取直接落在 QEMU 映射的宿主机 page cache 页上，因此同一模板的 N 台沙箱只付一份文件页，也不需要 virtiofsd。`dev/pmem-shared-smoke.sh [名字]` 用两台沙箱验证这一点：fincore 显示镜像只驻留一份、两台 QEMU 的 pagemap 在 pmem 后端 VMA 上解析出相同 PFN、guest `Cached` 读取前后保持不变。

`pmem` 模式加 `--upper-pmem` 时，每台沙箱的可写 upper 也放进自己的第二块 virtio-pmem（`share=on,readonly=off` 的私有文件，尺寸按 128 MiB 对齐 `--disk`）：guest 把 `/dev/pmem1` 以 `ext4 -o rw,dax=always` 挂为 overlay upper，overlay 写入同样直接落在文件页上，全程没有 virtio-blk。恢复后的 virtio-pmem flush 依赖 `patches/qemu/0005`（上游 virtio-pmem 没有注册 vmstate，快照恢复后第一次 flush 会因 vring 序号失配而 EIO）。

`ublk` 和 `pmem` 都通过 server 的共享内存设备池共享模板 RAM 的宿主 page cache：各 QEMU 以 `MAP_PRIVATE` 映射同一个 buffered loop 块设备，写入后才产生各 VM 的私有匿名页。内存设备按 backing 文件和 I/O 模式复用，最后一个沙箱退出时回收；模板本身不再持久占用 ublk。`pmem` 相对 `ublk` 的内存差异因此可归到 rootfs 通道，不会再混入不同的 RAM COW 后端。`dax` 的主要增量收益是 rootfs 文件页共享，不能把两种模式的全部内存差异都解释为 virtiofsd 的收益。

### DAXFS 对照组（dev 层面）

`patches/kernel/0007` 把上游 [DAXFS](https://github.com/multikernel/daxfs)（commit 4831cfde，GPL-2.0）vendor 成内置文件系统（`CONFIG_DAXFS_FS`），它不经过 DAX 框架，直接 `memremap` 物理地址、地址写死在 on-media inode。`dev/daxfs-smoke.sh [erofs|daxfs]` 用与 `pmem` 模式相同的共享 virtio-pmem 通道做两 guest A/B：两台 guest 分别以 `erofs ro,dax=always` 和 `mount -t daxfs -o phys=...,size=...`（物理地址取自 `/sys/bus/nd/devices/namespace0.0/{resource,size}`）挂载同一份镜像，验证读正确性、host `fincore` 单份驻留和跨 guest 页共享（pagemap 被内核清零时退回 smaps 驻留 + MAP_SHARED 语义）。结论速览：read() 路径两者都不占 per-guest page cache；DAXFS static 模式的 base 页 mmap fault 走 per-guest page cache（其合作式共享 pcache 需要 split 模式镜像），EROFS FS-DAX 则连 mmap fault 都直接落 pmem 页、guest RAM 只付少量 vmemmap 元数据。

## 当前能力与限制

- 支持从 Docker 镜像或已有 rootfs 目录构建模板。
- 模板由 `memory.raw`、`snapshot.vmstate` 和 `rootfs.ext4` 组成，恢复快照时不重复传输整份 RAM。
- 支持 E2B SDK 创建、列表、查询、命令与文件接口、超时、kill，以及 envd 反向代理。
- `asdax sandbox` 不依赖 SDK，通过运行中的服务创建、列表、查询、设置超时和删除沙箱。
- `asdax template delete` 删除模板并清理遗留的 ublk 设备和 ext4 挂载；模板仍被沙箱进程使用时拒绝删除。运行中的共享设备由 server 池管理。
- 服务端未实现 `POST /sandboxes/{id}/connect`，SDK 的 `Sandbox.connect` 无法接入已有沙箱，包括 `asdax sandbox create` 创建的。
- 仅支持 continuous 生命周期，尚未实现 pause/resume 和暂停后的持久化。
- 当前构建目标为 aarch64；TCG 可做功能验证，性能测试需要 `/dev/kvm` 和 `--accel kvm`，且模板必须按实际加速器重新构建。
- `nodax + TCG` 会在模板构建时直接报错。
- envd 使用 `-isnotfc` 启动，不使用 Firecracker MMDS，同时不启用 AgentENV 的内存限制、OOM watcher 和 CPU manager。
- OSWorld 等大型桌面镜像需要先验证镜像 init、桌面和输入环境；小型 BusyBox 镜像不能证明这些镜像已经兼容。

## 环境要求

- Linux aarch64，root 权限。
- 支持 edition 2024 的 Rust 工具链和 Cargo。
- 宿主机加载 `ublk_drv` 并支持 ext4 挂载。asdax 使用仓库内置的集中式 `asdax-ublk-daemon` 管理 loop/COW 设备，不再依赖每设备一个外部 ublksrv daemon。
- 模板构建需要系统 `mke2fs`、`du`、`tar`、`gzip` 与 `zstd`，以及仓库内的 `build/bin/mkfs.erofs`（`make erofs`）和 `build/bin/regctl`（`make regctl`）；构建 QEMU、内核和 initramfs 需要相应的基础编译工具。
- 构建 envd 需要 Go；`2026.22` 源码声明 Go 1.26.3，其他 Go 版本可通过 `GOTOOLCHAIN=auto` 自动获取对应工具链。
- 使用 `--image` 构建模板不需要 Docker：`regctl` 直接从 registry 拉取 OCI blob（认证沿用 docker 的凭据配置）；使用 `--rootfs` 时不需要网络。
- Rust 构建所需的源码均在本仓库内，不依赖相邻目录。`crates/storage-util` 和 `crates/uvm-ublk` 内置自 AgentENV 提交 `92e094ba170f79eb87ded87e52a88c93ad99751f`，仅保留 COW 所需模块；MIT 许可证随各 crate 附带。

## 构建

```bash
make artifacts
make release
```

主要产物：

```text
target/release/asdax
build/bin/asdax-ublk-daemon
build/bin/qemu-system-aarch64
build/bin/virtiofsd
build/bin/envd
build/kernel/Image
build/initramfs.cpio.gz
```

QEMU 和内核构建脚本还会为 clangd 生成编译数据库，并复制到各自的源码根目录：

```text
build/qemu-11.1.4/compile_commands.json
build/linux-7.3.8/compile_commands.json
```

修改构建配置后重新运行对应脚本即可刷新。文件名采用 clangd 标准的 `compile_commands.json`（复数）。

常用检查：

```bash
make check-workspace
make test-workspace
make fmt-check
```

## 快速开始

快速开始以 `pmem` + `--upper-pmem` 方案为例（host 两块 virtio-pmem：共享 erofs-DAX lower 在 pmem0、每沙箱 ext4-DAX upper 在 pmem1，guest 内 overlay 组合，无 virtio-blk）。要对比其他模式，把示例命令里的 `--mode`/`--lower`/`--upper-pmem` 换成工作模式表中的对应组合即可，例如 `--mode ublk` 或 `--mode dax --window 2G`。

### 1. 构建 BusyBox 测试模板

```bash
dev/mk-testroot.sh

target/release/asdax template build \
  --rootfs build/testroot --name test-pmem-up \
  --mode pmem --lower erofs --upper-pmem \
  --memory 1G --smp 2 --disk 2G

target/release/asdax template list
```

以上默认使用 TCG。到 KVM 机器上测试时添加 `--accel kvm`，不要复用 TCG 模板快照。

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

`sandbox` 子命令访问 `--api-url` 指向的运行中的服务（默认 `http://127.0.0.1:8000`，也可用 `ASDAX_API_URL`），接口与 E2B SDK 相同。`create` 只在标准输出打印沙箱 ID，便于脚本使用：

```bash
id=$(target/release/asdax sandbox create test-pmem-up)
target/release/asdax sandbox delete "$id"
```

这组命令只管理生命周期。SDK 只能对 `Sandbox.create` 返回的实例执行命令，`Sandbox.connect` 尚不可用；要对 CLI 创建的沙箱执行命令或读写文件，直接向服务发送带 `E2b-Sandbox-Id: <sandbox-id>` 请求头的 envd 请求。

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

两点前提：恢复后的 virtio-pmem flush 依赖 `patches/qemu/0005`（改 QEMU 后模板必须 `--force` 重建）；以上是 TCG 功能验证，内存与速度对比需在 KVM 机器上按 `--accel kvm` 重建模板复测。

### 排查创建卡住

服务端会立即记录 `sandbox ... creating`，并在 `RUST_LOG=debug` 下记录 devices、virtiofsd、QMP、snapshot 和 envd 各阶段。创建超过 180 秒会返回错误并清理资源，不再无限等待：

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

### 排查 KVM DAX 外部中止

如果 `console.log` 在 `dcache_clean_pou`、`fuse_dax_fault` 或 `dax_copy_to_iter` 中报告 `synchronous external abort`，说明 guest 正在执行 virtiofs DAX 窗口里的文件。`__sync_icache_dcache()` 对 ZONE_DEVICE folio 调用 `folio_address()` 得到的是线性映射别名，对它做 cache maintenance 会让 guest 在 stage 2 触发外部中止。`patches/kernel/0001-arm64-skip-icache-sync-for-zone-device.patch` 让 arm64 跳过 ZONE_DEVICE folio 的 icache 同步；DAX provider 自己负责这类页的一致性。

修复涉及 guest 内核，必须重建内核、virtiofsd 和模板（快照绑定内核与 QEMU 参数，旧快照不能复用）：

```bash
make kernel release virtiofsd initramfs
target/release/asdax template build \
  --rootfs build/testroot --name test-dax --mode dax \
  --accel kvm --window 2G --memory 1G --smp 2 --disk 1G --force
```

同时确认 `build/bin/virtiofsd` 与当前源码一致。lower 为 ext4（rw 挂载）时，virtiofsd 对 DAX `setupmapping` 使用 `O_RDWR`，QEMU 据此建立 `PROT_READ|PROT_WRITE + MAP_SHARED` 的 VMA 和可写 memslot；lower 为 erofs（ro 挂载）时 virtiofsd 回退 `O_RDONLY`，映射为只读，KVM 下由 QEMU 补丁 `0004`（对只读 virtio shmem 映射上的 DC CVAU NISV 退出跳过注入）兜底。guest 自己的只读页表和 overlayfs 写隔离不变。QEMU 补丁仍会在回复 `SHMEM_MAP` 前提交 MemoryRegion，并避免 vhost memtable 更新造成 backend 死锁。

旧的 EROFS 模板必须重建，TCG 快照也不能直接用于 KVM。并发 SDK 冒烟已确认同一文件的 QEMU 映射为 `rw-s`；真实 ARM64 KVM 上 `test-dax` 的创建、命令、文件、TTL 与销毁均已通过。

### DAX invalidate refcount 告警

如果 guest 在 `fuse_open` 路径打印 `WARNING: fs/dax.c:452 at dax_disassociate_entry`，这是 DAX 页引用计数改造（`fs/dax: properly refcount fs dax pages`）的已知排序问题：`invalidate_inode_pages2_range()` 先失效 DAX entry、之后才 unmap PTE，而失效最后一个关联会拆分/释放 folio。FUSE 打开文件时默认调用 `invalidate_inode_pages2()`，overlayfs 的 `backing_file_open()` 因此会在文件仍被执行映射时触发它。PTE 场景只是误报，PMD DAX folio 场景还可能破坏原 tail page 元数据。

`patches/kernel/0002-mm-truncate-unmap-dax-entries-before-invalidating.patch` 是上游修复（Zi Yan, `mm/truncate: unmap DAX entries before invalidating them`）：先 unmap DAX 范围，再失效 entry；若仍有并发引用则跳过并返回 `-EBUSY`，交由调用方重试。

### FS-DAX pmem 共享 vmemmap（上游系列 1157080）

`patches/kernel/0003` 到 `0006` 是上游系列 “mm: Reduce struct page overhead for FS-DAX pmem”（Muchun Song, [patchwork 1157080](https://patchwork.kernel.org/series/1157080/)），面向 `VIRTIO_PMEM + FS_DAX` 的 pmem 设备：注册时把整段 vmemmap 映到一页共享只读元数据（`0005`，含把 `ARCH_WANT_OPTIMIZE_HUGETLB_VMEMMAP` 改名为 `ARCH_SUPPORTS_VMEMMAP_REMAP` 的 `0003`），DAX 缺页时再把命中的元数据页物化成私有可写副本（`0006`），`0004` 则避免干净页上无意义的 PG_hwpoison 原子清位。struct page 开销因此从“整个 pmem 设备”变为“实际缺页的工作集”。

对 7.3.8 的适配点：arm64 原本没有 vmemmap 运行时 remap 的 opt-in，`0003` 额外让 arm64 select `ARCH_SUPPORTS_VMEMMAP_REMAP`（否则共享模式在 guest 上静默不生效）；`pmem_attach_disk()` 的 nd_pfn 命名空间分支也打开 `PGMAP_VMEMMAP_OPTIMIZATION`（virtio-pmem 走的就是这条路径）。副作用是 arm64 的 HugeTLB vmemmap 优化随同一依赖变为可用——沙箱 guest 不使用 hugetlbfs，仅编译可见。范围未按 memory block 对齐时自动回退到经典模式。

验证需要 QEMU 侧有 virtio-pmem 设备：`patches/qemu/0003-arm-virt-select-virtio-pmem-supported.patch` 给 `virt` 机器补上 `VIRTIO_PMEM_SUPPORTED`（上游只有 i386/pc 选了它），否则 aarch64-softmmu 编不出 `virtio-pmem-pci`。改完跑 `make qemu` 重建。

用 `make pmem-smoke`（= `dev/pmem-smoke.sh`，TCG 即可）对比：guest 挂 2 GiB virtio-pmem，mkfs 后 `-o dax` 挂载 ext2（busybox 无 ext4 mkfs；内核 `EXT4_USE_FOR_EXT2` 让 ext4 驱动接管），先量注册后的 `MemFree`，再用 mmap 触发 256 MiB 的 DAX 缺页（块 IO 不走 fault 路径，不物化 vmemmap）。TCG 实测：共享内核注册后比经典内核多出约 32 MiB 空闲内存（等于 2 GiB pmem 的 struct page 全量 vmemmap），256 MiB 缺页时共享内核额外付出约 4 MiB 元数据物化加页表（缺页 64 MiB 时 dmesg 可见 256 次 `materialized`，物化粒度 256 KiB/页），基线为 0；两个内核的 256 MiB 读写 md5 一致，无内核告警。`MemFree` 净值会被并发回写/回收噪声抵消，做定量时建议配合 `dmesg` 物化计数。基线内核用 `dev/kernel-ab.sh 0006` 一键生成（存于 `build/ab/0006-*/Image`，随后自动还原规范内核）。收益取决于工作集稀疏程度：不缺页的部分不付 struct page 成本，每 guest 最多省 16 KiB/MiB × pmem 大小。

## 模板和运行状态

默认状态目录为 `build/state/`：

```text
build/state/templates/<name>/
  meta.json
  memory.raw
  snapshot.vmstate
  rootfs.ext4
  lower/                 # dax/nodax 的宿主机 ext4 rw,noatime 挂载点

build/state/sandboxes/<id>/
  memory-cow.raw         # dax/nodax 的稀疏私有内存 upper
  rootfs-cow.raw         # ublk 的稀疏私有 rootfs COW（--disk 容量已预留进模板 ext4）
  upper.ext4             # dax/nodax/pmem(非 --upper-pmem) 的可写 upper
  qemu.log
  vfsd.log
  console.log
  runtime -> /tmp/asdax/<uuid>
```

`qmp.sock`、`gate.sock` 和 `vfsd.sock` 位于 `runtime` 指向的短路径，不使用沙箱状态目录，因此 checkout 路径超过 Unix socket 的 `SUN_LEN` 限制也能启动。运行目录随 VM 销毁自动删除，服务重启时也会通过 `runtime` 链接清理陈旧目录。可用 `ASDAX_RUNTIME_DIR` 或全局 `--runtime-dir` 修改位置。

`asdax template delete <name>...` 先检查占用，再清理旧格式模板或 server 池遗留的 ublk 设备、卸载 `lower`，最后删除目录。ublk 模式的 rootfs 是每沙箱 COW 设备（内存设备由 server 池按需创建），最后一个沙箱退出时删除；server 重启也会按 backing 路径清理遗留设备。`meta.json` 无法读取的模板（例如中断的构建留下的）同样可以删除，但其中断前创建的设备可能残留，可用 `ublk list` 检查。有沙箱进程仍在使用模板时命令会拒绝执行并给出进程号，先删除这些沙箱：`asdax sandbox list --template <name>`。

可通过全局参数或对应 `ASDAX_*` 环境变量覆盖 QEMU、virtiofsd、内核、initramfs、ublk 和状态目录路径，详见：

```bash
target/release/asdax --help
target/release/asdax template build --help
```

## OSWorld 内存对比实验

配套轨迹回放项目位于：

```text
/root/openEuler/agent-workload-benchmark-suite
```

其中 `artifacts/osworld/traces/` 已包含 ARM64/x86 各 18 条轨迹，`image-map.json` 默认把全部轨迹绑定到同一个 `osworld` 模板。测试时应从同一个 OSWorld Docker 镜像分别构建 `osworld-ublk` 和 `osworld-dax`，再生成两份对应的 image map。

建议使用 suite 的 `developer bench --mode continuous`：它先把 N 个沙箱全部就位，再进入固定测量窗口，避免不同轨迹陆续结束导致实际并发数变化。基本形式为：

```bash
python -m benchmark.agent_replay.runner developer bench \
  --api-url http://127.0.0.1:8000 \
  --mode continuous \
  --base-count 4 --ratios 1 \
  --trajectory-dir artifacts/osworld/traces \
  --image-map /tmp/osworld-dax-map.json \
  --prewarm-concurrency 2 \
  --warmup 60s --duration 10m \
  --sandbox-metrics --metrics-interval-sec 2 \
  --no-observability-per-vm \
  --output-dir benchmark/agent_replay/report/runs/osworld-dax-n4
```

对 `ublk` 使用相同参数和独立输出目录，建议测试 `N=1,2,4,8`，每组至少重复三次并交替执行顺序。不要在测量时使用 `--drop-caches-every`。

主要比较固定窗口内的：

- `MemTotal - MemFree`：包含 page cache 的宿主机实际占用；
- `MemTotal - MemAvailable`：不可直接回收部分的近似值；
- guest `mem_used/mem_cache`；
- 随 N 增长的每沙箱边际内存，而不只是单个峰值。

当前 suite 的 per-VM 监控只识别 Firecracker，因此上面的最小流程使用 `--no-observability-per-vm`。若要分析 QEMU/virtiofsd PSS 和共享页，需要先扩展 `benchmark/agent_replay/observability/spotbox_monitor.py`，从 `build/state/sandboxes/<id>/` 的 PID 文件采集 QEMU、virtiofsd 和 ublk COW 进程。

不要仅凭 QEMU RSS 或宿主机 `Cached` 判断收益：共享页会重复计入各 QEMU 的 RSS，而 DAX 将缓存移到宿主机后，宿主机 `Cached` 反而可能升高。

## 开发工具

- `dev/osworld-smoke.py <suite目录> <OSWorld镜像>`：OSWorld 单/多轨迹回放、guest/host/pagecache 采样、HTML 报告与 summary；`--stage check|build|mock|replay|bench|ab|report|all` 支持分阶段执行，`--mode ublk` 使用单层 ext4 ublk rootfs，结果按 `<输出根目录>/<mode>/` 隔离；`ab` 自动跑 ublk/pmem 同参数多沙箱 A/B 并输出内存节省对比，详见脚本头部说明和 `docs/osworld-single-trace.md`。
- `dev/sdk-smoke.py`：E2B SDK 端到端冒烟。
- `dev/dax-smoke.sh`：不经过服务的 virtiofs DAX/nodax 启动验证。
- `dev/overlay-smoke.sh`：overlay 与写隔离验证。
- `dev/tcg-debug/`：TCG 问题诊断工具。
- `plans/handoffs/`：历史调查和交接记录，其中旧 `blk` 名称对应当前 `ublk` 模式，命令应以本 README 和当前 `--help` 为准。
