# 公益隔离候选

## 历史连续性（v3.4.41）

正式公益入口为 `https://public.chatshare.tv/`，共享主页 `https://chatshare.tv/`
中的“公益站”入口跳转至此；镜像为 `https://chat.chatshare.tv/`。
兼容origin由既有网关处理，不应仅因容器origin不同而改DNS或重置Cookie。

有效席位不变；释放后优先最近成功使用过的历史账号，但必须满足同档位、健康、
席位容量和处理余量。历史优先范围为最低席位占用+1；超出范围或没有适合历史时
沿用原真实流量/任务/席位排序。明确续聊始终只恢复原账号，失败事务保留当前席位。

首页“我的历史对话”按当前浏览器匿名身份索引跨账号对话，30条一页。
schema35增加 `pb_conversation_titles` 和查询索引，不删除或重分配旧归属。
旧会话只回填经过任务引用核验的记录；其余记录在对应账号侧栏访问时，经原有
内部title outbox补齐。没有标题先显示“未命名对话”，不能把文件ID猜成聊天。
丢失Cookie、更换浏览器或设备不自动恢复匿名历史；不合并用户身份。

回归命令（cwd `carpool`）：
`PYTHONPATH=.:../mirror-mvp python -m pytest tests/test_public_history_affinity.py tests/test_public_capacity_allocation.py tests/test_public_benefit_web.py -q`。
发布和回滚事实以 `docs/archive/root/RELEASE_PLAN.md` 为准。site-only发布无需中断镜像流；
旧site镜像的schema35兼容已通过隔离副本演练，回滚保留新增表和当前业务数据。

此入口不连接商业数据库、网络或调度器。当前实现仍在开发；配置文件不表示已通过公网验收。

在专用目录准备 `compose.yml`、`.env`、0600 的 `secrets.env` 和独立 `site-state/`、
`mirror-state/`。服务间密钥由受信部署程序生成到 `secrets.env`，分别命名
`CARPOOL_ENTRY_KEY`、`MIRROR_CARPOOL_KEY`，值相同；不要复制生产 secrets.env。

`.env` 非秘密参数：

```dotenv
PUBLIC_REVISION=<完整40位已推送SHA>
PUBLIC_SITE_ORIGIN=https://<独立站点域名>:18443
PUBLIC_MIRROR_ORIGIN=https://<独立镜像域名>:18443
PUBLIC_RUNNER_HOST=<独立runner域名>:18443
```

从精确 Git archive 构建两个镜像，build context 分别为 `carpool/` 和 `mirror-mvp/`，
传入 `--build-arg RELEASE_REVISION=<SHA>`，镜像标记为
`chatshare-public-site:<SHA>`、`chatshare-public-mirror:<SHA>`。构建后核对 revision label
与 image ID；不使用 `latest`，不覆盖商业镜像。

先用站点镜像运行 `python -m carpool.public_environment` 初始化独立状态目录，origin
必须与 `.env` 一致；详细参数见 `docs/public-benefit/IMPLEMENTATION_PLAN.md`。
`docker compose -f compose.yml config --quiet` 校验后才启动。不要输出解析后的配置，
因为其中可能包含服务间密钥。

服务只发布到 loopback 60421/60422；需另设本任务独立 TLS 入口，阻止外部 `/internal/`
与镜像内部诊断接口，支持研究sandbox/runner主机及WebSocket。不能复用或编辑商业
反向代理、证书、DNS。独立证书与入口尚未准备，不可把loopback称为公网验收地址。

暂停本候选使用本目录 `docker compose stop`。保留状态和冻结快照；禁止 `down -v`，
禁止把生产旧库覆盖到公益库。正式账号移交、商业切流和权益恢复需另外执行已批准步骤。

`nginx.conf` 是当前验收入口配置：专用 `pb-*` 域、18443端口、独立证书挂载`/tls`。
32k响应头buffer沿用镜像现有部署要求，防止上游大CSP导致nginx 502。
部署时以单独容器挂载本文件；`nginx -t`通过后只reload该容器。

## 同主机账号移交准备（批准切换后使用）

`public_freeze_cli snapshot-freeze` 先生成一致性冻结快照，商业源库保持不变。
只有停止商业新准入、结算与所有旧号池 worker，并核对任务已排空后，才能以该
快照准备新的空公益库。只复制号池与出口/凭据/健康/槽位观测，不复制用户、订单、
商业历史或任何任务队列。账号原 profile、版本和绑定关系保留；商业独享用户关联
只在公益副本清空，源关联保留在冻结快照中。Free 账号保留但不计 Plus/Pro 容量。

