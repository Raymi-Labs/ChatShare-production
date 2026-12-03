# 不可变槽位 worker

代码在 Docker 镜像内，使用 bridge 网络；不使用 host network，也不挂载可变宿主源码。
默认 `worker.py` 是 dry-run，不读取私有配置、不连 panel；`--apply` 才处理任务。
部署和五个 runtime 的完整步骤见 [Linux Chrome README](../../../deploy/linux-chrome/README.md)。

- `slot.sync` / `slot.probe` 同时记录 slot_jobs 和 jobs/job_items，共享租约令牌、结果与审计。
  同步周期 300 秒，快照距最后成功同步满 900 秒 stale；错误只保存受控代码。
- vm2api 仅调用 fleet-status、proxies、只读 VM、quota，并读取指定 pool 成员元数据。
  不调用 VM/proxy probe API（它们可能改调度或凭据），探活只经现有出口读 IP/时区。
- 每 VM 从 panel 代理生成唯一 egress；密码只在私有 egress.url，快照/页面/审计只含
  allowlist 字段。Chrome runtime 收到同一 egress 的私有配置，mirror 同源。
- sync、browser、export 三路独立循环，长导入不阻塞 5 分钟同步；browser 每轮至多五个子进程处理任务，各自数据库连接与 300 秒 deadline，同 VM Chrome
  任务串行、不同 VM 并行；租约失效的任务不能提交。全局文件锁防 worker 轮次重叠。
- `export` 仍走旧 slot_jobs 协议及 30 分钟限频，仅已导入 Linux Chrome 的账号可恢复。
  凭据版本、profile 归属、slot revision 和绑定版本共同防止跨号/过期导出。
- loop 每 30 秒运行一轮；不再使用 systemd timer。停用旧 timer 后才启动新容器。
- 配置是 0600 JSON。部署 target 的 bridge 网关、worker/routes 中 bridge_host 与
  `chatshare-host-relay.service` 必须相同。relay 只监听私有 bridge 网关和指定 API 端口，
  拒绝其他来源，不开放原始 VNC/CDP/SOCKS。

## 本地检查与构建

```sh
# cwd: repo root; local build only (Linux Docker daemon required)
docker build --platform linux/amd64 -f carpool/deploy/chatshare-slot-worker/Dockerfile \
  --build-arg RELEASE_REVISION="$(git rev-parse HEAD)" -t chatshare-slot-worker:slot-console-v2 .
# Preview only; does not read config or open sockets
PYTHONPATH=carpool PYTHON_DOTENV_DISABLED=1 python3 carpool/deploy/chatshare-slot-worker/worker.py
python3 carpool/deploy/chatshare-slot-worker/host_relay.py
```

正式发布使用 RELEASE-SET.md 的 immutable tag、registry digest 和成套 manifest，不直接
部署本地可变标签。当前镜像 schema capability 为 19–28。公益槽位管理使用同一worker的`slot.manage`通道，
私有宿主controller配置与动态relay见[运行环境说明](../../../deploy/linux-chrome/README.md#公益槽位管理执行器)。回退先停新 worker，只恢复兼容 manifest；
不自动降 schema，不删除任务、映射批次、profile 或业务数据。
