# 生产维护修复（2026-10-23）

用户授权修复每日备份和边缘日志维护，明确不改SSH。没有更换应用镜像、重启业务站/镜像或修改DNS、防火墙、SSH。

## 每日备份

部署源tag v3.4.25-ops.1 / 6d1a6dea，host脚本 /opt/chatshare-maintenance/daily_backup.py；服务单元见同目录carpool-backup.service。沿用carpool-backup.timer每天18:20 UTC加0–300秒随机延迟、Persistent=true。通过当前生产site容器内既有backup模块执行一致性快照，不绑定易过时的容器ID。

备份目录宿主为 /home/ubuntu/chatshare-public-benefit/production/site-state/daily-backups；0700目录/0600文件。包括public.sqlite3全部表（账号、席位、权益、订单、反馈图片BLOB等）。不包含独立telemetry大库、镜像Cookie/ledger、系统配置或其他项目；不是全机灾备，也不是异地备份。

每份先校验哈希、计数、integrity_check、foreign_key_check及既有业务读取，再复制到隔离临时目录并再次演练。只在成功后清理本目录超过14份且已有verified收据的快照；失败产物和旧系统备份不随意删除。

实测carpool-20261023-070254.db，15,638,528 bytes，恢复成功。SHA256 6f516a1cf735c814bc0730d00266d7baa448e1106df59abaf88ee937ff472b66。
手动验证：sudo systemctl start carpool-backup.service；systemctl show carpool-backup.service -p Result -p ExecMainStatus；journalctl -u carpool-backup.service -n 5。oneshot成功后inactive正常。
回退单元保存在 /opt/chatshare-maintenance/carpool-backup.service.before。不要恢复旧失效配置来“解决”新故障；先停timer保留全部快照，定位修复。真正恢复业务库须停写并由单独恢复流程执行，本轮仅隔离演练，未覆盖现库。

## 日志维护

当前固定源站日志edge-origin.log属主实际为www-data(33)，与采集器/维护器root:root 0600契约冲突；原失败记录隐藏具体异常，仅返回maintenance_paused_operator_required。确认当前具体失败为private_file权限验证失败。Nginx reopen会改变日志属主；没有历史证据确定最早一次变更的具体操作者。

恢复前核对了目录/inode、服务和二进制哈希、归档只读检查及无rotation pending；失败标记保留在原state及 /opt/chatshare-maintenance/edge-repair，没有删除日志、跳游标。增加维护服务ExecStartPre运行edge_log_owner.py：仅固定root-owned0700目录内、无符号链接、单硬链接、0600、group0且owner0/33的当前文件可修复属主，不放宽读取检查。其他不明权限仍失败保护。

另修复2条实际400日志中的空TLS元数据造成的enum失败：仅status400、session/verify同时空、无上游时，序列化为session='.'、verify='NONE'；NONE不表示认证成功。其余非法枚举仍拒绝，原始日志字节及游标哈希不变。tag v3.4.25-ops.2 / 7895e2d8为修复部署器，ops.3 / 39cfeb32为属主恢复工具。部署器首次运行后的属主问题另经诊断修复，不能把第一次部署写成成功。

部署时复制原356KB代码到新的内容寻址collector-source目录，仅修改edge_record导入和增加归一化模块，更新collector/maintenance路径以及collector unit哈希；未原位修改旧源。现有TLS、mTLS和访问控制未变。

复核：维护手动及后续timer均Result=success/below_threshold，归档deleted=0、unknown=7（历史审计材料保留）；采集器连续4轮once成功，最终unacked_bytes=0。最后一次重启后日志仅见capacity_reported，无新retry_or_source_invalid。真实32MiB轮转阈值尚未达到，未伪造生产大日志；原有轮转逻辑未改，完整未来轮转仍属观察项。

回退：/opt/chatshare-maintenance/edge-repair 保存旧两个service和原失败标记。停止maintenance timer和collector，恢复旧单元并daemon-reload；保留全部log/cursor/archive。旧解析器遇相同400记录会再次阻塞，不应倒退cursor或删记录。repair_edge.py为一次性修复，重复运行会拒绝，不能当常规维护入口；常规入口是systemd timer。

