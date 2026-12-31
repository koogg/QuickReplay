from __future__ import annotations

import ctypes
from contextlib import ExitStack
import os
import threading
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Callable

from app.diagnostics import trace
from app.video_aspect import StreamSize, display_ratio
from app.preview_errors import PreviewErrors
from app.sdk_errors import DownloadError, DownloadStopError, PlaybackStopError, SDKError
from app.preview_activity import PreviewActivity, PreviewMonitor

# Type aliases matching Win64 HCNetSDK.h
BOOL = ctypes.c_int32
BYTE = ctypes.c_uint8
WORD = ctypes.c_uint16
DWORD = ctypes.c_uint32
LONG = ctypes.c_int32
HWND = ctypes.c_void_p

# Constants from HCNetSDK.h
SERIALNO_LEN = 48
NAME_LEN = 32
PASSWD_LEN = 16
MAX_DOMAIN_NAME = 64
DEV_ID_LEN = 32
STREAM_ID_LEN = 32
CARDNUM_LEN_OUT = 32
GUID_LEN = 16
URL_LEN = 240
MAX_CHANNUM_V30 = 64
MAX_IP_DEVICE_V40 = 64
NET_DVR_DEV_ADDRESS_MAX_LEN = 129
NET_DVR_LOGIN_USERNAME_MAX_LEN = 64
NET_DVR_LOGIN_PASSWD_MAX_LEN = 64
NET_SDK_MAX_FILE_PATH = 256

# SDK Init Config types
NET_SDK_INIT_CFG_SDK_PATH = 2
NET_SDK_INIT_CFG_LIBEAY_PATH = 3
NET_SDK_INIT_CFG_SSLEAY_PATH = 4

# DVR Config commands
NET_DVR_GET_PICCFG_V30 = 1002
NET_DVR_SET_PICCFG_V30 = 1003
NET_DVR_GET_COMPRESSCFG_V30 = 1040
NET_DVR_GET_IPPARACFG_V40 = 1062
NET_DVR_GET_DIGITAL_CHANNEL_STATE = 6126
MAX_DISCOVERED_IP_CHANNELS = 4096
NET_DVR_GET_TIMECFG = 118
NET_DVR_SET_TIMECFG = 119
NET_DVR_GET_PTZPOS = 293
DEVICE_ABILITY_INFO = 0x011
NET_DVR_AUDIO_MODE_ERROR = 42
NET_PLAYM4_ORDER_ERROR = 502
AUDIO_MODE_EXCLUSIVE = 1

PTZ_COMMANDS = {
    "zoomIn": 11, "zoomOut": 12,
    "tiltUp": 21, "tiltDown": 22, "panLeft": 23, "panRight": 24,
}
MAX_SHELTERNUM = 4
MAX_DAYS = 7
MAX_TIMESEGMENT_V30 = 8
MAX_ALARMOUT_V30 = 96

# Find file status codes
NET_DVR_FILE_SUCCESS = 1000
NET_DVR_FILE_NOFIND = 1001
NET_DVR_ISFINDING = 1002
NET_DVR_NOMOREFILE = 1003

# Playback control commands
NET_DVR_PLAYSTART = 1
NET_DVR_PLAYSTOP = 2
NET_DVR_PLAYPAUSE = 3
NET_DVR_PLAYRESTART = 4
NET_DVR_PLAYFAST = 5
NET_DVR_PLAYSLOW = 6
NET_DVR_PLAYNORMAL = 7
NET_DVR_PLAYFRAME = 8
NET_DVR_PLAYSTARTAUDIO = 9
NET_DVR_PLAYSTOPAUDIO = 10
NET_DVR_PLAYSETPOS = 12
NET_DVR_PLAYGETPOS = 13
NET_DVR_PLAYGETTIME = 14
NET_DVR_PLAYSETTIME = 26
NET_DVR_SET_TRANS_TYPE = 32
EXCEPTION_PLAYBACK = 0x8010
# HCNetSDK.h IPCAM, IPDOME and platform-specific variants.
CAMERA_TYPES = {30, 31, 32, 36, 40, 41, 42, 43, 44, 1002, 1003, 1004, *range(1010, 1016), *range(1110, 1116)}
EXCEPTION_PREVIEW = 0x8003
EXCEPTION_RECONNECT = 0x8005
PREVIEW_RECONNECTSUCCESS = 0x8015
EXCEPTION_PREVIEW_RECONNECT_CLOSED = 0x8045

_EXCEPTION_CALLBACK = ctypes.WINFUNCTYPE(None, DWORD, LONG, LONG, ctypes.c_void_p)

ERROR_MESSAGES = {
    502: "播放库调用顺序不满足",
    0: "无错误",
    1: "用户名或密码错误",
    2: "权限不足",
    3: "SDK 未初始化",
    4: "通道号错误",
    5: "连接到设备的用户数超过上限",
    6: "版本不匹配",
    7: "连接设备失败（设备不在线或端口不可达）",
    8: "向设备发送失败",
    9: "从设备接收数据失败",
    10: "从设备接收数据超时",
    11: "传送的数据有误",
    12: "调用次序错误",
    13: "无此权限",
    14: "设备命令执行超时",
    17: "参数错误",
    19: "设备无硬盘",
    23: "设备不支持该操作",
    24: "设备忙",
    28: "设备资源不足",
    29: "设备操作失败",
    32: "时间输入不正确",
    33: "服务器上没有指定时间段的录像文件",
    34: "创建本地文件失败",
    38: "回放出错",
    43: "缓冲区太小",
    44: "创建文件出错",
    47: "用户不存在",
    55: "获取 IP 通道参数失败",
    91: "通道状态异常或取不到该路码流",
    152: "用户名或密码错误（账号可能被锁定）",
    404: "设备不支持该码流类型（例如没有子码流）",
    800: "设备网络流量超过能力上限",
}


class NET_DVR_LOCAL_SDK_PATH(ctypes.Structure):
    _fields_ = [
        ("sPath", ctypes.c_char * NET_SDK_MAX_FILE_PATH),
        ("byRes", BYTE * 128),
    ]


class NET_DVR_TIME(ctypes.Structure):
    _fields_ = [
        ("dwYear", DWORD),
        ("dwMonth", DWORD),
        ("dwDay", DWORD),
        ("dwHour", DWORD),
        ("dwMinute", DWORD),
        ("dwSecond", DWORD),
    ]

    @classmethod
    def from_datetime(cls, dt: datetime) -> "NET_DVR_TIME":
        return cls(dt.year, dt.month, dt.day, dt.hour, dt.minute, dt.second)

    def to_datetime(self) -> datetime:
        return datetime(
            max(1970, min(2099, int(self.dwYear))),
            max(1, min(12, int(self.dwMonth))),
            max(1, min(31, int(self.dwDay))),
            max(0, min(23, int(self.dwHour))),
            max(0, min(59, int(self.dwMinute))),
            max(0, min(59, int(self.dwSecond))),
        )


class NET_DVR_IPADDR(ctypes.Structure):
    _fields_ = [
        ("sIpV4", ctypes.c_char * 16),
        ("byIPv6", BYTE * 128),
    ]


class NET_DVR_DEVICEINFO_V30(ctypes.Structure):
    _fields_ = [
        ("sSerialNumber", BYTE * SERIALNO_LEN),
        ("byAlarmInPortNum", BYTE),
        ("byAlarmOutPortNum", BYTE),
        ("byDiskNum", BYTE),
        ("byDVRType", BYTE),
        ("byChanNum", BYTE),
        ("byStartChan", BYTE),
        ("byAudioChanNum", BYTE),
        ("byIPChanNum", BYTE),
        ("byZeroChanNum", BYTE),
        ("byMainProto", BYTE),
        ("bySubProto", BYTE),
        ("bySupport", BYTE),
        ("bySupport1", BYTE),
        ("bySupport2", BYTE),
        ("wDevType", WORD),
        ("bySupport3", BYTE),
        ("byMultiStreamProto", BYTE),
        ("byStartDChan", BYTE),
        ("byStartDTalkChan", BYTE),
        ("byHighDChanNum", BYTE),
        ("bySupport4", BYTE),
        ("byLanguageType", BYTE),
        ("byVoiceInChanNum", BYTE),
        ("byStartVoiceInChanNo", BYTE),
        ("bySupport5", BYTE),
        ("bySupport6", BYTE),
        ("byMirrorChanNum", BYTE),
        ("wStartMirrorChanNo", WORD),
        ("bySupport7", BYTE),
        ("byRes2", BYTE),
    ]


class NET_DVR_DEVICEINFO_V40(ctypes.Structure):
    _fields_ = [
        ("struDeviceV30", NET_DVR_DEVICEINFO_V30),
        ("bySupportLock", BYTE),
        ("byRetryLoginTime", BYTE),
        ("byPasswordLevel", BYTE),
        ("byProxyType", BYTE),
        ("dwSurplusLockTime", DWORD),
        ("byCharEncodeType", BYTE),
        ("bySupportDev5", BYTE),
        ("bySupport", BYTE),
        ("byLoginMode", BYTE),
        ("dwOEMCode", DWORD),
        ("iResidualValidity", ctypes.c_int32),
        ("byResidualValidity", BYTE),
        ("bySingleStartDTalkChan", BYTE),
        ("bySingleDTalkChanNums", BYTE),
        ("byPassWordResetLevel", BYTE),
        ("bySupportStreamEncrypt", BYTE),
        ("byMarketType", BYTE),
        ("byRes2", BYTE * 238),
    ]


LOGIN_RESULT_CALLBACK = ctypes.WINFUNCTYPE(
    None, LONG, DWORD, ctypes.POINTER(NET_DVR_DEVICEINFO_V30), ctypes.c_void_p
)


class NET_DVR_USER_LOGIN_INFO(ctypes.Structure):
    _fields_ = [
        ("sDeviceAddress", ctypes.c_char * NET_DVR_DEV_ADDRESS_MAX_LEN),
        ("byUseTransport", BYTE),
        ("wPort", WORD),
        ("sUserName", ctypes.c_char * NET_DVR_LOGIN_USERNAME_MAX_LEN),
        ("sPassword", ctypes.c_char * NET_DVR_LOGIN_PASSWD_MAX_LEN),
        ("cbLoginResult", ctypes.c_void_p),
        ("pUser", ctypes.c_void_p),
        ("bUseAsynLogin", BOOL),
        ("byProxyType", BYTE),
        ("byUseUTCTime", BYTE),
        ("byLoginMode", BYTE),
        ("byHttps", BYTE),
        ("iProxyID", LONG),
        ("byVerifyMode", BYTE),
        ("byRes3", BYTE * 119),
    ]


class NET_DVR_PREVIEWINFO(ctypes.Structure):
    _fields_ = [
        ("lChannel", LONG),
        ("dwStreamType", DWORD),
        ("dwLinkMode", DWORD),
        ("hPlayWnd", HWND),
        ("bBlocked", DWORD),
        ("bPassbackRecord", DWORD),
        ("byPreviewMode", BYTE),
        ("byStreamID", BYTE * STREAM_ID_LEN),
        ("byProtoType", BYTE),
        ("byRes1", BYTE),
        ("byVideoCodingType", BYTE),
        ("dwDisplayBufNum", DWORD),
        ("byNPQMode", BYTE),
        ("byRecvMetaData", BYTE),
        ("byDataType", BYTE),
        ("byRes", BYTE * 213),
    ]


class NET_DVR_IPDEVINFO_V31(ctypes.Structure):
    _fields_ = [
        ("byEnable", BYTE),
        ("byProType", BYTE),
        ("byEnableQuickAdd", BYTE),
        ("byCameraType", BYTE),
        ("sUserName", BYTE * NAME_LEN),
        ("sPassword", BYTE * PASSWD_LEN),
        ("byDomain", BYTE * MAX_DOMAIN_NAME),
        ("struIP", NET_DVR_IPADDR),
        ("wDVRPort", WORD),
        ("szDeviceID", BYTE * DEV_ID_LEN),
        ("byEnableTiming", BYTE),
        ("byCertificateValidation", BYTE),
    ]


