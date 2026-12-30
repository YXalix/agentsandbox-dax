# AGENTS.md

面向在本仓库工作的 AI agent。只记“高频、稳定、能省一次探索”的事实；用户流程与设计看 README.md，产品回归
手册（各套断言）看 `docs/verification-playbook.md`，并发轨迹基准 tracebench（SWE-bench 与 OSWorld，唯一保留的
端到端性能/内存基准）看 `docs/trace-bench.md`，补丁工作流细则看 `docs/kernel-patches.md`，PMEM 文件系统全景与论文
索引看 `docs/pmem-fs-survey.md`。

## 环境事实
- **双架构**：guest 架构默认跟随宿主（`ASDAX_GUEST_ARCH` 可覆盖为 `aarch64|x86_64`）。本仓库开发机是
  x86_64 + /dev/kvm（kvm_intel）：x86_64 guest 原生构建、**只支持 `--accel kvm`**（模板校验直接拒绝 tcg）；
  强制 aarch64 走 Bootlin 交叉工具链 + TCG。快照与 machine/cpu/arch 绑定，换架构/加速器必须重建模板。
- **宿主 sudo 免密**（`sudo -n` 直接可用，NOPASSWD 全量）：root 集 `make smoke-all` 的 sudo 重入、ublk/
  loop 挂载、cpupower 等都由 agent 自己跑，**不要把 root 步骤留给用户手动执行**。宿主 CPU governor 日常
  powersave（intel_pstate active + HWP，i5-14600KF 6P+8E）：**基准/ab/性能对比前**先
  `sudo -n sh -c 'for f in /sys/devices/system/cpu/cpu*/cpufreq/scaling_governor; do echo performance > "$f"; done'`（`sh` 下 `> glob` 多文件展开会报 ambiguous redirect/ENOENT）
  （短命令的 HWP 爬升窗、E-core 偏置和 run 间频率驻留都会污染计时，microbench 尤其敏感）。
- **x86_64 guest 的 QEMU 形状**（`GuestArch`，`crates/asdax/src/qemu.rs`）：`-M pc` + **`-nodefaults`**
  + 串口 `console=ttyS0`（gate 读 `ttyS1`，mkinitramfs 按架构把设备名写进 stage 的 `/agentenv/gate-tty`）
  + PCI 槽位整体上移 `net=0x2, root=0x3, secondary=0x4, daxfs backing=0x5, agent vsock=0x6`——pc 的默认
  VGA 占 slot 2、PIIX3 占 slot 1，不加 `-nodefaults`/不移槽位会报 `PCI: slot N not available`；aarch64
  仍是 `-M virt`、`ttyAMA0/ttyAMA1`、槽位 `0x1..0x5`。`meta.json` 的 `arch` 字段缺省按 aarch64 读。
- 内核 config：`kernel/x86_64-dax.config` 从 Firecracker `microvm-kernel-ci-x86_64-6.18.config` 种子 +
  增量（EROFS(+page-cache-share)/DAXFS_FS/8250 UART×4），已按 7.3.8 olddefconfig 收敛回填；x86 与 arm64
  的 `SECTION_SIZE_BITS` 都是 27（128 MiB `MIN_MEMORY_BLOCK_SIZE`，`PMEM_ALIGN` 不变通用）。x86 的
  `ARCH_SUPPORTS_VMEMMAP_REMAP` 由补丁 0002 内置 `select ... if X86_64` 打开，0004/0005 共享 vmemmap 在
  x86 全通用。
- 产物按架构命名：`build/bin/qemu-system-{x86_64,aarch64}`（config.rs 默认值按宿主 arch 推导）、
  `envd-{amd64,arm64}`、`agent-{amd64,arm64}`、`build/dl/busybox/busybox-{amd64,arm64}`；
  `build/kernel/Image` 只有当前架构一份（build dir 有 `.asdax-arch` marker，换架构自动清空重建）。
  `build-qemu.sh` 对 x86 安装**整个 pc-bios 顶层固件集**（SeaBIOS/`linuxboot_dma.bin`/`kvmvapic.bin`——
  `-kernel` 直启必需），arm 仍只装 `*.rom`。产物位置：源码树 `build/linux-7.3.8{,-build}`、
  `build/qemu-11.1.4{,-build}`，tarball/busybox 在 `build/dl/`。
