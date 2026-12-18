# swe-bench 轨迹（自包含）

仓库自带的 SWE-bench 回放轨迹，与 6 个自维护模板配套：每条轨迹经
`manifest.json` 绑定到一对模板（daxfs 主名 + `-ublk` 基线）及其 OCI 来源，
模板的构建参数同时记录在各自 meta.json 的 `build` 字段里
（`make rebuild-templates` 可从模板自身记录重放）。

| 轨迹 | 步数 | 模板 | 镜像 |
| --- | --- | --- | --- |
| `kubernetes-sigs__cloud-provider-azure-892` | 99 | `swb-kubernetes-sigs-cloud-provider-azure-892[-ublk]` | `swerebench-x86-kubernetes-sigs-cloud-provider-azure:v1.0.0` |
| `vaskoz__dailycodingproblem-go-763` | 33 | `swb-vaskoz-dailycodingproblem-go-763[-ublk]` | `swerebench-x86-vaskoz-dailycodingproblem-go:763-75b96f3` |

## 回放

```bash
sudo -E uv run --with e2b==2.46.0 python3 dev/replay.py \
    --trajectory vaskoz__dailycodingproblem-go-763
```

一次回放 = 同一轨迹在 ublk（基线）与 daxfs 两个模板上各跑一遍，
逐步对拍 rc/stdout/stderr（`compare.csv`），结果与 serve 日志落在
`build/replay/runs/<轨迹>-<时间戳>/`。`--modes ublk` 可只跑基线，
`--image/--name/--overlay-pool/--memory` 可覆盖 manifest 值。
镜像源与拉取凭据沿用 docker 配置；模板缺失时自动按 manifest 里的
镜像构建（等价于 `make rebuild-templates` 的逐模板视图）。
