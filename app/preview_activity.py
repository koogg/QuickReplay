"""Keep SDK callback state separate from recycled native handles."""
from dataclasses import dataclass, field
from itertools import count
from threading import Lock
from time import monotonic


_tokens = count(1)


@dataclass
class PreviewActivity:
    owner: int
    token: int = field(default_factory=lambda: next(_tokens))
    last: float | None = 0.0
    recovering: float = 0.0
    endpoint: tuple[str, int] | None = None
    started: float = 0.0
    sub: bool = False
    failure: int = 0


class PreviewMonitor:
    def __init__(self):
        self.streams: dict[int, PreviewActivity] = {}
        self._lock = Lock()

    def register(self, handle, state):
        with self._lock:
            self.streams[handle] = state

    def data(self, handle, token):
        state = self.streams.get(handle)
        if state and state.token == token:
            state.last = monotonic()
            state.recovering = 0.0

    def release(self, handle, state):
        with self._lock:
            if self.streams.get(handle) is state:
                self.streams.pop(handle, None)

    def owned(self, owner):
        return [(handle, state) for handle, state in self.streams.copy().items() if state.owner == owner]

    def last_data(self, handle):
        state = self.streams.get(handle)
        return state.last if state else None
