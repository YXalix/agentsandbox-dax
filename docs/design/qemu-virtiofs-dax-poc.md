# QEMU + ublk COW + ext4/overlayfs 沙箱

> 当前实现：ublk/pmem 使用共享 buffered ublk + `MAP_PRIVATE` 内存 COW；virtiofs 使用每沙箱 direct-I/O ublk COW + 共享 mmap。rootfs 使用 ext4/erofs lower 和每沙箱 ext4 upper，在 guest 内组成 overlayfs。
> 验证环境：aarch64、TCG、QEMU 11.1.4、Linux 7.3.8、E2B SDK 2.46.0。KVM 仍需在目标机器重新构建模板并验证。

## 1. 架构

模板都由 `memory.raw + snapshot.vmstate + rootfs.ext4` 组成，迁移流不包含整份 RAM。内存恢复根据 rootfs 通道分为两条路径：

```text
ublk/pmem:  memory.raw → server 共享 buffered ublk 池 → 每 VM MAP_PRIVATE
dax/nodax:  memory.raw → 每沙箱 direct-I/O COW ublk → QEMU share=on
```

rootfs 分为两种：

1. **dax / nodax**：宿主机挂载 lower 后经 virtiofsd 暴露给 guest；dax 使用 `dax=always`。lower 为 ext4 时宿主机以 `rw,noatime` 挂载，DAX `setupmapping` 统一使用 `O_RDWR`，QEMU 建立 `PROT_READ|PROT_WRITE + MAP_SHARED` VMA 和可写 memslot，不需要私有 COW 或跳过缓存维护指令。lower 为 erofs 时宿主机只能 `ro` 挂载：virtiofsd 打开文件失败于 `EROFS` 时回退 `O_RDONLY`，映射随之变为只读——TCG 无影响，KVM 下由 QEMU 补丁 0004（对只读 virtio shmem 映射上的 DC CVAU NISV 退出跳过注入）兜底。每沙箱 upper 是一个 direct-I/O ublk，对应 guest `/dev/vda`。
2. **ublk**：server 按同一模板的 lower 镜像（ext4 或 erofs，guest 内按 `aenv_lower=` 选择文件系统类型以只读挂载）按需创建一个共享 direct-I/O ublk，对应 guest `/dev/vda`；每沙箱 upper 是另一个 direct-I/O ublk，对应 `/dev/vdb`。
3. **pmem**：同模板的 erofs lower 由所有 QEMU 以只读共享映射作为 virtio-pmem；每沙箱 upper 可使用 virtio-blk，或用私有可写文件建立第二个 virtio-pmem。

guest 启动时挂载：

```text
dax / nodax:  virtiofs ext4 lower + /dev/vda ext4 upper
ublk:         /dev/vda ext4 lower + /dev/vdb ext4 upper
pmem:         /dev/pmem0 erofs lower + virtio-blk 或 /dev/pmem1 ext4 upper
              → overlayfs → pivot_root → envd / 镜像 init
```

## 2. 模板内存 COW

模板 VM 使用 `memory-backend-file,mem-path=memory.raw,share=on`。guest 停在 rootfs 挂载之前后：

1. QMP `stop`；
2. 打开 `x-ignore-shared`；
3. `migrate file:snapshot.vmstate`，只写设备状态，RAM 保留在 `memory.raw`；
4. 关闭模板 VM 并同步 `memory.raw`。

ublk 和 pmem 模板只保存 `memory.raw`。server 在第一台沙箱启动时为它创建共享 buffered loop ublk，并按 backing 文件与 I/O 模式复用设备。每个沙箱 QEMU 使用 `readonly=on,share=off,rom=off` 映射同一个 `/dev/ublkbN`：读取命中同一个块设备 page cache，写入由内核转成该 VM 的匿名私有页，不创建 `memory-cow.raw` 或沙箱私有内存设备。最后一台沙箱退出后共享设备由池回收。pmem 没有 vhost-user DMA，因此与 ublk 一样可以使用 `MAP_PRIVATE`。

virtiofsd 的 vhost-user DMA 要求共享 guest RAM，不能使用 `MAP_PRIVATE`。因此 dax/nodax 每沙箱创建稀疏的 `memory-cow.raw`，由集中式 `asdax-ublk-daemon` 暴露为 ublk。origin 和 cow 都以 `O_DIRECT` 打开，QEMU 使用 `share=on` 映射。写入只进入自己的 cow 文件，销毁后 cow 和设备一起删除。

所有沙箱恢复都设置 `x-ignore-shared`，因此不重复接收整份 RAM。

