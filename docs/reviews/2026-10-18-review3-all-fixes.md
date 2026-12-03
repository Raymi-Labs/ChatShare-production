# Review 3 全量修复（Codex 执行记录）

- 模型：gpt-6-astra，reasoning xhigh
- 基线：0ec018fe
- 分支：codex/review3fix-all
- 说明：Codex 的最终报告原文如下；提交由主会话补做。

# Review 3 全部 31 项修复报告

基线：`0ec018fe`。工作树：`/Users/Zhuanz/chat-mirror/.claude/worktrees/codex-review3fix-all`。分支：`codex/review3fix-all`。执行日期：2026-10-18。

## 交付状态

31 项均有对应代码或文档改动。**不能按用户要求宣称全部完成**：Git 元数据不可写，无法完成阶段提交或清洁工作区；4.3 的三服务真实制品与隔离环境验收未完成；两套全量仍有环境相关失败，且新增向导升档测试最终全量失败。代码、测试及补丁均保留，未删除/跳过测试。

四份事实报告已通读：`/tmp/review3-admin-full.md`、`/tmp/review3-runtime-full.md`、`/tmp/review3-regression-a-full.md`、`/tmp/review3-regression-b-full.md`。
全过程由主 Agent 执行，未启动子 Agent/project-leader/独立 review。未部署、连接生产、读取真实凭据、调用真实上游/支付、启动真实 Chrome/VNC 或 push。迁移 0001–0017 未改，只修改未部署的 0018。

## 31 项映射

下表节点省略参数后缀时指该函数全部参数实例。除另有说明，结果以定向测试及最终全量中对应节点未失败为依据。合成 HTTP/进程边界不等于真实上游或浏览器验收。

