from contextlib import ExitStack
from dataclasses import replace
from itertools import count
from threading import Lock


class DeviceSDK:
    """Routes app handles to the vendor that created them."""

    # Keep stop/start/capture on the same channel ordered. Metadata, month/day
    # searches and PTZ each have an independent lane drained by logout.
    STREAM_LANES = 4

    def __init__(self, hikvision, dahua):
        self._backends = {"hikvision": hikvision, "dahua": dahua}
        self._handles = {}
        self._session_locks = {}
        self._streams = {}
        self._ids = count(1)
        self._lock = Lock()

    def _register(self, backend, native, *, session=True):
        with self._lock:
            handle = next(self._ids)
            self._handles[handle] = (backend, native)
            if session:
                self._session_locks[handle] = tuple(Lock() for _ in range(self.STREAM_LANES + 4))
            return handle

    def _target(self, handle):
        with self._lock:
            item = self._handles.get(handle)
        if item is None:
            raise RuntimeError("设备会话或播放连接已经关闭")
        return item

    def _call(self, method, handle, *args, **kwargs):
        backend, native = self._target(handle)
        return getattr(backend, method)(native, *args, **kwargs)

    def _start(self, method, session, *args, **kwargs):
        backend, native = self._target(session)
        result = getattr(backend, method)(native, *args, **kwargs)
        return self._register(backend, result, session=False)

    def _stop(self, method, handle):
        with self._lock:
            item = self._handles.pop(handle, None)
        if item is not None:
            backend, native = item
            getattr(backend, method)(native)

    def login(self, host, port, username, password, *, vendor="hikvision"):
        backend = self._backends[vendor]
        result = backend.login(host, port, username, password)
        handle = self._register(backend, result.user_id)
        return replace(result, user_id=handle)

    def logout(self, handle):
        with self._lock:
            locks = self._session_locks.pop(handle, None)
        if locks is None:
            return
        # Reject new work before draining operations already inside the vendor SDK.
        with ExitStack() as stack:
            for lock in locks:
                stack.enter_context(lock)
            with self._lock:
                streams = [stream for stream, (owner, _, _) in self._streams.items() if owner == handle]
            stop_error = None
            try:
                for stream in streams:
                    try:
                        self._release_stream(stream)
                    except Exception as exc:
                        stop_error = stop_error or exc
            finally:
                self._stop("logout", handle)
            if stop_error is not None:
                raise stop_error

    def _metadata(self, method, handle, *args, **kwargs):
        with self._session_lock(handle, -4):
            return self._call(method, handle, *args, **kwargs)

    def get_device_time(self, handle):
        return self._metadata("get_device_time", handle)

    def set_device_time(self, handle, local_time):
        self._metadata("set_device_time", handle, local_time)

    def refresh_channels(self, handle, login):
        with self._session_lock(handle, -4):
            backend, native = self._target(handle)
            refresh = getattr(backend, "refresh_channels", None)
            return refresh(native, login) if refresh is not None else login.channels

    def get_channel_motion(self, handle, channel_no):
        return self._metadata("get_channel_motion", handle, channel_no)

    def set_channel_motion(self, handle, channel_no, *, enable_motion, enable_display):
        return self._metadata(
            "set_channel_motion", handle, channel_no,
            enable_motion=enable_motion, enable_display=enable_display,
        )

    def cleanup(self):
        with self._lock:
            sessions = tuple(self._session_locks)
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
        # Pin native operations on a channel to the same lock, including stop and capture.
        channel = args[0] if args else kwargs.get("channel", kwargs.get("channel_no"))
        lock = self._session_lock(handle, channel % self.STREAM_LANES)
        with lock:
            with self._lock:
                if handle not in self._session_locks:
                    raise RuntimeError("设备会话已经关闭")
            stream = self._start(method, handle, *args, **kwargs)
            with self._lock:
                self._streams[stream] = (handle, stop_method, lock)
            return stream

    def _stream_lock(self, handle):
        with self._lock:
            stream = self._streams.get(handle)
            return stream[2] if stream and stream[0] in self._session_locks else None

    def _stop_stream(self, handle):
        lock = self._stream_lock(handle)
        if lock is not None:
            with lock:
                self._release_stream(handle)

    def _release_stream(self, handle):
        with self._lock:
            stream = self._streams.pop(handle, None)
        if stream is not None:
            self._stop(stream[1], handle)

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

    def preview_last_data(self, handle):
        with self._lock:
            target = self._handles.get(handle)
        if target is None:
            return None
        backend, native = target
        get_activity = getattr(backend, "preview_last_data", None)
        return get_activity(native) if get_activity is not None else None

    def set_preview_sound(self, handle, enabled):
        self._call_stream("set_preview_sound", handle, enabled)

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

    def find_recordings(self, handle, *args, cancelled=None):
        # Separate day and month searches without blocking live channels.
        lane = -2 if args[1].date() == args[2].date() else -3
        with self._session_lock(handle, lane):
            if cancelled and cancelled():
                return []
            backend, native = self._target(handle)
            if getattr(backend, "supports_search_cancel", False):
                return backend.find_recordings(native, *args, cancelled=cancelled)
            return backend.find_recordings(native, *args)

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

    def get_download_pos(self, handle):
        return self._call_stream("get_download_pos", handle)

    def stop_download(self, handle):
        self._stop_stream(handle)
