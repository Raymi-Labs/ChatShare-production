"""Access records deliberately exclude queries, headers, bodies and identities."""
import logging
import time


class SafeAccessLog:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        started, status = time.monotonic(), 500
        async def capture(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)
        try:
            await self.app(scope, receive, capture)
        finally:
            logging.getLogger("safe.access").info("method=%s path=%r status=%d ms=%d",
                scope["method"], scope["path"], status,
                int((time.monotonic() - started) * 1000))