| finding | 修改文件/函数与行为 | 新增或强化测试 nodeid | 实际结果 |
|---|---|---|---|
| 1.1 B01 P1 | `mirror/cookie_checkpoint.py::CheckpointJar` 用 account/version/origin 标识持久状态；`pool.py::_build` 仍按 binding 重建 Gate。旧格式同凭据版本拒绝回落，要求重验。 | `mirror-mvp/tests/test_cookie_checkpoint.py::test_binding_change_keeps_current_cookies_and_retires_old_writer[delete]`<br>`mirror-mvp/tests/test_cookie_checkpoint.py::test_binding_change_keeps_current_cookies_and_retires_old_writer[rotate]`<br>`mirror-mvp/tests/test_cookie_checkpoint.py::test_legacy_binding_checkpoint_requires_new_credential_version` | 通过；本地合成数据/网络边界 |
| 1.2 B02 P1 | `export_validation.CapturedCookies`、`import_validation.validate`、`accounts.put_credentials_on`、`chrome_imports.commit_on`、`Jar/CheckpointJar` 全程保留绝对 expires，确认/首次使用/恢复时剔除过期项；0018 增加 cookie_expires。 | `mirror-mvp/tests/test_import_validation.py::test_validation_preserves_rotated_expiry`<br>`mirror-mvp/tests/test_cookie_checkpoint.py::test_initial_expiry_survives_first_service_and_restart`<br>`carpool/tests/test_review3_transport.py::test_capture_expiry_is_preserved_until_commit` | 通过；本地合成数据/网络边界 |
| 1.3 B03 P1 | `deploy/linux-chrome/service.py::maintain` 获取 runtime.lock 后重新读取 current、期限和子进程。 | `carpool/tests/test_linux_chrome_runtime.py::test_queued_expiry_rechecks_replacement_under_lock` | 通过；本地合成数据/网络边界 |
| 1.4 B04 P1 | `Runtime.usable/maintain/open/export` 检查四个必要进程；清理 WebSocket、其余进程、bridge/current，拒绝复用失活会话并允许重新 open。 | `carpool/tests/test_linux_chrome_runtime.py::test_dead_child_releases_session_and_all_resources[0]`<br>`carpool/tests/test_linux_chrome_runtime.py::test_dead_child_releases_session_and_all_resources[1]`<br>`carpool/tests/test_linux_chrome_runtime.py::test_dead_child_releases_session_and_all_resources[2]`<br>`carpool/tests/test_linux_chrome_runtime.py::test_dead_child_releases_session_and_all_resources[3]` | 通过；四种进程退出及实际 open 函数恢复均覆盖，进程/bridge/HTTP 为替身，未启动 Chrome/VNC |
| 1.5 B05 P2 | `mirror/upstream.py::probe` 保留 plan_status/plan_error；`carpool/health.py::classify` 区分 429、5xx、网络错误；`slots.recover_on` 不为这些状态恢复凭据。 | `mirror-mvp/tests/test_probe.py::test_plan_probe_retains_transient_failure[429]`<br>`mirror-mvp/tests/test_probe.py::test_plan_probe_retains_transient_failure[503]`<br>`mirror-mvp/tests/test_probe.py::test_plan_probe_retains_transient_failure[timeout]`<br>`carpool/tests/test_review3_transport.py::test_plan_failure_never_queues_credential_recovery` | 通过；本地合成数据/网络边界 |
| 1.6 B06 P1 | `chrome_transport.request` 整体 asyncio.timeout 包住读取与退出；`chrome_worker.chrome_job` 限制剩余租约；`job_deadline.deadline` 限制 POSIX 单线程宿主任务。 | `carpool/tests/test_review3_transport.py::test_slow_drip_has_total_deadline_and_closes_response`<br>`carpool/tests/test_review3_onboarding.py::test_chrome_job_deadline_discards_proof_and_next_sync_runs` | 通过；本地合成数据/网络边界 |
| 1.7 B07 P2 | `CheckpointWriter` 独占持久目录至 Pool 退出，同进程重复 writer 也拒绝；active token 撤销旧 Gate 的写权，不同凭据版本使用不同文件。 | `mirror-mvp/tests/test_cookie_checkpoint.py::test_second_writer_rejected_even_in_same_process`<br>`mirror-mvp/tests/test_cookie_checkpoint.py::test_binding_change_keeps_current_cookies_and_retires_old_writer[delete]`<br>`mirror-mvp/tests/test_cookie_checkpoint.py::test_disk_restart_rotation_deletion_expiry_and_version_isolation` | 通过；本地合成数据/网络边界 |
| 2.1 3A A01 P1 | `console/batch.py::require_classification`、`console/views.py::save_config` 禁止 tier 旁路；统一向导保留 slot tier、上游 proof、版本检查。 | `carpool/tests/test_review3_onboarding.py::test_http_admin_cannot_bypass_verified_binding[config-pro]`<br>`carpool/tests/test_review3_onboarding.py::test_http_admin_cannot_bypass_verified_binding[tier-pro]`<br>`carpool/tests/test_review3_onboarding.py::test_wizard_tier_change_requires_upstream_proof_and_current_version[True]`<br>`carpool/tests/test_review3_onboarding.py::test_wizard_tier_change_requires_upstream_proof_and_current_version[False]` | 通过；本地合成数据/网络边界；新增 wizard True 参数定向通过但最终全量失败，详见剩余失败，不能标记该补证验收通过 |
| 2.2 3A A02 P1 | `console/batch.py` 对 slot/profile 账号拒绝批量 egress；非绑定账号原子更新 egress/client_egress 与版本。 | `carpool/tests/test_review3_onboarding.py::test_http_admin_cannot_bypass_verified_binding[egress-socks5h]`<br>`carpool/tests/test_review3_onboarding.py::test_http_admin_cannot_bypass_verified_binding[egress-http]` | 通过；本地合成数据/网络边界 |
| 2.3 3A A03 P1 | `chrome_imports.require_profile_on/require_preview_on/create_on`、`chrome_worker._chrome_job`、`slots.set_slot_on` 共用归属/预约检查；open、VNC、commit 再查版本。0018 约束 `(slot_id, profile_id)`。 | `carpool/tests/test_review3_onboarding.py::test_profile_ownership_checked_before_open[False]`<br>`carpool/tests/test_review3_onboarding.py::test_profile_ownership_checked_before_open[True]`<br>`carpool/tests/test_review3_onboarding.py::test_wizard_tier_change_requires_upstream_proof_and_current_version[True]` | 通过；本地合成数据/网络边界；新增 wizard True 参数定向通过但最终全量失败，详见剩余失败，不能标记该补证验收通过 |
| 2.4 3A A04 P1 | `slot_observability.begin_on/guard_on/save_on/fail_on` 使用数据库单调代次；`chrome_worker.sync/probe` 事务内校验代次/租约/取消；总截止时间限制长同步，不使用秒级时间判顺序。 | `carpool/tests/test_review3_onboarding.py::test_observation_generation_fences_success_and_failure`<br>`carpool/tests/test_review3_onboarding.py::test_sync_completion_order_cannot_revert_new_failure`<br>`carpool/tests/test_review3_onboarding.py::test_invalidated_host_jobs_do_not_publish` | 通过；本地合成数据/网络边界 |
| 2.5 3A A05 P2 | `slot_observability.SELECT/present` JOIN 当前 egress 并给出暂停/协议/IP/时区原因；`chrome_imports.require_slot_on` 使用同一 available 判断。 | `carpool/tests/test_review3_onboarding.py::test_selector_matches_admission_without_n_plus_one` | 四种阻断通过；列表查询数 <=2；可用槽位在导入测试中实际通过准入 |
| 2.6 3A A06 P2 | `slot_observability.list_on` 按 proxy_timezone 排序与过滤，空值最后，稳定 slot_id 次序。 | `carpool/tests/test_review3_onboarding.py::test_proxy_timezone_sort_filter_and_empty_order` | 通过；本地合成数据/网络边界 |
| 2.7 3C-a A01 P1 | `chrome_worker` 与宿主 `worker.export_facts_on/apply_export` 在网络前后及写事务内核验当前时间/owner/取消；proof 和 finish 同事务。失败发布的 open 做 close 补偿。 | `carpool/tests/test_review3_onboarding.py::test_invalidated_host_jobs_do_not_publish`<br>`carpool/tests/test_review3_onboarding.py::test_expired_export_never_captures`<br>`carpool/tests/test_review3_onboarding.py::test_write_lock_delay_rechecks_lease_inside_export_transaction`<br>`carpool/tests/test_review3_onboarding.py::test_chrome_job_deadline_discards_proof_and_next_sync_runs` | 通过；本地合成数据/网络边界 |
| 2.8 3C-a A02 P1 | 宿主 `worker.export_facts_on/apply_export` 固定 account/serving/binding/credential/slot revision 与出口事实，提交再核验；旧结果不新增凭据。 | `carpool/tests/test_review3_onboarding.py::test_auto_export_cas_and_transaction_time` | revision/route/paused/credential/lease/none 六个参数通过；未变更时只新增一个版本 |
| 2.9 3C-a A03 P1 | `slots.claim_next_on/defer_on` 按 VM 避让管理员会话；runtime 409/profile_busy 延期，保留 attempt 和 30 分钟期限；只按成功导出计恢复冷却。 | `carpool/tests/test_review3_onboarding.py::test_runtime_busy_defers_without_breaking_account`<br>`carpool/tests/test_review3_onboarding.py::test_busy_runtime_route_then_close_allows_single_recovery`<br>`carpool/tests/test_review3_onboarding.py::test_admin_vm_reservation_does_not_block_another_vm` | 通过；run_job 经实际 runtime ASGI 路由验证 busy→close→一次新凭据；另 VM 可 claim；未启动宿主 main 常驻服务 |
| 2.10 3C-a A04 P1 | 0018 profile identity 采用 `(slot_id, slot_webchat_id)`；兼容旧跨 VM 同名，不重命名目录/绑定；DEPLOY 提供冲突预检。 | `carpool/tests/test_migrations.py::test_0017_cross_vm_profile_names_remain_valid`<br>`carpool/tests/test_migrations.py::test_0017_upgrade_preserves_existing_credentials`<br>`carpool/tests/test_migrations.py::test_the_ledger_records_each_file_once` | 通过；新库完整迁移/二次迁移、0017 存量升级/二次迁移、空 profile/跨 VM 同名/同 VM 重复约束均验证；0001–0017 未改 |
| 2.11 3C-a A05 P1 | `serviceability.has_auth_material/eligible/SELECT` 统一最新版本 JSON、完整非空 session family、到期元数据；access-token-only 明确不支持；已预留后失效的付款持久结算。 | `carpool/tests/test_review3_onboarding.py::test_non_session_material_never_sells_and_paid_reservation_settles`<br>`carpool/tests/test_review3_onboarding.py::test_access_token_alone_is_not_a_supported_sale_credential` | 通过；本地合成数据/网络边界 |
| 2.12 3C-b B10 P2 | 0018 新 credential.binding_revision；`slots.set_slot_on` 重绑变 unverified；serviceability 检查验证绑定版本及槽位状态；成功导入写当前版本。 | `carpool/tests/test_review3_onboarding.py::test_rebinding_requires_credentials_for_current_binding`<br>`carpool/tests/test_review3_onboarding.py::test_wizard_tier_change_requires_upstream_proof_and_current_version` | legacy/linux-chrome 重绑均拒售，伪设 ready 仍拒售，重验新版本后恢复；plan mismatch 不升档 |
| 2.13 3C-a A07 P2 文档 | `carpool/DEPLOY.md` 增加 `schema_migrations WHERE version>=16` 的 name/checksum 只读查询，旧 0016 review ledger 必须人工处理，禁止改 checksum。 | 文档核对 + 0001–0017 git diff 检查 | 文档完成；目标库只读查询部署前执行，本轮未连接生产 |
| 3.1 3C-b B05 P1 | 0018 `entitlement_events` 统一稳定序号；`entitlements.replay_on` 按付款/补时事件时间与序号重放；`db._statements` 用 sqlite3.complete_statement 支持触发器。 | `carpool/tests/test_review3_orders.py::test_compensation_is_consumed_in_its_original_period`<br>`carpool/tests/test_review3_orders.py::test_same_second_event_sequence_survives_refund_replay` | 正/负补时、周期内/过期续费、同秒、退款/全退通过；原订单与升级测试通过 |
| 3.2 3C-b B06 P1 | `orders.create_upgrade_on` 为原地升级锁原车独享容量；pay_on 在 SAVEPOINT 内兑现，SoldOut 回滚权益修改并持久结算到账。 | `carpool/tests/test_review3_orders.py::test_in_place_quote_protects_capacity_from_other_orders`<br>`carpool/tests/test_review3_orders.py::test_pending_passenger_before_upgrade_requires_backing_capacity`<br>`carpool/tests/test_review3_orders.py::test_expired_upgrade_capacity_race_becomes_durable_settlement` | 通过；本地合成数据/网络边界 |
| 3.3 3C-b B07 P1 | `orders.complete_settlement_on`、`routes_admin` `/admin/orders/{id}/settlement-refund` 和后台模板增加完成动作；记录金额/时间/操作者/audit，幂等关闭待办，不重放权益。 | `carpool/tests/test_review3_orders.py::test_settlement_refund_is_audited_idempotent_and_does_not_replay_rights`<br>`carpool/tests/test_web.py::test_关单之后钱才到_没空位就转人工` | 业务动作、重复回调/退款、原权益不变通过；普通 paid refund 原测试通过；新增表单未做真实浏览器视觉验收 |
| 3.4 3C-b B09 P2 | `orders.pay_on` 将本单 account/seat 传给 `entitlements.extend_on`；重新分配优先兑现原预留，失效走结算。 | `carpool/tests/test_review3_orders.py::test_expired_renewal_fulfils_its_exact_reservation` | 通过；本地合成数据/网络边界 |
| 4.1 3C-b B01 P1 | `deploy/remote-deploy.sh::rollback_to` 固定目标 image ID；inspect/tag/compose/health 显式失败，running ID 必须等于目标 ID。 | `carpool/tests/test_review_deploy_script.py::test_rollback_condition_requires_the_requested_image` | 真实 Bash `if rollback_to ...` 形态：inspect/tag/compose/health/http/running 六种失败及成功分支通过，无 rolled-back 假成功 |
| 4.2 3C-b B02 P1 | `release_set.validate_manifest/compose_preflight/preflight/rollback` 首次 up 前绑定绝对路径、project/service/container、DB mount、environment/origins；核对镜像 role/protocol/schema；up 限定服务且 --no-deps。 | `carpool/tests/test_review3_release.py::test_compose_mismatch_refused_before_first_up`<br>`carpool/tests/test_review3_release.py::test_manifest_rejects_ambiguous_write_targets`<br>`carpool/tests/test_review3_release.py::test_generated_manifest_and_real_dockerfile_metadata_preflight` | 本地测试通过；错误目标修改数为0；Docker 调用为替身，真实 Compose preflight 未验收 |
| 4.3 3C-b B03 P1 (=3C-a A06) | 三个 Dockerfile 与 labels；`release_artifacts.py` build-publish/generate/load；固定 worker 镜像/loop；`release_probe.py` 两会话 entry/validate/隔离/完成发送；DEPLOY/RELEASE-SET 替换旧命令并传 environment。 | `carpool/tests/test_review3_release.py::test_generated_manifest_and_real_dockerfile_metadata_preflight`<br>`carpool/tests/test_review3_release.py::test_partial_apply_reports_each_actual_version`<br>`carpool/tests/test_review3_release.py::test_executable_protocol_probe_requires_complete_send` | 部分完成：生成真实格式 manifest 并校验实际 Dockerfile metadata；三镜像构建/registry digest 发布/隔离部署/真实协议发送未运行，不能标记验收完成 |
| 4.4 3C-b B04 P1 | `carpool/tools/run_e2e.py::main/prestate` 所有场景先 bind_environment；sid_dir 必须携带匹配的 environment.json，显式 descriptor 不再被忽略。 | `carpool/tests/test_review_e2e.py::test_complete_sid_directory_never_bypasses_environment` | site/chat/order × missing/wrong/production/absent 12 种均在浏览器/journey 前拒绝 |
| 4.5 3C-b B08 P1 | `tools/mutation_infra.py` pytest 分类协议覆盖 setup/call/teardown；`mutation_check.run_tests/check` 消费 sidecar、总超时与 infra 统计。 | `carpool/tests/test_review_mutation_runner.py::test_infrastructure_classification_in_all_phases`<br>`carpool/tests/test_review_mutation_runner.py::test_product_type_error_still_kills_mutant`<br>`carpool/tests/test_review_mutation_runner.py::test_mutant_infrastructure_never_increases_killed` | 通过；OSError/Timeout/subprocess deadline 不增加 killed，普通 TypeError 仍计产品失败 |
| 4.6 3C-b B11 P2 | 两个 mutate.sh 透传 `"$@"`；同步更新因本轮实现变化而失配的七条 mutation expression，未删除任何条目。 | `carpool/tests/test_review_mutation_runner.py::test_mutate_wrapper_preserves_arguments` | argv 捕获通过；两个 shell 实际 preflight 通过，carpool 304、mirror 102 项，zero stale；未运行完整变异杀伤矩阵 |
| 4.7 3C-a A08 P2 文档 | `carpool/deploy/RELEASE-SET.md` 增加两跳 nginx -T 过滤命令、real_ip/XFF 判据和只输出状态码的 20 KiB 合成头探针。 | 文档核对 | 文档完成；部署时待验证；未访问两个节点 |

