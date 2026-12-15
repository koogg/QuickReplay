from app.ui.icons import icon_path


DARK_QSS = """
QMainWindow, QDialog {
    background-color: #11151b;
    color: #e6edf3;
    font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
    font-size: 13px;
}

QWidget {
    color: #e6edf3;
}

QFrame#TopBar, QFrame#SidePanel, QFrame#ToolbarCard, QFrame#StatusPanel {
    background-color: #181e27;
    border: 1px solid #26303d;
    border-radius: 6px;
}

QPushButton {
    background-color: #212936;
    border: 1px solid #303b4a;
    border-radius: 5px;
    padding: 5px 12px;
    color: #e6edf3;
}

QPushButton:hover {
    background-color: #2b3647;
    border-color: #46576d;
}

QPushButton:pressed {
    background-color: #1c2430;
}

QPushButton:disabled {
    color: #6b7685;
    background-color: #181d25;
    border-color: #232a35;
}

QPushButton[accent="true"] {
    background-color: #1f6feb;
    border-color: #388bfd;
    color: #ffffff;
    font-weight: 600;
}

QPushButton[accent="true"]:hover {
    background-color: #388bfd;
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
    background-color: #0f141a;
    border: 1px solid #2c3746;
    border-radius: 5px;
    padding: 5px 8px;
    color: #e6edf3;
    selection-background-color: #1f6feb;
}

QComboBox QAbstractItemView {
    background-color: #151b24;
    color: #e6edf3;
    border: 1px solid #344257;
    padding: 2px;
    selection-background-color: #1f6feb;
    selection-color: #ffffff;
}

QComboBox QAbstractItemView::item {
    min-height: 25px;
    padding: 3px 8px;
}

QLineEdit:focus, QSpinBox:focus, QComboBox:focus, QDateTimeEdit:focus {
    border-color: #388bfd;
}

QTreeWidget, QTableWidget, QListWidget, QTextEdit {
    background-color: #0f141a;
    border: 1px solid #252e3a;
    border-radius: 5px;
    alternate-background-color: #141a22;
    gridline-color: #222b36;
}

QTreeWidget::item, QTableWidget::item, QListWidget::item {
    padding: 4px 6px;
}

QTreeWidget::item:selected, QTableWidget::item:selected, QListWidget::item:selected {
    background-color: #1f4d8c;
    color: #ffffff;
}

QScrollBar:vertical {
    background: #111720;
    width: 10px;
    margin: 0;
}

QScrollBar::handle:vertical {
    background: #34465e;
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
    background-color: #181e27;
}

QCalendarWidget QToolButton {
    background-color: #212936;
    padding: 4px;
    border-radius: 4px;
}

QCalendarWidget QAbstractItemView {
    background-color: #0f141a;
    alternate-background-color: #181e27;
    selection-background-color: #1f6feb;
    selection-color: #ffffff;
}

QHeaderView::section {
    background-color: #181e27;
    color: #9fb0c4;
    border: none;
    border-bottom: 1px solid #2a3442;
    border-right: 1px solid #222b36;
    padding: 6px 8px;
    font-weight: 600;
}

QProgressBar {
    background-color: #0f141a;
    border: 1px solid #2a3442;
    border-radius: 4px;
    text-align: center;
    color: #e6edf3;
    height: 18px;
}

QProgressBar::chunk {
    background-color: #238636;
    border-radius: 3px;
}

QScrollArea#ExportChannels {
    background-color: #0f141a;
    border: 1px solid #2c3746;
    border-radius: 5px;
}

QWidget#ExportChannelList {
    background-color: #0f141a;
}

QWidget#ExportChannelList QCheckBox {
    padding: 5px 7px;
    spacing: 8px;
    border: 1px solid transparent;
    border-radius: 5px;
}

QWidget#ExportChannelList QCheckBox:checked {
    background-color: #193558;
    color: #f3f8ff;
}

QWidget#ExportChannelList QCheckBox:focus {
    border-color: #83b7ff;
}

QCheckBox {
    spacing: 7px;
    padding: 2px 0;
}
QCheckBox:disabled {
    color: #8594a8;
}
QCheckBox::indicator, QAbstractItemView::indicator, QMenu::indicator {
    width: 15px;
    height: 15px;
    border: 1px solid #778da7;
    border-radius: 4px;
    background: #101822;
}
QCheckBox::indicator:hover, QAbstractItemView::indicator:hover {
    border-color: #96c7ff;
}
QCheckBox::indicator:checked, QAbstractItemView::indicator:checked, QMenu::indicator:checked {
    background: #216add;
    border-color: #6caaff;
    image: url("@CHECK_ICON@");
}
QCheckBox::indicator:indeterminate, QAbstractItemView::indicator:indeterminate {
    background: #285895;
    border-color: #6caaff;
    image: url("@PARTIAL_ICON@");
}
QCheckBox::indicator:disabled, QAbstractItemView::indicator:disabled, QMenu::indicator:disabled {
    background: #222e3d;
    border-color: #48576b;
}
QCheckBox::indicator:checked:disabled, QAbstractItemView::indicator:checked:disabled,
QMenu::indicator:checked:disabled {
    background: #395478;
    image: url("@CHECK_ICON@");
}
QCheckBox::indicator:focus {
    border-color: #b2d8ff;
}
QMessageBox#ClosePrompt QLabel#qt_msgbox_label {
    font-size: 15px;
    font-weight: 600;
    padding: 6px 0;
}
QMessageBox#ClosePrompt QCheckBox {
    color: #b5c5d9;
    padding: 6px 0 12px;
}
QMessageBox#ClosePrompt QPushButton {
    padding: 7px 14px;
}
QMessageBox#ClosePrompt QPushButton#ExitProgram {
    color: #ffaaa6;
}
QMessageBox#ClosePrompt QPushButton#ExitProgram:hover {
    background: #50262b;
    border-color: #ad4e56;
}
QWidget#ExportChannelList QCheckBox:disabled {
    color: #9fb0c4;
}

QDialog#RecordingExport QPushButton[accent="true"]:disabled {
    color: #8492a4;
    background-color: #181d25;
    border-color: #303b4a;
}

QSplitter::handle {
    background-color: #1e2530;
    width: 4px;
}

QMenu {
    background-color: #1b222c;
    border: 1px solid #323e4f;
    padding: 4px;
}

QMenu::item {
    padding: 6px 18px;
    border-radius: 4px;
}

QMenu::item:selected {
    background-color: #1f6feb;
}

QLabel[muted="true"] {
    color: #8b949e;
}

QDialog#SecuritySettings QTabWidget::pane {
    background-color: #151b24;
    border: 1px solid #303b4a;
    border-radius: 6px;
}

QWidget#AdminSecurityPage, QWidget#WallSecurityPage, QWidget#MigrationSecurityPage, QWidget#StartupSecurityPage {
    background-color: #151b24;
}

QDialog#SecuritySettings QTabBar::tab {
    background-color: #1b222e;
    color: #adbbcc;
    border: 1px solid #303b4a;
    border-top-left-radius: 5px;
    border-top-right-radius: 5px;
    padding: 8px 9px;
    margin-right: 2px;
}

QDialog#SecuritySettings QTabBar::tab:selected {
    background-color: #25344b;
    color: #ffffff;
    border-bottom: 2px solid #58a6ff;
}

QDialog#SecuritySettings QTabBar::tab:!selected:hover {
    background-color: #252e3c;
    color: #e6edf3;
}

QDialog#SecuritySettings QGroupBox {
    background-color: #1a222d;
    border: 1px solid #303b4a;
    border-radius: 6px;
    margin-top: 10px;
    padding-top: 8px;
}

QDialog#SecuritySettings QGroupBox::title {
    subcontrol-origin: margin;
    subcontrol-position: top left;
    left: 10px;
    padding: 0 6px;
    background-color: #151b24;
    color: #e6edf3;
    font-weight: 600;
}

QDialog#SecuritySettings QLabel[muted="true"] {
    color: #aebed1;
}

QDialog#SecuritySettings QLineEdit:disabled {
    background-color: #151b24;
    color: #8593a5;
}

QDialog#SecuritySettings QPushButton#RemoveManagePassword {
    color: #ffaba8;
    border-color: #57353a;
}

QDialog#SecuritySettings QPushButton#RemoveManagePassword:hover {
    background-color: #38252c;
    border-color: #a85f64;
}

QFrame#FilterPane {
    background: transparent;
    border: none;
}

QStatusBar {
    background-color: #181e27;
    border-top: 1px solid #26303d;
    color: #9fb0c4;
}

QStatusBar::item {
    border: none;
}

QStatusBar QLabel {
    color: #9fb0c4;
    padding: 2px 8px;
}
""".replace("@CHECK_ICON@", icon_path("checked").as_posix()).replace("@PARTIAL_ICON@", icon_path("partial").as_posix())
