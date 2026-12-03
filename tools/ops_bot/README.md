# 运维日报

`report.py daily` 只读预览行动摘要，`daily --full` 只读查看旧版口径，`weekly` 保持原格式。定时 `daily --send` 先写按美东日期固定的脱敏快照，再用宿主现有 `notify.py` 发摘要与后台链接。确认 QQ 返回消息 ID 后记账，同日不会再次发送。若 QQ 已接收但响应未到或记账失败，先人工核对群消息再重试。实时告警与现有定时不变。`snapshot` 显式保存 SSD 耐久历史。`metrics.py` 原子更新现有 BOT 聚合快照；失败数据为 null，`collection_errors` 列出采集源，不输出异常原文。

本地回归：`.venv/bin/python -m pytest -q tools/ops_bot/test_reports.py`。应用相关测试见 `docs/DEVELOPMENT.md`。

部署源码到 `/opt/chatshare-bot`，保留 `notify.py`、配置、history、open_items 原样。替换前校验远端脚本未被他人改动，备份原脚本并原子替换。日报窗口：付费使用美东昨日自然日（DST 可为25小时），遥测使用截止最近整点的24个完整小时；公益任务按近24小时启动批次分完成/失败/取消/未结束。旧 `metrics` 字段保留兼容别名，`semantics` 给出真实含义；异地备份确认未知时不再借本地 mtime 充数。

先部署管理员读取端，再更新发送端。给 site 只读挂载 `/opt/chatshare-bot/daily-reports:/ops-report-data:ro`，设置 `CHATSHARE_OPS_REPORT_DIR=/ops-report-data`。目录 root:10001、02750，快照 0640，发送账本 0600；不要挂载 BOT 的其他目录。验收使用独立合成快照，不向生产群试发。`daily --preview-snapshot` 只写单独的未投递预览，不占用未来定时发送。回退先恢复旧发送入口，再恢复 site，保留快照与现有业务数据。

过期预占不占席位但保留晚付补位；过期权益拒绝访问但保留历史/续费。日报不以清理红字为目的修改数据库。健康总数包含未探测账号，旧数据不证明当前状态。SSD percentage_used 是耐久消耗，不是封号/故障概率，也不能可靠线性推算剩余天数。

历史遥测不改写，旧版入口可能含正常 WS 关闭与重复拒绝。新版本按 `ws` 分类独立记录握手状态及 close code，正常1000/1001不算失败；无 close 证据仍算未确认异常。安全拒绝保留原因阶段及 trace span，但只有一个终态进入 HTTP 入口统计。日志保留 trace/request、阶段、原因、上游与客户端状态、流终态及异常类型，不保存提示词、回答、凭据或任意异常原文。

本地 policy/seat/capacity 拒绝不能归为上游登录失败。入口 duration 包含整条请求实际耗时。健康初始化10秒、探测25秒以内返回部分诊断，区分 bootstrap/page/token/identity/plan/egress 超时；采集端40秒断开不再丢掉具体阶段。未完成核验不是账号健康，也不是账号被封。

本地固定错误类别必须同时经发送与接收白名单传输并落盘，不能在 wire 阶段降为 unknown。跨版本先更新 control 接收端，再更新 mirror。历史 unknown 不能据此反推分类。
