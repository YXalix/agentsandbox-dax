# 排查手册

## 排查创建卡住

服务端会立即记录 `sandbox ... creating`，并在 `RUST_LOG=debug` 下记录 devices、QMP、
snapshot 和 envd 各阶段。创建超过 180 秒会返回错误并清理资源，不再无限等待：

```bash
RUST_LOG=debug target/release/asdax serve \
  --listen 127.0.0.1:8000 \
  --port-range 22000-22100
```

如果日志里连 `creating` 都没有，说明请求未到达当前服务，应先检查监听地址和代理环境。
本机测试可绕过代理：

```bash
export NO_PROXY=localhost,127.0.0.1,::1
export no_proxy="$NO_PROXY"
curl --noproxy '*' http://127.0.0.1:8000/health
```

更深的 guest 启动卡死排查（QMP 独占、pivot-init `set -x`、`/proc/<pid>` 现场取证）
见 AGENTS.md「已踩过的坑」中 daxfs `->setattr` 自死锁一条的排查段落。

## 模板删除与残留设备

`asdax template delete <name>...` 先检查占用，再清理旧格式模板或 server 池遗留的
ublk 设备、卸载 `lower`，最后删除目录。有沙箱进程仍在使用模板时命令会拒绝执行并给出
进程号，先删除这些沙箱：`asdax sandbox list --template <name>`。

`meta.json` 无法读取的模板（例如中断的构建留下的）同样可以删除，但其中断前创建的设备
可能残留，可用 `ublk list` 检查。

## aarch64 KVM 下 daxfs 可执行映射报 `synchronous external abort`（`dc cvau`）

现象：guest 在 `dcache_clean_pou` / `__sync_icache_dcache` / `__set_ptes_anysz`（如 `daxfs_sweep_window`）
报 `synchronous external abort`，ESR `0x96000010`（EC=0x25、IL=1、FSC=0x10），Code 行括号内指令
`d50b7b20`。exec 根文件系统里的程序时触发，TCG 下不复现。

先排清两个常见误读：
- `d50b7b20` 用 `objdump -m aarch64` 反汇编是 **`dc cvau, x0`**（clean to PoU），不是 `dc cvap`
  （`DC CVAP` 编码是 `0xd50b7c20`）；`dcache_clean_pou`（`arch/arm64/mm/cache.S`）也只发 `cvau`，
  `cvap` 只在 `dcache_clean_pop` 里用，和 DCPoP 无关。arm64 也没有 x86 的 `clearcpuid=` 启动参数。
- ESR `0x96000010` 是 KVM `inject_abt64` 软件合成值（`EC_DABT_LOW(0x25)<<26 | IL | FSC_EXTABT(0x10)`）。
  真实总线外部中止在 KVM 里走 `kvm_handle_guest_sea`（APEI / SError / `KVM_EXIT_ARM_SEA`），不会生成
  这个同步 DABT ESR。所以它是 QEMU 收到 `KVM_EXIT_ARM_NISV` 后经 `KVM_SET_VCPU_EVENTS` 注入的。

真实链条：daxfs `--backing-pmem` 的 `backing.img`（`daxdata`）是 `readonly=on` 的 virtio-pmem，
在 KVM 中注册为只读 memslot。`daxfs` 用 `memremap(..., MEMREMAP_WB)` 映射（Normal WB 内存，非 Device）。
`daxfs_sweep_window` 私有分支（及 `map_pages`）在 `set_pte_at` 前对每一页调 `flush_dcache_folio`，
清掉了共享 base 页的 `PG_dcache_clean` 位；私有非 special PTE 且 `pte_user_exec` 为真时，
`set_pte_at` → `__set_ptes_anysz` → `__sync_icache_dcache` 看到该位被清，就对 base 页的内核线性映射
地址执行 `sync_icache_aliases` → `dc cvau`。ARM64 KVM 把只读 memslot 上这条 cache clean 当写权限检查
（`mmu.c` `write_fault && !writable`）送进 `io_mem_abort`，NISV（ISV=0）退出到 QEMU，QEMU 注入 SEA。

修复（daxfs 根因侧解决，不依赖 QEMU 补丁）：`kernel/daxfs/file.c` 的 `daxfs_sync_private_page`
（用于 `daxfs_sweep_window`、`daxfs_dax_map_pages`、`daxfs_dax_fault` 单页私有兜底三处）对不可变
base 页直接置 `PG_dcache_clean`、不做 `flush_dcache_folio`；只有内核可能经线性映射写脏过的 overlay
池页才保留 `flush_dcache_folio`。base 页从未被内核 D-cache 写过，标 clean 语义成立；overlay 在可写
memslot 上，清理也不触发只读 NISV。修复后 daxfs 私有映射不再对只读 base pmem 发 `dc cvau`（改后需
`make kernel` 并 `--force` 重建模板）。

