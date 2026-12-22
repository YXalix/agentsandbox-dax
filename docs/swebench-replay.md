# SWE-bench 轨迹回放

两条路径：

1. **单轨迹 A/B 对拍**（正确性）：`traces/swe-bench/` 自带 55 条轨迹 +
   `dev/replay.py`，同一轨迹在 ublk 与 daxfs 模板各跑一遍逐步对拍 rc/stdout/stderr，
   用法见 [../traces/swe-bench/README.md](../traces/swe-bench/README.md)。
2. **高并发性能测试**（吞吐 / ublk vs daxfs / 共享 page cache 超分收益）：
   本文的 runbook。轨迹池（`traces/swe-bench/replays/`）与 per-mode image map
   （由 `dev/swb-image-maps.py` 从 `manifest.json` 生成）都在本仓库；外部
   `agent-workload-benchmark-suite` 只提供 `agent_replay` runner 代码，对着
   本仓库的 `asdax serve` 用 `developer bench` 固定测量窗口跑。

## 前置

- 本仓库 `make artifacts release` 已完成（`target/release/asdax` 存在）；
  下文用 `D` 表示本仓库检出路径，`SUITE` 表示 suite 检出路径（仅取 runner）：

  ```bash
  D=/path/to/agentsandbox-dax
  SUITE=/path/to/agent-workload-benchmark-suite
  ```

- suite runner 依赖：

  ```bash
  cd "$SUITE"
  uv venv benchmark/agent_replay/.venv
  uv pip install --python benchmark/agent_replay/.venv/bin/python \
    -r benchmark/agent_replay/requirements.txt
  ```

- 采数前把宿主 governor 切 performance（见 verification-playbook 的纪律节），
  并留意 `free -g` 的 MemAvailable：guest 4 GiB/沙箱，31 GiB 级宿主机从
  base-count 2–4 起步。

## 1. 构建模板（daxfs 与 ublk 各一组）

模板名与轨迹的绑定由 `traces/swe-bench/manifest.json` 驱动：每条轨迹一对——
`swb-*`（daxfs）与 `swb-*-ublk`（ublk 基线），共 55 对。构建参数与既有模板
meta.json 记录一致：`--memory 4G --smp 2 --disk 20G --accel kvm`（ublk 另带
`--lower ext4`，daxfs 带 `--lower erofs --overlay-pool`，默认 4G、manifest 可逐条覆盖；
daxfs 只以非压缩 EROFS 作 `mkdaxfs` 输入中间层，不接受 ext4 rootfs 产物）。镜像按 manifest
从 registry 直拉（凭据沿用 docker 配置），已拉过的 lower 走缓存。

```bash
# daxfs 组：swb-* × 55
sudo -E python3 dev/swb-templates.py --mode daxfs --jobs 2

# ublk 组：swb-*-ublk × 55
sudo -E python3 dev/swb-templates.py --mode ublk --jobs 2
```

- 两组一次建完：省略 `--mode`（等价于上面两条顺序执行）。
- 断点续跑：已存在的模板自动跳过；内核或 QEMU 变更后模板必须重建
  （模板绑定内核 Image 与 QEMU，旧快照不可复用）：
  `sudo -E python3 dev/swb-templates.py --force`。
- 预览（免 root）：`python3 dev/swb-templates.py --dry-run`。
- 单条调试：`--only <轨迹 stem>`；`--jobs` 控制并行度（每次构建都要拉镜像 +
  起快照 VM，本机建议 2）。

## 2. 启动 asdax serve

```bash
sudo -E target/release/asdax serve --listen 127.0.0.1:8000 --port-range 20000-40000
```

serve 需要 root（ublk/loop 挂载）。并发数受 port range 宽度限制（每沙箱一个
hostfwd 端口 + 一个 vsock cid），默认 20000-40000 足够。健康检查：
`curl --noproxy '*' -fsS http://127.0.0.1:8000/health` 返回 `ok`。

## 3. bench：developer bench 固定测量窗口

轨迹 → 模板的绑定从本仓库 `traces/swe-bench/manifest.json` 生成（键为轨迹
文件名，免 root，不改动外部 suite 检出）：

```bash
python3 "$D/dev/swb-image-maps.py"          # 写入 $D/build/replay/image-maps/
python3 "$D/dev/swb-image-maps.py" --check  # 校验已有映射与 manifest 一致
```

- `build/replay/image-maps/image-map-daxfs.json`：55 条 → `swb-*`
- `build/replay/image-maps/image-map-ublk.json`：55 条 → `swb-*-ublk`
- `build/replay/image-maps/image-map-verify-{daxfs,ublk}.json`：单轨迹验证集
  （默认 `vaskoz__dailycodingproblem-go-763`，`--verify-stem` 可换）

