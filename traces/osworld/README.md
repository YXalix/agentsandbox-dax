# OSWorld 轨迹数据（自包含）

本目录保留仓库自带的 OSWorld 原始轨迹数据（x86_64 与 aarch64 各 18 条，`replays-x86/`、
`replays-arm/` 下为 `<uuid>.replay.json`），由统一基准 `tracebench` 的 OSWorld 场景直接使用：

```bash
python3 -m tracebench --dataset osworld
python3 -m tracebench --dataset osworld --all-traces --backends daxfs,pmem,ublk --baseline ublk
```

完整协议、默认参数（4G / manifest `smp`=2 vCPU / `disk` 8G、默认 customize 脚本、共享单模板与
`prepare.sh` 验收规则）与 `--keep-delays` 用法见
[../../docs/trace-bench.md](../../docs/trace-bench.md)。

## 目录布局

- `trajectory_dirs`（在 `manifest.json` 内）：架构到轨迹目录映射（`x86` → `replays-x86`，`arm64` →
  `replays-arm`），`tracebench` 按宿主架构解析该映射选择轨迹池。
- `replays-x86/`、`replays-arm/`：各 18 条轨迹。第一条动作通常是
  `bash /opt/osworld/prepare.sh --task <uuid>`，其后是 `pyautogui` GUI 操作与末尾
  `printf '%s\n' OSWORLD_DONE`；两池 `delay_time` 一致（每条轨迹合计约 400–838 秒），其中 6 条
  （`manifest.json` 中 `arch_specific=true`）点击坐标或录制元数据按架构不同。
- `manifest.json`：轨迹目录映射 `trajectory_dirs`、各 guest 架构默认 OCI 镜像（`images.x86_64` / `images.aarch64`）、历史默认模板名、
  `memory`（4G）/`smp`（2）/`disk`（8G）默认值与逐条步数/延迟索引。`tracebench --dataset osworld`
  直接使用这里的 `images` 与 `memory`/`smp`/`disk` 默认值，模板使用自己的 `stb-` 前缀共享模板。
- `image-map.json`：历史 18 条轨迹到 `osworld` 模板名的映射记录（数据文件）。

`tracebench/customize/osworld-rootfs.sh` 是 `tracebench` OSWorld 场景默认使用的 rootfs 定制脚本（去除镜像
自带 `/swapfile`、放宽桌面/prepare 等待到 300 s）；`dev/osworld-customize-rootfs.sh` 保留了指向它的符号
链接，因此旧 OSWorld 模板 `meta.json` 的 `build.argv` 仍可被 `make rebuild-templates` 重放。
