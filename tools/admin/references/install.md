# 安装与凭据

只在管理员之间分发整个 `chatshare-admin` 目录或对应 ZIP。代码私密分发不等于身份认证，泄露 Skill 不应授予任何权限。管理员可有相同权限，但推荐每人独立管理员账号，以便归因和撤销；本工具不创建或提升管理员权限。

解压后，从包目录运行：

```sh
python3 scripts/install.py --client codex
# 或
python3 scripts/install.py --client claude
```

分别安装到 `~/.codex/skills/chatshare-admin` 和 `~/.claude/skills/chatshare-admin`。安装器发现内容不同会停止，不覆盖本机已有修改；升级时先自行保留旧目录，再移开旧目录安装。无需 npm、pip、服务器连接器密钥。Windows 尚未验收，当前支持 macOS/Linux。

启动新的 Agent 会话并指定 `$chatshare-admin`（Codex）或请求使用 chatshare-admin Skill（Claude Code）。在本机终端执行安装目录下的 `scripts/admin.py login`；输入同一个统一后台管理员账号密码即可。账号可以是专用管理员，不需要客户账户。

无人值守调用可通过本机600权限的 JSON 凭据文件登录，结构为 `username` 和 `password`，不要把该文件放在 Skill 内。账号密码不会写入会话状态。会话、操作计划保存于 `~/.local/state/chatshare-admin/production`，目录700、文件600；测试环境另设目录。不要分享、提交或打包该状态目录。默认HTTP代理沿用本机环境，仍验证TLS；代理故障应修复网络，不关闭证书验证。

卸载 Skill 不等于退出。先执行 `logout`，再移除安装目录。密码重置/管理员撤权/会话到期后，工具应拒绝后续操作，重新登录不能恢复已撤销的权限。

账号导入接受纯 ST 文件，或包含 ST 的JSON原文（由服务端既有导入器解析），工具只读取，不展示。原始文件由管理员保管；本工具不删除管理员提供的原文件。
