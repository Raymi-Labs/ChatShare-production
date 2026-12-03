# OVH Linux Chrome：五个 VM runtime

2026-10-19接入修正：`/health`的`running`表示API服务在线，`ready`检查固定Chrome版本、Xvfb/x11vnc/websockify及noVNC资产，`browser_running`单独表示活动浏览器租约。空闲服务可以接受导入，不要求先有导入会话才能就绪。Chrome使用`--restore-last-session`恢复持久profile中的会话Cookie。

系统服务账号的XDG配置/缓存目录位于该账号profile内部，避免Chrome Crashpad尝试写入不可写的共享home而报`--database is required`；不放宽systemd写路径或关闭沙箱。

Pro现有无认证回环SOCKS可通过受限服务端配置`upstream={"host":"127.0.0.1","port":11080,"allow_loopback_noauth":true}`接入；只接受显式字面量回环地址，公网代理仍必须认证。此配置不得由浏览器请求指定；mirror继续使用已验证的Docker网关转发，两侧出口须一致。更新先在独立公网测试服务验收，再用于生产账号迁移。

本目录交付安装脚本和运行代码，不代表已经安装或上线。2026-10-18 槽位控制台 v2
以这里的操作步骤为准：9 个付费账号映射，5 个 Free 保持原服务路径；Chrome 只供管理员
登录、保活、捕获，乘客继续由 mirror Gate 发送。所有操作由部署主 Agent 在获准后执行。

## 网络与端口

worker、carpool、mirror 使用同一个 Docker bridge，默认 `172.30.0.0/24`，宿主网关
`172.30.0.1`。部署前确认网段不冲突；改网段时同时修改 release target、routes、worker
配置和 `chatshare-host-relay.service`。relay 只监听该网关 IP，校验连接来源属于该子网，
转发以下固定端口至宿主 `127.0.0.1`，不绑定 `0.0.0.0`，不开放 VNC/CDP/SOCKS。

| VM | API / bridge relay | CDP | VNC | WebSocket | SOCKS bridge | DISPLAY |
|---|---:|---:|---:|---:|---:|---:|
| vm-plus-pool-1 | 8793 | 9223 | 5901 | 6081 | 11090 | 91 |
| vm-plus-pool-2 | 8794 | 9224 | 5902 | 6082 | 11091 | 92 |
| vm-plus-pool-3 | 8795 | 9225 | 5903 | 6083 | 11092 | 93 |
| vm-plus-pool-4 | 8796 | 9226 | 5904 | 6084 | 11093 | 94 |
| vm-pro-dual | 8797 | 9227 | 5905 | 6085 | 11094 | 95 |

panel 的额外 relay 端口是 `8787`。runtime API、CDP、VNC、websockify、SOCKS 原始
监听全部在宿主回环。Chrome 的 profile 路径为
`/var/lib/chatshare-linux-chrome/<vm>/profiles/<member>`，目录 0700；各 runtime 单独文件锁。
同 VM 同时一个会话，不同 VM 可并行。Chrome 的出口由 worker 从该 VM 的 `egress.url`
经认证内部 API 提供，runtime 校验 `proxy_id`，`proxy_bridge.py` 转为本机无认证 SOCKS。
mirror 也读取这条 egress，不能另设 Chrome 代理或 direct fallback。

独立自管部署可在 worker 配置使用 `managed_only: true`，并通过 `slot_routes` 列出
确切的自管槽位；同步不再访问 VM2API，拒绝旧中继槽位。混合部署不要启用此设置。

## 配置

以下真实配置均是普通 0600 文件，不进 Git、不打印；示例只含占位符。

- `worker.example.json` → private/worker.json；`slot_routes` 列出五个 VM 和允许 tier。
  同步从 panel 的 VM/proxy 生成 `g-slot-<vm>` 出口。旧 `relay_socks` 显式配置仍可兼容，
  新安装使用 panel 模式，不把一个 relay 当成五个 VM 的默认出口。
- `routes.example.json` → private/chrome-routes.json，console 与 worker 共享内容。
  `bridge_host` 必须精确匹配 URL 中的私有 IP，且 URL 有显式端口。
  每 VM 填入对应 API key、panel proxy_id 和实际探测 timezone。
- `instances.py --version <完整版本> --output <空目录>` 生成五个 `.example.json`。
  填好后安装为 `/etc/chatshare-linux-chrome/<vm>.json`，所有者 `chatshare-chrome`、0600。
  保持生成的端口和隔离目录；timezone 必须取探测结果，不能按 VM 名猜测。
- `vm2api.pool_config_root/<vm>/account-pool.json` 是只读成员元数据。
  将经过授权的成员文件放入 private/pool-metadata 的同名目录，worker 只提取 accounts ID，
  再通过只读 VM 接口读取 concurrency/weight；不存邮箱或原 panel 对象。

## 安装（部署主 Agent 执行）

1. 取得经过来源、SHA-256 和版本核验的 Google Chrome `.deb` 与官方 noVNC **v1.6.0**
   归档。Chrome 完整版本由发布方固定，大版本必须受 `curl_cffi==0.16.3` 支持。
   不自动跟随 stable。Chrome 正常 sandbox 保留，不使用 `--no-sandbox`。
