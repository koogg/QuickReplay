"""Read only correlated, fresh LinkToDvr diagnostics for non-blocking SDK pulls."""
from collections import Counter
from datetime import datetime
import re
from threading import Lock
from time import time

LINK_FAILED = -2
NO_SUB = 0x00600010
BANDWIDTH = 0x00100105
_LINK = re.compile(
    rb"^\[([0-9 :.\-]+)\]\[ERR\] ID-IP-CHAN\[\d+-(.+?)-(\d+)\] "
    rb"\[CGetTCPStream::LinkToDvr\] struOut.dwDevState\[(\d+)\] dwErrCode\[(0x[\da-fA-F]+)\]"
)


class PreviewErrors:
    def __init__(self):
        self.lock = Lock()
        self.offsets = {}

    def poll(self, directory, streams):
        if not directory or not self.lock.acquire(False):
            return
        try:
            states = [s for s in streams.copy().values() if s.endpoint]
            counts = Counter(s.endpoint for s in states)
            waiting = {s.endpoint: s for s in states if not s.last and counts[s.endpoint] == 1}
            if not waiting:
                return
            files = sorted(directory.glob("SdkLog*.log"), key=lambda p: p.stat().st_mtime_ns)[-2:]
            self.offsets = {p: self.offsets.get(p, 0) for p in files}
            for path in files:
                with path.open("rb") as source:
                    size = source.seek(0, 2)
                    offset = self.offsets[path]
                    if size == offset:
                        continue
                    source.seek(max(0, size - 65536, offset if offset < size else 0))
                    data = source.read(65536)
                    end = data.rfind(b"\n") + 1
                    self.offsets[path] = source.tell() - len(data) + end
                    for line in data[:end].splitlines():
                        self.apply(line, waiting)
        except OSError:
            pass  # Disabled, locked or rotating logs never prevent normal timeout recovery.
        finally:
            self.lock.release()

    @staticmethod
    def apply(line, waiting):
        match = _LINK.match(line)
        if not match:
            return
        stamp, host, channel, status, detail = match.groups()
        try:
            state = waiting.get((host.decode("ascii").lower(), int(channel)))
            if not state or state.last:
                return
            when = datetime.fromisoformat(stamp.decode("ascii")).timestamp()
            if not state.started <= when <= time() + 0.1:
                return
            code = int(detail, 16)
            if code == BANDWIDTH or status == b"800":
                state.failure = BANDWIDTH
            elif state.sub and code == NO_SUB:
                state.failure = NO_SUB
            elif status == b"0" and not code and b"CommandThread callback exception" in line:
                state.failure = LINK_FAILED
            elif state.sub and status == b"57" and code == 0xffffffff:
                state.failure = 57  # Rejected pull only, no persistent capability inference.
        except (ValueError, OverflowError, OSError):
            return
