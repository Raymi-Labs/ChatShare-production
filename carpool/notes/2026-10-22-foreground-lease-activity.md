# 前台活动续期与10分钟提醒

用户于2026-10-22批准：前台真实打字、点击、滚动续期；挂机和心跳不续期；10分钟醒目提醒、15分钟且无运行任务才回收。本轮主Agent实施，不新增委派。

已确认的事故：目标会话两次idle回收均在最后任务完成901/906秒后，无跨回收时刻的运行任务。旧实现只记录任务开始/结束，未记录阅读页面上的真实交互。用户无响应不能证明没有阅读，只作为既定回收策略的条件。

实现：复用带文档绑定的/__chatshare/tab-binding，GET只读idle_seconds/running，POST同源且当前授权有效才更新服务端activity_at。内部接口要求entry key；过期、释放、跨账号/席位不能续期。没有客户端时间、重新分配或迁移历史。running任务仍阻止回收。

浏览器仅接收isTrusted且可见页面的keydown/input/pointerdown、按住指针移动、wheel/touchmove；不监听scroll（程序滚动也可能是trusted）。最多每15秒上报一次，“继续使用”可立即上报。没有后台续期、重放、持续心跳续期。提醒由服务端状态驱动，15秒轮询粒度；10分钟起显示剩余时间和按钮，运行任务期间不提示回收。失败不伪造成功、旧响应不覆盖更新的状态。长期打字末次续期最多落后15秒，10分钟预警提供操作机会。

验收契约：真实SQLite与服务端时钟599/600、899/900/901；同源/绑定/内部鉴权负例；已释放不能复活；长任务保护；心跳/隐藏/合成事件不续期；多标签共享数据库时间；真实Chrome公网可见提醒、真人输入续期、刷新可用。通过隔离测试账号调整服务端activity_at模拟空闲，不等待15分钟，不修改真实用户席位。保留原始终态/回收日志；Android/iOS实机不在本轮证明内。

发布计划：v3.4.15仅更新site/mirror，无schema变化、worker/runtime/DNS不变。部署前备份env/compose/SQLite；回滚仅恢复v3.4.14镜像、保留新业务数据。

## 已完成证据

v3.4.15 / 5f81c26edfacef4bee4f618523788bef9e959d46已部署，完整版本/镜像/回退见唯一RELEASE_PLAN。
命令（carpool cwd）：`PYTHON_DOTENV_DISABLED=1 PYTHONPATH=.:../mirror-mvp /Users/Zhuanz/chat-mirror/carpool/.venv/bin/python -m pytest tests -q`，1255 passed/1 warning。
命令（mirror-mvp cwd）：`PYTHON_DOTENV_DISABLED=1 PYTHONPATH=. /Users/Zhuanz/chat-mirror/mirror-mvp/.venv/bin/python -m pytest tests -q`，1380 passed。
候选及生产均使用用户既有个人Chrome；服务端将本次测试lease设为605秒空闲，heartbeat不续期，10分钟提示出现；真实点击继续使用和候选真实输入成功续期。生产随后真实短回复、刷新成功，任务completed。数据库integrity/FK正常。桌面/移动视口截图留work/seat-expiry-20261022；并非Android/iOS实机测试。
旧已打开页面需保留草稿并手动刷新才能加载新版本，不强制刷新。没有原用户故障设备的远程访问，本次证明是同规则在受控新测试席位的重现及修复。