- `scripts/guest-boot.sh` 按宿主架构选 QEMU/机型/accel（x86 默认 `ACCEL=kvm`，aarch64 默认 tcg），`MACHINE=`
  /`QEMU=` 可覆盖。**guest 架构推导的单一来源是 `scripts/arch.sh`**（source 后得 `GUEST_ARCH`（已归一
  `arm64`→`aarch64`）/`ARCH_VARIANT`/`QEMU_EXE`/`GUEST_MACHINE`/`CONSOLE`/`GATE_TTY`/`KVM_ONLY`），
  Python 侧对应 `lab/arch.py`；所有 build/initramfs/dev 脚本都 source 它，不要再复制 case 块。
- **guest agent（`guest/agent.c`）**：initramfs 里的 `/agentenv/agent`（`scripts/build-agent.sh` →
  `build/bin/agent-<arch>`，静态链接；initramfs 三件套在 `guest/initramfs/`），`pivot-init` 用 runsv 拉
  起，监听 virtio-vsock 端口 1024。每台 VM 带 `vhost-vsock-pci,guest-cid=<envd 端口>`（cid 宿主唯一 = 已
  分配的 hostfwd 端口，模板 VM 占临时端口；恢复出 N 份仍成立），`/dev/vhost-vsock` 缺失时 `Vm::start` 直
  接报错。服务把 `POST /sandboxes/{id}/agent` 的请求体原样写进 vsock、应答流式返回（
  `crates/asdax/src/agent.rs`）；CLI `asdax sandbox exec|pull|push`（退出码透传、超时 kill 进程组回 124）。
  host 侧 connect 用 libc `sockaddr_vm`，**`svm_port` 是主机字节序**（转网络序报 Connection reset）。协
  议：一行文本声明随后的原始字节数（`EXEC`/`GET`/`PUT`/`PING`/`POWEROFF` ↔ `RC`/`FILE…END`/`OK`/`PONG`/
  `BYE`/`ERR`），文件内容不需转义。`lab/`（Python 包，`python3 -m lab up|exec|get|put|console|down`）用
  同一协议直连 guest 起临时 VM，不经模板和快照——冒烟/基准的统一 harness。
- shell 中 `rm`/`cp` 被 alias 成 `-i`：脚本与自动化一律 `rm -f` / `\cp -f`，否则会静默卡在交互确认。
  `make` 用 `make -C <仓库根> <目标>` 从任意目录调用；GNU make 不向上搜 Makefile——在无 Makefile 的子目录
  裸跑会报 no rule，在 `build/linux-7.3.8` 里裸跑会调到内核自己的 Makefile，都不要做。
- 所有 asdax loop/COW 设备由单个 `asdax-ublk-daemon` 管理；serve/template build 自动启动或复用
  `build/state/ublk-daemon.sock`。删除顺序固定为 STOP_DEV → 等 queue worker → 关闭 ublkc/ring → DEL_DEV，
  不调用外部 `ublk add/del`。serve 收到 SIGINT/SIGTERM 按 `App::kill` 先销毁全部沙箱再退出（QEMU → ublk
  → 自己拉起的 daemon）；只有 SIGKILL 才靠下次 serve 的 `cleanup_stale` 兜底。复用 daemon 前比对
  `ublk-daemon.pid` 进程的 `/proc/<pid>/exe` 与当前二进制：不同 build 走 shutdown → 等 socket 消失 → 拉
  新 daemon（30 s 上限），pid 不可识别时照旧复用；daemon 退出只在 socket 无人才 unlink。server 池共享
  loop 设备 id 落盘 `build/state/ublk-pool/<id>`，SIGKILL 残留记录由 `cleanup_stale` 删设备清记录。
- `asdax template build --image` 不走 Docker：`regctl` 直拉 OCI blob，lower 按 manifest digest + 模式
  scope 缓存在 `build/state/cache/`（普通文件，可整目录删除）；`--lower erofs` 用
  `mkfs.erofs -Enoinline_data`（避免 `FLAT_INLINE` 丢失 `S_DAX` 导致大文件进 guest page cache），缓存
  scope 带 `-noinline` 后缀；默认 ext4。pmem lower/upper 镜像统一按 128 MiB（`PMEM_ALIGN`）补齐，保证
  guest 共享 FS-DAX vmemmap 生效。
