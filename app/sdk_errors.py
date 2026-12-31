"""Shared download failure categories. Native codes stay in the SDK adapters."""
from enum import Enum, auto


class DownloadError(Enum):
    RECEIVE_TIMEOUT = auto()
    CHANNEL_BUSY = auto()
    CONNECTION_FAILED = auto()
    PERMISSION_DENIED = auto()
    OTHER = auto()


class PlaybackStopError(RuntimeError):
    """A failed open still owns the decoder window until stop succeeds."""
    def __init__(self, message, native):
        super().__init__(message)
        self.native = native
        self.stream = -1


class DownloadStopError(RuntimeError):
    """Do not move or delete files owned by an unconfirmed native writer."""
    def __init__(self, message, *, native=None):
        super().__init__(message)
        self.native = native


class SDKError(RuntimeError):
    error_code: int
    download_error = DownloadError.OTHER