class NET_DVR_IPCHANINFO(ctypes.Structure):
    _fields_ = [
        ("byEnable", BYTE),
        ("byIPID", BYTE),
        ("byChannel", BYTE),
        ("byIPIDHigh", BYTE),
        ("byTransProtocol", BYTE),
        ("byGetStream", BYTE),
        ("byres", BYTE * 30),
    ]


class NET_DVR_IPCHANINFO_V40(ctypes.Structure):
    _fields_ = [
        ("byEnable", BYTE),
        ("byRes1", BYTE),
        ("wIPID", WORD),
        ("dwChannel", DWORD),
        ("byTransProtocol", BYTE),
        ("byTransMode", BYTE),
        ("byFactoryType", BYTE),
        ("byRes", BYTE),
        ("strURL", BYTE * URL_LEN),
    ]


class NET_DVR_GET_STREAM_UNION(ctypes.Union):
    _fields_ = [
        ("byUnion", BYTE * 492),
        ("struChanInfo", NET_DVR_IPCHANINFO),
        ("struIPChan", NET_DVR_IPCHANINFO_V40),
    ]


class NET_DVR_STREAM_MODE(ctypes.Structure):
    _fields_ = [
        ("byGetStreamType", BYTE),
        ("byRes", BYTE * 3),
        ("uGetStream", NET_DVR_GET_STREAM_UNION),
    ]


class NET_DVR_DIGITAL_CHANNEL_STATE(ctypes.Structure):
    _fields_ = [
        ("dwSize", DWORD), ("byDigitalAudioChanTalkState", BYTE * 64),
        ("byDigitalChanState", BYTE * 64), ("byDigitalAudioChanTalkStateEx", BYTE * 192),
        ("byDigitalChanStateEx", BYTE * 192), ("byRes", BYTE * 64),
    ]


class NET_DVR_IPPARACFG_V40(ctypes.Structure):
    _fields_ = [
        ("dwSize", DWORD),
        ("dwGroupNum", DWORD),
        ("dwAChanNum", DWORD),
        ("dwDChanNum", DWORD),
        ("dwStartDChan", DWORD),
        ("byAnalogChanEnable", BYTE * MAX_CHANNUM_V30),
        ("struIPDevInfo", NET_DVR_IPDEVINFO_V31 * MAX_IP_DEVICE_V40),
        ("struStreamMode", NET_DVR_STREAM_MODE * MAX_CHANNUM_V30),
        ("byRes2", BYTE * 20),
    ]


class NET_DVR_STREAM_INFO(ctypes.Structure):
    _fields_ = [
        ("dwSize", DWORD),
        ("byID", BYTE * STREAM_ID_LEN),
        ("dwChannel", DWORD),
        ("byRes", BYTE * 32),
    ]


class NET_DVR_VOD_PARA(ctypes.Structure):
    _fields_ = [
        ("dwSize", DWORD),
        ("struIDInfo", NET_DVR_STREAM_INFO),
        ("struBeginTime", NET_DVR_TIME),
        ("struEndTime", NET_DVR_TIME),
        ("hWnd", HWND),
        ("byDrawFrame", BYTE),
        ("byVolumeType", BYTE),
        ("byVolumeNum", BYTE),
        ("byStreamType", BYTE),
        ("dwFileIndex", DWORD),
        ("byAudioFile", BYTE),
        ("byCourseFile", BYTE),
        ("byDownload", BYTE),
        ("byOptimalStreamType", BYTE),
        ("byUseAsyn", BYTE),
        ("byRes2", BYTE * 19),
    ]


class NET_DVR_PLAYCOND(ctypes.Structure):
    _fields_ = [
        ("dwChannel", DWORD),
        ("struStartTime", NET_DVR_TIME),
        ("struStopTime", NET_DVR_TIME),
        ("byDrawFrame", BYTE),
        ("byStreamType", BYTE),
        ("byStreamID", BYTE * STREAM_ID_LEN),
        ("byCourseFile", BYTE),
        ("byDownload", BYTE),
        ("byOptimalStreamType", BYTE),
        ("byVODFileType", BYTE),
        ("byRes", BYTE * 26),
    ]


class NET_DVR_FILECOND_V40(ctypes.Structure):
    _fields_ = [
        ("lChannel", LONG),
        ("dwFileType", DWORD),
        ("dwIsLocked", DWORD),
        ("dwUseCardNo", DWORD),
        ("sCardNumber", BYTE * CARDNUM_LEN_OUT),
        ("struStartTime", NET_DVR_TIME),
        ("struStopTime", NET_DVR_TIME),
        ("byDrawFrame", BYTE),
        ("byFindType", BYTE),
        ("byQuickSearch", BYTE),
        ("bySpecialFindInfoType", BYTE),
        ("dwVolumeNum", DWORD),
        ("byWorkingDeviceGUID", BYTE * GUID_LEN),
        ("uSpecialFindInfo", BYTE * 8),
        ("byStreamType", BYTE),
        ("byAudioFile", BYTE),
        ("byRes2", BYTE * 30),
    ]


class NET_DVR_FINDDATA_V40(ctypes.Structure):
    _fields_ = [
        ("sFileName", ctypes.c_char * 100),
        ("struStartTime", NET_DVR_TIME),
        ("struStopTime", NET_DVR_TIME),
        ("dwFileSize", DWORD),
        ("sCardNum", ctypes.c_char * 32),
        ("byLocked", BYTE),
        ("byFileType", BYTE),
        ("byQuickSearch", BYTE),
        ("byRes", BYTE),
        ("dwFileIndex", DWORD),
        ("byStreamType", BYTE),
        ("byRes1", BYTE * 127),
    ]


class NET_DVR_FILECOND(ctypes.Structure):
    # The V30 API uses the original, shorter search condition.
    _fields_ = [
        ("lChannel", LONG), ("dwFileType", DWORD), ("dwIsLocked", DWORD), ("dwUseCardNo", DWORD),
        ("sCardNumber", BYTE * 32), ("struStartTime", NET_DVR_TIME), ("struStopTime", NET_DVR_TIME),
    ]


class NET_DVR_FINDDATA_V30(ctypes.Structure):
    _fields_ = [
        ("sFileName", ctypes.c_char * 100), ("struStartTime", NET_DVR_TIME), ("struStopTime", NET_DVR_TIME),
        ("dwFileSize", DWORD), ("sCardNum", ctypes.c_char * 32),
        ("byLocked", BYTE), ("byFileType", BYTE), ("byRes", BYTE * 2),
    ]


class NET_DVR_XML_CONFIG_INPUT(ctypes.Structure):
    _fields_ = [
        ("dwSize", DWORD),
        ("lpRequestUrl", ctypes.c_void_p),
        ("dwRequestUrlLen", DWORD),
        ("lpInBuffer", ctypes.c_void_p),
        ("dwInBufferSize", DWORD),
        ("dwRecvTimeOut", DWORD),
        ("byForceEncrpt", BYTE),
        ("byNumOfMultiPart", BYTE),
        ("byMIMEType", BYTE),
        ("byRes", BYTE * 29),
    ]


class NET_DVR_XML_CONFIG_OUTPUT(ctypes.Structure):
    _fields_ = [
        ("dwSize", DWORD),
        ("lpOutBuffer", ctypes.c_void_p),
        ("dwOutBufferSize", DWORD),
        ("dwReturnedXMLSize", DWORD),
        ("lpStatusBuffer", ctypes.c_void_p),
        ("dwStatusSize", DWORD),
        ("lpDataBuffer", ctypes.c_void_p),
        ("byNumOfMultiPart", BYTE),
        ("byRes", BYTE * 23),
    ]


class NET_DVR_SCHEDTIME(ctypes.Structure):
    _fields_ = [
        ("byStartHour", BYTE),
        ("byStartMin", BYTE),
        ("byStopHour", BYTE),
        ("byStopMin", BYTE),
    ]


class NET_DVR_HANDLEEXCEPTION_V30(ctypes.Structure):
    _fields_ = [
        ("dwHandleType", DWORD),
        ("byRelAlarmOut", BYTE * MAX_ALARMOUT_V30),
    ]


class NET_DVR_VILOST_V30(ctypes.Structure):
    _fields_ = [
        ("byEnableHandleVILost", BYTE),
        ("strVILostHandleType", NET_DVR_HANDLEEXCEPTION_V30),
        ("struAlarmTime", (NET_DVR_SCHEDTIME * MAX_TIMESEGMENT_V30) * MAX_DAYS),
    ]


class NET_DVR_MOTION_V30(ctypes.Structure):
    _fields_ = [
        ("byMotionScope", (BYTE * 96) * 64),
        ("byMotionSensitive", BYTE),
        ("byEnableHandleMotion", BYTE),
        ("byEnableDisplay", BYTE),
        ("reservedData", ctypes.c_char),
        ("struMotionHandleType", NET_DVR_HANDLEEXCEPTION_V30),
        ("struAlarmTime", (NET_DVR_SCHEDTIME * MAX_TIMESEGMENT_V30) * MAX_DAYS),
        ("byRelRecordChan", BYTE * MAX_CHANNUM_V30),
    ]


class NET_DVR_HIDEALARM_V30(ctypes.Structure):
    _fields_ = [
        ("dwEnableHideAlarm", DWORD),
        ("wHideAlarmAreaTopLeftX", WORD),
        ("wHideAlarmAreaTopLeftY", WORD),
        ("wHideAlarmAreaWidth", WORD),
        ("wHideAlarmAreaHeight", WORD),
        ("strHideAlarmHandleType", NET_DVR_HANDLEEXCEPTION_V30),
        ("struAlarmTime", (NET_DVR_SCHEDTIME * MAX_TIMESEGMENT_V30) * MAX_DAYS),
    ]


class NET_DVR_SHELTER(ctypes.Structure):
    _fields_ = [
        ("wHideAreaTopLeftX", WORD),
        ("wHideAreaTopLeftY", WORD),
        ("wHideAreaWidth", WORD),
        ("wHideAreaHeight", WORD),
    ]


class NET_DVR_RGB_COLOR(ctypes.Structure):
    _fields_ = [
        ("byRed", BYTE),
        ("byGreen", BYTE),
        ("byBlue", BYTE),
        ("byRes", BYTE),
    ]


class NET_DVR_PICCFG_V30(ctypes.Structure):
    _fields_ = [
        ("dwSize", DWORD),
        ("sChanName", BYTE * NAME_LEN),
        ("dwVideoFormat", DWORD),
        ("byReservedData", BYTE * 64),
        ("dwShowChanName", DWORD),
        ("wShowNameTopLeftX", WORD),
        ("wShowNameTopLeftY", WORD),
        ("struVILost", NET_DVR_VILOST_V30),
        ("struRes", NET_DVR_VILOST_V30),
        ("struMotion", NET_DVR_MOTION_V30),
        ("struHideAlarm", NET_DVR_HIDEALARM_V30),
        ("dwEnableHide", DWORD),
        ("struShelter", NET_DVR_SHELTER * MAX_SHELTERNUM),
        ("dwShowOsd", DWORD),
        ("wOSDTopLeftX", WORD),
        ("wOSDTopLeftY", WORD),
        ("byOSDType", BYTE),
        ("byDispWeek", BYTE),
        ("byOSDAttrib", BYTE),
        ("byHourOSDType", BYTE),
        ("byFontSize", BYTE),
        ("byOSDColorType", BYTE),
        ("byAlignment", BYTE),
        ("byOSDMilliSecondEnable", BYTE),
        ("struOsdColor", NET_DVR_RGB_COLOR),
        ("dwBoundary", DWORD),
        ("struOsdBkColor", NET_DVR_RGB_COLOR),
        ("byOSDBkColorMode", BYTE),
        ("byUpDownBoundary", BYTE),
        ("byLeftRightBoundary", BYTE),
        ("byAngleEnabled", BYTE),
        ("wTiltAngleTopLeftX", WORD),
        ("wTiltAngleTopLeftY", WORD),
        ("byRes", BYTE * 40),
    ]


