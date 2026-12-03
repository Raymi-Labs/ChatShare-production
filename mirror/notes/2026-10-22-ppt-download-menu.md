# PowerPoint 下载菜单误禁用

## 复现与原因

2026-10-22，用户本机已有常用 Chrome（原 CDP 9224）创建任务专用 Plus 对话，生成一页 PPTX，再打开文件预览、点击“下载”。实际菜单文字为 `PowerPoint （PPTX）`，浏览器 computed style 为 `pointer-events:none`，title 为“此功能未包含在当前套餐内”。截图：`work/ppt-download-investigation/ppt-live-disabled-menu.png`。未执行下载请求就已被镜像 UI guard 禁止；不是这一步的上游429。

通用操作菜单采用精确文字白名单。此前已为 Original file、Word (DOCX) 修复过相同遗漏；PPT标签未纳入。实际菜单DOM仅有通用Radix属性、动态ID和无文件语义的span触发器，没有已验证的稳定专属下载标识，因此不采用猜测性selector或放开所有菜单。

## 修复约束

`policy.GENERATED_FILE_DOWNLOAD_ACTIONS` 集中维护已支持的文件下载动作，补入实测中文全角标签和对应半角英文形式。所有档位继续复用同一scope，CSS与JS由同一policy生成。后端descriptor、资源归属、同源、签名检查均未改变；Share、Move、Work等仍关闭。今后新增格式应先检查真实DOM并补入同一集合及回归，不能散落追加。

此修复消除该确定的本地误禁用，不承诺消除文件过期、上游404/429或接口改版。最近24小时日志观察到49条descriptor上游404，未关联到本次任务，不能当作本次根因或修复后的成功。

## 验证

- RED提交 `b52e7c84`，随后 `f84e0da3` 将测试标签收窄为实际页面标签；后者定向测试明确因PowerPoint标签未在allow中失败。
- `PYTHON_DOTENV_DISABLED=1 PYTHONPATH=. /Users/Zhuanz/chat-mirror/mirror-mvp/.venv/bin/python -m pytest -q tests/test_guard.py tests/test_generated_download.py tests/test_signed_download_isolation.py`：76 passed。
- `MIRROR_TEST_PYTHON=/Users/Zhuanz/chat-mirror/mirror-mvp/.venv/bin/python node tests/generated_file_menu.browser.cjs`：DOM菜单鼠标点击、键盘backstop与DOCX预览回归PASS。辅助浏览器finally关闭。
- 后端测试增加PPTX/DOCX/PDF/HTML/PNG/XLSX/ZIP/TXT，检查字节、MIME及非所属身份拒绝；它是模拟上游测试，不能代替真实文件有效性验收。
- 实际常用Chrome已确认修复前故障；候选/生产PPTX落盘和OOXML内容检查由发布验收补充，本地GREEN不等于已上线。

## 浏览器连接踩坑

本轮browser-harness daemon alive但active browser connections=0。9224的/json/version实际健康。移除`BH_REQUIRE_EXISTING_DAEMON=1`，保持`BU_CDP_URL=http://127.0.0.1:9224`让既有harness重连原Chrome即可；无需新profile、启动新浏览器或抢焦点。

## 上线验收注意

- 下载验证不能只比较目录文件名集合。Chrome同名文件可能覆盖，文件名不增加并不等于下载失败；本轮DOCX先据此误判，随后按mtime、大小、SHA256、ZIP/XML标记确认真实落盘。需要保留下载前后的文件元信息或浏览器下载事件。
- 生产镜像不包含Node。镜像内完整guard回归首次2失败/7跳过属于测试依赖缺失；仅临时测试容器安装Node/httpx后76项全部通过，未改生产镜像依赖。

正式v3.4.21（SHA534686059f8106523a3e5e6a5f63ad58c847322a）原Chrome验收：PPTX首次下载与重开对话后二次下载字节/哈希一致；DOCX、PDF、HTML全部实际落盘。主Agent独立检查PPTX/DOCX ZIP/XML、PDF一页与文本标记、HTML标记。证据main-file-verification.json、ppt-production-enabled-menu.png、ppt-production-reopened.png均在work/ppt-download-investigation/。原来的“PowerPoint （PPTX）”误禁用已消除；这不构成未来所有上游文件接口永不失败的承诺。
