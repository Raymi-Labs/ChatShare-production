# 发布验收运行器

权威判据：[TEST_PLAN](../../../docs/TEST_PLAN.md)。运行器会准备角色、开通实际业务权益、执行后台有头浏览器检查、收集证据并释放本轮临时正式测试席位（保留 C 的两个历史基线席位）。任何漏项、失败或受阻都不会返回全绿。

## 日常命令

在仓库根目录，使用新的发布标识。机器需要项目 `.venv`、Node、SSH 部署密钥和已安装的后台有头 Playwright 启动器。先检查 `python3 scripts/e2e/release/run.py --help`。

```sh
# 每次应用发布后：expected-version 必须是服务器实际发布的版本。
python3 scripts/e2e/release/run.py --run release-20260930 --expected-version 1.8.8-beta88

# 首次建立全量材料、相关功能改动或周期全量验收。
python3 scripts/e2e/release/run.py --run release-20260930-full --mode full --expected-version 1.8.8-beta88

# 定向复验；报告仍保留其他项目 NOT_RUN，不会把子集当完整通过。
python3 scripts/e2e/release/run.py --run incident-recheck --only ENT-02
```

上面的版本是命令示例，不表示它已存在或部署。不要复用旧 run 来模拟新用户；普通一小时试用不能重置。私域福利活动可按同一 run 恢复，旧记录不会删除。一次运行的全部原始结果在 `work/e2e/<run>/attempt-<timestamp>/`，每次重跑新建目录，保留失败。

`summary.md` 是入口，`summary.json` 可供流水线读取；返回码 0 才是完整通过。首轮创建历史哨兵记 BASELINE，不冒充跨版本证明。测试账号、权益、脚本本身和产品故障必须分开归因。已生成的测试回复/文件保留供后续检索，不清空历史来“修复”测试。

## 已备资源与准备方式

- 既有 A/B：`~/.chatshare-ops/session-isolation/accounts.json`，用于三档固定隔离与兼容对照。
- 新角色台账：`~/.chatshare-ops/release-acceptance/actors.json`，权限 0600；C/D 是普通拼车身份，E 是独享身份，T/U 按 run 新建以保留真正首次资格。
- 私有历史样本：同目录 `sentinels/`。包含本人会话标识与测试字符串，不含上游凭据，禁止提交 Git。
- 管理员：继续使用 `~/.chatshare-ops/session-isolation/environment.json` 指向的私有凭据。
- 公共素材：`../fixtures/message.txt`、`research.txt`、`acceptance.csv`。文件测试必须下载并校验字节，不能只看按钮响应。

```sh
# 只创建身份，不启动试用、不占正式席位。
python3 scripts/e2e/release/resources.py create --run release-20260930
# 只读核查，输出不含密码。
python3 scripts/e2e/release/resources.py inspect --run release-20260930
# 需要手动恢复准备时：真实双席位，绝非 test:plus。
python3 scripts/e2e/release/resources.py grant --run release-20260930 --roles C,D --tier plus
# 中断后核对并清理同一 run 的零金额测试授权；保留账本和对话。
python3 scripts/e2e/release/resources.py cleanup --run release-20260930
```

测试发放使用明确标记的零金额运营订单、正常权益与真实容量检查。C 保留 Plus/Pro 各一个拼车席位作为跨版本历史基线，剩余不足一周时通过后台补时到约一个月；其他角色最长测试窗口四小时，正常结束提前释放；不生成支付渠道凭证，不证明真实收费。窗口到期不等于保留席位已释放，因此异常退出仍必须执行 cleanup 并读回。cleanup 仅处理该 run、保留测试域、零金额和指定 method 的订单；拒绝真实付款及其他用户。

拼车双用户准备时，若正常分配到不同车，使用既有后台预览/确认换号流程，把尚无历史的第二用户移到同车；不绕过容量判定。已有历史时拒绝强行换号，保留并报告前置冲突。独享没有安全空车就记受阻，不能挤走客户。测试发放或创建部分失败，也要清理已经成功的测试授权。

## 场景与材料

- `core.cjs`：实际 Dashboard 入口、两轮消息、历史点击、刷新续聊、关页重进、登出重登、跨发布哨兵、移动视口、三次热进入、双向历史/API/页面/同浏览器隔离，以及并存权益和福利转正。
- `features.cjs`：真实 CSV 生成和刷新后下载、CSV 上传分析、搜索来源和工具执行证据、生图下载、研究草案/Start/实际出现的逐项导出。
- `local.py`：独立启动并关闭本地福利、历史连续性、邀请、公告、批量导入、号池和代理夹具。不复用未知进程，不更改生产时钟或用户状态。
- `run.py`：按矩阵调用这些执行器及现有管理/额度/邀请套件；每步有时限，继续收集独立场景结果。
- `gate.py`：完整矩阵的失败关闭判定；没有执行、没有证据、环境不可用都不能判通过。
- `resources_remote.py`：通过 SSH stdin 调用现有服务代码；不安装公共测试接口。日志查询包括滚动 `.jsonl.*` 文件，限定专用用户与本轮时间范围。
- `teardown.cjs`：给 Node 浏览器工具注入终止清理；保持后台有头，保存任务拥有的浏览器进程编号。

