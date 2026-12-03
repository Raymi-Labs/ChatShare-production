# 独立验收的凭据刷新与本机代理

- 公益运行版本的 `public_st_import.token_value` 只接受纯 ST，商业候选还支持完整 session JSON。自动化先查实际运行版本，将 JSON 内的 sessionToken 在受限内存中提取，不把完整 JSON 直接交给旧导入器。错误原因只输出固定代码。
- 跨独立测试库同步验证后的账号凭据时，凭据的 binding_revision 必须与账号一致；同时同步捕获的 fingerprint、client_profile_source、client_profile_at。漏同步会使准入安全拒绝，不能通过放松 serviceability 检查解决。生产修复走既有同账号 repair 事务，保留任务、归属和代理。
- macOS 的 HTTPX `trust_env=True` 会继承系统代理，未必来自 shell 环境变量。本机真实 socket 测试可能收到代理返回的空502而未抵达应用。生成下载测试改为 `trust_env=False` 后，同场景2项通过，全套1448通过（8f19e8ac）。只影响测试客户端，不改生产网络配置。
- 真实 Chrome SPA 可能保留隐藏与当前两个 contenteditable；输入后应核对当前实际草稿，断言失败不等于已经发送，不可直接重输导致重复请求。

证据：`work/mirror-acceptance/mirror-pro-refresh.log`（失败）、`download-direct.log`、`mirror-pro-refresh-final.log`（通过）；账号身份与 ST 不记入本文。
