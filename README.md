# agentsandbox-dax

`agentsandbox-dax` 是验证沙箱内存与文件页共享收益的独立 Rust 项目：用 QEMU 或 Firecracker
（`--vmm` 选择）、ublk、ext4、overlayfs、virtio-pmem 和 daxfs 提供兼容 E2B SDK 2.46.0 的沙箱创建、
命令执行和销毁接口，命令行工具名为 `asdax`。当前目标：验证多个沙箱从同一个模板恢复时，通过共享
宿主机 page cache（virtio-pmem FS-DAX 或 daxfs）减少各 guest 重复保存 rootfs、可执行文件和动态库
页面的内存开销。

深入文档（`docs/`）：各模式内存模型与约束 [docs/modes.md](docs/modes.md)；daxfs 设计与内核机制
[docs/design/daxfs-mode.md](docs/design/daxfs-mode.md)；内核/QEMU 补丁及补丁工作流
[docs/kernel-patches.md](docs/kernel-patches.md)；产品回归套件手册
[docs/verification-playbook.md](docs/verification-playbook.md)；SWE-bench 并发轨迹基准（执行效率 +
内存/CPU 消耗 + 论文风 HTML/SVG/PNG 报告）[docs/trace-bench.md](docs/trace-bench.md)；排查卡住
[docs/troubleshooting.md](docs/troubleshooting.md)。

## 工作模式

| 模式 | rootfs lower | 模板内存 | 用途 |
| --- | --- | --- | --- |
| `ublk` | 每沙箱一个 COW ublk 设备（稀疏 `rootfs-cow.raw`）叠加在模板共享的 `rootfs.ext4` 上，guest 直接 rw 挂载、无 overlayfs | server 共享 buffered ublk，各 QEMU 使用 `MAP_PRIVATE` | 纯块设备对照组 |
| `pmem` | 同模板共享的 `rootfs.erofs` 文件，经 virtio-pmem 暴露给 guest（`dax=always` 挂载） | 与 `ublk` 相同 | 宿主机 page cache 跨 guest 共享 |
| `daxfs` | daxfs split 镜像作完整 rootfs。默认：每沙箱拷贝 region，`backing.img` 经共享只读 ublk loop → 只读 virtio-blk。`--backing-pmem`：pmem0 **每沙箱 COW**（元数据+overlay+私有 pcache）、pmem1 **共享只读 loop**（base 数据） | 与 `ublk` 相同 | guest rootfs 的 daxfs split 镜像 |

除 `ublk` 外的模式都在 guest 内用每沙箱 ext4 upper 组成 overlayfs，沙箱写入互不影响，销毁后
upper 被删除；`ublk` 是单层 rootfs（COW 在宿主机块设备层完成）。`pmem` 与 `daxfs` 的
`--lower` 缺省为 `erofs`（`daxfs` 仅用它作 `mkdaxfs` 的中间输入层），QEMU 以 `share=on,readonly=on`
把同一镜像直接映射给每台沙箱——N 台沙箱只付一份文件页；
`--upper-pmem` 把可写 upper 也放进每沙箱私有 virtio-pmem。`ublk`/`pmem` 还共享模板 RAM 的宿主
page cache（各 QEMU `MAP_PRIVATE` 映射同一 buffered loop）。权限模型与 erofs `-Enoinline_data`/
128 MiB 对齐等约束、恢复后 pmem flush 对 `patches/qemu/0002` 的依赖，见 [docs/modes.md](docs/modes.md)。

`daxfs` 模式把 daxfs split 镜像直接作完整 rootfs：默认每沙箱拷贝 region（overlay/pcache 私有）、
`backing.img` 由 server 池以 direct-I/O 只读 loop 全沙箱共享；`--backing-pmem` 变体改用两块 ublk
后端 virtio-pmem（pmem0 每沙箱 COW、pmem1 共享只读直连，零 COW 读放大）。镜像构建、双 pmem
拓扑、pcache 不跨沙箱共享的原因、内核侧锁/哈希/回收机制，见
[docs/design/daxfs-mode.md](docs/design/daxfs-mode.md)。