- 沙箱删除/超时/启动失败/`cleanup_stale` 时 `state/sandboxes/<id>/` 整体删除，但 `console.log` 与
  `qemu.log`/`firecracker.log` 会移到 `state/sandbox-logs/<id>/` 供事后排查（默认保留最新 200 份，
  `ASDAX_SANDBOX_LOG_KEEP` 调整，0 不保留；只清理 `sandbox-logs/`，不动存活沙箱目录）。

## 构建与补丁机制
- **daxfs 文件系统的源码是仓库内真实目录 `kernel/daxfs/`，不是补丁**（vendor 自上游 multikernel/daxfs
  `4831cfde`，GPL-2.0，之后持续修改）：改 daxfs 直接改这里再 `make kernel`；不要在 build 树里改
  `fs/daxfs/` 副本（下次构建按内容比较覆盖回去，clangd 指向的也是副本），也不要为 daxfs 出补丁。
  `patches/kernel/` 是上游系列 0001–0005 加 daxfs 挂接 `0006`、vmemmap 物化计数 `0007` 与 arm64 只读 FS-DAX `PG_dcache_clean` 的 `0008`。openEuler 6.6 的带 `CONFIG_FS_DAX_SHARED_VMEMMAP`（默认 `n`，关闭时物化函数与 0007 计数器都不编译）移植版维护在本仓库 `patches/oe-6.6-vmemmap/`（5 个补丁，OLK `maillist/openEuler inclusion` 格式；镜像分支在 `/home/nashzhou/code/kernel` 的 `fsdax-shared-vmemmap`；**不要放进 `patches/kernel/`**，否则会被 7.3.8 构建重放）。A/B Image 用 `scripts/build-oe-vmemmap-kernels.sh` 构建（默认把 `patches/oe-6.6-vmemmap/` 经 `apply-patches.sh` 重放到 `OE_KERNEL_SRC`（默认 `/home/nashzhou/code/kernel`）的 `OE_KERNEL_REF`（默认 `OLK-6.6`）克隆 `build/oe-kernel-src` 上）；tracebench 支持 `--kernel`（纳入模板 hash 并显式传给 `template build`/`serve`），`pmem-vmemmap` 支持 `--expect shared|off|fallback` 与 `--misaligned-pmem`。迁移前各 daxfs 改动的提交说明留在 git 历史：
  `git log --oneline -- patches/kernel`。
- guest 内核源码树是本地 git 仓库：`linux-7.3.8` pristine tarball 提交为 `pristine` tag，
  `patches/kernel/*.patch` 按文件名顺序 `git am` 叠加。补丁统一直走
  `scripts/apply-patches.sh <src> <patches-dir> <stamp-file> [overlay-dir...]`，QEMU（qemu-11.1.4）同机
  制（stamp 在 `build/.kernel-patch-stamp` / `.qemu-patch-stamp`，两字段「补丁集 sha256 + 上次同步后的
  HEAD sha」）：补丁集一致 + HEAD 匹配 + 树干净 → 静默跳过；否则 `reset --hard pristine` + `clean -fdq`
  + 全量重放并写 stamp。改/删补丁（含其新增文件）触发 reset 被无条件抹平；重放中 `git am` 失败 = 补丁
  stale，报错退出且**不写 stamp**（下次构建自动重试）。`compile_commands.json` 与 `.clangd` 写进源码树
  `.git/info/exclude`，不算脏、不被 clean 删；overlay-dir（内核树的 `fs/daxfs`）是补丁之后铺的生成目录，
  同样不算脏，重放前先清空。`build-kernel.sh`/`build-qemu.sh` 安装 Image/QEMU 按内容比较（`cmp -s`），未
  重编不刷新 mtime，避免空跑 `make artifacts` 误判模板快照过期。核心内核改动（`kernel/daxfs/` 之外的
  `mm/`、`fs/dax.c`、`drivers/nvdimm` 等）才出补丁：源码树 `git commit` 后 `format-patch` 到
  `patches/<kernel|qemu>/`。
- `mkdaxfs` 从上游 daxfs 树构建并走同一 apply-patches 机制：`scripts/build-mkdaxfs.sh` 自动浅拉固定
  commit `4831cfde`（`DAXFS_REPO=` 可覆盖）打 `pristine` tag → git worktree 检出到 `build/daxfs-tools`（
  持 `build/.mkdaxfs.lock`），叠加 `patches/mkdaxfs/0001..0005`（0001 `-D` 接受普通文件、0002 pcache tag
  位宽、0003 超 4 GiB/10 万 inode、0004 overlay v3 哈希桶、0005 overlay v4 回收，与 guest 侧共享同一盘上
  布局），stamp 在 `build/.mkdaxfs-patch-stamp`，`cmp -s` 幂等安装到 `build/bin/mkdaxfs`。**host 侧
  daxfs 内核模块已整体移除**（`patches/host-daxfs/` 已删），`make artifacts` 不再需要宿主内核头文件。