## 保守决策与证据边界

- profile 身份按 `(slot_id, profile_id)`，slot_id 在现有运行时配置中代表 VM/隔离 runtime；跨 VM 同名允许。同 VM 同名归属/草稿冲突拒绝，不改旧目录或账号绑定。
- cookie 持久身份与 Gate 配置版本分离。遇到旧 binding-keyed checkpoint，不按文件时间猜“最新”，同凭据版本明确拒绝并要求重新导入 version+1；旧文件保留。此行为是升级兼容的显式失败边界。出口/绑定重新验证后才恢复可售资格。
- 凭据资格只支持完整 session cookie family 或现有 session_token 形态；只有 access token 明确不可售。商品页不请求上游。
- 长宿主任务使用 POSIX 单线程 signal deadline 和网络协程总 timeout，租约到期停止发布，不做无限续租。已被 runtime 接受但尚未返回 session_id 的 open 无法由调用方精确补偿，固定 session expiry 是最终清理边界；获得 session_id 后若发布失败则 close。capture 为只读，过期结果丢弃。
- 事件迁移对已有同秒历史采用“订单先于补时，再按业务 ID”的确定性顺序；新事件用同一数据库序号。退款移除此前购买时，保留既有回归要求的“首次剩余有效购买承接此前补时”语义；全退款仍不复活。
- 原地升级 pending hold 会暂时把原车容量视为独享；取消/到期后按原订单状态释放。已到账无法兑现时持久记录 refund_required，人工完成渠道退款后再调用结算完成动作。
- 三处原测试断言随用户明确要求更新：设备 cookie 改为完整 session cookie 验证“无独立 ST 仍可服务”；座位冲突改为 SoldOut 并追加数据库唯一索引的直接写入验证；晚到账无库存由 HTTP 400 改为确认收到款项的 HTTP 200，并验证持久结算、幂等及不新增权益。未减少不变量检查。
- B03 真实发布集合验收仍不完整。新增制品路径限定同 Linux 主机三个固定 Compose 服务，worker 代码在不可变镜像中；首次拓扑切换需要部署窗口，不能声称已兼容/迁移现有生产。旧宿主 systemd service 明确拒绝执行可变 Python，切换时需停用旧 timer。Docker daemon 连接被沙箱拒绝（`/Users/Zhuanz/.colima/default/docker.sock: permission denied`），本轮没有真实构建、registry digest 或三服务隔离部署证据。生成器测试使用合成 build metadata 和 Docker 观测替身，协议探针使用合成 HTTP；这些不是用户要求的最终真实验收。
- 自动恢复已覆盖 run_job→实际 runtime ASGI 路由、管理员 close、下一轮一次凭据及另一 VM 不受阻；未运行读取私有配置的宿主 main 常驻进程。新退款表单未做浏览器视觉验收。nginx 双跳与大请求头只交付部署检查清单，部署时待验证。

