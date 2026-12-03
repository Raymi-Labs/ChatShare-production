"""Journal for synchronous blob transfers, never asynchronous file processing.

Recover only at startup after Pool acquires its exclusive state-directory writer.
The previous process's sockets are gone; no byte transfer survives that process.
"""
import json
import os
from pathlib import Path


class Transfers:
    def __init__(self, path=None):
        self.path = Path(path) if path else None
        self.rows = json.loads(self.path.read_text()) if self.path and self.path.exists() else {}

    def _save(self):
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix('.tmp')
        with open(temp, 'w', opener=lambda p, flags: os.open(p, flags, 0o600)) as handle:
            json.dump(self.rows, handle)
            handle.flush()
            os.fsync(handle.fileno())
        temp.replace(self.path)
        directory = os.open(self.path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    def begin(self, lease, task):
        self.rows[task] = [lease, 'failed']
        self._save()  # Must precede reading the request body or opening blob I/O.

    def finish(self, lease, task, state, send):
        self.rows[task] = [lease, state]
        self._save()
        send(lease, task, state)  # Durable outbox must accept before forgetting.
        del self.rows[task]
        self._save()

    def recover(self, send):
        for task, (lease, state) in list(self.rows.items()):
            self.finish(lease, task, state, send)
