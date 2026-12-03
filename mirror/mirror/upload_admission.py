"""Short bounded admission wait for parallel file transfers/processing.

Only an explicit Busy from the local authority is retried, with the same task
identity. No upstream operation runs here. The authority's capacity is unchanged.
"""
import asyncio
import time

from .public_tasks import Busy


class Disconnected(Exception):
    """The caller left before any upstream work was dispatched."""


async def start_upload(client, who, task_id, *, disconnected=None,
                       timeout=10.0, interval=.25,
                       clock=time.monotonic, sleep=asyncio.sleep):
    deadline = clock() + timeout
    while True:
        if disconnected and await disconnected():
            raise Disconnected()
        admission = asyncio.create_task(client.start(who, task_id, 'upload'))
        try:
            lease_id = await asyncio.shield(admission)
        except asyncio.CancelledError:
            # The authority may already have committed admission. Let its
            # bounded RPC finish and release the result, never dispatch upstream.
            def release(future):
                if not future.cancelled() and future.exception() is None:
                    client.finish(future.result(), task_id, 'failed')
            admission.add_done_callback(release)
            # Normal cancellation waits for the bounded RPC. A repeated cancel
            # still leaves the callback installed, so it cannot orphan the lease.
            try:
                await asyncio.shield(admission)
            except (Exception, asyncio.CancelledError):
                pass  # Preserve the caller's original cancellation.
            raise
        except Busy:
            remaining = deadline - clock()
            if remaining <= 0:
                raise
            await sleep(min(interval, remaining))
            continue
        try:
            if disconnected and await disconnected():
                raise Disconnected()
        except BaseException:
            client.finish(lease_id, task_id, 'failed')
            raise
        return lease_id