`--trajectory-dir` 直接传 `$D/traces/swe-bench`：目录内的 `dataset.yaml` 让
runner 自动进入 `replays/` 子目录，不会把同层的 `manifest.json` 误读成轨迹。

为什么用 `developer bench` 而不是 plain `bench`：SWE-bench 单条轨迹 median
≈ 20 min，整轨迹跑完再换下一轮（plain bench）一个 wave 数小时；developer bench
先把首轮沙箱**快进定位**到随机中轨迹步（前缀命令真实执行、跳过思考延迟，受
`--prewarm-timeout` 约束），全部就位 + 0–30s 错锋 + `--warmup` 沉淀后打开
`--duration` 固定窗口。窗口内命令按记录的 `delay_time` 实时放，完成的任务循环
取下一条轨迹保持并发恒定，关窗后按 `--destroy-batch-size` 分批销毁。测的是
**稳态并发负载**下的吞吐与内存。

### 3.1 daxfs 组

```bash
cd "$SUITE"
export E2B_API_KEY=local
benchmark/agent_replay/.venv/bin/python -m benchmark.agent_replay.runner developer bench \
  --mode continuous \
  --api-url http://127.0.0.1:8000 \
  --base-count 4 --ratios 1,2 \
  --trajectory-dir "$D/traces/swe-bench" \
  --image-map "$D/build/replay/image-maps/image-map-daxfs.json" \
  --prewarm-concurrency 2 \
  --warmup 30s --duration 10m \
  --no-observability-per-vm \
  --command-timeout-sec 900 --request-timeout-sec 300 \
  --output-dir benchmark/agent_replay/report/runs/swe-asdax-daxfs
```

### 3.2 ublk 组

与 daxfs 组**完全相同**的参数，只换 image map 和输出目录：

```bash
benchmark/agent_replay/.venv/bin/python -m benchmark.agent_replay.runner developer bench \
  --mode continuous \
  --api-url http://127.0.0.1:8000 \
  --base-count 4 --ratios 1,2 \
  --trajectory-dir "$D/traces/swe-bench" \
  --image-map "$D/build/replay/image-maps/image-map-ublk.json" \
  --prewarm-concurrency 2 \
  --warmup 30s --duration 10m \
  --no-observability-per-vm \
  --command-timeout-sec 900 --request-timeout-sec 300 \
  --output-dir benchmark/agent_replay/report/runs/swe-asdax-ublk
```

两组**交替**执行（ublk/daxfs/ublk/…），每组至少 3 次重复，不要分开集中在
一天的不同时段跑。

## 4. 对比口径与要点

- 并发 = ratio × base-count 个槽位轮转 55 条轨迹池；首轮每槽随机定位到一条
  轨迹的中点，之后整轨迹循环。超分收益看 ratio 2 相对 ratio 1 的吞吐/内存
  变化：daxfs 的共享 page cache 使同样的宿主内存能托起更多并发——对比两组在
  **相同并发数**下的 host `MemTotal-MemFree` / 每沙箱边际内存，以及**相同内存
  预算**下各自能承载的并发数。
- `--no-observability-per-vm` 必加：per-VM 序列只认 Firecracker，asdax 是
  QEMU；host 级 /proc 时序（`observability/` + 根目录
  `host-metrics-window.csv`：mem_used_gb/mem_cached_gb/sandboxes_running/
  ublk_devices 等）保留，这是对**比的主通道**。不要加 `--sandbox-metrics`：
  它的 envd 采集依赖 suite 自有 sandbox 对象的 `envd_api_url`（stock e2b
  SDK 没有，静默跳过），逐步 guest /proc 采样也不导出到 developer bench
  产物——guest 内部 mem_used/mem_cache 走 asdax 侧工具（如 osworld-smoke
  的 agent vsock 通道），或在 suite 侧扩展 QEMU 感知后再加回。
- 测量时不要加 `--drop-caches-every`（会把 page cache 收益恰好抹掉）。
- 结果分析：`observability/` host 指标时序 + `ratio-summary.csv` /
  `task-outcomes.csv` / `step-latency.csv`（逐步耗时分布）/ 根目录
  `host-metrics-window.csv`，按 `START_TIME`/`END_TIME` 窗口切片（suite 提供
  `report.window_slice` 离线切片）；两组按同一 ratio 对齐比较。
