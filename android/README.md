# ChatShare Android 1.0.2

原生单Activity WebView在线客户端，复用现有商业业务与镜像授权；公益入口仍通过网站进入。不包含服务器、账号池或上游凭据。正式签名 1.0.2 已在授权 Redmi 上覆盖安装；旧版主要功能及隔离模拟支付已验，新版安装后的登录页面复验待设备解锁。具体证据见[发布记录](../docs/archive/root/RELEASE_PLAN.md)。

## 本地构建

需要JDK17+、Python3、Android SDK platform35与build-tools35.0.0；ANDROID_HOME可指定SDK。无第三方Android运行依赖。

```sh
python3 android/build.py
python3 android/build.py --release
javac --release 8 -d android/build/policy-tests android/src/tv/chatshare/android/UrlPolicy.java android/src/tv/chatshare/android/DownloadNames.java android/src/tv/chatshare/android/SafeDownload.java android/tests/UrlPolicyTest.java android/tests/SafeDownloadTest.java
java -cp android/build/policy-tests tv.chatshare.android.UrlPolicyTest
java -cp android/build/policy-tests tv.chatshare.android.SafeDownloadTest
node android/tests/blob-download.test.cjs
```

开发包：`android/build/test/chatshare-test.apk`，0.1.5-test/versionCode7，允许本机WebView调试。正式包：`android/build/release/ChatShare-1.0.2.apk`，1.0.2/versionCode9，关闭应用和WebView调试。包名均为`tv.chatshare.android`，Android10+。1.0.2沿用正式签名及已选图标，对应黑白产品馆网页发布；页面从服务器加载，不随 APK 内置。未更改聊天、支付、下载或权限。

## 安装提示与分发

固定包名及正式签名支持正式版覆盖升级，不保证绕过手机安装扫描。未知来源授权、从未扫描的新应用提醒与恶意行为判定是不同机制，须以手机原文定位。当前只联网、禁调试、无自安装/无障碍/短信/全盘读取权限；不添加规避检测的加壳、假安装来源或关闭安全中心步骤。

长期可评估小米应用商店开发者认证、必要资质及隐私合规审核；若被明确误判，按平台官方流程提供同一签名APK复核。尚未申请或获准，不承诺消除所有提示。参考[小米风险应用审查标准](https://dev.mi.com/distribute/risk-app-review.html)与[Google Play Protect说明](https://support.google.com/android/answer/2812853?hl=en)。用户提供的图形为OpenAI标志，换色不等于原创或获授权；仍使用独立ChatShare名称，不宣称官方客户端，商店提交前需核对标志使用许可。

正式签名材料保存在构建者本机工作区外`~/.local/state/chatshare-android/`，私钥及密码文件权限0600，不随源码/APK交付。后续更新必须沿用同一正式密钥，维护者须另行妥善加密备份，不能上传Git或发到聊天。开发与正式证书不同，正式包不能覆盖测试版；未得到用户允许不得自动卸载、清数据或丢弃现有登录。正式版之间可沿用证书升级。

## 真机安装和验收

仅对用户明确授权的手机操作，不解锁Bootloader、不关闭系统安全防护。USB安装被手机策略禁止时，将开发包通过ADB传入Download，由用户手动安装；禁止通过修改系统设置绕过厂商安装限制。

真实验收顺序：用户登录指定测试账号，验证既有权益 → 合成新聊天及重读 → 系统文件选择器上传 → 生成文件预览和下载后内容检查 → 返回键、键盘、切后台与重启保持会话。未知生成不重复发送。失败必须区分本地WebView、本站和上游，不放宽服务器权限。

仅测试本任务应用的WebView调试端口。禁止读取或输出Cookie、密码和验证码。完成后移除临时ADB转发，保留手机已安装应用和用户会话，除非用户要求移除。

## 当前边界

只声明INTERNET，无全盘存储、相机或麦克风权限；不使用addJavascriptInterface。blob下载用精确信任origin的主文档WebMessagePort传递待保存内容，经MediaStore写Download；导航后端口作废。该通道不提供设备文件读取、Shell或Cookie能力。普通HTTPS下载逐跳验证同origin，不把Cookie带到另一域名；跨站跳转拒绝，TLS错误不忽略。两条下载路径均限制32MiB，失败删除本次未完成条目；外部应用跳转需确认。

Redmi已验：原测试账号登录、聊天发送/重读、TXT上传、TXT/CSV/HTML预览及实际下载、后台返回/强制停止后登录保持。共享网页购买/续费修复已上线。隔离模拟支付通过真实验签及开通/续费事务，精确加24小时、重复通知不重复加时、App刷新一致；无生产模拟付款或权益写入。

未验：真实第三方扣款、支付App外跳/回流、原生Back手势（ADB系统权限拒绝）、正式版 1.0.2 安装后的完整业务流程。语音未实现，不保证后台常驻；跨origin签名下载拒绝，超过32MiB请使用浏览器。业务首页CSP拒绝fetch blob，文件保存探针须放实际聊天站，不放宽CSP迁就测试。

设计取舍见[Android决定](../.agents/notes/implemented/feature/2026-11-17-android-client.md)。官网首页、「我的服务」和站内公告提供[正式 APK 下载](https://chatshare.tv/static/downloads/ChatShare-1.0.2.apk)。服务端发布从已校验的正式 APK 制品注入版本化下载地址；不要把 APK 或签名材料加入 Git。