@dataclass
class ChannelInfo:
    channel_no: int
    name: str
    online: bool = True
    is_digital: bool = True
    ip_address: str = ""
    display_index: int = 1
    status_known: bool = True
    stream_confirmed: bool = False


@dataclass(frozen=True)
class ChannelMotionState:
    enabled: bool
    display: bool
    sensitivity: int


class NET_DVR_POINT_FRAME(ctypes.Structure):
    _fields_ = [
        ("xTop", ctypes.c_int),
        ("yTop", ctypes.c_int),
        ("xBottom", ctypes.c_int),
        ("yBottom", ctypes.c_int),
        ("bCounter", ctypes.c_int),
    ]


@dataclass
class LoginResult:
    user_id: int
    serial_number: str
    analog_chan_num: int
    analog_start_chan: int
    ip_chan_num: int
    ip_start_chan: int
    channels: list[ChannelInfo]
    name_refresh_due: float = 0.0
    name_refresh_offset: int = 0
    names_pending: bool = False
    device_kind: str = "auto"
    name_backlog: tuple[int, ...] = ()


@dataclass
class RecordSegment:
    file_name: str
    start_time: datetime
    stop_time: datetime
    file_size: int
    file_type: int
    locked: bool


class _CompressionStream(ctypes.Structure):
    _fields_ = [("stream_type", BYTE), ("other_settings", BYTE * 27)]


class _CompressionConfig(ctypes.Structure):
    _fields_ = [
        ("size", DWORD), ("main", _CompressionStream), ("reserved", _CompressionStream),
        ("event", _CompressionStream), ("sub", _CompressionStream),
    ]


class StreamFlags(dict):
    """Optional source dimensions travel with the same per-login encoding query."""
    def __init__(self):
        super().__init__()
        self.sizes = {}
        self.details = {}

    @property
    def ratios(self):
        return {key: size.encoded for key, size in self.sizes.items()}

    def dimensions(self, channel, stream, width, height, codec=None, fps=None, *, fps_scale=1, display=None):
        parts = []
        try:
            width, height = int(width), int(height)
        except (ValueError, TypeError, OverflowError):
            width = height = 0
        if 0 < width <= 32768 and 0 < height <= 32768 and 0.1 <= width / height <= 10:
            self.sizes[channel, stream] = StreamSize(width, height, display_ratio(display))
            parts.append(f"{width}×{height}")
        if isinstance(codec, str) and codec.strip() and codec.isprintable():
            parts.append(codec.strip()[:32])
        try:
            rate = float(fps) / fps_scale
        except (ValueError, TypeError, OverflowError):
            rate = 0
        if 0 < rate <= 1000:
            parts.append(f"{rate:g} fps")
        if parts:
            self.details[channel, stream] = " · ".join(parts)


def stream_key_bytes(value: str, vendor: str = "hikvision") -> bytes:
    if value == "":
        return b""
    if vendor != "hikvision":
        raise ValueError("仅海康设备支持码流解密密钥")
    if isinstance(value, str) and value.isprintable() and value.strip():
        raw = value.encode("utf-8")
        if len(raw) == 16:
            return raw
        if len(value) == 6 and value.isascii() and value.isalnum():
            # Preserve the device code verbatim as a C string. Provide all 16
            # readable bytes even when the SDK copies the entire key field.
            return raw.ljust(16, b"\0")
    raise ValueError("请输入设备页面的 6 位字母或数字密钥，或 16 字节可打印文本")


class StreamKeyError(RuntimeError):
    retryable = False


class HikSDKError(SDKError):
    _download_errors = {
        2: DownloadError.PERMISSION_DENIED,
        7: DownloadError.CONNECTION_FAILED,
        10: DownloadError.RECEIVE_TIMEOUT,
        13: DownloadError.PERMISSION_DENIED,
    }

    def __init__(self, message: str, error_code: int = -1):
        self.error_code = error_code
        self.download_error = self._download_errors.get(error_code, DownloadError.OTHER)
        self.retryable = error_code not in (1, 2, 13, 26, 152, 153)
        detail = ERROR_MESSAGES.get(error_code, "")
        suffix = f"（错误码 {error_code}: {detail}）" if detail else (f"（错误码 {error_code}）" if error_code >= 0 else "")
        super().__init__(f"{message}{suffix}")


def find_sdk_lib_dir() -> Path:
    path = Path(__file__).resolve().parent.parent / "sdk" / "hikvision-6.1.11.40"
    if (path / "HCNetSDK.dll").is_file():
        return path
    raise FileNotFoundError("未找到 sdk/hikvision-6.1.11.40/HCNetSDK.dll")


def is_default_channel_name(name: str, *channel_numbers: int) -> bool:
    compact = "".join(name.lower().split())
    if not compact or any(number > 0 and compact == str(number * 100 + 1) for number in channel_numbers):
        return True
    for prefix in ("通道", "摄像头", "channel", "camera", "ch", "d"):
        if compact.startswith(prefix) and compact[len(prefix):].lstrip("-_").isdigit():
            return True
    return False


def is_suspicious_channel_name(name: str) -> bool:
    """Flag decoded text that contains replacement, control or private-use characters."""
    for char in name:
        code = ord(char)
        if char == "\ufffd" or 0xD800 <= code <= 0xDFFF:
            return True
        if code < 0x20 or 0x7F <= code <= 0x9F:
            return True
        if 0xE000 <= code <= 0xF8FF:
            return True
    return False


def _is_cjk_char(char: str) -> bool:
    code = ord(char)
    return (
        0x3400 <= code <= 0x4DBF
        or 0x4E00 <= code <= 0x9FFF
        or 0xF900 <= code <= 0xFAFF
    )


def _utf8_looks_like_gbk_mojibake(text: str, gb_text: str) -> bool:
    """Detect GBK text that happens to be valid UTF-8 and decodes into Latin/symbol text."""
    if not any(_is_cjk_char(char) for char in gb_text):
        return False
    if any(_is_cjk_char(char) for char in text):
        return False
    if any(("a" <= char <= "z") or ("A" <= char <= "Z") for char in text):
        return False
    codes = [ord(char) for char in text if ord(char) >= 0x80]
    return bool(codes) and all(0x80 <= code <= 0x7FF for code in codes)


def decode_device_text(raw: bytes) -> str:
    """Decode vendor SDK text fields that may be UTF-8 or a legacy Chinese ANSI code page."""
    data = raw.split(b"\x00", 1)[0]
    if not data:
        return ""
    utf8_text = None
    try:
        utf8_text = data.decode("utf-8-sig").strip()
    except UnicodeDecodeError:
        pass
    gbk_text = None
    try:
        gbk_text = data.decode("gb18030").strip()
    except UnicodeDecodeError:
        pass
    if utf8_text is not None:
        if gbk_text is not None and _utf8_looks_like_gbk_mojibake(utf8_text, gbk_text):
            return gbk_text
        return utf8_text
    if gbk_text is not None:
        return gbk_text
    return data.decode("utf-8", errors="replace").strip()


# Backwards-compatible private alias used by the SDK adapters.
_decode_bytes = decode_device_text