- 首轮定位失败的沙箱会记账并立刻释放名额补位；某条轨迹反复定位失败先按
  「单轨迹调试」排查。窗口内 rc 非零不算失败——回放忠实于原轨迹（探索性
  命令的非零退出属正常），只看吞吐与资源曲线。
- 冒烟（不建沙箱、秒级）：`developer bench --mode continuous --mock
  --base-count 2 --ratios 1 --duration 15s ...`（同 trajectory-dir/image-map）。
- image map 必须覆盖轨迹池的**每一条**轨迹（runner 拒绝未绑定的轨迹）；
  小规模验证用 `--trajectory "$D/traces/swe-bench/replays/<stem>.replay.json"`
  代替 `--trajectory-dir`（配 `image-map-verify-{daxfs,ublk}.json`）。

## 5. 真实验证记录（2026-12-21，x86_64 + KVM，本机）

按本文流程真实跑通的最小闭环（完整 55 对模板构建即第 1 节命令，属耗时批量
操作未全量执行；其余 53 对经 `--dry-run` + 一致性脚本校验）：

- **模板构建**：`sudo -E python3 dev/swb-templates.py --only vaskoz__dailycodingproblem-go-763 --force --jobs 1` 真实重建 daxfs + ublk 各 1 个（OCI lower 缓存命中，5 s/2 s，built=2 failed=0），绑定当前内核 Image（18:08）与 QEMU。
- **serve**：`sudo -E target/release/asdax serve --listen 127.0.0.1:8000 --port-range 20000-40000`，`/health` 返回 ok；沙箱亚秒就绪（daxfs 0.98 s、ublk 0.21 s）。
- **真实 developer bench（两组均 RC=0，trial status=ok）**：单轨迹池
  （`--trajectory` + `dev/swb-image-maps.py` 生成的 `image-map-verify-{daxfs,ublk}.json`）、base-count 2、
  ratio 1、窗口 5 min、warmup 30s：
  - daxfs：首轮定位 start_step=15/2（随机中点快进生效），窗口内 4 次
    assignment（2 completed + 2 关窗 interrupted，failed=0），75 步采样；
  - ublk：定位 start_step=18/10，5 次 assignment（3 completed + 2
    interrupted，failed=0），85 步采样；
  - 产物（`benchmark/agent_replay/report/runs/swe-verify-{daxfs,ublk}/`）：
    `ratio-summary.csv`、`task-outcomes.csv`、`step-latency.csv`、
    `host-metrics-window.csv`（1 Hz，含 sandboxes_running=2、ublk_devices=2）、
    `observability/metrics.jsonl`。
- **方向性 host 内存 sanity（单轮、2 沙箱、小轨迹，不作结论）**：窗口内
  mem_used_gb 两组均 ≈4.2–4.4；daxfs host mem_cached 峰值 23.9 vs ublk
  17.7——共享 lower 缓存命中宿主 page cache 的方向符合预期，正式结论待
  全量模板 + 正式并发扫测。
- **清理验证**：serve 收到 TERM 后「destroying all sandboxes → all sandboxes
  destroyed」，端口关闭；`build/state/sandboxes` 清空；root 拉起的
  ublk-daemon 退出后残留的 root 属主 `ublk-daemon.sock/.pid` 已删除（
  root 冒烟后必查项，见 AGENTS.md）。
- 验证中确认的坑（已写入上文要点）：`--trajectory-dir` 要求 image map 覆盖
  整池（runner 拒绝未绑定轨迹），小规模验证须用 `--trajectory <file>`；
  `--sandbox-metrics` 在 asdax 上静默无效。

## 单轨迹调试

```bash
(cd "$SUITE" && E2B_API_KEY=local benchmark/agent_replay/.venv/bin/python \
  -m benchmark.agent_replay.runner run \
  --mode continuous \
  --trajectory "$D/traces/swe-bench/replays/vaskoz__dailycodingproblem-go-763.replay.json" \
  --template swb-vaskoz-dailycodingproblem-go-763 \
  --api-url http://127.0.0.1:8000 \
  --request-timeout-sec 300 --command-timeout-sec 900 \
  --output-dir benchmark/agent_replay/report/runs/asdax-smoke)
```

期望：沙箱亚秒就绪、33 步全部执行、`replay-result.json` 里 `succeeded=true`。
非零退出若与原轨迹逐字一致（如探索尚未创建的目录），属忠实回放而非环境错误。

前提：恢复后的 virtio-pmem flush 依赖 `patches/qemu/0002`；改 QEMU 或内核后
模板必须 `--force` 重建（见 [kernel-patches.md](kernel-patches.md)）。