## 验证命令与原始统计

先运行 carpool，结束后再运行 mirror；无 xdist、无并行测试。定向验证通过 `/tmp/review3fix-run.py` 逐文件启动 pytest。全量命令未加 skip/xfail 或过滤：

```sh
# cwd: carpool/
PYTHON_DOTENV_DISABLED=1 PYTHONDONTWRITEBYTECODE=1 /Users/Zhuanz/chat-mirror/carpool/.venv/bin/python -B -m pytest -q -p no:cacheprovider -o addopts=
# cwd: mirror-mvp/
PYTHON_DOTENV_DISABLED=1 PYTHONDONTWRITEBYTECODE=1 /Users/Zhuanz/chat-mirror/mirror-mvp/.venv/bin/python -B -m pytest -q -p no:cacheprovider -o addopts=
```

首轮后只使用两轮修正/补证预算。第二轮主要补充简报指定的恢复路径测试，未修改生产逻辑；最终全量后不再开新修复轮。

| 轮次 | 项目 | 原始统计 | 完整日志 |
|---|---|---|---|
| initial | carpool | `4 failed, 867 passed, 1 warning in 50.85s` | `/tmp/review3fix-all-carpool-full-initial.log` |
| initial | mirror | `5 failed, 374 passed, 185 errors in 7.71s` | `/tmp/review3fix-all-mirror-full-initial.log` |
| round1 | carpool | `1 failed, 872 passed, 1 warning in 48.60s` | `/tmp/review3fix-all-carpool-full-round1.log` |
| round1 | mirror | `5 failed, 375 passed, 185 errors in 7.76s` | `/tmp/review3fix-all-mirror-full-round1.log` |
| round2 | carpool | `2 failed, 876 passed, 1 warning in 52.25s` | `/tmp/review3fix-all-carpool-full-round2.log` |
| round2 | mirror | `5 failed, 375 passed, 185 errors in 8.11s` | `/tmp/review3fix-all-mirror-full-round2.log` |

定向证据包括：cookie checkpoint 12 passed；import validation 14 passed；review runtime 12 passed；新增 onboarding 40 passed；新增 transport 5 passed；新增 orders 11 passed；新增 release 13 passed；migration 14 passed；review deploy 13 passed；review mutation runner 24 passed；review E2E 17 passed。Linux runtime 7 passed / 1 bind failed；mirror probe 7 passed / 6 bind errors。

静态检查：所有修改 shell 的 `bash -n`（carpool/mutate.sh、mirror-mvp/mutate.sh、deploy/remote-deploy.sh）通过；`git diff --check` 通过；0001–0017 与基线没有差异。两个 mutate.sh 原样执行 `--preflight --labels Q2D --snapshot`，在 preflight 阶段返回，不创建 worktree、不运行 pytest；carpool 304 / mirror 102 mutations valid、zero stale。这里只证明目录与参数，不报告全量 killed 数。

## 剩余失败的输出与判断

carpool 有两个剩余失败。其中 `tests/test_linux_chrome_runtime.py::test_bridge_preserves_remote_dns_and_requires_upstream_auth`，调用 asyncio.start_server 绑定 `127.0.0.1:0` 被系统拒绝。mirror 的 5 个 call 失败和大多数 setup error 同样出现在本地 FakeUpstream/uvicorn 绑定。原始输出：

```text
PermissionError: [Errno 1] error while attempting to bind on address ('127.0.0.1', 0): [errno 1] operation not permitted
```

部分 mirror setup 随后仅显示 `pytest_asyncio/plugin.py:558 AssertionError`，不是业务断言通过；对其中 `tests/test_entry.py::test_the_browser_cannot_name_its_own_seat` 单独复跑，得到 `SystemExit: 3`，stderr 明确是上述 bind 拒绝。证据 `/tmp/review3fix-mirror-fixture-isolated.log`。按文件复跑 entry/ledger_sync/multi/nobody 也重现相同初始化失败。判断为 uvicorn 启动失败后的 fixture 连带错误；受影响用例没有完成业务路径，不能排除解除沙箱后出现其他回归。

