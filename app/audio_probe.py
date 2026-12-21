"""Non-owning player ports and short, in-memory audio diagnostics on Windows x64."""
import ctypes as c
from array import array
from dataclasses import dataclass
from itertools import count
from queue import Empty, Full, Queue
from time import monotonic


_ids = count(1)
_targets = {}


@dataclass(frozen=True)
class AudioReport:
    packets: int
    samples: int
    peak: int
    elapsed: float
    dropped: int
    kind: str
    recent_rate: int

    def describe(self):
        if not self.packets:
            return f"{self.kind} · 未收到音频，不能判定无音轨。请在正常倍速开声后重试。"
        status = "检测到非零波形" if self.peak else "收到静音数据"
        rate = f"末段约 {self.recent_rate} 个采样值/秒。" if self.recent_rate else ""
        return (f"{self.kind} · {status} · {self.packets} 包，{self.samples} 个 16 位采样值，"
                f"峰值 {self.peak}/32768，跨度 {self.elapsed:.2f} 秒，本地丢弃 {self.dropped} 包。"
                f"{rate}采样率和声道数待核对。")


class AudioPresence:
    """Count silent frames as audio. Never copy or retain the samples."""
    def __init__(self):
        self.token = next(_ids)
        self.received = False

    def push(self, data, size, stamp):
        if data and size > 0:
            self.received = True


class PcmProbe:
    def __init__(self):
        self.token = next(_ids)
        self.frames = Queue(maxsize=512)
        self._remaining = 4 * 1024 * 1024
        self.dropped = 0
        self.kind = ""
        self.deadline = monotonic() + 5

    def push(self, data, size, stamp):
        if not data or not 0 < size <= min(65536, self._remaining) or size % 2 or monotonic() > self.deadline:
            self.dropped += 1
            return
        try:
            self.frames.put_nowait((stamp, c.string_at(data, size)))
            self._remaining -= size
        except Full:
            self.dropped += 1

    def report(self):
        first = last = None
        packets = samples = peak = 0
        timing = []
        while True:
            try:
                stamp, data = self.frames.get_nowait()
            except Empty:
                break
            if first is None:
                first = stamp
            last = stamp
            values = array("h", data)
            packets += 1
            samples += len(values)
            timing.append((stamp, samples))
            peak = max(peak, max(values), -min(values))
        recent_rate = 0
        for stamp, offset in reversed(timing):
            if last - stamp >= 1:
                recent_rate = round((samples-offset) / (last-stamp))
                break
        return AudioReport(packets, samples, peak, max(0, last-first) if packets else 0,
                           self.dropped, self.kind, recent_rate)


# Native callbacks remain valid after disconnect. Never reuse tokens on recycled ports.
@c.WINFUNCTYPE(None, c.c_int, c.c_void_p, c.c_int, c.c_void_p, c.c_size_t)
def _hik_audio(port, data, size, info, token):
    probe = _targets.get(token)
    if probe:
        probe.push(data, size, monotonic())


@c.WINFUNCTYPE(None, c.c_int, c.c_void_p, c.c_int, c.c_uint32, c.c_int, c.c_size_t)
def _dahua_audio(port, data, size, stamp, kind, token):
    probe = _targets.get(token)
    if probe and kind == 101:  # T_AUDIO16
        probe.push(data, size, stamp / 1000)


class AudioPort:
    def __init__(self, player, port, *, dahua):
        if port < 0:
            raise RuntimeError("音频播放端口尚未就绪")
        self.player = player
        self.port = port
        self.dahua = dahua
        self.prefix = "PLAY_" if dahua else "PlayM4_"
        self.callback = "SetAudioCallBack" if dahua else "SetAudioDisplayCallBack"

    def _call(self, name, *args):
        fn = getattr(self.player, self.prefix + name)
        fn.argtypes = [c.c_int] + ([c.c_void_p, c.c_size_t] if name == self.callback else [c.c_int] * len(args))
        fn.restype = c.c_int
        if not fn(self.port, *args):
            error = getattr(self.player, self.prefix + "GetLastError")(self.port)
            raise RuntimeError(f"{self.prefix}{name} 失败（{error}）")

    def volume(self, value):
        # Adjust decoded wave samples on this port, never the system mixer.
        self._call("AdjustWaveAudio", max(0, min(100, int(value))) - 100)

    def sound(self, enabled):
        self._call("PlaySoundShare" if enabled else "StopSoundShare")

    def attach(self, probe):
        probe.kind = "大华音频回调" if self.dahua else "海康音频播放回调"
        _targets[probe.token] = probe
        try:
            self._call(self.callback, _dahua_audio if self.dahua else _hik_audio, probe.token)
        except Exception:
            _targets.pop(probe.token, None)
            raise

    def detach(self, probe):
        _targets.pop(probe.token, None)
        self._call(self.callback, None, 0)
