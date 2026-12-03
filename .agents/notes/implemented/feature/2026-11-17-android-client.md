# Agent Note: Android在线客户端与真机验收

Status: implemented

## Problem

用户需要可安装APK，复用当前商业及公益网页能力；完成Redmi非支付、购买入口和隔离模拟支付验收后交付正式签名包，不实际扣款。

## Decision

使用Android原生WebView加载正式商业网站，公益入口沿用网页。服务端身份、订单、号池、内容与权限保持原有归属。不内置上游凭据或管理员接口，不使用addJavascriptInterface。用户所连Redmi Android 15没有Chrome或Custom Tabs服务，系统WebView131可用，先用此真机开发包验证兼容性。开发包开启WebView调试，仅用于本机ADB验收，正式版必须关闭并采用独立受保护签名流程。

站内可信HTTPS精确域名留在WebView；外部跳转需用户确认，未知协议拒绝；TLS错误默认取消。上传通过系统文档选择器，不申请全盘读写权限。下载复用服务器授权，写MediaStore.Downloads。会话持久化使用WebView私有Cookie存储，不拷贝浏览器用户会话、不重置测试账号密码。

真机证实生成文件预览成功，但下载按钮创建blob并程序化点击带download属性的a；原生DownloadManager无法读取renderer内的blob。新增仅向精确信任origin的主文档传递的WebMessagePort，页面导航时作废并关闭。只接收待保存文件名、MIME及base64内容，不提供文件读取、Shell或Cookie接口；写MediaStore.Downloads，名称清理，不需存储权限，失败清除本次未完成条目。blob及HTTPS下载上限均32MiB，不将blob或Cookie交给外部浏览器。

HTML查看器和文件卡片给出相同字节及`.html`下载文件名，但前者用`text/plain`，使Android MediaStore追加`.txt`。只对明确以`.html`结尾且类型为`text/plain`的blob校正落盘类型；不解析或自动打开内容, 不调整预览隔离或其他文件类型。

正式版收尾：普通HTTPS下载不再把Cookie交给自动跟随重定向的DownloadManager，改为关闭自动重定向的HttpURLConnection逐跳核对同origin并写MediaStore，跨域拒绝；统一32MiB上限。正式版关闭调试、采用独立受保护签名，证书不同不擅自卸载开发包或清除原登录。相比禁止所有HTTPS下载，该路径保留同站下载；相比沿用自动重定向，代价是跨站签名跳转明确不支持，不能默默转交凭据。

## Alternatives considered

- TWA最接近浏览器且维护少，但该真机无Custom Tabs提供者；要求用户另装浏览器不符合本次兼容目标，暂不采用。
- 原生重写可深入控制界面，但会重复维护聊天及文件协议，当前功能不变的需求不足以支撑成本。
- 用现有SDK标准工具直接编译，避免为了无第三方依赖的单Activity引入完整构建依赖树；后续引入AndroidX或多模块时重新评估Gradle标准工程。

## Testing

Redmi开发包已验证登录、聊天发送/重读、TXT上传、TXT/CSV/HTML预览及落盘、后台与强制停止后登录保持。共享购买/续费入口修复见[入口决定](../bug-fix/2026-11-17-purchase-renewal-entry.md)。隔离模拟签名支付通知经真实业务/control事务续费+24小时，重复通知不重复加时，APK展示一致；无生产付款或权益写入。

Java检查URL22、文件名4、HTTPS下载14场景，Node blob10场景。最终0.1.4-test安装保留会话；普通HTTPS真机下载公开PNG与源SHA256一致，实际镜像页blob合成内容正确。业务首页blob探针被CSP拒绝，属于探针位置错误，不削弱策略。正式1.0.0关闭调试，独立签名与清单检查通过；详见android/README.md及RELEASE_PLAN。

## Consequences

在线壳避免平行维护业务规则，但依赖系统WebView和网络；不保证后台无限维持连接。语音未实现，超过32MiB、跨origin下载不支持，扩大需求时需重新评估分块保存和权限。真实扣款/外跳回流、原生Back手势与正式签名安装未验；不把等价开发构建验收混称正式包全链路完成。开发/正式证书不同，切换正式包需用户决定是否卸载测试版；签名材料在本机受限目录，后续升级依赖保留同一密钥。活跃笔记未发现既有Android决定，历史图片恢复笔记仅非真机测试，无重叠。
