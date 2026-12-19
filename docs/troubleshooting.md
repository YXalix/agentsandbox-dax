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
