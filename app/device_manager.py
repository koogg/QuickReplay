from __future__ import annotations

from collections import deque
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import datetime
from random import uniform
from time import monotonic, sleep
from typing import Literal

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QTimer, Signal

from app import diagnostics
from app.config import DeviceConfig
from app.video_aspect import StreamSize, VideoAspect, merge_sizes
from app.hcnetsdk import StreamKeyError, ChannelInfo, HikSDK, LoginResult, is_default_channel_name, is_suspicious_channel_name


DeviceStatus = Literal["offline", "connecting", "online", "error"]


@dataclass
class DeviceSession:
    device_id: str
    single_camera: bool = False
    status: DeviceStatus = "offline"
    user_id: int = -1
    serial_number: str = ""
    error_message: str = ""
    channels: list[ChannelInfo] = field(default_factory=list)
    video_sizes: dict[tuple[int, int], StreamSize] = field(default_factory=dict, repr=False)
    suspicious_names: tuple[int, ...] = field(default=(), repr=False)
    _named_channels: dict[int, ChannelInfo] = field(default_factory=dict, repr=False)

    _indexed: list | None = field(default=None, init=False, repr=False, compare=False)
    _by_number: dict = field(default_factory=dict, init=False, repr=False, compare=False)

    def channel(self, number):
        # Login, refresh and disconnect publish a new list for every change.
        if self._indexed is not self.channels or len(self._by_number) != len(self.channels):
            self._indexed = self.channels
            self._by_number = {ch.channel_no: ch for ch in self.channels}
        return self._by_number.get(number)

    def is_camera(self, device):
        return len(self.channels) == 1 and (device.device_kind == "camera" or
                                            (device.device_kind == "auto" and self.single_camera))

    def display_channels(self, channels: list[ChannelInfo]) -> list[ChannelInfo]:
        resolved = []
        for channel in channels:
            number = channel.channel_no
            previous = self._named_channels.get(number)
            if (
                previous is not None
                and channel.ip_address
                and previous.ip_address
                and channel.ip_address != previous.ip_address
            ):
                self._named_channels.pop(number)
                previous = None
            if (
                not is_default_channel_name(channel.name, channel.display_index, number)
                and not is_suspicious_channel_name(channel.name)
            ):
                self._named_channels[number] = channel
            elif previous is not None:
                channel = replace(channel, name=previous.name)
            elif is_suspicious_channel_name(channel.name):
                channel = replace(channel, name=f"通道{channel.display_index}")
            resolved.append(channel)
        return resolved


@dataclass(frozen=True)
class DeviceClockReading:
    device_time: datetime
    computer_time: datetime

    @property
    def offset_seconds(self) -> int:
        return int((self.device_time - self.computer_time.replace(tzinfo=None)).total_seconds())

    @property
    def in_sync(self) -> bool:
        return abs(self.offset_seconds) <= 3


@dataclass
class _DeviceWatch:
    device: DeviceConfig
    due: float | None
    login: LoginResult | None = None
    retry_count: int = 0
    missed_checks: int = 0
    status_fallback: bool = False
    clock_waiting: bool = False
    probing: bool = False
    force_scan: bool = False
    last_error: str = ""
    last_error_at: float = 0
    suppressed: int = 0
    failures: deque[float] = field(default_factory=deque)
    online_since: float | None = None


