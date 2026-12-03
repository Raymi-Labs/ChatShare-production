# 双答案选择存不下去：`paragen_submission` 被墙拦

状态：implemented（源码已改、本地测试通过；未部署）
日期：2026-11-23

## 现象

乘客在商业站打开一个产出过两个候选回答的会话，点「我更喜欢这个选项」，
页面红字 `无法保存你的选择。请重试。`

## 证据

商业生产镜像（`commercial-production-mirror`，`quota-off-8c54c0de`）自己的
`safe.access` 日志，同一分钟：

```
02:36:55,946 200 GET  /backend-api/conversations/6b02923b-6224-83ea-a026-8e779e85b9f3
02:36:57,284 200 GET  /backend-api/conversation/6b02923b-6224-83ea-a026-8e779e85b9f3
02:37:00,880 403 POST /backend-api/paragen_submission
02:37:04,247 403 POST /backend-api/paragen_submission
02:37:06,295 403 POST /backend-api/paragen_submission
02:37:26,459 403 POST /backend-api/paragen_submission
02:37:27,561 403 POST /backend-api/paragen_submission
02:37:30,759 200 POST /backend-api/conversation/implicit_message_feedback
```

七天内全站 `paragen_submission` 恰好 5 次 403，全部落在这 90 秒里，说明
这条路径平时不出现，只有走到「选择候选」时才发。会话本体读得到（200），
所以不是历史隔离把会话藏了。

同一时间窗内其他 403（`pages/mentions/inbox`、`v1/initialize`、
`codex/notification/subscriptions` 等）是长期噪音，与本次无关。

## 排除掉的错误方向

- `POST /backend-api/image-gen/message-select`：入口 nginx 上实测
  `70 "POST 200`（access.log.1）。我最初误读成 70 次 403，已纠正。
  它与本问题无关，也没有被拒。
- 会话历史隔离（histidx）：`conversations/<id>` 与 `conversation/<id>` 都是
  200；本次故障窗口内没有 `resource_not_owned`。

## 改动

`mirror/policy.py` 的 `PLUS.writes` 增加精确路径 `backend-api/paragen_submission`
（`PRO` 由 `PLUS` 派生自动继承；`FREE` 不加——双答案只出现在付费席位）。

放行的边界：

- **精确路径**，不加 `paragen_` 前缀。家族的其余成员一个都没量过；前缀会把
  `paragen_submission_status` 之类一并打开。
- 归属照旧判：body 里的 `conversation_id` 由 `resources_in` 抽出，
  `authorize_resources` 核对是否本席位所有，别人的会话仍然 403。
- 不跟着 `image-gen/` 那条走。`paragen` 是 parallel generation 的缩写，但不是
  生图专用：公开的接口反推（Shi/Zhu/Gu, arXiv 2607.07652 附录表 OA.1.2）
  把它记作客户端 A/B 打点面，覆盖图像、文件、Canvas、搜索和候选答案选择。

测试：`tests/test_policy_paragen_select.py`（6 项，含「未量过的 paragen 兄弟
路径仍拒」和「相邻的 settings/accounts/codex/auth 仍拒」）；全量 1871 项通过。

## 未验证

- 上游收到这条 POST 后回什么，本机没有实测过——镜像此前从未转发过它，
  所以没有任何一次真实的 `upstream_status`。**部署后必须用真实浏览器走一次
  「选择候选」，看它是不是 200 且选择被记住。**
- 只放了提交那一步。如果选择之后前端还要调别的未测量路径，走查会再暴露。
