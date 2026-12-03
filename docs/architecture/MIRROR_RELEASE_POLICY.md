# 镜像发布纪律

状态：生效
日期：2026-11-21
起因：2026-11-21 修复文件下载缺陷时，只给商业镜像打了新标签，公益生产镜像仍停在旧版本，
两个面向用户的栈各跑一份代码。事后核查才发现，部署流程里没有任何一步会拦这种事。

## 不变量

**每个生产镜像必须运行其声明通道上的版本；两个通道可以不同，但不得偏离声明。**

2026-11-22 起，商业与公益是**有意分叉**的两个通道：

| 通道 | 容器 | 用途 |
|---|---|---|
| `commercial` | `commercial-production-mirror` | 商业站，开放 Work |
| `public` | `chatshare-public-production-mirror-1` | 公益站，不开放 Work |

声明文件：`/opt/chatshare-mirror-channels.json`（0600，单行一个通道一个版本）。
它是旧版发布脚本的目标版本声明，仅用于部署时校验；运行告警不读取它。

遗留容器 `chatshare-public-benefit-mirror-1` 不属于适用对象（旧栈，无流量）。

## 三道防线

### 1. 看门狗（已上线）

`chatshare-image-guard.timer` 每 15 分钟检查两站的镜像容器是否在运行。

- 某容器从运行变为未运行 → 推 QQ 群告警；同一次未运行不重复推送
- 不比较镜像标签，也不因通道声明过期告警。部署时的版本核对仍保留

脚本：`/opt/chatshare-alerts/image_guard.py`，源码 [image_guard.py](../../tools/ops_bot/image_guard.py)。
状态：`/opt/chatshare-alerts/image_state.json`

它只报警，不改生产。改生产永远要人做决定。

### 2. 部署纪律（人工步骤）

一次镜像更新，按这个顺序：

1. 记录目标通道当前镜像 tag 和 ID，作为回滚点
2. 构建新镜像，打**不可变**标签（`p0-<git 短 SHA>`，不用 `latest`）
3. 只更新目标通道，不动另一个通道
4. 更新 `/opt/chatshare-mirror-channels.json` 中该通道的版本
5. 跑一次真实请求验证服务可用
6. 失败则回滚该通道，不影响另一个通道

发布推荐直接用脚本，它把 3–5 步做成原子操作：

```
chatshare-mirror-release.sh apply <commercial|public> <tag>
chatshare-mirror-release.sh verify
```

### 3. 发布时检查通道声明

- 版本只写在 `/opt/chatshare-mirror-channels.json`，一个通道一行
- 部署脚本按通道读取并更新，不允许在别处硬编码
- 脚本结束时自证：该通道实际镜像等于声明版本
- 两份部署通道**允许版本不同**，这是产品差异（商业开 Work，公益不开），不是漂移

## 验收

- 看门狗定时器处于 active 状态
- `chatshare-mirror-release.sh verify` 输出 OK
- 两个通道分别匹配各自声明
- 运行 `image_guard.py --check` 无副作用核对两站运行状态；标签变化和停机去重用隔离测试演练，不改生产声明或停生产容器

## 反面教材

不要用 `docker compose up --no-deps <service>` 之前先重命名旧容器来"保留回滚点"再整体重建——
2026-11-20 的一次操作里，这个顺序导致 compose 把 `-before-*` 容器全部清理掉，回滚点丢失。
回滚点应该用镜像 tag 保留，不是用容器名保留。
