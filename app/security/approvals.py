"""Short-lived, single-use permission to share one saved-scope turn with the model."""
from collections import OrderedDict
from hashlib import sha256
import secrets
from threading import Lock
from time import monotonic


class SavedApprovals:
    """One instance per local workspace. Store hashes only, never request text or bearer values."""

    ttl = 120
    capacity = 128

    def __init__(self, *, clock=monotonic):
        self._clock = clock
        self._pending: OrderedDict[bytes, tuple[float, bytes]] = OrderedDict()
        self._lock = Lock()

    def issue(self, request_json: str) -> str:
        token = secrets.token_urlsafe(32)
        key = sha256(token.encode()).digest()
        binding = sha256(request_json.encode()).digest()
        with self._lock:
            now = self._clock()
            while self._pending and (len(self._pending) >= self.capacity
                                     or next(iter(self._pending.values()))[0] <= now):
                self._pending.popitem(last=False)
            self._pending[key] = now + self.ttl, binding
        return token

    def consume(self, token: str, request_json: str) -> bool:
        if len(token) != 43 or not token.isascii():
            return False
        key = sha256(token.encode()).digest()
        with self._lock:
            entry = self._pending.pop(key, None)
            if entry is None or self._clock() >= entry[0]:
                return False
        return secrets.compare_digest(entry[1], sha256(request_json.encode()).digest())
