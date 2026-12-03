# 开发、验证与交付

本说明对应 `feature/commercial`。规则以根 [AGENTS](../AGENTS.md) 为准；功能归属查 [FEATURE_MAP](FEATURE_MAP.md)，状态查[路线图](commercial/LEADER_ROADMAP.md)。

## 每次任务

1. 记录分支、HEAD、工作区已有改动；读相关模块、调用方、测试和历史决定，列出可复用入口。
2. 明确本次完成标准和受影响的数据、权限、协议、并发/性能及回滚边界。非平凡取舍按[笔记流程](AGENT_NOTES.md)记录；不确定的事实先查代码，不编造完成状态。
3. 在最小合理修改面实施；共享 API/数据变化同步所有消费者。保持现有隔离、安全负例、幂等与恢复约束。
4. 跑相关回归和工作流校验，更新受影响的知识入口。区分本地、合成 HTTP、公网浏览器、生产运行四类证据；记录版本、命令、结果与未验证项。
5. 审核暂存 diff 和秘密信息，只提交本任务文件；中文 commit、push、适用 Release。仓库交付与生产部署分别确认。

## 新电脑与本地检查

不需全局 Agent Skill。工作流为 Python 3.9+ 标准库与 Bun 1.3.14；应用/CI 使用 Python 3.12，Node 22 运行既有 JS 编解码测试。以下命令在仓库根执行（POSIX shell）；Windows 工作流可用 `python`，应用容器和部分 runtime 依赖 Linux。

```sh
python3 .agents/workflow.py doctor
python3 .agents/workflow.py verify
python3.12 -m venv .venv
.venv/bin/python -m pip install --require-hashes \
  -r mirror/requirements.txt \
  -r mirror/control/requirements.txt \
  -r mirror/control/requirements-dev.txt
```

当前锁定的 mirror/control 依赖同时满足业务测试；CI 复用这套锁，不引入 npm 工程。业务容器仍使用 `site/requirements.txt` 的范围依赖，该可重现性差异是[路线图](commercial/LEADER_ROADMAP.md)中的待办，不声称已解决。

三套测试必须分进程执行，避免多个 `tests` 包同名导入冲突：

```sh
# 根目录：业务站及商业跨服务契约
PYTHON_DOTENV_DISABLED=1 PYTHONPATH=site:mirror:mirror/control \
  .venv/bin/python -m pytest -q site/tests tests/commercial_acceptance --tb=short

# 控制服务（子 shell，不改变后续命令目录）
(cd mirror/control && PYTHON_DOTENV_DISABLED=1 PYTHONPATH=.:.. \
  ../../.venv/bin/python -m pytest -q --tb=short)

# 镜像转发
(cd mirror && PYTHON_DOTENV_DISABLED=1 PYTHONPATH=.:.. \
  ../.venv/bin/python -m pytest -q --tb=short)
```

不把生产 env 注入测试。fixture 使用独立临时 SQLite 和合成凭据；`PYTHON_DOTENV_DISABLED=1` 避免误读本机配置。Node 缺失会跳过部分重要镜像测试，不能把减少的用例数当完整通过。商业独立有头浏览器测试默认要求显式 `CHATSHARE_LOCAL_BROWSER=1`，依赖受控本地浏览器环境；默认 skip 必须报告，它不替代用户已登录 Chrome 的公网验收。

## 按影响选择检查

| 修改范围 | 必须核对的检查 |
|---|---|
| 文档、规则、决策工具 | doctor/verify、链接及来源核对、安装重复执行/冲突保护；CI 变化实际运行对应 suite |
| 业务认证、订单、页面 | site + commercial_acceptance；涉及入口/授权/库存再跑 control/mirror 相应回归；页面变更需浏览器真实交互 |
| 库存、grant、凭据、槽位 | control 全套与商业集成；变更 wire/权限时加 mirror 全套和跨用户/过期负例 |
| 转发、历史、上传、研究、隔离 | mirror 全套，控制协议相关 suite；真实场景按 TEST_CONTRACT 检验内容、归属、重开与资源释放 |
| DB/schema、迁移、运维 | 有代表性的合成旧库、dry-run/apply/重跑/冲突/一致备份恢复；生产数据操作遵守授权及回退条件 |
| 运行镜像/依赖 | 对应容器构建、准确镜像身份、容器内关键检查及部署后公网验收 |

[测试 workflow](../.github/workflows/mirror-tests.yml)在商业分支 push 和相关 PR 上跑 mirror/control/business 三组与依赖审计；[notes workflow](../.github/workflows/agent-workflow.yml)跑托管完整性、笔记目录/格式/链接和归档不可改校验。分支保护是否设 required checks 需另查 GitHub，不能从 workflow 文件推定已经强制禁止绕过。

## 构建与运行交付

当前项目没有统一自动容器发布 workflow；已有 Dockerfile 和两套部署说明。对发生变化的组件从准确提交的干净源码构建，例如：

```sh
release_sha=$(git rev-parse HEAD)
docker build --build-arg RELEASE_REVISION="$release_sha" \
  -f mirror/Dockerfile -t "chatshare-mirror:$release_sha" mirror
docker build --build-arg RELEASE_REVISION="$release_sha" \
  -f mirror/control/Dockerfile -t "chatshare-control:$release_sha" mirror
docker build --label "org.opencontainers.image.revision=$release_sha" \
  -f site/Dockerfile -t "chatshare-site:$release_sha" .
```

准确 SHA 不能代替干净构建上下文：先检查并隔离无关改动。工具/文档更新没有应用镜像产物，不为此重建/重启业务；交付仓库工程版本时明确标注此边界。运行更新必须记录不可变 tag、精确 SHA、实际 digest、旧版本与 env/state 保留位置，并核实适用附件完成。

## 部署与回退

发布证据、临时验收资源和运维权限的新基线见[发布证据和运维权限基线](../.agents/notes/proposed/process/2026-11-25-release-evidence-ops-permissions.md)。该文档区分本阶段规则与后续技术实施。

按[生产说明](../deploy/commercial-production/README.md)和[测试部署](../deploy/commercial-staging/README.md)检查当前实例及备份，复用现有网络、状态挂载和回退路径，不照抄历史目录操作未知服务。部署前相关测试通过，部署后在用户本机已登录 Chrome 走公网功能及性能 E2E；骨架屏、进程 running、HTTP 200 或 healthz 都不能独自证明完成。

仅应用变化时保留旧镜像/容器并使用当前数据回退。已有新订单、回调或权益写入后，不能用旧 DB 快照覆盖；schema/导入变化需独立验证兼容或演练恢复。未知生成不得通过重复发起来“恢复”。回退记录要区分预览、合成演练和真实执行，生产配置及凭据始终留在受控存储。

文档/CI 回退通过精确撤销相关提交完成；保留历史决策和新业务事实，禁止以恢复整个旧工作区代替有范围的回退。
