"""Machine-local window preferences, kept out of transferable device configuration."""
from PySide6.QtCore import Qt


class WindowState:
    def __init__(self, settings):
        self.settings = settings

    def _number(self, name, default, minimum, maximum):
        try:
            value = int(self.settings.value("window/" + name, default))
        except (ValueError, TypeError, OverflowError):
            value = default
        return max(minimum, min(maximum, value))

    def restore(self, window):
        if self.settings is None:
            return
        screen = window.screen().availableGeometry()
        width = self._number("width", 1380, 640, screen.width())
        height = self._number("height", 860, 480, screen.height())
        window.resize(width, height)
        left = window.side_panel
        side = self._number("sidebar", 300, left.minimumWidth(), left.maximumWidth())
        window.main_split.setSizes([side, max(1, width - side)])
        if self.settings.value("window/maximized") == "1":
            window.setWindowState(window.windowState() | Qt.WindowState.WindowMaximized)

    def restore_details(self, panel):
        if self.settings is None:
            return
        side = panel.details_pane
        width = self._number("details", 320, side.minimumWidth(), side.maximumWidth())
        panel.details_splitter.setSizes([max(1, panel.window().width() - width), width])

    def save(self, window, panel):
        if self.settings is None or window.isFullScreen() or window.isMinimized():
            return
        size = window.normalGeometry().size() if window.isMaximized() else window.size()
        if size.isValid() and not size.isEmpty():
            self.settings.setValue("window/width", size.width())
            self.settings.setValue("window/height", size.height())
        self.settings.setValue("window/maximized", "1" if window.isMaximized() else "0")
        if not window.side_panel.isHidden() and window.side_panel.width() > 0:
            self.settings.setValue("window/sidebar", window.side_panel.width())
        if panel and not panel.details_pane.isHidden() and panel.details_pane.width() > 0:
            self.settings.setValue("window/details", panel.details_pane.width())
        self.settings.sync()
