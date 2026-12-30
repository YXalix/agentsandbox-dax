# 验证 playbook

产品回归套件的统一手册：入口、各套件断言、写法约定与已知坑。
AGENTS.md 只保留入口指针，细节以本文为准。

## 统一回归入口

`make smoke`（免 root 快集）/ `make smoke-all`（追加 root 集）= `python3 -m lab test [--all]`。

- 每套是 `lab/tests/<name>.py` 模块、一个 `Suite.command` 命令或一个 Rust 集成测试，runner 把它当独立进程跑。判定：`0` 且无 `### SKIP` 行 = PASS；退出码 `97` 或日志含 `### SKIP` 行 = SKIP（cargo 会把 Rust 测试的 `exit(97)` 转成 101，所以 Rust 测试统一用 `tests/common::skip()` 打印 `### SKIP` 再退出）；其余 = FAIL。`Suite.needs` 里的路径由 runner 启动前预检，缺失直接记 SKIP+HINT。日志在 `build/selftest/last/<suite>.log`。
- root 套件合并在一次 `sudo -n -E` 子进程里运行，子进程把每套真实 verdict 与耗时写入 `--result-json` 回传给外层统一汇总（内层 SKIP 不会被标成 PASS，`--keep`/`--timeout`/单套 extra 参数均透传）；每套结束时把 `target/debug`、`build/lab`、日志目录属主改回调用者。
- 单套：`python3 -m lab test <name> [-- --keep]`（失败时保留 guest 供 `python3 -m lab console|exec <name>` 查看），或直接 `python3 -m lab.tests.<module> [参数]`。
- `--list` 自描述；注册表在 `lab/tests/__init__.py`（新增套件 = 新模块 + 一行 `Suite`）。
- **Firecracker 后端**：`LAB_VMM=firecracker python3 -m lab test` 让全部 fast 套件改用 Firecracker（KVM + 静态 musl 二进制，经宿主 vsock UDS 连 agent，无需 `/dev/vhost-vsock`）；手工起 guest 用 `python3 -m lab up --vmm firecracker`。
- guest 侧 C 小工具在 `guest/helpers/*.c`（`lab.tools.helper(name)` 按 guest arch 静态编译到 `build/lab/helpers/<arch>/`）。

### lab 测试写法

```python
from lab.tests.common import guest

with guest(name, memory=..., pmem=[(path, ro)], disks=[...], files={...}) as vm:
    vm.agent.check(...)
```

- `guest(...)` 起临时 VM（busybox+agent initramfs）；guest 内一律 `vm.agent.check(...)`（参数不做 glob，要 shell 特性就传 `sh -c`；以镜像为 root 用 `root=`）。
- host 侧证明用 `lab.host`：`resident` = mincore 驻留字节数；`sharing` = 两个 QEMU 的 pagemap PFN 交集，本机内核隐藏 PFN 时退回「两边 smaps Rss 之和远大于文件单份驻留」。
- ublk 设备用 `lab.ublk.UblkDaemon`。测量不符抛 `Failure`，前置缺失抛 `Skip(what, hint)`；各套断言与阈值见模块 docstring。
- 测试 rootfs：`scripts/mk-testroot.sh`（busybox 全 applet + PID 1）；initramfs 入口解析 `aenv_root=|aenv_gate=`（缺省 `pmem`）。

## 各套件

- **tracebench 离线单测**（`tracebench-selftest`，fast，`Suite.command` 调 `python3 -m tracebench.selftest`）：后端规格解析、沙箱 `asdax.json` 角色读取与 VMA 分类、guest agent HTTP 帧编解码（含 `ERR` 与 `RC 124`）、图表刻度、数据集 Profile/共享模板 key、SWE `Tests run` 与 OSWorld prepare 分叉排除、多页报告生成。