- **Firecracker 与 QEMU 同机制**：`make firecracker`（`scripts/build-firecracker.sh`）拉取
  `FIRECRACKER_REPO`（默认上游 `firecracker-microvm/firecracker`）的 `FIRECRACKER_REF`（默认
  `v1.19.0`），`build/dl/firecracker.git`（`pristine` tag；shallow 克隆里 FIRECRACKER_REF 不可解析，fetch
  成功后记 `<repo> <ref> <commit>` 进缓存仓 `fetch-state`，同 repo+ref 命中即完全离线不联网，老缓存由
  FETCH_HEAD+pristine 一次性回填，换 ref 才重新 fetch）+ `build/firecracker` worktree，经
  `scripts/apply-patches.sh` 叠加 `patches/firecracker/`（stamp `build/.firecracker-patch-stamp`），
  用 Bootlin musl 工具链（`build/toolchain/musl-<arch>`，缺失自动拉取）编静态 musl 二进制（保留官方
  seccomp 策略；GNU target 会回退到空 seccomp），`cmp -s` 安装到 `build/bin/firecracker`。脚本显式传
  target `+crt-static` 并用 `file` 拦截非静态产物：新版 Rust musl target 默认动态链接，且 Arch 发行版
  `/usr/bin/musl-gcc` 的 specs 写死 `Scrt1.o`/`-dynamic-linker` 会产出启动即 SIGSEGV 的动态 musl PIE——
  遇到时用 `CC_<target>=$PWD/build/toolchain/musl-<arch>/bin/<arch>-buildroot-linux-musl-gcc` 走 Bootlin。
  **Bootlin tarball 是 x86-64 宿主二进制**：非 x86_64 宿主（如在 aarch64 机器上原生构建）拉来也跑不了
  （Exec format error）。`find_musl_gcc` 顺序：`CC_<target>` 环境变量 → PATH 上的 cross/musl gcc →
  原生 musl 前缀（`$MUSL_PREFIX`、`/usr/local/musl`、`/opt/musl` 的 `bin/musl-gcc`）→ x86_64 宿主
  回退 Bootlin；**其余宿主缺 musl gcc 时脚本自举**：guest 架构 = 宿主架构时自动从 pinned mirror
  commit（kraj/musl 的 v1.2.6，`MUSL_COMMIT`）构建 native musl 到 `build/toolchain/musl-native`
  （免 root；原生 musl 只带 `musl-gcc`，AR/RANLIB 自动回退宿主 binutils，无 C++ 源不需要 g++），
  跨 guest 架构（如 aarch64 宿主构建 x86_64 guest）仍报错退出。
  native musl 的 specs 强制 `-nostdinc`、sysroot 无 kernel UAPI：脚本探测 `<linux/types.h>` 失败时，
  musl-native 用仓库 kernel tarball `make headers_install ARCH=arm64` 补进 sysroot；外来 musl
  （发行版包）退而给 `CFLAGS_<target>` 追加 `-idirafter /usr/include`（idirafter 排在 musl/gcc
  自带头之后，只兜底 `linux/`、`asm/`，不引入 glibc 头冲突；需宿主装 kernel-headers）。
  seccompiler 的 bindings.rs 带 `#[link(name = "seccomp")]`：所有包含该 rlib 的链接（含宿主
  build script）都要求 `seccomp_export_bpf_mem`（libseccomp ≥ 2.6；发行版多带 2.5.x 或没有）
  在链接期与运行期都可解析。脚本探测（链接+运行）失败时：官方 release tarball 2.6.2（sha256
  pin，免 gperf/autotools）在 build/toolchain 下免 root 构建，`sudo make install` 到 /usr/local
  （build.rs 硬编码的搜索路径）+ `/etc/ld.so.conf.d/000-usr-local-lib.conf` + ldconfig。不要走
  RUSTFLAGS/LD_LIBRARY_PATH：cargo 交叉编译时 RUSTFLAGS 只进 target 编译，host build script
  链接拿不到 -L。产物是纯静态 musl ELF——运行时不含 libseccomp（seccomp BPF 在构建期由
  seccompiler-bin 预编译成 profile，运行时 deserialize_binary，最终链接的 seccomp 引用被
  --gc-sections 丢弃）。
  模板侧用 `asdax template build --vmm firecracker --accel kvm`（Firecracker 无 TCG），`meta.json`
  的 `vmm` 字段缺省按 `qemu` 读；两种 VMM 的快照互不通用。