class DeviceManager(QObject):
    """Keep explicitly requested device sessions online and refresh channel status."""

    device_updated = Signal(str)  # device_id
    log_emitted = Signal(str, str)  # level, message
    rename_finished = Signal(str, int, str, str)
    clock_finished = Signal(str, bool, object, str)  # device_id, synchronized, reading, error
    stream_info = Signal(str, int, object)
    _probe_finished = Signal(str, int, int, object, object)
    _job_finished = Signal(str, object, str, object, object)
    CHECK_INTERVAL = 15
    LOGIN_LIMIT = 4
    RETRIES_PER_MINUTE = 24
    FAILURE_WINDOW = 600
    COOLDOWN = 180
    RETRY_DELAYS = (3, 6, 12, 24, 48, 60)

    def __init__(self, sdk: HikSDK, parent: QObject | None = None):
        super().__init__(parent)
        self.sdk = sdk
        self.allowed_channels = None
        self.session_valid = None
        self.sessions: dict[str, DeviceSession] = {}
        self._executor = ThreadPoolExecutor(max_workers=8, thread_name_prefix="device-login")
        self._closing = False
        self._retiring = set()
        self._drained = False
        self._watches: dict[str, _DeviceWatch] = {}
        self._jobs: set[str] = set()
        self._logins = set()
        self._retry_starts = deque()
        self._snapshot_due = 0.0
        self.visible_devices = set
        self._job_finished.connect(self._on_job_finished)
        self._probe_finished.connect(self._accept_stream_info)
        self._stream_generation = 0
        self.read_stream_info = False
        self._stream_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="stream-info")
        self._stream_probes = {}
        self._probe_slot = 0
        self._timer = QTimer(self, interval=1000)
        self._timer.timeout.connect(self._check_devices)

    def channel_allowed(self, device_id, user_id, number):
        if self.allowed_channels is None:
            return True
        session = self.sessions.get(device_id)
        return (not self._closing and (device_id, number) in self.allowed_channels
                and session is not None and session.status == "online" and session.user_id == user_id
                and user_id >= 0 and self.session_valid())

    def _visible_channels(self, session, channels):
        if self.allowed_channels is not None:
            channels = [ch for ch in channels if (session.device_id, ch.channel_no) in self.allowed_channels]
        if session.video_sizes:
            # A recorder can assign a new camera to an existing channel number.
            keep = set()
            for ch in channels:
                old = session.channel(ch.channel_no)
                if old and not (old.ip_address and ch.ip_address and old.ip_address != ch.ip_address):
                    keep.add(ch.channel_no)
            session.video_sizes = {key: size for key, size in session.video_sizes.items() if key[0] in keep}
        return session.display_channels(channels)

    def get_session(self, device_id: str) -> DeviceSession:
        sess = self.sessions.get(device_id)
        if sess is None:
            sess = DeviceSession(device_id=device_id)
            self.sessions[device_id] = sess
        return sess

    def connect_device(self, dev: DeviceConfig) -> None:
        if self.allowed_channels is not None and not any(key == dev.id for key, _ in self.allowed_channels):
            return
        if self._closing or not dev.enabled:
            return
        watch = self._watches.get(dev.id)
        if watch is not None and (watch.login is not None or dev.id in self._jobs):
            return
        self._watches[dev.id] = _DeviceWatch(dev, monotonic())
        if not self._timer.isActive():
            self._timer.start()
        if dev.id not in self._jobs and len(self._logins) < self.LOGIN_LIMIT:
            self._start_job(self._watches[dev.id])

    def update_metadata(self, device: DeviceConfig) -> None:
        watch = self._watches.get(device.id)
        if watch is not None:
            watch.device = device

    def is_requested(self, device_id: str) -> bool:
        return device_id in self._watches

    def is_retrying(self, device_id: str) -> bool:
        watch = self._watches.get(device_id)
        return watch is not None and watch.login is None and watch.due is not None

    def refresh_connections(self, device_ids: set[str] | None = None, *, force=False) -> None:
        now = monotonic()
        for device_id, watch in self._watches.items():
            if device_ids is not None and device_id not in device_ids:
                continue
            if force and watch.device.vendor == "dahua" and watch.login is not None:
                watch.force_scan = True
                watch.due = now
            if device_id not in self._jobs:
                watch.due = now
                watch.retry_count = 0
                watch.failures.clear()
        self._check_devices()

    def _check_devices(self) -> None:
        if self._closing:
            return
        now = monotonic()
        if diagnostics.enabled() and now >= self._snapshot_due:
            self._snapshot_due = now + 30
            snapshot = getattr(self.sdk, "resource_snapshot", None)
            if callable(snapshot):
                diagnostics.trace("SDK资源", jobs=len(self._jobs), **snapshot())
                diagnostics.trace("进程资源", **diagnostics.process_resources())
        due = [w for key, w in self._watches.items()
               if key not in self._jobs and w.due is not None and w.due <= now]
        if not due:
            return
        while self._retry_starts and self._retry_starts[0] <= now - 60:
            self._retry_starts.popleft()
        visible = self.visible_devices()
        for watch in sorted(due, key=lambda w: (w.device.id not in visible, w.due)):
            if watch.login is None and len(self._logins) >= self.LOGIN_LIMIT:
                continue
            if self._watches.get(watch.device.id) is watch and watch.device.id not in self._jobs:
                if watch.login is None and watch.retry_count:
                    if len(self._retry_starts) >= self.RETRIES_PER_MINUTE:
                        continue
                    self._retry_starts.append(now)
                self._start_job(watch)

    def _start_job(self, watch: _DeviceWatch) -> None:
        dev, login = watch.device, watch.login
        refresh = getattr(self.sdk, "refresh_channels", None)
        if login is not None and refresh is None:
            watch.due = None
            return
        if login is None:
            self._logins.add(dev.id)
            sess = self.get_session(dev.id)
            sess.status = "connecting"
            sess.error_message = ""
            self._submit_job(
                watch, "login",
                lambda: self._login(dev.host, dev.port, dev.username, dev.password, dev.vendor, dev.stream_key),
            )
            self.device_updated.emit(dev.id)
        else:
            watch.probing = True
            options = {"force": True} if watch.force_scan else {}
            watch.force_scan = False
            self._submit_job(watch, "probe", lambda: refresh(login.user_id, login, **options))

    def rename_channel(self, device_id: str, user_id: int, number: int, name: str) -> None:
        watch = self._watches.get(device_id)
        sess = self.get_session(device_id)
        if self.allowed_channels is not None:
            raise PermissionError("账号无权修改设备")
        if (self._closing or watch is None or watch.login is None or watch.login.user_id != user_id
                or sess.status != "online" or sess.channel(number) is None):
            raise RuntimeError("设备连接已变更，请重新选择通道。")
        if device_id in self._jobs:
            raise RuntimeError("设备正在处理其他请求，请稍后重试。")
        name = name.strip()
        if not name or is_suspicious_channel_name(name):
            raise ValueError("名称不能为空或包含无效字符。")

        def write_name():
            self.sdk.set_channel_name(user_id, number, name)
            return number, name

        self._submit_job(watch, "rename", write_name)

    def request_device_clock(self, device_id: str, *, synchronize: bool = False) -> None:
        watch = self._watches.get(device_id)
        if synchronize and self.allowed_channels is not None:
            raise PermissionError("账号无权校时")
        if self._closing or watch is None or watch.login is None:
            raise RuntimeError("请先连接该设备。")
        if device_id in self._jobs:
            if watch.probing and not synchronize:
                watch.clock_waiting = True
                return
            raise RuntimeError("设备正在处理其他请求，请稍后重试。")
        user_id = watch.login.user_id

        def read_clock() -> DeviceClockReading:
            if synchronize:
                self.sdk.set_device_time(user_id, datetime.now().replace(microsecond=0))
            try:
                device_time = self.sdk.get_device_time(user_id)
            except Exception as exc:
                if synchronize:
                    raise RuntimeError(f"校时命令已写入，但回读失败：{exc}") from exc
                raise
            return DeviceClockReading(device_time, datetime.now().astimezone().replace(microsecond=0))

        self._submit_job(watch, "clock-sync" if synchronize else "clock-read", read_clock)

    def _submit_job(
        self, watch: _DeviceWatch, kind: str, action: Callable[[], object],
    ) -> None:
        device_id = watch.device.id
        self._jobs.add(device_id)

        def run() -> None:
            if self._closing or self._watches.get(device_id) is not watch:
                self._job_finished.emit(device_id, watch, kind, None, None)
                return
            started = monotonic()
            try:
                result = action()
            except Exception as exc:
                self._job_finished.emit(device_id, watch, kind, None, exc)
            else:
                if kind == "login":
                    self.log_emitted.emit("INFO", f"设备 [{watch.device.name}] 登录及基础通道查询 {(monotonic() - started)*1000:.0f} ms")
                self._job_finished.emit(device_id, watch, kind, result, None)

        self._executor.submit(run)

    def _on_job_finished(self, device_id: str, watch: _DeviceWatch, kind: str, result, error) -> None:
        self._jobs.discard(device_id)
        if kind == "login":
            self._logins.discard(device_id)
            if not self._closing and len(self._watches) > self.LOGIN_LIMIT:
                QTimer.singleShot(0, self, self._check_devices)
        clock_job = kind in ("clock-read", "clock-sync")
        watch.probing = False
        if self._closing or self._watches.get(device_id) is not watch:
            retired = result if kind == "login" else watch.login
            if retired is not None:
                self._retire_login(retired.user_id)
            if kind == "rename" and not self._closing:
                self.rename_finished.emit(device_id, -1, "", "设备连接已变更，无法确认修改结果。")
            if (clock_job or watch.clock_waiting) and not self._closing:
                self.clock_finished.emit(device_id, kind == "clock-sync", None, "设备连接已变更，无法确认操作结果。")
            return
        if kind == "rename":
            if error is not None:
                self.rename_finished.emit(device_id, -1, "", str(error))
                return
            number, name = result
            sess = self.get_session(device_id)
            watch.login.channels = [
                replace(ch, name=name) if ch.channel_no == number else ch for ch in watch.login.channels
            ]
            sess._named_channels.pop(number, None)
            sess.channels = sess.display_channels(watch.login.channels)
            self.device_updated.emit(device_id)
            self.rename_finished.emit(device_id, number, name, "")
            return
        if clock_job:
            synchronize = kind == "clock-sync"
            message = str(error) if error is not None else ""
            if synchronize:
                if message:
                    self.log_emitted.emit("WARN", f"设备 [{watch.device.name}] 校时未确认：{message}")
                else:
                    level = "INFO" if result.in_sync else "WARN"
                    self.log_emitted.emit(level, f"设备 [{watch.device.name}] 校时回读，本机与设备时差 {result.offset_seconds:+d} 秒")
            self.clock_finished.emit(device_id, synchronize, result, message)
            return
        if watch.clock_waiting:
            watch.clock_waiting = False
            if error is None:
                self.request_device_clock(device_id)
            else:
                self.clock_finished.emit(device_id, False, None, str(error))
        sess = self.get_session(device_id)
        if kind == "login":
            self._finish_login(watch, sess, result, error)
        elif error is None:
            watch.missed_checks = 0
            watch.due = monotonic() + (0.5 if watch.force_scan or watch.login.name_backlog else self.CHECK_INTERVAL)
            watch.login.channels = result
            watch.status_fallback = self._assume_channels_online(result)
            self._report_suspicious_names(watch, sess, result)
            channels = self._visible_channels(sess, result)
            if sess.channels != channels:
                sess.channels = channels
                self.device_updated.emit(device_id)
        else:
            watch.missed_checks += 1
            if watch.missed_checks < 2:
                watch.due = monotonic() + self.RETRY_DELAYS[0]
                return
            retired = watch.login.user_id
            watch.login = None
            sess.user_id = -1
            self._retry(watch, sess, error)
            self._retire_login(retired)

    def _finish_login(self, watch: _DeviceWatch, sess: DeviceSession, result, error) -> None:
        if error is not None:
            self._retry(watch, sess, error)
            return
        watch.login = result
        watch.online_since = monotonic()
        if watch.suppressed:
            self.log_emitted.emit("INFO", f"设备 [{watch.device.name}] 恢复连接，合并了 {watch.suppressed} 次重复错误")
        watch.last_error = ""
        watch.suppressed = 0
        watch.retry_count = 0
        watch.missed_checks = 0
        # Publish basic channel status first. The next background probe fills names.
        watch.due = monotonic() + (0 if result.names_pending else self.CHECK_INTERVAL)
        sess.status = "online"
        sess.user_id = result.user_id
        sess.single_camera = result.device_kind == "camera" and result.analog_chan_num + result.ip_chan_num == 1
        if not result.serial_number or result.serial_number != sess.serial_number:
            sess._named_channels.clear()
            sess.video_sizes.clear()
        elif sess.video_sizes:
            sess.video_sizes = {key: replace(size, cached=True) for key, size in sess.video_sizes.items()}
        sess.serial_number = result.serial_number
        memory = getattr(self.sdk, "stream_memory", None)
        if memory is not None:
            memory.bind(sess.device_id, sess.serial_number)
        online = sum(channel.online and channel.status_known for channel in result.channels)
        watch.status_fallback = self._assume_channels_online(result.channels)
        if watch.status_fallback:
            self.log_emitted.emit(
                "WARN", f"设备 [{watch.device.name}] 未返回通道在线状态，实时预览将直接尝试取流",
            )
        self._report_suspicious_names(watch, sess, result.channels)
        sess.channels = self._visible_channels(sess, result.channels)
        sess.error_message = ""
        unknown = sum(not ch.status_known for ch in result.channels)
        summary = f"已确认在线 {online} 路，未知 {unknown} 路" if unknown else f"在线 {online} 路"
        self.log_emitted.emit("INFO", f"设备 [{watch.device.name}] 已连接，共 {len(result.channels)} 路通道（{summary}）")
        self.device_updated.emit(sess.device_id)
        # Let the GUI submit its visible streams before low-priority metadata.
        self._probe_slot = (self._probe_slot + 1) % 8
        generation = self._stream_generation
        def probe_after_login():
            if (not self._closing and self._watches.get(sess.device_id) is watch
                    and watch.login is result and generation == self._stream_generation):
                self._probe_streams(sess)
        QTimer.singleShot(40 + 35 * self._probe_slot, self, probe_after_login)

    def detect_again(self):
        self._stream_generation += 1
        for probe in self._stream_probes.values():
            probe.cancel()
        self._stream_probes.clear()
        for session in self.sessions.values():
            self._probe_streams(session)

    def video_aspect(self, device, user, channel, stream, *, playback=False):
        session = self.sessions.get(device)
        sizes = session.video_sizes if session and session.user_id == user and session.status == "online" else {}
        return VideoAspect(user, channel, stream, sizes.get((channel, 0)), sizes.get((channel, 1)), playback)

    def _probe_streams(self, session):
        probe = getattr(self.sdk, "query_substreams", None)
        if not self.read_stream_info or not callable(probe) or session.status != "online" or self._closing:
            return
        device, user = session.device_id, session.user_id
        generation = self._stream_generation
        channels = tuple(session.channels)
        watch = self._watches.get(device)
        login = watch.login if watch else None
        previous = self._stream_probes.get(device)
        if previous:
            previous.cancel()

        def run():
            try:
                flags = probe(user, channels)
            except Exception:
                # Unsupported firmware and metadata permissions do not affect login.
                flags = {}
            self._probe_finished.emit(device, user, generation, flags, login)

        self._stream_probes[device] = self._stream_pool.submit(run)

    def _accept_stream_info(self, device, user, generation, flags, login):
        session = self.sessions.get(device)
        watch = self._watches.get(device)
        if (watch.login if watch else None) is not login:
            return
        if (not self._closing and generation == self._stream_generation
                and session and session.user_id == user and session.status == "online"):
            self._stream_probes.pop(device, None)
            session.video_sizes = merge_sizes(session.video_sizes, getattr(flags, "sizes", {}),
                                              {ch.channel_no for ch in session.channels})
            details = getattr(flags, "details", {})
            if watch:
                vendor = "大华" if watch.device.vendor == "dahua" else "海康"
                prefix = f"{vendor} [{watch.device.name}] 码流信息（设备编码配置）"
                if not details:
                    self.log_emitted.emit("INFO", f"{prefix} 未获取")
                else:
                    rows = []
                    for ch in session.channels:
                        main, sub = (details.get((ch.channel_no, i), "未获取") for i in (0, 1))
                        rows.append(f"通道{ch.display_index} 主码流 {main} / 子码流 {sub}")
                    for start in range(0, len(rows), 8):
                        self.log_emitted.emit("INFO", prefix + " " + "；".join(rows[start:start+8]))
            if isinstance(flags, dict):
                self.stream_info.emit(device, user, flags)

    def _report_suspicious_names(
        self, watch: _DeviceWatch, sess: DeviceSession, channels: list[ChannelInfo],
    ) -> None:
        suspicious = [
            (channel.display_index, channel.name)
            for channel in channels
            if is_suspicious_channel_name(channel.name)
        ]
        signature = tuple(index for index, _ in suspicious)
        if signature == sess.suspicious_names:
            return
        sess.suspicious_names = signature
        if suspicious:
            labels = "、".join(f"通道{index}" for index, _ in suspicious[:5])
            sample = suspicious[0][1][:40]
            self.log_emitted.emit(
                "WARN",
                f"设备 [{watch.device.name}] 有 {len(suspicious)} 路通道名称包含异常字符（{labels}），"
                f"已改用默认名称并后台重试。名称样本：{sample!r}",
            )

    @staticmethod
    def _assume_channels_online(channels: list[ChannelInfo]) -> bool:
        # Missing status may be probed, but an explicit offline report is authoritative.
        unknown = [channel for channel in channels if not channel.status_known]
        for channel in unknown:
            channel.online = True
        return bool(unknown)

    def _retry(self, watch: _DeviceWatch, sess: DeviceSession, error: Exception) -> None:
        sess.status = "error"
        sess.error_message = str(error) or "连接失败"
        cause = sess.error_message
        now = monotonic()
        if getattr(error, "retryable", True):
            delay = self.RETRY_DELAYS[min(watch.retry_count, len(self.RETRY_DELAYS) - 1)]
            watch.retry_count += 1
            if len(self._watches) > 1:
                upper = delay if watch.retry_count == 1 else min(60, delay * 1.2)
                delay = round(uniform(delay * .8, upper), 1)
            # A brief successful login must not reset a flapping recorder.
            if watch.online_since is not None and now - watch.online_since >= 120:
                watch.failures.clear()
            watch.online_since = None
            while watch.failures and watch.failures[0] <= now - self.FAILURE_WINDOW:
                watch.failures.popleft()
            watch.failures.append(now)
            if len(watch.failures) >= 6:
                delay = self.COOLDOWN
                sess.error_message += f" · 频繁掉线，冷却 {delay} 秒后重试"
            else:
                sess.error_message += f" · {delay} 秒后重试"
            watch.due = now + delay
        else:
            watch.due = None
            sess.error_message += " · 已暂停自动重试"
            if not isinstance(error, StreamKeyError):
                sess.error_message += "，请检查账号与权限"
        if watch.due is not None and watch.last_error == cause and now - watch.last_error_at < 60:
            watch.suppressed += 1
        else:
            summary = f"（合并 {watch.suppressed} 次重复错误）" if watch.suppressed else ""
            self.log_emitted.emit("WARN", f"设备 [{watch.device.name}] {sess.error_message}{summary}")
            watch.last_error, watch.last_error_at, watch.suppressed = cause, now, 0
        self.device_updated.emit(sess.device_id)

    def disconnect_device(self, device_id: str) -> None:
        if probe := self._stream_probes.pop(device_id, None):
            probe.cancel()
        self._watches.pop(device_id, None)
        if not self._watches:
            self._timer.stop()
        sess = self.get_session(device_id)
        sess.video_sizes.clear()
        user_id = sess.user_id
        sess.user_id = -1
        sess.status = "offline"
        sess.error_message = ""
        sess.channels = []
        self.device_updated.emit(device_id)
        # Let an in-flight native probe finish before releasing its login handle.
        if user_id >= 0 and device_id not in self._jobs:
            self._retire_login(user_id)

    def _retire_login(self, user_id: int) -> None:
        if self._closing:
            self._retiring.add(user_id)
        else:
            self._executor.submit(self._logout, user_id)

    def _logout(self, user_id: int, *, report_failure=False) -> None:
        # A failed stream stop can also raise after successful logout. Retry
        # only when the router still owns this exact retired application ID.
        pending = getattr(self.sdk, "retirement_pending", None)
        delays = (0, .15, .6)
        for attempt, delay in enumerate(delays, 1):
            if delay:
                sleep(delay)
            try:
                self.sdk.logout(user_id)
                return
            except Exception as exc:
                self.log_emitted.emit("WARN", f"释放设备连接 {user_id} 失败：{exc}")
                if attempt == len(delays) or not callable(pending) or pending(user_id) is not True:
                    if report_failure:
                        raise
                    return

    def connect_all(self, devices: list[DeviceConfig]) -> None:
        for dev in devices:
            if dev.enabled:
                self.connect_device(dev)

    def disconnect_all(self) -> None:
        for dev_id in list(self.sessions.keys()):
            self.disconnect_device(dev_id)

    def _login(self, host: str, port: int, username: str, password: str, vendor: str, stream_key: str = "") -> LoginResult:
        if vendor == "dahua":
            return self.sdk.login(host, port, username, password, vendor=vendor)
        if stream_key:
            return self.sdk.login(host, port, username, password, stream_key=stream_key)
        return self.sdk.login(host, port, username, password)

    def submit_connection_test(self, action: Callable[[], None]) -> None:
        if not self._closing:
            self._executor.submit(action)

    def test_connection(
        self, host: str, port: int, username: str, password: str, vendor: str = "hikvision", stream_key: str = "",
    ) -> LoginResult:
        res = self._login(host, port, username, password, vendor, stream_key)
        self._logout(res.user_id, report_failure=True)
        return res

    def begin_shutdown(self):
        if self._closing:
            return
        self._closing = True
        self.visible_devices = set
        self.disconnect_all()

    def shutdown(self, wait_for=None) -> None:
        if self._drained:
            return
        self.begin_shutdown()

        def join_jobs():
            self._stream_pool.shutdown(wait=True, cancel_futures=True)
            self._executor.shutdown(wait=True)

        if wait_for is None:
            join_jobs()
        else:
            wait_for("等待设备查询结束", join_jobs)
        # Release successful native logins queued while the window was closing.
        QCoreApplication.sendPostedEvents(self, QEvent.Type.MetaCall)
        users = tuple(self._retiring)
        if users:
            def release():
                with ThreadPoolExecutor(max_workers=4, thread_name_prefix="device-logout") as pool:
                    list(pool.map(self._logout, users))
            if wait_for is None:
                release()
            else:
                wait_for(f"正在注销 {len(users)} 台设备", release)
            self._retiring.clear()
        self._drained = True
