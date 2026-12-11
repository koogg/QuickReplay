from __future__ import annotations

import subprocess
import sys
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtWidgets import QApplication, QMessageBox

from app.app_info import load_app_info
from app.config import AppConfig, ConfigStore, DEFAULT_LOG_RETENTION_DAYS, WallLayout
from app.hcnetsdk import HikSDK
from app.dahua_sdk import DahuaSDK
from app.device_sdk import DeviceSDK
from app.ffmpeg_helper import find_ffmpeg_executable
from app.runtime_logs import RuntimeLogs
from app.ui.icons import app_icon, icon
from app.ui.main_window import MainWindow
from app.ui.password_dialog import request_session
from app.ui.single_instance import SingleInstance
from app.ui.theme import DARK_QSS
from app.ui.wall_window import WallWindow


def data_directory() -> Path:
    entry = sys.executable if getattr(sys, "frozen", False) else __file__
    return Path(entry).resolve().parent / "Data"


def check_runtime(dahua: DahuaSDK) -> None:
    dahua.init()
    if app_icon().pixmap(32, 32).isNull() or icon("play-circle").pixmap(16, 16).isNull():
        raise RuntimeError("无法加载程序或菜单图标")
    ffmpeg = find_ffmpeg_executable()
    if ffmpeg is None:
        raise RuntimeError("未找到 FFmpeg")
    if getattr(sys, "frozen", False) and not Path(ffmpeg).is_relative_to(Path(__file__).resolve().parent):
        raise RuntimeError("未找到内置 FFmpeg")
    subprocess.run([ffmpeg, "-version"], check=True, capture_output=True,
                   timeout=15, creationflags=subprocess.CREATE_NO_WINDOW)


def load_session(store: ConfigStore) -> tuple[AppConfig | None, WallLayout | None, int]:
    try:
        config = store.load()
    except (OSError, ValueError) as exc:
        QMessageBox.critical(None, "配置加载失败", f"无法读取配置。\n{store.data_dir}\n{exc}")
        return None, None, 1
    authenticated, wall = request_session(None, config)
    if not authenticated:
        return None, None, 0
    if wall is not None:
        device_ids = {channel.device_id for channel in wall.channels}
        config = replace(
            config, devices=[device for device in config.devices if device.id in device_ids],
            open_password="", manage_password="", wall_layouts=[],
        )
    return config, wall, 0


def main() -> int:
    # Keep native decoder windows from turning adjacent Qt controls into HWNDs.
    QApplication.setAttribute(Qt.ApplicationAttribute.AA_DontCreateNativeWidgetSiblings)
    app = QApplication(sys.argv)
    title, version = load_app_info()
    app.setApplicationName(title)
    app.setApplicationVersion(version)
    app.setWindowIcon(app_icon())
    app.setStyle("Fusion")
    app.setStyleSheet(DARK_QSS)

    self_test = "--self-test" in sys.argv[1:]
    store = ConfigStore(data_directory())
    if self_test:
        return run_client(app, store, self_test=True)

    instance = SingleInstance(store.data_dir)
    try:
        if not instance.start():
            return 0
    except RuntimeError as exc:
        QMessageBox.warning(None, "QuickReplay 启动提示", str(exc))
        return 1
    try:
        return run_client(app, store, instance=instance)
    finally:
        instance.close()


def run_client(
    app: QApplication, store: ConfigStore, *, self_test: bool = False, instance: SingleInstance | None = None,
) -> int:
    config = None
    if not self_test:
        config, wall, exit_code = load_session(store)
        if config is None:
            return exit_code

    logs = RuntimeLogs(
        store.data_dir, app,
        retention_days=config.log_retention_days if config is not None else DEFAULT_LOG_RETENTION_DAYS,
    )
    logs.maintain()
    try:
        sdk = HikSDK(log_dir=logs.sdk_directory(datetime.now()))
        sdk.init()
    except Exception as exc:
        logs.write("ERROR", f"SDK 初始化失败：{exc}")
        if not self_test:
            QMessageBox.critical(None, "SDK 初始化失败", f"无法加载海康威视驱动包：\n{exc}")
        return 1

    logs.start(sdk)
    logs.write("INFO", f"海康 SDK {sdk.sdk_version_text()} · {sdk.sdk_lib_dir}")
    dahua = DahuaSDK()
    devices = DeviceSDK(sdk, dahua)
    try:
        if self_test:
            try:
                check_runtime(dahua)
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                logs.write("ERROR", f"运行环境自检失败：{exc}")
                return 1
            logs.write("INFO", "运行环境自检通过：海康、大华、图标和 FFmpeg")
            return 0
        while config is not None:
            logs.set_retention(config.log_retention_days)
            if wall is not None:
                win = WallWindow(devices, config, wall)
            else:
                win = MainWindow(
                    devices, store, config, logs,
                    admin_authenticated=config.wall_access_enabled, minimize_to_tray=True,
                )
            if instance is not None:
                instance.window = win
            win.show()
            exit_code = app.exec()
            switch_login = win.switch_login
            if instance is not None:
                instance.window = None
            win.deleteLater()
            QCoreApplication.sendPostedEvents(win, QEvent.Type.DeferredDelete)
            del win
            if not switch_login:
                return exit_code
            config, wall, exit_code = load_session(store)
        return exit_code
    finally:
        devices.cleanup()


if __name__ == "__main__":
    raise SystemExit(main())