- x86_64 宿主交叉构建 arm64 guest：`build-kernel.sh` 无 aarch64 gcc 时自动拉 Bootlin 到
  `build/toolchain/aarch64`（kbuild 不要命令行传 `CROSS_COMPILE=` 覆盖脚本内 export；缺 `bc` 自动编）；
  `build-envd.sh` 缺 `go` 拉 `go1.26.12`，交叉构建用 `go version -m` 校验；`mkinitramfs.sh` 无法执行
  arm64 busybox 时从 ELF `applet_names` 提取列表、非 root 用 `fakeroot`；宿主无 `libslirp` 时 QEMU 用自
  带 slirp 子项目（装到 `build/lib/qemu/`，原槽位改写 `.dynstr` 的 RUNPATH）。
- **做 A/B 基线内核用 `scripts/kernel-ab.sh <补丁号>`**（如 `scripts/kernel-ab.sh 0005`）：自动移补丁、
  重建（补丁集变化 → 全量重放，改动真正消失）、基线存 `build/ab/<slug>/Image`、还原规范内核。daxfs 不走
  补丁：`scripts/kernel-ab.sh daxfs:<git ref>` 改用该 ref 的 `kernel/daxfs/`。不要手工搬补丁文件——曾因「
  移除补丁不回退已应用改动」浪费过一轮构建。
- `scripts/apply-patches.sh` 接受相对路径（内部归一化）。同源码重复构建 Image md5 也会变（UTS_VERSION 时
  间戳）；只有 md5 **相同**才能断言源码没变。补丁格式与重做系列补丁的固定流程见 `docs/kernel-patches.md`。

## 已踩过的坑（一次性教训，勿重复探索）
- qemu 以 `--disable-seccomp` 配置（仓库从不传 `-sandbox`，不依赖宿主 libseccomp）。build-qemu.sh
  发现旧 build 目录的 build.ninja 还引用 libseccomp 时会自动删除重配——build 目录里记着的是
  configure 当时解析出的 .so 绝对路径，宿主卸载 libseccomp-devel 之类操作会让 ninja 直接报
  "missing and no known rule"。
- 自建 QEMU 的 option ROM 装在 `build/share/qemu/`（QEMU 按可执行文件位置推算 datadir）；手写命令行仍建
  议 `-nodefaults` 或让 `scripts/guest-boot.sh` 代劳。guest 挂 memory device（virtio-pmem 等）需要
  `-m 1G,slots=4,maxmem=8G`。
- BusyBox 的 `mke2fs` 不支持 `-t ext4`，只建 ext2；guest 内核 `EXT4_USE_FOR_EXT2=y`，用 `-t ext2 -o dax`
  挂载即可走 FS-DAX。
- virtio-pmem 在 aarch64 可用靠 `patches/qemu/0001`；`nvdimm` 走 ACPI NFIT，`-kernel` 直启（无 UEFI）用
  不了。上游 virtio-pmem 没注册 vmstate（`patches/qemu/0002` 补上）：快照恢复后第一次 DAX flush 必然
  `virtio pmem device needs a reset` + 写 EIO——只读 erofs 永不 flush 所以旧模板发现不了。手动复现
  restore 要三件事齐备：`x-ignore-shared` capability → `migrate-incoming` → RAM backend 预填模板
  `memory.raw` 内容（空文件直接 FPAC Oops）。沙箱 RAM 后端是 `memory-backend-file,share=off,readonly=on`，
  上游 QEMU discard 对它走 `fallocate(PUNCH_HOLE)` 必失败；`patches/qemu/0003` 改为 `MADV_DONTNEED` 本地丢弃，
  是 QEMU 下 `--balloon` 能真正释放宿主页的前提（Firecracker 沙箱 RAM 为 `MAP_PRIVATE` 映射，原生
  `discard_range` 走匿名重映射，不需要该补丁）。`--balloon` 两种 VMM 通用：guest FPR order 统一由内核
  cmdline `page_reporting.page_reporting_order`（默认 6）决定，设备只提供 FPR 能力（QEMU
  `virtio-balloon-pci,free-page-reporting=on`，Firecracker 启动前 `PUT /balloon` `free_page_reporting=true`，
  随快照保存恢复；默认模板名带 `-balloon` 后缀）。
