# Phase 3 切换 Runbook（方案 A：一次全换 + 快速回滚）

决策：2026-11-20，用户选择方案 A——**放弃 10% 灰度**。

理由（已确认）：公益镜像写 `/public-state`，两个容器共用一个状态目录就是两个写者，
而 `outbox.json` / `public-transfers.json` 是读-改-写。灰度的代价是账本损坏，
比它带来的保护更贵。

替代保障：**先验收环境跑通，再一次性切换，回滚 30 秒。**

---

## 步骤 0 · 前置（缺一不可）

| # | 条件 | 验证 |
|---|---|---|
| P0.1 | 统一镜像支持 `MIRROR_PUBLIC_BENEFIT` | `docker exec <img> python -c "from mirror.config import Settings"` 且 `public_benefit` 字段存在 |
| P0.2 | 全量测试通过（含 flag 关闭时的 no-op 证明） | 真实计数 |
| P0.3 | 影子比对 `diverged=0` | `shadow_compare.py` |
| P0.4 | 逐 host 探针全绿 | `host-probe-state.json` |

任一不满足 → **停止**，不进入步骤 1。

---

## 步骤 1 · 验收容器（零生产影响）

用统一镜像起一个**临时**容器，独立 state、独立端口、临时 vhost：

```bash
# 1. 独立 state（从生产拷贝一份只读快照，避免空账本无法验证）
sudo cp -a /home/ubuntu/chatshare-public-benefit/production/mirror-state \
           /tmp/accept-mirror-state

# 2. 起容器
#
# **网络是硬前提**：商业栈（commercial-production）与公益栈
# （chatshare-public-production_default）不共享网络，统一镜像默认连不到
# 公益站。公益站容器在该网络上的别名是 `site`（172.28.0.2:8900）。
# 跨栈桥接网络 `unified-admin-production` 里已经同时有商业站和公益站，
# 说明这是既定的互通方式；统一镜像需要加入公益那一条。
# **不能复用商业的 mirror.env**：那份指向商业控制面。服务公益流量必须指向公益站，
# 而两边的变量名不同（见下），必须显式覆盖。
PUB_KEY=$(sudo grep -E '^MIRROR_CARPOOL_KEY=' \
            /home/ubuntu/chatshare-public-benefit/production/mirror.env | cut -d= -f2-)

sudo docker run -d --name chatshare-accept-unified \
  --network chatshare-public-production_default \
  -p 127.0.0.1:60434:8899 \
  -v /tmp/accept-mirror-state:/public-state \
  -e MIRROR_PUBLIC_BENEFIT=1 \
  -e MIRROR_PUBLIC_ORIGIN=https://chat.chatshare.tv \
  -e MIRROR_CONTROL=http://site:8900 \
  -e MIRROR_CONTROL_KEY="$PUB_KEY" \
  -e MIRROR_CONTROL_PUBLIC=https://public.chatshare.tv \
  -e MIRROR_RUNNER_PUBLIC=https://dil.chatshare.tv \
  chatshare-mirror:<sha>
# 再挂上商业网络（连控制面用）
sudo docker network connect commercial-production chatshare-accept-unified

# 3. 临时 vhost（accept-unified.chat.chatshare.tv → 60434）
```

**验收断言**（缺一即失败）：

| # | 断言 | 期望 |
|---|---|---|
| A1 | 启动 | 无 Traceback，监听 8899 |
| A2 | 入口墙 | 401 + `请从 ChatShare 进入聊天` |
| A3 | 入席 | 用真实 ticket 走一次 `/enter` → 200 且下发 pass |
| A4 | 发送 | 一条短消息完整收尾（含完成帧） |
| A5 | 研究 | 深度研究组件渲染 + 报告生成 |
| A6 | 越权 | N1–N8 全绿 |

**任一条不过 → 停止，不切换。**

---

## 步骤 2 · 切换（低峰窗口，预算 5 分钟）

```bash
sudo docker stop chatshare-public-production-mirror-1
sudo docker rename chatshare-public-production-mirror-1 \
     chatshare-public-production-mirror-1-before-unified-<ts>
# 用统一镜像、生产 env、生产 state 起同名容器
sudo docker run -d --name chatshare-public-production-mirror-1 \
  --restart unless-stopped --network commercial-production \
  -p 127.0.0.1:60431:8899 \
  -v /home/ubuntu/chatshare-public-benefit/production/mirror-state:/public-state \
  --env-file /home/ubuntu/chatshare-public-benefit/production/mirror.env \
  chatshare-mirror:<sha>
```

**切换后 5 分钟内必须逐条确认**：

| # | 断言 | 期望 |
|---|---|---|
| C1 | 容器状态 | Up |
| C2 | 探针 5 项 | 全绿 |
| C3 | `chat.chatshare.tv/` | 401 |
| C4 | 真实入席 | 成功（观察日志 `/enter` 200） |
| C5 | 真实发送 | `send.complete 200` |
| C6 | 5xx 率 | 与切换前基线相当 |

---

## 步骤 3 · 回滚（任一断言失败）

```bash
sudo docker stop chatshare-public-production-mirror-1
sudo docker rm   chatshare-public-production-mirror-1
sudo docker rename chatshare-public-production-mirror-1-before-unified-<ts> \
     chatshare-public-production-mirror-1
sudo docker start chatshare-public-production-mirror-1
```

回滚后复验 C1–C3。**预算 30 秒**。

---

## 步骤 4 · 切换后定时比对（用户要求）

切换稳定后启用定时任务，比较"切换后"与"切换前基线"：

```bash
# /etc/cron.d/chatshare-canary-check（每 5 分钟，24 小时后自动退出）
*/5 * * * * root CANARY_CONTAINER=chatshare-public-production-mirror-1 \
  BASELINE_CONTAINER=<baseline> CANARY_DEADLINE=<ts+24h> \
  /usr/bin/python3 /opt/chatshare-bot/canary_check.py >> /var/log/chatshare-canary-check.log 2>&1
```

脚本：`tools/ops_bot/canary_check.py`（已提交）。

判据：

| 指标 | 告警 |
|---|---|
| 5xx 率 | 高于基线 1 个百分点 |
| 发送成功率 | 低于基线 5 个百分点 |
| P95 延迟 | 超过基线 2 倍 |
| 请求量 | 为 0（切换未生效） |

**24 小时后任务自动删除自身 cron**，不留僵尸告警。

---

## 时间盒

| 步骤 | 预算 | 超时动作 |
|---|---|---|
| 验收容器 | 30 分钟 | 停止，查原因 |
| 切换 | 5 分钟 | 回滚 |
| 切换后确认 | 15 分钟 | 回滚 |
| 观察 | 24 小时 | 由 `canary_check.py` 持续比对 |

---

## 为什么不做 10%

- 公益镜像写 `/public-state`（`ledger/`、`outbox.json`、`public-transfers.json`）
- 两个容器共用一个 state 目录 = 两个写者 = 读-改-写丢数据
- 要安全灰度，必须先做"状态分片"（按账号子集），这是独立工程

**在状态分片完成之前，任何形式的双容器灰度都是账本损坏。**
