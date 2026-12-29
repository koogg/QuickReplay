from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QApplication

from app.ui.icons import icon_path, refresh_icons

# P-065 slate surfaces and P-061 blue actions, dark / light.
_COLORS = {
    "videoIdle": ("#0b0e13", "#f4f8fc"),
    "videoHeader": ("#161c24", "#e1ebf5"),
    "window": ("#0e1927", "#f0f4f8"),
    "panel": ("#152639", "#ffffff"),
    "input": ("#0f141a", "#ffffff"),
    "alt": ("#132233", "#f4f8fc"),
    "button": ("#20364d", "#edf3f9"),
    "hover": ("#294661", "#d9e9f9"),
    "line": ("#304962", "#c1cfdd"),
    "dim": ("#181d25", "#e6edf4"),
    "edge": ("#496582", "#9aafc3"),
    "text": ("#eaf2fc", "#102a43"),
    "muted": ("#aec3da", "#334e68"),
    "inactive": ("#8594a8", "#617890"),
    "blue": ("#1669d9", "#0056b3"),
    "blueHover": ("#287ae3", "#064d99"),
    "focus": ("#7cbeff", "#2673c1"),
    "selected": ("#1f5289", "#185d9e"),
    "tint": ("#193558", "#dcecff"),
    "warning": ("#ffaaa6", "#ad2430"),
    "warningFill": ("#50262b", "#ffe7e5"),
    "warningLine": ("#ad4e56", "#dd8581"),
}


