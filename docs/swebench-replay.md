# SWE-bench 轨迹回放

仓库自带 55 条轨迹与逐轨迹镜像绑定（`traces/swe-bench/`）。有三条互补路径：

1. **统一回放 / 压测 / A/B harness（推荐）**：`dev/replay-bench.py --dataset swe-bench`
   （完整协议见 [replay-bench.md](replay-bench.md)）。模板构建与复用检查、image map、serve
   启停、guest vsock `/proc` 与 host/QEMU/fincore 采样、两种 bench 模式（`developer` 固定窗口 /
   `bench` 整轨迹批次）、`comparison.json/md/html` 与图表全自动，产物全在本仓库。
2. **单轨迹跨模式正确性对拍**：`dev/replay.py` 用 e2b SDK 把同一轨迹在 ublk 与 daxfs
   各跑一遍，逐步比对 rc/stdout/stderr（输出 `compare.csv`），用法见
   [../traces/swe-bench/README.md](../traces/swe-bench/README.md)。它的自动建模板同样用
   daxfs `--backing-pmem`。
3. **suite 原始 runner 手工编排**：下面第 2 节保留手工命令作为底层参考，日常对比建议用第 1 节。

**模式与模板口径**：SWE-bench `daxfs` 默认采用仓库主推的 `--backing-pmem` 形态
（`--lower erofs --backing-pmem --overlay-pool <manifest overlay_pool>`，`memory` 默认取
manifest，`disk` 默认 20G），`ublk` 为 `--lower ext4` COW rootfs。模板名与 manifest 对应：
daxfs 为 `entry["name"]`，ublk 为 `<name>-ublk`，pmem（可选）为 `<name>-pmem`。早期不带
`--backing-pmem` 构建的同名 daxfs 模板与当前内存模型不同，统一 harness 会在 `template_status`
里检测到 `backing_pmem` 不符并自动重建（显式 `--stage build` 总是 `--force` 重建）。

## 前置

- `make artifacts release` 已完成或让 `--stage build` 自动跑；`target/release/asdax` 存在。
- 外部 `agent-workload-benchmark-suite` 检出路径（只取 `benchmark/agent_replay` runner 代码）：
  ```bash
  S=/home/nashzhou/code/agent-workload-benchmark-suite
  ```
- 统一 harness 自动创建并维护 runner venv（SWE-bench 默认 `build/replaybench/venv`，
  可用 `--venv` 覆盖）。正式采数前切 performance governor（见 verification-playbook 纪律节），
  guest 4 GiB/沙箱，31 GiB 宿主从 `base-count` 2、`ratios 1,2` 起步。

## 1. 统一 harness 路径

### 1.1 快速 A/B（`developer bench`，默认模式）

首轮沙箱快进到随机中轨迹步，全部就位 + 错锋 + `--warmup` 后开 `--duration` 固定窗口，窗口内按
`delay_time` 实时放样，关窗时 `interrupted` 属正常。SWE-bench `developer bench` **默认保留
录制延迟**（不传 `--skip-delays`），guest 内存来自 vsock agent 每 0.5s `/proc` 采样，内存物理分摊看
QEMU VMA PSS。

```bash
sudo -E python3 dev/replay-bench.py --dataset swe-bench "$S" \
  --stage ab --ab-modes ublk,daxfs --bench-kind developer \
  --base-count 2 --ratios 1,2 --repeats 3 \
  --warmup 30s --duration 10m --prewarm-timeout 1h \
  -o build/swe-bench/runs/swb-dev-ab

# 小规模先冒烟：--only 指定 stem（可重复）或 --limit N 取前 N 条，--jobs 控制建模板并行度
sudo -E python3 dev/replay-bench.py --dataset swe-bench "$S" \
  --stage ab --ab-modes ublk,daxfs \
  --only vaskoz__dailycodingproblem-go-763 --only vaskoz__dailycodingproblem-go-562 \
  --base-count 2 --ratios 1,2 --repeats 1 --duration 3m --warmup 10s \
  -o build/swe-bench/runs/swb-dev-ab-smoke
```

- `ab` 默认复用配置匹配、`backing_pmem`/`overlay_pool` 一致且快照不旧于当前 Image/QEMU 的模板；
  `--rebuild` 强制重建模板并清旧 bench，`--force` 只重跑 bench（模板不重建）。
- 全量 55 对构建是小时级操作；也可先用批量脚本只建模板（薄壳调同一 Profile）：
  `sudo -E python3 dev/swb-templates.py --jobs 2`（`--mode ublk`、`--only <stem>`、`--dry-run` 可用）。
- 也可把 `--ab-modes` 换成三模式 `ublk,pmem,daxfs`（首个为基线，其余分别与基线算 savings）。

### 1.2 单轨迹冒烟与整轨迹批次 bench

