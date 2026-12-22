from __future__ import annotations

import subprocess
import sys
import traceback
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from time import perf_counter
from typing import Callable

from PySide6.QtCore import QCoreApplication, QEvent, Qt, QLibraryInfo, QTranslator
from PySide6.QtWidgets import QApplication, QMessageBox

from app.app_info import load_app_info
from app.config import AppConfig, ConfigStore, DEFAULT_LOG_RETENTION_DAYS, WallLayout
from app.hcnetsdk import HikSDK
from app.dahua_sdk import DahuaSDK
from app.device_sdk import DeviceSDK
from app.ffmpeg_helper import find_ffmpeg_executable
from app import diagnostics
from app.runtime_logs import RuntimeLogs
from app.ui.icons import app_icon, icon
from app.ui.main_window import MainWindow
from app.ui.password_dialog import request_session
from app.ui.single_instance import SingleInstance
from app.stream_memory import StreamMemory
from app.ui.theme import apply_theme
from app.ui.wall_window import WallWindow


def data_directory() -> Path:
    entry = sys.executable if getattr(sys, "frozen", False) else __file__
    return Path(entry).resolve().parent / "Data"


def check_runtime(dahua: DahuaSDK, log: Callable[[str], None]) -> None:
    from app.device_import import HEADERS, _excel_rows, template_bytes

    log("正在检查设备导入模板")
    try:
        if list(_excel_rows(template_bytes())) != [list(HEADERS)]:
            raise ValueError("模板表头不匹配")
    except Exception as exc:
        raise RuntimeError("Excel 设备导入组件自检失败") from exc
    log("正在初始化大华 SDK")
    dahua.init()
    log("正在加载程序图标")
    if app_icon().pixmap(32, 32).isNull() or icon("play-circle").pixmap(16, 16).isNull():
        raise RuntimeError("无法加载程序或菜单图标")
    log("正在查找 FFmpeg")
    ffmpeg = find_ffmpeg_executable()
    if ffmpeg is None:
        raise RuntimeError("未找到 FFmpeg")
    if getattr(sys, "frozen", False) and not Path(ffmpeg).resolve().is_relative_to(Path(sys._MEIPASS).resolve()):
        raise RuntimeError(f"未找到内置 FFmpeg：{ffmpeg}")
    log(f"正在运行 FFmpeg：{ffmpeg}")
    try:
        result = subprocess.run([ffmpeg, "-version"], capture_output=True, text=True,
                                encoding="utf-8", errors="replace", timeout=15,
                                creationflags=subprocess.CREATE_NO_WINDOW)
    except subprocess.SubprocessError as exc:
        raise RuntimeError(f"无法运行 FFmpeg：{ffmpeg}：{exc}") from exc
    if result.returncode:
        detail = " ".join((result.stderr or result.stdout).strip().splitlines()[:3])
        raise RuntimeError(f"FFmpeg 自检失败（退出码 {result.returncode}）：{ffmpeg}：{detail}")


def load_session(store: ConfigStore) -> tuple[AppConfig | None, WallLayout | None, int]:
    try:
        config = store.load()
    except (OSError, ValueError) as exc:
        QMessageBox.critical(None, "配置加载失败", f"无法读取配置。\n{store.data_dir}\n{exc}")
        return None, None, 1
    apply_theme(config.theme)
    if config.account_mode:
        audit = RuntimeLogs(store.data_dir)
        authenticated, wall = request_session(None, config, audit=audit.write)
        if authenticated and not store.session_current():
            QMessageBox.warning(None, "登录已失效", "登录期间配置发生变化，请重新启动。")
            return None, None, 1
    else:
        authenticated, wall = request_session(None, config)
    if not authenticated:
        return None, None, 0
    if wall is not None:
        device_ids = {channel.device_id for channel in wall.channels}
        config = replace(
            config, devices=[device for device in config.devices if device.id in device_ids],
            viewers=(), patrol_targets=(), open_password="", manage_password="", layouts=[], default_layout="", wall_layouts=[], views=[], favorites=[], startup_view="", last_view="",
        )
    return config, wall, 0