COW target 复用 AgentENV 的 ublk 控制、队列、io_uring 和 buffer 实现，raw COW 算法来自同项目历史 `BasicCowTarget`，位于 `crates/asdax-ublk`。所需实现已内置于 `crates/storage-util` 和 `crates/uvm-ublk`，来源为 AgentENV 提交 `92e094ba170f79eb87ded87e52a88c93ad99751f`；ublk crate 保留 COW、LoopTarget 和集中 daemon 所需核心模块，不引入 OverlayBD，构建不依赖其他 checkout。

## 3. direct-I/O 边界

- ext4 的纯 ublk lower、每沙箱 ext4 upper：集中 daemon 的 LoopTarget，默认 direct-I/O。
- ublk/pmem 的共享内存设备使用 buffered I/O，以同一个块设备 page cache 服务所有私有映射。
- dax/nodax 的内存 origin 和 cow：`BasicCowTarget` 强制 `O_DIRECT`。
- QEMU virtio-blk：`cache=none`。
- virtiofs/DAX lower 仍按 DAX 的设计使用宿主机文件页缓存。

direct-I/O 参数避免在指定 backing 文件路径上形成额外缓存副本，但不等价于“宿主机完全没有 page cache”：ublk/pmem 的私有映射和 dax/nodax 的共享映射都会使用块设备 inode 的缓存；ublk/pmem 的 buffered loop backing 也由内核缓存。

## 4. 模板和沙箱布局

```text
build/state/templates/<name>/
  meta.json             机器配置、模式、upper 容量、共享 rootfs/内存设备 ID
  memory.raw            模板 RAM
  snapshot.vmstate      不含整份 RAM 的 QEMU 设备状态
  rootfs.ext4           共享 lower（--lower ext4，默认）
  rootfs.erofs          共享 lower（--lower erofs）
  lower/                dax/nodax 的宿主机 lower 挂载点（ext4 rw,noatime / erofs ro）

build/state/sandboxes/<id>/
  memory-cow.raw        dax/nodax 稀疏的私有内存 upper；ublk/pmem 不创建
  memory-ublk.id
  upper.ext4            私有可写文件系统
  upper-ublk.id
  console.log qemu.log vfsd.log
  runtime -> /tmp/asdax/<uuid>  # qmp.sock、gate.sock、vfsd.sock 的实际目录
```

socket 使用 `/tmp/asdax` 下的短路径，避免长 checkout 触发 `SUN_LEN`；可用 `ASDAX_RUNTIME_DIR` 覆盖。运行目录随 VM 销毁删除，服务重启时按 `runtime` 链接清理遗留目录。

ublk/pmem 的共享 lower/内存设备由 server 池在最后一个引用退出时释放，virtiofs 的模板 ext4 挂载在模板重建时释放。所有 loop/COW 设备由单个 `asdax-ublk-daemon` 按 STOP_DEV、等待 queue worker、关闭 ublkc/ring、DEL_DEV 的顺序销毁；服务重启会按沙箱目录中的设备 ID 清理遗留对象，并按模板 backing 路径清理共享池遗留的 loop 设备。

旧的宿主机 overlayfs 模板与新 guest overlayfs 布局不兼容，需要用 `--force` 重建。

## 5. 构建

```bash
make artifacts
```

相关目标：

- `make ublk-daemon`：构建 `build/bin/asdax-ublk-daemon`。
- `make erofs`：构建 `build/bin/mkfs.erofs`；`make regctl`：下载 pinned 的 `build/bin/regctl`（OCI registry 客户端，版本同 AgentENV setup 依赖清单）。
- 模板 lower 有两种格式：`--lower ext4`（默认）用系统 `mke2fs -d` 生成稀疏镜像；`--lower erofs` 用 `mkfs.erofs` 生成只读镜像。guest 内核两者都支持（`CONFIG_EXT4_FS=y`、`CONFIG_EROFS_FS=y`，均含 xattr/ACL）。
- guest 内核启用 `CONFIG_EXT4_FS=y` 和 xattr/ACL；guest 看到的是 virtio-blk，不需要在 guest 内启用 ublk。

宿主机需要 `ublk_drv`、ext4 挂载能力和 root 权限。

创建模板：

```bash
asdax template build (--image <镜像引用> | --rootfs <目录>) --name <模板名> \
  [--mode dax|nodax|ublk] [--lower ext4|erofs] [--accel tcg|kvm] [--window 2G] \
  [--memory 1G] [--smp 2] [--disk 20G] [--env K=V] [--force]

`--image` 不经过 Docker：`regctl` 直接拉取本机平台的 manifest 与层 blob（认证沿用 docker 凭据配置），逐层应用（OCI whiteout 物化为真实删除），再按 `--lower` 做成 lower。镜像按 manifest digest 缓存于 `build/state/cache/`（lower 图像与 OCI layout 分开存放），同镜像同格式重建直接硬链接缓存结果。
```

