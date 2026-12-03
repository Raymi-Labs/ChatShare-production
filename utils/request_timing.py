"""Small, credential-free Server-Timing spans; not response-body buffering."""
import asyncio
from contextvars import ContextVar
from functools import wraps
from time import perf_counter

_current = ContextVar('request_timing', default=None)


def timed(name):
    def decorate(function):
        def record(start):
            values = _current.get()
            if values is not None:
                values[name] = values.get(name, 0) + (perf_counter() - start) * 1000
        if asyncio.iscoroutinefunction(function):
            @wraps(function)
            async def asynchronous(*args, **kwargs):
                start = perf_counter()
                try:
                    return await function(*args, **kwargs)
                finally:
                    record(start)
            return asynchronous
        @wraps(function)
        def synchronous(*args, **kwargs):
            start = perf_counter()
            try:
                return function(*args, **kwargs)
            finally:
                record(start)
        return synchronous
    return decorate


class RequestTimingMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            return await self.app(scope, receive, send)
        values = {}
        marker = _current.set(values)
        started = perf_counter()
        loop = asyncio.get_running_loop()
        timer = None
        # Only startup requests sample loop delay, not every asset or long stream.
        measured = scope.get('path') in ('/', '/backend-api/models', '/backend-api/conversation/init')
        def tick(expected):
            nonlocal timer
            now = loop.time()
            values['loop_lag'] = max(values.get('loop_lag', 0), (now - expected) * 1000)
            timer = loop.call_later(.05, tick, now + .05)
        if measured:
            timer = loop.call_later(.05, tick, loop.time() + .05)

        async def headers(message):
            if message['type'] == 'http.response.start':
                if timer is not None:
                    timer.cancel()
                values['app'] = (perf_counter() - started) * 1000
                encoded = ', '.join(f'{name};dur={duration:.2f}' for name, duration in sorted(values.items()))
                # Names are code constants; paths, identities and secrets never enter this header.
                message = {**message, 'headers': [*message.get('headers', []),
                                                  (b'server-timing', encoded.encode('ascii'))]}
            await send(message)
        try:
            await self.app(scope, receive, headers)
        finally:
            if timer is not None:
                timer.cancel()
            from utils.diagnostics import event
            for name, duration in values.items():
                event('timing_' + name, duration_ms=round(duration, 2))
            _current.reset(marker)
