from __future__ import annotations

import ctypes as c
import json
import os
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import count
from pathlib import Path
from threading import Event, Lock
from time import monotonic
from typing import Callable

from app.diagnostics import enabled, trace
from app.sdk_errors import DownloadError, SDKError
from app.preview_activity import PreviewActivity, PreviewMonitor

from app.hcnetsdk import (
    ChannelInfo, LoginResult, RecordSegment, StreamFlags, decode_device_text, is_default_channel_name,
    is_suspicious_channel_name,
    NET_DVR_PLAYFAST, NET_DVR_PLAYNORMAL, NET_DVR_PLAYPAUSE,
    NET_DVR_PLAYRESTART, NET_DVR_PLAYSLOW,
)


Handle = c.c_int64
Int = c.c_int32
Dword = c.c_uint32
Ptr = c.c_void_p
PTZ = {"tiltUp": 0, "tiltDown": 1, "panLeft": 2, "panRight": 3, "zoomIn": 4, "zoomOut": 5}
RECORD_ALL = 0


class _Time(c.Structure):
    _fields_ = [(name, Dword) for name in ("year", "month", "day", "hour", "minute", "second")]

    @classmethod
    def encode(cls, dt: datetime):
        return cls(dt.year, dt.month, dt.day, dt.hour, dt.minute, dt.second)

    def decode(self) -> datetime:
        return datetime(self.year, self.month, self.day, self.hour, self.minute, self.second)


class _TimeEx(_Time):
    _fields_ = [("millisecond", Dword), ("utc", Dword), ("reserved", Dword)]


class _DeviceInfo(c.Structure):
    _fields_ = [
        ("serial", c.c_char * 48), ("alarms_in", Int), ("alarms_out", Int),
        ("disks", Int), ("kind", Int), ("channels", Int), ("login_limits", c.c_ubyte * 4),
        ("lock_time", Int), ("reserved", c.c_ubyte * 24),
    ]


class _LoginIn(c.Structure):
    _fields_ = [
        ("size", Dword), ("host", c.c_char * 64), ("port", Int),
        ("username", c.c_char * 64), ("password", c.c_char * 64), ("capability", Int),
        ("reserved", c.c_ubyte * 4), ("parameter", Ptr), ("tls_mode", Int),
        ("local_ip", c.c_char * 64), ("client_type", Int), ("spec_ex", Int), ("vendor", Int),
    ]


class _LoginOut(c.Structure):
    _fields_ = [
        ("size", Dword), ("info", _DeviceInfo), ("error", Int), ("reserved", c.c_ubyte * 132),
    ]


class _Record(c.Structure):
    _fields_ = [
        ("channel", Dword), ("filename", c.c_char * 124), ("frames", Dword), ("kilobytes", Dword),
        ("start", _Time), ("end", _Time), ("disk", Dword), ("cluster", Dword),
        ("kind", c.c_ubyte), ("important", c.c_ubyte), ("hint", c.c_ubyte), ("stream", c.c_ubyte),
    ]


class _CameraState(c.Structure):
    _fields_ = [("channel", Int), ("state", Int), ("reserved", c.c_char * 1024)]


class _CameraStateIn(c.Structure):
    _fields_ = [("size", Dword), ("all", c.c_bool), ("count", Int), ("channels", Int * 1024)]


class _CameraStateOut(c.Structure):
    _fields_ = [
        ("size", Dword), ("count", Int), ("capacity", Int), ("items", c.POINTER(_CameraState)),
    ]


_PlayProgress = c.WINFUNCTYPE(None, Handle, Dword, Dword, c.c_size_t)
_DownloadProgress = c.WINFUNCTYPE(None, Handle, Dword, Dword, Int, _Record, c.c_size_t)
_RealDataCallback = c.WINFUNCTYPE(None, Handle, Dword, Ptr, Dword, Handle, c.c_size_t)


class _PlaybackIn(c.Structure):
    """NET_IN_PLAY_BACK_BY_TIME_INFO, Win64. Local device time, forward playback."""
    _fields_ = [
        ("start", _Time), ("end", _Time), ("hwnd", Ptr),
        ("progress", _PlayProgress), ("progress_user", c.c_size_t),
        ("data", Ptr), ("data_user", c.c_size_t), ("direction", Int), ("wait_ms", Int),
        ("events", Ptr), ("event_count", Dword), ("subclass", Int),
        ("vk", Ptr), ("vk_user", c.c_size_t), ("original", Ptr), ("original_user", c.c_size_t),
        ("utc_only", Int), ("utc_start", _Time), ("utc_end", _Time),
        ("reserved", c.c_ubyte * (940 - 2 * c.sizeof(Ptr))),
    ]


class _PlaybackOut(c.Structure):
    _fields_ = [("reserved", c.c_ubyte * 1024)]