class HikSDK:
    """Thread-safe wrapper around Hikvision Win64 HCNetSDK.dll."""

    def __init__(self, sdk_lib_dir: Path | None = None, log_dir: Path | None = None):
        self._sdk_lib_dir = sdk_lib_dir.resolve() if sdk_lib_dir else None
        self.log_dir = log_dir
        self._dll: ctypes.WinDLL | None = None
        self._dll_dirs = ExitStack()
        self.preview_buffer = 0
        self.video_log = None
        self._decoder = None
        self._throw_b = None
        self._initialized = False
        self._preview_sound_shared = False
        self._player = None
        self._player_sound: tuple[int, int] | None = None
        self._lock = threading.Lock()
        self._monitor = PreviewMonitor()
        self._login_hosts = {}
        self._legacy_search = set()
        self._charsets: dict[int, int] = {}
        self._preview_errors = PreviewErrors()
        self._warm_modules = []
        self._frame_counter = None
        callback_type = ctypes.WINFUNCTYPE(None, LONG, DWORD, ctypes.c_void_p, DWORD, ctypes.c_void_p)
        self._preview_callback = callback_type(self._on_preview_data)
        self._playback_lock = threading.Lock()
        self._playback_sessions: dict[int, tuple[int, bool]] = {}
        self._overlay_retries: dict[int, int] = {}
        self._exception_callback = _EXCEPTION_CALLBACK(self._on_exception)

    @property
    def sdk_lib_dir(self) -> Path:
        if self._sdk_lib_dir is None:
            self._sdk_lib_dir = find_sdk_lib_dir().resolve()
        return self._sdk_lib_dir

    @property
    def is_initialized(self) -> bool:
        return self._initialized

    def init(self) -> None:
        with self._lock:
            if self._initialized:
                return
            with ExitStack() as dirs:
                dirs.enter_context(os.add_dll_directory(str(self.sdk_lib_dir)))
                com_dir = self.sdk_lib_dir / "HCNetSDKCom"
                if com_dir.is_dir():
                    dirs.enter_context(os.add_dll_directory(str(com_dir)))
                dll = ctypes.WinDLL(str(self.sdk_lib_dir / "HCNetSDK.dll"))
                self._bind_signatures(dll)
                self._configure_sdk_paths(dll)
                if not dll.NET_DVR_Init():
                    raise HikSDKError("海康 SDK 初始化失败", int(dll.NET_DVR_GetLastError()))
                try:
                    dll.NET_DVR_SetConnectTime(3500, 1)
                    dll.NET_DVR_SetReconnect(10000, 1)
                    dll.NET_DVR_SetExceptionCallBack_V30(0, None, self._exception_callback, None)
                    dll.NET_DVR_SetAudioMode(AUDIO_MODE_EXCLUSIVE)
                    self._preview_sound_shared = False
                    if self.log_dir is not None:
                        self._enable_file_logging(dll, self.log_dir)
                except Exception:
                    dll.NET_DVR_Cleanup()
                    raise
                self._dll_dirs = dirs.pop_all()
                self._dll = dll
                self._initialized = True
                if self.video_log:
                    self.video_log("INFO", f"海康 SDK {self.sdk_version_text()} · {self.sdk_lib_dir}")

    @staticmethod
    def _enable_file_logging(dll: ctypes.WinDLL, directory: Path) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        if not dll.NET_DVR_SetLogToFile(1, os.path.join(str(directory), "").encode("mbcs"), 0):
            raise HikSDKError("配置 SDK 日志失败", int(dll.NET_DVR_GetLastError()))

    def set_log_directory(self, directory: Path) -> None:
        with self._lock:
            if self._initialized:
                self._enable_file_logging(self._dll, directory)
            self.log_dir = directory

    def cleanup(self) -> None:
        with self._lock:
            if self._dll is not None and self._initialized:
                try:
                    self._dll.NET_DVR_Cleanup()
                finally:
                    self._initialized = False
                    self._dll = self._decoder = self._throw_b = self._player = self._player_sound = None
                    self._warm_modules.clear()
                    self._dll_dirs.close()
                    self._frame_counter = None
                    self._monitor.streams.clear()
                    self._legacy_search.clear()
                    self._login_hosts.clear()
                    self._charsets.clear()
                    with self._playback_lock:
                        self._playback_sessions.clear()
                        self._overlay_retries.clear()

    def _configure_sdk_paths(self, dll: ctypes.WinDLL) -> None:
        path_cfg = NET_DVR_LOCAL_SDK_PATH()
        path_cfg.sPath = str(self.sdk_lib_dir).encode("mbcs", errors="replace")[: NET_SDK_MAX_FILE_PATH - 1]
        dll.NET_DVR_SetSDKInitCfg(NET_SDK_INIT_CFG_SDK_PATH, ctypes.byref(path_cfg))

        for cfg_type, pattern in (
            (NET_SDK_INIT_CFG_LIBEAY_PATH, "libcrypto*.dll"),
            (NET_SDK_INIT_CFG_SSLEAY_PATH, "libssl*.dll"),
        ):
            matches = sorted(self.sdk_lib_dir.glob(pattern))
            if matches:
                cfg = NET_DVR_LOCAL_SDK_PATH()
                cfg.sPath = str(matches[0]).encode("mbcs", errors="replace")[: NET_SDK_MAX_FILE_PATH - 1]
                dll.NET_DVR_SetSDKInitCfg(cfg_type, ctypes.byref(cfg))

    @staticmethod
    def _bind_signatures(dll: ctypes.WinDLL) -> None:
        dll.NET_DVR_SetSDKInitCfg.argtypes = [ctypes.c_int32, ctypes.c_void_p]
        dll.NET_DVR_SetSDKInitCfg.restype = BOOL

        dll.NET_DVR_Init.argtypes = []
        dll.NET_DVR_Init.restype = BOOL

        dll.NET_DVR_Cleanup.argtypes = []
        dll.NET_DVR_Cleanup.restype = BOOL

        dll.NET_DVR_GetSDKVersion.argtypes = []
        dll.NET_DVR_GetSDKVersion.restype = DWORD
        dll.NET_DVR_GetSDKBuildVersion.argtypes = []
        dll.NET_DVR_GetSDKBuildVersion.restype = DWORD

        dll.NET_DVR_GetLastError.argtypes = []
        dll.NET_DVR_GetLastError.restype = DWORD

        dll.NET_DVR_SetConnectTime.argtypes = [DWORD, DWORD]
        dll.NET_DVR_SetConnectTime.restype = BOOL

        dll.NET_DVR_SetReconnect.argtypes = [DWORD, BOOL]
        dll.NET_DVR_SetReconnect.restype = BOOL
        dll.NET_DVR_SetExceptionCallBack_V30.argtypes = [DWORD, HWND, _EXCEPTION_CALLBACK, ctypes.c_void_p]
        dll.NET_DVR_SetExceptionCallBack_V30.restype = BOOL

        dll.NET_DVR_SetLogToFile.argtypes = [DWORD, ctypes.c_char_p, BOOL]
        dll.NET_DVR_SetLogToFile.restype = BOOL

        dll.NET_DVR_Login_V40.argtypes = [
            ctypes.POINTER(NET_DVR_USER_LOGIN_INFO),
            ctypes.POINTER(NET_DVR_DEVICEINFO_V40),
        ]
        dll.NET_DVR_Login_V40.restype = LONG

        dll.NET_DVR_Logout.argtypes = [LONG]
        dll.NET_DVR_Logout.restype = BOOL
        if hasattr(dll, "NET_DVR_SetSDKSecretKey"):
            dll.NET_DVR_SetSDKSecretKey.argtypes = [LONG, ctypes.c_char_p]
            dll.NET_DVR_SetSDKSecretKey.restype = BOOL

        dll.NET_DVR_RenderPrivateData.argtypes = [LONG, ctypes.c_int, BOOL]
        dll.NET_DVR_RenderPrivateData.restype = BOOL
        dll.NET_DVR_GetDVRConfig.argtypes = [
            LONG,
            DWORD,
            LONG,
            ctypes.c_void_p,
            DWORD,
            ctypes.POINTER(DWORD),
        ]
        dll.NET_DVR_GetDVRConfig.restype = BOOL

        dll.NET_DVR_SetDVRConfig.argtypes = [LONG, DWORD, LONG, ctypes.c_void_p, DWORD]
        dll.NET_DVR_SetDVRConfig.restype = BOOL

        dll.NET_DVR_STDXMLConfig.argtypes = [
            LONG,
            ctypes.POINTER(NET_DVR_XML_CONFIG_INPUT),
            ctypes.POINTER(NET_DVR_XML_CONFIG_OUTPUT),
        ]
        dll.NET_DVR_STDXMLConfig.restype = BOOL

        dll.NET_DVR_RealPlay_V40.argtypes = [
            LONG,
            ctypes.POINTER(NET_DVR_PREVIEWINFO),
            ctypes.c_void_p,
            ctypes.c_void_p,
        ]
        dll.NET_DVR_RealPlay_V40.restype = LONG

        dll.NET_DVR_SetAudioMode.argtypes = [DWORD]
        dll.NET_DVR_SetAudioMode.restype = BOOL
        dll.NET_DVR_GetRealPlayerIndex.argtypes = [LONG]
        dll.NET_DVR_GetRealPlayerIndex.restype = LONG
        if hasattr(dll, "NET_DVR_GetPlayBackPlayerIndex"):
            dll.NET_DVR_GetPlayBackPlayerIndex.argtypes = [LONG]
            dll.NET_DVR_GetPlayBackPlayerIndex.restype = LONG
        dll.NET_DVR_OpenSound.argtypes = [LONG]
        dll.NET_DVR_OpenSound.restype = BOOL
        dll.NET_DVR_CloseSound.argtypes = []
        dll.NET_DVR_CloseSound.restype = BOOL
        dll.NET_DVR_OpenSoundShare.argtypes = [LONG]
        dll.NET_DVR_OpenSoundShare.restype = BOOL
        dll.NET_DVR_CloseSoundShare.argtypes = [LONG]
        dll.NET_DVR_CloseSoundShare.restype = BOOL
        dll.NET_DVR_GetDeviceAbility.argtypes = [LONG, DWORD, ctypes.c_void_p, DWORD, ctypes.c_void_p, DWORD]
        dll.NET_DVR_GetDeviceAbility.restype = BOOL
        dll.NET_DVR_PTZControlWithSpeed_Other.argtypes = [LONG, LONG, DWORD, DWORD, DWORD]
        dll.NET_DVR_PTZControlWithSpeed_Other.restype = BOOL
        dll.NET_DVR_PTZSelZoomIn_EX.argtypes = [LONG, LONG, ctypes.POINTER(NET_DVR_POINT_FRAME)]
        dll.NET_DVR_PTZSelZoomIn_EX.restype = BOOL

        dll.NET_DVR_StopRealPlay.argtypes = [LONG]
        dll.NET_DVR_StopRealPlay.restype = BOOL

        dll.NET_DVR_CapturePicture.argtypes = [LONG, ctypes.c_char_p]
        dll.NET_DVR_CapturePicture.restype = BOOL

        dll.NET_DVR_CapturePictureBlock.argtypes = [LONG, ctypes.c_char_p, DWORD]
        dll.NET_DVR_CapturePictureBlock.restype = BOOL

        for version, condition, result in ((40, NET_DVR_FILECOND_V40, NET_DVR_FINDDATA_V40),
                                            (30, NET_DVR_FILECOND, NET_DVR_FINDDATA_V30)):
            for name, structure in (("FindFile", condition), ("FindNextFile", result)):
                method = getattr(dll, f"NET_DVR_{name}_V{version}", None)
                if method is not None:
                    method.argtypes = [LONG, ctypes.POINTER(structure)]
                    method.restype = LONG

        dll.NET_DVR_FindClose_V30.argtypes = [LONG]
        dll.NET_DVR_FindClose_V30.restype = BOOL

        dll.NET_DVR_PlayBackByTime_V40.argtypes = [LONG, ctypes.POINTER(NET_DVR_VOD_PARA)]
        dll.NET_DVR_PlayBackByTime_V40.restype = LONG

        dll.NET_DVR_PlayBackControl_V40.argtypes = [
            LONG,
            DWORD,
            ctypes.c_void_p,
            DWORD,
            ctypes.c_void_p,
            ctypes.POINTER(DWORD),
        ]
        dll.NET_DVR_PlayBackControl_V40.restype = BOOL

        dll.NET_DVR_StopPlayBack.argtypes = [LONG]
        dll.NET_DVR_StopPlayBack.restype = BOOL

        dll.NET_DVR_GetPlayBackOsdTime.argtypes = [LONG, ctypes.POINTER(NET_DVR_TIME)]
        dll.NET_DVR_GetPlayBackOsdTime.restype = BOOL

        dll.NET_DVR_GetPlayBackPos.argtypes = [LONG]
        dll.NET_DVR_GetPlayBackPos.restype = LONG

        dll.NET_DVR_PlayBackCaptureFile.argtypes = [LONG, ctypes.c_char_p]
        dll.NET_DVR_PlayBackCaptureFile.restype = BOOL

        dll.NET_DVR_GetFileByTime_V40.argtypes = [
            LONG,
            ctypes.c_char_p,
            ctypes.POINTER(NET_DVR_PLAYCOND),
        ]
        dll.NET_DVR_GetFileByTime_V40.restype = LONG

        dll.NET_DVR_GetDownloadPos.argtypes = [LONG]
        dll.NET_DVR_GetDownloadPos.restype = LONG

        dll.NET_DVR_StopGetFile.argtypes = [LONG]
        dll.NET_DVR_StopGetFile.restype = BOOL

    def _require_dll(self) -> ctypes.WinDLL:
        if not self._initialized or self._dll is None:
            self.init()
        assert self._dll is not None
        return self._dll

    def warm_preview(self):
        self.init()
        # Load only the two local preview modules. No login, decoder port or live stream.
        for relative in ("PlayCtrl.dll", "HCNetSDKCom/HCPreview.dll"):
            self._warm_modules.append(ctypes.WinDLL(str(self.sdk_lib_dir / relative)))

    def get_last_error(self) -> int:
        if self._dll is None:
            return -1
        return int(self._dll.NET_DVR_GetLastError())

    def sdk_version_text(self) -> str:
        dll = self._require_dll()
        ver = int(dll.NET_DVR_GetSDKBuildVersion())
        major = (ver >> 24) & 0xFF
        minor = (ver >> 16) & 0xFF
        rev = (ver >> 8) & 0xFF
        build = ver & 0xFF
        return f"V{major}.{minor}.{rev}.{build}"

    def login(self, host: str, port: int, username: str, password: str, *, stream_key: str = "") -> LoginResult:
        try:
            key = stream_key_bytes(stream_key)
        except ValueError as exc:
            raise StreamKeyError(str(exc)) from exc
        dll = self._require_dll()
        login_info = NET_DVR_USER_LOGIN_INFO()
        login_info.sDeviceAddress = host.strip().encode("utf-8")[: NET_DVR_DEV_ADDRESS_MAX_LEN - 1]
        login_info.wPort = int(port)
        login_info.sUserName = username.encode("utf-8")[: NET_DVR_LOGIN_USERNAME_MAX_LEN - 1]
        login_info.sPassword = password.encode("utf-8")[: NET_DVR_LOGIN_PASSWD_MAX_LEN - 1]
        login_info.bUseAsynLogin = 0
        login_info.byLoginMode = 0  # Private protocol

        dev_info = NET_DVR_DEVICEINFO_V40()
        user_id = int(dll.NET_DVR_Login_V40(ctypes.byref(login_info), ctypes.byref(dev_info)))
        if user_id < 0:
            err = int(dll.NET_DVR_GetLastError())
            raise HikSDKError(f"登录 {host}:{port} 失败", err)

        self._login_hosts[user_id] = host.strip().lower()
        self._charsets[user_id] = int(dev_info.byCharEncodeType)
        v30 = dev_info.struDeviceV30
        serial = _decode_bytes(bytes(v30.sSerialNumber))
        analog_num = int(v30.byChanNum)
        analog_start = int(v30.byStartChan) or 1
        ip_num = int(v30.byIPChanNum) + (int(v30.byHighDChanNum) << 8)
        ip_start = int(v30.byStartDChan) or 33

        try:
            if key:
                setter = getattr(dll, "NET_DVR_SetSDKSecretKey", None)
                if setter is None:
                    raise StreamKeyError("当前海康 SDK 不支持设置码流密钥，请检查 SDK 版本")
                if not setter(user_id, key):
                    code = int(dll.NET_DVR_GetLastError())
                    raise StreamKeyError(f"设置码流密钥失败（SDK 错误码 {code}），请核对密钥和设备支持情况")
            channels = self.enumerate_channels(user_id, analog_num, analog_start, ip_num, ip_start, retry_names=False)
        except Exception:
            self.logout(user_id)
            raise
        return LoginResult(
            user_id=user_id,
            serial_number=serial,
            analog_chan_num=analog_num,
            analog_start_chan=analog_start,
            ip_chan_num=ip_num,
            ip_start_chan=ip_start,
            channels=channels, names_pending=True,
            device_kind="camera" if int(v30.wDevType or v30.byDVRType) in CAMERA_TYPES
            or (not v30.wDevType and not v30.byDVRType and analog_num == 1 and not ip_num) else "recorder",
        )

    def logout(self, user_id: int) -> None:
        if user_id < 0 or self._dll is None:
            return
        owned = self._monitor.owned(user_id)
        if not self._dll.NET_DVR_Logout(int(user_id)):
            raise HikSDKError("注销设备失败", int(self._dll.NET_DVR_GetLastError()))
        self._legacy_search.discard(user_id)
        self._login_hosts.pop(user_id, None)
        self._charsets.pop(user_id, None)
        with self._playback_lock:
            for handle, (owner, _) in tuple(self._playback_sessions.items()):
                if owner == user_id:
                    self._playback_sessions.pop(handle)
                    self._overlay_retries.pop(handle, None)
        for stream, state in owned:
            self._monitor.release(stream, state)

    @staticmethod
    def _parse_isapi_xml(raw: bytes) -> ET.Element | None:
        """Parse ISAPI XML from bytes so the document encoding declaration is honored."""
        data = raw.rstrip(b"\x00")
        if not data:
            return None
        try:
            return ET.fromstring(data)
        except (ET.ParseError, ValueError):
            pass
        for encoding in ("gb18030", "utf-8"):
            try:
                text = data.decode(encoding)
            except UnicodeDecodeError:
                continue
            try:
                return ET.fromstring(text)
            except (ET.ParseError, ValueError):
                continue
        return None

    def _get_isapi_xml(self, user_id: int, request: str) -> ET.Element | None:
        dll = self._require_dll()
        url_bytes = request.encode("utf-8")
        url_buf = ctypes.create_string_buffer(url_bytes, len(url_bytes))
        out_buf = ctypes.create_string_buffer(512 * 1024)
        status_buf = ctypes.create_string_buffer(4096)

        inp = NET_DVR_XML_CONFIG_INPUT()
        inp.dwSize = ctypes.sizeof(NET_DVR_XML_CONFIG_INPUT)
        inp.lpRequestUrl = ctypes.addressof(url_buf)
        inp.dwRequestUrlLen = len(url_bytes)
        inp.dwRecvTimeOut = 3000
        outp = NET_DVR_XML_CONFIG_OUTPUT()
        outp.dwSize = ctypes.sizeof(NET_DVR_XML_CONFIG_OUTPUT)
        outp.lpOutBuffer = ctypes.addressof(out_buf)
        outp.dwOutBufferSize = ctypes.sizeof(out_buf)
        outp.lpStatusBuffer = ctypes.addressof(status_buf)
        outp.dwStatusSize = ctypes.sizeof(status_buf)

        if not dll.NET_DVR_STDXMLConfig(int(user_id), ctypes.byref(inp), ctypes.byref(outp)):
            return None
        size = int(outp.dwReturnedXMLSize)
        if not 0 < size <= len(out_buf):
            return None
        return self._parse_isapi_xml(bytes(out_buf[:size]))

    def query_substreams(self, user_id, channels):
        root = self._get_isapi_xml(user_id, "GET /ISAPI/Streaming/channels")
        if root is None:
            return {}
        # Missing channels are inconclusive on NVRs with partial ISAPI support.
        mapping = {ch.display_index: ch.channel_no for ch in channels}
        result = StreamFlags()
        for node in root.findall(".//{*}StreamingChannel"):
            identifier = node.findtext("{*}id", "").strip()
            if not identifier.isdecimal() or len(identifier) > 9:
                continue
            index, stream = divmod(int(identifier), 100)
            if index not in mapping or stream not in (1, 2):
                continue
            result.dimensions(mapping[index], stream - 1, node.findtext("{*}Video/{*}videoResolutionWidth"),
                              node.findtext("{*}Video/{*}videoResolutionHeight"),
                              node.findtext("{*}Video/{*}videoCodecType"),
                              node.findtext("{*}Video/{*}maxFrameRate"), fps_scale=100,
                              display=node.findtext("{*}Video/{*}displayAspectRatio"))
            if stream != 2:
                continue
            flag = node.findtext("{*}Video/{*}enabled", node.findtext("{*}enabled", "")).strip().lower()
            if flag in ("true", "false", "0", "1"):
                result[mapping[index]] = flag in ("true", "1")
        return result

    def _query_isapi_channel_names(
        self, user_id: int, expected: frozenset[int] | None = None,
    ) -> dict[int, str]:
        """Fetch channel names via ISAPI over SDK tunnel (1-based channel index)."""
        if expected is not None and not expected:
            return {}
        names: dict[int, str] = {}
        queries = [
            ("GET /ISAPI/ContentMgmt/InputProxy/channels", ("InputProxyChannel",), ("name",), False),
            ("GET /ISAPI/System/Video/inputs/channels", ("VideoInputChannel",), ("name",), False),
            ("GET /ISAPI/Streaming/channels", ("StreamingChannel",), ("channelName", "name"), True),
        ]
        for req_url, tags, name_tags, is_stream in queries:
            root = self._get_isapi_xml(user_id, req_url)
            if root is None:
                continue

            for elem in root.iter():
                tag = elem.tag.split("}")[-1]
                if tag in tags:
                    cid_text = ""
                    candidates = {}
                    for child in elem:
                        ctag = child.tag.split("}")[-1]
                        if ctag == "id" and child.text:
                            cid_text = child.text.strip()
                        elif ctag in name_tags and child.text:
                            candidates[ctag] = child.text.strip()
                    if cid_text.isdigit():
                        cid = int(cid_text)
                        if is_stream:
                            # StreamingChannel IDs are e.g. 101 (ch 1 main), 201 (ch 2 main), 1001 (ch 10 main)
                            if cid >= 100 and cid % 100 == 1:
                                cid = cid // 100
                            else:
                                continue
                        for name_tag in name_tags:
                            name = candidates.get(name_tag, "")
                            if not is_default_channel_name(name, cid):
                                names.setdefault(cid, name)
                                break
            if expected is not None and expected <= names.keys():
                # Once every channel has a custom name, slower fallbacks add nothing.
                break
        return names

    def _read_piccfg_v30(self, user_id: int, channel_no: int, *, for_write=False) -> NET_DVR_PICCFG_V30:
        dll = self._require_dll()
        cfg = NET_DVR_PICCFG_V30()
        cfg.dwSize = ctypes.sizeof(NET_DVR_PICCFG_V30)
        returned = DWORD(0)
        if not dll.NET_DVR_GetDVRConfig(
            int(user_id),
            NET_DVR_GET_PICCFG_V30,
            int(channel_no),
            ctypes.byref(cfg),
            ctypes.sizeof(cfg),
            ctypes.byref(returned),
        ):
            raise HikSDKError("读取通道图像参数失败", int(dll.NET_DVR_GetLastError()))
        if for_write and returned.value != ctypes.sizeof(cfg):
            raise HikSDKError("设备返回的图像配置不完整，已停止修改。")
        return cfg

    def _write_piccfg_v30(self, user_id, channel_no, cfg):
        dll = self._require_dll()
        cfg.dwSize = ctypes.sizeof(cfg)
        if not dll.NET_DVR_SetDVRConfig(
            int(user_id),
            NET_DVR_SET_PICCFG_V30,
            int(channel_no),
            ctypes.byref(cfg),
            ctypes.sizeof(cfg),
        ):
            raise HikSDKError("保存通道图像参数失败", int(dll.NET_DVR_GetLastError()))

    def set_channel_name(self, user_id: int, channel_no: int, name: str) -> None:
        if channel_no < 1 or not name.strip() or is_suspicious_channel_name(name):
            raise ValueError("通道号或名称无效。")
        cfg = self._read_piccfg_v30(user_id, channel_no, for_write=True)
        charset = self._charsets.get(user_id, 0)
        encoding = {1: "gb2312", 2: "gbk", 3: "big5", 4: "shift_jis", 5: "euc_kr", 6: "utf-8"}.get(charset, "ascii")
        if not charset:
            old = bytes(cfg.sChanName).split(b"\0", 1)[0]
            encoding = "utf-8" if not old.isascii() and decode_device_text(old).encode() == old else "gbk"
        try:
            raw = name.encode(encoding)
        except UnicodeEncodeError as exc:
            raise ValueError(f"设备编码 {encoding} 无法表示该名称，请更换字符。") from exc
        if len(raw) > NAME_LEN:
            raise ValueError(f"海康通道名称按 {encoding} 编码后不能超过 {NAME_LEN} 字节。")
        cfg.sChanName[:] = raw.ljust(NAME_LEN, b"\0")
        self._write_piccfg_v30(user_id, channel_no, cfg)
        check = self._read_piccfg_v30(user_id, channel_no)
        if bytes(check.sChanName).split(b"\0", 1)[0] != raw:
            raise HikSDKError("设备回读的通道名称不一致，请检查设备设置。")

    def _get_piccfg_channel_name(self, user_id: int, channel_no: int) -> str:
        """Query OSD channel name via NET_DVR_GET_PICCFG_V30 as reliable fallback."""
        try:
            cfg = self._read_piccfg_v30(user_id, channel_no)
        except HikSDKError:
            return ""
        return _decode_bytes(bytes(cfg.sChanName))

    def get_channel_motion(self, user_id: int, channel_no: int) -> ChannelMotionState:
        """Read the per-channel motion enable flags and sensitivity."""
        cfg = self._read_piccfg_v30(user_id, channel_no)
        motion = cfg.struMotion
        return ChannelMotionState(
            enabled=bool(motion.byEnableHandleMotion),
            display=bool(motion.byEnableDisplay),
            sensitivity=int(motion.byMotionSensitive),
        )

    def set_channel_motion(
        self, user_id: int, channel_no: int, *, enable_motion: bool, enable_display: bool,
    ) -> ChannelMotionState:
        """Write only the motion flags back to PICCFG_V30, preserving all other settings."""
        cfg = self._read_piccfg_v30(user_id, channel_no)
        cfg.struMotion.byEnableHandleMotion = 1 if enable_motion else 0
        cfg.struMotion.byEnableDisplay = 1 if enable_display else 0
        self._write_piccfg_v30(user_id, channel_no, cfg)
        state = self.get_channel_motion(user_id, channel_no)
        if state.enabled != enable_motion or state.display != enable_display:
            raise HikSDKError("设备未确认移动侦测配置，请重试。", -1)
        return state

    def _resolve_channel_name(
        self,
        user_id: int,
        ch_no: int,
        display_idx: int,
        isapi_names: dict[int, str],
        fallback: str,
        *,
        read_picture_config: bool,
    ) -> str:
        isapi_name = isapi_names.get(display_idx) or isapi_names.get(ch_no) or ""
        unreadable = ""
        if isapi_name and not is_default_channel_name(isapi_name, display_idx, ch_no):
            if not is_suspicious_channel_name(isapi_name):
                return isapi_name
            unreadable = isapi_name
        pic_name = self._get_piccfg_channel_name(user_id, ch_no) if read_picture_config else ""
        if pic_name and not is_default_channel_name(pic_name, display_idx, ch_no):
            if not is_suspicious_channel_name(pic_name):
                return pic_name
            unreadable = unreadable or pic_name
        # Keep an unreadable name for diagnostics; the session layer replaces it and retries later.
        return unreadable or fallback

    @staticmethod
    def _digital_states(dll, user_id):
        state = NET_DVR_DIGITAL_CHANNEL_STATE()
        state.dwSize = ctypes.sizeof(state)
        returned = DWORD()
        try:
            ok = dll.NET_DVR_GetDVRConfig(user_id, NET_DVR_GET_DIGITAL_CHANNEL_STATE, 0,
                                           ctypes.byref(state), state.dwSize, ctypes.byref(returned))
        except OSError:
            return b""
        if not ok:
            return b""
        # Zero, unrecognised and transient states are not evidence of an outage.
        return bytes(state.byDigitalChanState) + bytes(state.byDigitalChanStateEx)

    @staticmethod
    def _digital_status(states, index, online, known):
        code = states[index] if index < len(states) else 0
        if code == 1 or 3 <= code <= 19 or code == 24:
            return code == 1, True
        if code in (2, 20):  # connecting / PoE detection in progress
            return online, False
        return online, known

    def enumerate_channels(
        self,
        user_id: int,
        analog_num: int,
        analog_start: int,
        ip_num: int,
        ip_start: int,
        *,
        previous: list[ChannelInfo] | None = None,
        retry_names: bool = True,
        retry_picture_names: frozenset[int] = frozenset(),
    ) -> list[ChannelInfo]:
        dll = self._require_dll()
        # Cap newly inferred capacity only. Keep larger counts explicitly
        # advertised by the login structure on existing installations.
        reported = ip_num
        old = [ch for ch in previous or () if ch.is_digital]
        if old:
            ip_num = max(ip_num, max(ch.display_index for ch in old))
            ip_start = old[0].channel_no - old[0].display_index + 1
        expected_names = frozenset(range(1, max(analog_num, ip_num) + 1))
        isapi_names = None
        known_names = {channel.channel_no: channel.name for channel in previous or []}

        def channel_name(ch_no: int, display_idx: int, fallback: str) -> str:
            nonlocal isapi_names
            name = known_names.get(ch_no, "")
            if (
                name
                and not is_default_channel_name(name, display_idx, ch_no)
                and not is_suspicious_channel_name(name)
            ):
                return name
            if not retry_names:
                return fallback
            if isapi_names is None:
                isapi_names = self._query_isapi_channel_names(user_id, expected_names)
            return self._resolve_channel_name(
                user_id, ch_no, display_idx, isapi_names, fallback,
                read_picture_config=ch_no not in known_names or ch_no in retry_picture_names,
            )

        channels: list[ChannelInfo] = []

        if ip_num > 0 or not analog_num:
            width = MAX_CHANNUM_V30
            group_count = max(1, (ip_num + width - 1) // width)
            states = b""
            group_no = -1
            while group_no + 1 < group_count:
                group_no += 1
                first = group_no * width
                ip_cfg = NET_DVR_IPPARACFG_V40()
                ip_cfg.dwSize = ctypes.sizeof(ip_cfg)
                returned = DWORD()
                ok = dll.NET_DVR_GetDVRConfig(
                    int(user_id), NET_DVR_GET_IPPARACFG_V40, group_no,
                    ctypes.byref(ip_cfg), ctypes.sizeof(ip_cfg), ctypes.byref(returned),
                )
                valid = ok and (0 < ip_cfg.dwDChanNum <= MAX_DISCOVERED_IP_CHANNELS
                                or 0 < ip_cfg.dwStartDChan <= 65535 or any(bytes(ip_cfg.struStreamMode)))
                if group_no == 0:
                    if ok:
                        if 0 < ip_cfg.dwDChanNum <= MAX_DISCOVERED_IP_CHANNELS:
                            reported = max(reported, ip_cfg.dwDChanNum)
                            ip_num = max(ip_num, reported)
                        if 0 < ip_cfg.dwGroupNum <= MAX_DISCOVERED_IP_CHANNELS // width:
                            group_count = max(group_count, ip_cfg.dwGroupNum)
                        group_count = max(group_count, (ip_num + width - 1) // width)
                        base = ip_cfg.dwStartDChan
                        if 0 < base <= 65535 and (not analog_num or base >= analog_start + analog_num):
                            if old and ip_start != base:
                                # Do not carry names or grants over by display index.
                                old = []
                                known_names = {ch.channel_no: ch.name for ch in previous if not ch.is_digital}
                            ip_start = base
                    if not ip_num and group_count == 1 and not (valid and any(bytes(ip_cfg.struStreamMode))):
                        return [ChannelInfo(analog_start, channel_name(analog_start, 1, "摄像头1"),
                                            is_digital=False, status_known=False)]
                    if group_count > 1 or not valid:
                        states = self._digital_states(dll, user_id)
                    # Group count alone is a capacity hint, not proof of populated slots.
                    capacity = group_count * width if group_count > (reported + width - 1) // width else ip_num
                    expected_names = frozenset(range(1, max(analog_num, capacity) + 1))
                if not valid:
                    trace("海康通道分组不可用", native=user_id, group=group_no, groups=group_count)
                    if group_no == 0:
                        analog = [ch for ch in previous or () if not ch.is_digital]
                        channels.extend(analog or [
                            ChannelInfo(analog_start + i, f"通道{i+1}", is_digital=False,
                                        status_known=False, display_index=i+1)
                            for i in range(min(analog_num, width))])
                    if previous is not None:
                        channels.extend(replace(ch, name=channel_name(ch.channel_no, ch.display_index,
                                                                      f"通道{ch.display_index}"))
                                        for ch in old if first < ch.display_index <= first + width)
                    else:
                        for idx in range(first, min(first + width, ip_num)):
                            name = channel_name(ip_start + idx, idx + 1, f"通道{idx+1}")
                            online, known = self._digital_status(states, idx, True, False)
                            channels.append(ChannelInfo(ip_start + idx, name, online=online,
                                                        status_known=known, display_index=idx+1))
                    continue

                if group_no == 0:
                    for i in range(min(analog_num, MAX_CHANNUM_V30)):
                        ch_no = analog_start + i
                        enabled = bool(ip_cfg.byAnalogChanEnable[i])
                        display_idx = i + 1
                        cname = channel_name(ch_no, display_idx, f"通道{display_idx}")
                        channels.append(
                            ChannelInfo(
                                channel_no=ch_no,
                                name=cname,
                                online=enabled,
                                is_digital=False,
                                display_index=display_idx,
                            )
                        )

                # Some firmwares repeat the global start, others report the page start.
                # Derive all SDK numbers from page zero. Never shift the next page twice.
                count_in_group = min(width, capacity - first)
                for i in range(count_in_group):
                    idx = first + i
                    ch_no = ip_start + idx
                    sm = ip_cfg.struStreamMode[i]
                    mode = int(sm.byGetStreamType)
                    online = False
                    dev_ip = ""

                    if mode == 0:
                        cinfo = sm.uGetStream.struChanInfo
                        ip_id = int(cinfo.byIPID) + (int(cinfo.byIPIDHigh) << 8)
                        # Only an unbound, disabled input is an empty slot. An
                        # assigned but disconnected camera stays visible.
                        if ip_id == 0 and not cinfo.byEnable:
                            continue
                        online = bool(cinfo.byEnable)
                        if 0 < ip_id <= MAX_IP_DEVICE_V40:
                            dev_ip = _decode_bytes(bytes(ip_cfg.struIPDevInfo[ip_id - 1].struIP.sIpV4))
                    elif mode == 6:
                        cinfo40 = sm.uGetStream.struIPChan
                        ip_id = int(cinfo40.wIPID)
                        if ip_id == 0 and not cinfo40.byEnable:
                            continue
                        online = bool(cinfo40.byEnable)
                        if 0 < ip_id <= MAX_IP_DEVICE_V40:
                            dev_ip = _decode_bytes(bytes(ip_cfg.struIPDevInfo[ip_id - 1].struIP.sIpV4))
                    else:
                        online = True

                    known = mode in (0, 6)
                    online, known = self._digital_status(states, idx, online, known)
                    display_idx = idx + 1
                    cname = channel_name(ch_no, display_idx, f"通道{display_idx}")
                    channels.append(
                        ChannelInfo(
                            channel_no=ch_no,
                            name=cname,
                            online=online,
                            status_known=known,
                            is_digital=True,
                            ip_address=dev_ip,
                            display_index=display_idx,
                        )
                    )

        else:
            for i in range(max(1, analog_num)):
                ch_no = analog_start + i
                display_idx = i + 1
                cname = channel_name(ch_no, display_idx, f"摄像头{display_idx}")
                channels.append(
                    ChannelInfo(
                        channel_no=ch_no,
                        name=cname,
                        online=True,
                        is_digital=False,
                        display_index=display_idx,
                    )
                )

        return channels

    def get_device_time(self, user_id: int) -> datetime:
        dll = self._require_dll()
        clock, returned = NET_DVR_TIME(), DWORD()
        if not dll.NET_DVR_GetDVRConfig(
            user_id, NET_DVR_GET_TIMECFG, -1, ctypes.byref(clock), ctypes.sizeof(clock), ctypes.byref(returned),
        ):
            raise HikSDKError("读取设备时间失败", int(dll.NET_DVR_GetLastError()))
        try:
            return datetime(clock.dwYear, clock.dwMonth, clock.dwDay, clock.dwHour, clock.dwMinute, clock.dwSecond)
        except ValueError as exc:
            raise HikSDKError("设备返回的日期或时间无效") from exc

    def set_device_time(self, user_id: int, local_time: datetime) -> None:
        dll = self._require_dll()
        clock = NET_DVR_TIME.from_datetime(local_time)
        if not dll.NET_DVR_SetDVRConfig(
            user_id, NET_DVR_SET_TIMECFG, -1, ctypes.byref(clock), ctypes.sizeof(clock),
        ):
            raise HikSDKError("设置设备时间失败", int(dll.NET_DVR_GetLastError()))

    def refresh_channels(self, user_id: int, login: LoginResult) -> list[ChannelInfo]:
        # Release the metadata lane between batches; never repeat ISAPI for each batch.
        if login.name_backlog:
            batch = set(login.name_backlog[:8])
            result = [
                replace(ch, name=self._resolve_channel_name(
                    user_id, ch.channel_no, ch.display_index, {}, ch.name, read_picture_config=True
                )) if ch.channel_no in batch else ch for ch in login.channels
            ]
            login.name_backlog = login.name_backlog[8:]
            return result
        dll = self._require_dll()
        clock, returned = NET_DVR_TIME(), DWORD()
        if not dll.NET_DVR_GetDVRConfig(
            user_id, NET_DVR_GET_TIMECFG, -1, ctypes.byref(clock), ctypes.sizeof(clock), ctypes.byref(returned),
        ):
            error = int(dll.NET_DVR_GetLastError())
            # Older devices and viewer accounts can reject time queries even while connected.
            if error in (7, 8, 9, 10, 14, 47, 73, 154):
                raise HikSDKError("录像机连接检查失败", error)
        pending = [
            channel.channel_no for channel in login.channels
            if is_default_channel_name(channel.name, channel.display_index, channel.channel_no)
            or is_suspicious_channel_name(channel.name)
        ]
        now = time.monotonic()
        retry_names = bool(pending) and now >= login.name_refresh_due
        retry_picture_names = frozenset()
        if login.names_pending:
            retry_picture_names = frozenset(pending[:8])
            login.name_refresh_due = now + 60
        elif retry_names:
            # Keep repeated per-channel reads bounded even on large recorders.
            offset = login.name_refresh_offset % len(pending)
            retry_picture_names = frozenset((pending[offset:] + pending[:offset])[:4])
            login.name_refresh_offset = offset + len(retry_picture_names)
            login.name_refresh_due = now + 60
        channels = self.enumerate_channels(
            user_id, login.analog_chan_num, login.analog_start_chan, login.ip_chan_num,
            login.ip_start_chan, previous=login.channels, retry_names=retry_names or login.names_pending,
            retry_picture_names=retry_picture_names,
        )
        if login.names_pending:
            login.names_pending = False
            remaining = set(pending[8:])
            login.name_backlog = tuple(
                ch.channel_no for ch in channels if ch.channel_no in remaining and
                (is_default_channel_name(ch.name, ch.display_index, ch.channel_no)
                 or is_suspicious_channel_name(ch.name))
            )
        return channels

    def _on_preview_data(self, handle: int, data_type: int, _data, size: int, _user) -> None:
        if data_type == 2 and size:  # NET_DVR_STREAMDATA, including video-only payloads
            self._monitor.data(handle, _user)

    def poll_preview_errors(self):
        self._preview_errors.poll(self.log_dir, self._monitor.streams)

    def preview_error(self, handle):
        state = self._monitor.streams.get(handle)
        return state.failure if state else 0

    def on_first_data(self, handle, notify):
        self._monitor.on_first_data(handle, notify)

    def preview_last_data(self, handle: int) -> float | None:
        return self._monitor.last_data(handle)

    def start_realplay(
        self,
        user_id: int,
        channel_no: int,
        hwnd: int,
        stream_type: int = 0,
        link_mode: int = 0,
    ) -> int:
        dll = self._require_dll()
        info = NET_DVR_PREVIEWINFO()
        info.lChannel = int(channel_no)
        info.dwStreamType = int(stream_type)  # 0-main, 1-sub
        info.dwLinkMode = int(link_mode)  # 0-TCP
        info.hPlayWnd = ctypes.c_void_p(int(hwnd))
        info.bBlocked = 0  # Non-blocking pull for smooth multi-view
        info.dwDisplayBufNum = self.preview_buffer or 1

        host = self._login_hosts.get(user_id)
        state = PreviewActivity(user_id, endpoint=(host, channel_no) if host else None,
                                started=time.time(), sub=stream_type == 1)
        self._monitor.begin(state)
        try:
            handle = int(dll.NET_DVR_RealPlay_V40(int(user_id), ctypes.byref(info), self._preview_callback, state.token))
            if handle < 0:
                err = int(dll.NET_DVR_GetLastError())
                raise HikSDKError(f"启动通道 {channel_no} 预览失败", err)
            self._monitor.register(handle, state)
            return handle
        finally:
            self._monitor.finish(state)

    def audio_port(self, handle, playback):
        from app.audio_probe import AudioPort
        dll = self._require_dll()
        getter = dll.NET_DVR_GetPlayBackPlayerIndex if playback else dll.NET_DVR_GetRealPlayerIndex
        return AudioPort(ctypes.WinDLL(str(self.sdk_lib_dir / "PlayCtrl.dll")), int(getter(handle)), dahua=False)

    def set_playback_sound(self, handle, enabled):
        self.playback_control(handle, NET_DVR_PLAYSTARTAUDIO if enabled else NET_DVR_PLAYSTOPAUDIO)

    def set_preview_sound(self, real_handle: int, enabled: bool) -> None:
        dll = self._require_dll()
        handle = int(real_handle)
        if enabled:
            if dll.NET_DVR_OpenSound(handle):
                self._preview_sound_shared = False
                return
            error = int(dll.NET_DVR_GetLastError())
            if error == NET_DVR_AUDIO_MODE_ERROR:
                if dll.NET_DVR_OpenSoundShare(handle):
                    self._preview_sound_shared = True
                    return
                error = int(dll.NET_DVR_GetLastError())
            if error == NET_PLAYM4_ORDER_ERROR and self._try_player_sound(dll, handle):
                return
            raise HikSDKError("开启预览声音失败", error)

        if self._player_sound is not None and self._player_sound[0] == handle:
            _, port = self._player_sound
            if not self._player.PlayM4_StopSoundShare(port):
                raise HikSDKError("关闭播放库声音失败", self._player.PlayM4_GetLastError(port) + 500)
            self._player_sound = None
            return

        closed = dll.NET_DVR_CloseSoundShare(handle) if self._preview_sound_shared else dll.NET_DVR_CloseSound()
        if not closed:
            raise HikSDKError("关闭预览声音失败", int(dll.NET_DVR_GetLastError()))

    def set_motion_overlay(self, handle, visible):
        # RENDER_MD only. Never write the device-side motion configuration.
        dll = self._require_dll()
        if dll.NET_DVR_RenderPrivateData(handle, 0x02, int(visible)):
            return True
        port = int(dll.NET_DVR_GetRealPlayerIndex(handle))
        return self._render_motion_port(port, visible)

    def _render_motion_port(self, port, visible):
        if port < 0:
            return None
        player = ctypes.WinDLL(str(self.sdk_lib_dir / "PlayCtrl.dll"))
        render = player.PlayM4_RenderPrivateData
        render.argtypes = [LONG, ctypes.c_int, BOOL]
        render.restype = BOOL
        return bool(render(port, 0x02, int(visible)))

    def set_preview_load(self, handle: int, reduced: bool) -> bool | None:
        port = int(self._require_dll().NET_DVR_GetRealPlayerIndex(handle))
        if port < 0:
            return None
        with self._lock:
            if self._throw_b is None:
                player = ctypes.WinDLL(str(self.sdk_lib_dir / "PlayCtrl.dll"))
                setter = player.PlayM4_ThrowBFrameNum
                setter.argtypes = [LONG, DWORD]
                setter.restype = BOOL
                self._throw_b = setter
            setter = self._throw_b
        return bool(setter(port, 2 if reduced else 0))

    def preview_recovering(self, handle):
        state = self._monitor.streams.get(handle)
        return state.recovering if state else 0.0

    def preview_frames(self, handle):
        port = int(self._require_dll().NET_DVR_GetRealPlayerIndex(handle))
        if port < 0:
            return None
        with self._lock:
            if self._frame_counter is None:
                counter = ctypes.WinDLL(str(self.sdk_lib_dir / "PlayCtrl.dll")).PlayM4_GetPlayedFrames
                counter.argtypes = [LONG]
                counter.restype = DWORD
                self._frame_counter = counter
        frames = self._frame_counter(port)
        return None if frames == 0xffffffff else frames

    def try_hardware_decode(self, handle: int, *, playback: bool) -> bool | None:
        """Called under the owning stream lock. None means the port is not ready."""
        dll = self._require_dll()
        getter = dll.NET_DVR_GetPlayBackPlayerIndex if playback else dll.NET_DVR_GetRealPlayerIndex
        port = int(getter(handle))
        if port < 0:
            return None
        with self._lock:
            if self._decoder is None:
                player = ctypes.WinDLL(str(self.sdk_lib_dir / "PlayCtrl.dll"))
                setter = player.PlayM4_SetDecodeEngineEx
                setter.argtypes = [LONG, DWORD]
                setter.restype = BOOL
                self._decoder = setter
            setter = self._decoder
        if setter(port, 1):  # HARD_DECODE_ENGINE
            return True
        setter(port, 0)  # SOFT_DECODE_ENGINE
        return False

    def _try_player_sound(self, dll, handle: int) -> bool:
        port = int(dll.NET_DVR_GetRealPlayerIndex(handle))
        if port < 0:
            return False
        if self._player is None:
            try:
                player = ctypes.WinDLL(str(self.sdk_lib_dir / "PlayCtrl.dll"))
                for method in (player.PlayM4_PlaySoundShare, player.PlayM4_StopSoundShare):
                    method.argtypes = [LONG]
                    method.restype = BOOL
                player.PlayM4_GetLastError.argtypes = [LONG]
                player.PlayM4_GetLastError.restype = DWORD
            except (OSError, AttributeError):
                return False
            self._player = player
        if not self._player.PlayM4_PlaySoundShare(port):
            return False
        self._player_sound = (handle, port)
        return True

    def preview_audio_config(self, user_id: int, channel_no: int) -> tuple[bool | None, bool | None]:
        """Return the configured audio flags for main and sub streams, when available."""
        dll = self._dll
        if dll is None or not self._initialized:
            return None, None
        config = _CompressionConfig(ctypes.sizeof(_CompressionConfig))
        returned = DWORD()
        ok = dll.NET_DVR_GetDVRConfig(
            user_id, NET_DVR_GET_COMPRESSCFG_V30, channel_no, ctypes.byref(config),
            ctypes.sizeof(config), ctypes.byref(returned),
        )
        if not ok or returned.value < ctypes.sizeof(config):
            return None, None
        flags = {0: False, 1: True}
        return flags.get(config.main.stream_type), flags.get(config.sub.stream_type)

    def ptz_capabilities(self, user_id: int, channel_no: int) -> frozenset[str]:
        dll = self._require_dll()
        request = f'<PTZAbility version="2.0"><channelNO>{int(channel_no)}</channelNO></PTZAbility>'.encode("ascii")
        output = ctypes.create_string_buffer(32 * 1024)
        if dll.NET_DVR_GetDeviceAbility(user_id, DEVICE_ABILITY_INFO, request, len(request), output, len(output)):
            try:
                root = ET.fromstring(output.value)
            except ET.ParseError:
                root = None
            if root is not None:
                commands = None
                position3d = None
                for node in root.iter():
                    tag = node.tag.rsplit("}", 1)[-1]
                    if tag == "controlType":
                        if commands is None:
                            values = node.get("opt") or node.text or ""
                            commands = {name.strip() for name in values.split(",")}
                            if "ttiltUp" in commands:
                                commands.add("tiltUp")
                    elif tag == "isSupportPosition3D":
                        position3d = (node.text or "").strip().lower() in ("true", "1")
                if commands is not None or position3d is not None:
                    result = set(PTZ_COMMANDS.keys() & (commands or set()))
                    if position3d is False:
                        result.add("noPosition3D")
                    if position3d:
                        result.add("position3D")
                    return frozenset(result)

        # Older speed domes may answer the channel-position request only.
        position = (WORD * 4)()
        returned = DWORD()
        if dll.NET_DVR_GetDVRConfig(
            user_id, NET_DVR_GET_PTZPOS, channel_no, position, ctypes.sizeof(position), ctypes.byref(returned),
        ) and returned.value >= ctypes.sizeof(position):
            return frozenset(PTZ_COMMANDS)
        return frozenset()

    def ptz_control(self, user_id: int, channel_no: int, command: str, *, stop: bool, speed: int) -> None:
        dll = self._require_dll()
        if not dll.NET_DVR_PTZControlWithSpeed_Other(user_id, channel_no, PTZ_COMMANDS[command], int(stop), speed):
            raise HikSDKError("停止云台失败" if stop else "云台控制失败", int(dll.NET_DVR_GetLastError()))

    def ptz_3d_zoom(
        self, user_id: int, channel_no: int, x_top: int, y_top: int, x_bottom: int, y_bottom: int,
    ) -> None:
        dll = self._require_dll()
        frame = NET_DVR_POINT_FRAME(
            max(0, min(255, int(x_top))),
            max(0, min(255, int(y_top))),
            max(0, min(255, int(x_bottom))),
            max(0, min(255, int(y_bottom))),
            0,
        )
        if not dll.NET_DVR_PTZSelZoomIn_EX(int(user_id), int(channel_no), ctypes.byref(frame)):
            raise HikSDKError("3D 定位失败", int(dll.NET_DVR_GetLastError()))

    def stop_realplay(self, real_handle: int) -> None:
        if real_handle < 0 or self._dll is None:
            return
        state = self._monitor.streams.get(real_handle)
        if not self._dll.NET_DVR_StopRealPlay(int(real_handle)):
            raise HikSDKError("停止预览失败", int(self._dll.NET_DVR_GetLastError()))
        self._monitor.release(real_handle, state)
        if self._player_sound is not None and self._player_sound[0] == real_handle:
            self._player_sound = None

    def capture_realplay_bmp(self, real_handle: int, save_path: Path) -> None:
        dll = self._require_dll()
        save_path.parent.mkdir(parents=True, exist_ok=True)
        path_bytes = str(save_path).encode("mbcs", errors="replace")
        if not dll.NET_DVR_CapturePictureBlock(int(real_handle), path_bytes, 2000):
            if not dll.NET_DVR_CapturePicture(int(real_handle), path_bytes):
                err = int(dll.NET_DVR_GetLastError())
                raise HikSDKError("实时抓图失败", err)

    supports_search_cancel = True
    parallel_day_search = True  # Independent FindFile_V40 handles.

    def find_recordings(
        self,
        user_id: int,
        channel_no: int,
        start_dt: datetime,
        stop_dt: datetime,
        *, cancelled: Callable[[], bool] | None = None,
    ) -> list[RecordSegment]:
        dll = self._require_dll()
        versions = (30, 40) if user_id in self._legacy_search else (40, 30)
        failure = None
        for version in versions:
            if cancelled and cancelled():
                return []
            start = getattr(dll, f"NET_DVR_FindFile_V{version}", None)
            advance = getattr(dll, f"NET_DVR_FindNextFile_V{version}", None)
            if not callable(start) or not callable(advance):
                continue
            try:
                result = self._search_files(dll, start, advance, version, user_id, channel_no,
                                            start_dt, stop_dt, cancelled)
            except HikSDKError as exc:
                if exc.error_code != 23:
                    raise
                failure = exc
                trace("海康检索接口不支持", native=user_id, version=version)
                continue
            if cancelled and cancelled():
                return []
            if version == 30:
                self._legacy_search.add(user_id)
            else:
                self._legacy_search.discard(user_id)
            return result
        raise failure or HikSDKError("当前海康 SDK 缺少可用录像检索接口", 23)

    @staticmethod
    def _search_files(dll, start, advance, version, user_id, channel_no, start_dt, stop_dt, cancelled):
        cond = NET_DVR_FILECOND_V40() if version == 40 else NET_DVR_FILECOND()
        cond.lChannel = int(channel_no)
        cond.dwFileType = 0xFF
        cond.dwIsLocked = 0xFF
        cond.struStartTime = NET_DVR_TIME.from_datetime(start_dt)
        cond.struStopTime = NET_DVR_TIME.from_datetime(stop_dt)

        find_handle = int(start(int(user_id), ctypes.byref(cond)))
        if find_handle < 0:
            err = int(dll.NET_DVR_GetLastError())
            raise HikSDKError("查询录像失败", err)

        segments: list[RecordSegment] = []
        data = NET_DVR_FINDDATA_V40() if version == 40 else NET_DVR_FINDDATA_V30()
        last_progress = time.monotonic()
        try:
            while True:
                if cancelled and cancelled():
                    return []
                res = int(advance(find_handle, ctypes.byref(data)))
                if res == NET_DVR_ISFINDING:
                    if time.monotonic() - last_progress > 15:
                        raise TimeoutError("录像机查询响应超时")
                    # The recorder is still assembling the result; poll promptly so
                    # large (monthly) searches do not add avoidable sleep time.
                    time.sleep(0.01)
                    continue
                if res == NET_DVR_FILE_SUCCESS:
                    last_progress = time.monotonic()
                    segments.append(
                        RecordSegment(
                            file_name=_decode_bytes(data.sFileName),
                            start_time=data.struStartTime.to_datetime(),
                            stop_time=data.struStopTime.to_datetime(),
                            file_size=int(data.dwFileSize),
                            file_type=int(data.byFileType),
                            locked=bool(data.byLocked),
                        )
                    )
                elif res in (NET_DVR_FILE_NOFIND, NET_DVR_NOMOREFILE):
                    break
                else:
                    err = int(dll.NET_DVR_GetLastError())
                    raise HikSDKError("遍历录像列表失败", err)
        finally:
            dll.NET_DVR_FindClose_V30(find_handle)

        return segments

    def start_playback_by_time(
        self,
        user_id: int,
        channel_no: int,
        start_dt: datetime,
        stop_dt: datetime,
        hwnd: int,
    ) -> int:
        dll = self._require_dll()
        vod = NET_DVR_VOD_PARA()
        vod.dwSize = ctypes.sizeof(NET_DVR_VOD_PARA)
        vod.struIDInfo.dwSize = ctypes.sizeof(NET_DVR_STREAM_INFO)
        vod.struIDInfo.dwChannel = int(channel_no)
        vod.struBeginTime = NET_DVR_TIME.from_datetime(start_dt)
        vod.struEndTime = NET_DVR_TIME.from_datetime(stop_dt)
        vod.hWnd = ctypes.c_void_p(int(hwnd))

        play_handle = int(dll.NET_DVR_PlayBackByTime_V40(int(user_id), ctypes.byref(vod)))
        if play_handle < 0:
            err = int(dll.NET_DVR_GetLastError())
            raise HikSDKError("按时间回放初始化失败", err)

        with self._playback_lock:
            self._playback_sessions[play_handle] = (user_id, False)
        out_val = DWORD(0)
        try:
            if not dll.NET_DVR_PlayBackControl_V40(
                play_handle, NET_DVR_PLAYSTART, None, 0, None, ctypes.byref(out_val)
            ):
                raise HikSDKError("启动录像回放失败", int(dll.NET_DVR_GetLastError()))
            self._hide_playback_motion(play_handle, 4)
        except Exception as start_error:
            try:
                self.stop_playback(play_handle)
            except Exception as stop_error:
                raise PlaybackStopError(f"{start_error}，未确认回放停止：{stop_error}", play_handle) from stop_error
            raise
        return play_handle

    def _hide_playback_motion(self, handle, attempts):
        # The decoder port may only become available after the first frames.
        try:
            port = int(self._dll.NET_DVR_GetPlayBackPlayerIndex(handle))
            if self._render_motion_port(port, False):
                return
        except (AttributeError, OSError, TypeError, ValueError):
            pass
        if attempts > 1:
            with self._playback_lock:
                if handle in self._playback_sessions:
                    self._overlay_retries[handle] = attempts - 1

    def playback_control(self, play_handle: int, cmd: int) -> None:
        dll = self._require_dll()
        out_val = DWORD(0)
        if not dll.NET_DVR_PlayBackControl_V40(
            int(play_handle), int(cmd), None, 0, None, ctypes.byref(out_val)
        ):
            err = int(dll.NET_DVR_GetLastError())
            raise HikSDKError("回放控制失败", err)

    def playback_seek_time(self, play_handle: int, target_dt: datetime) -> None:
        dll = self._require_dll()
        t = NET_DVR_TIME.from_datetime(target_dt)
        out_val = DWORD(0)
        if not dll.NET_DVR_PlayBackControl_V40(
            int(play_handle),
            NET_DVR_PLAYSETTIME,
            ctypes.byref(t),
            ctypes.sizeof(t),
            None,
            ctypes.byref(out_val),
        ):
            err = int(dll.NET_DVR_GetLastError())
            raise HikSDKError("跳转回放时间失败", err)

    def playback_osd_time(self, play_handle: int) -> datetime | None:
        if play_handle < 0 or self._dll is None:
            return None
        t = NET_DVR_TIME()
        if self._dll.NET_DVR_GetPlayBackOsdTime(int(play_handle), ctypes.byref(t)):
            try:
                if t.dwYear >= 2000:
                    return t.to_datetime()
            except ValueError:
                pass
        return None

    def playback_progress(self, play_handle: int) -> int:
        if play_handle < 0 or self._dll is None:
            return -1
        with self._playback_lock:
            session = self._playback_sessions.get(play_handle)
            if session is not None and session[1]:
                return 200
            attempts = self._overlay_retries.pop(play_handle, 0)
        if attempts:
            self._hide_playback_motion(play_handle, attempts)
        return int(self._dll.NET_DVR_GetPlayBackPos(int(play_handle)))

    def _on_exception(self, kind: int, user_id: int, handle: int, _data) -> None:
        if kind in (EXCEPTION_PREVIEW, EXCEPTION_RECONNECT, PREVIEW_RECONNECTSUCCESS, EXCEPTION_PREVIEW_RECONNECT_CLOSED):
            state = self._monitor.streams.get(handle)
            if state and state.owner == user_id:
                if kind == EXCEPTION_PREVIEW_RECONNECT_CLOSED:
                    state.recovering = 0.0
                elif not state.recovering:
                    # Repeated events never extend the grace period. Wait for actual payload.
                    state.recovering = time.monotonic()
        elif kind == EXCEPTION_PLAYBACK:
            with self._playback_lock:
                session = self._playback_sessions.get(handle)
                if session is not None and session[0] == user_id:
                    self._playback_sessions[handle] = (user_id, True)

    def capture_playback_bmp(self, play_handle: int, save_path: Path) -> None:
        dll = self._require_dll()
        save_path.parent.mkdir(parents=True, exist_ok=True)
        if not dll.NET_DVR_PlayBackCaptureFile(int(play_handle), str(save_path).encode("mbcs", errors="replace")):
            err = int(dll.NET_DVR_GetLastError())
            raise HikSDKError("回放抓图失败", err)

    def stop_playback(self, play_handle: int) -> None:
        if play_handle < 0 or self._dll is None:
            return
        with self._playback_lock:
            session = self._playback_sessions.pop(play_handle, None)
            self._overlay_retries.pop(play_handle, None)
        try:
            if not self._dll.NET_DVR_StopPlayBack(int(play_handle)):
                raise HikSDKError("停止回放失败", int(self._dll.NET_DVR_GetLastError()))
        except Exception:
            if session is not None:
                with self._playback_lock:
                    self._playback_sessions.setdefault(play_handle, session)
            raise

    def start_download_by_time(
        self,
        user_id: int,
        channel_no: int,
        start_dt: datetime,
        stop_dt: datetime,
        raw_save_path: Path,
    ) -> int:
        dll = self._require_dll()
        raw_save_path.parent.mkdir(parents=True, exist_ok=True)

        cond = NET_DVR_PLAYCOND()
        cond.dwChannel = int(channel_no)
        cond.struStartTime = NET_DVR_TIME.from_datetime(start_dt)
        cond.struStopTime = NET_DVR_TIME.from_datetime(stop_dt)

        dl_handle = int(
            dll.NET_DVR_GetFileByTime_V40(
                int(user_id),
                str(raw_save_path).encode("mbcs", errors="replace"),
                ctypes.byref(cond),
            )
        )
        if dl_handle < 0:
            err = int(dll.NET_DVR_GetLastError())
            raise HikSDKError("创建录像下载任务失败", err)

        out_val = DWORD(0)
        try:
            if not dll.NET_DVR_PlayBackControl_V40(
                dl_handle, NET_DVR_PLAYSTART, None, 0, None, ctypes.byref(out_val)
            ):
                raise HikSDKError("启动录像下载失败", int(dll.NET_DVR_GetLastError()))
        except Exception as start_error:
            try:
                if not dll.NET_DVR_StopGetFile(dl_handle):
                    raise HikSDKError("回收下载句柄失败", int(dll.NET_DVR_GetLastError()))
            except Exception as stop_error:
                raise DownloadStopError(
                    f"{start_error}，未确认下载停止，请断开设备后重试：{stop_error}", native=dl_handle,
                ) from stop_error
            raise
        return dl_handle

    def get_download_pos(self, dl_handle: int) -> int:
        if dl_handle < 0 or self._dll is None:
            return -1
        return int(self._dll.NET_DVR_GetDownloadPos(int(dl_handle)))

    def stop_download(self, dl_handle: int) -> None:
        if dl_handle < 0 or self._dll is None:
            return
        if not self._dll.NET_DVR_StopGetFile(int(dl_handle)):
            raise HikSDKError("停止录像下载失败", int(self._dll.NET_DVR_GetLastError()))