- tracebench 主进程以普通用户跑（产物留在用户目录），只有 `asdax serve`、`template build` 和 root VMM
  的 `/proc/<pid>/smaps` / picobox `HUGE_PAGES` 读取经 `sudo -n` 执行；`template build` 走
  `sudo -n env "PATH=$PATH" "HOME=$HOME" ...`（只传 PATH 不传 HOME 会让 root 另拉 rustup 工具链并把 `target/` 写成 root 属主）。
- 测内存增量：`MemFree` 净值会被回写/回收噪声抵消；读数前 `sync; echo 3 > /proc/sys/vm/drop_caches`，定
  量结论用 /proc/vmstat 计数器（补丁 0007 的 `vmemmap_materialized`，每次真实物化 +1，无采样抖动）。块 IO 不走 fault 路径，验证 FS-DAX 物化必须
  mmap 触发。`/proc/meminfo` 的 `Cached` **不含块设备 page cache**：buffered 块读要同时看 `Buffers`、
  `MemFree` 与 `/proc/vmstat` 的 `nr_file_pages`；guest 常驻 `Cached` 大头是 initramfs tmpfs（
  `/agentenv/envd` ~15 MiB + busybox）。
- 在仓库子目录（如 `build/` 下的普通拷贝目录）里跑 `git apply` 会按仓库根解析补丁路径、目标不存在时**静
  默跳过**并返回 0。临时打补丁要带 `GIT_CEILING_DIRECTORIES=<仓库根>`；长期维护补丁的树用 git worktree +
  apply-patches.sh。
- 杀进程一律用 **`scripts/killproc.sh [-9] <pattern>`**（自动排除自身与祖先链，裸 `pkill -f` 曾两次把调
  用者自己的包装 shell 杀掉）；查进程用 `[x]` 括号模式或按 `/proc/<pid>/exe` 识别。跑冒烟不要用管道接
  `tail`/`head`（退出码被吞，失败会报 0）：`> log 2>&1; rc=$?` 再看 log。
- sudo 跑 root 冒烟后，`asdax-ublk-daemon` 若是 `template build` CLI 拉起的（serve 只复用），serve 退出
  **不会**关它：留下 root 属主的 `build/state/ublk-daemon.sock`，普通用户 serve 连不上。Rust 版
  product-cow-isolation 的 cleanup 已处理；手工调试后记得 `sudo kill $(cat build/state/ublk-daemon.pid)`。
- 在 6.6（及 7.x 之前没有 `nullfs` 的内核）上从 initramfs `/` 直接 `pivot_root` 会报 `EINVAL`：`rootfs` 就是命名空间根挂载，`mnt_has_parent(root_mnt)` 为假。`guest/initramfs/init` 已改成先 `chroot /mnt/user` 再对自 bind 挂载 `pivot_root` 的 6.x/7.x 通用序列；改动后跑 `guest/initramfs/mkinitramfs.sh` 重打包，tracebench 模板 hash 已含 initramfs sha 不会复用旧 init 的快照。
- daxfs 的 `->setattr` 不能取 `inode_lock`：上游 `vfs_utimes()` 已持 i_rwsem 再调 `notify_change`，再取
  即自死锁（对 daxfs 文件的 `utimensat`——跨设备 `mv`、`touch`、`cp -p`——永久 D 状态；`pivot-init` 的
  `mv resolv.conf` 曾让所有 daxfs 沙箱卡启动）。排查启动卡死：asdax 独占 `qmp.sock`，改用临时加 `set -x`
  的 pivot-init 重建模板看 console，对卡住的进程 `cat /proc/<pid>/{stat,syscall,wchan,stack}`（280 =
  utimensat）。
