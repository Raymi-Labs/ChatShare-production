# OVH 报表源码快照

这里保存 2026-12-02 从 OVH 的 `/opt/chatshare-bot` 核对后复制的 `report.py`、`action_digest.py`、`contracts.py` 和 `notify.py`。接手人可依这些文件确认宿主机报表与仓库开发版本的区别。源码通过语法检查。生产投递由现有 systemd 单元管理，日报和周报的定时器当前均停用。

编辑或恢复发送前，先确认只读数据源和报表是否会带出客户信息。在隔离环境使用合成数据预览，检查展示口径与日志，再按[运维报表说明](../README.md)发布。QQ 凭据和发送目标在 `/etc/chatshare-bot/bot.env`，由服务器和 QQ 管理员管理。
