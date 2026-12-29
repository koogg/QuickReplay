"""Session permissions. A temporary grant is never written to configuration."""
from enum import IntEnum

from PySide6.QtCore import QObject, QEvent, QTimer, Qt, Signal
from PySide6.QtWidgets import QApplication


class Level(IntEnum):
    PREVIEW = 0
    PLAYBACK = 1
    EXPORT = 2
    ADMIN = 3


LABELS = ("仅预览", "预览和回放", "预览、回放和导出", "完整管理")
TIMEOUTS = (5, 15, 30, 0)


class Access(QObject):
    changed = Signal()

    def __init__(self, parent, config, authenticated=False, viewer=None):
        super().__init__(parent)
        self.viewer = viewer
        self.timer = QTimer(self, singleShot=True)
        self.timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.timer.timeout.connect(self.lock)
        self.configure(config, authenticated)

    def configure(self, config, authenticated):
        self.restricted = self.viewer is not None and self.viewer.level != Level.ADMIN
        if self.restricted:
            self.protected = self.elevated = False
            self.base = Level(self.viewer.level)
            self.minutes = 0
            return
        self.protected = bool(config.manage_password)
        self.base = Level.ADMIN
        self.minutes = config.lock_minutes
        self.set_admin(self.protected and authenticated)

    @property
    def level(self):
        if self.restricted:
            return self.base
        if self.elevated:
            return Level.ADMIN
        return -1 if self.protected else self.base

    def set_admin(self, enabled):
        self.stop()
        self.elevated = enabled
        if enabled and self.minutes:
            self.timer.start(self.minutes * 60000)
            QApplication.instance().installEventFilter(self)
        self.changed.emit()

    def lock(self):
        if self.elevated:
            self.set_admin(False)

    def stop(self):
        self.timer.stop()
        QApplication.instance().removeEventFilter(self)

    def eventFilter(self, watched, event):
        if event.type() in (QEvent.Type.KeyPress, QEvent.Type.MouseButtonPress, QEvent.Type.Wheel,
                            QEvent.Type.TouchBegin, QEvent.Type.MouseMove) and event.spontaneous():
            self.timer.start()
        return False