- **Firecracker 与 QEMU 的运行差异**（`crates/asdax/src/{vmm,qemu,firecracker}.rs`）：
  - 只有一个串口：gate 用 `aenv_gate=vsock`（`agent gate 1025` 在 `listen()` 之后才打印
    `AENV_TEMPLATE_READY`，消除宿主提前快照的竞态；监听 socket 能跨快照 vsock reset 存活）。
  - 无 slirp：每台 VM 在 `10.211.0.0/16` 分一个 `/30` TAP（`asdax-<slot>`）+ 进程内 TCP 转发器
    `127.0.0.1:<port>` → `<guest_ip>:49983`。**快照保留了模板 VM 的 `ip=` 地址**，宿主放行 gate 时
    发送 `go <guest_ip> <host_ip>`，`/init` 在 pivot 前 `ip addr flush` + `add` + 换默认路由。
  - vsock 走宿主 UDS（`CONNECT <port>\n` → `OK ...\n`），**不依赖 `/dev/vhost-vsock`**，且读应答前
    **禁止 `shutdown(SHUT_WR)`**（Firecracker 把宿主 EOF 当双向关闭）；`agent::relay` 解析帧并在
    终止帧（`RC`/`END`/`OK`/`PONG`/`BYE`/`ERR`）后主动结束 HTTP body。
  - 设备路径经 API 传入而非命令行：`template delete` 的占用检测对 Firecracker 改查 `/proc/<pid>/fd`
    与 `maps`。x86_64 39 位物理地址 CPU 上 pmem 默认 GPA 512 GiB 会被 KVM 拒（`EINVAL`），靠
    `patches/firecracker/0002` 把 `past_mmio64` 移到 DRAM 末尾（4 GiB 起、128 MiB 对齐）。
- busybox 装进 initramfs/rootfs 必须显式目标名 `bin/busybox`（lab/`mk-testroot.sh`/`mkinitramfs.sh` 都已
  处理）：`cp busybox-amd64 <dir>/bin/` 会落成 `bin/busybox-amd64`，applet 符号链接全悬空，guest 报
  `Failed to execute /init (error -2)`。

## 模板约束
- 模板快照绑定内核 Image 与 QEMU 参数：内核或 QEMU 变更后模板必须 `--force` 重建，旧快照不可复用。
  `asdax template build` 把完整构建 argv 写进 meta.json 的 `build` 字段；**`make rebuild-templates`**（
  `scripts/rebuild-templates.sh`）读取各模板自己的记录重放原参数：`--check` 只报新鲜度，默认只重建过期的，
  `--all` 全量，root 运行；新鲜度与记录读取走 `asdax template list --json`（Rust 侧按 `meta.arch` 选对应
  VMM 二进制比对 mtime）。旧模板（无 `build` 字段）需先 `--force` 重建一次落记录；x86 测试模板的 rootfs
  固定在 `build/testroot/rootfs`（保留不删），其 argv 重放永远可用。
- 模板复用与沙箱自省：`asdax template build --if-fresh --json` 在「记录 argv 完全一致 + 快照新于 kernel/
  VMM/customize」时直接复用（不启动 ublk daemon、忽略 `--force` 删目录），stdout 输出一行 JSON
  `{name,reused,build_sec}`；`--json` 单独用时打印实际构建结果。每个运行沙箱目录写 0644 的 `asdax.json`
  `{pid,ram,shared_file,priv_pmem}`（目录 0755），tracebench 直接读它定位 VMM 与 VMA 角色。
- `asdax template build --image ... --customize <脚本>` 在解层后、`mkfs` 前对暂存 rootfs 执行（`$1` 为
  rootfs 路径；脚本路径+内容纳入 lower 缓存键）。OSWorld 镜像自带 4.4 GiB `/swapfile`：pmem overlayfs 下
  `swapon` 会全量 copy-up 进 upper 堵死启动；构建 OSWorld 模板用保留的
  `tracebench/customize/osworld-rootfs.sh` 去 swap、mask `swapfile.swap`、放宽桌面/prepare 等待到 300 s。

## 验证入口
- `make smoke`（免 root 快集）/ `make smoke-all`（追加 root 集）= `python3 -m lab test [--all]`；单套
  `python3 -m lab test <name> [-- --keep]`。runner 判 `0` 为 PASS、退出码 `97` **或日志含 `### SKIP` 行**
  （cargo 会把测试进程 exit(97) 转成 101，故 Rust 套件统一用 `tests/common::skip()` 打印 `### SKIP:`）为
  SKIP、其余 FAIL；`Suite.needs` 由 runner 预检并直接记 SKIP。root 套件在单个 `sudo` 子进程内运行并通过
  `--result-json` 回传逐套件真实 verdict/耗时（不会把内层 SKIP 汇总成外层 PASS，`--keep` 也会透传）。日志
  在 `build/selftest/last/<suite>.log`。免 root 集含 `tracebench-selftest`（`python3 -m tracebench.selftest`）。