另一个 carpool 失败为：

```text
tests/test_review3_onboarding.py::test_wizard_tier_change_requires_upstream_proof_and_current_version[True]
carpool/chrome_imports.py:226: ValueError: verified_confirmation_required
```

该文件定向运行曾为 40 passed，但最终全量此节点失败。静态排查：测试的 imported() 调用 commit_on() 会排队 chrome.close；随后测试又在同一个 at 排队 chrome.validate，却只调用一次 claim_on()。claim_on 按 created_at,job_id 排序，job_id 为随机值，因此可能先领取旧 chrome.close，当前预览仍停在 validating。这是高置信测试调度假设问题，尚未通过失败库状态核实，不能作为业务正确性的最终证明；False 参数也可能因未执行验证而产生假阳性。下一步应让测试显式处理前置 close 并断言所领取任务的 kind/ref 后，再验证成功与拒绝路径。按用户最多两轮修正的上限，本轮不再修改或开第三轮。原测试文件、失败输出和假设均保留。

完整失败/错误 nodeid 保留如下，未把它们改成 skip 或声称通过。

<details><summary>carpool 最终全量原始 short summary</summary>

```text
=========================== short test summary info ============================
FAILED tests/test_linux_chrome_runtime.py::test_bridge_preserves_remote_dns_and_requires_upstream_auth
FAILED tests/test_review3_onboarding.py::test_wizard_tier_change_requires_upstream_proof_and_current_version[True]
2 failed, 876 passed, 1 warning in 52.25s
```

</details>

<details><summary>mirror 最终全量原始 short summary</summary>

