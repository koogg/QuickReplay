from __future__ import annotations

import sys
from queue import Empty, Queue
from threading import Lock, Thread
from time import monotonic
from datetime import datetime, timedelta
from os import getpid
from pathlib import Path

from PySide6.QtCore import QObject, QTimer

from app import diagnostics
from app.config import DEFAULT_LOG_RETENTION_DAYS, LOG_RETENTION_RANGE
from app.hcnetsdk import HikSDK


class RuntimeLogs(QObject):
    def __init__(self, data_dir: Path, parent=None, *, retention_days: int = DEFAULT_LOG_RETENTION_DAYS):
        super().__init__(parent)
        self._writer = None
        self._debug_file = None
        self._debug_size = 0
        self._next_scan = 0
        self._guard = Lock()
        self._pending = Queue()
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
        with self._guard:
            if self._writer is None:
                self._writer = Thread(target=self._drain, daemon=True, name="client-log")
                self._writer.start()

    def write(self, level: str, message: str) -> None:
        now = datetime.now()
        path = self.app_dir / f"client-{now:%Y-%m-%d}.log"
        if level == "DEBUG":
            path = self.app_dir / f"debug-{now:%Y-%m-%d-%H}0000.log"
        line = f"{now:%Y-%m-%d %H:%M:%S} [{level}] {message}\n"
        with self._guard:
            if self._writer is not None:
                if level == "DEBUG" and self._pending.qsize() >= 4096:
                    return
                self._pending.put((path, line, level == "ERROR"))
                return
            self._append(path, [line])

    def _append(self, path, lines):
        try:
            self.app_dir.mkdir(parents=True, exist_ok=True)
            debug = path.name.startswith("debug-")
            if debug:
                if self.app_dir.is_symlink() or self.app_dir.is_junction() or path.is_symlink():
                    return
                if self._debug_file and self._debug_file.name[:19] == path.name[:19]:
                    path = self._debug_file
                if path.exists() and path.stat().st_size >= 8 * 1024 * 1024:
                    path = path.with_name(f"debug-{datetime.now():%Y-%m-%d-%H%M%S}.log")
                    self._debug_file = path
                if path.is_symlink():
                    return
            with path.open("a", encoding="utf-8") as log:
                if debug:
                    before = log.tell()
                log.writelines(lines)
                if debug:
                    self._debug_size += max(0, log.tell() - before)
            if debug:
                now = monotonic()
                if now >= self._next_scan or self._debug_size > diagnostics.LIMIT:
                    self._debug_size = diagnostics.prune(self.app_dir, datetime.now())
                    self._next_scan = now + 60
        except OSError as exc:
            print(f"写入客户端日志失败：{exc}", file=sys.stderr)

    def _drain(self):
        while (row := self._pending.get()) is not None:
            deadline = monotonic() + .2
            batch = {}
            for index in range(128):
                path, line, urgent = row
                batch.setdefault(path, []).append(line)
                if urgent or index == 127:
                    break
                try:
                    row = self._pending.get(timeout=max(0, deadline - monotonic()))
                except Empty:
                    break
                if row is None:
                    break
            for path, lines in batch.items():
                self._append(path, lines)
            if row is None:
                return

    def close(self):
        self._timer.stop()
        with self._guard:
            if self._writer is not None:
                self._pending.put(None)
                self._writer.join()
                self._writer = None

    def maintain(self, now: datetime | None = None) -> None:
        now = now or datetime.now()
        new_path = self.sdk_directory(now)
        if self._sdk is not None and new_path != self._sdk_path:
            try:
                self._sdk.set_log_directory(new_path)
                self._sdk_path = new_path
            except (OSError, RuntimeError) as exc:
                self.write("WARN", f"切换 SDK 日志目录失败：{exc}")

        diagnostics.prune(self.app_dir, now)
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
