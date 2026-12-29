"""Keep SDK callback state separate from recycled native handles."""
from dataclasses import dataclass, field
from itertools import count
from typing import Callable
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
    channel: int | None = None
    notify: Callable[[], None] | None = None


class PreviewMonitor:
    def __init__(self):
        self.streams: dict[int, PreviewActivity] = {}
        self._starting = {}
        self._lock = Lock()

    def begin(self, state):
        with self._lock:
            self._starting[state.token] = state

    def finish(self, state):
        with self._lock:
            self._starting.pop(state.token, None)

    def register(self, handle, state):
        with self._lock:
            self.streams[handle] = state

    def on_first_data(self, handle, notify):
        # A packet can arrive before start_realplay returns its native handle.
        with self._lock:
            state = self.streams.get(handle)
            if state is None or state.last is None:
                return
            if not state.last:
                state.notify = notify
                return
        notify()

    def data(self, handle, token):
        state = self.streams.get(handle)
        if not state or state.token != token:
            # HCNetSDK can call back synchronously, before returning its handle.
            with self._lock:
                state = self._starting.get(token) or self.streams.get(handle)
                if not state or state.token != token:
                    return
                if self.streams.get(handle) is not state:
                    state.last = monotonic()
                    return
        notify = None
        if state.last == 0:
            with self._lock:
                if self.streams.get(handle) is not state:
                    return
                state.last = monotonic()
                notify, state.notify = state.notify, None
        else:
            state.last = monotonic()
        state.recovering = 0.0
        if notify:
            notify()

    def release(self, handle, state):
        with self._lock:
            if self.streams.get(handle) is state:
                self.streams.pop(handle, None)

    def owned(self, owner):
        return [(handle, state) for handle, state in self.streams.copy().items() if state.owner == owner]

    def last_data(self, handle):
        state = self.streams.get(handle)
        return state.last if state else None
