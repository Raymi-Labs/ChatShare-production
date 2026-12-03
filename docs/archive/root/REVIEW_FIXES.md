# Review 修复的运行约束

这批修改需要 carpool 与 mirror 使用同一份代码版本。未部署；生产验收由协调者执行。

## 协议与数据

- `binding_id` 使用 `seat_bindings.id` 的 `b-<id>` 形式，每次新分配都会变化。台账、票据、资源和缓存都按绑定隔离；旧的无绑定 seat pass 不再被生产 mirror 接受。
- 新增数据库迁移 `0014_binding_identity.sql`、`0015_slot_leases.sql`。部署前备份并核验快照。停止旧 slot worker 后再迁移，不能让旧 worker 继续用不带 token 的完成协议写库。
- `/internal/entry/consume` 返回 `binding_id`、`grant_id`。mirror 每请求调用 `/internal/entry/validate`；业务站异常时返回 503，不沿用未知授权。
- `/internal/conversations` 返回完整 `bindings`；归属和 hydrate 用量的 seat 使用 `seat-N@b-ID`。写入 claim/titles/usage 时分别传 `seat` 和 `binding_id`。缺失或过期绑定拒绝；旧协议不可混跑。
- carpool 放座与 `mirror_outbox` 同事务。后台持续重试，确认后移除事件。mirror 回写队列落在 `<state_dir>/outbox.json`；生产必须挂载持久 state_dir。旧绑定释放事件不会清掉新绑定。
- slot job 领取后获得 300 秒租约及随机 worker token；超时可重领，提交和完成同时核验 token、租约和绑定版本。导出最长 HTTP 超时为 180 秒；过期任务不可提交，需要重新领取。
- 真实上游账号必须有完整固定档案。TLS 与 UA 不一致、无档案、停用出口都会拒绝服务；部署前检查存量档案。loopback 假上游仅供本地协议测试。
- 服务器 cookie jar 当前只接收匹配源域的 root-path cookie；更窄 Path 会被拒绝，尚未实现多路径 cookie 存储。认证/风控 cookie 名的大小写、下划线和 token 分片均进入同一敏感分类，删除指令保留原名称大小写。
- slot 导出只接受 schema v2，必须有 `account_id`、`upstream_identity.account_id/user_id` 及结构化 cookie 的 domain/path/expires。worker 使用登记槽位的中继重新读取实际 session 身份，核对登记账号后才写凭据；旧 exporter 隔离拒绝。详见 `carpool/deploy/chatshare-slot-worker/README.md`。

## 操作变化

- mock 付款默认关闭，仅 `CARPOOL_ENV=local` 与 `CARPOOL_ALLOW_MOCK_PAY=1` 同时存在且未配置真实支付时可用。
- 管理 POST 必须带精确 `Origin` 及当前管理员会话的 CSRF token。网页表单已经携带；脚本必须从合法管理页面取得 token，不能只复制 cookie。
- 旧价续费在套餐变更后按原产品另行履约，不能延长高档权益。升级退款有后续已付流水时拒绝自动回滚，由人工先结算后续交易。
- `tools/run_e2e.py` 不再有默认生产站点或 SSH 写库目标。已有测试材料模式必须显式提供 `--base`、`--chat`、`--sid-dir`；任一场景材料缺失即失败。当前 runner 禁止 jump 浏览器与生产铺场。
- 需要铺场时提供 `--environment /path/to/environment.json`，内容如下（均为示例，无凭据）：

```json
{"environment_id":"staging","base":"https://staging.example.test","chat":"https://chat.staging.example.test","ssh_host":"tester@staging","container":"carpool-test","db_path":"/data/staging.db"}
```

远端需配置 `CARPOOL_ENVIRONMENT_ID=staging`。runner 先执行只读 `python -m carpool.e2e_identity`，逐字段匹配后才允许写库。SSH 私钥仍通过原有本地路径提供。

