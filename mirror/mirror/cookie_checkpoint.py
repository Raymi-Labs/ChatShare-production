"""Private atomic cookie checkpoints around the existing review2fix Jar rules."""

import fcntl
import hashlib
import json
import os
import threading
from pathlib import Path

from .cookies import Jar


class AccountAlreadyServed(RuntimeError):
    """Another live Pool owns this account's checkpoint."""


class CheckpointWriter:
    """One process owns the directory; one Pool owns each active account."""

    # A process can have more than one Pool (tests, app reload, a second
    # service in the same interpreter). The directory lock is about writers,
    # not about how many Pool objects exist: share one writer per state_dir
    # and release it when the last Pool closes. Re-opening the lock for a
    # second Pool would otherwise fail even though there is still exactly one
    # writer. Sharing the lock does not permit independent jars for the same
    # account: reload must drain and close the old Pool before serving it again.
    _shared: dict[str, tuple["CheckpointWriter", int]] = {}
    _shared_lock = threading.Lock()

    @classmethod
    def acquire(cls, state_dir) -> "CheckpointWriter":
        key = str(Path(state_dir).resolve())
        with cls._shared_lock:
            entry = cls._shared.get(key)
            if entry is not None:
                writer, count = entry
                cls._shared[key] = (writer, count + 1)
                return writer
            writer = cls(state_dir)
            cls._shared[key] = (writer, 1)
            return writer

    def __init__(self, state_dir):
        self._state_key = str(Path(state_dir).resolve())
        self.root = Path(state_dir) / "cookie-checkpoints"
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.root.is_symlink() or self.root.stat().st_mode & 0o077:
            raise RuntimeError("cookie checkpoint unavailable")
        fd = os.open(self.root / ".writer.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        self.handle = os.fdopen(fd, "w")
        try:
            fcntl.flock(self.handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.handle.close()
            raise RuntimeError("cookie checkpoint writer already active") from None
        self.active = {}

    def claim(self, account_id, replace=False, owner=None):
        if self.handle.closed:
            raise RuntimeError("cookie checkpoint writer already active")
        current = self.active.get(account_id)
        if current is not None:
            if current[1] is not owner:
                raise AccountAlreadyServed("account already served by another pool")
            if not replace:
                raise RuntimeError("cookie checkpoint writer already active")
        token = object()
        self.active[account_id] = (token, owner)
        return token

    def release(self, owner=None):
        with type(self)._shared_lock:
            entry = type(self)._shared.get(self._state_key)
            if entry is None or entry[0] is not self:
                return
            if owner is not None:
                for account_id, (_, claimed_by) in list(self.active.items()):
                    if claimed_by is owner:
                        self.active.pop(account_id)
            writer, count = entry
            if count <= 1:
                type(self)._shared.pop(self._state_key, None)
                self.close()
            else:
                type(self)._shared[self._state_key] = (writer, count - 1)

    def close(self):
        self.active.clear()
        if not self.handle.closed:
            self.handle.close()


class CheckpointJar(Jar):
    def __init__(
        self, cookies, origin, state_dir, account_id, version, binding_version,
        *, expires=None, writer=None, replace=False, owner=None
    ):
        super().__init__(cookies, origin, expires)
        self._lock = threading.RLock()
        self.identity = {
            "account_id": account_id,
            "version": version,
            "origin": origin,
        }
        key = hashlib.sha256(
            json.dumps(self.identity, sort_keys=True).encode()
        ).hexdigest()
        self._owns_writer = writer is None
        self.writer = writer or CheckpointWriter(state_dir)
        self._token = self.writer.claim(account_id, replace, owner)
        root = self.writer.root
        self.path = root / (key + ".json")
        if not self.path.exists():
            # The previous format keyed state by binding_version. Its files
            # cannot be ordered reliably across bindings; never revive capture
            # data by silently ignoring a deletion in that format.
            try:
                for candidate in root.glob("*.json"):
                    if candidate.is_symlink() or candidate.stat().st_mode & 0o077:
                        raise ValueError()
                    identity = json.loads(candidate.read_text())["identity"]
                    if "binding_version" in identity and all(
                        identity.get(k) == v for k, v in self.identity.items()
                    ):
                        raise ValueError()
            except Exception:
                self.close()
                raise RuntimeError("cookie checkpoint requires revalidation") from None
        if self.path.exists():
            try:
                if self.path.is_symlink() or self.path.stat().st_mode & 0o077:
                    raise ValueError()
                data = json.loads(self.path.read_text())
                if data["identity"] != self.identity:
                    raise ValueError()
                stored = data["cookies"]
                expires = data["expires"]
                if not isinstance(stored, dict) or any(
                    not isinstance(k, str) or not isinstance(v, str)
                    for k, v in stored.items()
                ):
                    raise ValueError()
                if not isinstance(expires, dict) or any(
                    not isinstance(v, (int, float)) for v in expires.values()
                ):
                    raise ValueError()
                # Replace, never merge: deletions must survive a restart too.
                self._cookies = stored
                self._expires = expires
                self._expire()
            except Exception:
                self.close()
                raise RuntimeError("cookie checkpoint unavailable") from None
        self._last_mtime: float = self.path.stat().st_mtime if self.path.exists() else 0.0

    def close(self):
        if self.writer.active.get(self.identity["account_id"], (None, None))[0] is self._token:
            self.writer.active.pop(self.identity["account_id"], None)
        if self._owns_writer:
            self.writer.close()

    def _save(self):
        if self.writer.active.get(self.identity["account_id"], (None, None))[0] is not self._token:
            raise RuntimeError("cookie checkpoint writer retired")
        temp = self.path.with_suffix(".tmp")
        try:
            fd = os.open(
                temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600
            )
            with os.fdopen(fd, "w") as handle:
                os.fchmod(handle.fileno(), 0o600)
                json.dump(
                    {
                        "identity": self.identity,
                        "cookies": self._cookies,
                        "expires": self._expires,
                    },
                    handle,
                )
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp, self.path)
            directory = os.open(self.path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        except Exception:
            raise RuntimeError("cookie checkpoint unavailable") from None

    def reload_if_newer(self) -> bool:
        """Re-read the checkpoint file if it has been updated since last load.

        Returns True if the in-memory state was refreshed, False otherwise.
        Silently ignores read errors; never raises.
        """
        with self._lock:
            try:
                mtime = self.path.stat().st_mtime
            except OSError:
                return False
            if mtime <= self._last_mtime:
                return False
            try:
                if self.path.is_symlink() or self.path.stat().st_mode & 0o077:
                    return False
                data = json.loads(self.path.read_text())
                if data["identity"] != self.identity:
                    return False
                stored = data["cookies"]
                expires = data["expires"]
                if not isinstance(stored, dict) or any(
                    not isinstance(k, str) or not isinstance(v, str)
                    for k, v in stored.items()
                ):
                    return False
                if not isinstance(expires, dict) or any(
                    not isinstance(v, (int, float)) for v in expires.values()
                ):
                    return False
                self._cookies = stored
                self._expires = expires
                self._expire()
                self._last_mtime = mtime
                return True
            except Exception:
                return False

    def learn(self, set_cookies, origin="https://chatgpt.com/"):
        if not set_cookies:
            return
        with self._lock:
            old = (dict(self._cookies), dict(self._expires))
            super().learn(set_cookies, origin)
            if old == (self._cookies, self._expires):
                return
            try:
                self._save()
            except BaseException:
                self._cookies, self._expires = old
                raise
