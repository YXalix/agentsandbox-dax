# OSWorld 多沙箱内存对比实验（bench 协议）

配套轨迹回放项目位于 `/root/openEuler/agent-workload-benchmark-suite`。
单轨迹回放与 `--stage ab` 的操作手册分别在
[osworld-single-trace.md](osworld-single-trace.md) 与
[verification-playbook.md](verification-playbook.md)；本文是固定并发窗口的
N 沙箱内存对比协议。

其中 `artifacts/osworld/traces/` 已包含 ARM64/x86 各 18 条轨迹，`image-map.json`
默认把全部轨迹绑定到同一个 `osworld` 模板。测试时应从同一个 OSWorld Docker 镜像
分别构建 `osworld-ublk` 和 `osworld-pmem`，再生成两份对应的 image map。

建议使用 suite 的 `developer bench --mode continuous`：它先把 N 个沙箱全部就位，
再进入固定测量窗口，避免不同轨迹陆续结束导致实际并发数变化。基本形式为：

```bash
python -m benchmark.agent_replay.runner developer bench \
  --api-url http://127.0.0.1:8000 \
  --mode continuous \
  --base-count 4 --ratios 1 \
  --trajectory-dir artifacts/osworld/traces \
  --image-map /tmp/osworld-pmem-map.json \
  --prewarm-concurrency 2 \
  --warmup 60s --duration 10m \
  --sandbox-metrics --metrics-interval-sec 2 \
  --no-observability-per-vm \
  --output-dir benchmark/agent_replay/report/runs/osworld-pmem-n4
```

对 `ublk` 使用相同参数和独立输出目录，建议测试 `N=1,2,4,8`，每组至少重复三次并
交替执行顺序。不要在测量时使用 `--drop-caches-every`。

主要比较固定窗口内的：

- `MemTotal - MemFree`：包含 page cache 的宿主机实际占用；
- `MemTotal - MemAvailable`：不可直接回收部分的近似值；
- guest `mem_used/mem_cache`；
- 随 N 增长的每沙箱边际内存，而不只是单个峰值。

当前 suite 的 per-VM 监控只识别 Firecracker，因此上面的最小流程使用
`--no-observability-per-vm`。若要分析 QEMU PSS 和共享页，需要先扩展
`benchmark/agent_replay/observability/spotbox_monitor.py`，从
`build/state/sandboxes/<id>/` 的 PID 文件采集 QEMU 和 ublk COW 进程。

不要仅凭 QEMU RSS 或宿主机 `Cached` 判断收益：共享页会重复计入各 QEMU 的 RSS，
而 DAX 将缓存移到宿主机后，宿主机 `Cached` 反而可能升高。