2. 在批准的 release checkout 安装依赖与服务文件。脚本默认只预览；`--apply` 才变更：

   ```sh
   bash deploy/linux-chrome/install.sh
   bash deploy/linux-chrome/install-instances.sh
   sudo bash deploy/linux-chrome/install.sh --apply \
     --deb /approved/google-chrome.deb --version '<full-version>-1' --sha256 '<sha256>' \
     --novnc-archive /approved/noVNC-1.6.0.tar.gz --novnc-sha256 '<sha256>'
   sudo bash deploy/linux-chrome/install-instances.sh --apply vX.Y.Z
   ```

   两个安装脚本均不启动服务。install-instances 创建专用用户、venv 和五个持久目录，
   安装 `chatshare-linux-chrome@.service` 和 `chatshare-host-relay.service`。
3. 按上节准备私有配置。release compose 会为 carpool 只读挂载 chrome-routes.json，
   worker 挂载 private 目录和可写数据库目录。代码在镜像内，不能挂载宿主代码。
4. 迁移到 schema 19 并启动批准 digest 的三个容器，确认 Docker bridge 已建立。
   停用旧 slot-worker timer，避免旧 worker 抢任务；不要停启或重置任何 vm2api VM。
5. 明确批准后启动五个 runtime 与 relay：

   ```sh
   sudo systemctl enable --now chatshare-linux-chrome@vm-plus-pool-{1,2,3,4}.service \
     chatshare-linux-chrome@vm-pro-dual.service chatshare-host-relay.service
   ```

   runtime 启动时不打开 Chrome；管理员创建导入会话时才打开。
6. nginx 将 `/console/` HTTP 和 WebSocket 都转发至 carpool，使用
   [nginx-noVNC.conf](nginx-noVNC.conf) 片段。不得代理任何原始 VNC/CDP/WebSocket 端口到公网。
   public_origin 必须是管理员浏览器实际 Origin；Origin 精确匹配与管理员 session 校验在
   carpool 中进行。runtime bearer 不传浏览器。一次性 token 经 POST 获取、首帧消费，
   有效 60 秒，不出现在 URL；断线重开需要新 token。禁用该路径 access log 和缓存。
7. 控制台“刷新全部槽位”，检查五条新鲜快照、proxy_id、IP/时区、egress、成员。
   如 panel 没有 geo，先“探活”补齐 IP/时区。确认后应用 9 个映射，查看每行及探活结果。
   映射不会新建凭据或改 VM 状态；保留当前凭据版本，递增绑定/服务 revision，mirror 按
   现有缓存刷新及 Gate 轮换逻辑切换，不需要重启。Free 不映射、不新售，已有服务保留。

## 管理员导入

Chrome 的分区 Cookie 保留在原浏览器内，不导出到无法表达分区作用域的 HTTP jar；
若 ST 或设备身份 Cookie 本身分区，则拒绝导入。省略可选分区 Cookie 后仍必须通过
全部真实上游验证；不能移除分区字段再冒充普通 Cookie，也不能关闭校验器的分区拒绝。

VM2API 将多个 Plus 账号放在同一 VM 时，worker 的 `vm2api.pool_member_policy`
设为 `shared_vm`。成员身份来自只读 `account-pool.json`；并发和权重来自所属
VM，属于共享上限，不能按成员相加。默认 `member` 保持独立成员 VM 的接口。
同步不得通过捕获 404 自动猜测部署结构。可用
`pytest carpool/tests/test_shared_vm_members.py` 验证此配置路径。

账号卡打开向导会预选已有账号；VM 卡先选成员。选择 tier + 槽位，不选 purpose。
已有账号必须匹配 account_id 和已知邮箱；没有历史邮箱时首次成功验证建立邮箱基线。
新账号从上游自动识别。guest/Free、身份/套餐不匹配直接拒绝，显示实际 account_id/email/plan，
不能强制覆盖；失败不创建半成品账号。账号 profile 已归属其他账号时拒绝。

“打开 Chrome”完成后在新标签进入 noVNC，登录 ChatGPT，再在向导“捕获并验证”。
capture 包含 HttpOnly cookie。校验经过同一 egress 检查 session、/me、/accounts/check、
会话列表、设备、Linux Chrome 版本和出口。通过后 300 秒内确认提交新凭据版本、真实
client_profile、slot/egress 和 revision，失败保留旧版本。手动 ST 也可替换当前 runtime
捕获中的 session cookie 后走同一校验；必须先打开 Chrome，不生成虚构设备档案。
仍支持完整 schema-v2 bundle 或显式 cookie scope + profile 的手动兜底。

关闭 noVNC 标签只释放交互连接，不关闭 Chrome，会话到创建时刻起 15 分钟 TTL 结束。
可重新打开；取消/提交会排关闭任务。捕获时禁止并行交互。worker 每轮最多并行处理五个
Chrome 任务，同 VM 的 Chrome 任务串行；sync/browser/export 独立循环，长导入不会阻塞同步。租约 300 秒、CAS 和 observation generation 阻止
过期任务覆盖新结果。每 300 秒同步，距最后成功同步满 900 秒标 stale；失败不刷新成功时间。