```sh
# cwd: carpool; examples only — never run these against production before approval.
python -m carpool.public_pool_transfer --frozen /isolated/frozen-batch --target /isolated/public-state
```

目标必须已通过 `public_environment` 初始化且为空。同一快照重复执行返回原摘要，
不覆盖公益期间的新会话/任务；不同快照拒绝。源快照仍有待执行/运行中的槽位、Chrome
或车队任务则拒绝，须先在旧系统排空后重新建立冻结批次。复制中断会回滚事务，可重试。
命令只输出数量和摘要，凭据不离开目标主机，数据库权限0600；不要把该库下载为证据。

此命令不启动调度、不改变流量、不代表已完成移交。新旧**实际 worker**必须经过
`public_pool_guard`，挂载同一宿主锁目录；锁只包装网站进程不能保护外部 worker。
当前公网验收副本不启此 worker，继续只读取得现有真实观测。正式 worker 配置需指向
公益库，并复用现有 Linux Chrome profile/出口及运行时，不新建第二套恢复任务。
失败回退时先停止公益 worker、核实其所有子进程退出，再把调度权交还商业 worker；
保留公益状态目录和冻结快照，不用旧数据库覆盖它们。权益恢复日期另经批准。

正式调度入口使用 `compose.cutover.yml` 的 `cutover` profile，默认验收compose不会启动。
按同SHA从仓库根以 `carpool/deploy/chatshare-slot-worker/Dockerfile` 构建
`chatshare-public-worker:<SHA>`。`worker.json` 是既有槽位worker配置结构，权限0600，
仅把 `db` 指向 `/public-state/public.sqlite3`；既有panel/profile/出口设置由同主机受信
程序消费，不打印/下载。`POOL_AUTHORITY_DIR` 是新旧worker共享的宿主目录，须先创建，
不随业务状态卷回退或删除。`public_worker` 在读写队列前校验目标公益marker与库路径，
取得锁后才执行原sync/browser/export三路循环。

```sh
# Approval and old-worker drain/stop verification must precede this command.
docker compose -f compose.yml -f compose.cutover.yml --profile cutover config --quiet
docker compose -f compose.yml -f compose.cutover.yml --profile cutover up -d worker
# Failure rollback first stops only the public scheduler; preserve all state.
docker compose -f compose.yml -f compose.cutover.yml --profile cutover stop worker
```

循环子进程通过 `CHATSHARE_POOL_LOCK_FD` 继承已打开的同一锁，multiprocessing任务使用
文件描述符传递继续持锁；父进程崩溃也不能提前让残留任务失去保护。商业回退worker必须
以`public_pool_guard --owner commercial`包装，接管失败退出75，不能绕过锁强启。
`init: true`用于容器子进程回收；停容器后仍核对任务全部退出，禁止只停网站就声称调度已停。

## 回退副本准备（不是生产回退命令）

公益入口与所有写任务排空、调度器停止后，在同一受信主机执行：

```sh
python -m carpool.public_pool_return --frozen /isolated/frozen-batch \
  --public /isolated/public-state --destination /isolated/commercial-return
```

输出新的0600 `commercial.sqlite3`及摘要回执，保留冻结商业客户、订单、权益与历史归属，
只带回公益期号池/profile/出口/最新凭据；已撤销的旧凭据不从T0复活。公益匿名内容和
运行状态保留在原公益库，不混入商业副本。不覆盖任何源库、不启动worker、不恢复权益。
有未结束任务、账号清单变化或目标已被修改则拒绝；相同输入可重复核对。
正式回退仍需核实无残留调度、选定批准版本、停止入口后部署此副本；权益恢复日期另批。

## 全合成 Docker 切流演练

`rehearse.py` 创建随机命名的internal网络、临时合成库、真实commercial/public服务与nginx，
先验证商业登录，再冻结副本/移交/公益写入，停止公益服务注入504，生成回退副本并在合成
恢复时刻恢复权益，最后验证商业登录恢复、原商业历史保留、公益历史仍独立保留。
不挂生产state/env、不发布宿主端口、不调用真实上游；finally删除本次容器与网络。

```sh
python deploy/public-benefit/rehearse.py --revision <完整SHA> \
  --source /isolated/extracted-checkout \
  --worker-image chatshare-public-worker:<完整SHA> --nginx-image <本机已有nginx镜像ID>
```

需要已构建镜像与匹配版本的合成fixtures，不自动pull/build。该演练不能替代正式域名、
真实账号调度与生产smoke；它专门证明数据与入口切换组合，不并行占用客户资源。
