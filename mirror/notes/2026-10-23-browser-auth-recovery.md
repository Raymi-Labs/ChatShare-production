# 浏览器误入官方登录路径

用户授权根据“同一Mac某浏览器跳auth，换浏览器正常”排查，定位后直接修复部署。

在用户本机现有Chrome、有有效席位的同一profile中，后台新标签打开 /auth/login，真实复现返回套餐禁用JSON。生产24小时日志还发现12条该路由403（事件可能重复，不等于12用户），以及无有效席位302/401；无法将这些请求与Mac反馈准确绑定。不能断言初次跳转一定由Cookie、扩展或浏览器版本引起。

最小修复：仅公益chat origin、GET/HEAD auth/login及尾斜杠、原有完整席位鉴权通过后提供本地恢复页。返回聊天仍走正常首页；重新进入公益站仍走正常席位准入。不会放行官方认证/退出接口、替换账号、自动循环跳转、清Cookie/storage或重发任务；query参数不进入链接。失效席位保持原首页引导/API401，旧标签绑定保护不变。没有伪造官方会话。

RED真实ASGI测试2项403失败，1项权限负例通过；修复后局部25项通过。最终完整测试和生产Chrome结果另追加。部署仅mirror，site/worker/runtime/数据schema保持原状。备份、回退见promote_v3_4_25.py及rollback_v3_4_25.py。

这次修复的是可复现的auth登录路径死路，不承诺消除所有上游失登、429或浏览器插件造成的跳转。不能把“Mac平台不兼容”标作已证实根因。

## 实际发布与验收

已发布v3.4.25 / 9432ccf9978c6df1288225196cc0849cba236753；mirror镜像sha256:07b92079dea8d7d5c89bf2e5711f4ad3bb746705637d1ca0f6095dcbdd4cc526。site保持v3.4.24，worker不变。完整mirror1432 passed/86.72s；准确镜像内入口/鉴权/标签绑定25项通过。独立公网候选零账号部署及健康通过，不冒充真实上游验收。

用户现有常用Chrome同profile、同席位、同测试标签：发布前auth/login显示套餐403；发布后刷新恢复页成功，真人点击“返回聊天”后composer可用；真实发送合成验证消息，收到“恢复验证通过。”。证据work/browser-auth-recovery/before.png、after-recovery.png、production-chat-success.png及chrome-result.json。测试标签随后关闭，原有标签保留，未清Cookie或storage。

生产精确SHA、restart0、schema34 integrity ok，采样启动后Traceback/执行快照/恢复证据重试均0。发布前备份production/releases/v3.4.25；rollback preview通过，未执行回退。既有Mac用户工单保持待处理，不宣称确认其实际个案根因；Chrome证明登录死路可恢复，不等于Safari/Firefox实机或所有浏览器差异均已解决。

附加刷新检查：刷新后短时采样retained=false、composer=false，随后关闭测试标签；没有充分等待或取得错误原因，因此刷新重开未验证通过，不以此判定新的根因，也不计入本次通过项。