```text
=========================== short test summary info ============================
FAILED tests/test_multi.py::test_the_public_connection_carries_no_credentials_even_when_the_template_has_them
FAILED tests/test_round2_lifecycle.py::test_outbox_storage_recovery_needs_no_new_claim[write]
FAILED tests/test_round2_lifecycle.py::test_outbox_storage_recovery_needs_no_new_claim[rename]
FAILED tests/test_round2_lifecycle.py::test_sync_constructed_outside_loop_starts_in_lifespan
FAILED tests/test_runner.py::test_the_configured_runner_host_is_what_gets_served
ERROR tests/test_admission.py::test_同席第三条并发发送被拒_而前两条照常 - Per...
ERROR tests/test_admission.py::test_流跑完之后还能再发 - PermissionError: [Er...
ERROR tests/test_consecutive_turns.py::test_three_completed_sends_keep_the_claimed_conversation
ERROR tests/test_entry.py::test_a_ticket_becomes_the_seat_the_carpool_named
ERROR tests/test_entry.py::test_the_browser_cannot_name_its_own_seat - Assert...
ERROR tests/test_entry.py::test_a_used_ticket_does_not_work_twice - Assertion...
ERROR tests/test_entry.py::test_a_refusal_says_what_to_do_next - AssertionError
ERROR tests/test_entry.py::test_an_empty_ticket_never_reaches_the_carpool - A...
ERROR tests/test_entry.py::test_the_mirror_authenticates_itself - AssertionError
ERROR tests/test_entry.py::test_an_unreachable_carpool_does_not_hand_out_a_seat
ERROR tests/test_entry.py::test_the_stand_in_page_is_gone_in_production_shape
ERROR tests/test_entry.py::test_without_a_carpool_configured_the_door_is_not_there
ERROR tests/test_entry.py::test_selling_a_seat_forgets_the_previous_occupant
ERROR tests/test_entry.py::test_the_release_endpoint_needs_the_key - Assertio...
ERROR tests/test_entry.py::test_the_release_endpoint_is_not_a_get - Assertion...
ERROR tests/test_guard.py::test_the_marks_ride_with_the_document_only - Permi...
ERROR tests/test_guard.py::test_our_own_script_never_reaches_upstream - Permi...
ERROR tests/test_identity.py::test_端到端_上游看到的只有这个号 - PermissionEr...
ERROR tests/test_identity.py::test_两个号各自拿到自己的垫片_不串号 - Permissi...
ERROR tests/test_identity.py::test_发送体里的_prompt_不被沙箱域名映射改写 - P...
ERROR tests/test_identity.py::test_端到端_发送体里的时区也换了 - PermissionEr...
ERROR tests/test_ledger_sync.py::test_a_claim_is_pushed_once_and_a_duplicate_is_not
ERROR tests/test_ledger_sync.py::test_a_counted_use_is_pushed_with_its_total
ERROR tests/test_ledger_sync.py::test_a_write_that_fails_does_not_stop_the_next_one
ERROR tests/test_ledger_sync.py::test_a_lost_local_ledger_is_rebuilt_from_the_pool
ERROR tests/test_ledger_sync.py::test_the_pool_hydrates_a_new_accounts_ledger
ERROR tests/test_ledger_sync.py::test_a_send_outcome_is_pushed_with_its_status
ERROR tests/test_ledger_sync.py::test_a_send_outcome_carries_the_request_id_it_was_given
ERROR tests/test_ledger_sync.py::test_the_owner_seat_is_not_reported - Assert...
ERROR tests/test_ledger_sync.py::test_pending_binding_events_survive_process_restart
ERROR tests/test_locale.py::test_the_page_language_is_ours_not_the_browsers
ERROR tests/test_locale.py::test_only_one_language_header_goes_upstream - Per...
ERROR tests/test_multi.py::test_the_same_seat_number_on_two_accounts_is_two_people
ERROR tests/test_multi.py::test_each_request_carries_its_own_accounts_credentials
ERROR tests/test_multi.py::test_the_list_cache_never_crosses_accounts - Permi...
ERROR tests/test_multi.py::test_a_release_on_one_account_leaves_the_other_alone
ERROR tests/test_multi.py::test_a_pass_for_an_account_outside_the_pool_is_refused
ERROR tests/test_multi.py::test_entering_a_pool_we_cannot_serve_is_refused - ...
ERROR tests/test_multi.py::test_one_connection_per_account_not_one_per_process
ERROR tests/test_multi.py::test_the_allowance_is_split_by_the_accounts_own_cap
ERROR tests/test_multi.py::test_credentials_are_cached_and_refetched_when_the_version_moves
ERROR tests/test_multi.py::test_an_account_taken_out_of_the_pool_is_dropped
ERROR tests/test_multi.py::test_a_network_blip_keeps_the_copy - AssertionError
ERROR tests/test_multi.py::test_the_sandbox_goes_out_without_an_account_session
ERROR tests/test_multi.py::test_a_cookie_upstream_refreshes_is_adopted_without_a_reharvest
ERROR tests/test_multi.py::test_the_accounts_fingerprint_reaches_the_connection
ERROR tests/test_multi.py::test_读正文要密钥 - PermissionError: [Errno 1] err...
ERROR tests/test_multi.py::test_镜像不替业务站重新判一遍归属 - PermissionErro...
ERROR tests/test_nobody.py::test_no_pass_reaches_nothing_upstream[/] - Permis...
ERROR tests/test_nobody.py::test_no_pass_reaches_nothing_upstream[/c/abc] - P...
ERROR tests/test_nobody.py::test_no_pass_reaches_nothing_upstream[/backend-api/me]
ERROR tests/test_nobody.py::test_no_pass_reaches_nothing_upstream[/backend-api/conversations?offset=0&limit=28&order=updated]
ERROR tests/test_nobody.py::test_no_pass_reaches_nothing_upstream[/backend-api/conversation/abc]
ERROR tests/test_nobody.py::test_no_pass_reaches_nothing_upstream[/api/auth/session]
ERROR tests/test_nobody.py::test_a_write_with_no_pass_is_refused - Permission...
ERROR tests/test_nobody.py::test_a_page_load_is_sent_to_where_passes_come_from
ERROR tests/test_nobody.py::test_an_api_call_with_no_pass_gets_an_answer_the_app_understands
ERROR tests/test_nobody.py::test_a_stranger_cannot_map_the_wall - PermissionE...
ERROR tests/test_nobody.py::test_the_doors_stay_open - PermissionError: [Errn...
ERROR tests/test_nobody.py::test_the_sandbox_needs_no_pass - PermissionError:...
ERROR tests/test_nobody.py::test_a_hand_written_seat_is_nobody[owner] - Permi...
ERROR tests/test_nobody.py::test_a_hand_written_seat_is_nobody[seat-1] - Perm...
ERROR tests/test_nobody.py::test_a_hand_written_seat_is_nobody[owner.1.9999999999.AAAAAAAAAAAAAAAAAAAAAAAA]
ERROR tests/test_nobody.py::test_a_hand_written_seat_is_nobody[] - Permission...
ERROR tests/test_nobody.py::test_a_pass_cannot_be_promoted - PermissionError:...
ERROR tests/test_nobody.py::test_a_pass_cannot_be_extended - PermissionError:...
ERROR tests/test_nobody.py::test_a_pass_from_another_key_is_nobody - Permissi...
ERROR tests/test_nobody.py::test_an_expired_pass_is_nobody - PermissionError:...
ERROR tests/test_nobody.py::test_a_good_pass_still_works - PermissionError: [...
ERROR tests/test_nobody.py::test_a_pass_in_a_second_cookie_header_is_read - P...
ERROR tests/test_nobody.py::test_selling_a_seat_retires_the_previous_pass - A...
ERROR tests/test_nobody.py::test_the_pass_ends_when_the_entitlement_does - As...
ERROR tests/test_nobody.py::test_an_answer_with_no_end_is_not_a_seat - Assert...
ERROR tests/test_nobody.py::test_the_way_back_is_a_public_address - Assertion...
ERROR tests/test_nobody.py::test_静态包没有席位也拿得到_而且可缓存 - Permissi...
ERROR tests/test_nobody.py::test_豁免只覆盖那三个前缀_其余照旧要席位 - Permis...
ERROR tests/test_observability.py::test_real_socket_send_trace_and_upstream_headers
ERROR tests/test_probe.py::test_探活回答页面_API_和出口三件事 - PermissionErr...
ERROR tests/test_probe.py::test_探活走的是这个号自己的凭据和_UA - PermissionE...
ERROR tests/test_probe.py::test_页面匿名但_API_还活着_两件事要分开报 - Permis...
ERROR tests/test_probe.py::test_没有密钥就探不了_而且不碰上游 - PermissionErr...
ERROR tests/test_probe.py::test_不在池子里的号答_absent - PermissionError: [E...
ERROR tests/test_probe.py::test_传输层失败是一个结论_不是异常 - PermissionErr...
ERROR tests/test_proxy.py::test_page_comes_back_on_our_origin - PermissionErr...
ERROR tests/test_proxy.py::test_cookies_are_rehosted - PermissionError: [Errn...
ERROR tests/test_proxy.py::test_the_page_always_boots_into_the_chat_surface
ERROR tests/test_proxy.py::test_the_surface_cookie_stops_at_the_document - Pe...
ERROR tests/test_proxy.py::test_the_document_is_always_revalidated - Permissi...
ERROR tests/test_proxy.py::test_an_asset_is_still_cacheable - PermissionError...
ERROR tests/test_proxy.py::test_owner_identity_reaches_the_browser - Permissi...
ERROR tests/test_proxy.py::test_the_real_token_never_reaches_the_browser - Pe...
ERROR tests/test_proxy.py::test_csp_allows_our_own_sandbox - PermissionError:...
ERROR tests/test_proxy.py::test_bundle_is_rewritten_too - PermissionError: [E...
ERROR tests/test_proxy.py::test_json_urls_are_rewritten_including_escaped_form
ERROR tests/test_proxy.py::test_redirects_are_rewritten_not_followed - Permis...
ERROR tests/test_proxy.py::test_a_path_outside_the_whitelist_never_reaches_upstream
ERROR tests/test_proxy.py::test_an_upstream_error_leaves_a_trace - Permission...
ERROR tests/test_proxy.py::test_the_page_still_gets_what_it_needs - Permissio...
ERROR tests/test_proxy.py::test_a_readable_path_cannot_be_written - Permissio...
ERROR tests/test_proxy.py::test_the_tool_catalogue_is_filtered_on_the_way_back
ERROR tests/test_proxy.py::test_the_browser_cookie_is_replaced_by_ours - Perm...
ERROR tests/test_proxy.py::test_origin_is_dropped_on_safe_methods - Permissio...
ERROR tests/test_proxy.py::test_origin_is_rewritten_on_writes - PermissionErr...
ERROR tests/test_proxy.py::test_origin_and_referer_are_not_invented - Permiss...
ERROR tests/test_proxy.py::test_accept_encoding_is_forwarded_not_overridden
ERROR tests/test_proxy.py::test_proxy_hop_headers_never_reach_upstream - Perm...
ERROR tests/test_proxy.py::test_sandbox_is_served_from_our_own_origin - Permi...
ERROR tests/test_proxy.py::test_labelled_subdomain_is_served_in_place - Permi...
ERROR tests/test_proxy.py::test_stream_arrives_incrementally - PermissionErro...
ERROR tests/test_proxy.py::test_stream_frames_are_not_rewritten - PermissionE...
ERROR tests/test_proxy.py::test_widget_descriptor_is_cached - PermissionError...
ERROR tests/test_proxy.py::test_a_throttled_list_is_answered_from_the_copy - ...
ERROR tests/test_proxy.py::test_号主的会话cookie不转给浏览器 - PermissionErro...
ERROR tests/test_quota.py::test_an_image_generated_inside_a_turn_is_charged_to_that_seat
ERROR tests/test_quota.py::test_one_seat_spending_does_not_shrink_anothers_share
ERROR tests/test_quota.py::test_one_seat_using_its_share_does_not_spend_anothers
ERROR tests/test_quota.py::test_a_seat_is_refused_once_its_share_is_spent - P...
ERROR tests/test_quota.py::test_the_refusal_says_whose_allowance_ran_out - Pe...
ERROR tests/test_quota.py::test_a_seat_at_zero_is_refused_before_upstream_hears_of_it
ERROR tests/test_quota.py::test_one_seat_at_zero_does_not_silence_another - P...
ERROR tests/test_quota.py::test_the_owner_is_not_capped - PermissionError: [E...
ERROR tests/test_quota.py::test_a_seat_is_told_its_own_allowance_not_the_accounts
ERROR tests/test_quota.py::test_a_feature_upstream_stops_reporting_is_not_invented
ERROR tests/test_rejections.py::test_rejected_send_logs_only_labels - Permiss...
ERROR tests/test_rendered.py::test_through_the_mirror_the_document_is_filtered
ERROR tests/test_rendered.py::test_through_the_mirror_loader_data_is_filtered
ERROR tests/test_rendered.py::test_through_the_mirror_someone_elses_conversation_page_goes_home
ERROR tests/test_review_binding.py::test_socket_release_reuse_restart_cache_and_every_resource
ERROR tests/test_review_binding.py::test_failed_hydrate_never_becomes_authorization
ERROR tests/test_review_boundaries.py::test_resources_refused_before_any_gate_call[GET-backend-api/files/download/foreign-file-None]
ERROR tests/test_review_boundaries.py::test_resources_refused_before_any_gate_call[POST-backend-api/files/upload_reservations/foreign-file/complete-body1]
ERROR tests/test_review_boundaries.py::test_resources_refused_before_any_gate_call[POST-backend-api/f/conversation-body2]
ERROR tests/test_review_boundaries.py::test_resources_refused_before_any_gate_call[POST-backend-api/f/conversation/prepare-body3]
ERROR tests/test_review_boundaries.py::test_resources_refused_before_any_gate_call[POST-backend-api/f/conversation-body4]
ERROR tests/test_review_boundaries.py::test_session_cannot_bypass_screen_by_mime[application/json]
ERROR tests/test_review_boundaries.py::test_session_cannot_bypass_screen_by_mime[application/octet-stream]
ERROR tests/test_review_boundaries.py::test_session_cannot_bypass_screen_by_mime[text/event-stream]
ERROR tests/test_review_boundaries.py::test_large_account_body_fails_closed
ERROR tests/test_review_boundaries.py::test_send_error_redacts_nested_credentials_headers_and_logs
ERROR tests/test_review_boundaries.py::test_gzip_response_length_is_recomputed
ERROR tests/test_round2_boundary.py::test_unknown_list_schema_full_forward_never_returns_resources[{"conversations":[{"id":"foreign","title":"foreign-marker"}]}]
ERROR tests/test_round2_boundary.py::test_unknown_list_schema_full_forward_never_returns_resources[[]]
ERROR tests/test_round2_boundary.py::test_unknown_list_schema_full_forward_never_returns_resources[not-json]
ERROR tests/test_runner.py::test_the_runner_and_its_module_are_served - Permi...
ERROR tests/test_runner.py::test_nothing_of_the_account_goes_to_the_runner_host
ERROR tests/test_runner.py::test_what_the_runner_host_sets_stays_out_of_the_account
ERROR tests/test_runner.py::test_the_subdomain_is_not_a_way_to_reach_anything_else
ERROR tests/test_runner.py::test_the_page_itself_still_needs_a_pass - Permiss...
ERROR tests/test_runner.py::test_the_module_is_cached_and_the_entry_page_is_not_for_long
ERROR tests/test_seats.py::test_a_seat_cannot_send_into_another_seats_conversation
ERROR tests/test_seats.py::test_a_new_conversation_does_not_hide_behind_a_cached_sidebar
ERROR tests/test_seats.py::test_a_new_conversation_is_claimed_by_the_seat_that_sent_it
ERROR tests/test_seats.py::test_the_list_is_the_accounts_and_the_passenger_sees_only_theirs
ERROR tests/test_seats.py::test_a_conversation_that_is_not_yours_does_not_open
ERROR tests/test_seats.py::test_unclaimed_content_belongs_to_the_owner - Perm...
ERROR tests/test_seats.py::test_a_path_that_names_no_content_still_passes - P...
ERROR tests/test_seats.py::test_the_chooser_hands_out_a_seat - PermissionErro...
ERROR tests/test_seats.py::test_an_image_belongs_to_the_conversation_that_made_it
ERROR tests/test_seats.py::test_the_accounts_own_collections_are_the_owners
ERROR tests/test_seats.py::test_a_collection_whose_list_field_has_another_name
ERROR tests/test_seats.py::test_a_nested_collection_is_emptied_where_it_actually_lives
ERROR tests/test_seats.py::test_the_connectors_list_empties_on_the_name_it_actually_uses
ERROR tests/test_seats.py::test_the_gizmos_bootstrap_list_empties_where_it_lives
ERROR tests/test_seats.py::test_a_capability_answer_is_passed_through_not_emptied
ERROR tests/test_seats.py::test_a_body_that_carries_no_collection_is_not_refused
ERROR tests/test_seats.py::test_upload_url_is_moved_onto_our_origin - Permiss...
ERROR tests/test_seats.py::test_the_upload_carrier_refuses_a_host_that_is_not_a_blob
ERROR tests/test_seats.py::test_the_blob_path_is_a_write_the_wall_allows - Pe...
ERROR tests/test_seats.py::test_a_file_that_is_yours_opens_and_somebody_elses_does_not
ERROR tests/test_seats.py::test_a_seat_scoped_answer_is_never_cacheable - Per...
ERROR tests/test_seats.py::test_a_subscription_is_readable_and_the_billing_is_not
ERROR tests/test_stall.py::test_上游不出字时明确报错_而不是留一个空白回复 - P...
ERROR tests/test_stall.py::test_正常的那一发不受超时影响 - PermissionError: [...
ERROR tests/test_upstream.py::test_一个还在有效期内的令牌直接用_不再去刷 - Pe...
ERROR tests/test_upstream.py::test_读不出过期时间的令牌当成能用 - PermissionE...
ERROR tests/test_upstream.py::test_过期的令牌会被换成刷新回来的那一个 - Permi...
ERROR tests/test_upstream.py::test_刷新刷回一个过期令牌时就不带令牌 - Permiss...
ERROR tests/test_upstream.py::test_认自己要把会话交换里的_cookie_收下再换一次
ERROR tests/test_upstream.py::test_建好一个号的第一件事是把自己认出来 - Permi...
ERROR tests/test_ws.py::test_ws_带席位票据就能双向转发 - PermissionError: [Er...
ERROR tests/test_ws.py::test_ws_分片前缀变了也照样转发 - PermissionError: [Er...
ERROR tests/test_ws.py::test_乘客席位不开放账号级实时通道 - PermissionError: ...
ERROR tests/test_ws.py::test_没有席位票据就拒绝 - PermissionError: [Errno 1] ...
ERROR tests/test_ws.py::test_别的路径不转发 - PermissionError: [Errno 1] erro...
ERROR tests/test_ws.py::test_account_ws_response_cannot_echo_credentials - Pe...
5 failed, 375 passed, 185 errors in 8.11s
```