nodax + TCG 仍在构建时拒绝；nodax 用 KVM 做对照。快照与加速器绑定，KVM 机器不能用 TCG 模板。

## 6. 关键实现

- `crates/asdax/src/ublk.rs`：loop/COW 设备创建、等待、删除和异常清理。
- `crates/asdax/src/qemu.rs`：私有/共享文件内存后端、两种 rootfs 设备拓扑、`x-ignore-shared` 快照恢复。
- `crates/asdax/src/template.rs`：ext4、共享 lower、模板 RAM 和设备状态制作。
- `crates/asdax/src/sandbox.rs`：共享内存设备复用或每沙箱内存 COW、ext4 upper 和生命周期。
- `tools-image/init`：guest 内 ext4/ext4/overlayfs 挂载与 pivot_root。
- `crates/asdax-ublk`：direct-I/O raw COW target 和独立 ublk 服务进程。

virtiofsd 不使用 `--readonly` 包装层：该层没有实现 DAX `setupmapping`，会导致 guest exec 返回 `ENOSYS`。`setupmapping` 打开的宿主 fd 始终为 `O_RDWR`，但 guest 的 lower 挂载和页表权限仍为只读，普通写入进入每沙箱 upper。宿主机可写 lower 意味着该模型只适用于可信沙箱技术验证，不能作为不可信租户的隔离边界。

## 7. 已验证

- COW target 随机读写单元测试，真实 `/dev/ublkbN` direct-I/O 读写和 origin 隔离。
- `test-ublk`：ext4 lower 下 release 形态的 SDK 创建、前后台命令、文件读写、分页、TTL、kill、无残留通过；创建 0.604 s，首命令 0.130 s。
- `test-dax`：同一组 SDK 测试通过；创建 0.736 s，首命令 0.124 s。
- 两个并发 DAX 沙箱的 QEMU 对同一 BusyBox inode 均使用 `rw-s`：每个 `Rss=832 KiB`、`Pss=416 KiB`、`Shared=832 KiB`、`Private=0 KiB`，确认同一份宿主 page cache 被共享，没有私有 COW。
- 两个纯 ublk 沙箱同时使用同一个 `/dev/ublkb1`，QEMU 均为 `share=off,readonly=on,rom=off`，没有 `memory-cow.raw`；模板 origin 与沙箱写入隔离。
- 两种模式的 guest 根均为 overlayfs；第二个沙箱看不到第一个沙箱的写入。
- 多沙箱运行后 `memory.raw` 和 `rootfs.ext4` 哈希不变；dax/nodax 内存 cow 文件保持稀疏。
- 磁盘 loop target 显示 `direct_io:1`，纯 ublk 内存 loop 显示 `direct_io:0`；最后一个沙箱销毁后共享设备由 server 池回收。

以上延迟仅为本机 TCG 功能回归数据，不能作为 KVM 性能结论。

复现命令：

```bash
cargo test -p asdax-ublk --locked
asdax template build --rootfs build/testroot --name test-ublk --mode ublk --disk 1G --force
asdax template build --rootfs build/testroot --name test-dax --mode dax --disk 1G --force
asdax serve --listen 127.0.0.1:8001 --port-range 22000-22100
ASDAX_API_URL=http://127.0.0.1:8001 uv run --with e2b==2.46.0 python3 dev/sdk-smoke.py test-ublk
ASDAX_API_URL=http://127.0.0.1:8001 uv run --with e2b==2.46.0 python3 dev/sdk-smoke.py test-dax
```

## 8. 限制

- upper 和 dax/nodax 内存 cow 是临时数据，沙箱销毁即删除；ublk 的私有匿名页随 QEMU 退出释放。尚未实现沙箱暂停后持久化或再次发布模板。
- 模板 backing、server 本地共享设备池和宿主机 ext4 挂载是节点本地资源，跨节点发布/引用计数不属于当前实现。
- 镜像自己的 systemd 类 init 仍可能不适用于最小 VM，优先使用 alpine 等小型镜像。
- envd 仍以 `-isnotfc` 启动，不等同于完整 AgentENV 的内存/CPU 管理能力。
- 多队列 COW、性能调优、KVM 数字和跨节点部署仍需后续工作。

参考资料：

- [QEMU VM templating](https://www.qemu.org/docs/master/system/vm-templating.html)
- [QEMU migration CPR / x-ignore-shared](https://www.qemu.org/docs/master/devel/migration/CPR.html)
- [Linux ublk 文档](https://docs.kernel.org/block/ublk.html)
- [virtiofs 文档](https://docs.kernel.org/filesystems/virtiofs.html)