同一根因在 **`pmem` 模式**（`readonly=on` virtio-pmem 上的 `erofs -o ro,dax=always`）同样存在：上游
FS-DAX `dax_fault_iter` 用 `insert_page` 建非 special PTE（PMD 同理），且不会预置 `PG_dcache_clean`，
exec 时同样走 `__sync_icache_dcache` 对只读 pmem 线性映射发 `dc cvau`；`--upper-pmem` 的可写 pmem1
不受影响。该路径不经过 daxfs，由 `patches/kernel/0008` 在根因侧修复：在 `insert_page_into_pte_locked`
（`set_pte_at` 紧前）与 `insert_pmd`（`set_pmd_at` 紧前）对 `!write && folio_is_fsdax && sb_rdonly`
的 folio 置 `PG_dcache_clean`（不能在 `dax_fault_iter` 提前置位——`insert_page` 里的
`validate_page_before_insert` 会调 `flush_dcache_folio` 把它清掉）。内核侧生效，QEMU 与 Firecracker 通用。
用 QEMU 跳过 `dc cvau` 只能算用户态绕过，且漏掉 Firecracker（未启用 `KVM_CAP_ARM_NISV_TO_USER`，
NISV 不退出到用户态）；旧 virtio-fs 版 QEMU 补丁还只匹配 `TYPE_VIRTIO_SHARED_MEMORY_MAPPING` 且未处理
`cpu->vcpu_dirty`/`kvm_cpu_synchronize_state`，不适用于 virtio-pmem。

## nested KVM（无宿主 `/dev/kvm`）排障

`scripts/nested-kvm.sh` 用 TCG `virtualization=on` 起外层 VM 提供 `/dev/kvm`，再在 chroot 里以内层
`--accel kvm` 跑测试。本机（aarch64、无 `/dev/kvm`）实测注意：
- 默认 `OUTER_KERNEL=/boot/vmlinuz-$(uname -r)` 若是带厂商 CVM 补丁的定制内核（如本机 `6.6.0+` 出现
  `kvm_cvm_map_ipa` / `__skip_pauth_save` nVHE hyp panic），换发行版内核即可，不要额外加
  `OUTER_APPEND="kvm-arm.mode=vhe"`（`vhe` 非合法 mode 字符串，报 `Malformed early option`）：
  `RELEASE=6.6.0-145.3.26.157.oe2403sp3.aarch64 OUTER_KERNEL=/boot/vmlinuz-$RELEASE bash scripts/nested-kvm.sh`。
- 模块目录是 `.ko.xz` 压缩模块、部分模块内置/缺失或串口回车符时脚本已做容错（解压 `.ko.xz` 进
  initramfs、跳过缺失模块、`NESTED: test exit=` 去掉 `\r` 再解析返回码），并会尝试加载 `vhost_vsock`
  （外层 `/dev/vhost-vsock` 存在，内层 guest 用默认 vsock transport 可正常连 agent；本机 serial
  transport 的 agent 握手未通）。
- 外层把 repo 挂成只读 9p：`TEST_CMD` 里跑 `lab` 测试时用 `LAB_DIR=/mnt/state/lab`（`lab/vm.py` 读此
  环境变量）把临时 VM/initramfs 目录指到可写 ext4；guest helper 二进制预先在宿主构建好避免在只读
  9p 上编译。内层串口 `console.log` 在 `/mnt/state/lab/<name>/console.log`（在 `state.ext4` 里）。
- 本机这套外层 TCG EL2 + 发行版 nVHE KVM 对内层 `dc cvau` 的只读 S2 异常在 hypervisor/TCG 内部处理，
  不向 QEMU 抛 `KVM_EXIT_ARM_NISV`（且内层 guest 为 PIPT I-cache、IDC=1）。要在本机验证“内核对只读
  base pmem 是否发 cache 同步”，可在临时内核的 `sync_icache_aliases` 里打印 `__pa(start)` 并用
  `/proc/<...>/pagemap` 或 `pmem_namespaces` 区间比对物理地址统计（实测修复前 base mmap 1024 次落在
  pmem1、base exec 628 次；修复后两者均为 0）。
