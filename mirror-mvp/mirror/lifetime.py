"""One owner for request resources, transferred to streaming responses."""
from contextvars import ContextVar
from functools import wraps
from starlette.responses import StreamingResponse

current = ContextVar("request_resources", default=None)


class Resources:
    def __init__(self):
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
            try:
                for response in self.responses:
                    await response.close()
            finally:
                for release in reversed(self.releases):
                    release()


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
                source = response.body_iterator
                async def stream():
                    try:
                        async for chunk in source:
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
            return response
        finally:
            current.reset(token)
            if not transferred:
                await resources.close()
    return call