- Firecracker：`python3 -m lab test product-firecracker`（产品路径三种模式）；`LAB_VMM=firecracker
  python3 -m lab test`（lab 快集改跑 Firecracker）；`python3 -m lab up --vmm firecracker`。
- 各套断言与阈值、lab 测试写法手册：**`docs/verification-playbook.md`**。旧基准/回放驱动
  （`dev/replay-bench.py`、`dev/replaybench/`、`dev/replay.py`、`dev/osworld-smoke.py`、`dev/swb-*.py`、
  `lab/bench.py`、`make bench-daxfs`）已删除，不要恢复或重新引入 guest 内采样基准。唯一保留的端到端基准是
  **`tracebench/`**（`python3 -m tracebench` / `make trace-bench ARGS="..."`，手册 `docs/trace-bench.md`）：
  - 纯标准库主进程 + `tracebench/backends.py` 后端适配层（asdax `daxfs`/`pmem`/`ublk` 自定义
    `asdax:<mode>?k=v`、`agentenv`、`picobox`）。asdax 会话用 `tracebench/agent_client.py` 纯 stdlib HTTP
    直连 serve（`POST /sandboxes` 建沙箱、`POST /sandboxes/{id}/agent` 跑 guest agent 帧，超时 `rc=124`），
    不起 E2B worker 子进程也不依赖 `e2b` 包；E2B worker 只服务 `agentenv`。
  - 数据集 Profile 解耦在 `tracebench/datasets.py`（`--dataset swe-bench` 默认 / `--dataset osworld`）。
    SWE-bench 读 `traces/swe-bench`（默认干净 5 条 × 8 并发、4G/1 vCPU、逐轨迹独立模板）；OSWorld 按
    `traces/osworld/manifest.json` 的 `trajectory_dirs` 选 `replays-x86`/`replays-arm`（默认 5 条 × 8 并发、4G/manifest `smp`=2
    vCPU/manifest `disk` 8G、`--command-timeout` 600、默认 `--customize tracebench/customize/osworld-rootfs.sh`、
    `overlay-pool` 默认 64M），同一镜像各后端共享 1 个 `stb-<label>-osworld-<hash>` 模板（只建一次）。
    `--all-traces` 跑当前池全量，`--exclude-stems` 排除问题轨迹。`--concurrency` 支持 `1,2,4,8` 列表（或重复指定）：
    每个并发数独立跑一轮（独立目录 `<run-name>-c<N>`、独立 serve 起停与报告，模板复用不重建），不生成跨并发对比，
    跨并发比较由用户自己做。模板按含 customize/overlay_pool 的配置哈希
    命名（先串行 build 再启 serve），`asdax serve` 用自动分配的空闲端口与 `--port-range 24600-25600`，退出 SIGTERM 清沙箱。
  - **纯宿主机采样**（不在 guest 内跑采样命令）：root VMM `smaps` 与 picobox HUGE_PAGES 由一个常驻
    `sudo -n` 助手批量读。asdax VMA 归属直接读沙箱目录 `asdax.json` 的 `ram`/`shared_file`/`priv_pmem`
    （匿名 RAM 未命中时按 RAM 字节数匹配 VMA span 兜底）；模板复用交给
    `asdax template build --if-fresh --json`（Rust 判新鲜度，Python 不再手写 meta 字段检查）。CPU 主指标
    是各副本轨迹首尾 VMM utime+stime 差值之和。
  - 行为门槛：SWE-bench 查 Maven `Tests run: N` 分叉；OSWorld 查每个副本 `prepare.sh` 步 `rc=0` 且 stdout
    含 `OSWORLD_TASK_PREPARED`（任一失败即排除出聚合）。报告输出到 gitignored 的 `swe-runs/`（HTML + SVG +
    `rsvg-convert` 2x PNG；Figure 1–3 每 10 条分页防挤压，详情页 picobox 3 线、AgentENV 单 RSS 线、asdax
    guest RAM/共享文件 PSS/可写 pmem 小多图）。
  - `traces/osworld/`（18+18 条 GUI 轨迹）与 `traces/swe-bench/`（55 条）都是 tracebench 的活动轨迹池。
