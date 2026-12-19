# Handoff: agentsandbox-dax 架构重整（阶段 0–2 完成，阶段 3–5 待做）

- 写于 2026-12-19 13:02 CST；仓库 `/home/nashzhou/code/agentsandbox-dax`，分支 `daxfs-source-tree`。
- **2026-12-19 更新：阶段 0–1 的全部改动已按逻辑分组提交**（见下「提交记录」）；`file`/`tmp` 空残渣已删，`.gitignore` 加了 `__pycache__/`。接手前仍先核实当前状态（git status / 测试是否仍绿）。
- **2026-12-19 二更：阶段 2 完成**（bench 走 lab/agent `d6b6b6a`；osworld 拆包 `7a8a430`，见下「阶段 2 提交与遗留」）。用户全程用中文；回复用中文。
- **2026-12-19 三更：阶段 3 完成**（`5bd13af` scripts 挪位 + `scripts/arch.sh` 单一架构来源，见下「阶段 3 提交与要点」）。
- **2026-12-19 四更：阶段 4 完成**（`fd7bf8e` vendored crate 并入 asdax-ublk，见下「阶段 4 提交与要点」）。workspace 只剩 `asdax` + `asdax-ublk` 两个 crate。

## 用户目标与已确认的决策

用户要求作为架构师重整项目（精简 50%、特性验证/性能优化/功能测试更稳更简单），解决「AI 取 guest 内容麻烦」。已确认 4 项决策：
1. 测试 harness 用 Python（stdlib-only 的 `lab/` 包）
2. 默认传输用 vsock（virtio-serial 做后备）
3. erofs 页缓存共享特性保留（ishare 已迁移且加了断言）
4. E2B SDK 兼容长期保留（envd/hostfwd/initramfs 未动）
`dev/nested-kvm.sh` 未答复，保持原位。

## 提交记录（2026-12-19，阶段 0–1 落库）

1. `1b92a69` guest: vsock agent in the initramfs; guest bits move under guest/ —— `guest/agent.c`、`scripts/build-agent.sh`、`tools-image/` → `guest/initramfs/`
2. `7d531bd` asdax: per-VM vsock, agent relay and sandbox exec/pull/push —— 含 BodyReader panic 修复、`tests/common/` 脚手架 + `agent_smoke`
3. `7473fe8` lab: python test harness replaces the bash smoke engine —— `lab/`、`guest/helpers/`、删 7 个旧 bash 引擎、Makefile 指向 lab、`.gitignore` 加 `__pycache__/`
4. `127ed4c` daxfs: setattr must not take inode_lock - utimensat self-deadlock —— 即「顺手修掉的产品 bug」#1
5. 本提交（docs）：AGENTS.md / README.md 转为 lab 口径 + 本文件状态更新

提交前核实：`cargo test --bin asdax` 45/45 过；`python3 -m lab test --list` 注册表正常。`make smoke-all` 8/8 是上一会话末的结果，落库后未重跑（改动仅是提交本身）。

## 阶段 3 提交与要点（2026-12-19）

1. `5bd13af` scripts: single arch source; build/maintenance scripts move out of dev/ —— `dev/{build-mkdaxfs,kernel-ab,rebuild-templates,mk-testroot,killproc}.sh` → `scripts/`，`dev/` 只剩手工调试工具（guest-boot/nested-kvm/osworld/sdk·pmem-shared smokes/replay/tools）；新增 **`scripts/arch.sh`**（`lab/arch.py` 的 shell 对应物）：source 后得 `GUEST_ARCH`（归一 `arm64`→`aarch64`）/`ARCH_VARIANT`（amd64|arm64）/`QEMU_EXE`/`GUEST_MACHINE`/`CONSOLE`/`GATE_TTY`/`KVM_ONLY`，8 个原来各带 case 块的脚本（build-agent/qemu/kernel/envd/fetch-busybox、mkinitramfs、mk-testroot、dev/guest-boot.sh）全部改为 source 它；删除 `dev/smoke-env.sh`（阶段 1 删掉 bash 冒烟引擎后已无人 source）；Makefile/AGENTS.md/README.md/docs/、`template.rs` 注释、lab docstring 的路径引用同步更新。
2. 验证：`bash -n` 全过；arch.sh 矩阵（host 跟随/强制 x86_64/aarch64/arm64 归一/未支持 exit 1）与 `lab/arch.py` 逐字段对拍一致；build-agent/fetch-busybox/build-envd 幂等早退路径、killproc 自保护、rebuild-templates --check 97 SKIP、mk-testroot 实跑、`make daxfs`（新路径 no-op 重建）、guest-boot fail-fast（`kvm/pc` 推导正确）全部实机过；`cargo check` 干净；**`make smoke` 5/5、`make smoke-all` 8/8 全绿，零 root 残留**。
3. **留给阶段 5 的 README 旧账（本次未动）**：README 的 `dev/daxfs-split-smoke.sh`/`dev/daxfs-backing-pmem-smoke.sh`/`dev/daxfs-smoke.sh`/`plans/handoffs/` 等段落仍指向阶段 1 已删的套件（描述的断言已由 `lab/tests/` 对应模块接管，但段落文本还是旧口径）——全量重写 README（≤150 行）时一并处理。