## 当前能力与限制

- 支持从 Docker 镜像或 rootfs 目录构建模板（`memory.raw` + `snapshot.vmstate` + rootfs，恢复
  快照不重复传输整份 RAM）。
- 支持 E2B SDK 创建、列表、查询、命令与文件接口、超时、kill，以及 envd 反向代理；`asdax sandbox`
  不依赖 SDK 管理生命周期，`exec|pull|push` 经 guest agent 执行命令、拷入拷出文件（退出码透传）。
- `asdax template delete` 删除模板并清理遗留 ublk 设备（模板仍被沙箱使用时拒绝删除）。服务端未
  实现 `POST /sandboxes/{id}/connect`，SDK 的 `Sandbox.connect` 无法接入已有沙箱；仅支持
  continuous 生命周期，尚未实现 pause/resume。
- guest 架构默认跟随宿主（`ASDAX_GUEST_ARCH` 可覆盖）：x86_64 宿主只支持 `--accel kvm`，aarch64
  宿主（或 x86_64 上强制 aarch64 交叉构建）TCG 做功能验证、性能测试需要 KVM。模板必须按实际
  VMM、加速器与架构重建，`x86_64 + TCG` 在模板构建时直接报错。
- `--vmm firecracker`（仅 KVM）使用 Firecracker 原生快照与 vsock：每台沙箱分配独立 `/30` TAP
  （`10.211.0.0/16`）并由宿主进程内转发器提供 `127.0.0.1:<port>` 入口，无需 slirp；详见
  [docs/modes.md](docs/modes.md#firecracker-后端---vmm-firecracker)。
- envd 用 `-isnotfc` 启动，不用 Firecracker MMDS；OSWorld 等大型桌面镜像需先验证 init、桌面与
  输入环境，BusyBox 小镜像不能证明兼容性。

## 环境要求

- Linux aarch64 或 x86_64；运行沙箱需要 root 权限（仅构建 `make artifacts` 可用普通用户 +
  `fakeroot`）；宿主机加载 `ublk_drv`、有 `/dev/vhost-vsock`（guest agent 与 `lab` 都靠它）。
- 支持 edition 2024 的 Rust 工具链；构建 envd 需要 Go（缺失时脚本自动拉取免安装工具链）。
- 模板构建需要系统 `mke2fs`、`tar`、`gzip`、`zstd` 等，以及 `build/bin/mkfs.erofs`（`make
  erofs`）和 `build/bin/regctl`（`make regctl`）。
- ublk/io_uring 支撑代码内置于 `crates/asdax-ublk`（裁剪自 AgentENV 提交 `92e094b` 的
  `uvm-ublk`/`storage-util`，MIT 许可证见 `crates/asdax-ublk/LICENSE`）；Rust 源码均在本仓库内。

## 构建

```bash
make artifacts && make release
make check             # cargo check --workspace（另有 make test / fmt-check）
```

主要产物（名字跟随 guest 架构；`build/kernel/Image` 是当前架构的内核）：`target/release/asdax`、
`build/bin/asdax-ublk-daemon`、`build/bin/qemu-system-x86_64|aarch64`（`make qemu`）、
`build/bin/firecracker`（`make firecracker`，默认上游 v1.19.0 静态 musl 构建，补丁在
`patches/firecracker/`）、`build/bin/envd-amd64|arm64`、`build/bin/agent-amd64|arm64`
（guest agent，静态链接，打包进 initramfs）、`build/kernel/Image`、`build/initramfs.cpio.gz`、
`build/bin/mkdaxfs`（`make daxfs`，patched 上游 daxfs 工具树，与宿主内核版本无关）。

内核源码树 `build/linux-7.3.8` 由 tarball 叠加 `patches/kernel/` 构成；daxfs 文件系统本身是仓库内
真实源码 `kernel/daxfs/`：改 daxfs 直接改这里再 `make kernel`，不要改源码树里的 `fs/daxfs/` 副本
（构建时按内容比较覆盖回去）、也不要为它出补丁。构建脚本为 clangd 生成 `compile_commands.json`，
写进源码树 `.git/info/exclude`，不触发补丁重放、不被 `git clean` 删除。

## 快速开始

以 `pmem` + `--upper-pmem` 为例（共享 erofs-DAX lower + 每沙箱 ext4-DAX upper，guest 内 overlay
组合）。对比其他模式，把 `--mode`/`--lower`/`--upper-pmem` 换成工作模式表中的对应组合即可。

### 1. 构建 BusyBox 测试模板

```bash
scripts/mk-testroot.sh
target/release/asdax template build \
  --rootfs build/testroot --name test-pmem-up \
  --mode pmem --lower erofs --upper-pmem \
  --memory 1G --smp 2 --disk 2G
```

以上默认使用 QEMU + TCG（aarch64）。x86_64 宿主上 guest 即 x86_64，`--accel kvm` 是必需项；asdax
自动处理 pc 机型的 `-nodefaults`、PCI 槽位上移与串口 `ttyS0`/`ttyS1`。要改用 Firecracker microVM，
加 `--vmm firecracker --accel kvm` 即可（如 `--vmm firecracker --accel kvm --mode pmem --lower erofs
--upper-pmem`，三种模式均支持）。不要复用其他 VMM、TCG 或其他架构的快照。
从镜像构建时把 `--rootfs build/testroot` 换成例如 `--image alpine:3.20`：`regctl` 直接拉取并逐层
应用（含 OCI whiteout），按 `--lower` 做成只读 lower，镜像按 digest 缓存在 `build/state/cache/`。
不再需要的模板用 `asdax template delete <name>` 删除。

### 2. 启动服务并管理沙箱

```bash
target/release/asdax serve --listen 127.0.0.1:8000 --port-range 22000-22100
```

生命周期管理（`--api-url` 指向运行中的服务，默认 `http://127.0.0.1:8000`，也可用 `ASDAX_API_URL`，
接口与 E2B SDK 相同；`create` 只打印沙箱 ID，便于脚本使用）：

```bash
target/release/asdax sandbox create test-pmem-up --timeout 600 --env FOO=bar
target/release/asdax sandbox list [--template test-pmem-up]
target/release/asdax sandbox get <sandbox-id>
target/release/asdax sandbox timeout <sandbox-id> 600
target/release/asdax sandbox delete <sandbox-id>      # kill 是同一个命令
```

在沙箱里执行命令、传文件（guest agent，退出码透传，非终端 stdin 原样转给命令）：

```bash
target/release/asdax sandbox exec <sandbox-id> -- sh -c 'cat /etc/os-release'
echo hi | target/release/asdax sandbox exec <sandbox-id> -- cat
target/release/asdax sandbox exec <sandbox-id> --env K=v --cwd /tmp --timeout 30 -- ./bench
target/release/asdax sandbox push <sandbox-id> ./local-file /tmp/in-guest
target/release/asdax sandbox pull <sandbox-id> /tmp/out.json .
```

SDK 只能对 `Sandbox.create` 返回的实例执行命令（`Sandbox.connect` 尚不可用）；走 connect 协议需
直接向服务发带 `E2b-Sandbox-Id:` 头的 envd 请求。SDK 端到端冒烟：`uv run --with e2b==2.46.0
python3 scripts/sdk-smoke.py test-pmem-up`（带 `ASDAX_API_URL`）。

## 模板和运行状态

模板与沙箱状态都在 `build/state/` 下：`templates/<name>/{meta.json, memory.raw, snapshot.vmstate,
rootfs.ext4}`；`sandboxes/<id>/{rootfs-cow.raw（ublk 稀疏私有 COW）, upper.ext4（pmem 非
--upper-pmem 的可写 upper）, qemu.log 或 firecracker.log + firecracker.pid + tap, console.log,
runtime -> /tmp/asdax/<uuid>}`。`qmp.sock`/`gate.sock`（QEMU）或 `fc.sock`/`vsock.sock`
（Firecracker）在 `runtime` 指向的短路径（checkout 超过 `SUN_LEN` 限制也能启动），运行目录随 VM
销毁自动删除。沙箱删除（kill/超时/启动失败/下次 serve 的 `cleanup_stale`）后 `sandboxes/<id>/`
会被清掉，但 `console.log` 和 `qemu.log`/`firecracker.log` 会保留到
`sandbox-logs/<id>/`（默认只留最新 200 份，`ASDAX_SANDBOX_LOG_KEEP` 可改，0 为不保留）；
各路径可用 `ASDAX_*` 环境变量或全局参数覆盖（`asdax --help`）。
沙箱目录里的 `asdax.json` 记录 VMM pid 与各 VMA 角色路径（`ram`/`shared_file`/`priv_pmem`），供宿主机采样工具
直接读取；模板侧可用 `asdax template list --json` 查看新鲜度、`asdax template build --if-fresh --json` 复用新鲜模板。

## 测试与基准

- **统一回归**：`make smoke`（免 root 快集）/ `make smoke-all`（追加 root 集，自动 sudo 重入）=
  `python3 -m lab test [--all]`；单套 `python3 -m lab test <name> -- --keep`（失败保留现场），判定
  只看退出码，`--list` 自描述。lab（Python 包，仅标准库）不经模板和快照直接起 guest、经 guest
  agent 执行命令与取文件，是冒烟与基准的统一 harness：`python3 -m lab up|exec|get|put|console|ls|down`。
- **Firecracker 回归**：`python3 -m lab test product-firecracker`（产品路径，三种模式快照恢复与
  共享）；`LAB_VMM=firecracker python3 -m lab test` 让 lab 快集改用 Firecracker。`make test` 跑整个 Rust
  workspace 的单元测试；`make smoke` 免 root 套件还包含 `tracebench-selftest` 离线单测。tracebench 跑
  asdax 后端走纯标准库 HTTP（`POST /sandboxes` + guest agent 中继），不需要本机安装 `e2b` Python 包
  （只有 `--backends agentenv` 与手工 `scripts/sdk-smoke.py` 需要 `e2b`）。
- **并发轨迹基准（唯一保留的端到端性能/内存基准，支持 SWE-bench 与 OSWorld）**：`python3 -m tracebench`
  （默认 SWE-bench）或 `python3 -m tracebench --dataset osworld`，也可 `make trace-bench ARGS="..."`
  （纯标准库主进程 + E2B worker 子进程 + 宿主机 `/proc` 采样；支持 asdax `daxfs`/`pmem`/`ublk` 各模式、
  QEMU/Firecracker、balloon、AgentENV、picobox 后端混比；默认各场景 5 条轨迹 × 8 沙箱并发，SWE-bench 为
  4G/1 vCPU、OSWorld 为 4G/2 vCPU/8G disk 且共享单模板并自动带 customize 脚本，报告含 HTML + SVG + 2x PNG
  落在 `swe-runs/`）。详见 [docs/trace-bench.md](docs/trace-bench.md)。
- **模板重建**：`make rebuild-templates`——内核/VMM 变更后按各模板 meta.json 记录的原 argv 重放，
  `--check` 只报新鲜度；**A/B 基线内核**：`scripts/kernel-ab.sh <补丁号|daxfs:<ref>>`。
- 回归套件断言、lab 测试写法与全套手册见 [docs/verification-playbook.md](docs/verification-playbook.md)；
  产品路径 pmem 双沙箱共享证明在 `make smoke-all` 的 `product-pmem-share` 套件里；E2B SDK 手工冒烟用
  `scripts/sdk-smoke.py`。
