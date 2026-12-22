# OSWorld 轨迹（自包含）

仓库自带的 OSWorld 回放轨迹池（x86_64 与 aarch64 各 18 条、每池合计 342 步，
与外部 `agent-workload-benchmark-suite` 的 `artifacts/osworld/traces/` 逐字节一致）。
与 SWE-bench 不同，OSWorld 全部轨迹共用同一个桌面镜像模板，因此没有逐轨迹镜像映射；
统一 harness（`dev/osworld-smoke.py` 或 `dev/replay-bench.py --dataset osworld`，共用
`dev/replaybench/` 引擎）默认直接从本目录读取轨迹，外部 suite 只提供
`benchmark/agent_replay` runner 代码。

## 目录布局

- `dataset.yaml`：`trajectory_dirs` 架构映射（`x86` → `replays-x86`，`arm64` →
  `replays-arm`），runner 与本仓库 harness 共用同一份解析口径。
- `replays-x86/`、`replays-arm/`：各 18 条 `<uuid>.replay.json`。每条第一步是
  `bash /opt/osworld/prepare.sh --task <uuid>`，其后是 `pyautogui` GUI 操作；两池
  步数与 `delay_time` 完全一致，其中 6 条（`manifest.json` 中 `arch_specific=true`）
  的点击坐标或录制元数据按架构不同。
- `image-map.json`：全部 18 条绑定到 `osworld` 模板名；统一 harness 跑 bench 时在
  run 目录生成 `benchmark-image-map.json` 指向当前模式的
  `osworld-smoke[-ublk|-daxfs]`。
- `manifest.json`：各 guest 架构默认 OCI 镜像（`x86_64` → `-amd64:latest`，
  `aarch64` → `-arm64:no-opencv`）、三种模式默认模板名与逐条步数/延迟索引。

## 模板与运行

默认构建参数：`--memory 4G --smp 2 --disk 8G`（KVM 由 `/dev/kvm` 自动选择），
`dev/osworld-customize-rootfs.sh` 默认去掉镜像自带 `/swapfile` 并放宽桌面/prepare
等待到 300 s。三种模式默认模板名：`osworld-smoke`（pmem）、`osworld-smoke-ublk`、
`osworld-smoke-daxfs`（固定 `--backing-pmem`）。

```bash
S=/path/to/agent-workload-benchmark-suite
# 单轨迹全流程（镜像缺省按 guest 架构取 manifest.json；--mode 可换 ublk / daxfs）
dev/osworld-smoke.py "$S" --mode daxfs

# 多轨迹 A/B（2..3 个模式，首个为基线；这里三模式一次对比）
dev/osworld-smoke.py --stage ab "$S" -o build/osworld-smoke/runs/osworld-ab \
  --ab-modes ublk,pmem,daxfs --base-count 2 --ratios 1,2,4 --repeats 1
```

单轨迹 runbook 见 [../../docs/osworld-single-trace.md](../../docs/osworld-single-trace.md)，
多沙箱内存对比协议见 [../../docs/osworld-memory-bench.md](../../docs/osworld-memory-bench.md)。
