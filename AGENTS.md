# AGENTS.md

面向在本仓库工作的 AI agent。只记"高频、稳定、能省一次探索"的事实；用户流程和设计看 README.md。

## 环境事实

- 本机 aarch64，**无 /dev/kvm**：TCG 能做功能验证和内存测量（单轮 guest 冒烟约 1–2 分钟，适合 run_in_background）；性能数字必须到 KVM 机器复测。
- shell 中 `rm`/`cp` 被 alias 成 `-i`：脚本与自动化一律 `rm -f` / `\cp -f`，否则会静默卡在交互确认。
- `make` 用 `make -C <仓库根> <目标>` 从任意目录调用（recipe 已带 ROOT 防护）；GNU make 不向上搜 Makefile——在无 Makefile 的子目录里裸跑 `make <目标>` 会报 no rule，在 `build/linux-7.3.8` 里裸跑会调到内核自己的 Makefile（报 `.config not found`），都不要做。
- 产物位置：`build/kernel/Image`、`build/bin/{qemu-system-aarch64,virtiofsd,envd,asdax-ublk-cow}`、源码树 `build/linux-7.3.8{,-build}`、`build/qemu-11.1.4{,-build}`、tarball/busybox 在 `build/dl/`。

## 构建与补丁机制

- guest 内核 = `linux-7.3.8` pristine tarball + `patches/kernel/*.patch`（按文件名顺序，`patch -p1`，非 git am）。脚本用 `build/.kernel-patch-stamp`（补丁集 hash）判断变更：stamp 变化即全量 restore 再重放；另有前向/反向 dry-run 兜底防手改源码。QEMU（qemu-11.1.4）与 `patches/qemu/*.patch` 同机制（无 stamp，靠 dry-run 幂等）。
- **做 A/B 基线内核用 `dev/kernel-ab.sh <补丁号>`**（如 `dev/kernel-ab.sh 0006`）：自动移补丁、pristine 恢复、重建、把基线存到 `build/ab/<slug>/Image`、再还原规范内核。不要手工搬补丁文件——曾因"移除补丁不回退已应用改动"浪费过一轮构建。
- 同源码重复构建 Image md5 也会变（UTS_VERSION 时间戳）；只有 md5 **相同**才能断言源码没变。
- `kernel/aarch64-dax.config` 是完整 config：olddefconfig 新增的符号要手工补回该文件（对照 `build/linux-7.3.8-build/.config`），保持可复现。新 Kconfig 符号在里面 grep 确认。
- 补丁文件格式：`From:` / `Subject: [PATCH n/m] 标题` / 正文（对 7.3.8 的适配点写在正文末尾）/ `---` / diffstat / diff；命名 `NNNN-slug.patch`。上游系列来源附 patchwork 链接。

## 已踩过的坑（一次性教训，勿重复探索）

- 自建 QEMU 的 option ROM 由 build-qemu.sh 装在 `build/share/qemu/`（QEMU 以可执行文件位置推算 datadir），默认设备不再报 `failed to find romfile`；手写命令行仍建议 `-nodefaults`（显式设备）或让 `dev/guest-boot.sh` 代劳。
- guest 挂 memory device（virtio-pmem 等）需要 `-m 1G,slots=4,maxmem=8G`。
- BusyBox 的 `mke2fs` 不支持 `-t ext4`，只建 ext2；guest 内核 `EXT4_USE_FOR_EXT2=y`，用 `-t ext2 -o dax` 挂载即可走 FS-DAX。
- virtio-pmem 在 aarch64 可用靠 `patches/qemu/0003`（上游只给 i386/pc select 了 `VIRTIO_PMEM_SUPPORTED`）；`nvdimm` 设备走 ACPI NFIT，`-kernel` 直启（无 UEFI）用不了。
- 测内存增量：`MemFree` 净值会被回写/回收噪声抵消；读数前 `sync; echo 3 > /proc/sys/vm/drop_caches`，定量结论用 dmesg 计数（如 vmemmap `materialized` 条数）。块 IO 不走 fault 路径，验证 FS-DAX 物化必须 mmap 触发。

## 模板约束

- 模板快照绑定内核 Image 与 QEMU 参数：内核或 QEMU 变更后模板必须 `--force` 重建，旧快照不可复用。

## 验证 playbook

- pmem FS-DAX 共享 vmemmap A/B：`make pmem-smoke`（= `dev/pmem-smoke.sh [Image]`）跑规范内核；基线用 `dev/kernel-ab.sh 0006` 生成后在 `build/ab/0006-*/Image`。期望：共享内核注册后 `MemFree` 比基线高约 32 MiB（2 GiB pmem），缺页 64 MiB 在带 trace 内核上对应 256 次 materialized。
- 新增 guest 冒烟时复用 `dev/guest-boot.sh <workdir> <image> <initrd> <append> <timeout> <marker> [extra qemu args...]`（成功标记与显示行由 MARKER/SHOW_RE 分开控制），不要重抄 QEMU 样板。
- virtiofs DAX 冒烟：`dev/dax-smoke.sh [dax|nodax]`（需要宿主机 ublk 与 ext4 挂载）。
- 测试 rootfs：`dev/mk-testroot.sh`（busybox 全 applet + PID 1）；initramfs 入口解析 `aenv_root=|aenv_dax=|aenv_gate=`。