- **pmem 共享 vmemmap**（`pmem_vmemmap.py`）：同一内核下 2 GiB vs 6 GiB pmem 的 MemFree 差 = 每 GiB struct page 开销（共享内核 ≈0，经典 16 KiB/MiB；阈值 16 MiB 余量大，不抖）。物化断言**不看 MemFree**——补丁 0007 给每次真实 vmemmap 物化加了 `/proc/vmstat` 计数器 `vmemmap_materialized`，断言直接落在机制上（无采样、无中位）：建 256 MiB 文件 ≤8 页（仅 ext2 元数据块被块设备 page cache 弄脏时物化；数据直拷不物化）、整文件首遍 mmap 恰为 1024（= 256 MiB / 256 KiB-per-vmemmap-page）+ ≤8 页元数据、二遍 +0、原地覆盖（conv=notrunc）+0；阶段间用 `sync` 框住回写使计数确定。原「boot→write <8 MiB」MemFree 单点断言已删除（2026-12-21 观测到同二进制 FAIL↔PASS 翻转，stash 回退证实与代码无关）。基线内核用 `scripts/kernel-ab.sh 0005` 生成后 `make pmem-smoke PMEM_ARGS="--baseline <Image>"`。对带 `CONFIG_FS_DAX_SHARED_VMEMMAP` 开关的内核，支持三档 `--expect`（默认 `shared` 即上述断言）：`off` 断言 `/proc/vmstat` **不存在** `vmemmap_materialized`（计数器随开关编译裁掉）且额外 4 GiB pmem 多花 32–96 MiB 经典 struct page 内存，同时跑完 mkfs/`-o dax`/写/两遍 mmap 校验数据；`fallback` 断言计数器存在但各阶段增量严格为 0 且经典内存开销（搭配 `--misaligned-pmem`：两个 pmem 尺寸各 +4 MiB 保持 2 MiB 对齐但不满足 128 MiB 整数倍，触发运行时回退）。A/B 一条龙（带参直接调模块，避开 `lab test` runner 的 `suite nargs=*` 吞掉 `--` 后参数）：`python3 -m lab.tests.pmem_vmemmap build/ab/oe-vmemmap-on-x86_64/Image --expect shared --baseline build/ab/oe-vmemmap-off-x86_64/Image`（baseline 默认 `--baseline-expect off`）。两个 on/off Image 由 `bash scripts/build-oe-vmemmap-kernels.sh` 生成（默认源 `OE_KERNEL_SRC=/home/nashzhou/code/kernel` 的基线 `OE_KERNEL_REF=OLK-6.6`，叠加仓库内 `patches/oe-6.6-vmemmap/` 后在 `build/oe-kernel-src` 克隆副本里编，不碰原树内 `.config` 与构建产物）。
- **erofs 页缓存共享**（`erofs_ishare.py`）：三块同内容盘（vda/vdb 带 `--xattr-inode-digest`、`inode_share,domain_id=t1` 挂载；vdc 无 digest 普通挂载作对照），看 drop_caches 后的 `Cached` 增量：单文件 ≈8 MiB、同挂载第二份 ≈0、跨镜像 ≈0、普通挂载两份 ≈16 MiB；O_DIRECT 在共享挂载被拒、普通挂载可用；各挂载 md5 与 host 一致。需要 mkfs.erofs ≥ 1.9（`make erofs`）。
- **两 guest 共享只读 lower**（`daxfs_share.py [erofs|daxfs]`）：两台 VM 映射同一 virtio-pmem 文件各读 80 MiB + mmap 48 MiB；断言 host 单份驻留、`sharing()` 成立、guest `Cached` 不涨、md5 与 host 一致。EROFS FS-DAX 会物化 vmemmap、DAXFS 不会——这项成本只打印不断言。
- **daxfs 双 pmem**（`daxfs_backing_pmem.py`）：pmem0=region、pmem1=backing.img，`backing_phys=` 直读——读 80 MiB + mmap + 从镜像执行程序后 `Cached`/`Buffers`/`nr_file_pages` 增量为 0、MemFree 掉幅 <4 MiB；并回归烤前 md5 对拍、`MAP_PRIVATE` COW 隔离、非对齐部分页写的 COW 播种、base 目录 `/etc` 上叠挂 tmpfs、`utimensat`（setattr 自死锁回归）。另起第二台 guest 共享同一可写 region，验证本地与跨 guest copy-up 都会让已缓存 base-PFN 的 mmap 读到新内容。
- **daxfs split 作 guest 根**（`daxfs_split_rootfs.py`，root）：pmem0=region + `/dev/vda`（`lab.ublk` 起私有 daemon，建只读 O_DIRECT loop over backing.img），命令全部以镜像为 root；验证 base 读（marker/seed/busybox）、daxfs 根上挂 proc 与 tmpfs、write()/mmap 写/删除/嵌套目录（guest 报告的 md5 vs `agent.get` 拉回后 host 算的 md5）、全树 md5 列表。
- **产品路径**（root，`crates/asdax/tests/{cow_isolation_smoke,agent_smoke,firecracker_smoke}.rs`，`#[ignore]`，runner 以 `cargo test … --ignored` 跑；共用脚手架 `crates/asdax/tests/common/`：私有 state/runtime、`Env` 的 `Drop` 兜底防 panic 泄漏 root 进程）：
  - cow（`product-cow-isolation`）：COW 隔离、直接写 `/dev/pmem0` 投毒不污染模板与邻沙箱、teardown 零 STOP_DEV 超时。
  - agent（`product-agent`）：模板带 vsock 设备、恢复 VM 的 cid=端口、中继+404、exec/push/pull、超时、双沙箱互不串线。
  - pmem 共享（`product-pmem-share`，`pmem_share_smoke.rs`）：`--mode pmem --lower erofs` 模板双沙箱读同一组 80 MiB 文件后，两 QEMU 在 `rootfs.erofs` VMA 上的 pagemap PFN 交集 ≥1024 页（PFN 隐藏时退回 smaps Rss vs mincore 驻留），并断言 `asdax.json` 的 pid 与 `shared_file` 角色正确、沙箱删除后清空。替代旧 `dev/pmem-shared-smoke.sh`（不再用固定端口、`uv` 或非 root serve）。
  - firecracker（`product-firecracker`）：`--vmm firecracker` 在 `ublk` / `pmem --upper-pmem` / `daxfs --backing-pmem` 三种模式下建模板、双沙箱恢复快照；断言 guest `eth0` 只有本沙箱 `/30`（与宿主 TAP 一致，不残留模板 VM 的 `ip=`）、vsock UDS 中继 PING/exec/push/pull、写隔离、`pmem` 双沙箱共享同一 `rootfs.erofs` inode 与同一 `MAP_PRIVATE` 内存 loop、`template delete` 在使用中拒绝、销毁后 TAP 无残留；缺 `build/bin/firecracker` 或非 root/无 KVM 时退出 97 SKIP。

## 并发轨迹基准（tracebench：SWE-bench 与 OSWorld）

旧的 guest 内微基准（`lab bench`）与基于外部 runner 的 `replay-bench` / OSWorld ab 回放测试已移除。
tracebench 跑 asdax 后端只需标准库 Python（agent HTTP 中继通道），不依赖 `e2b` Python 包。
现在唯一保留的端到端轨迹基准是仓库内自包含的 `tracebench` 包（纯宿主机 `/proc` 采样，不在 guest 内执行任何采样命令）：

```bash
make trace-bench                       # SWE-bench：默认 daxfs vs ublk，5 条轨迹 × 8 并发，4G/1 vCPU
python3 -m tracebench --dataset osworld --help
python3 -m tracebench --dataset osworld --backends daxfs,pmem,ublk --baseline ublk
```

完整协议、指标口径、报告说明与跨后端用法见 [trace-bench.md](trace-bench.md)。
