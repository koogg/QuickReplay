from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from hashlib import sha256
from itertools import count
from threading import BoundedSemaphore, Event, Lock, get_native_id
from time import monotonic, sleep

from app.diagnostics import trace
from app.preview_budget import PreviewBudget
from app.sdk_errors import DownloadStopError, PlaybackStopError


class DeviceSDK:
    """Routes app handles to the vendor that created them."""

    # Keep stop/start/capture on the same channel ordered. Metadata, month/day
    # searches and PTZ each have an independent lane drained by logout.
    STREAM_LANES = 4

    def __init__(self, hikvision, dahua, *, log=None):
        self.preview_budget = PreviewBudget()
        self._backends = {"hikvision": hikvision, "dahua": dahua}
        self._handles = {}
        self._session_locks = {}
        self._retired = {}  # logout failed, cleanup only
        self._channels = {}
        self._start_slots = {}
        self._serial_search = set()
        self._keyed_sessions = set()
        self._export_identities = {}
        self._streams = {}
        self._audio_probes = {}
        self._log = log
        self._hardware_decode = False
        self._decoder_tasks = {}
        self._decoder_running = False
        self._decoder_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="decoder")
        self._shutdown = Event()
        self._warm_future = None
        self._ids = count(1)
        self._lock = Lock()
        self._operations = {}
        self._operation_ids = count(1)

    @contextmanager
    def _operation(self, backend, method, handle):
        # Never hold a router lock across a vendor call, or retain arguments
        # (paths, passwords and stream keys do not belong in diagnostics).
        vendor = "dahua" if backend is self._backends["dahua"] else "hikvision"
        started = monotonic()
        with self._lock:
            op = next(self._operation_ids)
            self._operations[op] = vendor, method, handle, get_native_id(), started
        try:
            yield op
        finally:
            with self._lock:
                self._operations.pop(op, None)
            elapsed = monotonic() - started
            if elapsed >= 1 or method.startswith(("start_", "stop_", "login", "logout")):
                trace("SDK操作", op=op, vendor=vendor, method=method, handle=handle, ms=round(1000 * elapsed))

    def resource_snapshot(self):
        with self._lock:
            stops = [entry[1] for entry in self._streams.values()]
            pending = sorted(self._operations.items(), key=lambda item: item[1][-1])
            summary = dict(handles=len(self._handles), sessions=len(self._session_locks), retiring=len(self._retired),
                           previews=stops.count("stop_realplay"), playbacks=stops.count("stop_playback"),
                           downloads=stops.count("stop_download"), audio=len(self._audio_probes),
                           operations=len(pending))
        now = monotonic()
        summary["longest"] = ",".join(
            f"{op}/{vendor}/{method}/h{handle}/t{thread}/{now-start:.1f}s"
            for op, (vendor, method, handle, thread, start) in pending[:4] if now - start >= 1)
        for vendor, backend in self._backends.items():
            callbacks = getattr(backend, "_callbacks", None)
            monitor = getattr(backend, "_monitor", None)
            if isinstance(callbacks, dict):
                summary[vendor + "_callbacks"] = len(callbacks)
            if isinstance(getattr(monitor, "streams", None), dict):
                summary[vendor + "_monitors"] = len(monitor.streams)
        return summary

    def log_preview(self, level, message):
        if self._log:
            self._log(level, message)

    def warm_preview(self, devices):
        if not any(d.enabled and d.vendor == "hikvision" for d in devices):
            return
        warm = getattr(self._backends["hikvision"], "warm_preview", None)
        if not callable(warm):
            return

        def run():
            started = monotonic()
            try:
                warm()
            except Exception as exc:
                if self._log:
                    self._log("WARN", f"海康预览预热失败，使用正常启动流程 · {exc}")
            else:
                if self._log:
                    self._log("INFO", f"海康预览组件预热完成 {(monotonic()-started)*1000:.0f} ms")

        with self._lock:
            if self._warm_future is None and not self._shutdown.is_set():
                self._warm_future = self._decoder_pool.submit(run)

    def configure_video(self, preview_buffer: int, hardware_decode: bool) -> None:
        with self._lock:
            self._hardware_decode = hardware_decode
            for backend in self._backends.values():
                if backend is not None:
                    backend.preview_buffer = preview_buffer
                    backend.video_log = self._log

    def _configure_decoders(self):
        # Player ports are allocated asynchronously. Batch retries so a wall
        # does not create a timer/thread per camera or delay the next login.
        while not self._shutdown.wait(0.5):
            with self._lock:
                batch = tuple(self._decoder_tasks)
            for handle in batch:
                if self._shutdown.is_set():
                    return
                lock = self._stream_lock(handle)
                if lock is None:
                    continue
                with lock:
                    with self._lock:
                        if handle not in self._decoder_tasks:
                            continue
                        owner, stop, _ = self._streams[handle]
                        if owner not in self._session_locks:
                            continue
                        backend, native = self._handles[handle]
                        self._decoder_tasks[handle] -= 1
                        remaining = self._decoder_tasks[handle]
                    try:
                        accepted = backend.try_hardware_decode(native, playback=stop == "stop_playback")
                    except Exception as exc:
                        if self._log:
                            self._log("WARN", f"海康流 {handle} 硬解接口异常：{exc}")
                        accepted = False
                    if accepted is None and remaining:
                        continue
                    with self._lock:
                        self._decoder_tasks.pop(handle, None)
                    if self._log:
                        status = "播放库已接受硬解请求" if accepted else "未启用硬解，保留兼容播放路径"
                        self._log("INFO" if accepted else "WARN", f"海康流 {handle} · {status}")
            with self._lock:
                if not self._decoder_tasks:
                    self._decoder_running = False
                    return

    def _register(self, backend, native, *, session=True):
        with self._lock:
            handle = next(self._ids)
            self._handles[handle] = (backend, native)
            if session:
                self._session_locks[handle] = tuple(Lock() for _ in range(5))
                self._channels[handle] = {}
                self._start_slots[handle] = BoundedSemaphore(self.STREAM_LANES)
            return handle

    def _target(self, handle):
        with self._lock:
            item = None if handle in self._retired else self._handles.get(handle)
        if item is None:
            raise RuntimeError("设备会话或播放连接已经关闭")
        return item

    def _call(self, method, handle, *args, **kwargs):
        backend, native = self._target(handle)
        with self._operation(backend, method, handle):
            return getattr(backend, method)(native, *args, **kwargs)

    def _start(self, method, session, *args, **kwargs):
        backend, native = self._target(session)
        with self._operation(backend, method, session) as op:
            result = getattr(backend, method)(native, *args, **kwargs)
            stream = self._register(backend, result, session=False)
            trace("SDK流创建", op=op, session=session, stream=stream)
            return stream

    def export_identity(self, handle):
        with self._lock:
            return self._export_identities.get(handle)

    def is_dahua(self, handle):
        with self._lock:
            return self._handles.get(handle, (None,))[0] is self._backends["dahua"]

    def uses_stream_key(self, handle):
        with self._lock:
            return handle in self._keyed_sessions

    def login(self, host, port, username, password, *, vendor="hikvision", stream_key=""):
        backend = self._backends[vendor]
        if stream_key and vendor != "hikvision":
            raise ValueError("仅海康设备支持码流解密密钥")
        options = {"stream_key": stream_key} if stream_key else {}
        with self._operation(backend, "login", 0) as op:
            result = backend.login(host, port, username, password, **options)
        handle = self._register(backend, result.user_id)
        serial = (result.serial_number or "").strip()
        if serial.strip(" 0-") and serial.casefold() not in ("unknown", "未知", "n/a"):
            identity = (vendor, host.strip().casefold(), port, serial)
            with self._lock:
                self._export_identities[handle] = sha256(repr(identity).encode()).hexdigest()
        trace("登录会话", op=op, vendor=vendor, session=handle, native=result.user_id)
        if stream_key:
            with self._lock:
                self._keyed_sessions.add(handle)
        return replace(result, user_id=handle)

    def retirement_pending(self, handle):
        with self._lock:
            return handle in self._retired

    def logout(self, handle):
        with self._lock:
            locks = self._session_locks.pop(handle, None)
            if locks is None:
                locks = self._retired.get(handle)
            channels = tuple(self._channels.get(handle, {}).values())
        if locks is None:
            return
        # Reject new work before draining operations already inside the vendor SDK.
        with ExitStack() as stack:
            for lock in (*locks, *channels):
                stack.enter_context(lock)
            with self._lock:
                # A concurrent cleanup may already have finished this retry.
                if handle not in self._handles:
                    return
                backend, native = self._handles[handle]
                streams = [stream for stream, (owner, _, _) in self._streams.items() if owner == handle]
            stop_error = None
            try:
                for stream in streams:
                    try:
                        self._release_stream(stream)
                    except Exception as exc:
                        stop_error = stop_error or exc
            finally:
                try:
                    # Never re-enable normal operations on a failed session.
                    with self._operation(backend, "logout", handle):
                        backend.logout(native)
                except Exception:
                    with self._lock:
                        self._retired[handle] = locks
                    raise
                with self._lock:
                    self._retired.pop(handle, None)
                    self._handles.pop(handle, None)
                    self._keyed_sessions.discard(handle)
                    self._export_identities.pop(handle, None)
                    self._channels.pop(handle, None)
                    self._start_slots.pop(handle, None)
                    self._serial_search.discard(handle)
                    for stream in streams:
                        self._streams.pop(stream, None)
                        self._handles.pop(stream, None)
            if stop_error is not None:
                raise stop_error

    def _metadata(self, method, handle, *args, **kwargs):
        with self._session_lock(handle, -4):
            return self._call(method, handle, *args, **kwargs)

    def get_device_time(self, handle):
        return self._metadata("get_device_time", handle)

    def set_device_time(self, handle, local_time):
        self._metadata("set_device_time", handle, local_time)

    def refresh_channels(self, handle, login, *, force=False):
        with self._session_lock(handle, -4):
            backend, native = self._target(handle)
            refresh = getattr(backend, "refresh_channels", None)
            if refresh is None:
                return login.channels
            if backend is not self._backends["dahua"]:
                with self._operation(backend, "refresh_channels", handle):
                    return refresh(native, login)
            trace("大华通道刷新开始", session=handle, native=native, channels=login.ip_chan_num)
            try:
                with self._operation(backend, "refresh_channels", handle):
                    return refresh(native, login, force=True) if force else refresh(native, login)
            except Exception as exc:
                trace("大华通道刷新异常", session=handle, native=native, error=type(exc).__name__)
                raise

    def query_substreams(self, handle, channels):
        with self._session_lock(handle, -4):
            backend, native = self._target(handle)
            probe = getattr(backend, "query_substreams", None)
            return probe(native, channels) if probe else {}

    def set_channel_name(self, handle, channel_no, name):
        self._metadata("set_channel_name", handle, channel_no, name)

    def get_channel_motion(self, handle, channel_no):
        return self._metadata("get_channel_motion", handle, channel_no)

    def set_channel_motion(self, handle, channel_no, *, enable_motion, enable_display):
        return self._metadata(
            "set_channel_motion", handle, channel_no,
            enable_motion=enable_motion, enable_display=enable_display,
        )

    def cleanup(self):
        with self._lock:
            self._shutdown.set()
            self._decoder_tasks.clear()
            sessions = (*self._session_locks, *self._retired)
        self._decoder_pool.shutdown(wait=True)
        errors = []
        for session in sessions:
            try:
                self.logout(session)
            except Exception as exc:
                errors.append(exc)
        for backend in self._backends.values():
            if backend is not None:
                try:
                    backend.cleanup()
                except Exception as exc:
                    errors.append(exc)
        with self._lock:
            self._handles.clear()
            self._session_locks.clear()
            self._retired.clear()
            self._keyed_sessions.clear()
            self._audio_probes.clear()
            self._channels.clear()
            self._start_slots.clear()
            self._serial_search.clear()
            self._export_identities.clear()
            self._streams.clear()
        if errors:
            raise ExceptionGroup("SDK 清理失败", errors)

    def _session_lock(self, handle, lane):
        with self._lock:
            locks = self._session_locks.get(handle)
        if locks is None:
            raise RuntimeError("设备会话已经关闭")
        return locks[lane]

    def _start_stream(self, method, stop_method, handle, *args, **kwargs):
        software_only = kwargs.pop("software_only", False)
        # Pin native operations on a channel to the same lock, including stop and capture.
        channel = args[0] if args else kwargs.get("channel", kwargs.get("channel_no"))
        with self._lock:
            if handle not in self._session_locks:
                raise RuntimeError("设备会话已经关闭")
            lock = self._channels[handle].setdefault(channel, Lock())
            slots = self._start_slots[handle]
        queued = monotonic()
        with lock, slots:
            entered = monotonic()
            with self._lock:
                if handle not in self._session_locks:
                    raise RuntimeError("设备会话已经关闭")
            try:
                stream = self._start(method, handle, *args, **kwargs)
            except (DownloadStopError, PlaybackStopError) as exc:
                # A failed PLAYSTART can still own a writer or a window.
                if exc.native is not None:
                    backend, _ = self._target(handle)
                    orphan = self._register(backend, exc.native, session=False)
                    with self._lock:
                        self._streams[orphan] = (handle, stop_method, lock)
                    if isinstance(exc, PlaybackStopError):
                        exc.stream = orphan
                    trace("启动回滚未完成", session=handle, stream=orphan, method=stop_method)
                raise
            with self._lock:
                self._streams[stream] = (handle, stop_method, lock)
                if (self._hardware_decode and not software_only and not self._shutdown.is_set()
                        and stop_method in ("stop_realplay", "stop_playback")
                        and hasattr(self._handles[stream][0], "try_hardware_decode")):
                    if not self._decoder_running:
                        self._decoder_pool.submit(self._configure_decoders)
                        self._decoder_running = True
                    self._decoder_tasks[stream] = 5
            elapsed = monotonic() - entered
            if self._log and (entered - queued > .1 or elapsed > .5):
                self._log("INFO", f"{method} 通道 {channel} 等待 {(entered-queued)*1000:.0f} ms，SDK {elapsed*1000:.0f} ms")
            return stream

    def _stream_lock(self, handle):
        with self._lock:
            stream = self._streams.get(handle)
            return stream[2] if stream and stream[0] in self._session_locks else None

    def _stop_stream(self, handle):
        lock = self._stream_lock(handle)
        if lock is None:
            with self._lock:
                if handle in self._streams:
                    raise RuntimeError("注销中，等待旧视频连接释放")
            return
        with lock:
            self._release_stream(handle)

    def _release_stream(self, handle):
        with self._lock:
            self._decoder_tasks.pop(handle, None)
            stream = self._streams.get(handle)
        if stream is not None:
            try:
                self._detach_probe(handle)
            except Exception as exc:
                if self._log:
                    self._log("WARN", f"关闭音频诊断失败：{exc}")
            # Preview has its own retry loop. Keep both mappings on failure so
            # logout can still drain the native handle under this channel lock.
            attempts = 1 if stream[1] == "stop_realplay" else 2
            for attempt in range(attempts):
                try:
                    self._call(stream[1], handle)
                    break
                except Exception as exc:
                    if attempt + 1 == attempts:
                        raise
                    if self._log:
                        self._log("WARN", f"{stream[1]} 句柄 {handle} 停止失败，正在重试：{exc}")
                    sleep(.1)
            with self._lock:
                self._handles.pop(handle, None)
                self._streams.pop(handle, None)

    def _call_stream(self, method, handle, *args):
        lock = self._stream_lock(handle)
        if lock is None:
            raise RuntimeError("视频连接已经关闭")
        with lock:
            return self._call(method, handle, *args)

    def start_realplay(self, handle, *args, **kwargs):
        return self._start_stream("start_realplay", "stop_realplay", handle, *args, **kwargs)

    def stop_realplay(self, handle):
        self._stop_stream(handle)

    def supports_preview_frames(self, handle):
        with self._lock:
            target = self._handles.get(handle)
        if not target or not callable(getattr(target[0], "preview_frames", None)):
            return False
        backend, native = target
        return backend is not self._backends["dahua"] or backend.preview_last_data(native) is None

    def preview_frames(self, handle):
        lock = self._stream_lock(handle)
        if lock is None:
            return None
        with lock:
            backend, native = self._target(handle)
            query = getattr(backend, "preview_frames", None)
            with self._operation(backend, "preview_frames", handle):
                return query(native) if query else None

    def poll_preview_errors(self):
        poll = getattr(self._backends["hikvision"], "poll_preview_errors", None)
        if poll:
            poll()

    def preview_error(self, handle):
        with self._lock:
            target = self._handles.get(handle)
        query = getattr(target[0], "preview_error", None) if target else None
        return query(target[1]) if query else 0

    def preview_recovering(self, handle):
        with self._lock:
            target = self._handles.get(handle)
        query = getattr(target[0], "preview_recovering", None) if target else None
        return query(target[1]) if query else 0.0

    def on_first_data(self, handle, notify):
        with self._lock:
            target = self._handles.get(handle)
        if target:
            backend, native = target
            register = getattr(backend, "on_first_data", None)
            if callable(register):
                register(native, notify)

    def preview_last_data(self, handle):
        with self._lock:
            target = self._handles.get(handle)
        if target is None:
            return None
        backend, native = target
        get_activity = getattr(backend, "preview_last_data", None)
        return get_activity(native) if get_activity is not None else None

    def set_motion_overlay(self, handle, visible):
        lock = self._stream_lock(handle)
        if lock is None:
            return False
        with lock:
            backend, native = self._target(handle)
            render = getattr(backend, "set_motion_overlay", None)
            return render(native, visible) if render else True

    def set_preview_load(self, handle, reduced):
        lock = self._stream_lock(handle)
        if lock is None:
            return False
        with lock:
            backend, native = self._target(handle)
            update = getattr(backend, "set_preview_load", None)
            return update(native, reduced) if update else not reduced

    def set_preview_sound(self, handle, enabled):
        self._call_stream("set_preview_sound", handle, enabled)

    def set_playback_sound(self, handle, enabled):
        self._call_stream("set_playback_sound", handle, enabled)

    def _audio_port(self, handle):
        with self._lock:
            stream = self._streams.get(handle)
        if not stream or stream[1] not in ("stop_realplay", "stop_playback"):
            raise RuntimeError("视频连接已关闭")
        return self._call("audio_port", handle, stream[1] == "stop_playback")

    def begin_audio_probe(self, handle, probe):
        lock = self._stream_lock(handle)
        if lock is None:
            raise RuntimeError("视频连接已关闭")
        with lock:
            if handle in self._audio_probes:
                raise RuntimeError("此画面正在检测声音")
            port = self._audio_port(handle)
            port.attach(probe)
            self._audio_probes[handle] = port, probe

    def _detach_probe(self, handle, probe=None):
        pair = self._audio_probes.get(handle)
        if pair and (probe is None or probe is pair[1]):
            self._audio_probes.pop(handle)
            pair[0].detach(pair[1])

    def end_audio_probe(self, handle, probe):
        lock = self._stream_lock(handle)
        if lock is not None:
            with lock:
                self._detach_probe(handle, probe)

    def preview_audio_config(self, handle, channel):
        with self._session_lock(handle, -4):
            backend, native = self._target(handle)
            query = getattr(backend, "preview_audio_config", None)
            return query(native, channel) if query is not None else (None, None)

    def capture_realplay_bmp(self, handle, path):
        self._call_stream("capture_realplay_bmp", handle, path)

    def ptz_capabilities(self, handle, channel):
        with self._session_lock(handle, -1):
            return self._call("ptz_capabilities", handle, channel)

    def ptz_control(self, handle, *args, **kwargs):
        with self._session_lock(handle, -1):
            self._call("ptz_control", handle, *args, **kwargs)

    def ptz_3d_zoom(self, handle, channel_no, x_top, y_top, x_bottom, y_bottom):
        with self._session_lock(handle, -1):
            capabilities = self._call("ptz_capabilities", handle, channel_no)
            if "noPosition3D" in capabilities:
                raise RuntimeError("当前通道明确不支持 3D 定位。")
            self._call("ptz_3d_zoom", handle, channel_no, x_top, y_top, x_bottom, y_bottom)

    supports_search_cancel = True

    def day_capacity(self, handle):
        with self._lock:
            item = self._handles.get(handle)
            return 2 if (item and handle not in self._serial_search and
                         getattr(item[0], "parallel_day_search", False) is True) else 1

    def find_recordings(self, handle, *args, cancelled=None):
        day = args[1].date() == args[2].date()
        primary = self._session_lock(handle, -2 if day else -3)
        queued = monotonic()

        def query():
            if cancelled and cancelled():
                return []
            with self._lock:
                if handle not in self._session_locks:
                    raise RuntimeError("设备会话已经关闭")
                backend, native = self._handles[handle]
            entered = monotonic()
            try:
                options = {"cancelled": cancelled} if getattr(backend, "supports_search_cancel", False) else {}
                with self._operation(backend, "find_recordings", handle):
                    return backend.find_recordings(native, *args, **options)
            finally:
                if self._log:
                    self._log("INFO", f"录像检索 通道 {args[0]} 锁等待 {(entered-queued)*1000:.0f} ms，"
                                      f"SDK {(monotonic()-entered)*1000:.0f} ms")

        def acquire(lock):
            if cancelled is None:
                return lock.acquire()
            while not cancelled():
                if lock.acquire(timeout=.05):
                    return True
            return False

        if not day or self.day_capacity(handle) == 1:
            if not acquire(primary):
                return []
            try:
                return query()
            finally:
                primary.release()

        secondary = self._session_lock(handle, -5)
        lane = primary if primary.acquire(blocking=False) else secondary
        if lane is secondary and not acquire(secondary):
            return []
        try:
            if lane is primary or self.day_capacity(handle) == 2:
                try:
                    return query()
                except Exception:
                    if cancelled and cancelled():
                        return []
                    with self._lock:
                        if handle not in self._session_locks:
                            raise
                        if lane is primary and not secondary.locked() and handle not in self._serial_search:
                            raise
                        self._serial_search.add(handle)
                    if self._log:
                        self._log("WARN", "并行日检索失败，本次设备会话回退至串行查询")
        finally:
            lane.release()
        # Drain both searches in logout order before retrying. Never wait for
        # secondary while holding primary, even if both calls failed together.
        with ExitStack() as stack:
            for lock in (secondary, primary):
                if not acquire(lock):
                    return []
                stack.callback(lock.release)
            return query()

    def try_playback_status(self, handle, clock, grouped):
        """Skip busy channels instead of queueing a poll ahead of user input."""
        lock = self._stream_lock(handle)
        if lock is None or not lock.acquire(blocking=False):
            return None
        try:
            if self._stream_lock(handle) is not lock:
                return None
            progress = self._call("playback_progress", handle)
            position = None
            if clock and 0 <= progress < 100:
                try:
                    position = self._call("playback_osd_time", handle)
                except Exception:
                    if not grouped:
                        raise
            return progress, position
        finally:
            lock.release()

    def start_playback_by_time(self, handle, *args):
        return self._start_stream("start_playback_by_time", "stop_playback", handle, *args)

    def stop_playback(self, handle):
        self._stop_stream(handle)

    def playback_control(self, handle, command):
        self._call_stream("playback_control", handle, command)

    def playback_seek_time(self, handle, time):
        self._call_stream("playback_seek_time", handle, time)

    def playback_osd_time(self, handle):
        return self._call_stream("playback_osd_time", handle)

    def playback_progress(self, handle):
        return self._call_stream("playback_progress", handle)

    def capture_playback_bmp(self, handle, path):
        self._call_stream("capture_playback_bmp", handle, path)

    def start_download_by_time(self, handle, *args):
        return self._start_stream("start_download_by_time", "stop_download", handle, *args)

    def download_completion(self, handle):
        lock = self._stream_lock(handle)
        if lock is None:
            return None
        with lock:
            backend, native = self._target(handle)
            get_event = getattr(backend, "download_completion", None)
            return get_event(native) if get_event else None

    def get_download_pos(self, handle):
        return self._call_stream("get_download_pos", handle)

    def stop_download(self, handle):
        self._stop_stream(handle)