专项执行也可直接传私密场景 JSON 给 `core.cjs` / `features.cjs`，通常由运行器生成，不需要手填密码。JSON 内含凭据，只能放 ignored/private 目录，不能粘贴进命令行。

## 真实手机和 WebKit 证据

桌面 Chrome 的手机视口与限速不是实际手机蜂窝网络。全量验收包含这条明确的人工设备证明；当前机器没有连接真实手机，运行器会显示 BLOCKED，不能伪造。

复制 `../fixtures/device-evidence.example.json` 到私密目录，分别填写 `REAL-MOBILE.json`、`MOBILE-WEBKIT.json`，记录实际设备、浏览器、网络、操作者、版本及每条操作结果，附截图/视频相对路径和 SHA-256。然后：

```sh
python3 scripts/e2e/release/run.py --run release-20260930-full --mode full --device-evidence /absolute/private/device-evidence
```

版本/run 不一致、缺步骤、缺文件或哈希不符都不会采纳。该导入是人工证据登记，不能把它称为自动化实机测试。

## 维护与验证

```sh
PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/test_release_acceptance_gate.py tests/test_release_acceptance_resources.py
python3 -m py_compile scripts/e2e/release/*.py
node --check scripts/e2e/release/core.cjs
node --check scripts/e2e/release/features.cjs
```

上游改版导致选择器失效时，保留截图和失败请求，修执行器后重新跑相关完整场景；不能删断言、延长到无界等待，或仅以退出码掩盖业务失败。真实上游 429/503 属业务未通过，即使来源是官方也不改为 PASS。

运行器持有私有目录中的独占锁，避免两次验收抢占 C/D/E。每个子步骤保存执行器源码摘要；发布版本首尾校验。Ctrl-C 会停止继续排队，并进入资源清理；进程遭强制终止后按上面的 cleanup 命令读回核验。下载复用 `sentinels/file-<tier>.json` 保存的本人文件会话，校验字节、刷新和退出重登后的下载；失效素材必须先调查，不能悄悄重建掩盖故障。Plus/Pro 文件专项使用 C 的正常正式权益。

FULL 的 PERF 覆盖 Free、小时试用、福利 Plus、正式 Plus/Pro 的普通/受限网络与桌面/手机视口组合；保存小样本原始耗时，不输出可靠 p95。独立性能研究仍须按总规格增加到每条件至少 30 次。

业务源码与执行器不在同一 checkout 时，加 `--source-root /absolute/path/to/deployed-checkout`。PRE 和本地夹具加载该目录，运行器保留本轮修正的浏览器驱动，不覆盖别的会话工作区。协作发布需暂停排队时，在私有运行器目录建立 `PAUSE` 文件；当前场景结束后不再起下一场景。检查清理回执后移除这个自己创建的暂停标记，再开始新版本 run。

自动化公共素材中的 `acceptance.png` 是 Python 标准库生成的 128×128 白底紫色圆形，用于可重复的图片上传识别测试，不含真实用户数据。每轮还会在私密 `<run>/device-evidence/` 生成已填 run/version 的人工设备表，状态保持 NOT_RUN，供实际操作后补证。

首次准备采用两阶段：先用 `--only DOWNLOAD-free,DOWNLOAD-plus,DOWNLOAD-pro` 校正真实官网文件交互，再用新的 run 执行完整 CORE/FULL。每个子集仍输出所有缺项，不能拿其退出码或局部 PASS 宣布全矩阵通过。`MODEL-SWITCH` 使用 C 正常双档，`FILE-ISOLATION` 逐档使用 Free 的 A/B 及 Plus/Pro 的 C 和当轮 U 同车普通权益，`RESEARCH-CONTROLS` 验证实际停止。首次材料验收未完成时以各 run 结果为准。

校准中发现的 UI 首次点击缺陷可以留 FAIL 后继续检查后续操作，但不得把该场景改成 PASS。研究工具首次点击未展开已采用这种记录方式。生图会话同样持久保存在私密 `sentinels/image-<tier>.json`；复验优先使用已生成的图片，避免重复消耗额度。上传的图片断言等待完整回复，图片下载断言等待实际解码和文件签名，不以 DOM 节点出现代替完成。
