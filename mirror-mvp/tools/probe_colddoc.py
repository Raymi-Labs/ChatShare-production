"""重启镜像之后，第一份文档和后面几份到底有没有不同。

为什么这么问：实测两次「部署/重启之后的第一轮进聊天」都**没有输入框**
（侧栏在、页面无报错、`#prompt-textarea` 不存在），而不重启时每一次都 3 秒进去。
所以先看服务侧那一份文档是不是不一样——把「重启后的前三份」抓下来比。

cookie 自己换：`/chat/enter`（业务站）拿票据，`/enter`（镜像）换席位 cookie。
**不打印 cookie 值**。

    .venv/bin/python tools/probe_colddoc.py            # 只抓，不重启
    .venv/bin/python tools/probe_colddoc.py --restart  # 先重启再抓
"""
from __future__ import annotations

import hashlib
import json
import pathlib
import subprocess
import sys
import time

from curl_cffi import requests

CARPOOL = "https://next.chatshare.tv"
CHAT = "https://chat.chatshare.tv"
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 " \
     "(KHTML, like Gecko) Chrome/155.0.0.0 Safari/537.36"
OVH = "ubuntu@15.204.47.100"
KEY = "/Users/Zhuanz/.ssh/chatshare_deploy"


def seat_cookie() -> str:
    sid = pathlib.Path("/tmp/walks/mix1.sid").read_text().strip()
    with requests.Session(impersonate="chrome", timeout=60) as s:
        r = s.post(f"{CARPOOL}/chat/enter", data={},
                   headers={"Cookie": f"cs_sid={sid}", "User-Agent": UA},
                   allow_redirects=False)
        ticket = ""
        if r.status_code in (302, 303):
            location = r.headers.get("location", "")
            for part in location.split("?", 1)[-1].split("&"):
                if part.startswith("t="):
                    ticket = part[2:]
        if not ticket:
            raise SystemExit(f"换不到票据：{r.status_code} {location[:80]}")
        r = s.get(f"{CHAT}/enter", params={"t": ticket},
                  headers={"User-Agent": UA}, allow_redirects=False)
        for header in r.headers.get_list("set-cookie") if hasattr(
                r.headers, "get_list") else []:
            if header.startswith("__chatshare_seat="):
                return header.split(";")[0]
    raise SystemExit("换不到席位 cookie")


def guard_section(body: str) -> tuple[int, str]:
    """我们注入的那段（数字里带 -chat 之类标记的那块）的长度与指纹。"""
    marks = ("chatshare", "__chatshare")
    hit = ""
    for mark in marks:
        at = body.find(mark)
        if at >= 0:
            hit = body[max(0, at - 200):at + 4000]
            break
    return len(hit), hashlib.sha256(hit.encode()).hexdigest()[:12]


cookie = seat_cookie()
print("席位 cookie 换好了（值不打印）")

if "--restart" in sys.argv:
    out = subprocess.run(
        ["ssh", "-i", KEY, OVH,
         "cd /opt/chat-mirror-mvp && sudo docker compose -p chat-mirror-mvp "
         "-f docker-compose.mvp.yml restart 2>&1 | tail -1"],
        capture_output=True, text=True)
    print("重启:", out.stdout.strip()[:60])

with requests.Session(impersonate="chrome", timeout=60) as s:
    for round_no in range(3):
        started = time.time()
        r = s.get(CHAT + "/", headers={"Cookie": cookie, "User-Agent": UA},
                  allow_redirects=False)
        body = r.text
        length, fingerprint = guard_section(body)
        print(f"第 {round_no + 1} 份: {r.status_code} {len(body):>7d} 字节 "
              f"用时 {time.time() - started:5.2f}s "
              f"我们的那段 {length} 字节 指纹 {fingerprint} "
              f"输入框标记={'prompt-textarea' in body} "
              f"composer={'composer' in body}")
        pathlib.Path(f"/tmp/colddoc-{round_no + 1}.html").write_text(body)
        time.sleep(3)
