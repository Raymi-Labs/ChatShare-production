"""附件一旦被塞进输入框，客户端到底往外试了什么。

为什么要这么量：附件能选、缩略图能出来、消息也能发出去，而上游回「未见图片」，
镜像日志里**一次 `POST /backend-api/files` 都没有**。在页面里包一层 `fetch` 看不见
service worker 那条路，所以这里用**资源时间线前后取差**——它包含 SW 代发的请求，
也带状态码。

    BU_CDP_URL=http://127.0.0.1:9344 browser-use < tools/probe_upload.py
"""
from __future__ import annotations

import json
import os
import sys
import time

sys.path.insert(0, os.path.join(os.getcwd(), "tools"))
import walklib                                                    # noqa: E402
from walklib import enter_chat, log_in, settle, value              # noqa: E402

walklib.bind(globals())

SNAPSHOT = """JSON.stringify(performance.getEntriesByType('resource')
    .map(r => (r.responseStatus || 0) + ' ' + r.name.replace(location.origin, '')
              + ' ' + Math.round(r.encodedBodySize || 0)))"""


def snapshot() -> set[str]:
    return set(json.loads(value(SNAPSHOT) or "[]"))


log_in(os.environ.get("WALK_LABEL", "mix1"))
print("进聊天", f"{enter_chat():.1f}s",
      "构建:", str(value("document.documentElement.getAttribute('data-build')"))[:14])
settle(3.0)

# 图**当场拼**，不是读一个别人留下的路径：/tmp 里那份可能是上一轮的
# 陈旧字节，而坏的 PNG 在这里表现出来的样子是「上传成功、上游解不开」。
walklib.png_fixture("/tmp/walk-upload.png")

before = snapshot()
print(f"记下 {len(before)} 条资源，现在把文件塞进输入框")
node = cdp("DOM.getDocument")["root"]["nodeId"]
ids = cdp("DOM.querySelectorAll", nodeId=node, selector="input[type=file]").get("nodeIds") or []
print("文件框:", len(ids))
if not ids:
    raise SystemExit("没有文件输入框，这个页面没法量")
cdp("DOM.setFileInputFiles", files=["/tmp/walk-upload.png"], nodeId=ids[0])

for wait in (3, 8, 15):
    time.sleep(wait if wait == 3 else wait - 3)
    fresh = [row for row in snapshot() - before
             if not row.endswith(" 0") or True]
    print(f"\n附件塞进去 {wait}s 之后，新出现的资源 {len(fresh)} 条：")
    for row in sorted(fresh)[:24]:
        print("   ", row[:110])
    # 缩略图是**本地**读的，所以「有缩略图」不等于「传了」——两件事分开报。
    print("   附件在输入框里:", walklib.wait_for(
        "!!document.querySelector('form img, main img')", 6) is not None)
    if any("backend-api/files" in row for row in fresh):
        print("   **上传握手出现了**")
        break