## 验收与回滚

本地使用 fakes/ASGI/transport；不把单元测试当成真实 runtime 验收。上线时逐项记录：
五实例进程/监听地址、版本与 digest、bridge 内 panel/API 可达、外部不能连 raw ports；
两 VM 并行、同 VM 冲突拒绝、profile 隔离、tab 关闭后 TTL；无管理员/错误 Origin/重放
拒绝；捕获→身份校验→提交→mirror 连续三次完整回复，以及 mirror 重启后仍为登录态。
所有检查不记录凭据值、cookie、ST、seat pass 或 proxy URL 中的认证信息。

映射回退用车队顶部逐行撤销，恢复旧 slot/egress 并再次递增 revision；若后续绑定或凭据
版本已变化，撤销拒绝，避免覆盖新导入。同步探活结果保留在批次行的任务链接。
暂停新导入时只停相应 runtime 服务和新 worker，保留 profile/数据库/审计。
恢复兼容 schema 19 的上一 immutable release set，按 RELEASE-SET.md preflight；禁止让
schema 18 镜像读取新库或自动 downgrade。若需恢复迁移前备份，必须另行批准维护窗口，
并核对迁移后的业务写入，不能用回滚脚本丢弃新订单。

cookie checkpoint 复用 `(account_id, credential version, upstream origin)`；绑定变更
只轮换 Gate，不回放旧捕获。旧 binding-keyed checkpoint 须重验后写新凭据版本。
单 writer 文件锁、损坏拒绝恢复、过期 cookie 过滤与原子 checkpoint 写入均保留。


最终复审修复：安装目录按 release tag 固定，重复安装同一目录会拒绝。宿主 inventory 的版本、
已安装制品 hash、原 Chrome/noVNC 包 hash、配置协议和 systemd unit 必须通过
[release preflight](../../carpool/deploy/RELEASE-SET.md)。部署前填真实值，不能使用示例零 hash。


## 公益后台 ST 导入（v3.2.2）

`/admin` 的 ST 文本框使用现有唯一worker处理，新增私有runtime端点
`POST /profiles/pb-<24hex>/import-session`：受限大小输入、按3933字符分片，正常
Browser.close后重开再capture，后端验证真实Plus身份与出口才提交。需要安装
session_import.py（install-instances.sh已包含），不对公网开放runtime/CDP。
`/profiles/pb-<24hex>/discard` 只供worker清理失败临时profile；不能删已绑定账号。

schema27新增public_chrome_profiles为公益新profile登记来源，快照同步会合并原
pool-metadata和登记成员；不改VM面板或其代理。public_st_requests保存管理员提交的
幂等键，不含ST；ST临时复用既有受限chrome_imports.bundle_json并在终态清除。
发布先更新隔离runtime验证，再在确认生产runtime空闲后更新对应代码并重启；
保留旧runtime路径和site/worker镜像以回退。新增两表可由旧版忽略，不逆向删表。

升级前逐个实例核对systemd WorkingDirectory、ExecStart、DropInPaths；不能只看模板。保留既有 `--safe-diagnostics` 与页面就绪等待。v3.2.2已兼容现场slot1/slot2的独立override。

## 公益槽位管理执行器

`controller.py` 仅接受已认证的 ensure / inspect / pause / delete 动作。独立受限配置指定
state_dir、runtime_dir、python、bridge_host、routes_file、ports_file、existing_slots和template。
Web/worker保持私有配置只读，控制器原子更新routes_file；禁止给Web挂Docker socket。
现有实例须逐个记录原配置和drop-in。新增槽位ID固定pb-slot随机格式，自动分配20000起端口，
profile位于固定根目录；动态relay读取私有ports_file，原固定端口继续保留。
代理只接受SOCKS5，公网无认证代理需明确配置allow_public_noauth，DNS验证后固定地址；
既有Pro回环上游保留受限配置。新增配置必须通过隔离公网验证后发布，不能直接运行示例上线。

维护失败不会自动重新启用账号：controller恢复旧配置文件并保持runtime停用，管理员可
再次“检测并恢复”。已有手工暂停账号保持暂停。端口分配同时检查登记、实际监听和X display，
避免候选与生产控制器在同宿主发生冲突。只有指定Docker私有桥接网络可访问relay；宿主
`--network host`探针可能被现有NAT转换源地址，不得因此放宽relay到公网来源。

ST新profile导入先导航固定官方origin，再检查页面、device cookie及真实身份；原捕获
路径不自动导航。`--safe-diagnostics`配合`StandardError=journal`仅输出固定阶段/耗时/结果，
不能把原始Playwright异常或配置写入journal。

删除动作允许幂等重试：资源已删除而路由发布中断时，再次 delete 完成 relay/route 清理；
inspect/ensure 仍拒绝复活已删除槽位。回归：`pytest carpool/tests/test_public_slots.py -k repeated_delete`。