## 阶段 4 提交与要点（2026-12-19）

1. `fd7bf8e` asdax-ublk: merge vendored uvm-ublk/storage-util modules, drop dead code —— `crates/{uvm-ublk,storage-util}` 删除，workspace 只剩 `asdax` + `asdax-ublk`。并入布局：`src/ublk/`（uvm-ublk 的 ctrl/dev/queue/io_buffer + lib 的 delete_dev/wait_for_ublk_dev/setup_tracing）、`src/uring/`（storage-util 的 io_ring：mod/uring/worker + id_allocator）、`src/aligned_buffer.rs`（原样）；MIT LICENSE 一并移到 `crates/asdax-ublk/LICENSE`。仓库净 −1973/+303 行；vendored 源码 4065 → ~2450 行。
2. **裁掉的死代码**（远超预估的 681 行——那只是 storage-util 四个整文件 always_send/buffer_pool/compact_writer/mmap_region）：io_ring 的 `IoUringSubmitter{,Box,SendBox}` trait + `read/write_exact_at{,_fixed}` 四个 helper、`IoRingHandle` 的 buffer 类方法与 `RegisterableBuf`、async `unregister_fd`、`inflight_req`；ctrl 的 `get_features`/`update_size`/`ublk_available`（连带 `ublk_caps.rs` 整文件）；`spawn_data_io_ring_worker`；`IOBufferView`/`split_at`/`dup` 与只有它能到达的 fixed-buffer 拷贝路径。**有意保留**：zero-copy（`AutoRegBuffer`/`IOBuffer::AutoReg`）是 ublk `UBLK_F_AUTO_BUF_REG` 协议路径，daemon 只是从不打开。
3. 落地细节：`setup_tracing` 默认 filter 从 `uvm_ublk=` 改 `asdax_ublk=`（并入后 tracing target 变了，不改则 RUST_LOG 未设时 merged 代码日志被滤掉）；nix 需要 `fs,feature,mman,process` 四个 feature（sysconf 在 `feature` 后面）；`override_sqe!` 去掉 `#[macro_export]` 改模块内使用；`TlsRing` 随 `spawn_io_ring_worker` 从 facade 导出（否则 private_bounds 警告）。对外 API 不变：asdax 只用 `asdax_ublk::{UblkDaemonClient, LoopDeviceInfo}`。README 第 80 行 vendoring 说明同步改写。
4. 验证：`cargo check --workspace --all-targets` 零警告；`cargo test -p asdax-ublk` 12/12（含 cow 两个真 IO 测试）+ `cargo test --bin asdax` 45/45；**`make smoke` 5/5、`make smoke-all` 8/8 全绿**（product-cow-isolation / product-agent 端到端跑的就是并入后的 daemon），零 root 残留。

## 分阶段计划与当前进度

- 阶段 0 ✅ guest agent + vsock + 服务中继 + CLI + lab 包（详见下）
- 阶段 1 ✅ 8 个冒烟套件全部迁到 `lab/tests/`，旧 bash 引擎已删，`make smoke`/`smoke-all` 全绿
- 阶段 2 ✅（2026-12-19 二更）daxfs bench 改走 lab+agent；`dev/osworld-smoke.py` 拆为 `dev/osworld/` 包。遗留一项见「阶段 2 提交与遗留」
- 阶段 3 ✅（2026-12-19 三更）scripts 挪位 + `scripts/arch.sh` 单一架构来源，见「阶段 3 提交与要点」
- 阶段 4 ✅（2026-12-19 四更）vendored crate 并入 `asdax-ublk` 并裁剪，见「阶段 4 提交与要点」
- 阶段 5 ⬜ 重写 AGENTS.md/README（各 ≤150 行），playbook/报告外移 `docs/`

## 阶段 2 提交与遗留（2026-12-19）

