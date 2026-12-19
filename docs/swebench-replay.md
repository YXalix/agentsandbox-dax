# SWE-bench 轨迹回放

两条路径：

1. **仓库自闭环**（推荐起点）：`traces/swe-bench/` 自带轨迹 + 模板 manifest + 驱动器 `dev/replay.py`，
   同一轨迹在 ublk 基线与 daxfs 各跑一遍逐步对拍。用法与模板对照表见
   [../traces/swe-bench/README.md](../traces/swe-bench/README.md)，断言口径见
   [verification-playbook.md](verification-playbook.md)。
2. **外部 `agent-workload-benchmark-suite`**：55 条轨迹的集合原样跑在本仓库的服务上，本文其余部分
   讲这条路径。

## 外部套件回放（以 `vaskoz__dailycodingproblem-go-763` 为例）

每条轨迹按 `image-map.json` 绑定一个 `swb-*` 模板，rootfs 即镜像本身做成的共享 erofs pmem，
写入落在每沙箱的 ext4-DAX upper（`--mode pmem --lower erofs --upper-pmem`）。

构建模板（镜像从 registry 直拉，不经 Docker）：

```bash
target/release/asdax template build \
  --image 'swr.cn-north-4.myhuaweicloud.com/kunpeng-ai/swerebench-arm64-vaskoz-dailycodingproblem-go:763-75b96f3' \
  --name swb-vaskoz-dailycodingproblem-go-763 \
  --mode pmem --lower erofs --upper-pmem \
  --memory 4G --smp 2 --disk 8G
```

在套件仓库准备依赖，用 runner 对着本仓库服务回放：

```bash
cd /path/to/agent-workload-benchmark-suite
uv venv benchmark/agent_replay/.venv
uv pip install --python benchmark/agent_replay/.venv/bin/python \
  -r benchmark/agent_replay/requirements.txt

E2B_API_KEY=local benchmark/agent_replay/.venv/bin/python \
  -m benchmark.agent_replay.runner run \
  --mode continuous \
  --trajectory artifacts/swe-bench/traces/replays/vaskoz__dailycodingproblem-go-763.replay.json \
  --template swb-vaskoz-dailycodingproblem-go-763 \
  --api-url http://127.0.0.1:8000 \
  --request-timeout-sec 300 --command-timeout-sec 900 \
  --output-dir benchmark/agent_replay/report/runs/asdax-smoke
```

期望结果：沙箱亚秒就绪，33 步全部执行，任务目录 `replay-result.json` 里 `succeeded=true`。
TCG 实测 213 秒完成（含轨迹原始思考时间，KVM ARM 基准 244 秒）；两条非零退出（探索尚未创建的
`day378`、go 拒绝 `*_test.go` 文件名）与原轨迹逐字一致，属于忠实回放而不是环境错误。

两点前提：恢复后的 virtio-pmem flush 依赖 `patches/qemu/0002`（改 QEMU 后模板必须 `--force`
重建，见 [kernel-patches.md](kernel-patches.md)）；以上是 TCG 功能验证，内存与速度对比需在 KVM
机器上按 `--accel kvm` 重建模板复测。