- 备份交付物改为 `.db` 与同名 `.manifest.json`；drill 核验快照哈希、计数、integrity、foreign keys 及业务读取。没有清单的旧备份不会通过新 drill。
- `mutate.sh` 使用 `tools/mutation_check.py`。先检查 replacement 全部有效及工作树干净，再在 `work/mutations-*/tree` 的独立 worktree 跑基线和变异。`MUTATION_PYTHON=/absolute/venv/bin/python bash mutate.sh` 可指定环境。保留日志和隔离目录，不修改调用者源码。目录已按当前实现重定位；`python tools/mutation_check.py <project>/mutate.sh --preflight` 检查 replacement 和 Python 语法。基础设施错误不算 killed；预检与实际变异结果分开报告。

## 发布与回退建议

1. 协调窗口内暂停入口及旧 worker；记录两个镜像 digest、代码 SHA、数据库迁移版本、nginx 配置及持久卷，并完成可恢复备份。
2. 运行数据库迁移，检查绑定回填、存量档案、出口状态。先更新 carpool，随后更新 mirror 和 slot worker；这段协议不兼容窗口保持入口暂停。
3. 清退旧票据，要求从业务站重新进入；不要复制旧无 binding 台账作为新的授权来源。
4. 在隔离账号上验证释放→复用→重启、资源越权 Gate=0、封禁/踢设备、队列恢复、cookie 清退与同会话三次连续发送。核对实际浏览器仅保留允许的 runtime cookie；不得重新启用“所有上游 cookie 一刀切白名单”。
5. 验证通过才开放入口。本地真实 Chrome 已验证敏感 cookie 清退与 runtime cookie 保留；修复版真实上游 sentinel 尚未验证，不能把本地假上游测试当作此项证据。
6. 回退需要成套恢复匹配的双服务/worker 协议及数据库兼容状态；禁止只退 mirror 到不认识 binding 的旧版本。旧部署脚本的健康码和回滚记录已修，但本轮没有部署或实际 digest 回退演练。

nginx 的完整双跳重建（finding 35）未在本批修改：须先取得两端完整运行配置，确认受信任跳板来源、全部 vhost、http 层请求头缓冲，并在隔离环境测伪造 XFF 和 20 KB Cookie 后由协调者发布。

## 第二轮修复与交接

- mirror 在任何 Pool/prime 操作前拒绝点段、双斜杠、编码分隔符与二次编码；授权和转发共用通过检查的路径。SSE 先拼接 data 字段再做 JSON 脱敏，未知列表 envelope 拒绝，未知行丢弃。
- 请求持有 Gate lease 到正文或 WebSocket 结束；retiring Gate 拒绝新请求。发送名额按单次 Permit 释放，异常正文和未启动的流也有 finally 收尾。
- mirror lifespan 显式启动 outbox。claim 先保存事件再公布本地归属；写入或 rename 失败会拒绝本次本地提交，并由已排队的消费者重试。首次成功持久化前进程崩溃不能保证恢复，但不会把未持久化 claim 报为成功。
- 旧台账仅接受业务站 `owned_on(scoped=True)` 的当前用户/绑定联合证明。无证明的 legacy 行继续隔离，不按座位号直接迁给继任者。
- 新迁移 `0016_review_quote_fencing.sql` 记录升级报价的权益期限和财务流水版本。续费/补时使旧报价失效，到账进入 `payment_settlements` 和 ops_queue；订单关单、释放占位、不扩大权益。预留账号失去服务资格同样进入退款待办。
- 商品页用一次 joined inventory 查询派生所有产品库存，选号与发凭据共享资格判断；写事务保留最终容量检查。测试夹具现显式提供合成档案和凭据。
- 应用启动关闭 uvicorn 原始访问日志，使用只含方法、路径、状态、耗时的 ASGI 日志；nginx 模板使用 `$uri` 格式。运行中的 nginx 尚未更新，生产 query 日志问题仍需要协调者处理。
- 单服务回退入口已关闭；只接受完整 digest 发布清单，并验证协议、数据库兼容性、运行 digest 和四项业务探针。见 `carpool/deploy/RELEASE-SET.md`。缺少成套镜像/探针时拒绝回退，不能把这解释为已做生产回退演练。

变异工具支持显式 `--snapshot`：从干净提交的 `git archive HEAD` 建立隔离副本，供不能写 common Git metadata 的沙箱使用。运行源码仍保留在 `work/mutations-*/tree`，不改调用者源码。不会因 worktree 创建失败自动降级；操作者必须选择该模式。
