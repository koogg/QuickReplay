from __future__ import annotations

import sys
from datetime import datetime, timedelta
from os import getpid
from pathlib import Path

from PySide6.QtCore import QObject, QTimer

from app.config import DEFAULT_LOG_RETENTION_DAYS, LOG_RETENTION_RANGE
from app.hcnetsdk import HikSDK


class RuntimeLogs(QObject):
    def __init__(self, data_dir: Path, parent=None, *, retention_days: int = DEFAULT_LOG_RETENTION_DAYS):
        super().__init__(parent)
        self.app_dir = data_dir / "logs"
        self.sdk_root = data_dir / "sdk_logs"
        self.retention_days = self._clamp_retention(retention_days)
        started = datetime.now()
        timestamp = started.strftime("%Y-%m-%d_%H-%M-%S-%f")[:-3]
        self._session = f"{timestamp}_p{getpid()}"
        self._sdk: HikSDK | None = None
        self._sdk_path: Path | None = None
        self._timer = QTimer(self)
        self._timer.setInterval(60 * 60 * 1000)
        self._timer.timeout.connect(self.maintain)

    def sdk_directory(self, now: datetime) -> Path:
        return self.sdk_root / f"{now:%Y-%m-%d}" / self._session

    @staticmethod
    def _clamp_retention(days: int) -> int:
        try:
            value = int(days)
        except (TypeError, ValueError):
            value = DEFAULT_LOG_RETENTION_DAYS
        return max(LOG_RETENTION_RANGE[0], min(LOG_RETENTION_RANGE[1], value))

    def set_retention(self, days: int) -> None:
        value = self._clamp_retention(days)
        if value != self.retention_days:
            self.retention_days = value
            self.maintain()

    def start(self, sdk: HikSDK) -> None:
        self._sdk = sdk
        self._sdk_path = sdk.log_dir
        self.maintain()
        self._timer.start()

    def write(self, level: str, message: str) -> None:
        now = datetime.now()
        try:
            self.app_dir.mkdir(parents=True, exist_ok=True)
            with (self.app_dir / f"client-{now:%Y-%m-%d}.log").open("a", encoding="utf-8") as log:
                log.write(f"{now:%Y-%m-%d %H:%M:%S} [{level}] {message}" + chr(10))
        except OSError as exc:
            print(f"写入客户端日志失败：{exc}", file=sys.stderr)

    def maintain(self, now: datetime | None = None) -> None:
        now = now or datetime.now()
        new_path = self.sdk_directory(now)
        if self._sdk is not None and new_path != self._sdk_path:
            try:
                self._sdk.set_log_directory(new_path)
                self._sdk_path = new_path
            except (OSError, RuntimeError) as exc:
                self.write("WARN", f"切换 SDK 日志目录失败：{exc}")

        cutoff = (now - timedelta(days=self.retention_days)).timestamp()
        self._prune(self.app_dir, cutoff, "client-*.log")
        self._prune(self.sdk_root, cutoff, "SdkLog_*.log")

    def _prune(self, root: Path, cutoff: float, pattern: str) -> None:
        if not root.is_dir() or root.is_symlink() or root.is_junction():
            return

        def prune(directory: Path) -> None:
            if directory == self._sdk_path or directory.is_symlink() or directory.is_junction():
                return
            for item in directory.glob(pattern):
                try:
                    if not item.is_symlink() and item.is_file() and item.stat().st_mtime < cutoff:
                        item.unlink()
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    self.write("WARN", f"清理日志失败：{exc}")

        prune(root)
        if root == self.sdk_root:
            for day in root.glob("????-??-??"):
                if not day.is_dir() or day.is_symlink() or day.is_junction():
                    continue
                for session in day.iterdir():
                    if session == self._sdk_path:
                        continue
                    if session.is_dir() and not session.is_symlink() and not session.is_junction():
                        prune(session)
                        self._remove_empty(session)
                self._remove_empty(day)

    @staticmethod
    def _remove_empty(directory: Path) -> None:
        try:
            directory.rmdir()
        except OSError:
            pass
