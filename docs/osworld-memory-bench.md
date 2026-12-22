# OSWorld 多沙箱内存对比实验（bench 协议）

配套轨迹回放项目（suite）检出在本机
`/home/nashzhou/code/agent-workload-benchmark-suite`（`--stage` 命令以该路径作
第一个位置参数，仅提供 `agent_replay` runner 代码）。单轨迹回放与 `--stage ab`
的操作手册分别在 [osworld-single-trace.md](osworld-single-trace.md) 与
[verification-playbook.md](verification-playbook.md)；本文是固定并发窗口的
N 沙箱内存对比协议。

仓库自带的 `traces/osworld/` 已包含 ARM64/x86 各 18 条轨迹（与 suite 的
`artifacts/osworld/traces/` 逐字节一致），x86_64 宿主自动选用 `replays-x86` 池；
`image-map.json` 默认把全部轨迹绑定到同一个 `osworld` 模板，
统一 harness（`dev/osworld-smoke.py` 或 `dev/replay-bench.py --dataset osworld`）跑 bench 时会
自动按当前模式写出指向对应模板的 `benchmark-image-map.json`。

## 维护中的入口：osworld-smoke ab（或统一入口 replay-bench）

ublk vs daxfs（或任意 2..3 种模式）的并发对比直接用维护中的 harness，
模板构建、per-mode image map、guest/host/QEMU/PSS 采样、对比报告全部自动。
代码在共享引擎 `dev/replaybench/`（OSWorld 参数封装在 `profiles/osworld.py`），
下面两条命令等价（`dev/osworld-smoke.py` 是保留 `OSWORLD_*` 环境变量的兼容薄壳）：

```bash
dev/osworld-smoke.py --stage ab ...
dev/replay-bench.py --dataset osworld --stage ab ...
```

```bash
S=/home/nashzhou/code/agent-workload-benchmark-suite
I='swr.cn-north-4.myhuaweicloud.com/kunpeng-ai/osworld-official-amd64:latest'
R=build/osworld-smoke/runs/osworld-ab-ublk-daxfs

sudo -E env "PATH=$PATH" "HOME=$HOME" dev/osworld-smoke.py --stage ab "$S" "$I" -o "$R" \
    --ab-modes ublk,daxfs --base-count 1 --ratios 1,2 --repeats 3

# 三个模式一次对比：ublk（基线）、pmem、daxfs 各自与 ublk 比
R=build/osworld-smoke/runs/osworld-ab-all
sudo -E env "PATH=$PATH" "HOME=$HOME" dev/osworld-smoke.py --stage ab "$S" "$I" -o "$R" \
    --ab-modes ublk,pmem,daxfs --base-count 1 --ratios 1,2 --repeats 3
```

- `ab` 自动构建 `--ab-modes` 各模式对应的模板（`osworld-smoke[-ublk|-daxfs]`，
  `--rebuild` 强制重建），以相同参数先后跑各组 bench 并出
  comparison.json/md 与 charts。节省 = 基线 − 实验组、按实验组分别计算
  （comparison.json schema 2.0：批次按模式名存绝对值，savings 按实验组嵌套），
  基线 = `--ab-modes` 第一个。
- 每组 `--repeats` 次并交替执行（ab 内部已交替）；guest 内存与并发选取看宿主
  余量：OSWorld 桌面镜像 guest 内存较大，31 GiB 级宿主从 base-count 1、
  ratios 1,2 起步，逐步加到内存预算顶格，对比两种模式各自能承载的并发数
  （daxfs 共享 page cache 的超分收益）。

## 原始 runner 流程（suite 侧手工编排）

如需 suite 原生 `developer bench`（固定测量窗口 + prewarm），从同一个 OSWorld
Docker 镜像分别构建 `osworld-ublk` 和 `osworld-daxfs` 模板（模板名经 ab 构建
后已存在于本仓库），再生成两份对应的 image map（把本仓库
`traces/osworld/image-map.json` 的值整体替换为模板名即可）：

```bash
D=/path/to/agentsandbox-dax
python -m benchmark.agent_replay.runner developer bench \
  --api-url http://127.0.0.1:8000 \
  --mode continuous \
  --base-count 4 --ratios 1 \
  --trajectory-dir "$D/traces/osworld" \
  --image-map /tmp/osworld-daxfs-map.json \
  --prewarm-concurrency 2 \
  --warmup 60s --duration 10m \
  --sandbox-metrics --metrics-interval-sec 2 \
  --no-observability-per-vm \
  --output-dir benchmark/agent_replay/report/runs/osworld-daxfs-n4
```

对 `ublk` 使用相同参数和独立输出目录，建议测试 `N=1,2,4`，每组至少重复三次并
交替执行顺序。不要在测量时使用 `--drop-caches-every`。

## 比较口径

固定窗口内比较（ab 报告已内置这些通道）：

- `MemTotal - MemFree`：包含 page cache 的宿主机实际占用；
- `MemTotal - MemAvailable`：不可直接回收部分的近似值；
- guest `mem_used/mem_cache`（envd /metrics + agent vsock 双通道）；
- QEMU 分 VMA RSS/PSS（`pmem_lower`/`pmem_upper`/`pmem_backing`）与 backing
  文件 fincore；
- 随 N 增长的每沙箱边际内存，而不只是单个峰值。

当前 suite 的 per-VM 监控只识别 Firecracker，因此上面的最小流程使用
`--no-observability-per-vm`。`osworld-smoke ab` 没有此限制（它从
`build/state/sandboxes/<id>/` 的 PID 文件直接采 QEMU 与 ublk 进程）。

不要仅凭 QEMU RSS 或宿主机 `Cached` 判断收益：共享页会重复计入各 QEMU 的 RSS，
而 DAX 将缓存移到宿主机后，宿主机 `Cached` 反而可能升高。
