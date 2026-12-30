"""Shared download failure categories. Native codes stay in the SDK adapters."""
from enum import Enum, auto


class DownloadError(Enum):
    RECEIVE_TIMEOUT = auto()
    CHANNEL_BUSY = auto()
    CONNECTION_FAILED = auto()
    PERMISSION_DENIED = auto()
    OTHER = auto()


class SDKError(RuntimeError):
    error_code: int
    download_error = DownloadError.OTHER