def record_startup_failure(data_dir: Path) -> None:
    """Keep unexpected startup crashes in the client log; the release EXE has no console."""
    try:
        log_dir = data_dir / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        with (log_dir / f"client-{datetime.now():%Y-%m-%d}.log").open("a", encoding="utf-8") as log:
            log.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} [ERROR] 启动失败" + chr(10))
            traceback.print_exc(file=log)
    except OSError:
        pass


def main() -> int:
    data_dir = data_directory()
    try:
        return start(data_dir)
    except Exception:
        record_startup_failure(data_dir)
        if sys.stderr is not None:
            traceback.print_exc()
        return 1


def start(data_dir: Path) -> int:
    # Keep native decoder windows from turning adjacent Qt controls into HWNDs.
    QApplication.setAttribute(Qt.ApplicationAttribute.AA_DontCreateNativeWidgetSiblings)
    app = QApplication(sys.argv)
    translator = QTranslator(app)
    translated = translator.load("qtbase_zh_CN", QLibraryInfo.path(QLibraryInfo.LibraryPath.TranslationsPath))
    if translated:
        app.installTranslator(translator)
    if "--self-test" in sys.argv and (not translated or app.translate("QPlatformTheme", "Save") != "保存"):
        raise RuntimeError("Qt 简体中文翻译加载失败")
    title, version = load_app_info()
    app.setApplicationName(title)
    app.setApplicationVersion(version)
    app.setWindowIcon(app_icon())
    app.setStyle("Fusion")
    apply_theme("dark")

    self_test = "--self-test" in sys.argv[1:]
    store = ConfigStore(data_dir)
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
    # Normal sessions initialize each native library on the first login worker.
    sdk = HikSDK(log_dir=logs.sdk_directory(datetime.now()))
    logs.start(sdk)
    dahua = DahuaSDK()
    devices = DeviceSDK(sdk, dahua, log=logs.write)
    devices.stream_memory = StreamMemory(None if self_test else store.data_dir / "streams.dat", logs.write)
    try:
        if self_test:
            try:
                sdk.warm_preview()
                if sdk.sdk_version_text() != "V6.1.11.40":
                    raise RuntimeError(f"海康运行库版本不符，实际加载 {sdk.sdk_version_text()}")
                logs.write("INFO", f"海康 SDK {sdk.sdk_version_text()} · {sdk.sdk_lib_dir}")
                check_runtime(dahua, lambda message: logs.write("INFO", message))
            except (OSError, RuntimeError, ValueError, AttributeError, subprocess.SubprocessError) as exc:
                logs.write("ERROR", f"运行环境自检失败：{exc}")
                return 1
            logs.write("INFO", "运行环境自检通过：海康、大华、图标和 FFmpeg")
            return 0
        while config is not None:
            window_started = perf_counter()
            logs.set_retention(config.log_retention_days)
            diagnostics.configure(logs, config.debug_mode)
            devices.configure_video(config.preview_buffer, config.hardware_decode)
            if wall is not None:
                win = WallWindow(devices, config, wall, session_current=store.session_current)
            else:
                win = MainWindow(
                    devices, store, config, logs,
                    admin_authenticated=config.wall_access_enabled, minimize_to_tray=True,
                )
            if instance is not None:
                instance.window = win
            win.show()
            logs.write('INFO', f'{type(win).__name__} 窗口初始化至显示请求 {(perf_counter() - window_started) * 1000:.0f} ms')
            devices.warm_preview(config.devices)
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
        try:
            devices.stream_memory.close()
        finally:
            try:
                devices.cleanup()
            finally:
                logs.close()


if __name__ == "__main__":
    raise SystemExit(main())