_STYLE = """
QToolTip {
    background: @panel@;
    color: @text@;
    border: 1px solid @line@;
    padding: 5px;
}
QMainWindow, QDialog {
    background-color: @window@;
    color: @text@;
    font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
    font-size: 13px;
}

QWidget {
    color: @text@;
    selection-color: #ffffff;
}

QFrame#VideoSlot {
    background-color: @videoIdle@;
    border: 1px solid @line@;
}
QWidget#VideoHeader, QLabel#PlaybackCaption {
    background-color: @videoHeader@;
    border-bottom: 1px solid @line@;
}
QLabel#PlaybackCaption {
    padding: 4px 8px;
}
QLabel#VideoTitle {
    color: @text@;
    font-size: 12px;
}
QLabel#VideoSound {
    color: @focus@;
    font-size: 11px;
}
QWidget#VideoHeader QPushButton {
    background-color: @panel@;
    color: @text@;
    border: 1px solid @edge@;
    border-radius: 4px;
}
QWidget#VideoHeader QPushButton:hover, QWidget#VideoHeader QPushButton:pressed {
    background-color: @hover@;
    border-color: @focus@;
}
QLabel#VideoPlaceholder, QLabel#PlaybackPlaceholder {
    background-color: @videoIdle@;
    color: @muted@;
    font-size: 12px;
}
QLabel#PlaybackPlaceholder {
    padding: 16px;
}
QLabel#VideoPlaceholder[error="true"] {
    color: @warning@;
}

QFrame#TopBar, QFrame#SidePanel, QFrame#ToolbarCard, QFrame#StatusPanel {
    background-color: @panel@;
    border: 1px solid @line@;
    border-radius: 6px;
}

QPushButton {
    background-color: @button@;
    border: 1px solid @line@;
    border-radius: 5px;
    padding: 5px 12px;
    color: @text@;
}

QPushButton:hover {
    background-color: @hover@;
    border-color: @edge@;
}

QPushButton:pressed {
    background-color: @hover@;
}

QPushButton:disabled {
    color: @inactive@;
    background-color: @dim@;
    border-color: @dim@;
}

QPushButton[accent="true"] {
    background-color: @blue@;
    border-color: @blueHover@;
    color: #ffffff;
    font-weight: 600;
}

QPushButton[accent="true"]:hover {
    background-color: @blueHover@;
}

QPushButton[danger="true"] {
    background-color: #7d2428;
    border-color: #a43237;
    color: #ffffff;
}

QPushButton[danger="true"]:hover {
    background-color: #9d2e33;
}

QLineEdit, QSpinBox, QComboBox, QDateTimeEdit, QDateEdit, QTimeEdit {
    background-color: @input@;
    border: 1px solid @line@;
    border-radius: 5px;
    padding: 5px 8px;
    color: @text@;
    selection-background-color: @blue@;
}

QComboBox QAbstractItemView {
    background-color: @panel@;
    color: @text@;
    border: 1px solid @line@;
    padding: 2px;
    selection-background-color: @blue@;
    selection-color: #ffffff;
}

QComboBox QAbstractItemView::item {
    min-height: 25px;
    padding: 3px 8px;
}

QLineEdit:focus, QSpinBox:focus, QComboBox:focus, QDateTimeEdit:focus {
    border-color: @blueHover@;
}

QTreeWidget, QTableWidget, QListWidget, QTextEdit {
    background-color: @input@;
    border: 1px solid @line@;
    border-radius: 5px;
    alternate-background-color: @alt@;
    gridline-color: @line@;
}

QTreeWidget::item, QTableWidget::item, QListWidget::item {
    padding: 4px 6px;
}

QTreeWidget#channelTree::item {
    padding: 4px 3px 4px 2px;
}

QTreeWidget::item:selected, QTableWidget::item:selected, QListWidget::item:selected {
    background-color: @selected@;
    color: #ffffff;
}

QScrollBar:vertical {
    background: @window@;
    width: 10px;
    margin: 0;
}

QScrollBar::handle:vertical {
    background: @edge@;
    border-radius: 3px;
    min-height: 24px;
}

QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
    height: 0;
}

QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {
    background: none;
}

QCalendarWidget QWidget#qt_calendar_navigationbar {
    background-color: @panel@;
}

QCalendarWidget QToolButton {
    background-color: @button@;
    padding: 4px;
    border-radius: 4px;
}

QCalendarWidget QAbstractItemView {
    background-color: @input@;
    alternate-background-color: @panel@;
    selection-background-color: @blue@;
    selection-color: #ffffff;
}

QHeaderView::section {
    background-color: @panel@;
    color: @muted@;
    border: none;
    border-bottom: 1px solid @line@;
    border-right: 1px solid @line@;
    padding: 6px 8px;
    font-weight: 600;
}

QProgressBar {
    background-color: @input@;
    border: 1px solid @line@;
    border-radius: 4px;
    text-align: center;
    color: @text@;
    height: 18px;
}

QProgressBar::chunk {
    background-color: #238636;
    border-radius: 3px;
}

QScrollArea#ExportChannels {
    background-color: @input@;
    border: 1px solid @line@;
    border-radius: 5px;
}

QWidget#ExportChannelList {
    background-color: @input@;
}

QWidget#ExportChannelList QProgressBar {
    border: none;
    border-radius: 2px;
    background-color: @line@;
}
QWidget#ExportChannelList QProgressBar::chunk {
    border-radius: 2px;
    background-color: @focus@;
}

QWidget#ExportChannelList QCheckBox {
    padding: 5px 7px;
    spacing: 8px;
    border: 1px solid transparent;
    border-radius: 5px;
}

QWidget#ExportChannelList QCheckBox:checked {
    background-color: @tint@;
    color: @text@;
}

QWidget#ExportChannelList QCheckBox:focus {
    border-color: @focus@;
}

QCheckBox {
    spacing: 7px;
    padding: 2px 0;
}
QCheckBox:disabled {
    color: @inactive@;
}
QCheckBox::indicator, QAbstractItemView::indicator, QMenu::indicator {
    width: 15px;
    height: 15px;
    border: 1px solid #778da7;
    border-radius: 4px;
    background: @input@;
}
QCheckBox::indicator:hover, QAbstractItemView::indicator:hover {
    border-color: @focus@;
}
QCheckBox::indicator:checked, QAbstractItemView::indicator:checked, QMenu::indicator:checked {
    background: @blue@;
    border-color: @focus@;
    image: url("@CHECK_ICON@");
}
QCheckBox::indicator:indeterminate, QAbstractItemView::indicator:indeterminate {
    background: #285895;
    border-color: @focus@;
    image: url("@PARTIAL_ICON@");
}
QCheckBox::indicator:disabled, QAbstractItemView::indicator:disabled, QMenu::indicator:disabled {
    background: @dim@;
    border-color: @edge@;
}
QCheckBox::indicator:checked:disabled, QAbstractItemView::indicator:checked:disabled,
QMenu::indicator:checked:disabled {
    background: #395478;
    image: url("@CHECK_ICON@");
}
QCheckBox::indicator:focus {
    border-color: @focus@;
}
QMessageBox#ClosePrompt QLabel#qt_msgbox_label {
    font-size: 15px;
    font-weight: 600;
    padding: 6px 0;
}
QMessageBox#ClosePrompt QCheckBox {
    color: @muted@;
    padding: 6px 0 12px;
}
QMessageBox#ClosePrompt QPushButton {
    padding: 7px 14px;
}
QMessageBox#ClosePrompt QPushButton#ExitProgram {
    color: @warning@;
}
QMessageBox#ClosePrompt QPushButton#ExitProgram:hover {
    background: @warningFill@;
    border-color: @warningLine@;
}
QWidget#ExportChannelList QCheckBox:disabled {
    color: @muted@;
}

QDialog#RecordingExport QPushButton[accent="true"]:disabled {
    color: @inactive@;
    background-color: @dim@;
    border-color: @line@;
}

QSplitter::handle {
    background-color: @line@;
    width: 4px;
}
QSplitter::handle:hover, QSplitter::handle:pressed {
    background-color: @blue@;
}

QMenu {
    background-color: @panel@;
    border: 1px solid @line@;
    padding: 4px;
}

QMenu::item {
    padding: 6px 18px;
    border-radius: 4px;
}

QMenu::item:selected {
    color: #ffffff;
    background-color: @blue@;
}

QLabel[muted="true"] {
    color: @muted@;
}

QDialog#SecuritySettings QTabWidget::pane {
    background-color: @panel@;
    border: 1px solid @line@;
    border-radius: 6px;
}

QWidget#AdminSecurityPage, QWidget#MigrationSecurityPage, QWidget#StartupSecurityPage {
    background-color: @panel@;
}

QDialog#SecuritySettings QTabBar::tab {
    background-color: @button@;
    color: @muted@;
    border: 1px solid @line@;
    border-top-left-radius: 5px;
    border-top-right-radius: 5px;
    padding: 8px 9px;
    margin-right: 2px;
}

QDialog#SecuritySettings QTabBar::tab:selected {
    background-color: @hover@;
    color: @text@;
    border-bottom: 2px solid #58a6ff;
}

QDialog#SecuritySettings QTabBar::tab:!selected:hover {
    background-color: @hover@;
    color: @text@;
}

QDialog#SecuritySettings QGroupBox {
    background-color: @panel@;
    border: 1px solid @line@;
    border-radius: 6px;
    margin-top: 10px;
    padding-top: 8px;
}

QDialog#SecuritySettings QGroupBox::title {
    subcontrol-origin: margin;
    subcontrol-position: top left;
    left: 10px;
    padding: 0 6px;
    background-color: @panel@;
    color: @text@;
    font-weight: 600;
}

QDialog#SecuritySettings QLabel[muted="true"] {
    color: @muted@;
}

QDialog#SecuritySettings QLineEdit:disabled {
    background-color: @panel@;
    color: @inactive@;
}

QDialog#SecuritySettings QPushButton#RemoveManagePassword {
    color: @warning@;
    border-color: @warningLine@;
}

QDialog#SecuritySettings QPushButton#RemoveManagePassword:hover {
    background-color: @warningFill@;
    border-color: @warningLine@;
}

QFrame#FilterPane {
    background: transparent;
    border: none;
}

QStatusBar {
    background-color: @panel@;
    border-top: 1px solid @line@;
    color: @muted@;
}

QStatusBar::item {
    border: none;
}

QStatusBar QLabel {
    color: @muted@;
    padding: 2px 8px;
}
""".replace("@CHECK_ICON@", icon_path("checked").as_posix()).replace("@PARTIAL_ICON@", icon_path("partial").as_posix())

