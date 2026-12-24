# 工作模式：内存模型与约束细节

三个模式（`ublk` / `pmem` / `daxfs`）的 rootfs 形态对照表在 README「工作模式」一节；本文记录各
模式共享与写隔离的机制细节。daxfs 的完整设计（双 pmem 拓扑、pcache 策略、内核机制）另见
[design/daxfs-mode.md](design/daxfs-mode.md)。

## 权限模型

除 `ublk` 外的模式都在 guest 内用每沙箱 ext4 upper 组成 overlayfs，沙箱写入互不影响，销毁后
upper 被删除；`ublk` 是单层 rootfs（AgentENV 风格），COW 在宿主机块设备层完成，guest 直接读写
挂载唯一的一块 virtio-blk。`pmem` 的共享 lower 由 QEMU 以 `readonly=on` 映射，guest 侧也只读
挂载；`--upper-pmem` 的可写 upper 则是每沙箱私有文件。这个权限模型面向可信沙箱验证。

## pmem 模式

`pmem` 模式 lower 固定为 `erofs`（`--lower` 缺省即 `erofs`）：`mkfs.erofs` 使用 `-Enoinline_data` 关闭尾块内联（`FLAT_INLINE`
inode 在 guest 内没有 `S_DAX`，会让大文件退回 guest page cache），模板的 `rootfs.erofs` 在构建
时补齐到 128 MiB 边界并记录大小（`backing_size`，同时满足 QEMU pmem 2 MiB 映射与 guest 共享
FS-DAX vmemmap 的 `MIN_MEMORY_BLOCK_SIZE` 对齐要求）。每台沙箱的 QEMU 以
`memory-backend-file share=on,readonly=on` 直接映射同一个镜像文件作为 virtio-pmem 设备；guest 把
`/dev/pmem0` 以 `erofs -o ro,dax=always` 挂到 overlayfs 下面。FS-DAX 读取直接落在 QEMU 映射的
宿主机 page cache 页上，因此同一模板的 N 台沙箱只付一份文件页。

加 `--upper-pmem` 时，每台沙箱的可写 upper 也放进自己的第二块 virtio-pmem（`share=on,
readonly=off` 的私有文件，尺寸按 128 MiB 对齐 `--disk`）：guest 把 `/dev/pmem1` 以
`ext4 -o rw,dax=always` 挂为 overlay upper，overlay 写入同样直接落在文件页上，全程没有
virtio-blk。恢复后的 virtio-pmem flush 依赖 `patches/qemu/0002`（上游 virtio-pmem 没有注册
vmstate，快照恢复后第一次 flush 会因 vring 序号失配而 EIO），详见
[kernel-patches.md](kernel-patches.md)。

`python3 -m lab test product-pmem-share`（runner 自动 sudo 到 root）用两台沙箱验证共享：两台 QEMU 在
`rootfs.erofs` pmem VMA 上解析出同一批 pagemap PFN、两边 md5 一致、`asdax.json` 角色正确且清理无残留。

## 模板 RAM 的共享

`ublk` 和 `pmem` 都通过 server 的共享内存设备池共享模板 RAM 的宿主 page cache：各 QEMU 以
`MAP_PRIVATE` 映射同一个 buffered loop 块设备，写入后才产生各 VM 的私有匿名页。内存设备按
backing 文件和 I/O 模式复用，最后一个沙箱退出时回收；模板本身不再持久占用 ublk。`pmem` 相对
`ublk` 的内存差异因此可归到 rootfs 通道，不会再混入不同的 RAM COW 后端。

## Firecracker 后端（`--vmm firecracker`）

三个模式都可以改用 Firecracker（`asdax template build --vmm firecracker --accel kvm`）启动与快照，
快照格式为 Firecracker 原生 `snapshot.vmstate` + `memory.raw`，与 QEMU 模板互不通用：

- **快照与内存共享**：模板 VM 在 gate 前 `PATCH /vm Paused` + `PUT /snapshot/create` 写出
  `memory.raw`；沙箱 `PUT /snapshot/load` 以 `mem_backend = File` 指向池化 buffered loop
  （`/dev/ublkbN`），Firecracker 对其建立 `MAP_PRIVATE` 映射（依赖 `patches/firecracker/0001`
  与上游已有的 `lseek`），宿主 page cache 跨沙箱共享语义与 QEMU 一致。
- **virtio-pmem**：通过 `PUT /pmem/pmem0|pmem1` 配置，恢复时用 `pmem_overrides` 重定向到各沙箱
  自己的 COW/upper/backing 路径。`patches/firecracker/0002` 让 pmem 落在 4 GiB 之后、128 MiB
  对齐的位置，兼容 39 位物理地址 CPU 并保持共享 vmemmap 生效。
- **网络**：Firecracker 无 slirp，每台 VM 在 `10.211.0.0/16` 中占一个 `/30` TAP（`asdax-<slot>`），
  宿主进程内 TCP 转发器把 `127.0.0.1:<port>` 转到 guest `<ip>:49983`（尽力而为配置 MASQUERADE
  供 guest 出网）。快照保留了模板 VM 的内核 `ip=` 地址，因此宿主在放行 vsock gate 时把本沙箱的
  `<guest_ip> <host_ip>` 传给 `/init`，由它在 pivot 前 `ip addr flush` + `add` + 替换默认路由。
- **vsock 与 gate**：Firecracker 只有一个串口，模板 gate 改用 `aenv_gate=vsock`（PID 1 运行
  `/agentenv/agent gate 1025` 监听 vsock，监听就绪后才打印 `AENV_TEMPLATE_READY`；恢复后宿主
  `CONNECT 1025` 发送 `go`）。沙箱 agent 走宿主 UDS `CONNECT 1024`，不能在读取应答前
  `shutdown(SHUT_WR)`（Firecracker 会把宿主 EOF 当作双向关闭），服务在转发完终止帧后即结束响应。
