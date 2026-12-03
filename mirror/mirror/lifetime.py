"""One owner for request resources, transferred to streaming responses."""
import asyncio
import time
from contextvars import ContextVar
from functools import wraps
from starlette.responses import StreamingResponse, JSONResponse

current = ContextVar("request_resources", default=None)


class Resources:
    def __init__(self):
        self.expires_at = None
        self.gates = set()
        self.releases = []
        self.responses = []
        self.active = True
        self.retained = 0
        self.close_requested = False

    def gate(self, gate):
        if gate not in self.gates:
            gate._hold()
            self.gates.add(gate)
            self.releases.append(gate._release)

    def retain(self):
        if not self.active:
            raise RuntimeError("Cannot retain closed request resources")
        self.retained += 1
        released = False
        async def release():
            nonlocal released
            if not released:
                released = True
                self.retained -= 1
                if self.close_requested:
                    await self.close()
        return release

    async def close(self):
        self.close_requested = True
        if self.retained:
            return
        if self.active:
            self.active = False
            error = None
            for response in self.responses:
                try:
                    await response.close()
                except BaseException as exc:
                    error = error or exc
            for release in reversed(self.releases):
                try:
                    release()
                except BaseException as exc:
                    error = error or exc
            if error is not None:
                raise error


class OwnedStream(StreamingResponse):
    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self.resources.close()


def request_lifetime(function):
    @wraps(function)
    async def call(*args, **kwargs):
        resources = Resources()
        token = current.set(resources)
        transferred = False
        try:
            response = await function(*args, **kwargs)
            if isinstance(response, StreamingResponse):
                source = aiter(response.body_iterator)
                async def stream():
                    try:
                        while True:
                            remaining = None if resources.expires_at is None else resources.expires_at-time.time()
                            if remaining is not None and remaining <= 0:
                                break
                            try:
                                chunk = await asyncio.wait_for(anext(source), remaining)
                            except (StopAsyncIteration, asyncio.TimeoutError):
                                break
                            if resources.expires_at is not None and time.time() >= resources.expires_at:
                                break
                            yield chunk
                    finally:
                        try:
                            await source.aclose()
                        finally:
                            await resources.close()
                wrapped = OwnedStream(stream(), status_code=response.status_code,
                    background=response.background)
                wrapped.raw_headers = response.raw_headers
                wrapped.resources = resources
                transferred = True
                return wrapped
            if resources.expires_at is not None and time.time() >= resources.expires_at:
                return JSONResponse({'error':'authorization_expired'},status_code=403)
            return response
        finally:
            current.reset(token)
            if not transferred:
                await resources.close()
    return call