</details>

## Git、提交与交接

阶段提交未完成。实际执行 git add/git commit 时失败：

```text
fatal: Unable to create '/Users/Zhuanz/chat-mirror/.git/worktrees/codex-review3fix-all/index.lock': Operation not permitted
```

原因：该 worktree 的 Git common metadata 在当前可写根目录之外，审批策略为 never。未绕过沙箱、改 Git 元数据位置或丢弃改动。无法满足“每阶段提交/最终干净”，本报告没有把补丁当作 commit。后续需要在允许写入该 Git metadata 的执行环境中按逻辑整理提交；不是要求部署或 push。

阶段累计补丁：`/tmp/review3fix-phase1.patch`、`/tmp/review3fix-phase2.patch`、`/tmp/review3fix-phase3.patch`、`/tmp/review3fix-phase4.patch`。最新完整补丁 **`/tmp/review3fix-all.patch`** 包含 tracked diff 与全部新文件；原始源文件仍在工作树中。补丁是累计快照，不能依次叠加应用。

建议逻辑提交（当前均未创建）：

1. `Preserve live credentials across binding changes and bound Chrome lifetimes`
2. `Fence onboarding and recovery writes against stale ownership and leases`
3. `Keep entitlement time and paid reservations consistent through settlement`
4. `Bind release actions to immutable targets and reject false test evidence`
5. `Verify Review 3 recovery paths and align regression contracts`

