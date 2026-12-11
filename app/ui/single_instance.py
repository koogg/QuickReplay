from __future__ import annotations

import ctypes
import os
import tempfile
import time
from hashlib import sha256
from pathlib import Path

from PySide6.QtCore import QLockFile, Qt
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import QApplication, QWidget

from app.ui.main_window import MainWindow


class SingleInstance:
    def __init__(self, data_dir: Path):
        runtime_dir = Path(tempfile.gettempdir()).resolve()
        scope = os.path.normcase(f"{runtime_dir}|{data_dir.resolve()}")
        self._name = f"QuickReplay-{sha256(scope.encode('utf-8')).hexdigest()[:32]}"
        self._lock = QLockFile(str(runtime_dir / f"{self._name}.lock"))
        self._lock.setStaleLockTime(0)
        self._server = QLocalServer()
        self._server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        self._server.newConnection.connect(self._activate)
        self.window: QWidget | None = None

    def start(self) -> bool:
        deadline = time.monotonic() + 3
        while True:
            if self._lock.tryLock(0):
                if not self._server.listen(self._name):
                    self.close()
                    raise RuntimeError(self._server.errorString())
                return True
            if self._lock.error() != QLockFile.LockError.LockFailedError:
                raise RuntimeError("无法创建 QuickReplay 实例锁。")

            pid, _, _ = self._lock.getLockInfo()
            if pid > 0 and os.name == "nt":
                ctypes.windll.user32.AllowSetForegroundWindow(pid)
            socket = QLocalSocket()
            socket.connectToServer(self._name)
            if socket.waitForConnected(100):
                socket.disconnectFromServer()
                return False
            socket.abort()
            if time.monotonic() >= deadline:
                raise RuntimeError("已有 QuickReplay 实例正在运行，但暂时无法唤回。")
            time.sleep(0.05)

    def close(self) -> None:
        self._server.close()
        self._lock.unlock()

    def _activate(self) -> None:
        while (connection := self._server.nextPendingConnection()) is not None:
            connection.disconnectFromServer()
            connection.deleteLater()

        window = QApplication.activeModalWidget() or self.window
        if isinstance(window, MainWindow):
            window.restore_from_tray()
        elif window is not None:
            window.setWindowState(window.windowState() & ~Qt.WindowState.WindowMinimized)
            window.show()
            window.raise_()
            window.activateWindow()
