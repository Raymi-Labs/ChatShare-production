# 多 Agent 协同规则（2026-10-18 定稿）

> 背景：一个主 Agent 负责与人对接、拆任务、复核、合并、部署；多个子 Agent
> 并行实现。已确认 Claude Code 没有「Git 的替代品」：**checkpoints/`/rewind`
> 只是会话内的误操作回退**（官方明确写 "Not a replacement for version
> control"），真正用于并行的是 **Git worktrees**（`--worktree` /
> `isolation: worktree`，可配 `worktree.baseRef: "head"`）。

## 一、定死的四条

1. **每个子 Agent 一个 worktree**，分支从**当前 HEAD** 拉（`baseRef=head`），
   一个任务一个分支；完成后由主 Agent 合并，子 Agent 不直接改主工作区。
2. **同时写代码的 Agent 最多 3 个**；只读/调研类不限，但回执要核销。
3. **四类运行时资源全部加锁**：部署、变异测试、E2E 席位、服务器/DNS 配置。
4. **保持主 + 子 Agent**，暂不启用 agent teams / 自动 `/batch` 扇出。

## 二、五层协同

### 第 0 层：基线
- 派发前主工作区必须干净（`git status --porcelain` 为空）；不干净就先提交或
  明确交底。
- 任务简报里写清「基线提交号」；worktree 从它拉。

### 第 1 层：隔离（worktree）
- 新 Agent 用 `Agent(isolation: "worktree")`（或 `claude --worktree` 起会话）。
- 分支名：`agent/<task-slug>`；worktree 在 `.claude/worktrees/<slug>/`。
- 子 Agent **只在自己的 worktree 里提交**；提交信息说明 why，不带 Claude 作者。
- 不用 checkpoints 代替提交：checkpoints 不覆盖 Bash 改动和子 Agent 的编辑。

### 第 2 层：文件所有权
- 简报必须列出：
  - **可写**：允许修改的文件/目录清单；
  - **只读**：需要读但不许改；
  - **共享文件**：`carpool/routes_admin.py`、`carpool/app.py`、`mirror-mvp/mirror/app.py`、
    模板基座、迁移编号等——同一时间只允许一个 Agent 写；其他 Agent 提交补丁
    建议，由主 Agent 转交。
- 合并前用 `scripts/agent_gate.py --base <基线> --owned ...` 检查 diff 只碰了
  可写清单。

### 第 3 层：运行时锁
用 `scripts/agent_lock.py run <资源> -- <命令>` 包住会改变共享资源的动作：

| 资源名 | 保护什么 |
|---|---|
| `deploy` | 任何一次生产部署/容器重建 |
| `mutation` | `mutate.sh`（它会重写整个工作区） |
| `e2e:<seat>` | 一个席位上的浏览器走查（同席位绝不并发） |
| `server:jump` / `server:ovh` | 跳板/源站的配置变更 |
| `dns` | Cloudflare 记录、TTL、证书签发等 |

没有锁的命令只能做只读操作。锁超时就停下报告，不要绕过。

### 第 4 层：合并闸门（主 Agent）
子 Agent 报告后，主 Agent 依次做：
1. 核销回执（台账 + `git log`/`git diff`，不信口头描述）；
2. `agent_gate.py`：diff 只碰所有权清单；
3. 合并到主分支（`git merge --no-ff agent/<slug>`；冲突由主 Agent 解决，
   不要求子 Agent 再改）；
4. 跑全量测试（carpool / mirror），必要时跑严格档 E2E；
5. 统一部署（持 `deploy` 锁）；
6. 更新台账与文档。

### 第 5 层：语义冲突检查（Git 看不见的）
- 维护「共享契约」清单：凭据包字段（carpool ↔ mirror）、迁移编号、模板变量、
  内部接口路径。每个契约只允许一个 Agent 改定义，其他 Agent 只消费。
- 合并后必须跑**跨项目**测试（carpool 全量 + mirror 全量），语义冲突只能被
  测试抓住。
- 迁移编号：派发时预先分配（如 0013 给身份、0014 给别的任务），冲突在
  合并前就能看见。

## 三、派发清单（主 Agent）

```text
任务：<一句话>
基线：<commit>
隔离：worktree（branch agent/<slug>，baseRef=head）
可写：<文件清单>
只读：<文件清单>
共享文件：<无 / 列出，串行>
运行时锁：<deploy / mutation / e2e:seat / server:* / dns>
验收：<命令 + 期望>
禁止：部署、推主分支、动生产凭据、mutate.sh、其它 Agent 的文件
报告：commit 哈希、改动文件、测试结果、残留风险
```

## 四、子 Agent 规则

- 只改可写清单内的文件；需要改清单外的文件就停下报告。
- 完成后**原子提交**（一个里程碑一个提交），不 amend 别人的提交。
- 不部署、不推主分支、不写生产数据库、不打印凭据。
- 同一问题失败 3 次就停，报告尝试、错误、假设。
- 结束时给：commit 哈希、改动文件、测试命令与结果、风险。

## 五、当前在跑的 Agent（2026-10-18）

| 任务 | 写集 | 运行时锁 | 状态 |
|---|---|---|---|
| 身份统一 | `carpool/carpool/**`、`mirror-mvp/mirror/**`、`docs/V3-IDENTITY.md` | 无（不部署） | 已合并（fc64bad9 / 7666c7d1 / 134350d3），已部署 |
| 跳板切换 | `/opt` 跳板、OVH nginx/防火墙、`docs/JUMPBOX.md`、Cloudflare | `server:jump`、`server:ovh`、`dns` | 预切换全绿，等身份验收后做跳板单发验证与 DNS 切换 |
| E2E 提速 | `carpool/tools/fast*`、`run_e2e.py`、`docs/E2E.md` | `e2e:<seat>` | 三条 smoke 全绿，已提交（06723f31），未部署 |

## 六、规模变大以后

- 写任务上限 3；超过就排队（评审与合并是瓶颈）。
- 互不相干的大批小改可以再考虑 `/batch`（worktree 扇出 + 各自 PR），但先跑
  通当前这套闸门。
- agent teams 暂不启用：teammates 不做 worktree 隔离，必须自己按文件分区，
  治理成本高于收益。