1. `d6b6b6a` lab: the daxfs benchmark drives its guest through the agent —— `lab/bench.py` 替代 486 行 `dev/daxfs-bench.sh`（已删）：镜像构建留 host 侧，guest 用 lab `Vm` 启动，bench 经 agent 以 `root=/mnt/root` chroot 执行、`### BENCH` 输出走 vsock 流回解析（console 不再是传输介质）；三模式保留、JSON schema 不变、旧环境变量（BENCH_MODE 等）仍作 flag 缺省；`--perf` 时 perf 从 guest 全局命名空间跑、`perf.data` 经 `agent.get` 拉回 `build/bench/perf-<tag>.data`；`dev/c/daxfs-bench.c` → `guest/helpers/daxfs-bench.c`（`tools.helper` 加 `-pthread`）。三模式实机全绿（backing-pmem cached+0；ublk buffers+303MiB；ublk-rootfs seqwrite 9.2 GiB/s + cached+290MiB，特征与 AGENTS.md 口径一致）。
2. `7a8a430` dev: split osworld-smoke.py into dev/osworld/ —— 脚本化机械拆分（2940 非空行覆盖率断言 100% 落位、pyflakes 干净）：`common.py`（常量+解析）/`sampler.py`（HostSampler）/`report.py`（AB_CHART_SCRIPT + ReportMixin：summary/comparison/HTML/图表，只读产物可独立复用）/`stages.py`（StageMixin：六阶段+模板复用策略）/`smoke.py`（组合类+main）；`dev/osworld-smoke.py` 变薄壳（保留全部使用手册 docstring，调用方式不变）。**关键坑**：`ab_child` 原来用 `Path(__file__)` 重入自身脚本跑 ab 子进程，拆包后会指向包内模块——已显式锚回薄壳 `ROOT/"dev/osworld-smoke.py"`。验证（本机 x86_64、OSWorld 工具仅 arm64 宿主可跑，无法 e2e）：`--help`、report/check preflight 失败路径实跑、check 阶段失败产物与拆分前脚本逐字节一致（summary.json/md、run-config.json、stages.jsonl）。
3. **遗留（原计划「模板构建/回放采样走 lab + agent」未做）**：OSWorld 的 guest 采样嵌在 suite 侧 runner（envd /metrics 经 e2b SDK），本工具只做 host 侧采样；把它改走 agent 需要动 suite runner 或产品服务路径，且 e2e 验证必须 arm64+KVM+真实镜像（本机不可行）。此决策是「无验证条件下不做行为改动」；若后续在 arm64 机器上做，建议从「replay 后用 `asdax sandbox exec/pull` 抽取 guest 内产物」这类只加不减的切片开始。

## 阶段 0 交付物（全部实机验证过）

- **`guest/agent.c`**（新）：微 agent，`agent vsock <port> [serial <dev>]...`。**协议 v2**：EXEC 答复改为流式帧 `(O <len>\n stdout | E <len>\n stderr)* RC <code>\n`——不再把输出攒在内存里（曾导致 guest 常驻少 6–20 MiB 且随输出量增长）；PING 回 `PONG 2`。超时 kill 进程组回 124。
- **`scripts/build-agent.sh`** → `build/bin/agent-{amd64,arm64}`（静态）；`guest/initramfs/mkinitramfs.sh` 打包进 `/agentenv/agent`；`pivot-init` 用 runsv 拉起。
- **asdax**：每台 VM 加 `vhost-vsock-pci,id=vsock0,guest-cid=<hostfwd 端口>`（x86 槽位上移为 net=0x2..agent=0x6）；`POST /sandboxes/{id}/agent` 中继；CLI `asdax sandbox exec|pull|push`（退出码透传、非 TTY stdin 转发、`--env/--cwd/--timeout`）。关键坑：**`sockaddr_vm.svm_port` 是主机字节序**（转网络序 = Connection reset）。x86 需 `/dev/vhost-vsock`。
- **`lab/` Python 包**：`python3 -m lab up|exec|get|put|console|ls|down|test`。`lab.vm.Vm`（临时 VM、命名注册表、`replace=True`、SMOKE_KEEP 时失败保留 guest）、`lab.agent`（vsock/serial 客户端，**带协议版本校验**）、`lab.host`（mincore 驻留、smaps、pagemap PFN、`sharing()` 共享证明）、`lab.ublk.UblkDaemon`（私有 daemon + loop 设备）、`lab.tools`（busybox 树、`guest/helpers/*.c` 按 guest arch 静态编译）。

## 阶段 1 交付物