class DahuaSDKError(SDKError):
    _download_errors = {
        25: DownloadError.PERMISSION_DENIED,
        107: DownloadError.CONNECTION_FAILED,
        108: DownloadError.CONNECTION_FAILED,
        1033: DownloadError.CHANNEL_BUSY,
    }

    def __init__(self, message: str, error_code: int = -1):
        super().__init__(message)
        self.error_code = error_code
        self.download_error = self._download_errors.get(error_code & 0x7fffffff, DownloadError.OTHER)
        self.retryable = error_code not in (25, 100, 101, 104, 105, 117)


def _decode_device_text(data: bytes) -> str:
    """Decode Dahua text with the shared vendor text decoder."""
    return decode_device_text(data)


class _RecordingIndex(list):
    """Keep usable playback entries while flagging incomplete export coverage."""
    def __init__(self, records=(), *, invalid=0):
        super().__init__(records)
        self.invalid = invalid


@dataclass(eq=False)
class _Progress:
    token: int
    owner: int
    interval: tuple[datetime, datetime] | None = None
    buffers: tuple = ()
    percent: int = 0
    completed: Event | None = None


class DahuaSDK:
    """Win64 NetSDK adapter for direct TCP connections."""

    STATE_TTL = 60
    STREAM_TTL = 15

    def __init__(self, directory: Path | None = None):
        self.directory = directory or Path(__file__).resolve().parent.parent / "sdk" / "dahua"
        self._dll = None
        self._play_library = None
        self.preview_buffer = 0
        self.video_log = None
        self._state_errors = {}
        self._state_backoff = {}
        self._confirmed_at = {}
        self._directory_handle = None
        self._init_lock = Lock()
        # Native function pointers live for the SDK lifetime. A recycled handle
        # cannot deliver a late packet to a different transfer.
        self._progress_lock = Lock()
        self._tokens = count(1)
        self._callbacks: dict[tuple[str, int], _Progress] = {}
        self._states: dict[int, _Progress] = {}
        self._play_progress = _PlayProgress(self._on_play_progress)
        self._download_progress = _DownloadProgress(self._on_download_progress)
        self._prefer_ex2 = set()
        self._monitor = PreviewMonitor()
        self._preview_callback = _RealDataCallback(self._on_preview_data)

    def init(self) -> None:
        with self._init_lock:
            if self._dll is not None:
                return
            path = self.directory.resolve() / "dhnetsdk.dll"
            if not path.is_file():
                raise DahuaSDKError("大华运行库未找到，请检查 sdk/dahua/dhnetsdk.dll")
            directory_handle = os.add_dll_directory(str(path.parent))
            try:
                dll = c.WinDLL(str(path))
                self._bind(dll)
                if not dll.CLIENT_Init(None, 0):
                    raise DahuaSDKError(f"初始化大华 SDK 失败（0x{dll.CLIENT_GetLastError():08X}）")
                dll.CLIENT_SetConnectTime(3500, 1)
            except Exception:
                directory_handle.close()
                raise
            self._dll = dll
            self._directory_handle = directory_handle

    @staticmethod
    def _bind(dll) -> None:
        forms = {
            "Init": (Int, Ptr, c.c_size_t), "Cleanup": (None,), "GetLastError": (Dword,),
            "SetConnectTime": (None, Int, Int), "LoginWithHighLevelSecurity": (Handle, Ptr, Ptr),
            "Logout": (Int, Handle), "QueryDevInfo": (Int, Handle, Int, Ptr, Ptr, Ptr, Int),
            "GetNewDevConfig": (Int, Handle, c.c_char_p, Int, Ptr, Dword, Ptr, Int),
            "QueryDevState": (Int, Handle, Int, Ptr, Int, Ptr, Int),
            "QueryDeviceTime": (Int, Handle, c.POINTER(_Time), Int),
            "QueryDeviceTimeEx": (Int, Handle, c.POINTER(_TimeEx), Int),
            "SetupDeviceTime": (Int, Handle, c.POINTER(_Time)),
            "RealPlayEx": (Handle, Handle, Int, Ptr, Int), "StopRealPlayEx": (Int, Handle),
            "SetRealDataCallBackEx2": (Int, Handle, _RealDataCallback, c.c_size_t, Dword),
            "OpenSound": (Int, Handle), "CloseSound": (Int,),
            "CapturePicture": (Int, Handle, c.c_char_p),
            "QueryRecordFile": (Int, Handle, Int, Int, Ptr, Ptr, c.c_char_p, Ptr, Int, Ptr, Int, Int),
            "SetDeviceMode": (Int, Handle, Int, Ptr),
            "StopPlayBack": (Int, Handle), "GetPlayBackOsdTime": (Int, Handle, Ptr, Ptr, Ptr),
            "PausePlayBack": (Int, Handle, Int), "NormalPlayBack": (Int, Handle),
            "FastPlayBack": (Int, Handle), "SlowPlayBack": (Int, Handle),
            "DownloadByTimeEx": (
                Handle, Handle, Int, Int, Ptr, Ptr, c.c_char_p, _DownloadProgress, c.c_size_t, Ptr, c.c_size_t, Ptr,
            ),
            "StopDownload": (Int, Handle), "DHPTZControlEx2": (Int, Handle, Int, Dword, Int, Int, Int, Int, Ptr),
        }
        if hasattr(dll, "CLIENT_PlayBackByTimeEx"):
            forms["PlayBackByTimeEx"] = (Handle, Handle, Int, Ptr, Ptr, Ptr, _PlayProgress, c.c_size_t, Ptr, c.c_size_t)
        if hasattr(dll, "CLIENT_PlayBackByTimeEx2"):
            forms["PlayBackByTimeEx2"] = (Handle, Handle, Int, c.POINTER(_PlaybackIn), c.POINTER(_PlaybackOut))
        if hasattr(dll, "CLIENT_SetNewDevConfig"):
            forms["SetNewDevConfig"] = (Int, Handle, c.c_char_p, Int, Ptr, Dword, Ptr, Ptr, Int)
        if hasattr(dll, "CLIENT_SeekPlayBack"):
            forms["SeekPlayBack"] = (Int, Handle, Dword, Dword)
        if hasattr(dll, "CLIENT_SetPlayerBufNumber"):
            forms["SetPlayerBufNumber"] = (Int, Handle, Dword)
        for name, (result, *args) in forms.items():
            method = getattr(dll, "CLIENT_" + name)
            method.argtypes = args
            method.restype = result

    def _error(self, action: str) -> DahuaSDKError:
        error = self._dll.CLIENT_GetLastError()
        code = error & 0x7fffffff
        meanings = {
            23: "当前 SDK 不支持该操作", 25: "权限不足",
            100: "密码错误", 101: "账号不存在", 104: "账号已锁定",
            107: "连接设备超时", 108: "网络连接失败", 117: "账号或密码错误",
            1033: "通道已打开或被占用",
        }
        detail = meanings.get(code)
        message = f"{action} · {detail}（大华 0x{error:08X}）" if detail else f"{action}（大华 0x{error:08X}）"
        return DahuaSDKError(message, code)

    def cleanup(self) -> None:
        with self._init_lock:
            if self._dll is not None:
                self._dll.CLIENT_Cleanup()
                self._dll = None
                self._play_library = None
                with self._progress_lock:
                    self._callbacks.clear()
                    self._states.clear()
                self._prefer_ex2.clear()
                self._state_errors.clear()
                self._state_backoff.clear()
                self._confirmed_at.clear()
                self._monitor.streams.clear()
                self._directory_handle.close()
                self._directory_handle = None

    def login(self, host: str, port: int, username: str, password: str) -> LoginResult:
        self.init()
        request = _LoginIn()
        request.size = c.sizeof(request)
        request.host = host.encode("idna")
        request.port = port
        request.username = username.encode("utf-8")
        request.password = password.encode("utf-8")
        request.client_type = 3  # NetSDK client platform for Windows.
        result = _LoginOut()
        result.size = c.sizeof(result)
        handle = self._dll.CLIENT_LoginWithHighLevelSecurity(c.byref(request), c.byref(result))
        if not handle:
            denied = {
                1: (100, "账号或密码错误"), 2: (101, "账号不存在"), 5: (104, "账号已锁定"),
                6: (105, "账号被禁止登录"), 13: (25, "客户端地址没有登录权限"),
            }
            if result.error in denied:
                code, message = denied[result.error]
                raise DahuaSDKError(f"登录 {host}:{port} 失败 · {message}（大华登录状态 {result.error}）", code)
            raise self._error(f"登录 {host}:{port} 失败")
        try:
            count = result.info.channels
            trace("大华登录成功", native=handle, kind=result.info.kind, channels=count)
            if not 0 <= count <= 1024:
                raise DahuaSDKError("设备返回的通道数量无效")
            # Query both recorded stream types, with all recording reasons enabled.
            self._dll.CLIENT_SetDeviceMode(handle, 6, c.byref(Int(0)))
            self._dll.CLIENT_SetDeviceMode(handle, 8, c.byref(Int(RECORD_ALL)))
            states = self._channel_states(handle, count)
            now = monotonic()
            self._confirmed_at[handle] = {n: now for n, state in states.items() if state in (2, 3, 5)}
            channels = [
                ChannelInfo(
                    n, f"通道{n + 1}", states.get(n) not in (3, 5),
                    display_index=n + 1, status_known=states.get(n) in (2, 3, 5),
                )
                for n in range(count) if states.get(n) != 4
            ]
            return LoginResult(handle, _decode_device_text(result.info.serial), 0, 0, count, 0, channels,
                               names_pending=True, device_kind="camera" if result.info.kind == 20 else "recorder")
        except Exception:
            self.logout(handle)
            raise

    def query_substreams(self, handle, channels):
        output, status = c.create_string_buffer(1024 * 1024), Int()
        if not self._dll.CLIENT_GetNewDevConfig(
            handle, b"Encode", -1, output, len(output), c.byref(status), 2000,
        ):
            if self.video_log:
                self.video_log("WARN", f"大华读取编码配置失败，SDK 错误 {self._dll.CLIENT_GetLastError()}，配置错误 {status.value}")
            return {}
        try:
            data = json.loads(_decode_device_text(output.value))
        except ValueError:
            if self.video_log:
                self.video_log("WARN", "大华编码配置无法解析")
            return {}
        if isinstance(data, dict):
            data = data.get("params", data)
        table = data.get("table") if isinstance(data, dict) else data
        if not isinstance(table, list):
            return {}
        result = StreamFlags()
        for ch in channels:
            index = ch.channel_no
            if not 0 <= index < len(table) or not isinstance(table[index], dict):
                continue
            for stream, key in enumerate(("MainFormat", "ExtraFormat")):
                formats = table[index].get(key)
                if isinstance(formats, list) and formats and isinstance(formats[0], dict):
                    video = formats[0].get("Video")
                    if isinstance(video, dict):
                        result.dimensions(index, stream, video.get("Width"), video.get("Height"),
                                          video.get("Compression"), video.get("FPS"),
                                          display=video.get("DisplayAspectRatio"))
            extra = table[index].get("ExtraFormat")
            if isinstance(extra, list) and extra and isinstance(extra[0], dict):
                flag = extra[0].get("VideoEnable")
                if type(flag) is bool:
                    result[index] = flag
        return result

    def _read_channel_title(self, handle, number):
        output, status = c.create_string_buffer(128 * 1024), Int()
        if not self._dll.CLIENT_GetNewDevConfig(
            handle, b"ChannelTitle", number, output, len(output), c.byref(status), 3000,
        ):
            raise self._error("读取单通道名称失败，请确认设备支持该功能")
        try:
            data = json.loads(_decode_device_text(output.value))
        except ValueError as exc:
            raise DahuaSDKError("无法解析设备返回的通道名称。") from exc
        params = data.get("params", data) if isinstance(data, dict) else None
        table = params.get("table") if isinstance(params, dict) else None
        # Never write a full table when firmware ignores the channel selector.
        if not isinstance(table, dict) or not isinstance(table.get("Name"), str):
            raise DahuaSDKError("设备未返回单通道名称配置，已停止修改。")
        return table

    def set_channel_name(self, handle: int, channel_no: int, name: str) -> None:
        if channel_no < 0 or not name.strip() or is_suspicious_channel_name(name):
            raise ValueError("通道号或名称无效。")
        if not hasattr(self._dll, "CLIENT_SetNewDevConfig"):
            raise DahuaSDKError("当前大华 SDK 不支持写入通道名称。")
        table = self._read_channel_title(handle, channel_no)
        table["Name"] = name
        payload = c.create_string_buffer(json.dumps({"table": table}, ensure_ascii=True).encode("ascii"))
        status, restart = Int(), Int()
        if not self._dll.CLIENT_SetNewDevConfig(
            handle, b"ChannelTitle", channel_no, payload, len(payload), c.byref(status), c.byref(restart), 3000,
        ):
            raise self._error(f"写入通道名称失败（配置状态 {status.value}）")
        if self._read_channel_title(handle, channel_no)["Name"] != name:
            hint = "，设备提示需要重启" if restart.value else ""
            raise DahuaSDKError(f"设备回读的通道名称不一致{hint}，请检查设备设置。")

    def _channel_names(self, handle: int) -> dict[int, str]:
        output, status = c.create_string_buffer(128 * 1024), Int()
        if not self._dll.CLIENT_GetNewDevConfig(
            handle, b"ChannelTitle", -1, output, len(output), c.byref(status), 2000,
        ):
            return {}
        try:
            data = json.loads(_decode_device_text(output.value))
        except ValueError:
            return {}
        if isinstance(data, dict):
            data = data.get("params", data)
        table = data.get("table", []) if isinstance(data, dict) else data
        if not isinstance(table, list):
            return {}
        return {
            n: item["Name"].strip() for n, item in enumerate(table)
            if isinstance(item, dict) and isinstance(item.get("Name"), str)
            and not is_default_channel_name(item["Name"], n + 1)
        }

    def _read_states(self, handle, count, requested=None):
        items = (_CameraState * count)()
        for item in items:
            item.channel = -1  # Unwritten rows must not overwrite channel zero.
        query = _CameraStateIn(c.sizeof(_CameraStateIn), requested is None, 0)
        if requested is not None:
            query.count = len(requested)
            query.channels[:query.count] = requested
        result = _CameraStateOut(c.sizeof(_CameraStateOut), 0, count, items)
        timeout = 2000 if requested is None else 1000
        began = monotonic()
        mode = "全部" if requested is None else requested
        if not self._dll.CLIENT_QueryDevInfo(handle, 0x0E, c.byref(query), c.byref(result), None, timeout):
            code = self._dll.CLIENT_GetLastError()
            trace("大华通道查询失败", native=handle, requested=mode, code=f"0x{code & 0xffffffff:08X}",
                  ms=int((monotonic()-began)*1000))
            return {}, f"SDK 错误 {code}", code & 0xffffffff
        states = {}
        for item in items[:max(0, min(count, result.count))]:
            if 0 <= item.channel < count and 0 <= item.state <= 5:
                if item.state >= 2 or item.channel not in states:
                    states[item.channel] = item.state
        if enabled():
            rows = [(row.channel, row.state) for row in items[:max(0, min(count, result.count))]]
            valid = [n for n, state in rows if 0 <= n < count and 0 <= state <= 5]
            trace("大华通道查询", native=handle, requested=mode, count=result.count, capacity=count,
                  ms=int((monotonic()-began)*1000), sizes=(query.size, result.size, c.sizeof(_CameraState)),
                  invalid=len(rows)-len(valid), duplicates=len(valid)-len(states),
                  invalid_count=not 0 <= result.count <= count, raw=rows)
        return states, f"返回 {result.count} 项", None

    def _channel_states(self, handle: int, count: int) -> dict[int, int]:
        if not count:
            trace("大华跳过通道查询", native=handle, reason="登录返回零通道")
            return {}
        failures, retry_at = self._state_backoff.get(handle, (0, 0))
        if retry_at and (remaining := retry_at - monotonic()) > 0:
            trace("大华跳过通道查询", native=handle, reason="退避中", failures=failures,
                  remaining_seconds=round(remaining, 1))
            return {}
        states, reason, error = self._read_states(handle, count)
        fallback_error = None
        # Some recorders omit channels in all-channel mode. Retry in one bounded
        # request and never replace a definitive result with a partial reply.
        missing = [n for n in range(count) if states.get(n, 0) < 2]
        if missing:
            extra, detail, fallback_error = self._read_states(handle, count, missing)
            for n in missing:
                if n in extra:
                    states[n] = extra[n]
            reason += f"，按编号补查 {len(missing)} 路，{detail}"
        # Only suppress this repeated pair of failures. Device time checks,
        # live data and expiry of previously known states remain independent.
        if error == fallback_error == 0x8000004F:
            failures += 1
            delay = (0, 60, 120, 240, 300)[min(failures - 1, 4)]
            self._state_backoff[handle] = failures, monotonic() + delay
            if delay:
                trace("大华通道状态查询退避", native=handle, seconds=delay)
        else:
            self._state_backoff.pop(handle, None)
        unresolved = [n + 1 for n in missing if states.get(n, 0) < 2]
        if enabled():
            # Raw SDK rows are zero-based. These lists use the operator's channel numbers.
            trace("大华通道补查汇总", native=handle, numbering="界面从1开始", total=count,
                  retried=len(missing), resolved=len(missing)-len(unresolved),
                  missing=[n for n in unresolved if n-1 not in states],
                  unknown=[n for n in unresolved if states.get(n-1) == 0],
                  connecting=[n for n in unresolved if states.get(n-1) == 1],
                  excluded=[n+1 for n, state in states.items() if state == 4])
        if not unresolved:
            self._state_errors.pop(handle, None)
            return states
        reason += f"，仍有 {len(unresolved)}/{count} 路待确认，通道 {unresolved[:12]}"
        if self.video_log and self._state_errors.get(handle) != reason:
            self._state_errors[handle] = reason
            self.video_log("WARN", f"大华会话 {handle} 通道状态不完整，{reason}")
        return states

    def logout(self, handle: int) -> None:
        if self._dll is not None:
            owned = self._monitor.owned(handle)
            with self._progress_lock:
                callbacks = [(key, state) for key, state in self._callbacks.items() if state.owner == handle]
            if not self._dll.CLIENT_Logout(handle):
                raise self._error("注销大华设备失败")
            for key, state in callbacks:
                self._release_progress(key, state)
            self._prefer_ex2.discard(handle)
            self._state_errors.pop(handle, None)
            self._confirmed_at.pop(handle, None)
            self._state_backoff.pop(handle, None)
            for stream, state in owned:
                self._monitor.release(stream, state)

    def get_device_time(self, handle: int) -> datetime:
        clock = _Time()
        if not self._dll.CLIENT_QueryDeviceTime(handle, c.byref(clock), 2000):
            raise self._error("读取设备时间失败")
        try:
            return clock.decode()
        except ValueError as exc:
            raise DahuaSDKError("设备返回的日期或时间无效") from exc

    def set_device_time(self, handle: int, local_time: datetime) -> None:
        clock = _Time.encode(local_time)
        if not self._dll.CLIENT_SetupDeviceTime(handle, c.byref(clock)):
            raise self._error("设置设备时间失败")

    def refresh_channels(self, handle: int, login: LoginResult, *, force=False) -> list[ChannelInfo]:
        if force:
            self._state_backoff.pop(handle, None)
            trace("大华手动重查通道", native=handle)
        clock = _TimeEx()
        if not self._dll.CLIENT_QueryDeviceTimeEx(handle, c.byref(clock), 2000):
            error = self._error("录像机连接检查失败")
            trace("大华设备时间检查失败", native=handle, code=error.error_code)
            if error.error_code in (2, 4, 29, 102, 107, 108):
                raise error
        states = self._channel_states(handle, login.ip_chan_num)
        known = {channel.channel_no: channel for channel in login.channels}
        channels = [n for n in sorted(known.keys() | states.keys()) if states.get(n) != 4 and 0 <= n < login.ip_chan_num]
        missing_names = {
            n for n in channels
            if n not in known
            or is_default_channel_name(known[n].name, n + 1)
            or is_suspicious_channel_name(known[n].name)
        }
        now = monotonic()
        confirmed = self._confirmed_at.setdefault(handle, {})
        for number, state in states.items():
            if state in (2, 3, 5):
                confirmed[number] = now
            else:
                confirmed.pop(number, None)
        # Live packets are independent of the status API. Never feed an
        # inferred state back into the recorder's authoritative TTL cache.
        receiving = {activity.channel for _, activity in self._monitor.owned(handle)
                     if activity.channel is not None and (last := activity.last)
                     and 0 <= monotonic() - last < self.STREAM_TTL}
        for number, channel in known.items():
            if channel.stream_confirmed:
                states.setdefault(number, 0)
        # Missing rows may keep a recent observation, never renew its age.
        expired = []
        for number, channel in known.items():
            if number not in states and channel.status_known and now - confirmed.setdefault(number, now) >= self.STATE_TTL:
                states[number] = 0
                confirmed.pop(number)
                expired.append(number + 1)
        inferred = {n for n in channels if n in receiving and
                    (states[n] in (0, 1) if n in states else not known[n].status_known)}
        names = {}
        if missing_names and (now >= login.name_refresh_due or missing_names.difference(known)):
            names = self._channel_names(handle)
            login.names_pending = False
            login.name_refresh_due = now + 60
        refreshed = [
            ChannelInfo(
                n, names.get(n, f"通道{n + 1}") if n in missing_names else known[n].name,
                states[n] not in (3, 5) if n in states else known[n].online, display_index=n + 1,
                status_known=n in inferred or (states[n] in (2, 3, 5) if n in states else known[n].status_known),
                stream_confirmed=n in inferred,
            )
            for n in channels
        ]
        if enabled():
            trace("大华通道刷新结果", native=handle, numbering="界面从1开始", ttl_seconds=self.STATE_TTL,
                  streaming=[n+1 for n in sorted(inferred)],
                  cached=[ch.display_index for ch in refreshed if ch.status_known and not ch.stream_confirmed
                          and ch.channel_no not in states],
                  expired=expired, online=sum(ch.status_known and ch.online for ch in refreshed),
                  offline=sum(ch.status_known and not ch.online for ch in refreshed),
                  unconfirmed=[ch.display_index for ch in refreshed if not ch.status_known])
        return refreshed

    def _on_preview_data(self, handle: int, data_type: int, _data, size: int, _param, _user) -> None:
        if data_type == 0 and size:
            self._monitor.data(handle, _user)

    def on_first_data(self, handle, notify):
        self._monitor.on_first_data(handle, notify)

    def preview_last_data(self, handle: int) -> float | None:
        return self._monitor.last_data(handle)

    def start_realplay(self, handle: int, channel: int, hwnd: int, stream_type: int = 0) -> int:
        real = self._dll.CLIENT_RealPlayEx(handle, channel, hwnd, 0 if stream_type == 0 else 3)
        if not real:
            raise self._error("启动大华预览失败")
        frames = self.preview_buffer
        if frames:
            set_buffer = getattr(self._dll, "CLIENT_SetPlayerBufNumber", None)
            try:
                accepted = set_buffer is not None and set_buffer(real, frames)
            except OSError:
                accepted = False
            if not accepted and self.video_log:
                self.video_log("WARN", f"大华通道 {channel} 未接受 {frames} 帧预览缓冲，保留 SDK 默认值")
        state = PreviewActivity(handle, channel=channel)
        self._monitor.register(real, state)
        try:
            registered = self._dll.CLIENT_SetRealDataCallBackEx2(real, self._preview_callback, state.token, 0x01)
        except OSError:
            registered = False
        if not registered:
            state.last = None
            if self.video_log:
                self.video_log("WARN", f"大华通道 {channel} 未能注册收流回调，保留预览并尝试播放器帧计数")
        return real

    def stop_realplay(self, handle: int) -> None:
        state = self._monitor.streams.get(handle)
        if not self._dll.CLIENT_StopRealPlayEx(handle):
            raise self._error("停止大华预览失败")
        self._monitor.release(handle, state)

    def preview_frames(self, handle):
        """Fallback only for live streams without a data callback."""
        try:
            port = self._dll.CLIENT_GetRealPlayPort
            port.argtypes, port.restype = [Handle], Int
            number = port(handle)
            if number < 0:
                return None
            with self._init_lock:
                if self._play_library is None:
                    self._play_library = c.WinDLL(str(self.directory.resolve() / "play.dll"))
                frames = self._play_library.PLAY_GetPlayedFrames
                frames.argtypes, frames.restype = [Int], Dword
            value = frames(number)
            return None if value == 0xffffffff else value
        except (AttributeError, OSError):
            return None

    def audio_port(self, handle, playback):
        from app.audio_probe import AudioPort
        getter = self._dll.CLIENT_GetPlayBackPort if playback else self._dll.CLIENT_GetRealPlayPort
        getter.argtypes = [Handle]
        getter.restype = Int
        return AudioPort(c.WinDLL(str(self.directory.resolve() / "play.dll")), int(getter(handle)), dahua=True)

    def set_playback_sound(self, handle, enabled):
        self.audio_port(handle, True).sound(enabled)

    def set_preview_sound(self, handle: int, enabled: bool) -> None:
        ok = self._dll.CLIENT_OpenSound(handle) if enabled else self._dll.CLIENT_CloseSound()
        if not ok:
            raise self._error("切换大华预览声音失败")

    def capture_realplay_bmp(self, handle: int, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        if not self._dll.CLIENT_CapturePicture(handle, str(path).encode("mbcs")):
            raise self._error("大华抓图失败")

    capture_playback_bmp = capture_realplay_bmp

    def ptz_capabilities(self, handle: int, channel: int) -> frozenset[str]:
        position = c.create_string_buffer(4096)
        c.cast(position, c.POINTER(Int))[0] = channel
        size = Int()
        if self._dll.CLIENT_QueryDevState(handle, 0x0036, position, len(position), c.byref(size), 2000):
            return frozenset(PTZ)
        return frozenset()

    def ptz_control(self, handle: int, channel: int, command: str, *, stop: bool, speed: int) -> None:
        if not self._dll.CLIENT_DHPTZControlEx2(handle, channel, PTZ[command], 0, speed, 0, int(stop), None):
            raise self._error("大华云台控制失败")

    supports_search_cancel = True

    def find_recordings(
        self, handle: int, channel: int, start: datetime, end: datetime,
        *, cancelled: Callable[[], bool] | None = None,
    ) -> list[RecordSegment]:
        if cancelled and cancelled():
            return []
        records = (_Record * 4096)()
        count = Int()
        if not self._dll.CLIENT_QueryRecordFile(
            handle, channel, RECORD_ALL, c.byref(_Time.encode(start)), c.byref(_Time.encode(end)),
            None, records, c.sizeof(records), c.byref(count), 8000, 1,
        ):
            if (self._dll.CLIENT_GetLastError() & 0x7fffffff) in (24, 31):
                return []
            raise self._error("查询大华录像失败")
        if cancelled and cancelled():
            return []
        if count.value < 0:
            raise RuntimeError("大华录像索引数量无效")
        if count.value >= len(records):
            if (end - start).total_seconds() < 2:
                raise RuntimeError("录像片段超过单次查询上限，请缩短时间范围")
            middle = start + timedelta(seconds=int((end - start).total_seconds() // 2))
            left = self.find_recordings(handle, channel, start, middle, cancelled=cancelled)
            right = self.find_recordings(handle, channel, middle, end, cancelled=cancelled)
            unique = {(r.start_time, r.stop_time, r.file_name): r for r in left + right}
            return _RecordingIndex(unique.values(), invalid=getattr(left, "invalid", 0) + getattr(right, "invalid", 0))
        results = _RecordingIndex()
        for record in records[:max(0, min(len(records), count.value))]:
            try:
                first, last = record.start.decode(), record.end.decode()
            except ValueError:
                results.invalid += 1
                continue
            if last <= first:
                results.invalid += 1
            else:
                results.append(RecordSegment(
                    _decode_device_text(record.filename), first, last, record.kilobytes * 1024,
                    record.kind, bool(record.important),
                ))
        return results

    def _on_play_progress(self, _handle, total, current, token):
        with self._progress_lock:
            state = self._states.get(token)
            if state is None or state.percent >= 100:
                return
            if current == 0xffffffff:
                state.percent = 100
            elif current == 0xfffffffe:
                state.percent = 200
            elif total:
                state.percent = min(99, current * 100 // total)
            if state.percent >= 100 and state.completed is not None:
                state.completed.set()

    def _on_download_progress(self, handle, total, current, _index, _record, token):
        self._on_play_progress(handle, total, current, token)

    def _open_with_progress(self, kind, state, create):
        # A synchronous first callback is legal. Never hold the lock in NetSDK.
        with self._progress_lock:
            self._states[state.token] = state
        native = 0
        try:
            native = create()
            return native
        finally:
            with self._progress_lock:
                if native:
                    self._callbacks[kind, native] = state
                else:
                    self._states.pop(state.token, None)

    def _release_progress(self, key, state):
        with self._progress_lock:
            self._states.pop(state.token, None)
            if self._callbacks.get(key) is state:
                del self._callbacks[key]

    def start_playback_by_time(self, handle: int, channel: int, start: datetime, end: datetime, hwnd: int) -> int:
        versions = ("Ex2", "Ex") if handle in self._prefer_ex2 else ("Ex", "Ex2")
        failure = None
        for version in versions:
            method = getattr(self._dll, "CLIENT_PlayBackByTime" + version, None)
            if not callable(method):
                continue
            state = _Progress(next(self._tokens), handle,
                              (start.replace(microsecond=0), end.replace(microsecond=0)))
            if version == "Ex":
                args = (c.byref(_Time.encode(start)), c.byref(_Time.encode(end)),
                        hwnd, self._play_progress, state.token, None, 0)
            else:
                request = _PlaybackIn(_Time.encode(start), _Time.encode(end), hwnd, self._play_progress, state.token)
                response = _PlaybackOut()
                state.buffers = (request, response)
                args = (c.byref(request), c.byref(response))
            play = self._open_with_progress("play", state, lambda: method(handle, channel, *args))
            if not play:
                failure = self._error("启动大华回放失败")
                if failure.error_code != 23:
                    raise failure
                trace("大华回放接口不支持", native=handle, version=version)
                continue
            if version == "Ex2":
                self._prefer_ex2.add(handle)
            else:
                self._prefer_ex2.discard(handle)
            return play
        raise failure or DahuaSDKError("当前大华 SDK 缺少可用回放接口", 23)

    def playback_control(self, handle: int, cmd: int) -> None:
        if cmd in (NET_DVR_PLAYPAUSE, NET_DVR_PLAYRESTART):
            ok = self._dll.CLIENT_PausePlayBack(handle, int(cmd == NET_DVR_PLAYPAUSE))
        else:
            speeds = {
                NET_DVR_PLAYNORMAL: self._dll.CLIENT_NormalPlayBack,
                NET_DVR_PLAYFAST: self._dll.CLIENT_FastPlayBack,
                NET_DVR_PLAYSLOW: self._dll.CLIENT_SlowPlayBack,
            }
            ok = speeds[cmd](handle)
        if not ok:
            raise self._error("大华回放控制失败")

    def playback_seek_time(self, handle: int, target: datetime) -> None:
        # NetSDK Programming Guide §6.24: relative to the original start.
        seek = getattr(self._dll, "CLIENT_SeekPlayBack", None)
        with self._progress_lock:
            state = self._callbacks.get(("play", handle))
            interval = state.interval if state else None
        if not seek or not interval or not interval[0] <= target < interval[1]:
            raise NotImplementedError
        seconds = int((target - interval[0]).total_seconds())
        if seconds >= 0xffffffff:
            raise NotImplementedError
        # Seek can notify synchronously. Do not erase a new terminal status
        # when the DLL returns, and preserve the old state on rejection.
        with self._progress_lock:
            previous = state.percent
            state.percent = 0
        try:
            if not seek(handle, seconds, 0xffffffff):
                raise self._error("大华回放定位失败")
        except Exception:
            with self._progress_lock:
                if state.percent == 0:
                    state.percent = previous
            raise

    def playback_osd_time(self, handle: int) -> datetime | None:
        current, begin, end = _Time(), _Time(), _Time()
        if self._dll.CLIENT_GetPlayBackOsdTime(handle, c.byref(current), c.byref(begin), c.byref(end)):
            try:
                return current.decode()
            except ValueError:
                pass
        return None

    def playback_progress(self, handle: int) -> int:
        with self._progress_lock:
            state = self._callbacks.get(("play", handle))
            return state.percent if state else 200

    def stop_playback(self, handle: int) -> None:
        if not self._stop_with_callback("play", handle, self._dll.CLIENT_StopPlayBack):
            raise self._error("停止大华回放失败")

    def _stop_with_callback(self, kind, handle, stop):
        key = (kind, handle)
        with self._progress_lock:
            state = self._callbacks.get(key)
        stopped = stop(handle)
        if stopped and state is not None:
            self._release_progress(key, state)
        return stopped

    @staticmethod
    def is_dahua(handle):
        return True

    def start_download_by_time(self, handle: int, channel: int, start: datetime, end: datetime, path: Path) -> int:
        state = _Progress(next(self._tokens), handle, completed=Event())
        download = self._open_with_progress("download", state, lambda: self._dll.CLIENT_DownloadByTimeEx(
            handle, channel, RECORD_ALL, c.byref(_Time.encode(start)), c.byref(_Time.encode(end)),
            str(path).encode("mbcs"), self._download_progress, state.token, None, 0, None,
        ))
        if not download:
            raise self._error("启动大华录像下载失败")
        return download

    def download_completion(self, handle):
        with self._progress_lock:
            state = self._callbacks.get(("download", handle))
            return state.completed if state else None

    def get_download_pos(self, handle: int) -> int:
        with self._progress_lock:
            state = self._callbacks.get(("download", handle))
            return state.percent if state else 200

    def stop_download(self, handle: int) -> None:
        if not self._stop_with_callback("download", handle, self._dll.CLIENT_StopDownload):
            raise self._error("停止大华下载失败")
