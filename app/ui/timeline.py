"""Day-bound playback timeline. All viewport coordinates use seconds since midnight."""
from datetime import date, datetime, time as dt_time, timedelta

from PySide6.QtCore import QEvent, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QWidget

from app.hcnetsdk import RecordSegment


class TimelineWidget(QWidget):
    """Zooming and panning change only the view. Only an explicit seek moves playback."""

    seek_requested = Signal(datetime)
    view_changed = Signal()
    SPANS = (86400, 43200, 21600, 10800, 3600, 1800, 600, 300, 60, 30)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumHeight(56)
        self.setMaximumHeight(64)
        self._target_date: date = date.today()
        self._segments: list[RecordSegment] = []
        self._coverage = []
        self._cursor_dt: datetime | None = None
        self._scrub_target: datetime | None = None
        self._hover_x: float | None = None
        self._background: QPixmap | None = None
        self.level = 0
        self.offset = 0
        self._wheel = 0
        self._pan = None
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAccessibleName("录像时间轴，左右键逐秒定位")
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def set_data(self, target_date: date, segments: list[RecordSegment], coverage=()) -> None:
        if target_date != self._target_date:
            self._cursor_dt = self._scrub_target = self._pan = None
            self._wheel = 0
            self.reset_view()
        self._target_date = target_date
        self._coverage = coverage
        self.setToolTip("滚轮缩放，右键拖动平移，单击或左键拖动定位，左右键微调 1 秒" +
                        ("\n深蓝：全部通道有录像　浅蓝：部分通道有录像或仍在查询" if coverage else ""))
        self._segments = segments
        self._background = None
        self.update()

    def set_cursor_time(self, dt: datetime | None) -> None:
        previous = self._cursor_dt
        self._cursor_dt = dt
        if dt and self.level and not self._scrub_target and self._pan is None:
            second = self._seconds_of_day(dt)
            if not self.offset <= second < self.offset + self.span and (
                    not previous or self.offset <= self._seconds_of_day(previous) < self.offset + self.span
                    or abs((dt - previous).total_seconds()) > 5):
                self._set_view(self.level, second - self.span / 2)
        self.update()

    @property
    def span(self):
        return self.SPANS[self.level]

    def _set_view(self, level, offset):
        offset = max(0, min(86400 - self.SPANS[level], round(offset)))
        if (level, offset) != (self.level, self.offset):
            self.level, self.offset = level, offset
            self._background = None
            self.view_changed.emit()
            self.update()

    def reset_view(self):
        self._set_view(0, 0)

    def zoom(self, step, x=None):
        level = max(0, min(len(self.SPANS) - 1, self.level + step))
        if level == self.level:
            return
        if x is None:
            anchor = self._seconds_of_day(self._cursor_dt) if self._cursor_dt else -1
            if not self.offset <= anchor < self.offset + self.span:
                anchor = self.offset + self.span / 2
            fraction = .5
        else:
            fraction = min(1, max(0, x / max(1, self.width() - 1)))
            anchor = self.offset + fraction * self.span
        self._set_view(level, anchor - fraction * self.SPANS[level])

    def pan(self, direction):
        self._set_view(self.level, self.offset + direction * self.span / 2)

    def wheelEvent(self, event):
        if self._pan is None and self._scrub_target is None:
            self._wheel += event.angleDelta().y()
            steps = int(self._wheel / 120)
            self._wheel -= steps * 120
            if steps:
                self.zoom(steps, event.position().x())
        event.accept()

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Left, Qt.Key.Key_Right):
            delta = 1 if event.key() == Qt.Key.Key_Right else -1
            if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                delta *= 10
            base = self._seconds_of_day(self._cursor_dt) if self._cursor_dt else self.offset
            second = min(86399, max(0, int(base) + delta))
            self.seek_requested.emit(datetime.combine(self._target_date, dt_time()) + timedelta(seconds=second))
            event.accept()
            return
        super().keyPressEvent(event)

    def _seconds_of_day(self, dt: datetime) -> float:
        day_start = datetime.combine(self._target_date, dt_time(0, 0, 0))
        sec = (dt - day_start).total_seconds()
        return max(0.0, min(86400.0, sec))

    def resizeEvent(self, event) -> None:
        self._background = None
        super().resizeEvent(event)

    def changeEvent(self, event) -> None:
        if event.type() in (QEvent.Type.FontChange, QEvent.Type.DevicePixelRatioChange):
            self._background = None
        super().changeEvent(event)

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.drawPixmap(0, 0, self._background_pixmap())

        w = float(self.width())
        bar_top = 20.0
        bar_h = 9.0

        # Playback cursor needle
        cursor = self._scrub_target or self._cursor_dt
        if cursor is not None and self.offset <= self._seconds_of_day(cursor) <= self.offset + self.span:
            cx = min(w - 4, max(4, (self._seconds_of_day(cursor) - self.offset) * (w - 1) / self.span))
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(QPen(QColor("#d4e8ff"), 1))
            painter.setBrush(QColor("#388bfd"))
            painter.drawEllipse(QPointF(cx, bar_top + bar_h / 2), 6, 6)

        if self._hover_x is not None:
            self._paint_hover_time(painter, w)

    def _background_pixmap(self) -> QPixmap:
        if self._background is not None:
            return self._background
        ratio = self.devicePixelRatioF()
        pixmap = QPixmap(
            max(1, round(self.width() * ratio)),
            max(1, round(self.height() * ratio)),
        )
        pixmap.setDevicePixelRatio(ratio)
        painter = QPainter(pixmap)
        self._paint_background(painter)
        painter.end()
        self._background = pixmap
        return pixmap

    def _paint_background(self, painter: QPainter) -> None:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        w = float(self.width())
        h = float(self.height())
        bar_top = 20.0
        bar_h = 9.0

        painter.fillRect(QRectF(0, 0, w, h), QColor("#0f141a"))
        painter.fillRect(QRectF(0, bar_top, w, bar_h), QColor("#18202a"))

        # Recorded intervals
        intervals = self._coverage or ((s.start_time, s.stop_time, True) for s in self._segments)
        for first, last, complete in intervals:
            s0 = max(0, self._seconds_of_day(first) - self.offset)
            s1 = min(self.span, self._seconds_of_day(last) - self.offset)
            if s1 <= s0:
                continue
            x0 = s0 * (w - 1) / self.span
            x1 = max(x0 + 2.0, s1 * (w - 1) / self.span)
            painter.fillRect(QRectF(x0, bar_top + 1, x1 - x0, bar_h - 2), QColor("#2476ed" if complete else "#83bfff"))

        painter.setFont(self.font())
        spacing = painter.fontMetrics().horizontalAdvance("00:00:00") + 16
        steps = (1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 14400, 21600, 43200)
        step = next((s for s in steps if s * w >= spacing * self.span), 86400)
        first_tick = (self.offset + step - 1) // step * step
        for second in range(first_tick, self.offset + self.span, step):
            x = (second - self.offset) * (w - 1) / self.span
            painter.setPen(QPen(QColor("#394556"), 1))
            painter.drawLine(int(x), int(bar_top + bar_h + 3), int(x), int(bar_top + bar_h + 8))
            label = f"{second//3600:02d}:{second//60%60:02d}"
            if step < 60:
                label += f":{second%60:02d}"
            if x + painter.fontMetrics().horizontalAdvance(label) + 3 <= w:
                painter.setPen(QColor("#8b949e"))
                painter.drawText(int(x) + 3, int(h) - 4, label)

    def _paint_hover_time(self, painter: QPainter, width: float) -> None:
        hover_dt = self._time_at_x(self._hover_x or 0.0)
        hx = min(width - 1.0, max(0.0, self._hover_x or 0.0))
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(QPen(QColor("#58a6ff"), 1))
        painter.drawLine(QPointF(hx, 19.0), QPointF(hx, 30.0))

        text = hover_dt.strftime("%H:%M:%S")
        font = painter.font()
        font.setPointSizeF(8.0)
        painter.setFont(font)
        metrics = painter.fontMetrics()
        tw = float(metrics.horizontalAdvance(text) + 10)
        th = float(metrics.height() + 2)
        bx = min(max(2.0, hx - tw / 2), max(2.0, width - tw - 2))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#1f6feb"))
        painter.drawRoundedRect(QRectF(bx, 1.0, tw, th), 3, 3)
        painter.setPen(QColor("#ffffff"))
        painter.drawText(QRectF(bx, 1.0, tw, th), Qt.AlignmentFlag.AlignCenter, text)

    def _time_at_x(self, x: float) -> datetime:
        ratio = max(0.0, min(1.0, x / max(1, self.width() - 1)))
        seconds = min(86399, self.offset + round(ratio * self.span))
        return datetime.combine(self._target_date, dt_time()) + timedelta(seconds=seconds)

    def _scrub(self, x: float) -> None:
        self._scrub_target = self._time_at_x(x)
        self.update()

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.RightButton and self.level:
            self._pan = event.position().x(), self.offset
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            return
        if event.button() == Qt.MouseButton.LeftButton:
            self._hover_x = event.position().x()
            self._scrub(self._hover_x)

    def mouseMoveEvent(self, event) -> None:
        self._hover_x = event.position().x()
        if self._pan is not None:
            x, offset = self._pan
            self._set_view(self.level, offset + (x - self._hover_x) * self.span / max(1, self.width() - 1))
        elif self._scrub_target is not None:
            self._scrub(self._hover_x)
        else:
            self.update()

    def leaveEvent(self, event) -> None:
        self._hover_x = None
        self.update()
        super().leaveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.RightButton:
            self._pan = None
            self.setCursor(Qt.CursorShape.PointingHandCursor)
            self.update()
            return
        if event.button() == Qt.MouseButton.LeftButton and self._scrub_target is not None:
            self._scrub(event.position().x())
            target = self._scrub_target
            self._scrub_target = None
            self.update()
            self.seek_requested.emit(target)