- 套件注册表 `lab/tests/__init__.py`；runner `lab/tests/runner.py`（每套独立进程、只看退出码 0/97/其他、root 套件自动 `sudo -n -E` 重入并 chown 回 `target/debug`/`build/lab`/`build/selftest`、`--keep` 保留失败现场）。
- 8 个套件（各带断言，阈值在模块 docstring）：`pmem_vmemmap`（同内核 2G vs 6G pmem 斜率 + 256 MiB 缺页 ≈4 MiB；支持 `--baseline`）、`erofs_ishare`、`daxfs_share`（erofs|daxfs 共用一模块）、`daxfs_backing_pmem`、`daxfs_split_rootfs`（root，lab.ublk）、`product-cow-isolation`/`product-agent`（cargo 集成测试，脚手架 `crates/asdax/tests/common/`）。
- 已删：`dev/{selftest,product-rust,pmem-smoke,ishare-smoke,daxfs-smoke,daxfs-backing-pmem-smoke,daxfs-split-smoke}.sh`；`dev/c/faultfile.c` → `guest/helpers/`（新增 `mmapwrite.c`、`privcow.c`）。Makefile `smoke`/`smoke-all`/`pmem-smoke`（`PMEM_ARGS="--baseline <Image>"`）指向 lab。
- 实测：`make smoke` 5 套 ~20 s 全绿；`make smoke-all` 8 套全绿、零 root 属主残留、无泄漏进程。

## 顺手修掉的产品 bug（已验证）

1. **daxfs_setattr 自死锁**（`kernel/daxfs/file.c`）：7.3.8 上游 `vfs_utimes()` 已持 i_rwsem 再调 `notify_change`，daxfs 再 `inode_lock` 即 D 状态永久挂——曾让所有 daxfs 沙箱卡在启动（`pivot-init` 的 `mv resolv.conf`）。已去掉多余 `inode_lock` 并重编内核；6 个模板已 `rebuild-templates --all`。
2. **BodyReader panic**（`crates/asdax/src/agent.rs`）：HTTP body chunk 大于 ReadBuf 余量时 `put_slice` panic；已改为保留剩余字节按 `remaining()` 吐出。
3. **lab `alive()` 僵尸误判**：QEMU 0.5 s 就退出但未被 reap，`os.kill(pid,0)` 误判存活导致每台 guest 关机多等 10 s；已改为读 `/proc/<pid>/stat` 状态。

## 未处理的发现（用户明确说「不要管，继续主线」）

带 pmem/slots 的 VM 因物理地址 >4 GiB 触发内核默认 **SWIOTLB 预留 64 MiB**（`software IO TLB: mapped ... 64MB`），MemTotal 比纯 `-m 1G` 的 VM 少 64 MiB；`swiotlb=0` 可能收回但未验证安全性。仅在收尾报告中向用户提一句即可。

## 仓库规约（必须遵守，见 AGENTS.md）

`rm`/`cp` 被 alias `-i` → 一律 `rm -f`/`\cp -f`；`make -C <仓库根> <目标>`；杀进程只用 `dev/killproc.sh`（裸 `pkill -f` 会杀掉自己）；冒烟只看退出码，不接管道 tail；root 跑完留意 `build/state/ublk-daemon.{sock,pid}` 残留；Unix socket 路径要短。内核/daxfs 改动流程、模板重建约束见 AGENTS.md 对应节。

## 建议的下一步（阶段 5 起点）

1. 阶段 5：AGENTS.md/README 重写（各 ≤150 行）、docs 外移；顺带清掉 README 里指向已删套件的旧段落（见「阶段 3 提交与要点」#3）。
2. 每完成一个阶段跑一次 `make smoke-all`。
3. 若在 arm64+KVM 机器上：补做阶段 2 遗留（OSWorld 采样/产物抽取走 agent，见「阶段 2 提交与遗留」#3）。

## Suggested skills

- `handoff`（再次交接时）
- 无其他特定 skill 需求；调试 guest 用本文件的「仓库规约」+ AGENTS.md。

## 关键文件索引

- 设计与决策：本文件 + AGENTS.md（已更新为 lab 口径，但验证 playbook 一节的改写在本次会话末刚做完、未经完整复读校对）
- lab：`lab/{arch,agent,vm,host,ublk,tools,cli,bench}.py`、`lab/tests/{__init__,runner,common}.py` + 8 个套件模块
- OSWorld：`dev/osworld/{common,sampler,report,stages,smoke}.py` + `dev/osworld-smoke.py` 薄壳（使用手册在薄壳 docstring）；微基准 `guest/helpers/daxfs-bench.c`
- agent 三端协议：`guest/agent.c` / `crates/asdax/src/agent.rs`（单测 45 全过）/ `lab/agent.py`
- 产品测试：`crates/asdax/tests/{agent_smoke,cow_isolation_smoke}.rs` + `tests/common/mod.rs`
- 调试脚本（gitignore 区，可删）：`build/poc-agent/`（`dsess.sh` 私有 serve 会话、`qmp.py`）、`build/timing*.py`
