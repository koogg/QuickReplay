from PySide6.QtCore import QEvent, QMargins, QPoint, QRect, Qt, QTimer, Signal
from PySide6.QtWidgets import QRubberBand, QWidget

from app import diagnostics
from app.video_aspect import VideoAspect


class VideoSurface(QWidget):
    """Windows decoder target with geometry relative to its native parent."""

    double_clicked = Signal()
    zoom3d_selected = Signal(int, int, int, int)
    zoom3d_cancelled = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_DontCreateNativeAncestors)
        # The SDK paints directly into this HWND. Keep it out of the parent's
        # backing store and never flush a stale Qt background over a video
        # frame. The placeholder, controls and 3D rubber band are separate.
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground)
        self.setUpdatesEnabled(False)
        self._zoom3d_mode = False
        self._zoom3d_origin: QPoint | None = None
        self._zoom3d_band: QRubberBand | None = None

    def fit_video(self, mode, source_ratio=None, *, aspect=None):
        stage = self.parentWidget()
        if not hasattr(self, "_ratio"):
            stage.installEventFilter(self)
        self._aspect_info = aspect if isinstance(aspect, VideoAspect) else None
        self._mode = mode
        if self._aspect_info:
            source_ratio, self._source = self._aspect_info.choose(mode)
        ratio = {"stretch": 0, "4:3": 4/3, "16:9": 16/9}.get(mode, source_ratio or 16/9)
        if getattr(self, "_ratio", None) != ratio:
            self._ratio = ratio
            self._fit(stage)
        else:
            self._schedule_trace()

    def _schedule_trace(self):
        if not diagnostics.enabled() or not self._aspect_info:
            self._last_geometry = None
            return
        if not hasattr(self, "_trace_timer"):
            self._trace_timer = QTimer(self, singleShot=True, interval=200)
            self._trace_timer.timeout.connect(self._trace_geometry)
        self._trace_timer.start()

    def _trace_geometry(self):
        info = self._aspect_info
        if not info or not diagnostics.enabled() or not self.isVisible():
            return
        stage = self.parentWidget()
        state = (info, self._mode, stage.size(), self.size())
        if state == getattr(self, "_last_geometry", None):
            return
        self._last_geometry = state
        diagnostics.trace("画面比例", 会话=info.user, 通道=info.channel,
                          主码流=info.main.label() if info.main else "未知",
                          子码流=info.sub.label() if info.sub else "未知",
                          当前="回放" if info.playback else ("子码流" if info.stream else "主码流"),
                          编码比例=f"{info.current.encoded:.4f}" if info.current else "未知",
                          显示比例=f"{self._ratio:.4f}" if self._ratio else "拉伸",
                          来源=self._source if self._mode in ("original", "encoded") else self._mode,
                          窗口=f"{stage.width()}×{stage.height()}",
                          视频区域=f"{self.width()}×{self.height()}")

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.Resize and watched is self.parentWidget():
            self._fit(watched)
        return super().eventFilter(watched, event)

    def _fit(self, stage):
        width, height = stage.width(), stage.height()
        ratio = self._ratio
        x = max(0, round((width - height * ratio) / 2)) if ratio else 0
        y = max(0, round((height - width / ratio) / 2)) if ratio else 0
        margins = QMargins(x, y, x, y)
        if stage.contentsMargins() != margins:
            stage.setContentsMargins(margins)
        self._schedule_trace()

    @property
    def zoom3d_active(self) -> bool:
        return self._zoom3d_mode

    def set_zoom3d_mode(self, enabled: bool) -> None:
        self._zoom3d_mode = enabled
        self._zoom3d_origin = None
        if self._zoom3d_band is not None:
            self._zoom3d_band.hide()
        self.setCursor(Qt.CursorShape.CrossCursor if enabled else Qt.CursorShape.ArrowCursor)

    def decoder_hwnd(self) -> int:
        widgets = [self]
        while (parent := widgets[-1].parentWidget()) is not None:
            widgets.append(parent)
        for widget in reversed(widgets):
            if (layout := widget.layout()) is not None:
                layout.activate()

        hwnd = int(self.winId())
        self._sync_native_geometry()
        return hwnd

    def _sync_native_geometry(self) -> None:
        native = self.windowHandle()
        if native is None or native.parent() is None:
            return
        parent = self.parentWidget()
        while parent is not None:
            if parent.windowHandle() is native.parent():
                # Qt can initially use the alien parent's coordinates when creating the HWND.
                native.setGeometry(QRect(self.mapTo(parent, QPoint()), self.size()))
                return
            parent = parent.parentWidget()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._sync_native_geometry()
        if hasattr(self, "_ratio"):
            self._schedule_trace()

    def hideEvent(self, event) -> None:
        if self._zoom3d_mode:
            self.set_zoom3d_mode(False)
            self.zoom3d_cancelled.emit()
        super().hideEvent(event)

    def _selection_rect(self, pos: QPoint) -> QRect:
        if self._zoom3d_origin is None:
            return QRect()
        return QRect(self._zoom3d_origin, pos).normalized().intersected(self.rect())

    def _show_band(self, rect: QRect) -> None:
        if rect.width() <= 0 or rect.height() <= 0:
            if self._zoom3d_band is not None:
                self._zoom3d_band.hide()
            return
        if self._zoom3d_band is None:
            # A top-level rubber band stays above the native decoder HWND.
            self._zoom3d_band = QRubberBand(QRubberBand.Shape.Rectangle)
        self._zoom3d_band.setGeometry(QRect(self.mapToGlobal(rect.topLeft()), rect.size()))
        self._zoom3d_band.show()

    def mousePressEvent(self, event) -> None:
        if self._zoom3d_mode:
            if event.button() == Qt.MouseButton.RightButton:
                self.set_zoom3d_mode(False)
                self.zoom3d_cancelled.emit()
            elif event.button() == Qt.MouseButton.LeftButton:
                self._zoom3d_origin = event.position().toPoint()
                self._show_band(QRect(self._zoom3d_origin, self._zoom3d_origin))
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._zoom3d_mode and self._zoom3d_origin is not None:
            self._show_band(self._selection_rect(event.position().toPoint()))
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if self._zoom3d_mode and self._zoom3d_origin is not None:
            if event.button() == Qt.MouseButton.LeftButton:
                rect = self._selection_rect(event.position().toPoint())
                self._zoom3d_origin = None
                if self._zoom3d_band is not None:
                    self._zoom3d_band.hide()
                if rect.width() >= 5 and rect.height() >= 5:
                    x1 = max(0, min(255, round(rect.left() * 255 / max(1, self.width()))))
                    y1 = max(0, min(255, round(rect.top() * 255 / max(1, self.height()))))
                    x2 = max(0, min(255, round(rect.right() * 255 / max(1, self.width()))))
                    y2 = max(0, min(255, round(rect.bottom() * 255 / max(1, self.height()))))
                    x2 = max(x2, min(255, x1 + 1))
                    y2 = max(y2, min(255, y1 + 1))
                    self.set_zoom3d_mode(False)
                    self.zoom3d_selected.emit(x1, y1, x2, y2)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:
        if self._zoom3d_mode:
            event.accept()
            return
        if event.button() == Qt.MouseButton.LeftButton:
            event.accept()
            self.double_clicked.emit()
        else:
            super().mouseDoubleClickEvent(event)
