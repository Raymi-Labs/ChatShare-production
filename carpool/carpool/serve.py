"""启动。`python -m carpool.serve`

日志只有 INFO，而且**格式里带毫秒**：性能验收要看应用处理时间，
而「这条请求几点几分」精确到秒是看不出 50ms 的。
"""
from __future__ import annotations

import logging

import uvicorn

from .config import settings


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s.%(msecs)03d %(levelname)s %(name)s %(message)s",
        datefmt="%H:%M:%S",
    )
    from .app import app
    from .accesslog import SafeAccessLog
    uvicorn.run(SafeAccessLog(app), host=settings.host, port=settings.port,
                log_level="info", access_log=False,
                # 反代在前面，所以要信它的 X-Forwarded-*——否则每个请求的
                # 来源都是反代自己的地址，登录记录全都一样。
                proxy_headers=True, forwarded_allow_ips="*")


if __name__ == "__main__":
    main()
