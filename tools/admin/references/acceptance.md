# WY 真实验收

先核实目标环境和实际运行的提交/镜像摘要。优先验收站；只有本次发布有明确例外时使用生产。

```sh
python3 scripts/admin.py --base-url https://site.acceptance.chat.chatshare.tv \
  acceptance-preflight --credentials-file /absolute/private-wy.json
```

文件是本机权限 600 的 JSON，字段 `username`、`password`。不把值交给模型，不从聊天收密码；工具用一次性会话核对身份和有效档位并退出，不污染管理员会话。必须由操作者核对文件对应已经授权的 WY。该命令只验证密码通道和业务权益；`browser_required` 不是通过。

可以用 `--base-url` 和独立的 `--state-dir` 调用 `acceptance-register`，通过终端输入。密码预检成功后保存为对应目录中的 `wy-resource.json`，权限 600，绑定该站点。后续 `acceptance-preflight` 可以省略文件参数。

商业站独立 Skill 身份的目录显示 `skill_qa_seat=true` 时，可用 `qa-seat open <UUIDv4> --account-id <完整账号ID>`。以同一个 UUID 查询 `qa-seat status`，测试结束后 `qa-seat close` 并确认 `released`。开放前会使用已登记的验收站 WY 预检。如使用自定义资源目录，传入 `--credentials-file`。验收站在 WY 的同源浏览器会话中消费一次性入口。借位状态 `offered` 表示已经交付入口，真实回复和刷新仍要在浏览器验证。

没有权益时，先预检商业池。借现网空席位只能验证现网；保持原运行实例、独立测试绑定、容量计入账本、用完归还，不挪正式权益。候选站需要独占可借账号的受支持交接。没有交接能力、账号已占用或者需要复制登录态时，候选真实链路记受阻，不走 SQL、管理员提权或复制 Cookie。不能长期预留可售号。

真实流程用本机日常 Chrome 后台打开目标域名，由 WY 正常密码登录，从「我的服务」进入实际测试权益，发一条唯一合成短消息，确认回复出现在页面且刷新回到同一对话。关闭本轮页面和临时会话，归还新增借位，回查账本与原绑定。不退出原有浏览器会话，不扣款，不读客户正文，不把票据或会话写进证据。报告目标制品、提交、各阶段状态、发送/详情请求号、归还结果；失败不自动重发，预检、合成和现网基线都不能替代候选版验收。