`git log --oneline 0ec018fe..HEAD`：

```text
(empty: HEAD remains 0ec018fe)
```

`git status --porcelain`：

```text
 M carpool/DEPLOY.md
 M carpool/Dockerfile
 M carpool/carpool/accounts.py
 M carpool/carpool/allocate.py
 M carpool/carpool/chrome_imports.py
 M carpool/carpool/chrome_transport.py
 M carpool/carpool/chrome_worker.py
 M carpool/carpool/console/batch.py
 M carpool/carpool/console/views.py
 M carpool/carpool/db.py
 M carpool/carpool/entitlements.py
 M carpool/carpool/export_validation.py
 M carpool/carpool/health.py
 M carpool/carpool/migrations/0018_linux_chrome_onboarding.sql
 M carpool/carpool/orders.py
 M carpool/carpool/routes_admin.py
 M carpool/carpool/serviceability.py
 M carpool/carpool/slot_observability.py
 M carpool/carpool/slots.py
 M carpool/carpool/templates/admin_order.html
 M carpool/deploy/RELEASE-SET.md
 M carpool/deploy/chatshare-slot-worker/chatshare-slot-worker.service
 M carpool/deploy/chatshare-slot-worker/worker.py
 M carpool/deploy/release_set.py
 M carpool/docker-compose.yml
 M carpool/mutate.sh
 M carpool/tests/test_accounts.py
 M carpool/tests/test_allocate.py
 M carpool/tests/test_linux_chrome_runtime.py
 M carpool/tests/test_migrations.py
 M carpool/tests/test_review_deploy_script.py
 M carpool/tests/test_review_e2e.py
 M carpool/tests/test_review_mutation_runner.py
 M carpool/tests/test_web.py
 M carpool/tools/run_e2e.py
 M deploy/linux-chrome/README.md
 M deploy/linux-chrome/service.py
 M deploy/remote-deploy.sh
 M mirror-mvp/Dockerfile
 M mirror-mvp/docker-compose.mvp.yml
 M mirror-mvp/mirror/accounts.py
 M mirror-mvp/mirror/config.py
 M mirror-mvp/mirror/cookie_checkpoint.py
 M mirror-mvp/mirror/cookies.py
 M mirror-mvp/mirror/import_validation.py
 M mirror-mvp/mirror/pool.py
 M mirror-mvp/mirror/upstream.py
 M mirror-mvp/mutate.sh
 M mirror-mvp/tests/test_cookie_checkpoint.py
 M mirror-mvp/tests/test_import_validation.py
 M mirror-mvp/tests/test_probe.py
 M tools/mutation_check.py
?? carpool/carpool/job_deadline.py
?? carpool/deploy/chatshare-slot-worker/Dockerfile
?? carpool/deploy/chatshare-slot-worker/loop.py
?? carpool/deploy/release-target.example.json
?? carpool/deploy/release_artifacts.py
?? carpool/deploy/release_probe.py
?? carpool/tests/test_review3_onboarding.py
?? carpool/tests/test_review3_orders.py
?? carpool/tests/test_review3_release.py
?? carpool/tests/test_review3_transport.py
?? tools/mutation_infra.py
```

下一步仅为：先处理上述新增测试的任务选择假设并验证合法升档；在可写 Git metadata 环境完成逻辑提交；在允许本地 bind 的隔离测试环境复跑受阻全量；另行授权后执行三服务真实制品/协议验收与 nginx 部署检查。当前不具备发布验收结论。

## Follow-up found during production acceptance (2026-10-18)

- The mirror's seat guard rejects `DELETE /backend-api/conversation/id/{uuid}` with `403 {"detail": "此内容不属于当前席位"}` even when the conversation's `(account_id, seat, binding_id)` matches the current pass exactly. The live request from the Pro trial page never reached upstream. Two trial conversations could not be deleted through the product and were left in place by operator decision. This points at the path/id parsing used by `policy.seat_content_id` for this endpoint (not at the ledger, which had `b-755` for both rows). Needs a focused regression test and fix in the next review-fix round.