```bash
# 单轨迹真实回放（daxfs --backing-pmem 模板若缺会先 build）
sudo -E python3 dev/replay-bench.py --dataset swe-bench "$S" \
  --stage build --mode daxfs --only vaskoz__dailycodingproblem-go-763 \
  -o build/swe-bench/runs/swb-smoke
sudo -E python3 dev/replay-bench.py --dataset swe-bench "$S" \
  --stage replay --mode daxfs --only vaskoz__dailycodingproblem-go-763 \
  -o build/swe-bench/runs/swb-smoke

# 整轨迹批次 bench（--bench-kind bench；整轨迹跑完一个任务，默认保留延迟，调试可加 --skip-delays）
sudo -E python3 dev/replay-bench.py --dataset swe-bench "$S" \
  --stage bench --mode ublk --bench-kind bench --limit 2 \
  --base-count 2 --ratios 1,2 --repeats 1 \
  -o build/swe-bench/runs/swb-batch

# 离线重出 summary 与 comparison（免 root）
python3 dev/replay-bench.py --dataset swe-bench "$S" \
  --stage report -o build/swe-bench/runs/swb-dev-ab
```

验收口径：
- `replay`：`replay-result.json` `succeeded=true` 且宿主/QEMU/fincore 与 vsock agent 样本齐全。
  探索性命令非零退出不算失败。
- `developer` bench：runner 退出码 0，`ratio-summary.csv` 每行 `error_status == "ok"`，采样齐全。
  非零命令 rc 忠实于原轨迹，看吞吐（`throughput_tasks_per_sec` = 窗口内完成任务数/窗口秒、
  `throughput_commands_per_sec` = 窗口采样命令数/窗口秒）与内存/CPU 曲线，不把非零 rc 当失败。
- `bench`：所有 `replay-result.json` `succeeded=true` 且采样齐全。

对比阅读：`comparison.json`（schema 2.0，`savings = 基线 − 实验组`；注意吞吐类 savings 为负才表示
实验组吞吐更高）、`comparison.md`、`comparison.html`（自包含图表）。

## 2. 手工 suite runner 流程（底层参考）

不想用统一 harness 时可手工调用 suite。先构建模板（缺省 daxfs + ublk 两组；daxfs 带
`--backing-pmem`）并生成静态 image map：

```bash
sudo -E python3 dev/swb-templates.py --mode ublk --jobs 2
sudo -E python3 dev/swb-templates.py --mode daxfs --jobs 2

python3 dev/swb-image-maps.py          # 写入 build/replay/image-maps/
python3 dev/swb-image-maps.py --check
```

- `build/replay/image-maps/image-map-{daxfs,ublk}.json`：55 条全池映射（文件名与历史一致）。
- `image-map-verify-{daxfs,ublk}.json`：单轨迹验证集（默认 `vaskoz__dailycodingproblem-go-763`，
  `--verify-stem` 可换）。
- `sudo -E target/release/asdax serve --listen 127.0.0.1:8000 --port-range 20000-40000`
  起服务（`curl --noproxy '*' -fsS http://127.0.0.1:8000/health` 返回 ok）。
- 在 suite 目录（`uv venv benchmark/agent_replay/.venv` +
  `uv pip install ... -r benchmark/agent_replay/requirements.txt`）运行：

```bash
D=/path/to/agentsandbox-dax
cd "$S"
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
  --output-dir benchmark/agent_replay/report/runs/swe-manual-daxfs
```

手工模式注意事项：
- `--no-observability-per-vm` 或 `--no-observability`：suite per-VM 序列只认 Firecracker；suite 的
  host 级 `observability/` 在 QEMU 下只有部分字段。要完整的 QEMU 分 VMA PSS、fincore、guest `/proc`
  时序与跨模式 savings 报告，直接用第 1 节的统一 harness。
- 不要加 `--sandbox-metrics`（developer bench 不导出其结果）或 `--drop-caches-every`（抹掉共享缓存收益）。
- 全池 `--trajectory-dir traces/swe-bench` 要求 image map 覆盖整池；小池用 `--trajectory <file>`
  或统一 harness 自动生成的子集池。
- 单轨迹调试：`python -m benchmark.agent_replay.runner run --mode continuous --trajectory ... --template ...`
  （`run` 支持 `--sandbox-metrics` 与逐步 `replay-result.json`）。

## 3. 历史验证记录（2026-12-21）

早期手工 `developer bench` 闭环（当时 daxfs 模板为 `--overlay-pool` 非 `--backing-pmem` 形态）：
单轨迹 `vaskoz__dailycodingproblem-go-763`、base-count 2、ratio 1、窗口 5 min、warmup 30s，
daxfs 与 ublk 两组 runner 均 RC=0、`ratio-summary.csv` `status=ok`、首轮随机中点定位生效
（`start_step` 随机），产物含 `ratio-summary.csv`、`task-outcomes.csv`、`step-latency.csv`、
`host-metrics-window.csv` 与 `observability/metrics.jsonl`；serve 收到 TERM 后销毁全部沙箱并退出。
当前统一 harness 的小规模实测记录见 `docs/replay-bench.md` 或提交说明。