def _stylesheet(index):
    sheet = _STYLE
    for token, pair in _COLORS.items():
        sheet = sheet.replace(f"@{token}@", pair[index])
    return sheet


DARK_QSS = _stylesheet(0)
LIGHT_QSS = _stylesheet(1)


def is_light():
    app = QApplication.instance()
    return app is not None and app.property("theme") == "light"


def status_color(color):
    if not is_light():
        return color
    return {"#3fb950": "#147444", "#8b949e": "#526a80", "#6e7681": "#62798d",
            "#d29922": "#945600", "#f85149": "#b42330", "#79c0ff": "#0056b3"}.get(color, color)


def apply_theme(name):
    app = QApplication.instance()
    if app is None or app.property("theme") == name:
        return
    app.setProperty("theme", name)
    light = name == "light"
    palette = QPalette()
    for role, token in (("Window", "window"), ("Base", "input"), ("AlternateBase", "alt"),
                        ("Text", "text"), ("WindowText", "text"), ("Button", "button"),
                        ("ButtonText", "text"), ("PlaceholderText", "inactive"), ("Highlight", "blue")):
        palette.setColor(getattr(QPalette.ColorRole, role), QColor(_COLORS[token][light]))
    palette.setColor(QPalette.ColorRole.HighlightedText, QColor("#ffffff"))
    app.setPalette(palette)
    refresh_icons(app)
    app.setStyleSheet(LIGHT_QSS if light else DARK_QSS)
