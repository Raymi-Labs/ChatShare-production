# Agent Note: 商业验证码邮件切换至 AWS SES

Status: implemented

## Problem

正式商业站使用 163 SMTP，用户要求改用 AWS 发送验证码。AWS 控制台同时提供传统 IAM SMTP 和 Mail Manager 认证入口，两者凭据及主机名不同；用户提供的 CSV 属于后者，混用会导致认证失败。

## Decision

复用用户已创建的 Mail Manager 认证入口及 `send-to-internet` 规则，经 SES us-west-2 发送。独立发信子域为 `notify.chatshare.tv`，MAIL FROM 为 `bounce.notify.chatshare.tv`。应用沿用现有 SMTPMailer，587/强制 STARTTLS 和证书验证；配置只保存到服务器 root/0600 的 env。

只替换商业生产业务站的六项 SMTP 参数，保持原应用镜像、数据库及容器主机配置。保留旧容器、env 和一致数据库快照；回退邮件服务时复用当前数据库，禁止恢复旧快照覆盖业务写入。配置细节与回滚材料见[生产说明](../../../../deploy/commercial-production/README.md#验证码邮件切换与回滚)。

## Alternatives considered

- 传统 SES IAM SMTP 不增加 Mail Manager 处理环节及其费用，是可行的后续选择。但本次用户已经提供可用的认证入口，实测投递和域名认证全部通过，无需再创建一组 IAM 凭据。两种方案切换必须同时更换对应主机和凭据。
- 保留 163 可避免本次配置切换，但不满足用户要求；保留其旧配置和容器仅用于故障回滚，不实现自动双通道重试。

## Consequences

无需改变业务代码、重建应用镜像或引入 AWS SDK。认证入口仍有按邮件量计费的 Mail Manager 处理费；不把认证入口与每月收费的开放/mTLS 入口混淆。凭据和接收测试验证码不会写入 Git 或发布资产。

43 项业务站/HTTP 验收测试通过。服务器实发测试进入授权 Gmail 收件箱，SPF、DKIM、DMARC 均通过。切换后桌面 Chrome 从正式站申请真实登录验证码、从邮箱读取并完成 Dashboard 登录。运行镜像、HostConfig、网络保持一致，六项 SMTP 环境差异符合预期，重启次数 0，数据库 quick_check 正常。未进行生产回滚演练，也未切换公益或验收环境。

历史检索：根目录没有既存 Agent Note；`mirror/notes` 和 `docs/design-v2/notes` 无 SMTP/SES 决策，现有笔记归属镜像交互或设计，与本决定无重叠。

页面对注册资格和发送结果的说明见[验证码请求反馈](../bug-fix/2026-10-27-verification-code-feedback.md)；该修复不改变此处的 AWS 配置。