## 验证与限制

carpool目录命令：PYTHON_DOTENV_DISABLED=1 PYTHONPATH=. /Users/Zhuanz/chat-mirror/carpool/.venv/bin/python -m pytest tests/test_daily_backup_ops.py tests/test_backup.py tests/test_edge_empty_tls_ops.py -q --tb=short；18 passed。完整部署解析器额外正例和3个负例通过；远端属主修复正例、错误mode及symlink拒绝通过。
证据：work/server-maintenance/final.json；首次完整parser测试的seconds字符串fixture不符合原schema，修正为number后通过，未放宽时延断言。
这次是系统任务/数据恢复验证，无UI改动，不以浏览器替代真实备份和采集验证。后续应配置异机备份和独立失败通知；目前systemd失败状态和journal可查，没有新增外部邮件报警。SSH完全未动。


## 加密异机快照（B2）

`offsite_backup.py create`：显式source清单、SQLite在线backup、其他文件变更检测、SHA256清单，OpenSSL CMS AES-256-GCM加密；源站只部署接收者证书。`pull`由另一主机通过固定命令SSH账号拉取密文，以私钥解密到临时隔离目录，验证每文件哈希、SQLite完整性和隔离读写；成功后保留14个已验证密文，销毁临时明文。未验证文件不清理。

`restore --ciphertext PATH --private-key PATH --destination NEW_DIRECTORY`只接受不存在的新目录。恢复不会启动服务，不会迁移或覆盖线上数据。先核对manifest中的excluded和release，再按原compose、runtime和外部账号恢复步骤重建。每个SQLite单独一致，跨库不是同一时刻全局事务快照；已有上游任务须恢复后核验，不能直接再执行。

部署配置由受保护`/etc/chatshare-backup/*.json`提供。源站来源包含业务库、environment marker、mirror状态、compose/env/private、runtime配置及生产服务镜像身份。大体积telemetry与可重建浏览器缓存显式排除；外部上游聊天、第三方VM2API及云账户不在本站快照范围。不能把这一恢复校验称为在备用主机真实启动全部服务或完成上游重新登录。

源站unit：offsite-origin.service/timer；异机：offsite-pull.service/timer。部署需先验证源码tag、OpenSSL支持AES-GCM、SSH目标host key与独立恢复，再启用timer。密钥留在异机0700目录，私钥0600，需另行保存在用户安全存储；不要把解密密钥放进源站。

回退：停止/禁用本批两个timer，恢复已有脚本前检查版本；不删除既有密文、密钥或原daily-backups。原每日数据库备份独立保持运行。若拉取/解密/校验失败，systemd失败且不将新包记作verified，不清理旧异机包。

实测2026-10-23：OVH到LA拉取8.4MB密文，199文件哈希、1个SQLite完整性/外键与隔离事务读写成功。重复拉取仍解密验证并检查36小时时效，不把旧成功收据当当前成功。源站仅保留本工具命名的14代密文，异机保留14代已验证密文。每次通过配置containers重新读取镜像身份，不沿用安装时快照。定时源站18:35 UTC、异机19:00 UTC。新建备份解密密钥已另存本机受限ops/offsite-backup-recovery目录（0700/0600），公私钥匹配校验通过，未送回OVH；这不是云账户或上游凭据导出。恢复时需同时持有异机密文与本机/LA解密钥。

## 反馈附件入口（B5）

feedback_body_limit.py只从现有location /复制同一proxy/header配置，新增精确location = /feedback并设client_max_body_size 10m。其他入口仍1m，应用保持最多3张、每张3MiB、总体10MiB、CSRF和图片重新编码。LA现有100m无需扩大。运行前保存精确nginx配置，nginx -t通过才reload；失败恢复原文件并reload。回退使用该次--backup文件还原，先nginx -t再reload。不更改DNS、证书或上游。
