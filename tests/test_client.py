from __future__ import annotations

import ctypes
from ctypes import wintypes
import gc
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import xml.etree.ElementTree as ET
from dataclasses import replace
from datetime import datetime, time as dt_time, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from PySide6.QtCore import QEvent, QPoint, Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication, QDialog, QDialogButtonBox, QLineEdit, QListWidget, QMenu, QMessageBox, QScrollArea, QSystemTrayIcon,
)

from app.app_info import load_app_info
from app.stream_memory import StreamMemory
from app.config import AUTO_STREAM, AppConfig, ConfigStore, DeviceConfig, WallChannel, WallLayout
from app.security import hash_password, verify_password
from app.ffmpeg_helper import find_ffmpeg_executable, remux_to_mp4
from app.hcnetsdk import (
    EXCEPTION_PLAYBACK,
    ChannelInfo,
    ChannelMotionState,
    HikSDK,
    HikSDKError,
    LoginResult,
    NET_DVR_DEVICEINFO_V30,
    NET_DVR_DEVICEINFO_V40,
    NET_DVR_FILECOND_V40,
    NET_DVR_FINDDATA_V40,
    NET_DVR_GET_STREAM_UNION,
    NET_DVR_IPPARACFG_V40,
    NET_DVR_ISFINDING,
    NET_DVR_PICCFG_V30,
    NET_DVR_PLAYCOND,
    NET_DVR_POINT_FRAME,
    NET_DVR_PREVIEWINFO,
    NET_DVR_STREAM_MODE,
    NET_DVR_TIME,
    NET_DVR_USER_LOGIN_INFO,
    NET_DVR_VOD_PARA,
    NET_DVR_XML_CONFIG_INPUT,
    NET_DVR_XML_CONFIG_OUTPUT,
    RecordSegment,
    decode_device_text,
)
from app.runtime_logs import RuntimeLogs
from app.ui.channel_order_dialog import ChannelOrderDialog
from app.device_sdk import DeviceSDK
from app.device_manager import DeviceManager
from app.dahua_sdk import DahuaSDK, _DeviceInfo, _LoginIn, _LoginOut, _Record, _Time, _TimeEx
from app.ui.device_dialog import DeviceDialog
from app.ui.device_order_dialog import DeviceOrderDialog
from app.ui.device_time_dialog import DeviceTimeDialog
from app.ui.export_dialog import ExportDialog
from app.ui.main_window import MainWindow
from app.ui.motion_dialog import motion_error_text
from app.ui.password_dialog import SecurityDialog, _PasswordPrompt, request_session
from app.ui.ptz_dialog import PtzDialog
from app.ui.single_instance import SingleInstance
from app.ui.theme import DARK_QSS
from app.ui.video_grid import SlotAssignment, VideoGridWidget
from app.ui.video_surface import VideoSurface
from app.ui.view_dialog import ViewEditor
from app.config import Viewer, client_config
from main import check_runtime, data_directory, load_session


def simulate_remux(source, destination, **kwargs):
    destination.write_bytes(source.read_bytes())
    return True, "测试封装成功"


class SimulatedSDK:
    def export_identity(self, user):
        return "simulated-recorder"

    def __init__(self):
        self.live = {}
        self.logins = []
        self.names = {}
        self.sounding = set()
        self.playback_starts = []
        self.seeks = []
        self.first_search = threading.Event()
        self.release_search = threading.Event()
        self.next_handle = 0

    def login(self, *args):
        self.logins.append(args[0])
        channels = [ChannelInfo(32 + n, self.names.get(32 + n, f"通道{n}"), display_index=n) for n in range(1, 67)]
        return LoginResult(1, "test", 0, 1, len(channels), 33, channels)

    def start_realplay(self, _user, channel, _hwnd, *, stream_type):
        self.next_handle += 1
        self.live[self.next_handle] = (channel, stream_type)
        return self.next_handle

    def set_preview_sound(self, handle, enabled):
        assert handle in self.live
        if enabled:
            self.sounding.add(handle)
        else:
            self.sounding.remove(handle)

    def stop_realplay(self, handle):
        assert handle not in self.sounding
        self.live.pop(handle)

    def find_recordings(self, _user, channel, start, end):
        if channel == 34 and start.date() == end.date():
            self.first_search.set()
            self.release_search.wait(3)
        return [RecordSegment("test", datetime.combine(start.date(), dt_time(9)),
                              datetime.combine(start.date(), dt_time(10)), 1024, 0, False)]

    def start_playback_by_time(self, _user, channel, start, end, _hwnd):
        self.playback_starts.append((channel, start, end))
        self.next_handle += 1
        return self.next_handle

    def playback_seek_time(self, _handle, target):
        self.seeks.append(target)

    def playback_control(self, _handle, _command):
        pass

    def playback_osd_time(self, _handle):
        return None

    def playback_progress(self, _handle):
        return 0

    def stop_playback(self, _handle):
        pass

    def logout(self, _user):
        pass

    def cleanup(self):
        pass


class TestSurveillanceClient(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        QApplication.setAttribute(Qt.ApplicationAttribute.AA_DontCreateNativeWidgetSiblings)
        cls._owns_app = QApplication.instance() is None
        cls.qapp = QApplication.instance() or QApplication([])
        if cls._owns_app:
            cls.addClassCleanup(cls._shutdown_application)

    def setUp(self) -> None:
        if self._owns_app:
            # Run after the test's own cleanups. Closed widgets can still own
            # native video surfaces and reference cycles through Qt signals.
            self.addCleanup(self._dispose_test_windows)

    def _dispose_test_windows(self) -> None:
        for widget in self.qapp.topLevelWidgets():
            if widget.parent() is None and isinstance(widget, (QDialog, MainWindow, VideoGridWidget)):
                widget.deleteLater()
        self.qapp.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    @classmethod
    def _shutdown_application(cls) -> None:
        # Dispose native windows on the GUI thread while Python and Qt are
        # still fully initialized. Cleanup failures must precede unittest's OK.
        cls.qapp.closeAllWindows()
        gc.collect()
        cls.qapp.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        cls.qapp.shutdown()
        cls.qapp = None

    def test_main_window_closes_to_tray_and_exits_from_tray_menu(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            window = MainWindow(
                SimulatedSDK(), ConfigStore(Path(tmp)), AppConfig(auto_connect_on_start=False, close_action="tray"),
                minimize_to_tray=True,
            )
            try:
                with (
                    patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=True),
                    patch.object(QApplication, "quit") as quit_app,
                    patch.object(window.device_manager, "shutdown", wraps=window.device_manager.shutdown) as shutdown,
                ):
                    window.showMaximized()
                    self.assertFalse(window.close())
                    self.assertFalse(window.isVisible())
                    self.assertTrue(window._tray_icon.isVisible())
                    shutdown.assert_not_called()
                    quit_app.assert_not_called()

                    window._tray_icon.activated.emit(QSystemTrayIcon.ActivationReason.Trigger)
                    self.assertTrue(window.isVisible())
                    self.assertTrue(window.isMaximized())
                    self.assertFalse(window._tray_icon.isVisible())

                    window.close()
                    window._tray_icon.contextMenu().actions()[-1].trigger()
                    shutdown.assert_called_once()
                    quit_app.assert_called_once()
                    self.assertFalse(window._tray_icon.isVisible())
            finally:
                if not window._closing:
                    window._exit_requested = True
                    window.close()

    def test_second_launch_restores_existing_window_before_login(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            instance = SingleInstance(data_dir)
            self.assertTrue(instance.start())
            window = MainWindow(
                SimulatedSDK(), ConfigStore(data_dir), AppConfig(auto_connect_on_start=False, close_action="tray"),
                minimize_to_tray=True,
            )
            instance.window = window
            try:
                with patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=True):
                    window.showMaximized()
                    self.assertFalse(window.close())
                    script = (
                        "import sys; from pathlib import Path; from unittest.mock import patch; import main\n"
                        "with patch('main.data_directory', return_value=Path(sys.argv[1])), "
                        "patch('main.load_session', side_effect=AssertionError('duplicate login')):\n"
                        "    raise SystemExit(main.main())\n"
                    )
                    result = subprocess.run(
                        [sys.executable, "-X", "utf8", "-c", script, tmp],
                        capture_output=True, text=True, encoding="utf-8", timeout=10,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self._wait_until(window.isVisible)
                    self.assertTrue(window.isMaximized())
                    self.assertFalse(window._tray_icon.isVisible())
            finally:
                window._switch_login()
                instance.close()

            reopened = SingleInstance(data_dir)
            try:
                self.assertTrue(reopened.start())
            finally:
                reopened.close()

    def test_sdk_struct_sizes(self) -> None:
        expected = {
            NET_DVR_USER_LOGIN_INFO: 416,
            NET_DVR_DEVICEINFO_V30: 80,
            NET_DVR_DEVICEINFO_V40: 344,
            NET_DVR_GET_STREAM_UNION: 492,
            NET_DVR_STREAM_MODE: 496,
            NET_DVR_IPPARACFG_V40: 50792,
            NET_DVR_PREVIEWINFO: 288,
            NET_DVR_VOD_PARA: 168,
            NET_DVR_PLAYCOND: 116,
            NET_DVR_FILECOND_V40: 160,
            NET_DVR_FINDDATA_V40: 320,
            NET_DVR_XML_CONFIG_INPUT: 72,
            NET_DVR_XML_CONFIG_OUTPUT: 72,
        }
        for cls_type, size in expected.items():
            self.assertEqual(ctypes.sizeof(cls_type), size, msg=cls_type.__name__)

    def test_device_text_decoding_handles_utf8_gbk_and_ambiguous_names(self) -> None:
        names = ("测试通道", "大门", "仓库", "办公区", "网络", "录像机", "隆路", "楼", "1楼", "忙", "一楼东门")
        for name in names:
            with self.subTest(name=name, encoding="utf-8"):
                self.assertEqual(decode_device_text(name.encode("utf-8")), name)
            with self.subTest(name=name, encoding="gbk"):
                self.assertEqual(decode_device_text(name.encode("gbk")), name)
        self.assertEqual(decode_device_text("Café".encode("utf-8")), "Café")
        self.assertEqual(decode_device_text("Café".encode("gbk")), "Café")
        self.assertEqual(decode_device_text(b" Gate\x00ignored"), "Gate")
        self.assertEqual(decode_device_text(b"\xef\xbb\xbf" + "大门".encode("utf-8")), "大门")
        self.assertEqual(decode_device_text(b"\x80\x80"), "\ufffd\ufffd")
        self.assertEqual(decode_device_text(b""), "")

    def test_isapi_xml_parsing_respects_declared_and_legacy_charsets(self) -> None:
        def channel_name(root):
            return next(elem.text for elem in root.iter() if elem.tag == "name")

        utf8_doc = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            "<Channels><Channel><name>隆路</name></Channel></Channels>"
        ).encode("utf-8")
        gbk_declared = (
            '<?xml version="1.0" encoding="GBK"?>'
            "<Channels><Channel><name>隆路</name></Channel></Channels>"
        ).encode("gbk")
        gbk_plain = "<Channels><Channel><name>仓库</name></Channel></Channels>".encode("gbk")
        self.assertEqual(channel_name(HikSDK._parse_isapi_xml(utf8_doc)), "隆路")
        self.assertEqual(channel_name(HikSDK._parse_isapi_xml(gbk_declared + b"\x00\x00")), "隆路")
        self.assertEqual(channel_name(HikSDK._parse_isapi_xml(gbk_plain)), "仓库")
        self.assertIsNone(HikSDK._parse_isapi_xml(b"\x00"))
        self.assertIsNone(HikSDK._parse_isapi_xml(b"<broken>"))

    def test_hik_isapi_name_query_stops_once_all_channels_are_covered(self) -> None:
        sdk = HikSDK()
        sdk._dll = Mock()
        sdk._initialized = True
        document = (
            "<InputProxyChannelList>"
            "<InputProxyChannel><id>1</id><name>大门</name></InputProxyChannel>"
            "<InputProxyChannel><id>2</id><name>仓库</name></InputProxyChannel>"
            "</InputProxyChannelList>"
        )
        with patch.object(sdk, "_get_isapi_xml", side_effect=lambda _user, _request: ET.fromstring(document)) as read:
            names = sdk._query_isapi_channel_names(17, frozenset({1, 2}))
        self.assertEqual(names, {1: "大门", 2: "仓库"})
        read.assert_called_once()

    def test_hik_channel_motion_reads_and_writes_piccfg(self) -> None:
        sdk = HikSDK()
        sdk._dll = Mock()
        sdk._initialized = True
        stored = NET_DVR_PICCFG_V30()
        stored.dwSize = ctypes.sizeof(NET_DVR_PICCFG_V30)
        ctypes.memmove(stored.sChanName, "大门".encode("gbk"), len("大门".encode("gbk")))
        stored.struMotion.byEnableHandleMotion = 0
        stored.struMotion.byEnableDisplay = 1
        stored.struMotion.byMotionSensitive = 2
        calls = []

        def read_cfg(_user, command, channel, output, size, returned):
            calls.append(("get", command, channel))
            ctypes.memmove(output, ctypes.byref(stored), size)
            returned._obj.value = size
            return True

        def write_cfg(_user, command, channel, buffer, size):
            calls.append(("set", command, channel))
            ctypes.memmove(ctypes.byref(stored), buffer, size)
            return True

        sdk._dll.NET_DVR_GetDVRConfig.side_effect = read_cfg
        sdk._dll.NET_DVR_SetDVRConfig.side_effect = write_cfg

        state = sdk.get_channel_motion(17, 33)
        self.assertEqual((state.enabled, state.display, state.sensitivity), (False, True, 2))

        state = sdk.set_channel_motion(17, 33, enable_motion=True, enable_display=False)
        self.assertEqual((state.enabled, state.display, state.sensitivity), (True, False, 2))
        self.assertEqual(bytes(stored.sChanName).split(b"\x00", 1)[0], "大门".encode("gbk"))
        self.assertEqual(
            calls[:3],
            [("get", 1002, 33), ("get", 1002, 33), ("set", 1003, 33)],
        )
        self.assertGreaterEqual(len(calls), 4)

    def test_rename_routes_to_native_session(self):
        hik, dahua = Mock(), Mock()
        router = DeviceSDK(hik, dahua)
        for backend, native, number in [(hik, 17, 33), (dahua, 19, 0)]:
            handle = router._register(backend, native)
            router.set_channel_name(handle, number, "厂区")
            backend.set_channel_name.assert_called_once_with(native, number, "厂区")

    def test_rename_hik_preserves_picture_and_checks_result(self):
        sdk = HikSDK()
        sdk._initialized = True
        sdk._dll = Mock()
        sdk._charsets[17] = 6
        stored = NET_DVR_PICCFG_V30()
        stored.dwSize = ctypes.sizeof(stored)
        stored.struMotion.byMotionSensitive = 5
        stored.dwShowChanName = 1

        def read(user, cmd, number, buf, size, returned):
            self.assertEqual((user, cmd, number), (17, 1002, 33))
            ctypes.memmove(buf, ctypes.byref(stored), size)
            returned._obj.value = size
            return True

        def write(user, cmd, number, buf, size):
            self.assertEqual((user, cmd, number), (17, 1003, 33))
            ctypes.memmove(ctypes.byref(stored), buf, size)
            return True

        sdk._dll.NET_DVR_GetDVRConfig.side_effect = read
        setter = sdk._dll.NET_DVR_SetDVRConfig
        setter.side_effect = write
        sdk.set_channel_name(17, 33, "仓库入口")
        self.assertEqual(bytes(stored.sChanName).rstrip(b"\0"), "仓库入口".encode())
        self.assertEqual((stored.struMotion.byMotionSensitive, stored.dwShowChanName), (5, 1))
        with self.assertRaises(ValueError):
            sdk.set_channel_name(17, 33, "门" * 11)
        setter.assert_called_once()
        sdk._dll.NET_DVR_GetDVRConfig.side_effect = None
        with self.assertRaisesRegex(RuntimeError, "不完整"):
            sdk.set_channel_name(17, 33, "新名称")
        setter.assert_called_once()
        sdk._dll.NET_DVR_GetDVRConfig.side_effect = read
        setter.side_effect = None
        with self.assertRaisesRegex(RuntimeError, "回读"):
            sdk.set_channel_name(17, 33, "新名称")

    def test_rename_dahua_only_updates_single_channel(self):
        import json
        sdk = DahuaSDK()
        sdk._dll = Mock()
        data = {"Name": "old", "Other": 7}

        def read(user, cmd, number, buf, *_):
            self.assertEqual((user, cmd, number), (19, b"ChannelTitle", 0))
            buf.value = json.dumps({"params": {"table": data}}).encode()
            return True

        def write(user, cmd, number, buf, *_):
            self.assertEqual((user, cmd, number), (19, b"ChannelTitle", 0))
            data.update(json.loads(buf.value)["table"])
            return True

        sdk._dll.CLIENT_GetNewDevConfig.side_effect = read
        setter = sdk._dll.CLIENT_SetNewDevConfig
        setter.side_effect = write
        sdk.set_channel_name(19, 0, "南门")
        self.assertEqual(data, {"Name": "南门", "Other": 7})
        setter.side_effect = None
        with self.assertRaisesRegex(RuntimeError, "回读"):
            sdk.set_channel_name(19, 0, "西门")
        setter.reset_mock()
        data = [data, {"Name": "北门"}]
        with self.assertRaisesRegex(RuntimeError, "单通道"):
            sdk.set_channel_name(19, 0, "东门")
        with self.assertRaises(ValueError):
            sdk.set_channel_name(19, -1, "西门")
        setter.assert_not_called()

    def test_rename_channel_ui_waits_for_verified_device_write(self):
        dev = DeviceConfig(name="测试设备")
        sdk = SimulatedSDK()
        sdk.set_channel_name = Mock()
        win = MainWindow(sdk, Mock(spec=ConfigStore), AppConfig(devices=[dev], auto_connect_on_start=False))
        self.addCleanup(win.close)
        win._on_connect_all()
        manager = win.device_manager
        session = manager.get_session(dev.id)
        self._wait_until(lambda: (dev.id, 33) in win._channel_items and bool(sdk.live))
        self.assertEqual(win._channel_items[dev.id, 33].text(0), "通道1")
        with (patch.object(win, "_require_manage_password", return_value=True),
              patch("app.ui.main_window.QInputDialog.getText", return_value=("东门", True)),
              patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No) as confirm):
            win._edit_channel_name(dev, session.user_id, 33)
            sdk.set_channel_name.assert_not_called()
            confirm.return_value = QMessageBox.StandardButton.Yes
            win._edit_channel_name(dev, session.user_id, 33)
            self._wait_until(lambda: session.channel(33).name == "东门")
        self.assertEqual(manager._watches[dev.id].login.channels[0].name, "东门")
        self.assertEqual(win.video_grid.slots[0].title_label.text(), "东门")
        self._wait_until(lambda: win._channel_items[dev.id, 33].text(0) == "东门")
        sdk.set_channel_name.side_effect = RuntimeError("权限不足")
        with patch.object(QMessageBox, "warning") as warning:
            manager.rename_channel(dev.id, session.user_id, 33, "西门")
            self._wait_until(lambda: warning.called)
        self.assertEqual(session.channel(33).name, "东门")

    def test_hik_channel_motion_reports_unsupported_channel(self) -> None:
        sdk = HikSDK()
        sdk._dll = Mock()
        sdk._initialized = True
        sdk._dll.NET_DVR_GetDVRConfig.return_value = False
        sdk._dll.NET_DVR_GetLastError.return_value = 23
        with self.assertRaises(HikSDKError) as caught:
            sdk.get_channel_motion(17, 91)
        self.assertEqual(caught.exception.error_code, 23)
        self.assertEqual(
            motion_error_text(caught.exception),
            "当前录像机或通道不支持修改移动侦测配置。",
        )

    def test_device_sdk_routes_channel_motion_to_hikvision(self) -> None:
        hik, dahua = Mock(), Mock()
        router = DeviceSDK(hik, dahua)
        handle = router._register(hik, 7)
        state = ChannelMotionState(True, False, 3)
        hik.get_channel_motion.return_value = state
        hik.set_channel_motion.return_value = state
        self.assertIs(router.get_channel_motion(handle, 33), state)
        router.set_channel_motion(handle, 33, enable_motion=True, enable_display=False)
        hik.set_channel_motion.assert_called_once_with(
            7, 33, enable_motion=True, enable_display=False,
        )

    def test_sdk_init_and_cleanup(self) -> None:
        sdk = HikSDK()
        sdk.init()
        try:
            self.assertTrue(sdk.is_initialized)
            ver = sdk.sdk_version_text()
            self.assertTrue(ver.startswith("V"))
        finally:
            sdk.cleanup()
        self.assertFalse(sdk.is_initialized)

    def test_config_dpapi_roundtrip(self) -> None:
        secret = "Hik@2026!#Pass"
        with tempfile.TemporaryDirectory() as tmp:
            store = ConfigStore(Path(tmp))
            device = DeviceConfig(
                name="测试录像机", host="192.0.2.64", password=secret, group="办公区",
            )
            wall = WallLayout("wall", "仓库大屏", hash_password("watch-password"), (WallChannel(device.id, 1, "入口"),))
            cfg = AppConfig(
                devices=[device],
                grid_size=9,
                stream_type=0,
                manage_password=hash_password("manage-password"),
                views=[wall], viewers=(Viewer("id", "guard", wall.password_hash, True, (), 0, ((device.id, 1),)),),
            )
            store.save(cfg)
            content = store.config_path.read_bytes()
            self.assertTrue(content.startswith(b"QUICKREPLAY-DPAPI-V1\x00"))
            for value in (secret, device.host, wall.name, cfg.manage_password, wall.password_hash, "wall_access_enabled"):
                self.assertNotIn(value.encode("utf-8"), content)

            loaded = store.load()
            self.assertEqual(loaded.grid_size, 9)
            self.assertEqual(loaded.stream_type, 0)
            self.assertEqual(len(loaded.devices), 1)
            self.assertEqual(loaded.devices[0].password, secret)
            self.assertEqual(loaded.devices[0].name, "测试录像机")
            self.assertTrue(loaded.account_mode)
            self.assertEqual(loaded.manage_password, cfg.manage_password)
            self.assertEqual(loaded.views, [replace(wall, password_hash="")])
            self.assertEqual(loaded.viewers[0].password_hash, wall.password_hash)

    def test_startup_mode_log_retention_and_stream_preferences_roundtrip(self) -> None:
        cfg = AppConfig()
        self.assertEqual(cfg.startup_connect_mode(), "first")
        self.assertEqual(cfg.log_retention_days, 7)
        cfg.set_startup_connect_mode("none")
        self.assertFalse(cfg.auto_connect_on_start)
        self.assertFalse(cfg.connect_all_on_start)
        self.assertEqual(cfg.startup_connect_mode(), "none")
        cfg.set_startup_connect_mode("all")
        self.assertTrue(cfg.auto_connect_on_start)
        self.assertTrue(cfg.connect_all_on_start)
        with tempfile.TemporaryDirectory() as tmp:
            store = ConfigStore(Path(tmp))
            cfg.grid_size = 4
            cfg.stream_type = AUTO_STREAM
            cfg.log_retention_days = 45
            self.assertFalse(cfg.debug_mode)
            cfg.debug_mode = True
            store.save(cfg)
            loaded = store.load()
            self.assertEqual(loaded.startup_connect_mode(), "all")
            self.assertEqual(loaded.log_retention_days, 45)
            self.assertTrue(loaded.debug_mode)
            self.assertEqual(loaded.stream_type, AUTO_STREAM)

    def test_close_choice_and_layout_drafts(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = ConfigStore(Path(tmp))
            cfg = store._decode_config(b'{}')
            self.assertEqual((cfg.stream_type, cfg.close_action), (AUTO_STREAM, "ask"))
            cfg.manage_password = hash_password("administrator")
            dialog = SecurityDialog(cfg, store=store)
            self.addCleanup(dialog.deleteLater)
            self.assertEqual([dialog.tabs.tabText(i) for i in range(dialog.tabs.count())],
                             ["基本设置", "预览与回放", "设备列表", "性能与解码", "下载与抓图", "账号与安全", "系统维护"])
            self.assertEqual(dialog.tabs.currentIndex(), 0)
            self.assertEqual(dialog.stream_choice.currentData(), AUTO_STREAM)
            dialog.remember_grid.setChecked(False)
            dialog.auto_hd.setChecked(False)
            dialog.hd_limit.setValue(2)
            dialog.default_split.setCurrentIndex(dialog.default_split.findData(30))
            dialog.timeouts["substream_timeout"].setValue(2.5)
            dialog.close_choice.setCurrentIndex(dialog.close_choice.findData("exit"))
            dialog._save()
            saved = store._decode_config(store._encode_config(cfg, include_local_paths=True))
            self.assertEqual(saved.close_action, "exit")
            self.assertFalse(saved.remember_grid)
            self.assertFalse(saved.auto_hd)
            self.assertEqual((saved.hd_limit, saved.split_minutes, saved.substream_timeout), (2, 30, 2.5))
            win = MainWindow(SimulatedSDK(), store, cfg)
            self.addCleanup(win.close)
            draft = SecurityDialog(replace(cfg), win, store=store)
            self.addCleanup(draft.deleteLater)
            self.assertFalse(hasattr(draft, "layout_button"))
            self.assertFalse(hasattr(win, "walls_btn"))

    def test_session_guards_and_download_exit(self):
        win = MainWindow(SimulatedSDK(), Mock(spec=ConfigStore), AppConfig(auto_connect_on_start=False,
                         close_action="exit", remember_grid=False))
        self.addCleanup(win.close)
        win._on_grid_changed(4)
        self.assertEqual(win.config.grid_size, 9)
        center = win.playback_panel.exports
        with patch.object(center, "has_active_tasks", return_value=True):
            with patch.object(win, "_ask_close_action", return_value="cancel"):
                self.assertFalse(win.close())
            with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No):
                win._switch_login()
                self.assertFalse(win.switch_login)
            center.request_exit()
            self.assertFalse(center.cancel_exit.isHidden())
            center.cancel_exit.click()
            self.assertTrue(center.cancel_exit.isHidden())
            center.request_exit()
        with patch.object(win, "_exit_from_tray") as leave:
            center._completed(Mock(output_path=None, completed_ok=False))
            self.assertTrue(center.cancel_exit.isHidden())
            self.assertTrue(center.isVisible())
            leave.assert_not_called()
            with patch.object(center, "has_active_tasks", return_value=True):
                center.request_exit()
            center._completed(Mock(output_path=None, completed_ok=True))
            self._wait_until(lambda: leave.called)

    def test_close_warning_only_during_download(self):
        win = MainWindow(SimulatedSDK(), Mock(spec=ConfigStore), AppConfig(auto_connect_on_start=False))
        self.addCleanup(win.close)
        texts = []
        def cancel():
            box = QApplication.activeModalWidget()
            texts.append((box.text(), box.checkBox().text()))
            box.reject()
        for running in (False, True):
            with patch.object(win.playback_panel.exports, "has_active_tasks", return_value=running):
                QTimer.singleShot(0, cancel)
                self.assertEqual(win._ask_close_action(), "cancel")
        self.assertNotIn("下载", texts[0][0])
        self.assertIn("中断下载", texts[1][0])
        self.assertEqual(texts[0][1], "记住我的选择")
        win.store.save.assert_not_called()

    def test_preview_presets_preserve_legacy_values(self):
        for mode in ("balanced", "fast", "compatible"):
            for frames in (0, 1, 6, 15):
                cfg = AppConfig(preview_mode=mode, preview_buffer=frames, download_workers=1,
                                hardware_decode=True, suspend_live_on_playback=True)
                dialog = SecurityDialog(cfg, store=Mock())
                self.assertEqual(dialog.presets.currentData(), (mode, frames))
                dialog._save()
                self.assertEqual((cfg.preview_mode, cfg.preview_buffer), (mode, frames))
                dialog.deleteLater()
        for index, target in ((0, ("balanced", 0)), (1, ("compatible", 15))):
            dialog = SecurityDialog(cfg, store=Mock())
            dialog.presets.setCurrentIndex(index)
            dialog._save()
            self.assertEqual((cfg.preview_mode, cfg.preview_buffer), target)
            self.assertEqual(cfg.download_workers, 1)
            self.assertTrue(cfg.hardware_decode and cfg.suspend_live_on_playback)
            dialog.deleteLater()

    def test_main_close_prompt_remembers_only_confirmed_choices(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = AppConfig(auto_connect_on_start=False)
            store = ConfigStore(Path(tmp))
            win = MainWindow(SimulatedSDK(), store, cfg, minimize_to_tray=True)
            self.addCleanup(win._switch_login)
            win.show()
            choice = "取消"

            def select():
                box = QApplication.activeModalWidget()
                box.checkBox().setChecked(True)
                next(button for button in box.buttons() if button.text() == choice).click()

            with (patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=True),
                  patch.object(store, "save") as save):
                QTimer.singleShot(0, select)
                self.assertFalse(win.close())
                self.assertTrue(win.isVisible())
                save.assert_not_called()
                choice = "最小化到托盘"
                QTimer.singleShot(0, select)
                self.assertFalse(win.close())
                self.assertEqual(cfg.close_action, "tray")
                self.assertFalse(win.isVisible())
                win.restore_from_tray()
                self.assertFalse(win.close())
                save.assert_called_once()
                win.restore_from_tray()
                cfg.close_action = "ask"
                choice = "退出程序"
                QTimer.singleShot(0, select)
                self.assertTrue(win.close())
                self.assertEqual(cfg.close_action, "exit")

    def test_hik_playback_overlay_waits_for_decoder(self):
        from app.hcnetsdk import HikSDK
        sdk = HikSDK()
        sdk._dll = Mock()
        sdk._dll.NET_DVR_GetPlayBackPlayerIndex.side_effect = [-1, 9]
        sdk._dll.NET_DVR_GetPlayBackPos.return_value = 20
        sdk._playback_sessions[42] = (1, False)
        with patch.object(sdk, "_render_motion_port", side_effect=[None, True]) as render:
            sdk._hide_playback_motion(42, 4)
            sdk.playback_progress(42)
            sdk.playback_progress(42)
            render.assert_called_with(9, False)
            self.assertEqual(render.call_count, 2)
            sdk._dll.NET_DVR_GetRealPlayerIndex.assert_not_called()

    def test_substream_zoom_switches_only_selected_slot(self):
        sdk = SimulatedSDK()
        grid = VideoGridWidget(sdk, Path(tempfile.gettempdir()))
        grid.set_default_stream(1)
        self.addCleanup(grid.shutdown)
        grid.set_grid_size(4)
        grid.set_playlist_and_play([("dev", "cam", 1, n, str(n)) for n in (33, 34)])
        def modes():
            return [s.assignment.stream_type if s.assignment else None for s in grid.slots[:2]]
        self._wait_until(lambda: modes() == [1, 1])
        other = grid.slots[1].assignment.real_handle
        grid.toggle_sound(0)
        self._wait_until(lambda: sdk.sounding == {grid.slots[0].assignment.real_handle})
        QTest.mouseDClick(grid.slots[0].surface, Qt.MouseButton.LeftButton)
        self._wait_until(lambda: modes() == [0, 1])
        self._wait_until(lambda: sdk.sounding == {grid.slots[0].assignment.real_handle})
        QTest.mouseDClick(grid.slots[0].surface, Qt.MouseButton.LeftButton)
        self._wait_until(lambda: modes() == [1, 1])
        self._wait_until(lambda: sdk.sounding == {grid.slots[0].assignment.real_handle})
        self.assertEqual(grid.slots[1].assignment.real_handle, other)
        grid.toggle_zoom(1)
        self._wait_until(lambda: modes() == [1, 0])
        grid.set_grid_size(9)
        self._wait_until(lambda: modes() == [1, 1])

    def test_autostart_current_user_quoted_command_and_removal(self):
        from app import autostart
        with (patch.object(autostart, "winreg") as registry,
              patch.object(sys, "frozen", True, create=True),
              patch.object(sys, "executable", r"C:\Video Client\QuickReplay.exe")):
            expected = r'"C:\Video Client\QuickReplay.exe"'
            registry.QueryValueEx.side_effect = FileNotFoundError
            self.assertEqual(autostart.registered_command(), "")
            autostart.set_enabled(True)
            registry.CreateKeyEx.assert_called_once_with(registry.HKEY_CURRENT_USER, autostart.RUN_KEY,
                                                       0, registry.KEY_SET_VALUE)
            registry.SetValueEx.assert_called_once_with(registry.CreateKeyEx.return_value.__enter__.return_value,
                                                       "QuickReplay", 0, registry.REG_SZ, expected)
            registry.QueryValueEx.side_effect = None
            registry.QueryValueEx.return_value = ("other", registry.REG_SZ)
            autostart.set_enabled(False)
            registry.DeleteValue.assert_not_called()
            registry.QueryValueEx.return_value = (expected, registry.REG_SZ)
            autostart.set_enabled(False)
            registry.DeleteValue.assert_called_once()
        self.assertIn("main.py", autostart.command())

    def test_autostart_applies_only_after_accept_and_successful_save(self):
        from app import autostart
        store = Mock(spec=ConfigStore)
        win = MainWindow(SimulatedSDK(), store, AppConfig(auto_connect_on_start=False))
        self.addCleanup(win.close)

        def edit(dialog):
            dialog.autostart_box.setChecked(True)
            if change_config:
                dialog.retention_spin.setValue(13)
            if accept:
                dialog._save()
            return dialog.result()

        with (patch.object(autostart, "registered_command", return_value=""),
              patch.object(autostart, "set_enabled") as apply,
              patch.object(SecurityDialog, "exec", edit), patch.object(QMessageBox, "warning") as warning):
            change_config, accept = False, False
            win._on_security_settings()
            apply.assert_not_called()
            change_config, accept = True, True
            store.save.side_effect = OSError("save failed")
            win._on_security_settings()
            apply.assert_not_called()
            store.save.side_effect = None
            change_config = False
            win._on_security_settings()
            apply.assert_called_once_with(True)
            warning.reset_mock()
            apply.side_effect = PermissionError("denied")
            win._on_security_settings()
            warning.assert_called_once()

    def test_security_settings_apply_startup_stream_and_log_options(self) -> None:
        config = AppConfig(auto_connect_on_start=False, log_retention_days=30, stream_type=0)
        dialog = SecurityDialog(config)
        try:
            dialog.stream_choice.setCurrentIndex(dialog.stream_choice.findData(1))
            dialog.startup_choice.setCurrentIndex(dialog.startup_choice.findData("all"))
            dialog.retention_spin.setValue(7)
            dialog.remember_streams.setChecked(False)
            dialog.detect_streams.setChecked(False)
            self.assertFalse(dialog.redetect.isEnabled())
            dialog._save()
            self.assertEqual(config.substream_timeout, 1.5)
            self.assertTrue(config.low_load_preview)
            self.assertFalse(config.remember_streams or config.detect_streams)
        finally:
            dialog.deleteLater()
        self.assertEqual(config.stream_type, 1)
        self.assertEqual(config.startup_connect_mode(), "all")
        self.assertEqual(config.log_retention_days, 7)

    def test_invalid_configuration_stops_before_session_authentication(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = ConfigStore(Path(tmp))
            store.save(AppConfig(devices=[DeviceConfig(name="设备")]))
            original = store.config_path.read_bytes()
            tampered = bytearray(original)
            tampered[len(tampered) * 3 // 4] ^= 1
            for content in (b"", b'{"wall_access_enabled":false}', original[:-12], bytes(tampered)):
                with self.subTest(length=len(content)):
                    store.config_path.write_bytes(content)
                    with (patch("main.QMessageBox.critical") as warning,
                          patch("main.request_session") as authenticate):
                        self.assertEqual(load_session(store), (None, None, 1))
                        warning.assert_called_once()
                        authenticate.assert_not_called()
                    self.assertEqual(store.config_path.read_bytes(), content)

    def test_legacy_configuration_is_rejected_and_removal_starts_empty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = ConfigStore(Path(tmp))
            legacy = Path(tmp) / "config.json"
            content = b'{"devices":[{"host":"192.0.2.64"}],"wall_access_enabled":false}'
            legacy.write_bytes(content)
            with self.assertRaisesRegex(ValueError, "旧版 config.json"):
                store.load()
            self.assertEqual(legacy.read_bytes(), content)
            self.assertFalse(store.config_path.exists())
            legacy.unlink()
            store.save(AppConfig(devices=[DeviceConfig(name="旧设备")], manage_password=hash_password("admin")))
            store.config_path.unlink()
            initialized = store.load()
            self.assertEqual(initialized.devices, [])
            self.assertEqual(initialized.views, [])
            self.assertEqual(initialized.manage_password, "")
            self.assertTrue(store.config_path.is_file())

    def test_dpapi_save_failure_keeps_previous_configuration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = ConfigStore(Path(tmp))
            saved = DeviceConfig(name="已保存设备")
            store.save(AppConfig(devices=[saved]))
            previous = store.config_path.read_bytes()
            with patch("app.config._dpapi", side_effect=OSError):
                with self.assertRaisesRegex(OSError, "无法加密"):
                    store.save(AppConfig(devices=[DeviceConfig(name="新设备")]))
            self.assertEqual(store.config_path.read_bytes(), previous)
            self.assertEqual(list(Path(tmp).resolve().iterdir()), [store.config_path])
            self.assertEqual(store.load().devices, [saved])

    def test_portable_configuration_can_be_opened_in_another_data_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source, target = ConfigStore(root / "source"), ConfigStore(root / "target")
            backup = root / "portable.qrconfig"
            password = "测试迁移密码-private"
            device = DeviceConfig(name="测试录像机", host="192.0.2.64", password="device-secret")
            wall = WallLayout("wall", "测试大屏", hash_password("wall-pass"), (WallChannel(device.id, 1, "入口"),))
            config = AppConfig(
                devices=[device], views=[wall],
                viewers=(Viewer("id", "guard", wall.password_hash, True, (), 0, ((device.id, 1),)),),
                manage_password=hash_password("admin-pass"), capture_dir="source-only-captures",
            )
            source.export_portable(backup, config, password)
            encrypted = backup.read_bytes()
            for secret in (device.password, device.host, config.manage_password, wall.password_hash, password):
                self.assertNotIn(secret.encode("utf-8"), encrypted)
            imported = target.read_portable(backup, password)
            self.assertEqual(imported.devices, [device])
            self.assertEqual(imported.views, [replace(wall, password_hash="")])
            self.assertEqual(imported.viewers[0].password_hash, wall.password_hash)
            self.assertTrue(imported.account_mode)
            self.assertEqual(imported.manage_password, config.manage_password)
            self.assertEqual(imported.capture_dir, str(target.default_capture_dir()))
            self.assertFalse(target.config_path.exists())
            with self.assertRaisesRegex(ValueError, "迁移密码不正确"):
                target.read_portable(backup, "different-password")
            backup.write_bytes(encrypted[:-1] + bytes([encrypted[-1] ^ 1]))
            with self.assertRaisesRegex(ValueError, "备份文件已损坏"):
                target.read_portable(backup, password)
            self.assertFalse(target.config_path.exists())

    def test_import_via_security_settings_replaces_config_and_restarts_login(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = Mock(spec=ConfigStore)
            current = AppConfig(manage_password="current-admin-hash", auto_connect_on_start=False)
            imported = AppConfig(manage_password="imported-admin-hash", auto_connect_on_start=False)
            store.read_portable.return_value = imported
            window = MainWindow(SimulatedSDK(), store, current)

            def import_backup(dialog):
                dialog._import_config()
                return dialog.result()

            try:
                with (patch("app.ui.main_window.request_manage_password", return_value=True) as verify,
                      patch.object(SecurityDialog, "exec", import_backup),
                      patch("app.ui.password_dialog.QFileDialog.getOpenFileName", return_value=("backup.qrconfig", "")),
                      patch("app.ui.password_dialog.QInputDialog.getText", return_value=("migration-password", True)),
                      patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes),
                      patch.object(window, "_switch_login") as switch_login):
                    window.security_btn.click()
                verify.assert_called_once_with(window, current.manage_password)
                store.read_portable.assert_called_once_with(Path("backup.qrconfig"), "migration-password")
                store.save.assert_called_once_with(imported)
                switch_login.assert_called_once()
            finally:
                window.close()

    def test_ffmpeg_remux_to_mp4(self) -> None:
        ffmpeg_exe = find_ffmpeg_executable()
        self.assertIsNotNone(ffmpeg_exe)
        assert ffmpeg_exe is not None

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            raw_ts = tmp_dir / "sample.ts"
            out_mp4 = tmp_dir / "标准导出_通道1.mp4"
            subprocess.run(
                [
                    ffmpeg_exe,
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=c=black:s=320x240:d=1",
                    "-c:v",
                    "libx264",
                    "-f",
                    "mpegts",
                    str(raw_ts),
                ],
                check=True,
                capture_output=True,
            )
            ok, msg = remux_to_mp4(raw_ts, out_mp4, ffmpeg_exe=ffmpeg_exe, cancelled=lambda: False)
            self.assertTrue(ok, msg)
            self.assertTrue(out_mp4.is_file())
            self.assertGreater(out_mp4.stat().st_size, 0)
            self.assertIn("源录像未检测到音轨", msg)

    def test_ffmpeg_keeps_g711_audio_as_aac(self) -> None:
        ffmpeg = find_ffmpeg_executable()
        self.assertIsNotNone(ffmpeg)
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source.mkv"
            output = Path(tmp) / "export.mp4"
            subprocess.run(
                [
                    ffmpeg, "-y", "-f", "lavfi", "-i", "color=c=black:s=160x120:d=1",
                    "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=8000:duration=1",
                    "-c:v", "libx264", "-c:a", "pcm_alaw", str(source),
                ],
                check=True, capture_output=True,
            )
            ok, message = remux_to_mp4(source, output, ffmpeg_exe=ffmpeg)
            self.assertTrue(ok, message)
            detected = subprocess.run(
                [ffmpeg, "-hide_banner", "-i", str(output), "-map", "0:a:0", "-f", "null", "-"],
                check=True, capture_output=True, text=True,
            )
            self.assertIn("Audio: aac", detected.stderr)
            self.assertIn("AAC", message)

    def _wait_until(self, condition, timeout=3.0):
        deadline = time.monotonic() + timeout
        while not condition() and time.monotonic() < deadline:
            QTest.qWait(10)
        self.assertTrue(condition())

    def test_auto_preview_64_and_fullscreen_escape(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = ConfigStore(Path(tmp))
            cfg = AppConfig(devices=[DeviceConfig(name="测试设备")], auto_connect_on_start=False)
            sdk = SimulatedSDK()
            sdk.names = {34: "入口"}
            win = MainWindow(sdk, store, cfg)
            try:
                win.show()
                win._on_connect_all()
                self.assertEqual(win.video_grid.grid_size, 9)
                self._wait_until(lambda: win.device_manager.get_session(cfg.devices[0].id).status == "online")
                self.assertEqual(win.video_grid.total_pages(), 8)
                self.assertEqual(win.video_grid.grid_size, 9)
                win._on_grid_changed(64)
                self._wait_until(lambda: all(slot.assignment for slot in win.video_grid.slots))
                self.assertEqual(len(sdk.live), 64)
                self.assertEqual(set(stream for _, stream in sdk.live.values()), {1})
                self.assertEqual(win.video_grid.slots[1].title_label.text(), "入口")
                win._on_grid_changed(36)
                self._wait_until(lambda: not win._preference_timer.isActive())
                self.assertEqual(store.load().grid_size, 36)
                self._wait_until(lambda: len(sdk.live) == 36)
                self.assertEqual(win.video_grid.total_pages(), 2)
                win.next_page_btn.click()
                self._wait_until(lambda: {channel for channel, _ in sdk.live.copy().values()} == set(range(69, 99)))
                self._wait_until(lambda: all(slot.assignment for slot in win.video_grid.slots[:30]))

                win._toggle_fullscreen()
                self.assertTrue(win.live_toolbar.isHidden())
                with (
                    patch("app.ui.main_window.QCursor") as cursor,
                    patch.object(win, "isActiveWindow", return_value=True),
                ):
                    cursor.pos.side_effect = lambda: win.mapToGlobal(QPoint(20, 1))
                    self._wait_until(win.live_toolbar.isVisible)
                    cursor.pos.return_value = win.mapToGlobal(QPoint(20, 1))
                    cursor.pos.side_effect = None
                    QApplication.processEvents()
                    surface = win.video_grid.slots[0].surface
                    hwnd = int(surface.winId())
                    self._assert_video_bounds(self._video_bounds(win, surface, hwnd))
                    cursor.pos.return_value = win.live_toolbar.mapToGlobal(win.live_toolbar.rect().center())
                    win._update_fullscreen_toolbar()
                    self.assertTrue(win.live_toolbar.isVisible())

                    win.grid_combo.showPopup()
                    self._wait_until(win.grid_combo.view().isVisible)
                    cursor.pos.return_value = win.mapToGlobal(win.rect().center())
                    win._update_fullscreen_toolbar()
                    self.assertTrue(win.live_toolbar.isVisible())
                    win.grid_combo.hidePopup()
                    self._wait_until(win.live_toolbar.isHidden)
                    QApplication.processEvents()
                    self._assert_video_bounds(self._video_bounds(win, surface, hwnd))

                win.video_grid.toggle_zoom(2)
                QTest.qWait(50)
                QTest.keyClick(win, Qt.Key.Key_Escape)
                self.assertIsNone(win.video_grid._zoomed_slot)
                self.assertTrue(win.isFullScreen())
                QTest.keyClick(win, Qt.Key.Key_Escape)
                self.assertFalse(win.isFullScreen())
                self.assertTrue(win.live_toolbar.isVisible())
                self.assertFalse(win._fullscreen_toolbar_timer.isActive())
                win._on_disconnect_all()
                self._wait_until(lambda: not sdk.live)
            finally:
                win.close()

    def test_preview_sound_is_muted_by_default_and_follows_one_camera(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = ConfigStore(Path(tmp))
            cfg = AppConfig(devices=[DeviceConfig(name="测试设备")], auto_connect_on_start=False)
            sdk = SimulatedSDK()
            win = MainWindow(sdk, store, cfg)
            try:
                win._on_connect_all()
                grid = win.video_grid
                self._wait_until(lambda: all(slot.assignment for slot in grid.slots[:2]))
                first = grid.slots[0].assignment.real_handle
                second = grid.slots[1].assignment.real_handle
                self.assertFalse(sdk.sounding)
                win.preview_sound_btn.click()
                self._wait_until(lambda: not grid.sound_is_pending())
                self.assertEqual(sdk.sounding, {first})
                self.assertEqual(win.preview_sound_btn.text(), "关闭声音")
                grid.toggle_sound(1)
                self._wait_until(lambda: not grid.sound_is_pending())
                self.assertEqual(sdk.sounding, {second})
                grid.toggle_sound(1)
                self._wait_until(lambda: not sdk.sounding)
                grid.toggle_sound(0)
                grid.next_page()
                self._wait_until(lambda: not sdk.sounding)
                self._wait_until(lambda: grid.slots[0].assignment is not None)
                self._wait_until(lambda: sdk.sounding == {grid.slots[0].assignment.real_handle})
                win._switch_tab(1)
                self._wait_until(lambda: not sdk.sounding)
            finally:
                win.close()

    def test_playback_ignores_an_earlier_camera_query(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = ConfigStore(Path(tmp))
            cfg = AppConfig(devices=[DeviceConfig(name="测试设备")], auto_connect_on_start=False)
            dev = cfg.devices[0]
            sdk = SimulatedSDK()
            sdk.names = {35: "质检区"}
            win = MainWindow(sdk, store, cfg)
            try:
                win._on_connect_all()
                self._wait_until(lambda: win.device_manager.get_session(dev.id).status == "online")
                win._jump_to_playback(dev.id, 34)
                self._wait_until(sdk.first_search.is_set)
                win._jump_to_playback(dev.id, 35)
                sdk.release_search.set()
                self._wait_until(lambda: win.playback_panel._play_handle >= 0)
                self.assertEqual([channel for channel, *_ in sdk.playback_starts], [35])
                panel = win.playback_panel
                self.assertIn("质检区", panel.camera_title.text())
                self.assertIn(panel.calendar.selectedDate().toPython(), panel.calendar.recorded_dates)
                self.assertEqual(sdk.playback_starts[0][1].time(), dt_time(9))
                panel._skip_seconds(30)
                self._wait_until(lambda: bool(sdk.seeks))
                self.assertEqual(sdk.seeks[0].time(), dt_time(9, 0, 30))
                panel.speed_buttons[0.5].click()
                self._wait_until(lambda: panel._speed == 0.5)
                panel.speed_buttons[4].click()
                self._wait_until(lambda: panel._speed == 4)
                self.assertEqual([channel for channel, *_ in sdk.playback_starts], [35])
                win._switch_tab(0)
                self.assertEqual(panel._play_handle, -1)
            finally:
                sdk.release_search.set()
                win.close()

    def test_sdk_and_client_log_retention(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            logs = RuntimeLogs(Path(tmp))
            now = datetime.now()
            logs.write("INFO", "中文日志")
            fresh = logs.app_dir / f"client-{now:%Y-%m-%d}.log"
            self.assertIn("中文日志", fresh.read_text(encoding="utf-8"))
            old = logs.app_dir / "client-old.log"
            old.write_text("old", encoding="utf-8")
            sdk_old = logs.sdk_root / "SdkLog_1_W.log"
            sdk_session = logs.sdk_directory(now - timedelta(days=91))
            sdk_session.mkdir(parents=True)
            sdk_archived = sdk_session / "SdkLog_1_W.log"
            legacy_session = sdk_session.parent / "0cc21671"
            legacy_session.mkdir()
            legacy = legacy_session / "SdkLog_1_W.log"
            unrelated = logs.sdk_root / "keep.txt"
            unrelated.touch()
            for path in (old, sdk_old, sdk_archived, legacy):
                path.touch()
                stamp = (now - timedelta(days=91)).timestamp()
                os.utime(path, (stamp, stamp))
            active = logs.sdk_directory(now)
            active.mkdir(parents=True)
            logs._sdk_path = active
            logs.maintain(now)
            self.assertTrue(active.is_dir())
            self.assertFalse(old.exists())
            self.assertFalse(sdk_old.exists())
            self.assertFalse(sdk_session.exists())
            self.assertFalse(legacy_session.exists())
            self.assertTrue(fresh.exists())
            self.assertTrue(unrelated.exists())

    def test_log_retention_days_can_be_configured(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            logs = RuntimeLogs(Path(tmp))
            self.assertEqual(logs.retention_days, 7)
            now = datetime.now()
            logs.app_dir.mkdir(parents=True, exist_ok=True)
            recent = logs.app_dir / "client-recent.log"
            older = logs.app_dir / "client-older.log"
            for path, days in ((recent, 3), (older, 10)):
                path.write_text("x", encoding="utf-8")
                stamp = (now - timedelta(days=days)).timestamp()
                os.utime(path, (stamp, stamp))
            logs.maintain(now)
            self.assertTrue(recent.exists())
            self.assertFalse(older.exists())
            logs.set_retention(1)
            self.assertFalse(recent.exists())

    def test_sdk_log_path_shows_session_start_time_and_supports_date_rollover(self) -> None:
        start = datetime(2026, 12, 10, 23, 59, 58, 123456)
        root = Path("test-data")
        with patch("app.runtime_logs.datetime", wraps=datetime) as clock:
            clock.now.return_value = start
            with patch("app.runtime_logs.getpid", return_value=1234):
                logs = RuntimeLogs(root)
            with patch("app.runtime_logs.getpid", return_value=5678):
                another_instance = RuntimeLogs(root)
        name = "2026-12-10_23-59-58-123_p1234"
        self.assertEqual(logs.sdk_directory(start), root / "sdk_logs" / "2026-12-10" / name)
        self.assertEqual(logs.sdk_directory(start + timedelta(seconds=5)), root / "sdk_logs" / "2026-12-11" / name)
        self.assertNotEqual(logs.sdk_directory(start), another_instance.sdk_directory(start))

    def test_export_dialog_uses_selected_camera_dates_and_filename(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sdk = SimulatedSDK()
            start = datetime(2026, 12, 8, 23, 58)
            end = datetime(2026, 12, 9, 0, 3)
            dest = root / "picked" / "导出名称.mp4"
            dialog = ExportDialog(sdk, 17, 34, "入口", start, end, root)
            dialog.layout().activate()
            self.assertGreater(dialog.path_edit.width(), dialog.start_edit.width() * 2)
            self.assertEqual(dialog.path_edit.toolTip(), dialog.path_edit.text())
            received = []

            def download(user, channel, start_dt, end_dt, path):
                received.append((user, channel, start_dt, end_dt))
                path.write_bytes(b"example video")
                return 1

            sdk.start_download_by_time = download
            sdk.get_download_pos = lambda _handle: 100
            sdk.stop_download = lambda _handle: None
            dialog.path_edit.setText(str(dest))
            with (patch("app.ui.export_dialog.find_ffmpeg_executable", return_value="ffmpeg"),
                  patch("app.ui.export_dialog.remux_to_mp4", side_effect=simulate_remux)):
                dialog.export_button.click()
                self._wait_until(lambda: dialog.output_path is not None)
            self.assertEqual(received, [(17, 34, start, end)])
            self.assertEqual(dialog.output_path, dest)
            self.assertEqual(dest.read_bytes(), b"example video")
            self.assertEqual(list(dest.parent.iterdir()), [dest])

    def test_channel_drag_preserves_preview_and_favorites(self):
        from app.ui.live_views import ChannelTree, ROLE, QTreeWidgetItem
        tree = ChannelTree()
        self.addCleanup(tree.deleteLater)
        def row(parent, meta):
            node = QTreeWidgetItem(parent)
            node.setData(0, ROLE, meta)
            return node
        group = row(tree, ("group", "A"))
        camera = row(group, ("channel", "cam", 1, "IPC"))
        recorder = row(group, ("device", "nvr"))
        channel = row(recorder, ("channel", "nvr", 2, "CH2"))
        saved = row(tree, ("saved", "nvr", 2, "CH2", "fav", 0))
        tree.expandAll()
        for item, ids, ordering in ((camera, ("cam",), ()), (channel, (), ()), (saved, (), ("fav", 0))):
            tree.setCurrentItem(item)
            seen = []
            with patch("app.ui.live_views.QDrag") as drag:
                drag.return_value.exec.side_effect = lambda action: seen.append(
                    (tree.drag_devices, tree.drag_group, tree.drag_ref is not None))
                tree.startDrag(Qt.DropAction.CopyAction)
            self.assertEqual(seen, [(ids, ordering, True)])
            self.assertIsNone(tree.drag_ref)

    def test_ctrl_drag_devices_to_group(self):
        devices = [DeviceConfig(host=f"cam{i}.local", group=g) for i, g in enumerate(("A", "B", "B"))]
        cfg = AppConfig(devices=devices, groups=["A", "B", "C"], auto_connect_on_start=False)
        store = Mock(spec=ConfigStore)
        win = MainWindow(SimulatedSDK(), store, cfg)
        self.addCleanup(win.close)
        win.show()
        tree = win.device_tree
        tree.expandAll()
        self.qapp.processEvents()
        a, b, c = [win._device_nodes[d.id] for d in devices]
        def click(node, modifier=Qt.KeyboardModifier.NoModifier):
            QTest.mouseClick(tree.viewport(), Qt.MouseButton.LeftButton, modifier,
                             tree.visualItemRect(node).center())
        click(a)
        click(b, Qt.KeyboardModifier.ControlModifier)
        click(c, Qt.KeyboardModifier.ControlModifier)
        click(c, Qt.KeyboardModifier.ControlModifier)
        ids = tuple(d.id for d in devices[:2])
        self.assertCountEqual(tree.selected_devices(), ids)
        target = next(tree.topLevelItem(i) for i in range(tree.topLevelItemCount())
                      if tree.topLevelItem(i).text(0) == "C")
        event = Mock()
        event.source.return_value = tree
        event.position.return_value.toPoint.return_value = tree.visualItemRect(target).center()
        QTest.mousePress(tree.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                         tree.visualItemRect(a).center())
        self.assertCountEqual(tree.selected_devices(), ids)
        with patch("app.ui.live_views.QDrag") as drag:
            drag.return_value.exec.side_effect = lambda action: tree.dropEvent(event)
            tree.startDrag(Qt.DropAction.CopyAction)
        QTest.mouseRelease(tree.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                           tree.visualItemRect(target).center())
        self.qapp.processEvents()
        event.acceptProposedAction.assert_called_once()
        store.save.assert_called_once()
        self.assertEqual([d.group for d in cfg.devices], ["C", "C", "B"])
        self.assertCountEqual(tree.selected_devices(), ids)
        win._move_devices_to_group(ids, "C")
        with patch.object(win, "_require_manage_password", return_value=False):
            win._move_devices_to_group(ids, "A")
        store.save.assert_called_once()
        store.save.side_effect = OSError("disk")
        with patch("app.ui.main_window.QMessageBox.warning"):
            win._move_devices_to_group(ids, "A")
        self.assertEqual([d.group for d in cfg.devices], ["C", "C", "B"])

    def test_group_reorder_and_rename_persist_device_membership(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = ConfigStore(Path(tmp))
            cfg = AppConfig(
                devices=[DeviceConfig(name="设备", group="默认分组"), DeviceConfig(name="西区", group="仓库")],
                groups=["默认分组", "仓库"], auto_connect_on_start=False,
            )
            win = MainWindow(SimulatedSDK(), store, cfg)
            try:
                win._select_group("默认分组")
                with patch("app.ui.main_window.QInputDialog.getText", return_value=("办公区", True)):
                    win._on_rename_group()
                self.assertEqual(win._selected_group(), "办公区")
                win._move_group(1)
                self.assertEqual(win._selected_group(), "办公区")
                saved = store.load()
                self.assertEqual(saved.group_names(), ["仓库", "办公区"])
                self.assertEqual(saved.default_group, "办公区")
                self.assertEqual([device.group for device in saved.devices], ["办公区", "仓库"])
            finally:
                win.close()

    def test_two_export_rows_fit_while_downloading(self):
        start = datetime(2026, 12, 21, 8, 30)
        name = "办公区 · 四楼办公区"
        with tempfile.TemporaryDirectory() as tmp:
            dialog = ExportDialog(SimulatedSDK(), 17, 33, name, start, start + timedelta(minutes=90),
                                  Path(tmp), additional_channels=((34, name + "2"),))
            dialog.setStyleSheet(DARK_QSS)
            dialog.show()
            try:
                dialog._percent = {33: 0, 34: 0}
                dialog._set_running(True)
                dialog.progress.show()
                for ch, pct in ((33, 42), (34, 38)):
                    dialog.channel_bars[ch].show()
                    dialog._show_progress(ch, pct, "下载 49% · 287.0 MiB · 24.4 MiB/s（平均 14.6） · 预计剩余 0 分 20 秒")
                QApplication.processEvents()
                scroll = dialog.findChild(QScrollArea, "ExportChannels")
                self.assertEqual(scroll.verticalScrollBar().maximum(), 0)
                self.assertEqual(dialog.channel_status[33].x(), dialog.channel_status[34].x())
                self.assertLess(dialog.channel_bars[33].geometry().bottom(), dialog.channel_status[34].y())
                self.assertEqual(dialog.channel_bars[34].value(), 38)
                self.assertEqual(dialog.progress.value(), 40)
            finally:
                dialog._set_running(False)
                dialog.close()

    def test_batch_export_runs_two_downloads_and_preserves_successful_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sdk = SimulatedSDK()
            start = datetime(2026, 12, 8, 9)
            end = start + timedelta(minutes=5)
            dialog = ExportDialog(
                sdk, 17, 33, "入口", start, end, root,
                additional_channels=tuple((channel, f"通道 {channel}") for channel in range(34, 42)),
            )
            dialog.setStyleSheet(DARK_QSS)
            dialog.show()
            channels = dialog.findChild(QScrollArea, "ExportChannels")
            self.assertEqual(channels.viewport().grab().toImage().pixelColor(4, 4).name(), "#0f141a")
            dialog._set_running(True)
            self.assertEqual(dialog.export_button.grab().toImage().pixelColor(12, 12).name(), "#181d25")
            dialog._set_running(False)
            existing = root / dialog._filename(33, start, end)
            existing.write_bytes(b"earlier recording")
            concurrent_downloads = threading.Barrier(2)
            received = []
            stopped = []

            def download(user, channel, start_dt, end_dt, path):
                received.append((user, channel, start_dt, end_dt))
                if channel in (33, 34):
                    concurrent_downloads.wait(2)
                if channel == 34:
                    raise RuntimeError("录像机拒绝下载")
                path.write_bytes(f"channel {channel}".encode())
                return channel

            sdk.start_download_by_time = download
            sdk.get_download_pos = lambda _handle: 100
            sdk.stop_download = stopped.append
            with (patch("app.ui.export_dialog.find_ffmpeg_executable", return_value="ffmpeg"),
                  patch("app.ui.export_dialog.remux_to_mp4", side_effect=simulate_remux)):
                dialog.export_button.click()
                self._wait_until(lambda: not dialog._running, timeout=10)
            self.assertCountEqual(received, [(17, number, start, end) for number in range(33, 42)])
            self.assertCountEqual(stopped, [33, *range(35, 42)])
            self.assertEqual(existing.read_bytes(), b"earlier recording")
            self.assertEqual(existing.with_stem(f"{existing.stem}_2").read_bytes(), b"channel 33")
            self.assertEqual((root / dialog._filename(41, start, end)).read_bytes(), b"channel 41")
            self.assertEqual(dialog.output_count, 8)
            self.assertIn("录像机拒绝下载", dialog.channel_status[34].text())
            self.assertTrue(dialog.channel_checks[34].isChecked())
            self.assertFalse(dialog.channel_checks[33].isChecked())
            dialog.close()

    def test_nine_channel_playback_and_zoom_preserve_selection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dev = DeviceConfig(name="测试录像机")
            sdk = SimulatedSDK()
            win = MainWindow(sdk, ConfigStore(Path(tmp)), AppConfig(devices=[dev], auto_connect_on_start=False))
            try:
                win.show()
                win._on_connect_all()
                self._wait_until(lambda: win.device_manager.get_session(dev.id).status == "online")
                win._jump_to_playback(dev.id, 35)
                panel = win.playback_panel
                self._wait_until(lambda: panel._play_handle >= 0)
                primary = panel._play_handle
                hwnd = int(panel.video_surface.winId())
                self._assert_video_bounds(self._video_bounds(win, panel.video_surface, hwnd))
                single_width = panel.video_surface.width()
                self.assertFalse(panel._single_view)
                QTest.mouseDClick(panel.video_surface, Qt.MouseButton.LeftButton)
                QTest.qWait(400)
                self.assertEqual([channel for channel, *_ in sdk.playback_starts], [35])
                self.assertEqual(panel._play_handle, primary)

                chosen = {33, *range(35, 43)}
                button_states = []

                def choose_nine() -> None:
                    dialog = QApplication.activeModalWidget()
                    cameras = dialog.findChild(QListWidget)
                    buttons = dialog.findChild(QDialogButtonBox)
                    apply = next(button for button in buttons.buttons()
                                 if buttons.buttonRole(button) == QDialogButtonBox.ButtonRole.AcceptRole)
                    first = cameras.item(0)
                    first_row = cameras.visualItemRect(first)
                    QTest.mouseClick(cameras.viewport(), Qt.MouseButton.LeftButton,
                                     pos=first_row.center())
                    button_states.append(first.checkState() == Qt.CheckState.Checked)
                    checked_view = cameras.viewport().grab()
                    QTest.keyClick(cameras, Qt.Key.Key_Space)
                    button_states.append(first.checkState() == Qt.CheckState.Unchecked)
                    unchecked_view = cameras.viewport().grab()
                    sample = (first_row.topRight() + QPoint(-18, first_row.height() // 2)) * checked_view.devicePixelRatio()
                    button_states.append(checked_view.toImage().pixelColor(sample) != unchecked_view.toImage().pixelColor(sample))
                    for channel in chosen:
                        cameras.item(channel - 33).setCheckState(Qt.CheckState.Checked)
                    cameras.item(1).setCheckState(Qt.CheckState.Checked)
                    button_states.append(apply.isEnabled())
                    cameras.item(1).setCheckState(Qt.CheckState.Unchecked)
                    button_states.append(apply.isEnabled())
                    dialog.accept()

                QTimer.singleShot(0, choose_nine)
                panel.choose_channels_btn.click()
                self.assertEqual(button_states, [True, True, True, False, True])
                # The SDK records each start before Qt delivers the ready
                # notification. This test seeks already opened streams.
                self._wait_until(lambda: len(sdk.playback_starts) == 10 and len(panel._streams) == 9
                                 and all(tile.handle >= 0 for tile in panel._streams))
                self.assertCountEqual([channel for channel, *_ in sdk.playback_starts[1:]], chosen)
                self.assertEqual(panel.video_grid_layout.count(), 9)
                self.assertEqual(panel.video_grid_layout.getItemPosition(8), (2, 2, 1, 1))
                export_candidates = []
                with patch.object(ExportDialog, "exec", lambda dialog: export_candidates.extend(dialog.channels)):
                    panel.export_btn.click()
                self.assertCountEqual(export_candidates, chosen)
                primary = panel._play_handle
                hwnd = int(panel.video_surface.winId())
                self.assertLess(panel.video_surface.width(), single_width)
                self._assert_video_bounds(self._video_bounds(win, panel.video_surface, hwnd))
                QTest.mouseDClick(panel.video_surface, Qt.MouseButton.LeftButton)
                self.assertTrue(panel._single_view)
                self.assertTrue(all(tile.isHidden() for tile in panel._secondary_tiles))
                retained = [t.handle for t in panel._secondary_tiles]
                checked = []
                with patch.object(ExportDialog, "exec", lambda d: checked.extend(
                        k for k, c in d.channel_checks.items() if c.isChecked())):
                    panel.export_btn.click()
                self.assertEqual(checked, [panel._selected_channel])
                win._on_escape()
                self.assertFalse(panel._single_view)
                self.assertEqual([t.handle for t in panel._secondary_tiles], retained)
                panel._focus_tile(panel._secondary_tiles[0])
                self.assertTrue(panel._single_view)
                self.assertTrue(panel.exit_zoom())
                self.assertEqual(panel._play_handle, primary)

                first_recording = sdk.playback_starts[1][1]
                old_time = first_recording + timedelta(minutes=45)
                target = first_recording + timedelta(minutes=15)
                panel._set_play_time(old_time)
                sdk.playback_osd_time = lambda handle: old_time if handle == primary else target + timedelta(seconds=1)
                sdk.playback_starts.clear()
                panel._on_timeline_seek(target)
                panel._poll_osd_time()
                self._wait_until(lambda: panel._seek_pending is None)
                self.assertEqual(sdk.seeks, [target] * 9)
                self.assertEqual(panel._play_handle, primary)
                self.assertEqual(sdk.playback_starts, [])
            finally:
                sdk.release_search.set()
                win.close()

    def test_hik_playback_exception_is_scoped_to_the_matching_session(self) -> None:
        sdk = HikSDK()
        sdk._dll = Mock()
        sdk._dll.NET_DVR_GetPlayBackPos.return_value = 0
        sdk._playback_sessions[7] = (5, False)
        sdk._exception_callback(EXCEPTION_PLAYBACK, 9, 7, None)
        self.assertEqual(sdk.playback_progress(7), 0)
        sdk._exception_callback(EXCEPTION_PLAYBACK, 5, 7, None)
        self.assertEqual(sdk.playback_progress(7), 200)
        sdk.stop_playback(7)
        sdk._exception_callback(EXCEPTION_PLAYBACK, 5, 7, None)
        self.assertNotIn(7, sdk._playback_sessions)

    def test_playback_resumes_from_last_recorded_time_and_does_not_retry_end_or_stop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sdk = SimulatedSDK()
            progress = {}
            osd_times = {}
            sdk.playback_progress = lambda handle: progress.get(handle, 0)
            sdk.playback_osd_time = osd_times.get
            dev = DeviceConfig(name="测试录像机")
            window = MainWindow(sdk, ConfigStore(Path(tmp)), AppConfig(devices=[dev], auto_connect_on_start=False))
            try:
                window.show()
                window._on_connect_all()
                self._wait_until(lambda: window.device_manager.get_session(dev.id).status == "online")
                window._jump_to_playback(dev.id, 35)
                panel = window.playback_panel
                self._wait_until(lambda: panel._play_handle >= 0)
                initial = panel._play_handle
                _, start, end = sdk.playback_starts[-1]
                resume_at = start + timedelta(seconds=37)
                for speed in (2, 16, 32):
                    panel.speed_buttons[speed].click()
                    self._wait_until(lambda: panel._speed == speed)
                osd_times[initial] = resume_at
                panel._poll_osd_time()
                self._wait_until(lambda: panel._current_time == resume_at)
                progress[initial] = 200
                panel._poll_osd_time()
                self._wait_until(panel._resume_timer.isActive)
                self.assertEqual(panel._current_time, resume_at)
                self.assertIn("续播", panel.osd_label.text())
                self._wait_until(lambda: panel._play_handle >= 0)
                self.assertNotEqual(panel._play_handle, initial)
                self.assertEqual(sdk.playback_starts[-1], (35, resume_at, end))
                self.assertEqual(panel._speed, 32)
                progress[panel._play_handle] = 100
                panel._poll_osd_time()
                self._wait_until(lambda: panel.osd_label.text() == "回放已结束")
                self.assertFalse(panel._resume_timer.isActive())

                self.assertTrue(panel._start_playback_range(start, end))
                self._wait_until(lambda: panel._play_handle >= 0)
                progress[panel._play_handle] = 200
                panel._poll_osd_time()
                self._wait_until(panel._resume_timer.isActive)
                panel._on_stop_clicked()
                self.assertFalse(panel._resume_timer.isActive())
                attempts = len(sdk.playback_starts)
                panel._retry_playback()
                self.assertEqual(len(sdk.playback_starts), attempts)

                self.assertTrue(panel._start_playback_range(start, end))
                self._wait_until(lambda: panel._play_handle >= 0)
                progress[panel._play_handle] = 200
                panel._poll_osd_time()
                self._wait_until(panel._resume_timer.isActive)
                with patch.object(sdk, "start_playback_by_time", side_effect=OSError("录像流暂不可用")) as retry:
                    for attempt in range(1, len(panel.RETRY_DELAYS) + 1):
                        self.assertTrue(panel._resume_timer.isActive())
                        panel._resume_timer.stop()
                        panel._retry_playback()
                        self._wait_until(lambda: retry.call_count == attempt
                                         and panel._primary_tile not in panel._streams)
                    self.assertEqual(retry.call_count, len(panel.RETRY_DELAYS))
                    self.assertFalse(panel._resume_timer.isActive())
                    self.assertIn("点击播放", panel.osd_label.text())
            finally:
                window.close()

    def test_failed_stop_prevents_playback_surface_reuse(self):
        with tempfile.TemporaryDirectory() as tmp:
            sdk = SimulatedSDK()
            dev = DeviceConfig(name="recorder")
            win = MainWindow(sdk, ConfigStore(Path(tmp)), AppConfig(devices=[dev], auto_connect_on_start=False))
            try:
                win.show()
                win._on_connect_all()
                self._wait_until(lambda: win.device_manager.get_session(dev.id).status == "online")
                win._switch_tab(1, camera=(dev.id, 33))
                panel = win.playback_panel
                self._wait_until(lambda: panel._play_handle >= 0)
                old = panel._play_handle
                start, end = panel._active_play_start, panel._active_play_end
                count = len(sdk.playback_starts)
                sdk.stop_playback = Mock(side_effect=[RuntimeError("busy"), RuntimeError("busy"), None])
                panel._start_playback_range(start, end)
                self._wait_until(lambda: sdk.stop_playback.call_count == 2 and not panel._streams)
                self.assertEqual(len(sdk.playback_starts), count)
                panel._start_playback_range(start, end)
                self._wait_until(lambda: panel._play_handle >= 0)
                self.assertEqual([c.args for c in sdk.stop_playback.call_args_list], [(old,)] * 3)
                self.assertNotEqual(panel._play_handle, old)
            finally:
                sdk.stop_playback = Mock()
                sdk.release_search.set()
                win.close()

    def test_playback_secondary_interruption_only_restarts_affected_tile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sdk = SimulatedSDK()
            progress = {}
            sdk.playback_progress = lambda handle: progress.get(handle, 0)
            dev = DeviceConfig(name="测试录像机")
            window = MainWindow(sdk, ConfigStore(Path(tmp)), AppConfig(devices=[dev], auto_connect_on_start=False))
            try:
                window.show()
                window._on_connect_all()
                self._wait_until(lambda: window.device_manager.get_session(dev.id).status == "online")
                window._switch_tab(1, camera=(dev.id, None))
                panel = window.playback_panel
                panel.select_channels(dev.id, (35, 33, 36, 42))
                self._wait_until(lambda: panel._play_handle >= 0)
                tile, unaffected = panel._secondary_tiles[:2]
                self._wait_until(lambda: all(t.handle >= 0 for t in panel._secondary_tiles if t.channel is not None))
                primary = panel._play_handle
                steady = unaffected.handle
                interrupted = tile.handle
                progress[interrupted] = 200
                panel._poll_osd_time()
                self._wait_until(lambda: tile.handle < 0)
                self.assertIn("续播", tile.placeholder.text())
                tile.retry_due = 0.0
                panel._poll_osd_time()
                self._wait_until(lambda: tile.handle >= 0)
                self.assertNotEqual(tile.handle, interrupted)
                self.assertEqual(unaffected.handle, steady)
                panel.edit_group((dev.id, 42), remove=True)
                self.assertEqual(unaffected.handle, steady)
                panel.edit_group((dev.id, 42))
                self.assertEqual(unaffected.handle, steady)
                self.assertEqual(panel._play_handle, primary)
                progress[primary] = 100
                panel._poll_osd_time()
                self._wait_until(lambda: panel._play_handle == -1)
                self.assertEqual(unaffected.handle, steady)
                self.assertEqual(panel._play_handle, -1)
            finally:
                sdk.release_search.set()
                window.close()

    def test_nine_channel_control_waits_for_anchor_and_runs_followers_in_parallel(self) -> None:
        backend = SimulatedSDK()
        sdk = DeviceSDK(backend, SimulatedSDK())
        dev = DeviceConfig(name="recorder")
        release = threading.Event()
        calls = []
        with tempfile.TemporaryDirectory() as tmp:
            win = MainWindow(sdk, ConfigStore(Path(tmp)), AppConfig(devices=[dev], auto_connect_on_start=False))
            try:
                win._on_connect_all()
                self._wait_until(lambda: win.device_manager.get_session(dev.id).status == "online")
                win._switch_tab(1, camera=(dev.id, None))
                panel = win.playback_panel
                panel.select_channels(dev.id, tuple(range(33, 42)))
                self._wait_until(lambda: all(t.handle >= 0 for t in [panel._primary_tile, *panel._secondary_tiles]))
                anchor = sdk._target(panel._play_handle)[1]

                def pause(handle, command):
                    calls.append(handle)
                    if handle != anchor:
                        release.wait(4)

                backend.playback_control = pause
                panel._on_pause_clicked()
                self._wait_until(lambda: len(calls) >= 4)
                self.assertEqual(calls[0], anchor)
                self.assertFalse(panel._is_paused)
                release.set()
                self._wait_until(lambda: panel._is_paused)
                self.assertEqual(len(set(calls)), 9)
            finally:
                release.set()
                win.close()

    def test_nine_channel_seek_stays_responsive_and_keeps_latest_requested_time(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hik = SimulatedSDK()
            sdk = DeviceSDK(hik, SimulatedSDK())
            recorder = DeviceConfig(name="录像机")
            window = MainWindow(sdk, ConfigStore(Path(tmp)), AppConfig(devices=[recorder], auto_connect_on_start=False))
            entered_stop = threading.Event()
            release_stop = threading.Event()
            retired = []
            gui_thread = threading.get_ident()

            def delayed_stop(handle):
                retired.append((handle, threading.get_ident()))
                entered_stop.set()
                release_stop.wait(3)

            try:
                window.show()
                window._on_connect_all()
                self._wait_until(lambda: window.device_manager.get_session(recorder.id).status == "online")
                window._switch_tab(1, camera=(recorder.id, None))
                panel = window.playback_panel
                channels = tuple(range(33, 42))
                panel.select_channels(recorder.id, channels)
                self._wait_until(lambda: all(tile.handle >= 0 for tile in [panel._primary_tile, *panel._secondary_tiles]))
                first = hik.playback_starts[0][1]
                hik.playback_starts.clear()
                with (patch.object(hik, "playback_seek_time", side_effect=NotImplementedError),
                      patch.object(hik, "stop_playback", side_effect=delayed_stop)):
                    panel._on_timeline_seek(first + timedelta(minutes=10))
                    self._wait_until(entered_stop.is_set)
                    self.assertIs(panel.video_stage.currentWidget(), panel.video_placeholder)
                    heartbeat = []
                    QTimer.singleShot(0, lambda: heartbeat.append(True))
                    self._wait_until(lambda: bool(heartbeat))
                    latest = first + timedelta(minutes=25)
                    panel._on_timeline_seek(latest)
                    self.assertEqual(panel._current_time, latest)
                    self.assertEqual(hik.playback_starts, [])
                    release_stop.set()
                    self._wait_until(lambda: all(tile.handle >= 0 for tile in [panel._primary_tile, *panel._secondary_tiles]))
                    self.assertCountEqual([(channel, start) for channel, start, _ in hik.playback_starts],
                                          [(channel, latest) for channel in channels])
                    self.assertEqual(len({handle for handle, _ in retired}), 9)
                    self.assertTrue(all(worker != gui_thread for _, worker in retired))

                    starting = threading.Event()
                    release_start = threading.Event()
                    late_handles = []
                    start_playback = hik.start_playback_by_time

                    def delayed_start(*args):
                        handle = start_playback(*args)
                        late_handles.append(handle)
                        starting.set()
                        release_start.wait(3)
                        return handle

                    with patch.object(hik, "start_playback_by_time", side_effect=delayed_start):
                        try:
                            panel._on_timeline_seek(first + timedelta(minutes=40))
                            self._wait_until(starting.is_set)
                            panel._on_stop_clicked()
                            self.assertEqual(panel._play_handle, -1)
                        finally:
                            release_start.set()
                        self._wait_until(lambda: set(late_handles) <= {handle for handle, _ in retired})
                    self.assertTrue(1 <= len(late_handles) <= 3)
                    self.assertTrue(all(sum(h == handle for h, _ in retired) == 1 for handle in late_handles))
                    self.assertEqual(panel.osd_label.text(), "回放已停止")
            finally:
                release_stop.set()
                hik.release_search.set()
                window.close()
                sdk.cleanup()

    def test_device_groups_include_new_empty_and_existing_groups(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = ConfigStore(Path(tmp))
            cfg = AppConfig(
                devices=[DeviceConfig(name="旧设备", group="已有分组", enabled=False)],
                auto_connect_on_start=False,
            )
            win = MainWindow(SimulatedSDK(), store, cfg)
            try:
                with patch("app.ui.main_window.QInputDialog.getText", return_value=(" 新分组 ", True)):
                    win._on_add_group()
                self.assertEqual(win.device_tree.currentItem().text(0), "新分组")
                self.assertEqual(win.device_tree.currentItem().childCount(), 0)
                saved = store.load()
                dlg = DeviceDialog(win.device_manager, groups=saved.group_names(), selected_group="新分组")
                self.assertGreaterEqual(dlg.group_combo.findText("已有分组"), 0)
                self.assertEqual(dlg.build_config().group, "新分组")
                dlg.group_combo.setCurrentText("自定义")
                self.assertEqual(dlg.build_config().group, "自定义")
                dlg.close()
            finally:
                win.close()

    def test_hik_default_stream_ids_are_replaced_when_channel_names_become_available(self) -> None:
        sdk = HikSDK()
        sdk._dll = Mock()
        sdk._initialized = True
        manual_name = [""]

        def read_names(_user, request):
            if "/Streaming/channels" in request:
                return ET.fromstring(
                    f"<StreamingChannelList>"
                    f"<StreamingChannel><id>101</id><name>101</name><channelName>{manual_name[0]}</channelName>"
                    f"</StreamingChannel>"
                    f"<StreamingChannel><id>201</id><name>201</name><channelName>1号位-细节</channelName>"
                    f"</StreamingChannel></StreamingChannelList>"
                )
            return None

        with (
            patch.object(sdk, "_get_isapi_xml", side_effect=read_names) as read,
            patch.object(sdk, "_get_piccfg_channel_name", return_value="101") as picture,
        ):
            channels = sdk.enumerate_channels(17, 2, 1, 0, 33)
            self.assertEqual([channel.name for channel in channels], ["摄像头1", "1号位-细节"])
            picture.assert_called_once_with(17, 1)
            login = LoginResult(17, "recorder", 2, 1, 0, 33, channels)
            manual_name[0] = "1号位-全景"
            read.reset_mock()
            picture.reset_mock()
            updated = sdk.refresh_channels(17, login)
            self.assertEqual([channel.name for channel in updated], ["1号位-全景", "1号位-细节"])
            self.assertEqual(read.call_count, 3)
            picture.assert_not_called()
            read.reset_mock()
            self.assertEqual(sdk.refresh_channels(17, login), channels)
            read.assert_not_called()

    def test_dahua_retries_default_channel_names_when_status_list_is_temporarily_empty(self) -> None:
        sdk = DahuaSDK()
        sdk._dll = Mock()
        login = LoginResult(17, "recorder", 0, 0, 2, 0, [
            ChannelInfo(0, "通道1", display_index=1),
            ChannelInfo(1, "原有备注", display_index=2),
        ])
        with (
            patch.object(sdk, "_channel_states", return_value={}),
            patch.object(sdk, "_channel_names", return_value={0: "入口", 1: "另一备注"}) as names,
        ):
            updated = sdk.refresh_channels(17, login)
            self.assertEqual([channel.name for channel in updated], ["入口", "原有备注"])
            self.assertEqual(sdk.refresh_channels(17, login), login.channels)
            names.assert_called_once_with(17)

    def test_device_reconnect_keeps_known_remarks_and_still_retries_device_names(self) -> None:
        sdk = SimulatedSDK()
        def result(serial, name):
            return LoginResult(1, serial, 0, 0, 1, 33, [ChannelInfo(33, name, display_index=1)])

        sdk.login = Mock(side_effect=[result("first", "原料仓"), result("first", "101"), result("second", "101")])
        sdk.refresh_channels = Mock(return_value=result("first", "退货区").channels)
        manager = DeviceManager(sdk)
        device = DeviceConfig(name="测试录像机")
        try:
            manager.connect_device(device)
            session = manager.get_session(device.id)
            self._wait_until(lambda: session.status == "online")
            self.assertEqual(session.channels[0].name, "原料仓")
            manager.disconnect_device(device.id)
            manager.connect_device(device)
            self._wait_until(lambda: session.status == "online")
            self.assertEqual(session.channels[0].name, "原料仓")
            manager.refresh_connections()
            self._wait_until(lambda: session.channels[0].name == "退货区")
            sdk.refresh_channels.assert_called_once()
            manager.disconnect_device(device.id)
            manager.connect_device(device)
            self._wait_until(lambda: session.status == "online")
            self.assertEqual(session.channels[0].name, "101")
        finally:
            manager.shutdown()

    def test_device_without_channel_status_still_allows_preview(self) -> None:
        sdk = SimulatedSDK()
        login = sdk.login

        def login_without_status(*args):
            result = login(*args)
            for channel in result.channels:
                channel.online = False
                channel.status_known = False
            return result

        sdk.login = login_without_status
        manager = DeviceManager(sdk)
        device = DeviceConfig(name="测试录像机")
        try:
            manager.connect_device(device)
            session = manager.get_session(device.id)
            self._wait_until(lambda: session.status == "online")
            self.assertTrue(session.channels)
            self.assertTrue(all(channel.online for channel in session.channels))
        finally:
            manager.shutdown()

    def test_hik_502_uses_the_native_player_and_closes_matching_sound(self) -> None:
        sdk = HikSDK()
        sdk._player = Mock()
        dll = Mock()
        dll.NET_DVR_OpenSound.return_value = 0
        dll.NET_DVR_GetLastError.return_value = 502
        dll.NET_DVR_GetRealPlayerIndex.return_value = 0
        with patch.object(sdk, "_require_dll", return_value=dll):
            sdk.set_preview_sound(17, True)
            sdk.set_preview_sound(17, False)
        sdk._player.PlayM4_PlaySoundShare.assert_called_once_with(0)
        sdk._player.PlayM4_StopSoundShare.assert_called_once_with(0)
        dll.NET_DVR_CloseSound.assert_not_called()

    def test_preview_sound_uses_matching_sdk_mode(self) -> None:
        sdk = HikSDK()
        dll = Mock()
        with patch.object(sdk, "_require_dll", return_value=dll):
            sdk.set_preview_sound(17, True)
            sdk.set_preview_sound(17, False)
            dll.NET_DVR_OpenSound.assert_called_once_with(17)
            dll.NET_DVR_CloseSound.assert_called_once_with()
            dll.NET_DVR_OpenSoundShare.assert_not_called()
            dll.NET_DVR_OpenSound.return_value = 0
            dll.NET_DVR_GetLastError.return_value = 42
            sdk.set_preview_sound(22, True)
            sdk.set_preview_sound(22, False)
            dll.NET_DVR_OpenSoundShare.assert_called_once_with(22)
            dll.NET_DVR_CloseSoundShare.assert_called_once_with(22)

    def test_ptz_close_during_start_queues_one_stop(self) -> None:
        sdk = Mock()
        sdk.ptz_capabilities.return_value = {"panLeft"}
        entered, release = threading.Event(), threading.Event()
        calls = []

        def control(*args, stop, speed):
            calls.append(stop)
            if not stop:
                entered.set()
                release.wait(4)

        sdk.ptz_control.side_effect = control
        dialog = PtzDialog(sdk, 1, 33, "camera")
        finished = []
        dialog.finished.connect(finished.append)
        try:
            self._wait_until(lambda: dialog.buttons["panLeft"].isEnabled())
            dialog._start("panLeft")
            self.assertTrue(entered.wait(1))
            dialog._stop()
            dialog.reject()
            QTest.qWait(20)
            self.assertFalse(finished)
            self.assertEqual(calls, [False])
        finally:
            release.set()
        self._wait_until(lambda: bool(finished))
        self.assertEqual(calls, [False, True])

    def test_ptz_failed_stop_retries_once_and_allows_close(self) -> None:
        sdk = Mock()
        sdk.ptz_capabilities.return_value = {"panLeft"}
        sdk.ptz_control.side_effect = [None, OSError("offline"), OSError("offline")]
        dialog = PtzDialog(sdk, 1, 33, "camera")
        finished = []
        dialog.finished.connect(finished.append)
        self._wait_until(lambda: dialog.buttons["panLeft"].isEnabled())
        dialog._start("panLeft")
        dialog.reject()
        self._wait_until(lambda: bool(finished))
        self.assertEqual([c.kwargs["stop"] for c in sdk.ptz_control.call_args_list], [False, True, True])
        self.assertIn("未确认云台停止", dialog.status.text())

    def test_ptz_only_enables_reported_commands_and_stops_on_release(self) -> None:
        sdk = Mock()
        sdk.ptz_capabilities.return_value = frozenset({"panLeft", "zoomIn"})
        dialog = PtzDialog(sdk, 8, 34, "测试球机")
        self._wait_until(lambda: dialog.buttons["panLeft"].isEnabled())
        self.assertFalse(dialog.buttons["panRight"].isEnabled())
        dialog.buttons["panLeft"].click()
        self._wait_until(lambda: dialog._motion is None)
        self.assertEqual(
            [call.kwargs for call in sdk.ptz_control.call_args_list],
            [{"stop": False, "speed": 3}, {"stop": True, "speed": 3}],
        )
        self.assertEqual([call.args for call in sdk.ptz_control.call_args_list], [(8, 34, "panLeft")] * 2)
        dialog._start("zoomIn")
        dialog.reject()
        self._wait_until(lambda: dialog._motion is None)
        self.assertEqual(sdk.ptz_control.call_count, 4)
        self.assertTrue(sdk.ptz_control.call_args.kwargs["stop"])

    def test_hik_ptz_3d_zoom_clamps_point_frame(self) -> None:
        sdk = HikSDK()
        sdk._dll = Mock()
        sdk._initialized = True
        captured = []

        def zoom(user_id, channel, frame):
            captured.append(
                (user_id, channel, frame._obj.xTop, frame._obj.yTop,
                 frame._obj.xBottom, frame._obj.yBottom, frame._obj.bCounter)
            )
            return True

        sdk._dll.NET_DVR_PTZSelZoomIn_EX.side_effect = zoom
        sdk.ptz_3d_zoom(17, 33, -5, 300, 120, 140)
        self.assertEqual(captured, [(17, 33, 0, 255, 120, 140, 0)])

        sdk._dll.NET_DVR_PTZSelZoomIn_EX.side_effect = None
        sdk._dll.NET_DVR_PTZSelZoomIn_EX.return_value = False
        sdk._dll.NET_DVR_GetLastError.return_value = 23
        with self.assertRaises(HikSDKError) as caught:
            sdk.ptz_3d_zoom(17, 33, 1, 1, 2, 2)
        self.assertEqual(caught.exception.error_code, 23)

    def test_video_surface_normalizes_3d_selection(self) -> None:
        surface = VideoSurface()
        surface.resize(200, 100)
        surface.show()
        selected = []
        surface.zoom3d_selected.connect(lambda *args: selected.append(args))
        surface.set_zoom3d_mode(True)
        QTest.mousePress(surface, Qt.MouseButton.LeftButton, pos=QPoint(10, 10))
        QTest.mouseMove(surface, QPoint(110, 60))
        QTest.mouseRelease(surface, Qt.MouseButton.LeftButton, pos=QPoint(110, 60))
        surface.close()
        self.assertEqual(selected, [(13, 26, 140, 153)])

    def test_video_grid_3d_zoom_requires_selected_assignment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            grid = VideoGridWidget(SimulatedSDK(), Path(tmp))
            try:
                states = []
                grid.zoom3d_state_changed.connect(states.append)
                self.assertFalse(grid.begin_3d_zoom())
                grid.slots[0].assignment = SlotAssignment("dev", "NVR", 17, 33, "大门")
                grid.select_slot(0)
                self.assertTrue(grid.begin_3d_zoom())
                self.assertTrue(grid.slots[0].surface.zoom3d_active)
                self.assertEqual(states, [True])
                grid.cancel_3d_zoom()
                self.assertFalse(grid.slots[0].surface.zoom3d_active)
                self.assertEqual(states, [True, False])
            finally:
                grid.shutdown()
                grid.close()

    def test_initial_recorder_and_double_click_switch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = ConfigStore(Path(tmp))
            first, second = DeviceConfig(name="第一台", host="first"), DeviceConfig(name="第二台", host="second")
            cfg = AppConfig(devices=[first, second], auto_connect_on_start=True)
            sdk = SimulatedSDK()
            win = MainWindow(sdk, store, cfg)
            try:
                self._wait_until(lambda: bool(sdk.live))
                self.assertEqual(win.grid_combo.currentData(), 9)
                self.assertEqual(sdk.logins, ["first"])
                old_handles = set(sdk.live)
                selected = win.device_tree.topLevelItem(1).child(1)
                win._on_tree_double_clicked(selected, 0)
                # The login worker records its call before Qt publishes channels.
                # A retiring first-device stream can still be in sdk.live then.
                self._wait_until(lambda: any(
                    slot.assignment and slot.assignment.device_id == second.id
                    and slot.assignment.real_handle in sdk.live for slot in win.video_grid.slots
                ))
                self.assertEqual(sdk.logins, ["first", "second"])
                self.assertEqual(win._active_device_id, second.id)
                self._wait_until(lambda: not (old_handles & set(sdk.live)))
                self.assertEqual(win.video_grid.total_pages(), 8)
                self.assertTrue(all(item[0] == second.id for item in win._build_playlist()))
            finally:
                win.close()

    def test_recorder_order_persists_and_selects_the_first_enabled_device_at_startup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = ConfigStore(Path(tmp))
            disabled = DeviceConfig(name="停用设备", host="disabled", enabled=False)
            first = DeviceConfig(name="第一台", host="first")
            second = DeviceConfig(name="第二台", host="second", group="仓库")
            config = AppConfig(devices=[disabled, first, second], auto_connect_on_start=False)
            sdk = SimulatedSDK()
            window = MainWindow(sdk, store, config)
            try:
                def reorder(dialog):
                    dialog.devices.setCurrentRow(2)
                    dialog.up_button.click()
                    dialog.down_button.click()
                    dialog.up_button.click()
                    self.assertIn("第二台", dialog.preferred.text())
                    dialog.accept()
                    return dialog.result()

                with patch.object(DeviceOrderDialog, "exec", reorder):
                    action = next(action for action in window.group_menu.actions() if action.text() == "录像机排序…")
                    action.trigger()
                saved = store.load()
                self.assertEqual([device.id for device in saved.devices], [disabled.id, second.id, first.id])
                self.assertEqual(saved.group_names(), ["默认分组", "仓库"])
                self.assertEqual(saved.devices[1].group, "仓库")
                self.assertFalse(sdk.logins)
            finally:
                window.close()

            saved.auto_connect_on_start = True
            startup = MainWindow(sdk, store, saved)
            try:
                self._wait_until(lambda: bool(sdk.live))
                self.assertEqual(sdk.logins, ["second"])
                self.assertEqual(startup._active_device_id, second.id)
            finally:
                startup.close()

    def test_dahua_stop_keeps_reused_callback_and_restores_failed_stop(self) -> None:
        sdk = DahuaSDK()
        sdk._dll = dll = Mock()
        dll.CLIENT_PlayBackByTimeEx.return_value = 7
        start = datetime(2026, 1, 1)

        def open_playback(percent):
            sdk.start_playback_by_time(1, 0, start, start + timedelta(hours=1), 1)
            callback, token = dll.CLIENT_PlayBackByTimeEx.call_args.args[5:7]
            callback(7, 100, percent, token)
            return callback, token

        key = ("play", 7)
        callback, token = open_playback(19)
        old = sdk._callbacks[key]
        sdk._stop_with_callback("play", 7, lambda handle: False)
        self.assertIs(sdk._callbacks[key], old)
        self.assertEqual(sdk.playback_progress(7), 19)

        def reuse(handle):
            open_playback(2)
            return True

        sdk._stop_with_callback("play", 7, reuse)
        self.assertIsNot(sdk._callbacks[key], old)
        callback(7, 100, 0xffffffff, token)
        self.assertEqual(sdk.playback_progress(7), 2)
        sdk.stop_playback(7)
        self.assertFalse(sdk._states)

    def test_preview_warm_once_only_for_enabled_hik_devices(self):
        backend = Mock()
        sdk = DeviceSDK(backend, None)
        self.addCleanup(sdk.cleanup)
        dev = DeviceConfig(host="nvr.local")
        sdk.warm_preview([replace(dev, enabled=False), replace(dev, vendor="dahua")])
        self.assertIsNone(sdk._warm_future)
        sdk.warm_preview([dev])
        sdk.warm_preview([dev])
        sdk._warm_future.result(timeout=2)
        backend.warm_preview.assert_called_once_with()
        backend.login.assert_not_called()

    def test_page_stats_wall_login_refresh_snapshot_and_finish(self):
        from types import SimpleNamespace
        from app.preview_stats import PageStats
        records = []
        stats = PageStats("大屏", lambda level, message: records.append(message))
        a, b = ("A", "A", 1, 33, "a"), ("B", "B", 2, 34, "b")
        stats.begin(0, [a, ("B", "B", -1, 34, "b"), ("", "", -1, -1, "")], set(), 10)
        ready = {0: SimpleNamespace(item=a, ready=True, has_counter=True)}
        stats.update(ready, 10.5)
        stats.begin(0, [a, b], set(), 12)
        stats.issue(1, "带宽不足")
        stats.update(ready, 25)
        stats.update(ready, 26)
        self.assertEqual(len(records), 1)
        self.assertIn("带宽不足 1 路", records[0])
        ready[1] = SimpleNamespace(item=b, ready=True, has_counter=False)
        stats.update(ready, 27)
        stats.finish("切换", 28)
        self.assertEqual(len(records), 2)
        for value in ("2/2", "首路 500 ms", "页面耗时 17000 ms", "按收包判断 1 路"):
            self.assertIn(value, records[-1])
        stats.begin(1, [a, b], {("B", 34)}, 29)
        stats.finish("切换", 29.1)
        self.assertIn("0/1", records[-1])
        self.assertNotIn("全部就绪", records[-1])

    def test_stream_decision_trace_and_actual_page_ready(self):
        sdk = SimulatedSDK()
        sdk.preview_last_data = lambda handle: float("inf")
        grid = VideoGridWidget(sdk, Path(tempfile.gettempdir()), grid_size=4)
        grid.set_default_stream(1)
        self.addCleanup(grid.shutdown)
        messages = []
        grid.log_emitted.connect(lambda level, message: messages.append(message))
        for ch in range(4):
            grid.memory.observe("A", ch, sub=False, missing=True)
        grid.stats.activation = ("A", 0)
        grid.set_playlist_and_play([("A", "A", 1, ch, str(ch)) for ch in (1, 33)])
        self._wait_until(lambda: all(slot.assignment for slot in grid.slots[:2]))
        grid._check_previews()
        for value in ("整机记忆命中", "通道记忆命中", "含登录等待", "就绪 2/2"):
            self.assertTrue(any(value in msg for msg in messages), value)

    def test_recorder_memory_survives_reimport_but_not_replacement(self):
        memory = StreamMemory()
        dev = DeviceConfig(host="camera.local")
        memory.configure(AppConfig(devices=[dev]))
        memory.bind(dev.id, "recorder-A")
        for ch in range(4):
            memory.observe(dev.id, ch, sub=False, missing=True)
        memory.configure(AppConfig(devices=[]), edited=True)
        dev = replace(dev, id="new")
        memory.configure(AppConfig(devices=[dev]), edited=True)
        self.assertFalse(memory.main_preferred(dev.id, 33))
        memory.bind(dev.id, "recorder-A")
        self.assertTrue(memory.main_preferred(dev.id, 33))
        memory.observe(dev.id, 34, sub=True)
        self.assertFalse(memory.main_preferred(dev.id, 33))
        self.assertTrue(memory.main_preferred(dev.id, 1))
        memory.bind(dev.id, "recorder-B")
        self.assertFalse(memory.main_preferred(dev.id, 1))

    def test_preview_log_matches_only_fresh_unambiguous_errors(self):
        from app.preview_activity import PreviewActivity
        from app.preview_errors import PreviewErrors, BANDWIDTH, NO_SUB, LINK_FAILED

        reader = PreviewErrors()
        state = PreviewActivity(1, endpoint=("192.0.2.1", 33), sub=True)
        line = (b"[2025-01-01 00:00:00.123][ERR] ID-IP-CHAN[2-192.0.2.1-33] "
                b"[CGetTCPStream::LinkToDvr] struOut.dwDevState[57] dwErrCode[0x00600010] "
                b"CommandThread callback exception\r\n")
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            path = directory / "SdkLog_1_W.log"
            path.write_bytes(line)
            reader.poll(directory, {1: state, 2: replace(state)})
            self.assertEqual(state.failure, 0)
            state.started = 2000000000
            reader.poll(directory, {1: state})
            self.assertEqual(state.failure, 0)
            state.started = 0
            reader.poll(directory, {1: state})
            self.assertEqual(state.failure, 0)
            for status, code, expected in [(57, b"00600010", NO_SUB), (800, b"00100105", BANDWIDTH),
                                            (0, b"00000000", LINK_FAILED), (57, b"ffffffff", 57)]:
                with path.open("ab") as f:
                    f.write(line.replace(b"00600010", code).replace(b"[57]", f"[{status}]".encode()))
                reader.poll(directory, {1: state})
                self.assertEqual(state.failure, expected)

    def test_first_payload_notifies_once_even_when_registration_is_late(self):
        from app.preview_activity import PreviewMonitor, PreviewActivity
        monitor = PreviewMonitor()
        calls = []
        for late in (True, False):
            state = PreviewActivity(1)
            monitor.register(2, state)
            if late:
                monitor.data(2, state.token)
            monitor.on_first_data(2, lambda: calls.append(late))
            monitor.data(2, state.token - 1)
            monitor.data(2, state.token)
            monitor.data(2, state.token)
            monitor.release(2, state)
        self.assertEqual(calls, [True, False])

    def test_preview_admission_shared_until_payload_and_slow_group_grace(self):
        from app.preview_budget import PreviewBudget
        sdk = SimulatedSDK()
        sdk.preview_budget = PreviewBudget()
        activity = {}
        sdk.preview_last_data = lambda handle: activity.get(handle, 0)
        grids = [VideoGridWidget(sdk, Path(tempfile.gettempdir()), grid_size=4) for _ in range(2)]
        a, b = grids
        for grid in grids:
            grid.set_preview_mode("compatible")
            grid.set_default_stream(1)
            self.addCleanup(grid.shutdown)
        with patch("app.ui.video_grid.monotonic", return_value=100.0) as clock:
            for idx in range(2):
                a.play_in_slot(idx, "A", "A", 1, idx, str(idx))
            self._wait_until(lambda: all(s.assignment for s in a.slots[:2]))
            b.play_in_slot(0, "A", "A", 1, 33, "33")
            self.assertIn(0, b._retries)
            b.play_in_slot(1, "B", "B", 2, 1, "1")
            self._wait_until(lambda: b.slots[1].assignment)
            clock.return_value += 1.6
            a._check_previews()
            self.assertTrue(all(s.assignment.stream_type == 1 for s in a.slots[:2]))
            activity[a.slots[0].assignment.real_handle] = 101.7
            clock.return_value = 101.8
            a._check_previews()
            b._check_previews()
            self._wait_until(lambda: b.slots[0].assignment)
            self.assertEqual(a._starting_counts()["A"], 2)
            clock.return_value = 103.1
            a._check_previews()
            self._wait_until(lambda: a.slots[1].assignment and a.slots[1].assignment.stream_type == 0)

    def test_preview_async_rejection_and_bandwidth_cooldown(self):
        from app.preview_errors import BANDWIDTH, NO_SUB
        sdk = SimulatedSDK()
        sdk.preview_last_data = lambda handle: 0
        sdk.preview_error = lambda handle: NO_SUB if handle == 1 else BANDWIDTH
        grid = VideoGridWidget(sdk, Path(tempfile.gettempdir()), grid_size=4)
        grid.set_default_stream(1)
        self.addCleanup(grid.shutdown)
        with patch("app.ui.video_grid.monotonic", return_value=100.0) as clock:
            grid.play_in_slot(0, "A", "A", 1, 33, "33")
            self._wait_until(lambda: grid.slots[0].assignment)
            clock.return_value += 0.25
            grid._check_previews()
            self._wait_until(lambda: grid.slots[0].assignment and grid.slots[0].assignment.stream_type == 0)
            grid._check_previews()
            self.assertEqual(grid._retries[0].due, 115.25)
            grid.retry_failed_previews()
            self.assertIsNone(grid.slots[0].assignment)
            self.assertEqual(grid._limit("B"), 4)
            clock.return_value += 15
            grid._check_previews()
            self._wait_until(lambda: grid.slots[0].assignment)
            self.assertEqual(grid.slots[0].assignment.stream_type, 0)
            self.assertEqual(grid._limit("A"), 2)

    def test_initial_link_failure_fast_retry_live_disconnect_backoff(self):
        from app.preview_errors import LINK_FAILED
        sdk = SimulatedSDK()
        sdk.preview_last_data = lambda handle: 0 if handle == 1 else 101
        sdk.preview_error = lambda handle: LINK_FAILED
        grid = VideoGridWidget(sdk, Path(tempfile.gettempdir()), grid_size=4)
        self.addCleanup(grid.shutdown)
        with patch("app.ui.video_grid.monotonic", return_value=100.0) as clock:
            grid.play_in_slot(0, "A", "A", 1, 33, "33", stream_type=0)
            self._wait_until(lambda: grid.slots[0].assignment)
            grid._check_previews()
            self.assertEqual(grid._retries[0].due, 100.5)
            clock.return_value = 100.5
            grid._check_previews()
            self._wait_until(lambda: grid.slots[0].assignment)
            clock.return_value = 101
            grid._check_previews()
            clock.return_value += grid._stall_timeout + 1
            grid._check_previews()
            self.assertGreaterEqual(grid._retries[0].due, clock.return_value + 3)

    def test_preview_retries_with_the_other_stream_after_a_failed_start(self) -> None:
        sdk = SimulatedSDK()
        start = sdk.start_realplay

        def start_without_main_stream(user, channel, hwnd, *, stream_type):
            if stream_type == 0:
                raise HikSDKError("设备网络流量超过能力上限", 800)
            return start(user, channel, hwnd, stream_type=stream_type)

        sdk.start_realplay = start_without_main_stream
        grid = VideoGridWidget(sdk, Path(tempfile.gettempdir()))
        try:
            grid.set_default_stream(0)
            grid.set_grid_size(4)
            grid.set_playlist_and_play([("A", "A", 1, 33, "33")])
            self._wait_until(lambda: grid.slots[0].assignment is not None)
            self.assertEqual(grid.slots[0].assignment.stream_type, 1)
        finally:
            grid.shutdown()
            grid.close()

    def test_fixed_substream_rejected_or_silent_only_switches_affected_tiles(self):
        sdk = SimulatedSDK()
        start = sdk.start_realplay
        calls = []
        now = [100.0]
        activity = {}

        def open_stream(user, channel, hwnd, *, stream_type):
            calls.append((channel, stream_type))
            if channel == 33 and stream_type == 1:
                raise RuntimeError("no substream")
            if channel == 36:
                raise HikSDKError("permission denied", 2)
            handle = start(user, channel, hwnd, stream_type=stream_type)
            activity[handle] = now[0]
            return handle

        sdk.start_realplay = open_stream
        sdk.preview_last_data = activity.get
        grid = VideoGridWidget(sdk, Path(tempfile.gettempdir()), grid_size=4)
        grid.set_default_stream(1)
        self.addCleanup(grid.close)
        self.addCleanup(grid.shutdown)
        with patch("app.ui.video_grid.monotonic", side_effect=lambda: now[0]):
            grid.set_playlist_and_play([("A", "A", 1, ch, str(ch)) for ch in range(33, 37)])
            self._wait_until(lambda: all(slot.assignment for slot in grid.slots[:3])
                             and grid.slots[3].placeholder.text() == "预览失败")
            first, silent, healthy = grid.slots[:3]
            self.assertEqual(first.assignment.stream_type, 0)
            self.assertEqual(silent.assignment.stream_type, 1)
            steady = healthy.assignment.real_handle
            now[0] += grid.SUBSTREAM_START_TIMEOUT
            activity[steady] = now[0]
            grid._check_previews()
            self._wait_until(lambda: silent.assignment is not None and silent.assignment.stream_type == 0)
            self.assertEqual(healthy.assignment.real_handle, steady)
            self.assertEqual(grid.default_stream, 1)
            self.assertCountEqual(calls, [(33, 1), (33, 0), (34, 1), (34, 0), (35, 1), (36, 1)])

            self.assertIsNone(grid.memory.preferred("A", 34))
            now[0] += 0.1
            activity[silent.assignment.real_handle] = now[0]
            grid._check_previews()
            self.assertEqual(grid.memory.preferred("A", 34), 0)
            grid.stop_all()
            grid.set_playlist_and_play([("A", "A", 1, 34, "34")])
            self._wait_until(lambda: first.assignment is not None)
            self.assertEqual(first.assignment.stream_type, 0)
            self.assertEqual(calls.count((34, 1)), 1)

    def test_stream_memory_expiry_persistence_and_device_edit(self):
        device = DeviceConfig(host="camera.local")
        cfg = AppConfig(devices=[device])
        with tempfile.TemporaryDirectory() as tmp, patch("app.stream_memory.time") as clock:
            path = Path(tmp) / "streams.dat"
            clock.return_value = 1000000
            memory = StreamMemory(path)
            memory.configure(cfg)
            memory.observe(device.id, 33, sub=False)
            memory.observe(device.id, 34, sub=False, explicit=True)
            memory.close()
            self.assertNotIn(device.id.encode(), path.read_bytes())
            memory = StreamMemory(path)
            memory.configure(cfg)
            self.assertEqual(memory.preferred(device.id, 33), 0)
            clock.return_value += memory.DAY + 1
            self.assertIsNone(memory.preferred(device.id, 33))
            self.assertEqual(memory.preferred(device.id, 34), 0)
            memory.observe(device.id, 33, sub=False)
            clock.return_value += memory.DAY + 1
            self.assertEqual(memory.preferred(device.id, 33), 0)
            memory.observe(device.id, 33, sub=True)
            self.assertEqual(memory.preferred(device.id, 33), 1)
            clock.return_value += memory.WEEK
            self.assertEqual(memory.preferred(device.id, 34), 0)
            clock.return_value += memory.MONTH
            self.assertIsNone(memory.preferred(device.id, 34))
            memory.configure(replace(cfg, devices=[replace(device, host="new.local")]), edited=True)
            self.assertFalse(memory.entries)
            memory.close()
            self.assertFalse(path.exists())

    def test_stream_memory_stages_and_success_reset(self):
        memory = StreamMemory()
        with patch("app.stream_memory.time", return_value=100.0) as clock:
            for duration in (86400, 7 * 86400, 30 * 86400):
                memory.observe("A", 1, sub=False)
                clock.return_value += duration - 1
                self.assertEqual(memory.preferred("A", 1), 0)
                memory.observe("A", 1, sub=False)  # Concurrent fallback cannot extend expiry.
                clock.return_value += 1
                self.assertIsNone(memory.preferred("A", 1))
            memory.observe("A", 1, sub=True)
            clock.return_value += 29 * 86400
            self.assertEqual(memory.preferred("A", 1), 1)
            memory.observe("A", 1, sub=False)
            clock.return_value += 86400
            self.assertIsNone(memory.preferred("A", 1))

    def test_first_sub_timeout_ignores_reconnect_and_then_respects_live_grace(self):
        sdk = SimulatedSDK()
        activity = {}
        sdk.preview_last_data = lambda handle: activity.get(handle, 0)
        sdk.preview_recovering = lambda handle: 100.1 if handle == 1 else 120
        grid = VideoGridWidget(sdk, Path(tempfile.gettempdir()), grid_size=4)
        grid.set_default_stream(1)
        self.addCleanup(grid.shutdown)
        with patch("app.ui.video_grid.monotonic", return_value=100.0) as clock:
            item = ("A", "A", 1, 33, "门口")
            grid.play_in_slot(0, *item)
            slot = grid.slots[0]
            self._wait_until(lambda: slot.assignment)
            clock.return_value = 101.49
            grid._check_previews()
            self.assertEqual(slot.assignment.stream_type, 1)
            clock.return_value = 101.5
            grid._check_previews()
            self._wait_until(lambda: slot.assignment and slot.assignment.stream_type == 0)
            self.assertIsNone(grid.memory.preferred("A", 33))
            activity[2] = clock.return_value = 102
            grid._check_previews()
            self.assertEqual(grid.memory.preferred("A", 33), 0)
            clock.return_value = 123
            grid._check_previews()
            self.assertEqual(slot.assignment.real_handle, 2)
            clock.return_value = 132
            grid._check_previews()
            self.assertIsNone(slot.assignment)
            self.assertIn(0, grid._retries)

    def test_p0_local_overlay_retry_and_toggle(self):
        sdk = SimulatedSDK()
        sdk.set_motion_overlay = Mock(side_effect=[None, True, True])
        grid = VideoGridWidget(sdk, Path(tempfile.gettempdir()), grid_size=4)
        self.addCleanup(grid.shutdown)
        grid.play_in_slot(0, "A", "NVR", 1, 33, "入口")
        self._wait_until(lambda: grid.slots[0].assignment)
        req = grid._preview_requests[0]
        req.overlay_future.result(timeout=2)
        grid._update_load(0)
        req.overlay_future.result(timeout=2)
        sdk.set_motion_overlay.assert_called_with(1, False)
        grid._hide_motion_grid = False
        grid._update_load(0)
        req.overlay_future.result(timeout=2)
        sdk.set_motion_overlay.assert_called_with(1, True)
        self.assertEqual(sdk.next_handle, 1)

    def test_p0_main_zero_frames_software_then_sub(self):
        sdk = SimulatedSDK()
        sdk.preview_frames = lambda handle: 5 if handle == 3 else 0
        sdk.preview_last_data = lambda handle: clock.return_value
        grid = VideoGridWidget(sdk, Path(tempfile.gettempdir()), grid_size=4)
        self.addCleanup(grid.shutdown)
        grid.set_default_stream(0)
        with patch("app.ui.video_grid.monotonic", return_value=100.) as clock:
            grid.play_in_slot(0, "A", "A", 1, 33, "west")
            for handle in (1, 2, 3):
                self._wait_until(lambda: grid.slots[0].assignment and grid.slots[0].assignment.real_handle == handle)
                request = grid._preview_requests[0]
                self.assertEqual(request.stream_type, int(handle == 3))
                self.assertEqual(request.software_only, handle == 2)
                clock.return_value += 1
                grid._check_previews()
                request.frame_future.result(timeout=2)
                clock.return_value += 7
                grid._check_previews()
            self.assertTrue(request.ready)
            self.assertEqual(grid.default_stream, 0)

    def test_p0_scan_empty_disconnected_and_unknown(self):
        from app.hcnetsdk import NET_DVR_IPPARACFG_V40
        import ctypes
        sdk = HikSDK()
        dll = Mock()
        def scan(user, cmd, group, pointer, size, count):
            cfg = ctypes.cast(pointer, ctypes.POINTER(NET_DVR_IPPARACFG_V40)).contents
            cfg.dwStartDChan = 33
            cfg.struStreamMode[1].uGetStream.struChanInfo.byIPID = 1
            cfg.struStreamMode[2].uGetStream.struChanInfo.byEnable = 1
            return True
        with patch.object(sdk, "_require_dll", return_value=dll):
            dll.NET_DVR_GetDVRConfig.side_effect = scan
            channels = sdk.enumerate_channels(1, 0, 1, 3, 33, retry_names=False)
            self.assertEqual([(c.channel_no,c.online) for c in channels], [(34,False),(35,True)])
            dll.NET_DVR_GetDVRConfig.side_effect = None
            dll.NET_DVR_GetDVRConfig.return_value = True
            channels = sdk.enumerate_channels(1, 0, 1, 3, 33, retry_names=False)
            self.assertEqual(len(channels),3)
            self.assertTrue(all(not c.status_known for c in channels))

    def test_hidden_channels_offline_filter_and_restore(self):
        from app.ui.hidden_channels import HiddenChannelsDialog

        a = DeviceConfig(name="前门", hidden_channels=(33, 34))
        b = DeviceConfig(name="后门", hidden_channels=(34,), enabled=False)
        cfg = AppConfig(devices=[a, b], auto_connect_on_start=False)
        store = Mock(spec=ConfigStore)
        win = MainWindow(SimulatedSDK(), store, cfg)
        self.addCleanup(win.close)
        win.device_manager.get_session(a.id).channels = [ChannelInfo(34, "出口")]
        dialog = HiddenChannelsDialog(win)
        self.assertEqual(dialog.tree.topLevelItemCount(), 2)
        self.assertEqual(dialog.rows[b.id, 34].text(3), "已停用")
        dialog.search.setText("出口")
        dialog.select_visible()
        self.assertEqual(dialog.selected(), {(a.id, 34)})
        store.save.side_effect = OSError("模拟失败")
        with patch.object(QMessageBox, "warning"):
            dialog.submit()
        self.assertEqual(cfg.devices[0].hidden_channels, (33, 34))
        store.save.side_effect = None
        dialog.submit()
        self.assertEqual([d.hidden_channels for d in cfg.devices], [(33,), (34,)])
        self.assertIn("2", win.hidden_btn.text())

    def test_favorite_group_order_and_draft(self):
        a, b = [WallLayout(name, name, "", ()) for name in ("甲", "乙")]
        cfg = AppConfig(favorites=[a, b], auto_connect_on_start=False)
        store = Mock(spec=ConfigStore)
        win = MainWindow(SimulatedSDK(), store, cfg)
        self.addCleanup(win.close)
        with patch.object(win, "_require_manage_password", return_value=False):
            win.views.move_group(b.id, -1)
        store.save.assert_not_called()
        win.views.move_group(b.id, -1)
        self.assertEqual(store.save.call_args.args[0].favorites, [b, a])
        dialog = SecurityDialog(cfg)
        self.addCleanup(dialog.close)
        dialog._lists["favorites"].setCurrentRow(0)
        dialog._move_group(1)
        self.assertEqual(cfg.favorites, [b, a])
        dialog._save()
        self.assertEqual(cfg.favorites, [a, b])

    def test_light_video_controls_and_idle_tiles(self):
        from app.ui.theme import apply_theme
        from app.ui.video_grid import SlotAssignment, VideoSlotWidget
        from app.ui.playback_panel import PlaybackTile

        self.addCleanup(apply_theme, QApplication.instance().property("theme") or "dark")
        apply_theme("light")
        tile = VideoSlotWidget(0)
        playback = PlaybackTile()
        for widget in (tile, playback):
            self.addCleanup(widget.close)
            widget.resize(480, 280)
            widget.show()
        QApplication.processEvents()

        def background(widget):
            return widget.grab().toImage().pixelColor(10, 10).lightness()

        self.assertGreater(background(tile.placeholder), 220)
        self.assertGreater(background(playback.placeholder), 220)
        tile.set_playing(SlotAssignment("a", "设备", 1, 33, "入口"))
        QApplication.processEvents()
        for button in (tile.stream_btn, tile.cap_btn, tile.close_btn):
            self.assertTrue(button.isVisible())
            self.assertFalse(button.icon().isNull())
            self.assertGreater(button.palette().button().color().lightness(), 220)
            self.assertLess(button.palette().buttonText().color().lightness(), 90)
        apply_theme("dark")
        tile.set_idle("连接失败")
        QApplication.processEvents()
        self.assertLess(background(tile.placeholder), 60)
        apply_theme("light")
        QApplication.processEvents()
        self.assertGreater(background(tile.placeholder), 220)
        self.assertGreater(tile.placeholder.palette().windowText().color().red(), 140)
        tile.set_idle()
        self.assertLess(tile.placeholder.palette().windowText().color().red(), 100)
        self.assertTrue(tile.close_btn.isHidden())

    def test_theme_grid_and_auto_migration(self):
        from app.ui.theme import apply_theme, is_light
        from app.layouts import Layout

        with tempfile.TemporaryDirectory() as tmp:
            store = ConfigStore(Path(tmp))
            cfg = store._decode_config(b'{"grid_size":16,"stream_type":1,"auto_stream_grid":9}')
            self.assertEqual((cfg.grid_size, cfg.stream_type, cfg.auto_stream_grid), (9, AUTO_STREAM, 16))
            cfg.auto_connect_on_start = False
            cfg.layouts = [replace(Layout.standard(9), id="custom", name="示例")]
            win = MainWindow(SimulatedSDK(), store, cfg)
            self.addCleanup(win.close)
            self.addCleanup(apply_theme, "dark")
            apply_theme("light")
            self.assertTrue(is_light())
            dialog = SecurityDialog(cfg)
            self.addCleanup(dialog.close)
            dialog.theme_choice.setCurrentIndex(dialog.theme_choice.findData("light"))
            dialog._save()
            for size in (6, 8, 9, 16, 25):
                win._on_grid_changed(size)
                self.assertEqual(win.video_grid._stream_for(size - 1), int(size >= 16))
                self.assertEqual(cfg.default_grid, size)
                self.assertTrue(win._preference_timer.isActive())
            win._on_grid_changed(cfg.layouts[0])
            self.assertEqual(cfg.default_grid, cfg.layouts[0])
            win._on_grid_changed(16)
            self._wait_until(lambda: not win._preference_timer.isActive())
            restored = store.load()
            self.assertEqual((restored.theme, restored.default_grid), ("light", 16))
            self.assertFalse(restored.default_layout)
            win2 = MainWindow(SimulatedSDK(), store, restored)
            self.addCleanup(win2.close)
            self.assertEqual(win2.video_grid.grid_size, 16)

    def test_p0_search_hide_restore_and_persistence(self):
        dev = DeviceConfig(name="机房", host="192.0.2.10")
        cfg = AppConfig(devices=[dev], auto_connect_on_start=False, hide_motion_grid=False)
        sdk = SimulatedSDK()
        win = MainWindow(sdk, Mock(spec=ConfigStore), cfg)
        self.addCleanup(win.close)
        session = win.device_manager.get_session(dev.id)
        session.status, session.user_id = "online", 1
        session.channels = [ChannelInfo(33, "East 车间入口", display_index=1), ChannelInfo(34, "West", display_index=2)]
        win._active_device_id = dev.id
        win._rebuild_device_tree()
        first, second = (win._channel_items[dev.id,i] for i in (33,34))
        first.parent().setExpanded(False)
        for word in ("east","入口","1","通道 1","33"):
            win.tree_search.setText(word)
            self.assertFalse(first.isHidden())
            self.assertTrue(second.isHidden())
        win.tree_search.setText("192.0.2.10")
        self.assertFalse(second.isHidden())
        win.tree_search.clear()
        self.assertFalse(first.parent().isExpanded())
        self.assertFalse(sdk.live)
        with patch.object(win,"_require_manage_password",return_value=True):
            win._set_hidden_channels(dev, {33})
            self.assertNotIn((dev.id,33), win._channel_items)
            self.assertEqual([a[3] for a in win._build_playlist()], [34])
            store = ConfigStore(Path(tempfile.gettempdir()))
            restored = store._decode_config(store._encode_config(cfg,include_local_paths=True))
            self.assertEqual(restored.devices[0].hidden_channels, (33,))
            self.assertFalse(restored.hide_motion_grid)
            win._set_hidden_channels(dev, set())
            self.assertIn((dev.id,33),win._channel_items)

    def _account_fixture(self):
        from app.config import Viewer
        dev = DeviceConfig(name="NVR", host="test.local")
        other = DeviceConfig(name="secret", host="other.local")
        refs = (WallChannel(dev.id, 33, "door"), WallChannel(dev.id, 34, "office"),
                WallChannel(other.id, 33, "restricted"))
        wall = WallLayout("a", "厂区", "", refs, grid_size=4)
        second = replace(wall, id="b", name="库房")
        user = Viewer("id1", "guard", hash_password("guard-pass", iterations=10), True,
                      (), 0, ((dev.id, 33),), "a")
        return AppConfig(devices=[dev, other], manage_password=hash_password("admin-pass", iterations=10),
                         account_mode=True, viewers=(user,),
                         views=[wall, second], auto_connect_on_start=False)

    def test_personal_view_isolated_filtered_and_reset(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = ConfigStore(Path(tmp))
            cfg = self._account_fixture()
            dev = cfg.devices[0]
            user = replace(cfg.viewers[0], channels=((dev.id, 33), (dev.id, 34)))
            cfg.viewers = (user, replace(user, id="two", name="other"))
            store.save(cfg)
            cfg = store.load()
            user, other = cfg.viewers
            before = store.config_path.read_bytes()
            item = replace(cfg.views[0], channels=cfg.views[0].channels[:2], empty_slots=(1,),
                           rotation_seconds=15, start_fullscreen=True)
            store.save_personal_view(user, item)
            self.assertEqual(store.config_path.read_bytes(), before)
            self.assertIsNone(store.load_personal_view(other, cfg.devices))
            with self.assertRaises(ValueError):
                store.save_personal_view(user, cfg.views[0])
            saved = store.load_personal_view(user, cfg.devices)
            self.assertTrue(saved.start_fullscreen)
            self.assertEqual(saved.rotation_seconds, 15)
            limited = replace(user, channels=((dev.id, 34),))
            filtered = store.load_personal_view(limited, cfg.devices)
            self.assertEqual([c.channel_no if c else None for c in filtered.positions], [None, None, 34])
            self.assertIsNone(store.load_personal_view(replace(user, channels=()), cfg.devices))
            store.save_personal_view(user, None)
            self.assertIsNone(store.load_personal_view(user, cfg.devices))
            store.save(cfg)
            with self.assertRaises(ValueError):
                store.save_personal_view(user, item)

    def test_personal_view_editor_login_and_default_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = ConfigStore(Path(tmp))
            store.save(self._account_fixture())
            cfg = store.load()
            user = cfg.viewers[0]

            def launch():
                win = MainWindow(SimulatedSDK(), store, client_config(cfg, user), viewer=user)
                self.addCleanup(win.close)
                self.addCleanup(setattr, win.views, "dirty", False)
                win.show()
                self._wait_until(lambda: win.views.current is not None)
                return win

            win = launch()
            self.assertFalse(win.views.save_button.isHidden())
            self.assertFalse(win.can_manage)
            win.views.edit(2, "swap", 0)
            with patch.object(ViewEditor, "exec", lambda e: (e._save(), e.result())[1]):
                self.assertTrue(win.views.save())
            self.assertTrue(store.session_current())
            self.assertEqual(win.config.views[0].positions[0].channel_no, 33)
            win.close()
            restored = launch()
            self.assertEqual(restored.views.current, restored.views.personal)
            self.assertEqual(restored.views.current.positions[2].channel_no, 33)
            with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
                restored.views.clear_personal()
            restored.close()
            default = launch()
            self.assertEqual(default.views.current.id, "a")
            default.close()

    def test_legacy_wall_permissions_migrate_once(self):
        import json
        from dataclasses import asdict
        cfg = self._account_fixture()
        store = ConfigStore()
        dev = cfg.devices[0]
        raw = json.loads(store._encode_config(cfg, include_local_paths=False))
        wall = replace(cfg.views[0], source_view="a", start_fullscreen=True, rotation_seconds=15)
        raw["wall_layouts"] = [asdict(wall)]
        raw["viewers"][0].update(level=-1, channels=[[dev.id, 34]],
                                  grants=[["a", dev.id, 33], ["a", dev.id, 99], ["gone", dev.id, 34]])
        migrated = store._decode_config(json.dumps(raw).encode())
        user = migrated.viewers[0]
        self.assertEqual((user.level, user.channels), (0, ((dev.id, 33),)))
        self.assertNotEqual(user.startup_view, "a")
        projected = client_config(migrated, user)
        target = projected.collection(projected.startup_view)
        self.assertEqual(target.positions, (wall.channels[0], None, None))
        self.assertTrue(target.start_fullscreen)
        self.assertEqual(target.rotation_seconds, 15)
        encoded = store._encode_config(migrated, include_local_paths=False)
        self.assertNotIn("wall_layouts", json.loads(encoded))
        self.assertEqual(store._decode_config(encoded).viewers, migrated.viewers)
        raw.update(account_mode=False, wall_access_enabled=True, viewers=[], wall_layouts=[dict(asdict(wall), password_hash=user.password_hash)])
        legacy = store._decode_config(json.dumps(raw).encode())
        self.assertEqual(legacy.viewers[0].password_hash, user.password_hash)
        self.assertEqual(legacy.viewers[0].level, 0)

    def test_deleted_view_does_not_restore_grants_or_startup(self):
        from app.config import prune_grants
        cfg = self._account_fixture()
        user, = prune_grants(cfg.viewers, cfg.views[1:], cfg.devices)
        self.assertEqual(user.startup_view, "")
        self.assertEqual(user.channels, cfg.viewers[0].channels)
        user, = prune_grants((user,), cfg.views, cfg.devices[1:])
        self.assertFalse(user.channels)
        cfg.viewers = (user,)
        with self.assertRaises(ValueError):
            client_config(cfg, user)

    def test_named_view_fullscreen_rotation_and_empty_slots(self):
        cfg = self._account_fixture()
        user = replace(cfg.viewers[0], channels=tuple((c.device_id, c.channel_no) for c in cfg.views[0].channels[:2]))
        cfg.viewers = (user,)
        cfg.views[0] = replace(cfg.views[0], grid_size=1, rotation_seconds=15, start_fullscreen=True)
        scoped = client_config(cfg, user)
        win = MainWindow(SimulatedSDK(), Mock(spec=ConfigStore), scoped, viewer=user)
        self.addCleanup(win.close)
        win.show()
        self._wait_until(lambda: win.views.current is not None)
        self.assertTrue(win.isFullScreen())
        self.assertEqual(win.patrol.mode, "pages")
        self.assertEqual(win.patrol.timer.interval(), 15000)
        self.assertEqual(len(scoped.devices), 1)
        self.assertEqual(scoped.views[0].page_count, 2)
        win.patrol.tick()
        self.assertEqual(win.video_grid.current_page, 1)
        win.patrol.stop()
        self.assertFalse(win.patrol.timer.isActive())


    def test_account_only_and_prevent_downgrade(self):
        legacy = self._account_fixture()
        store = Mock(spec=ConfigStore)
        dialog = SecurityDialog(legacy, store=store)
        self.addCleanup(dialog.close)
        for name in ("account_mode", "level_box", "wall_access", "open_edit", "open_off", "reset_wall_button"):
            self.assertFalse(hasattr(dialog, name))
        self.assertFalse(dialog.remove_manage_button.isEnabled())
        store.read_portable.return_value = AppConfig()
        with (patch("app.ui.password_dialog.QFileDialog.getOpenFileName", return_value=("backup.qrconfig", "")),
              patch("app.ui.password_dialog.QInputDialog.getText", return_value=("password", True)),
              patch.object(QMessageBox, "warning") as warn):
            dialog._import_config()
        warn.assert_called_once()
        store.save.assert_not_called()

    def test_invalid_viewer_config_fails_closed(self):
        import json
        cfg = self._account_fixture()
        store = ConfigStore()
        raw = json.loads(store._encode_config(cfg, include_local_paths=False))
        for change in ({"wall_access_enabled": False}, {"account_mode": False}, {"manage_password": ""},
                       {"viewers": raw["viewers"] * 2}, {"viewers": [dict(raw["viewers"][0], name="ADMIN")]},
                       {"viewers": [dict(raw["viewers"][0], grants=[["a","dev",True]])]}):
            with self.assertRaises(ValueError):
                store._decode_config(json.dumps(dict(raw, **change)).encode())

    def test_timeout_clamps_only_effective_wait(self):
        cfg = AppConfig(substream_timeout=10, first_frame_timeout=8, auto_connect_on_start=False)
        win = MainWindow(SimulatedSDK(), Mock(spec=ConfigStore), cfg)
        self.addCleanup(win.close)
        self.assertEqual(win.video_grid._sub_timeout, 8)
        dialog = SecurityDialog(cfg, store=Mock())
        dialog._save()
        self.assertEqual(cfg.substream_timeout, 10)

    def test_five_tabs_preset_and_single_view_editor(self):
        cfg = AppConfig(manage_password=hash_password("pass", iterations=10))
        dialog = SecurityDialog(cfg, store=Mock())
        self.assertEqual(dialog.presets.count(), 2)
        self.assertEqual(dialog.presets.currentData(), ("balanced", 0))
        dialog.presets.setCurrentIndex(1)
        self.assertEqual(dialog.presets.currentData(), ("compatible", 15))
        self.assertEqual(dialog.timeouts["first_frame_timeout"].value(), 8)
        self.assertEqual(dialog.picture_tabs.count(), 3)
        self.assertFalse(hasattr(dialog, "wall_page"))
        self.assertFalse(cfg.account_mode)

    def test_patrol_route_order_skips_disabled_preserves_startup(self):
        from app.ui.patrol import PatrolDialog
        a, b = DeviceConfig(name="A"), DeviceConfig(name="B", host="b")
        off = DeviceConfig(name="C", enabled=False, host="c")
        view = WallLayout("plan", "plan", "", (WallChannel(b.id, 33, "B"),), 1)
        fav = WallLayout("my", "my", "", (WallChannel(a.id, 33, "A"),))
        order = ("device:" + a.id, "device:" + off.id, "group:plan", "group:my")
        cfg = AppConfig(devices=[a,b,off], views=[view], favorites=[fav], patrol_seconds=15,
                        patrol_targets=order, auto_connect_on_start=False, grid_size=36)
        win = MainWindow(SimulatedSDK(), Mock(spec=ConfigStore), cfg)
        self.addCleanup(win.close)
        win.show()
        p = win.patrol
        editor = PatrolDialog(win)
        editor.items.setCurrentRow(2)
        editor.move_row(-1)
        self.assertEqual(editor.route(),(order[0], order[2], order[1], order[3]))
        editor.deleteLater()
        p.start_route()
        self.assertEqual(win._active_device_id,a.id)
        self.assertEqual(p.timer.interval(),15000)
        self._wait_until(lambda:win.video_grid.total_pages()==2)
        p.tick()
        self.assertEqual(win.video_grid.current_page,1)
        p.toggle()
        p.tick()
        self.assertIsNone(win.views.current)
        p.toggle()
        p.tick()
        self.assertEqual(win.views.current, view)
        self.assertEqual(win.config.last_view,"")
        p.tick()
        self.assertEqual(win.views.current, fav)
        p.tick()
        self.assertEqual(win._active_device_id,a.id)
        win._on_stop_all_preview()
        self.assertFalse(p.timer.isActive())
        self.assertFalse(p.mode)

    def test_patrol_current_pages_and_config_round_trip(self):
        dev = DeviceConfig(name="NVR", host="nvr.local")
        cfg = AppConfig(devices=[dev], patrol_targets=("device:" + dev.id, "group:deleted"),
                        patrol_seconds=7, auto_connect_on_start=False)
        with tempfile.TemporaryDirectory() as tmp:
            store = ConfigStore(Path(tmp))
            raw = store._encode_config(cfg, include_local_paths=True)
            restored = store._decode_config(raw)
            self.assertEqual(restored.patrol_targets, ("device:" + dev.id,))
            self.assertEqual(restored.patrol_seconds,7)
            raw = store._encode_config(replace(cfg, patrol_seconds=0), include_local_paths=True)
            with self.assertRaises(ValueError):
                store._decode_config(raw)
        win = MainWindow(SimulatedSDK(), Mock(spec=ConfigStore), restored)
        self.addCleanup(win.close)
        win.show()
        grid = win.video_grid
        grid.set_grid_size(4)
        grid.set_playlist_and_play([(dev.id,"A",1,i,str(i)) for i in range(7)])
        win.patrol.start_pages()
        win.patrol.tick()
        self.assertEqual(grid.current_page,1)
        win.patrol.tick()
        self.assertEqual(grid.current_page,0)
        win._switch_tab(1)
        self.assertFalse(win.patrol.timer.isActive())

    def test_p0_fullscreen_wheel_and_middle_rotation(self):
        from PySide6.QtCore import QEvent
        from PySide6.QtGui import QWheelEvent
        from PySide6.QtTest import QTest
        win = MainWindow(SimulatedSDK(), Mock(spec=ConfigStore), AppConfig(auto_connect_on_start=False))
        self.addCleanup(win.close)
        win.show()
        grid = win.video_grid
        grid.set_grid_size(4)
        grid.set_playlist_and_play([("A","A",1,i,str(i)) for i in range(8)])
        win._toggle_fullscreen()
        self._wait_until(win.isFullScreen)
        target = grid.slots[0].surface
        event = QWheelEvent(QPoint(5,5), QPoint(5,5), QPoint(), QPoint(0,-120),
                            Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.ScrollUpdate, False)
        QApplication.sendEvent(target, event)
        self.assertEqual(grid.current_page,1)
        QTest.mouseClick(target, Qt.MouseButton.MiddleButton)
        self.assertTrue(win._rotation.isActive())
        win._on_escape()
        self.assertFalse(win._rotation.isActive())
        self.assertFalse(win.isFullScreen())

    def test_sub_no_frame_software_then_main_only_after_frame(self):
        sdk = SimulatedSDK()
        frames = {1: 0, 2: 0, 3: 9}
        sdk.preview_frames = lambda handle: frames[handle]
        sdk.preview_last_data = lambda handle: clock.return_value
        grid = VideoGridWidget(sdk, Path(tempfile.gettempdir()), grid_size=4)
        grid.set_default_stream(1)
        self.addCleanup(grid.shutdown)
        slot = grid.slots[0]
        with patch("app.ui.video_grid.monotonic", return_value=100.0) as clock:
            item = ("A", "A", 1, 33, "门口")
            grid.play_in_slot(0, *item)
            for handle in (1, 2, 3):
                self._wait_until(lambda: slot.assignment and slot.assignment.real_handle == handle)
                self.assertEqual(slot.assignment.stream_type, int(handle != 3))
                self.assertEqual(grid._preview_requests[0].software_only, handle == 2)
                clock.return_value += 1
                grid._check_previews()
                grid._preview_requests[0].frame_future.result(timeout=2)
                self.assertIsNone(grid.memory.preferred("A", 33))
                clock.return_value += 7
                grid._check_previews()
            self.assertEqual(grid.memory.preferred("A", 33), 0)
            grid.play_in_slot(0, *item)
            self._wait_until(lambda: slot.assignment)
            self.assertEqual(slot.assignment.stream_type, 0)

    def test_silent_main_and_sub_do_not_poison_cache(self):
        sdk = SimulatedSDK()
        sdk.preview_last_data = lambda handle: 0
        grid = VideoGridWidget(sdk, Path(tempfile.gettempdir()), grid_size=4)
        self.addCleanup(grid.shutdown)
        with patch("app.ui.video_grid.monotonic", return_value=100.0) as clock:
            grid.play_in_slot(0, "A", "A", 1, 33, "门口")
            slot = grid.slots[0]
            self._wait_until(lambda: slot.assignment)
            clock.return_value += 1.5
            grid._check_previews()
            self._wait_until(lambda: slot.assignment and slot.assignment.stream_type == 0)
            clock.return_value += 8
            grid._check_previews()
            self.assertIsNone(slot.assignment)
            self.assertFalse(grid.memory.entries)

    def test_late_disabled_probe_beats_stale_history_and_dahua_uses_data(self):
        backend = SimulatedSDK()
        sdk = DeviceSDK(None, backend)
        self.addCleanup(sdk.cleanup)
        user = sdk.login("test", 37777, "", "", vendor="dahua").user_id
        activity = {}
        backend.preview_last_data = lambda handle: activity.get(handle, 0)
        grid = VideoGridWidget(sdk, Path(tempfile.gettempdir()), grid_size=4)
        grid.set_default_stream(1)
        self.addCleanup(grid.shutdown)
        with patch("app.ui.video_grid.monotonic", return_value=100.0) as clock:
            grid.memory.observe("A", 33, sub=True)
            grid.play_in_slot(0, "A", "A", user, 33, "门口")
            slot = grid.slots[0]
            self._wait_until(lambda: slot.assignment)
            self.assertEqual(slot.assignment.stream_type, 1)
            grid.accept_stream_info("A", user, {33: False})
            self._wait_until(lambda: slot.assignment and slot.assignment.stream_type == 0)
            self.assertFalse(grid._preview_requests[0].has_counter)
            self.assertEqual(grid.memory.preferred("A", 33), 1)
            activity[backend.next_handle] = clock.return_value = 100.5
            grid._check_previews()
            self.assertEqual(grid.memory.preferred("A", 33), 0)
            self.assertEqual(grid.memory.entries["A:33"][0], "confirmed")

    def test_stream_settings_and_manual_redetect(self):
        store = Mock(spec=ConfigStore)
        cfg = AppConfig(stream_type=1, auto_connect_on_start=False, grid_size=4)
        win = MainWindow(SimulatedSDK(), store, cfg)
        self.addCleanup(win.close)
        grid = win.video_grid
        grid.memory.observe("dev", 33, sub=False)
        grid.set_playlist_and_play([("dev", "A", 1, 33, "33")])
        slot = grid.slots[0]
        self._wait_until(lambda: slot.assignment is not None)
        self.assertEqual(slot.assignment.stream_type, 0)

        def reset(dialog):
            dialog.redetect.click()
            return QDialog.DialogCode.Accepted

        with patch.object(SecurityDialog, "exec", reset), patch.object(win.device_manager, "detect_again") as probe:
            win._on_security_settings()
            probe.assert_called_once()
        self._wait_until(lambda: slot.assignment is not None and slot.assignment.stream_type == 1)
        self.assertFalse(grid.memory.entries)
        store.save.assert_not_called()

    def test_low_load_zoom_reuses_main_handle(self):
        sdk = SimulatedSDK()
        sdk.set_preview_load = Mock(return_value=True)
        grid = VideoGridWidget(sdk, Path(tempfile.gettempdir()), grid_size=4)
        grid.set_default_stream(1)
        self.addCleanup(grid.close)
        self.addCleanup(grid.shutdown)
        grid.accept_stream_info("A", 1, {33: False})
        grid.set_playlist_and_play([("A", "A", 1, 33, "33")])
        self._wait_until(lambda: sdk.set_preview_load.called)
        handle = grid.slots[0].assignment.real_handle
        self.assertEqual(grid.slots[0].assignment.stream_type, 0)
        grid.toggle_zoom(0)
        grid.exit_zoom()
        self._wait_until(lambda: sdk.set_preview_load.call_count == 3)
        self.assertEqual([c.args for c in sdk.set_preview_load.call_args_list],
                         [(handle, True), (handle, False), (handle, True)])
        self.assertEqual(sdk.next_handle, 1)
        self.assertEqual(grid._stream_for(0, ("A", "A", 2, 33, "33")), 1)

    def test_stream_probes_match_native_channel_numbers(self):
        hik = HikSDK()
        xml = ET.fromstring("""<R xmlns="urn:test"><StreamingChannel><id>102</id>
            <Video><enabled>false</enabled></Video></StreamingChannel>
            <StreamingChannel><id>201</id><enabled>true</enabled></StreamingChannel></R>""")
        with patch.object(hik, "_get_isapi_xml", return_value=xml):
            self.assertEqual(hik.query_substreams(1, [ChannelInfo(33, "a", display_index=1),
                                                      ChannelInfo(34, "b", display_index=2)]), {33: False})
        dahua = DahuaSDK()
        dahua._dll = Mock()

        def read(handle, key, channel, output, *args):
            output.value = b'{"params":{"table":[{},{"ExtraFormat":[{"VideoEnable":false}]}]}}'
            return True

        dahua._dll.CLIENT_GetNewDevConfig.side_effect = read
        self.assertEqual(dahua.query_substreams(2, [ChannelInfo(0, "a"), ChannelInfo(1, "b")]), {1: False})

    def test_aspect_menu_and_legacy_config(self):
        from app.config import ASPECT_MODES
        store = ConfigStore()
        self.assertEqual(store._decode_config(b"{}").aspect_mode, "original")
        for mode in ASPECT_MODES:
            cfg = AppConfig(aspect_mode=mode)
            dialog = SecurityDialog(cfg)
            self.addCleanup(dialog.deleteLater)
            self.assertEqual(dialog.aspect_modes.checkedAction().data(), mode)
            self.assertEqual(dialog.aspect_choice.text(), dialog.aspect_modes.checkedAction().text())
            self.assertEqual(len(dialog.aspect_choice.menu().actions()[-1].menu().actions()), 3)
            dialog._save()
            encoded = store._encode_config(cfg, include_local_paths=False)
            self.assertEqual(store._decode_config(encoded).aspect_mode, mode)
        cfg = AppConfig()
        dialog = SecurityDialog(cfg)
        self.addCleanup(dialog.deleteLater)
        action = next(a for a in dialog.aspect_modes.actions() if a.data() == "encoded")
        action.trigger()
        self.assertEqual(dialog.aspect_choice.text(), "按编码分辨率")
        self.assertEqual(cfg.aspect_mode, "original")
        dialog._save()
        self.assertEqual(cfg.aspect_mode, "encoded")

    def test_aspect_main_reference_and_exceptions(self):
        from app.video_aspect import StreamSize, VideoAspect, display_ratio
        main = StreamSize(1920, 1080)
        sub = StreamSize(704, 576)
        info = VideoAspect(1, 33, 1, main, sub)
        self.assertEqual(info.choose()[0], 16/9)
        self.assertEqual(replace(info, main=StreamSize(1280, 960)).choose()[0], 4/3)
        self.assertEqual(replace(info, main=None).choose()[0], 16/9)
        self.assertEqual(replace(info, main=None, sub=StreamSize(640, 480)).choose()[0], 4/3)
        self.assertEqual(replace(info, main=None, sub=replace(sub, display=4/3)).choose()[0], 4/3)
        self.assertEqual(info.choose("encoded")[0], 704/576)
        self.assertEqual(replace(info, main=None).choose("encoded")[0], 704/576)
        self.assertEqual(replace(info, sub=None).choose("encoded")[0], 16/9)
        self.assertEqual(replace(info, main=StreamSize(1080, 1920)).choose()[0], 9/16)
        self.assertEqual(replace(info, sub=StreamSize(480, 480)).choose()[0], 1)
        self.assertEqual(replace(info, main=None, sub=None).choose()[0], 16/9)
        self.assertEqual(replace(info, sub=StreamSize(360, 640)).choose()[0], 9/16)
        self.assertEqual(replace(info, sub=replace(sub, display=display_ratio("4:3"))).choose()[0], 4/3)
        self.assertEqual(replace(info, main=replace(main, display=display_ratio("4/3"))).choose()[0], 4/3)
        for malformed in (None, "0:0", "16", -1, "1:100", "1:2:3"):
            self.assertIsNone(display_ratio(malformed))

    def test_aspect_cache_partial_failure_restart_and_stream_switch(self):
        from app.hcnetsdk import StreamFlags
        sdk = SimulatedSDK()
        manager = DeviceManager(sdk)
        self.addCleanup(manager.shutdown)
        session = manager.get_session("A")
        session.user_id, session.status = 5, "online"
        session.channels = [ChannelInfo(33, "test")]
        grid = VideoGridWidget(sdk, Path("."), grid_size=9)
        self.addCleanup(grid.close)
        self.addCleanup(grid.shutdown)
        grid.configure_streams(AppConfig(detect_streams=False), manager)
        manager.stream_info.connect(grid.accept_stream_info)
        flags = StreamFlags()
        flags.dimensions(33, 0, 1280, 960)
        flags.dimensions(33, 1, 352, 288)
        manager._accept_stream_info("A", 5, 0, flags, None)
        grid.set_playlist_and_play([("A", "A", 5, 33, "test")])
        slot = grid.slots[0]
        self._wait_until(lambda: slot.assignment is not None)
        self.assertEqual(slot.surface._ratio, 4/3)
        partial = StreamFlags()
        partial.dimensions(33, 1, 704, 576)
        manager._accept_stream_info("A", 5, 0, partial, None)
        self.assertTrue(manager.video_aspect("A", 5, 33, 0).main.cached)
        manager._accept_stream_info("A", 5, 0, {}, None)
        self.assertEqual(manager.video_aspect("A", 5, 33, 0, playback=True).choose()[0], 4/3)
        self.assertIsNone(manager.video_aspect("A", 6, 33, 0).main)
        with patch.object(slot.surface, "fit_video", wraps=slot.surface.fit_video) as fit:
            for size, stream in ((16, 1), (9, 0), (16, 1)):
                grid.set_grid_size(size)
                self._wait_until(lambda: slot.assignment and slot.assignment.stream_type == stream)
                self.assertEqual(slot.surface._ratio, 4/3)
            self.assertTrue(fit.called)
            self.assertTrue(all(call.kwargs["aspect"].choose()[0] == 4/3 for call in fit.call_args_list))
        fresh = StreamFlags()
        fresh.dimensions(33, 0, 1920, 1080)
        manager._accept_stream_info("A", 5, 0, fresh, object())
        self.assertEqual(slot.surface._ratio, 4/3)
        manager._accept_stream_info("A", 5, 0, fresh, None)
        self.assertEqual(slot.surface._ratio, 16/9)
        manager.disconnect_device("A")
        self.assertFalse(session.video_sizes)

    def test_aspect_geometry_and_debug_trace(self):
        from app import diagnostics
        from app.ui.video_surface import VideoSurface
        from app.video_aspect import StreamSize, VideoAspect
        from PySide6.QtWidgets import QWidget, QVBoxLayout
        stage = QWidget()
        self.addCleanup(stage.close)
        stage.resize(302, 168)
        layout = QVBoxLayout(stage)
        layout.setContentsMargins(0, 0, 0, 0)
        surface = VideoSurface(stage)
        layout.addWidget(surface)
        stage.show()
        info = VideoAspect(2, 33, 1, StreamSize(1920, 1080), StreamSize(704, 576))
        with patch.object(diagnostics, "_sink", Mock()) as sink:
            surface.fit_video("original", aspect=info)
            QApplication.processEvents()
            self.assertLessEqual(stage.contentsMargins().left(), 2)
            with patch.object(surface, "_fit", wraps=surface._fit) as fit:
                surface.fit_video("original", aspect=info)
                fit.assert_not_called()
            surface._trace_geometry()
            surface._trace_geometry()
            sink.write.assert_called_once()
            for value in ("主码流参考", "1920×1080", "704×576", "1.2222", "1.7778", "302×168", "视频区域"):
                self.assertIn(value, sink.write.call_args.args[1])
            surface.fit_video("encoded", aspect=info)
            self.assertEqual(stage.contentsMargins().left(), 48)
            surface.fit_video("4:3", aspect=info)
            self.assertEqual(stage.contentsMargins().left(), 39)
            surface.fit_video("stretch", aspect=info)
            self.assertEqual(stage.contentsMargins().left(), 0)

    def test_stream_details_keep_original_ratio_and_decode_vendor_rates(self):
        self.assertEqual(AppConfig().aspect_mode, "original")
        dahua = DahuaSDK()
        dahua._dll = Mock()

        def read(handle, key, channel, output, *args):
            output.value = b'''{"table":[{"MainFormat":[{"Video":{"Width":1920,"Height":1080,
                "Compression":"H.265","FPS":25}}],"ExtraFormat":[{"Video":{"Width":"352",
                "Height":"288","Compression":"H.264","FPS":12.5}}]}]}'''
            return True

        dahua._dll.CLIENT_GetNewDevConfig.side_effect = read
        flags = dahua.query_substreams(3, [ChannelInfo(0, "IPC")])
        self.assertEqual(flags.ratios, {(0, 0): 16/9, (0, 1): 352/288})
        self.assertEqual(flags.details[0, 1], "352×288 · H.264 · 12.5 fps")
        hik = HikSDK()
        xml = ET.fromstring("""<R><StreamingChannel><id>101</id><Video>
            <videoResolutionWidth>1920</videoResolutionWidth><videoResolutionHeight>1080</videoResolutionHeight>
            <videoCodecType>H.265</videoCodecType><maxFrameRate>2500</maxFrameRate>
            </Video></StreamingChannel></R>""")
        with patch.object(hik, "_get_isapi_xml", return_value=xml):
            self.assertEqual(hik.query_substreams(1, [ChannelInfo(33, "a")]).details[33, 0],
                             flags.details[0, 0])

    def test_stream_details_logged_for_both_vendors_without_auto_switching(self):
        from app.hcnetsdk import StreamFlags
        for vendor in ("dahua", "hikvision"):
            sdk = SimulatedSDK()
            flags = StreamFlags()
            flags.dimensions(33, 0, 1920, 1080, "H.265", 25)
            flags.dimensions(33, 1, 352, 288, "H.264", 15)
            sdk.query_substreams = Mock(return_value=flags)
            router = DeviceSDK(sdk, None) if vendor == "hikvision" else DeviceSDK(None, sdk)
            self.addCleanup(router.cleanup)
            manager = DeviceManager(router)
            self.addCleanup(manager.shutdown)
            grid = VideoGridWidget(router, Path("."))
            self.addCleanup(grid.shutdown)
            grid.configure_streams(AppConfig(aspect_mode="stretch", detect_streams=False), manager)
            messages = []
            manager.log_emitted.connect(lambda level, text: messages.append(text))
            manager.connect_device(DeviceConfig(name="NVR", vendor=vendor, host="test"))
            self._wait_until(lambda: any("码流信息" in msg for msg in messages))
            line = next(msg for msg in messages if "码流信息" in msg)
            self.assertIn("[NVR]", line)
            self.assertIn("通道1 主码流 1920×1080 · H.265 · 25 fps", line)
            self.assertIn("子码流 352×288 · H.264 · 15 fps", line)
            sdk.query_substreams.assert_called_once()

    def test_dahua_state_failure_logs_once_per_error(self):
        sdk = DahuaSDK()
        sdk._dll = Mock()
        sdk.video_log = Mock()
        sdk._dll.CLIENT_QueryDevInfo.return_value = False
        sdk._dll.CLIENT_GetLastError.side_effect = [23, 23, 23, 23, 25, 25]
        for _ in range(3):
            self.assertEqual(sdk._channel_states(11, 2), {})
        self.assertEqual(sdk.video_log.call_count, 2)
        self.assertIn("25", sdk.video_log.call_args.args[1])

    def test_dahua_partial_state_retries_only_unresolved_channels(self):
        sdk = DahuaSDK()
        sdk._dll = Mock()
        sdk.video_log = Mock()
        requests = []
        def query(handle, kind, query_ptr, result_ptr, unused, timeout):
            query, result = query_ptr._obj, result_ptr._obj
            requests.append((query.all, query.channels[:query.count]))
            rows = [(0, 2), (1, 0), (3, 3)] if query.all else [(0, 3), (1, 2), (2, 5)]
            result.count = 4
            for item, (number, state) in zip(result.items[:len(rows)], rows):
                item.channel, item.state = number, state
            return True
        sdk._dll.CLIENT_QueryDevInfo.side_effect = query
        self.assertEqual(sdk._channel_states(17, 4), {0: 2, 1: 2, 2: 5, 3: 3})
        self.assertEqual(requests, [(True, []), (False, [1, 2])])
        sdk.video_log.assert_not_called()

    def test_dahua_unknown_and_connecting_are_not_confirmed(self):
        sdk = DahuaSDK()
        sdk._dll = Mock()
        sdk._channel_states = Mock(return_value=dict(enumerate(range(6))))
        sdk._channel_names = Mock(return_value={})
        login = LoginResult(17, "recorder", 0, 0, 6, 0, [])
        channels = sdk.refresh_channels(17, login)
        self.assertEqual([(ch.channel_no, ch.online, ch.status_known) for ch in channels],
                         [(0, True, False), (1, True, False), (2, True, True),
                          (3, False, True), (5, False, True)])

    def test_stream_probe_is_async_and_retired_session_is_ignored(self):
        backend = SimulatedSDK()
        started, release = threading.Event(), threading.Event()
        def probe(user, channels):
            started.set()
            release.wait(timeout=3)
            return {channels[0].channel_no: False}

        backend.query_substreams = probe
        sdk = DeviceSDK(backend, None)
        manager = DeviceManager(sdk)
        self.addCleanup(sdk.cleanup)
        self.addCleanup(manager.shutdown)
        self.addCleanup(release.set)
        manager.read_stream_info = True
        results = []
        manager.stream_info.connect(lambda *args: results.append(args))
        device = DeviceConfig(host="test")
        manager.connect_device(device)
        self._wait_until(started.is_set)
        user = manager.get_session(device.id).user_id
        self.assertEqual(manager.get_session(device.id).status, "online")
        # The metadata lane must not block the first live stream.
        stream = sdk.start_realplay(user, 33, 123, stream_type=1)
        self.assertFalse(results)
        self.assertTrue(backend.live)
        sdk.stop_realplay(stream)
        manager.disconnect_device(device.id)
        release.set()
        self._wait_until(lambda: not sdk._handles)
        QApplication.processEvents()
        self.assertFalse(results)
        manager.connect_device(device)
        self._wait_until(lambda: bool(results))
        self.assertEqual(results[0][2], {33: False})
        self.assertNotEqual(user, results[0][1])

    def test_hik_reduced_decode_parameters(self):
        hik = HikSDK()
        hik._throw_b = Mock(return_value=True)
        dll = Mock()
        dll.NET_DVR_GetRealPlayerIndex.side_effect = [-1, 0, 0]
        with patch.object(hik, "_require_dll", return_value=dll):
            self.assertIsNone(hik.set_preview_load(9, True))
            self.assertTrue(hik.set_preview_load(9, True))
            self.assertTrue(hik.set_preview_load(9, False))
        self.assertEqual([call.args for call in hik._throw_b.call_args_list], [(0, 2), (0, 0)])

    def test_stream_detection_can_be_disabled(self):
        sdk = SimulatedSDK()
        sdk.start_realplay = Mock(side_effect=RuntimeError("unavailable"))
        grid = VideoGridWidget(sdk, Path(tempfile.gettempdir()), grid_size=4)
        grid.set_default_stream(1)
        self.addCleanup(grid.close)
        self.addCleanup(grid.shutdown)
        grid.configure_streams(AppConfig(detect_streams=False), Mock())
        grid.memory.observe("A", 33, sub=False)
        grid.set_playlist_and_play([("A", "A", 1, 33, "33")])
        self._wait_until(lambda: bool(grid._retries))
        self.assertEqual(sdk.start_realplay.call_count, 1)
        self.assertEqual(sdk.start_realplay.call_args.kwargs["stream_type"], 1)

    def test_toolbar_stream_only_affects_current_preview(self):
        store = Mock(spec=ConfigStore)
        config = AppConfig(stream_type=1, grid_size=1, auto_connect_on_start=False)
        win = MainWindow(SimulatedSDK(), store, config)
        self.addCleanup(win.close)
        self.assertFalse(hasattr(win, "zoom3d_btn"))
        grid = win.video_grid
        grid.set_playlist_and_play([("A", "A", 1, ch, str(ch)) for ch in (33, 34)])
        slot = grid.slots[0]
        self._wait_until(lambda: slot.assignment is not None)
        win.stream_pref_btn.click()
        self._wait_until(lambda: slot.assignment is not None and slot.assignment.stream_type == 0)
        self.assertEqual(win.stream_pref_btn.text(), "主码流")
        win.next_page_btn.click()
        self._wait_until(lambda: slot.assignment is not None and slot.assignment.channel_no == 34)
        self.assertEqual(slot.assignment.stream_type, 1)
        win._set_stream_mode(AUTO_STREAM)
        self.assertEqual(grid.default_stream, AUTO_STREAM)
        grid.play_channel_smart("A", "A", 1, 33, "33")
        self.assertEqual(grid.default_stream, 1)
        win._set_stream_mode(0)
        win._on_stop_all_preview()
        self.assertEqual(grid.default_stream, 1)
        self.assertEqual(config.stream_type, 1)
        store.save.assert_not_called()

    def test_auto_stream_changes_only_zoomed_slot_and_falls_back(self) -> None:
        sdk = SimulatedSDK()
        start = sdk.start_realplay

        def open_stream(user, channel, hwnd, *, stream_type):
            if channel == 34 and stream_type == 1:
                raise RuntimeError("no substream")
            return start(user, channel, hwnd, stream_type=stream_type)

        sdk.start_realplay = open_stream
        grid = VideoGridWidget(sdk, Path(tempfile.gettempdir()))
        try:
            grid.set_default_stream(AUTO_STREAM)
            grid.set_grid_size(36)
            grid.set_playlist_and_play([("A", "A", 1, ch, str(ch)) for ch in (33, 34, 35)])

            def modes():
                return [s.assignment.stream_type if s.assignment else None for s in grid.slots[:3]]

            self._wait_until(lambda: modes() == [1, 0, 1])
            other = grid.slots[2].assignment.real_handle
            grid.toggle_zoom(0)
            self._wait_until(lambda: modes() == [0, 0, 1])
            grid.exit_zoom()
            self._wait_until(lambda: modes() == [1, 0, 1])
            self.assertEqual(grid.slots[2].assignment.real_handle, other)
            grid.set_grid_size(16)
            self.assertEqual(modes(), [1, 0, 1])
            for size in (9, 8, 6, 4):
                grid.set_grid_size(size)
                self._wait_until(lambda: modes() == [0, 0, 0])
            self.assertEqual(len(sdk.live), 3)
        finally:
            grid.shutdown()
            grid.close()

    def test_pending_audio_is_muted_before_slot_reuse(self) -> None:
        sdk = SimulatedSDK()
        entered, release = threading.Event(), threading.Event()
        sound = sdk.set_preview_sound
        events = []

        def slow_sound(handle, enabled):
            if enabled:
                entered.set()
                release.wait(4)
            sound(handle, enabled)
            events.append(enabled)

        sdk.set_preview_sound = slow_sound
        grid = VideoGridWidget(sdk, Path(tempfile.gettempdir()))
        grid.set_default_stream(1)
        try:
            grid.play_in_slot(0, "A", "A", 1, 33, "old")
            self._wait_until(lambda: grid.slots[0].assignment)
            grid.toggle_sound(0)
            self.assertTrue(entered.wait(1))
            grid.play_in_slot(0, "B", "B", 2, 35, "new")
            QTest.qWait(20)
            self.assertEqual(events, [])
            release.set()
            self._wait_until(lambda: grid.slots[0].assignment)
            self.assertEqual(events, [True, False])
            self.assertEqual(list(sdk.live.values()), [(35, 1)])
            self.assertFalse(sdk.sounding)
        finally:
            release.set()
            grid.shutdown()
            grid.close()

    def test_single_session_parallel_start_drains_before_logout(self) -> None:
        from concurrent.futures import ThreadPoolExecutor

        backend = SimulatedSDK()
        sdk = DeviceSDK(backend, SimulatedSDK())
        user = sdk.login("A", 8000, "", "").user_id
        entered = [threading.Event() for _ in range(3)]
        release = threading.Event()
        events = []

        def start(_session, channel, hwnd):
            entered[channel].set()
            release.wait(4)
            return channel + 100

        backend.start_realplay = start
        backend.stop_realplay = events.append
        backend.logout = lambda handle: events.append("logout")
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(sdk.start_realplay, user, i, i) for i in range(3)]
            try:
                self.assertTrue(all(event.wait(1) for event in entered))
                logout = pool.submit(sdk.logout, user)
                self._wait_until(lambda: user not in sdk._session_locks)
                with self.assertRaises(RuntimeError):
                    sdk.start_realplay(user, 0, 0)
                self.assertFalse(logout.done())
            finally:
                release.set()
            logout.result(timeout=2)
            for future in futures:
                sdk.stop_realplay(future.result())
        self.assertCountEqual(events[:-1], [100, 101, 102])
        self.assertEqual(events[-1], "logout")
        self.assertFalse(sdk._handles)

    def test_slow_capture_keeps_other_recorder_running_and_orders_slot_reuse(self) -> None:
        backend = SimulatedSDK()
        sdk = DeviceSDK(backend, SimulatedSDK())
        first, second = [sdk.login(host, 8000, "", "").user_id for host in ("A", "B")]
        entered, release = threading.Event(), threading.Event()
        events = []
        stop = backend.stop_realplay

        def capture(handle, path):
            entered.set()
            release.wait(5)
            events.append(("capture", handle))

        def stopped(handle):
            events.append(("stop", handle))
            stop(handle)

        backend.capture_realplay_bmp = capture
        backend.stop_realplay = stopped
        grid = VideoGridWidget(sdk, Path(tempfile.gettempdir()))
        try:
            grid.play_in_slot(0, "A", "A", first, 33, "old")
            self._wait_until(lambda: grid.slots[0].assignment)
            future = grid.capture_slot(0)
            self.assertTrue(entered.wait(1))
            grid.play_in_slot(0, "B", "B", second, 34, "new")
            grid.play_in_slot(1, "B", "B", second, 35, "other")
            self._wait_until(lambda: grid.slots[1].assignment)
            self.assertFalse(future.done())
            self.assertIsNone(grid.slots[0].assignment)
            self.assertEqual(events, [])
            release.set()
            self._wait_until(lambda: grid.slots[0].assignment)
            self.assertEqual(grid.slots[0].assignment.channel_no, 34)
            self.assertEqual(events, [("capture", 1), ("stop", 1)])
        finally:
            release.set()
            grid.shutdown()
            grid.close()
            sdk.cleanup()
        self.assertFalse(backend.live)

    def test_partial_refresh_preserves_other_recorder_nodes(self):
        devices = [DeviceConfig(name=host, host=host) for host in ("a", "b")]
        win = MainWindow(SimulatedSDK(), Mock(spec=ConfigStore), AppConfig(devices=devices, auto_connect_on_start=False))
        self.addCleanup(win.close)
        for dev in devices:
            session = win.device_manager.get_session(dev.id)
            session.channels = [ChannelInfo(33, "Door")]
            session.status = "online"
        win._rebuild_device_tree()
        first, other = (win._channel_items[d.id, 33] for d in devices)
        win.device_tree.setCurrentItem(other)
        win.device_manager.get_session(devices[0].id).channels = [ChannelInfo(33, "Warehouse")]
        win._on_device_updated(devices[0].id)
        self._wait_until(lambda: not win._tree_refresh.isActive())
        self.assertIs(win._channel_items[devices[0].id, 33], first)
        self.assertIn("Warehouse", first.text(0))
        self.assertIs(win.device_tree.currentItem(), other)

    def test_device_updates_share_one_tree_refresh(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            devices = [DeviceConfig(name=str(i)) for i in range(8)]
            win = MainWindow(SimulatedSDK(), ConfigStore(Path(tmp)),
                             AppConfig(devices=devices, auto_connect_on_start=False))
            try:
                with patch.object(win.playback_panel, "refresh_devices") as refresh:
                    for dev in devices:
                        win._on_device_updated(dev.id)
                    QTest.qWait(250)
                    refresh.assert_not_called()
                win._switch_tab(1)
                with patch.object(win.playback_panel, "refresh_devices") as refresh:
                    for dev in devices:
                        win._on_device_updated(dev.id)
                    refresh.assert_not_called()
                    self._wait_until(lambda: refresh.called)
                    refresh.assert_called_once_with(devices)
            finally:
                win.close()

    def test_switching_recorders_keeps_ui_responsive_and_discards_old_previews(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sdk = SimulatedSDK()
            stopped = threading.Event()
            release_stop = threading.Event()
            start_stop = sdk.stop_realplay
            stop_threads = []

            def slow_stop(handle):
                stop_threads.append(threading.get_ident())
                stopped.set()
                release_stop.wait(2)
                start_stop(handle)

            sdk.stop_realplay = slow_stop
            first, second, third = [DeviceConfig(name=name, host=name) for name in ("A", "B", "C")]
            window = MainWindow(
                sdk, ConfigStore(Path(tmp)), AppConfig(devices=[first, second, third], grid_size=4, auto_connect_on_start=False),
            )
            try:
                window._activate_device(first)
                self._wait_until(lambda: all(slot.assignment for slot in window.video_grid.slots[:4]))
                first_handles = set(sdk.live)
                window._activate_device(second)
                self._wait_until(stopped.is_set)
                heartbeat = []
                QTimer.singleShot(0, lambda: heartbeat.append(True))
                self._wait_until(lambda: bool(heartbeat))
                self.assertFalse(release_stop.is_set())
                self.assertTrue(all(worker != threading.get_ident() for worker in stop_threads))
                window._activate_device(third)
                release_stop.set()
                self._wait_until(lambda: all(
                    slot.assignment is not None and slot.assignment.device_id == third.id
                    for slot in window.video_grid.slots[:4]
                ))
                self.assertFalse(first_handles & set(sdk.live))
                self.assertEqual(len(sdk.live), 4)
            finally:
                release_stop.set()
                window.close()

    def test_live_channel_order_moves_channels_and_is_used_after_relaunch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = ConfigStore(Path(tmp))
            device = DeviceConfig(name="录像机", host="recorder")
            config = AppConfig(devices=[device], auto_connect_on_start=False)
            window = MainWindow(SimulatedSDK(), store, config)
            try:
                window._on_connect_all()
                self._wait_until(lambda: window.video_grid.slots[0].assignment is not None)
                self.assertEqual(window.video_grid.slots[0].assignment.channel_no, 33)

                def move_first_channel(dialog):
                    dialog.down.click()
                    dialog.down.click()
                    dialog.accept()
                    return dialog.result()

                with patch.object(ChannelOrderDialog, "exec", move_first_channel):
                    window._on_order_channels(device)
                self._wait_until(lambda: all(slot.assignment for slot in window.video_grid.slots[:3]))
                self.assertEqual([slot.assignment.channel_no for slot in window.video_grid.slots[:3]], [34, 35, 33])
                saved = store.load()
                self.assertEqual(saved.devices[0].channel_order[:3], (34, 35, 33))
            finally:
                window.close()

            saved.auto_connect_on_start = True
            reopened = MainWindow(SimulatedSDK(), store, saved)
            try:
                self._wait_until(lambda: all(slot.assignment for slot in reopened.video_grid.slots[:2]))
                self.assertEqual([slot.assignment.channel_no for slot in reopened.video_grid.slots[:2]], [34, 35])
            finally:
                reopened.close()

    def test_startup_option_logs_in_all_enabled_devices_but_only_previews_first(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = ConfigStore(Path(tmp))
            first = DeviceConfig(name="第一台", host="first")
            second = DeviceConfig(name="第二台", host="second")
            disabled = DeviceConfig(name="已禁用", host="disabled", enabled=False)
            cfg = AppConfig(devices=[disabled, first, second], auto_connect_on_start=False)
            setup_sdk = SimulatedSDK()
            settings_window = MainWindow(setup_sdk, store, cfg)
            try:
                qt_menu = QMenu(settings_window)
                menu = Mock(wraps=qt_menu)

                def check_startup_option(_pos) -> None:
                    option = next(action for action in qt_menu.actions() if action.text() == "预览与回放设置…")
                    self.assertFalse(option.isCheckable())
                    def change(dialog):
                        dialog.startup_choice.setCurrentIndex(dialog.startup_choice.findData("all"))
                        dialog._save()
                        return dialog.result()
                    with patch.object(SecurityDialog, "exec", change):
                        option.trigger()

                menu.exec.side_effect = check_startup_option
                with (
                    patch.object(settings_window.device_tree, "itemAt", return_value=None),
                    patch("app.ui.main_window.QMenu", return_value=menu),
                ):
                    settings_window._on_tree_context_menu(QPoint())
                self.assertEqual(setup_sdk.logins, [])
                saved = store.load()
                self.assertTrue(saved.auto_connect_on_start)
                self.assertTrue(saved.connect_all_on_start)
            finally:
                settings_window.close()

            sdk = SimulatedSDK()
            login = sdk.login

            def login_with_distinct_handles(host, *args):
                result = login(host, *args)
                result.user_id = {"first": 37, "second": 59}[host]
                return result

            sdk.login = login_with_distinct_handles
            sdk.start_realplay = Mock(wraps=sdk.start_realplay)
            window = MainWindow(sdk, store, saved)
            try:
                self._wait_until(lambda: window.device_manager.get_session(second.id).status == "online")
                self._wait_until(lambda: len(sdk.live) == 9)
                self.assertCountEqual(sdk.logins, ["first", "second"])
                self.assertEqual(window.device_manager.get_session(disabled.id).status, "offline")
                self.assertEqual(window._active_device_id, first.id)
                self.assertEqual({call.args[0] for call in sdk.start_realplay.call_args_list}, {37})
                def first_only(dialog):
                    dialog.startup_choice.setCurrentIndex(dialog.startup_choice.findData("first"))
                    dialog._save()
                    return dialog.result()
                with patch.object(SecurityDialog, "exec", first_only):
                    window._on_security_settings()
                self.assertFalse(store.load().connect_all_on_start)
            finally:
                window.close()

    def test_delete_group_keeps_devices_and_saves_default_group(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = ConfigStore(Path(tmp))
            cfg = AppConfig(
                devices=[DeviceConfig(name="设备", group="待删除分组")],
                groups=["待删除分组"], auto_connect_on_start=False,
            )
            win = MainWindow(SimulatedSDK(), store, cfg)
            try:
                win.device_tree.setCurrentItem(win.device_tree.topLevelItem(2))
                with patch("app.ui.main_window.QMessageBox.question", return_value=QMessageBox.StandardButton.Yes):
                    win._on_delete_selected_group()
                saved = store.load()
                self.assertEqual(saved.group_names(), ["默认分组"])
                self.assertEqual(saved.devices[0].name, "设备")
                self.assertEqual(saved.devices[0].group, "默认分组")
            finally:
                win.close()

    def test_release_configuration_uses_only_executable_data_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            legacy = ConfigStore(root / "LocalAppData" / "QuickReplay")
            device = DeviceConfig(host="recorder", password="local-test", group="仓库")
            legacy.save(AppConfig(devices=[device]))
            old_content = legacy.config_path.read_bytes()
            executable = root / "Program" / "QuickReplay.exe"
            with (patch.object(sys, "frozen", True, create=True),
                  patch.object(sys, "executable", str(executable)),
                  patch.dict(os.environ, LOCALAPPDATA=str(legacy.data_dir.parent))):
                portable = ConfigStore(data_directory())
                self.assertEqual(portable.data_dir, (executable.parent / "Data").resolve())
                self.assertEqual(portable.load().devices, [])
                self.assertEqual(legacy.config_path.read_bytes(), old_content)
                portable.save(AppConfig(devices=[device]))
                self.assertEqual(portable.load().devices, [device])

    def test_release_self_test_accepts_bundled_ffmpeg_through_path_alias(self) -> None:
        """CI starts the EXE through an 8.3 path such as C:\\Users\\RUNNER~1; resolve both sides."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bundle = root / "QuickReplay" / "_internal"
            ffmpeg = bundle / "tools" / "ffmpeg.exe"
            ffmpeg.parent.mkdir(parents=True)
            ffmpeg.write_bytes(b"MZ")
            # QUICKR~1 may already be the system-generated short name for QuickReplay.
            alias = root / "bundle-junction"
            subprocess.run(["cmd", "/c", "mklink", "/J", str(alias), str(bundle)],
                           check=True, capture_output=True)
            try:
                completed = subprocess.CompletedProcess([], 0, "", "")
                with (patch.object(sys, "frozen", True, create=True),
                      patch.object(sys, "_MEIPASS", str(bundle), create=True),
                      patch("main.find_ffmpeg_executable", return_value=str(alias / "tools" / "ffmpeg.exe")),
                      patch("main.app_icon") as app_icon, patch("main.icon") as icon,
                      patch("main.subprocess.run", return_value=completed)):
                    app_icon.return_value.pixmap.return_value.isNull.return_value = False
                    icon.return_value.pixmap.return_value.isNull.return_value = False
                    check_runtime(Mock(), lambda message: None)
            finally:
                alias.rmdir()

    def test_hik_preview_retries_502_without_reopening_replaced_stream(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = ConfigStore(Path(tmp))
            sdk = SimulatedSDK()
            win = MainWindow(sdk, store, AppConfig(
                devices=[DeviceConfig(name="设备")], auto_connect_on_start=False,
            ))
            try:
                win._on_connect_all()
                self._wait_until(lambda: win.video_grid.slots[0].assignment is not None)
                handle = win.video_grid.slots[0].assignment.real_handle
                with patch.object(sdk, "set_preview_sound", side_effect=[HikSDKError("未就绪", 502), None, None]) as turn_on:
                    win.preview_sound_btn.click()
                    self.assertTrue(win.video_grid.sound_is_pending())
                    self._wait_until(lambda: not win.video_grid.sound_is_pending())
                    self.assertEqual(turn_on.call_count, 2)
                    self.assertEqual(turn_on.call_args.args, (handle, True))
                    self.assertTrue(win.video_grid.mute_preview())
                    self._wait_until(lambda: turn_on.call_count == 3)
                with patch.object(sdk, "set_preview_sound", side_effect=[HikSDKError("未就绪", 502), None, None]) as turn_on:
                    win.preview_sound_btn.click()
                    self._wait_until(lambda: turn_on.call_count == 1)
                    win.video_grid.next_page()
                    self._wait_until(lambda: win.video_grid._sound_slot == 0)
                    replacement = win.video_grid.selected_assignment().real_handle
                    self.assertNotEqual(replacement, handle)
                    QTest.qWait(450)
                    self.assertEqual([c.args for c in turn_on.call_args_list], [(handle, True), (replacement, True)])
                    self.assertFalse(win.video_grid.sound_is_pending())
                    win.video_grid.mute_preview()
                    self._wait_until(lambda: turn_on.call_count == 3)
            finally:
                win.close()

    def test_separate_vendor_routing_and_dahua_device_form(self) -> None:
        h, d = SimulatedSDK(), SimulatedSDK()
        sdk = DeviceSDK(h, d)
        a = sdk.login("h", 8000, "admin", "pass")
        b = sdk.login("d", 37777, "admin", "pass", vendor="dahua")
        left = sdk.start_realplay(a.user_id, 33, 1, stream_type=0)
        right = sdk.start_realplay(b.user_id, 0, 1, stream_type=1)
        self.assertNotEqual(left, right)
        self.assertEqual(h.live, {1: (33, 0)})
        self.assertEqual(d.live, {1: (0, 1)})
        sdk.stop_realplay(right)
        self.assertFalse(d.live)
        self.assertTrue(h.live)
        sdk.stop_realplay(left)
        sdk.logout(a.user_id)
        sdk.logout(b.user_id)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "app_info.json").write_text('{"title":"定制监控","version":"2.0.1"}', encoding="utf-8")
            self.assertEqual(load_app_info(root / "app_info.json"), ("定制监控", "2.0.1"))
            win = MainWindow(sdk, ConfigStore(root), AppConfig(auto_connect_on_start=False))
            try:
                dialog = DeviceDialog(win.device_manager)
                dialog.vendor_combo.setCurrentIndex(dialog.vendor_combo.findData("dahua"))
                self.assertEqual(dialog.port_spin.value(), 37777)
                self.assertEqual(dialog.build_config().vendor, "dahua")
                self.assertEqual(DeviceConfig.from_dict({"name": "旧设备"}).vendor, "hikvision")
                dialog.close()
            finally:
                win.close()

    def test_dahua_native_sdk_initializes_with_documented_win64_layouts(self) -> None:
        self.assertEqual(
            tuple(ctypes.sizeof(typ) for typ in (_DeviceInfo, _LoginIn, _LoginOut, _Record, _TimeEx)),
            (100, 296, 240, 196, 36),
        )
        sdk = DahuaSDK()
        try:
            sdk.init()
            self.assertIsNotNone(sdk._dll)
        finally:
            sdk.cleanup()

    def test_device_context_menu_opens_default_and_configured_web_urls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = ConfigStore(Path(tmp))
            hik = DeviceConfig.from_dict({"name": "海康", "host": "192.0.2.10", "port": 8000})
            dahua = DeviceConfig(name="大华", host="192.0.2.11", vendor="dahua", port=37777)
            config = AppConfig(devices=[hik, dahua], auto_connect_on_start=False)
            win = MainWindow(SimulatedSDK(), store, config)
            try:
                dialog = DeviceDialog(win.device_manager, dahua)
                dialog.web_url_edit.setText(" https://192.0.2.11:8443/admin ")
                config.devices[1] = dialog.build_config()
                dialog.close()
                store.save(config)
                win.config = store.load()
                win._rebuild_device_tree()
                group = win.device_tree.topLevelItem(1)

                for device, expected in (
                    (hik, "http://192.0.2.10"),
                    (dahua, "https://192.0.2.11:8443/admin"),
                ):
                    with self.subTest(vendor=device.vendor):
                        item = next(
                            group.child(index) for index in range(group.childCount())
                            if group.child(index).data(0, Qt.ItemDataRole.UserRole)[1] == device.id
                        )
                        qt_menu = QMenu(win)
                        menu = Mock(wraps=qt_menu)
                        menu.exec.side_effect = lambda _pos: next(
                            action for action in qt_menu.actions() if action.text() == "打开网页管理"
                        )
                        with (
                            patch.object(win.device_tree, "itemAt", return_value=item),
                            patch("app.ui.main_window.QMenu", return_value=menu),
                            patch("app.ui.main_window.QDesktopServices.openUrl", return_value=True) as open_url,
                        ):
                            win._on_tree_context_menu(QPoint())
                        self.assertEqual(open_url.call_args.args[0].toString(), expected)
            finally:
                win.close()

    def test_channel_menu_omits_device_motion_settings(self) -> None:
        hik = DeviceConfig(name="海康", host="hik")
        dahua = DeviceConfig(name="大华", host="dahua", vendor="dahua")
        with tempfile.TemporaryDirectory() as tmp:
            win = MainWindow(
                SimulatedSDK(), ConfigStore(Path(tmp)),
                AppConfig(devices=[hik, dahua], auto_connect_on_start=False),
            )
            try:
                for device, user_id in ((hik, 6), (dahua, 7)):
                    session = win.device_manager.get_session(device.id)
                    session.status = "online"
                    session.user_id = user_id
                    session.channels = [ChannelInfo(33, "大门", display_index=1)]
                win._rebuild_device_tree()
                group = win.device_tree.topLevelItem(1)
                for device in (hik, dahua):
                    item = next(
                        group.child(index) for index in range(group.childCount())
                        if group.child(index).data(0, Qt.ItemDataRole.UserRole)[1] == device.id
                    )
                    menu = Mock()
                    menu.exec.return_value = None
                    with (
                        patch.object(win.device_tree, "itemAt", return_value=item.child(0)),
                        patch("app.ui.main_window.QMenu", return_value=menu),
                    ):
                        win._on_tree_context_menu(QPoint())
                    texts = [call.args[1] for call in menu.addAction.call_args_list if len(call.args) >= 2]
                    self.assertNotIn("移动侦测设置…", texts, device.name)
            finally:
                win.close()

    def test_duplicate_device_is_rejected_in_add_and_edit_dialog(self) -> None:
        existing = DeviceConfig(name="机房 NVR", host="192.0.2.10", port=8000)
        manager = DeviceManager(SimulatedSDK())
        dialog = DeviceDialog(manager, existing_devices=(existing,))
        try:
            dialog.name_edit.setText("重复设备")
            dialog.host_edit.setText(" 192.0.2.10 ")
            dialog.pwd_edit.setText("secret")
            with patch.object(QMessageBox, "warning") as warning:
                dialog._on_save()
            warning.assert_called_once()
            self.assertEqual(warning.call_args.args[1], "设备已存在")
            self.assertNotEqual(dialog.result(), QDialog.DialogCode.Accepted)

            dialog.host_edit.setText("192.0.2.11")
            dialog._on_save()
            self.assertEqual(dialog.result(), QDialog.DialogCode.Accepted)
        finally:
            dialog.close()

        edit = DeviceDialog(manager, existing, existing_devices=(existing,))
        try:
            edit.pwd_edit.setText("secret")
            with patch.object(QMessageBox, "warning") as warning:
                edit._on_save()
            warning.assert_not_called()
            edited = edit.build_config()
            self.assertEqual((edited.id, edited.host), (existing.id, "192.0.2.10"))
        finally:
            edit.close()

    def test_tree_compact_camera_and_restore_after_login(self):
        camera = DeviceConfig(name="门口", host="192.0.2.31")
        recorder = DeviceConfig(name="库房", host="192.0.2.32", device_kind="recorder")
        cfg = AppConfig(devices=[camera, recorder], auto_connect_on_start=False)
        with tempfile.TemporaryDirectory() as tmp:
            store = ConfigStore(Path(tmp))
            for launch in range(2):
                win = MainWindow(SimulatedSDK(), store, cfg)
                try:
                    for dev in cfg.devices:
                        session = win.device_manager.get_session(dev.id)
                        session.status = "online"
                        session.single_camera = True
                        session.channels = [ChannelInfo(1, "通道1")]
                    win._rebuild_device_tree()
                    group = win.device_tree.topLevelItem(1)
                    leaf, parent = group.child(0), group.child(1)
                    self.assertEqual((leaf.text(0), leaf.childCount(), parent.childCount()), ("门口", 0, 1))
                    self.assertIn(camera.host, leaf.toolTip(0))
                    if not launch:
                        self.assertFalse(parent.isExpanded())
                        parent.setExpanded(True)
                        win._select_channel_in_tree(camera.id, 1)
                    self.assertTrue(parent.isExpanded())
                    self.assertIs(win.device_tree.currentItem(), leaf)
                    self.assertEqual(win._selected_device_id(), camera.id)
                    with patch.object(win.views, "navigate") as navigate:
                        win._on_tree_double_clicked(leaf, 0)
                        self.assertEqual(navigate.call_args.args[0].channel_no, 1)
                    self.assertFalse(win.sdk.live)
                finally:
                    win.close()
            self.assertNotIn(camera.host, (Path(tmp) / "tree.ini").read_text(encoding="utf8"))

    def test_dahua_page_change_retains_only_intentional_stops(self):
        from app.ui.video_grid import _PreviewStart
        device = DeviceConfig(name="NVR", vendor="dahua", device_kind="recorder")
        cfg = AppConfig(devices=[device], auto_connect_on_start=False)
        win = MainWindow(SimulatedSDK(), Mock(spec=ConfigStore), cfg)
        self.addCleanup(win.close)
        session = win.device_manager.get_session(device.id)
        session.status, session.user_id = "online", 7
        session.channels = [ChannelInfo(0, "CH1", status_known=False)]
        grid = win.video_grid
        item = (device.id, "NVR", 7, 0, "CH1")
        def status():
            win._rebuild_device_tree()
            return win._channel_items[device.id, 0].text(1)
        def stop(reason):
            grid._preview_requests[0] = _PreviewStart(item, 1, 0, 0, ready=True)
            self.assertEqual(status(), "在线")
            grid.stop_slot(0, reason)

        stop("数据中断")
        self.assertEqual(status(), "状态未知")
        stop("翻页或通道变更")
        self.assertEqual(status(), "在线")
        with patch("app.ui.main_window.monotonic", return_value=float("inf")):
            win._expire_streams()
        self.assertEqual(status(), "状态未知")
        stop("切换画面")
        session.status = "offline"
        win._on_device_updated(device.id)
        self.assertFalse(win._recent_streams)
        self.assertEqual(status(), "离线")

    def test_unknown_camera_login_and_recorder_reception(self):
        from app.ui.video_grid import _PreviewStart
        device = DeviceConfig(name="IPC", host="192.0.2.31", vendor="dahua")
        cfg = AppConfig(devices=[device], auto_connect_on_start=False)
        with tempfile.TemporaryDirectory() as tmp:
            win = MainWindow(SimulatedSDK(), ConfigStore(Path(tmp)), cfg)
            try:
                session = win.device_manager.get_session(device.id)
                session.status, session.user_id, session.single_camera = "online", 7, True
                channel = ChannelInfo(0, "IPC", status_known=False)
                session.channels = [channel]

                def status():
                    win._rebuild_device_tree()
                    return win._channel_items[device.id, 0].text(1)

                self.assertEqual(status(), "在线")
                device.device_kind = "recorder"
                with patch("app.diagnostics._sink", Mock()) as sink:
                    self.assertEqual(status(), "状态未知")
                    node = win._device_nodes[device.id]
                    self.assertIn("调试会话 7", node.toolTip(1))
                    win._trace_dahua_tree(device, session, node)
                    entries = [call.args[1] for call in sink.write.call_args_list
                               if call.args[1].startswith("大华设备树状态")]
                    self.assertEqual(len(entries), 1)
                    self.assertIn("unknown=[1]", entries[0])
                    self.assertNotIn(device.host, entries[0])
                grid = win.video_grid
                req = _PreviewStart((device.id, "NVR", 7, 0, "IPC"), 1, 0, 0, observed=True)
                grid._preview_requests[0] = req
                grid._detect = False
                grid._confirm_stream(req, SlotAssignment(device.id, "NVR", 7, 0, "IPC"))
                self.assertTrue(win._tree_refresh.isActive())
                self.assertEqual(status(), "在线")
                with patch.object(grid, "suspend_live_streams", side_effect=lambda: grid.stop_slot(0)):
                    win._suspend_for_playback()
                self.assertEqual(status(), "在线")
                self.assertIn("60 秒", win._channel_items[device.id, 0].toolTip(1))
                session.user_id = 8
                self.assertEqual(status(), "状态未知")
                with patch("app.ui.main_window.monotonic", return_value=float("inf")):
                    win._expire_streams()
                session.user_id = 7
                self.assertEqual(status(), "状态未知")
                grid._preview_requests[0] = _PreviewStart((device.id, "NVR", 7, 0, "IPC"), 1, 0, 0, observed=True)
                grid._confirm_stream(grid._preview_requests[0], SlotAssignment(device.id, "NVR", 7, 0, "IPC"))
                channel.status_known, channel.online = True, False
                self.assertEqual(status(), "离线")
                grid.stop_slot(0)
                channel.status_known, channel.online = False, True
                self.assertEqual(status(), "状态未知")
            finally:
                win.close()

    def test_tree_and_health_settings_roundtrip(self):
        cfg = AppConfig(devices=[DeviceConfig(name="IPC", host="camera", device_kind="camera")],
                        tree_mode="collapse", remember_selection=False, show_device_ip=True,
                        expand_new_groups=False, expand_new_recorders=True,
                        compact_cameras=False, first_frame_timeout=12, preview_stall_timeout=35)
        with tempfile.TemporaryDirectory() as tmp:
            store = ConfigStore(Path(tmp))
            value = store._decode_config(store._encode_config(cfg, include_local_paths=True))
            self.assertEqual(value.devices[0].device_kind, "camera")
            for key in ("tree_mode", "remember_selection", "show_device_ip", "compact_cameras",
                        "expand_new_groups", "expand_new_recorders",
                        "first_frame_timeout", "preview_stall_timeout"):
                self.assertEqual(getattr(value, key), getattr(cfg, key))
            cfg.first_frame_timeout = 0
            with self.assertRaises(ValueError):
                store._decode_config(store._encode_config(cfg, include_local_paths=True))

    def test_video_only_audio_request_keeps_picture(self):
        sdk = SimulatedSDK()
        sdk.preview_audio_config = Mock(return_value=(False, False))
        grid = VideoGridWidget(sdk, Path(tempfile.gettempdir()), grid_size=1)
        self.addCleanup(grid.shutdown)
        errors = []
        grid.sound_error.connect(errors.append)
        grid.play_in_slot(0, "A", "A", 1, 33, "门口")
        self._wait_until(lambda: grid.slots[0].assignment)
        sdk.preview_audio_config.assert_not_called()
        handle = grid.slots[0].assignment.real_handle
        grid.toggle_sound(0)
        self._wait_until(lambda: not grid.sound_is_pending())
        self.assertFalse(errors)
        self.assertTrue(grid.selected_sound_state()[1])
        self.assertIn(handle, sdk.live)
        self.assertFalse(sdk.sounding)

    def test_native_preview_generation_and_failed_stop(self):
        sdk = HikSDK()
        dll = sdk._dll = Mock()
        dll.NET_DVR_RealPlay_V40.return_value = 9
        dll.NET_DVR_StopRealPlay.side_effect = [False, True, True]
        dll.NET_DVR_GetLastError.return_value = 7
        with patch.object(sdk, "_require_dll", return_value=dll):
            sdk.start_realplay(1, 33, 42)
            old = dll.NET_DVR_RealPlay_V40.call_args.args[-1]
            sdk._on_preview_data(9, 3, None, 100, old)
            self.assertEqual(sdk.preview_last_data(9), 0)
            sdk._on_exception(0x8005, 1, 9, None)
            self.assertTrue(sdk.preview_recovering(9))
            sdk._on_preview_data(9, 2, None, 100, old)
            self.assertFalse(sdk.preview_recovering(9))
            with self.assertRaises(HikSDKError):
                sdk.stop_realplay(9)
            self.assertGreater(sdk.preview_last_data(9), 0)
            sdk.stop_realplay(9)
            sdk.start_realplay(2, 33, 42)
            sdk._on_preview_data(9, 2, None, 100, old)
            self.assertEqual(sdk.preview_last_data(9), 0)
            sdk.stop_realplay(9)
            self.assertIsNone(sdk.preview_last_data(9))

    def test_dahua_recycled_preview_and_failed_release(self):
        sdk = DahuaSDK()
        sdk._dll = dll = Mock()
        dll.CLIENT_RealPlayEx.return_value = 8
        dll.CLIENT_GetLastError.return_value = 23
        dll.CLIENT_StopRealPlayEx.side_effect = [False, True, True]
        sdk.start_realplay(1, 0, 12)
        old = dll.CLIENT_SetRealDataCallBackEx2.call_args.args[2]
        sdk._on_preview_data(8, 0, None, 5, 0, old)
        with self.assertRaises(RuntimeError):
            sdk.stop_realplay(8)
        self.assertGreater(sdk.preview_last_data(8), 0)
        sdk.stop_realplay(8)
        sdk.start_realplay(2, 0, 12)
        sdk._on_preview_data(8, 0, None, 5, 0, old)
        self.assertEqual(sdk.preview_last_data(8), 0)
        sdk.stop_realplay(8)
        dll.CLIENT_SetRealDataCallBackEx2.return_value = 0
        sdk.start_realplay(3, 0, 12)
        self.assertIsNone(sdk.preview_last_data(8))
        sdk.logout(3)
        self.assertNotIn(8, sdk._monitor.streams)

    def test_preview_frozen_frames_do_not_restart_healthy_tile(self):
        sdk = SimulatedSDK()
        now = [100.0]
        sdk.preview_last_data = lambda handle: now[0]
        sdk.preview_frames = lambda handle: 5 if handle == frozen else int(now[0])
        grid = VideoGridWidget(sdk, Path(tempfile.gettempdir()), grid_size=4)
        self.addCleanup(grid.shutdown)
        with patch("app.ui.video_grid.monotonic", side_effect=lambda: now[0]):
            for idx in range(2):
                grid.play_in_slot(idx, "A", "A", 1, 33 + idx, "门口", stream_type=0)
            self._wait_until(lambda: all(s.assignment for s in grid.slots[:2]))
            frozen, healthy = [s.assignment.real_handle for s in grid.slots[:2]]
            for elapsed in (1, 2, 5, 10, 15, 20, 23):
                now[0] = 100 + elapsed
                grid._check_previews()
                for request in grid._preview_requests.values():
                    if request.frame_future:
                        request.frame_future.result(timeout=2)
            self._wait_until(lambda: grid.slots[0].assignment and sdk.next_handle == 3)
            self.assertTrue(grid._preview_requests[0].software_only)
            self.assertEqual(grid.slots[1].assignment.real_handle, healthy)

    def test_preview_sdk_grace_and_software_retry(self):
        sdk = SimulatedSDK()
        sdk.preview_last_data = lambda handle: now[0]
        sdk.preview_frames = lambda handle: 0
        sdk.preview_recovering = lambda handle: 107
        now = [100.0]
        grid = VideoGridWidget(sdk, Path(tempfile.gettempdir()), grid_size=1)
        self.addCleanup(grid.shutdown)
        with patch("app.ui.video_grid.monotonic", side_effect=lambda: now[0]):
            grid.play_in_slot(0, "A", "A", 1, 33, "门口", stream_type=0)
            self._wait_until(lambda: grid.slots[0].assignment)
            now[0] = 101
            grid._check_previews()
            grid._preview_requests[0].frame_future.result(timeout=2)
            now[0] = 109
            grid._check_previews()
            # No picture yet. Even an active SDK reconnect cannot delay software retry.
            self._wait_until(lambda: grid.slots[0].assignment and sdk.next_handle == 2)
            self.assertTrue(grid._preview_requests[0].software_only)
            self.assertEqual(len(sdk.live), 1)

    def test_failed_stop_blocks_reuse_and_keeps_router_handle(self):
        backend = SimulatedSDK()
        sdk = DeviceSDK(backend, None)
        self.addCleanup(sdk.cleanup)
        user = sdk.login("test", 8000, "", "").user_id
        grid = VideoGridWidget(sdk, Path(tempfile.gettempdir()), grid_size=1)
        self.addCleanup(grid.shutdown)
        grid.play_in_slot(0, "A", "A", user, 33, "门口")
        self._wait_until(lambda: grid.slots[0].assignment)
        original = grid.slots[0].assignment.real_handle
        stop = backend.stop_realplay
        backend.stop_realplay = Mock(side_effect=RuntimeError("busy"))
        grid.play_in_slot(0, "A", "A", user, 34, "库房")
        self._wait_until(lambda: 0 in grid._retries)
        self.assertEqual(backend.next_handle, 1)
        self.assertIn(original, sdk._streams)
        backend.stop_realplay = stop
        grid.retry_failed_previews()
        self._wait_until(lambda: grid.slots[0].assignment)
        self.assertNotIn(original, sdk._streams)
        self.assertEqual(list(backend.live.values())[0][0], 34)

    def test_stream_key_applied_before_enumeration_and_isolated(self):
        from app.hcnetsdk import StreamKeyError
        hik = HikSDK()
        dll = hik._dll = Mock()
        hik._initialized = True
        dll.NET_DVR_Login_V40.side_effect = [11, 12, 13, 14]
        dll.NET_DVR_GetLastError.return_value = 17
        dll.NET_DVR_SetSDKSecretKey.side_effect = [True, True, False]
        sdk = DeviceSDK(hik, None)
        self.addCleanup(sdk.cleanup)
        key = "0123456789abcdef"
        def enumerate_after_key(user, *args, **kwargs):
            if user != 12:
                dll.NET_DVR_SetSDKSecretKey.assert_called_with(user, key.encode())
            return []
        with patch.object(hik, "enumerate_channels", side_effect=enumerate_after_key) as enum:
            first = sdk.login("one", 8000, "user", "p", stream_key=key)
            plain = sdk.login("two", 8000, "user", "p")
            self.assertTrue(sdk.uses_stream_key(first.user_id))
            self.assertFalse(sdk.uses_stream_key(plain.user_id))
            sdk.logout(first.user_id)
            self.assertFalse(sdk.uses_stream_key(first.user_id))
            manager = DeviceManager(sdk)
            self.addCleanup(manager.shutdown)
            manager.test_connection("one", 8000, "user", "p", "hikvision", key)
            self.assertEqual(dll.NET_DVR_SetSDKSecretKey.call_count, 2)
            with self.assertRaises(StreamKeyError) as caught:
                sdk.login("one", 8000, "user", "p", stream_key=key)
            dll.NET_DVR_Logout.assert_called_with(14)
            self.assertFalse(caught.exception.retryable)
            self.assertNotIn(key, str(caught.exception))
            self.assertEqual(enum.call_count, 3)

    def test_stream_key_six_character_code_native_buffer(self):
        import ctypes
        from app.hcnetsdk import stream_key_bytes
        self.assertEqual(stream_key_bytes(""), b"")
        self.assertEqual(stream_key_bytes("0123456789abcdef"), b"0123456789abcdef")
        self.assertEqual(stream_key_bytes("001234"), b"001234" + bytes(10))
        sdk = HikSDK()
        dll = sdk._dll = Mock()
        sdk._initialized = True
        dll.NET_DVR_Login_V40.return_value = 8
        received = []

        @ctypes.CFUNCTYPE(ctypes.c_int32, ctypes.c_int32, ctypes.c_void_p)
        def setter(user, ptr):
            received.append((user, ctypes.string_at(ptr), ctypes.string_at(ptr, 16)))
            return 1

        setter.argtypes = [ctypes.c_int32, ctypes.c_char_p]
        dll.NET_DVR_SetSDKSecretKey = setter
        with patch.object(sdk, "enumerate_channels", return_value=[]):
            sdk.login("example.local", 8000, "user", "pass", stream_key="AbCdEf")
        self.assertEqual(received, [(8, b"AbCdEf", b"AbCdEf" + bytes(10))])
        sdk.logout(8)

    def test_stream_key_missing_api_and_invalid_format(self):
        from app.hcnetsdk import StreamKeyError
        sdk = HikSDK()
        dll = sdk._dll = Mock()
        sdk._initialized = True
        del dll.NET_DVR_SetSDKSecretKey
        dll.NET_DVR_Login_V40.return_value = 3
        for invalid in ("ABCDE", "ABCDEF1", "ABCDE ", "abc汉12", "K"*17, "K"*15 + chr(0), "汉"*16):
            with self.assertRaises(StreamKeyError):
                sdk.login("host", 8000, "u", "p", stream_key=invalid)
        dll.NET_DVR_Login_V40.assert_not_called()
        with self.assertRaisesRegex(StreamKeyError, "不支持"):
            sdk.login("host", 8000, "u", "p", stream_key="K"*16)
        dll.NET_DVR_Logout.assert_called_once_with(3)

    def test_stream_key_mask_import_and_config(self):
        from app.device_import import HEADERS, read_devices, template_bytes
        from openpyxl import load_workbook
        from PySide6.QtWidgets import QLineEdit
        key = "AaB123"
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "example.csv"
            row = "A,海康,a.local,,,pass,,,,,"
            path.write_text(",".join(HEADERS[:-1]) + chr(10) + row, encoding="utf8")
            self.assertFalse(read_devices(path, (), "G")[0].device.stream_key)
            path.write_text(",".join(HEADERS) + chr(10) + row + "," + key, encoding="utf8")
            dev = read_devices(path, (), "G")[0].device
            self.assertEqual(dev.stream_key, key)
            self.assertNotIn(key, repr(dev))
            xlsx = path.with_suffix(".xlsx")
            xlsx.write_bytes(template_bytes())
            book = load_workbook(xlsx)
            sheet = book.active
            self.assertEqual(sheet.column_dimensions["L"].number_format, "@")
            for brand, value in (("海康", key), ("大华", key), ("海康", "ABCDE"), ("海康", 1234567890123456)):
                sheet.append(["B", brand, "b.local", "", "", "pass", "", "", "", "", "", value])
            book.save(xlsx)
            book.close()
            rows = read_devices(xlsx, (), "G")
            self.assertEqual(rows[0].device.stream_key, key)
            self.assertTrue(all(r.error and key not in r.error for r in rows[1:]))
            store = ConfigStore(Path(tmp))
            store.save(AppConfig(devices=[dev]))
            self.assertNotIn(key.encode(), store.config_path.read_bytes())
            self.assertEqual(store.load().devices[0].stream_key, key)
            dlg = DeviceDialog(Mock(), dev)
            self.addCleanup(dlg.deleteLater)
            self.assertEqual(dlg.key_edit.echoMode(), QLineEdit.EchoMode.Password)
            self.assertTrue(dlg._validate()[0])
            self.assertEqual(dlg.build_config().stream_key, key)
            dlg.key_edit.setText("abcde")
            self.assertFalse(dlg._validate()[0])
            dlg.vendor_combo.setCurrentIndex(dlg.vendor_combo.findData("dahua"))
            self.assertTrue(dlg.key_edit.isHidden())
            self.assertFalse(dlg.build_config().stream_key)

    def test_stream_key_zero_frames_pauses_without_poisoning_cache(self):
        sdk = SimulatedSDK()
        sdk.uses_stream_key = lambda user: user == 1
        sdk.preview_frames = lambda handle: 0
        sdk.preview_last_data = lambda handle: clock.return_value
        grid = VideoGridWidget(sdk, Path(tempfile.gettempdir()), grid_size=4)
        grid.set_default_stream(1)
        self.addCleanup(grid.shutdown)
        with patch("app.ui.video_grid.monotonic", return_value=100.0) as clock:
            grid.play_in_slot(0, "A", "A", 1, 33, "门口")
            for handle in (1, 2):
                slot = grid.slots[0]
                self._wait_until(lambda: slot.assignment and slot.assignment.real_handle == handle)
                self.assertEqual(slot.assignment.stream_type, 1)
                clock.return_value += 1
                grid._check_previews()
                grid._preview_requests[0].frame_future.result(timeout=2)
                clock.return_value += 7
                grid._check_previews()
            clock.return_value += 600
            grid._check_previews()
            self.assertIn("密钥", slot.title_label.toolTip())
            self.assertFalse(grid._preview_requests)
            self.assertIsNone(grid.memory.preferred("A", 33))

    def test_device_export_button_requires_permission(self):
        from PySide6.QtWidgets import QFileDialog, QMessageBox
        from app.device_import import read_devices

        device = DeviceConfig(host="camera.local", vendor="dahua", port=37777)
        cfg = AppConfig(devices=[device], auto_connect_on_start=False)
        win = MainWindow(SimulatedSDK(), Mock(spec=ConfigStore), cfg)
        self.addCleanup(win.close)
        with tempfile.TemporaryDirectory() as tmp, patch.object(
                QFileDialog, "getSaveFileName") as choose, patch.object(
                win, "_require_manage_password", side_effect=[False, True]), patch.object(
                QMessageBox, "information") as success, patch.object(QMessageBox, "warning") as failure:
            win.export_dev_btn.click()
            choose.assert_not_called()
            path = Path(tmp) / "list.xlsx"
            choose.return_value = (str(path), "")
            win.export_dev_btn.click()
            failure.assert_not_called()
            success.assert_called_once()
            self.assertEqual(read_devices(path, (), "默认", "new")[0].device.endpoint, device.endpoint)

    def test_device_export_round_trip_without_secrets(self):
        from openpyxl import load_workbook
        from app.device_import import HEADERS, read_devices, template_bytes
        from zipfile import ZipFile

        dev = DeviceConfig(name="=1+1", host="192.0.2.1", password="secret-987",
                           stream_key="XYZ123", group="仓库", enabled=False, device_kind="camera",
                           username="0012", remark="=SUM(A1:A2)", web_url="https://192.0.2.1")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "devices.xlsx"
            path.write_bytes(template_bytes([dev]))
            with ZipFile(path) as archive:
                for entry in archive.namelist():
                    content = archive.read(entry)
                    self.assertNotIn(dev.password.encode(), content)
                    self.assertNotIn(dev.stream_key.encode(), content)
            book = load_workbook(path)
            sheet = book["设备清单"]
            self.assertEqual(tuple(c.value for c in sheet[1]), HEADERS)
            self.assertIsNone(sheet["F2"].value)
            self.assertIsNone(sheet["L2"].value)
            book.close()
            restored = read_devices(path, (), "默认", "new-password")[0].device
            self.assertEqual(restored.password, "new-password")
            self.assertFalse(restored.stream_key)
            for key in ("name", "host", "username", "group", "enabled", "device_kind", "web_url", "remark"):
                self.assertEqual(getattr(restored, key), getattr(dev, key))

    def test_device_edit_never_prefills_password(self):
        dev = DeviceConfig(host="192.0.2.1", password="secret-987")
        dialog = DeviceDialog(Mock(), dev)
        self.addCleanup(dialog.deleteLater)
        self.assertTrue(dialog.toggle_pwd_btn.isHidden())
        self.assertEqual(dialog.pwd_edit.text(), "")
        self.assertTrue(dialog._validate()[0])
        self.assertEqual(dialog.build_config().password, dev.password)
        dialog.host_edit.setText("192.0.2.2")
        self.assertFalse(dialog._validate()[0])
        self.assertFalse(dialog.build_config().password)
        dialog.pwd_edit.setText("new-password")
        self.assertEqual(dialog.build_config().password, "new-password")

    def test_device_import_excel_template_and_row_validation(self):
        from openpyxl import load_workbook
        from app.device_import import HEADERS, ImportFormatError, read_devices, template_bytes

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "list.xlsx"
            path.write_bytes(template_bytes())
            with self.assertRaisesRegex(ImportFormatError, "为空"):
                read_devices(path, (), "默认")
            book = load_workbook(path)
            sheet = book["设备清单"]
            self.assertEqual(tuple(cell.value for cell in sheet[1]), HEADERS)
            self.assertEqual(len(sheet.data_validations.dataValidation), 3)
            self.assertEqual(sheet.column_dimensions["F"].number_format, "@")
            sheet.append(["旧设备", "海康", "REC.LOCAL"])
            sheet.append(["门口", "大华", "192.0.2.1", None, None, " 00123 ", "车间", "摄像头", "否",
                          "https://192.0.2.1", "门岗"])
            sheet.append(["重复", "大华", "192.0.2.1", 37777])
            sheet.append(["", "海康威视", "192.0.2.1", 8000, "operator"])
            sheet.append(["", "海康", "bad/address"])
            sheet.append(["", "无效", "rec.local"])
            sheet.append(["", "海康", "rec.local", 65536])
            sheet.append(["", "海康", "rec.local", 9000, "a", "=1+2"])
            sheet.append(["", "海康", "rec.local", 9000, "", "", "", "", "", "https://u:pass@rec.local/"])
            sheet.append(["", "大华", "rec.local", "", "", "", "", "错误类型"])
            sheet.append(["", "大华", "rec.local", "", "", "", "", "", "不明"])
            book.save(path)
            book.close()
            existing = DeviceConfig(host="rec.local", password="old")
            rows = read_devices(path, [existing], "当前组", "shared")
            self.assertEqual(rows[0].duplicate, "已存在")
            self.assertEqual(existing.password, "old")
            self.assertEqual(rows[2].duplicate, "与第 3 行重复")
            d = rows[1].device
            self.assertEqual((d.vendor, d.port, d.username, d.password), ("dahua", 37777, "admin", " 00123 "))
            self.assertEqual((d.group, d.enabled, d.device_kind, d.remark), ("车间", False, "camera", "门岗"))
            self.assertEqual((rows[3].device.password, rows[3].device.group), ("shared", "当前组"))
            self.assertTrue(rows[3].device.name)
            self.assertTrue(all(r.error and not r.device for r in rows[4:]))
            self.assertNotIn("00123", repr(rows))
            self.assertNotIn("pass@", repr(rows))

    def test_device_import_csv_formats_and_limits(self):
        from app.device_import import HEADERS, ImportFormatError, read_devices

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "批量.csv"
            header = ",".join(HEADERS) + chr(10)
            row = '库房,海康,rec.local,8001,user,"ab,001",,录像机,是,,备注' + chr(10)
            for encoding in ("utf-8-sig", "gb18030"):
                path.write_bytes((header + row).encode(encoding))
                dev = read_devices(path, (), "仓库")[0].device
                self.assertEqual((dev.password, dev.device_kind, dev.port), ("ab,001", "recorder", 8001))
            path.write_bytes(row.encode())
            with self.assertRaisesRegex(ImportFormatError, "表头"):
                read_devices(path, (), "仓库")
            path.write_bytes((header + row * 1001).encode())
            with self.assertRaisesRegex(ImportFormatError, "1000"):
                read_devices(path, (), "仓库")

    def test_device_import_dialog_hides_password_and_revalidates(self):
        from app.device_import import HEADERS
        from app.ui.device_import_dialog import DeviceImportDialog

        with tempfile.TemporaryDirectory() as tmp:
            dialog = DeviceImportDialog((), "办公室")
            self.addCleanup(dialog.close)
            path = Path(tmp) / "模板.xlsx"
            with patch("app.ui.device_import_dialog.QFileDialog.getSaveFileName", return_value=(str(path), "")), \
                    patch.object(QMessageBox, "information") as message:
                dialog.save_template()
                self.assertTrue(path.is_file())
                message.assert_called_once()
            path = Path(tmp) / "list.csv"
            lines = [",".join(HEADERS), "一号,大华,a.local,,,secret", "二号,海康,b.local"]
            path.write_bytes(chr(10).join(lines).encode())
            with patch("app.ui.device_import_dialog.QFileDialog.getOpenFileName", return_value=(str(path), "")):
                dialog.choose_file()
            self.assertFalse(dialog.confirm.isEnabled())
            self.assertFalse(dialog.devices)
            self.assertEqual(dialog.table.item(1, 0).text(), "3")
            dialog.password.setText("shared")
            dialog.preview()
            self.assertTrue(dialog.confirm.isEnabled())
            self.assertEqual([d.password for d in dialog.devices], ["secret", "shared"])
            for row in range(2):
                for col in range(dialog.table.columnCount()):
                    self.assertNotRegex(dialog.table.item(row, col).text(), "secret|shared")
            dialog.password.clear()
            self.assertFalse(dialog.confirm.isEnabled())
            self.assertFalse(dialog.devices)
            path.write_bytes(b"secret,wrongformat")
            dialog.preview()
            self.assertNotIn("secret", dialog.summary.text())

    def test_device_import_permissions_cancel_atomic_save_and_no_auto_login(self):
        from app.ui.device_import_dialog import DeviceImportDialog
        old = DeviceConfig(name="保留", host="existing.local")
        cfg = AppConfig(devices=[old], auto_connect_on_start=False)
        store = Mock(spec=ConfigStore)
        win = MainWindow(SimulatedSDK(), store, cfg)
        self.addCleanup(win.close)
        new = [DeviceConfig(name="新增", host="new.local", group="新组")]
        with patch.object(win, "_require_manage_password", return_value=False), \
                patch.object(DeviceImportDialog, "exec") as show:
            win.import_dev_btn.click()
            show.assert_not_called()
        with patch.object(DeviceImportDialog, "exec", return_value=0):
            win._on_import_devices()
        store.save.assert_not_called()

        def approve(dialog):
            dialog.devices = new
            return 1

        with patch.object(DeviceImportDialog, "exec", approve):
            store.save.side_effect = OSError("write failed")
            with patch.object(QMessageBox, "warning") as warning:
                win._on_import_devices()
                warning.assert_called_once()
            self.assertEqual(cfg.devices, [old])
            self.assertNotIn("新组", cfg.groups)
            store.save.side_effect = None
            store.save.reset_mock()
            win.import_dev_btn.click()
            store.save.assert_called_once()
            self.assertEqual(cfg.devices, [old, *new])
            self.assertIn("新组", cfg.groups)
            self.assertEqual(win._selected_device_id(), new[0].id)
            self.assertFalse(win.sdk.logins)

    def test_adding_device_preserves_tree_collapse_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            first = DeviceConfig(name="一号", host="192.0.2.10")
            win = MainWindow(
                SimulatedSDK(), ConfigStore(Path(tmp)), AppConfig(devices=[first], auto_connect_on_start=False)
            )
            try:
                win._active_device_id = first.id
                win._rebuild_device_tree()
                first_item = win.device_tree.topLevelItem(1).child(0)
                self.assertFalse(first_item.isExpanded())

                first_item.setExpanded(True)
                win._rebuild_device_tree()
                self.assertTrue(win.device_tree.topLevelItem(1).child(0).isExpanded())

                win.device_tree.topLevelItem(1).child(0).setExpanded(False)
                second = DeviceConfig(name="二号", host="192.0.2.11")
                win.config.devices.append(second)
                win.config.groups = win.config.group_names()
                win._rebuild_device_tree()
                win._focus_device_item(second.id)

                group = win.device_tree.topLevelItem(1)
                self.assertFalse(group.child(0).isExpanded())
                self.assertFalse(group.child(1).isExpanded())
                self.assertEqual(
                    win.device_tree.currentItem().data(0, Qt.ItemDataRole.UserRole), ("device", second.id)
                )
            finally:
                win.close()

    def test_default_group_is_expanded_when_window_opens(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            device = DeviceConfig(name="测试录像机", host="192.0.2.10")
            win = MainWindow(
                SimulatedSDK(), ConfigStore(Path(tmp)), AppConfig(devices=[device], auto_connect_on_start=False)
            )
            try:
                group = win.device_tree.topLevelItem(1)
                self.assertEqual(group.text(0), win.config.default_group)
                self.assertTrue(group.isExpanded())
                self.assertFalse(group.child(0).isExpanded())
            finally:
                win.close()

    def test_suspicious_channel_names_use_default_label_and_keep_last_good_name(self) -> None:
        manager = DeviceManager(SimulatedSDK())
        session = manager.get_session("device")
        garbled = [
            ChannelInfo(0, "大门\ufffd", display_index=1),
            ChannelInfo(1, "\ue058\ue60c", display_index=2),
        ]
        resolved = session.display_channels(garbled)
        self.assertEqual([channel.name for channel in resolved], ["通道1", "通道2"])

        session.display_channels([ChannelInfo(0, "大门", display_index=1), ChannelInfo(1, "仓库", display_index=2)])
        updated = session.display_channels(garbled)
        self.assertEqual([channel.name for channel in updated], ["大门", "仓库"])

    def test_device_time_routes_read_and_write_to_the_correct_vendor(self) -> None:
        local_time = datetime(2026, 12, 10, 13, 46, 28)
        hik, dahua = HikSDK(), DahuaSDK()
        hik._dll, dahua._dll = Mock(), Mock()
        hik._initialized = True
        router = DeviceSDK(hik, dahua)
        hik_id, dahua_id = router._register(hik, 4), router._register(dahua, 29)

        def read_hik(_handle, _command, _channel, output, size, returned):
            clock = NET_DVR_TIME.from_datetime(local_time)
            ctypes.memmove(output, ctypes.byref(clock), size)
            returned._obj.value = size
            return True

        def read_dahua(_handle, output, _timeout):
            clock = _Time.encode(local_time)
            ctypes.memmove(output, ctypes.byref(clock), ctypes.sizeof(clock))
            return True

        hik._dll.NET_DVR_GetDVRConfig.side_effect = read_hik
        dahua._dll.CLIENT_QueryDeviceTime.side_effect = read_dahua
        self.assertEqual(router.get_device_time(hik_id), local_time)
        self.assertEqual(router.get_device_time(dahua_id), local_time)
        self.assertEqual(hik._dll.NET_DVR_GetDVRConfig.call_args.args[:3], (4, 118, -1))
        self.assertEqual(dahua._dll.CLIENT_QueryDeviceTime.call_args.args[0], 29)

        router.set_device_time(hik_id, local_time)
        router.set_device_time(dahua_id, local_time)
        handle, cmd, channel, clock, size = hik._dll.NET_DVR_SetDVRConfig.call_args.args
        self.assertEqual((handle, cmd, channel, size), (4, 119, -1, 24))
        self.assertEqual(clock._obj.to_datetime(), local_time)
        handle, clock = dahua._dll.CLIENT_SetupDeviceTime.call_args.args
        self.assertEqual(handle, 29)
        self.assertEqual(clock._obj.decode(), local_time)

    def test_device_time_dialog_confirms_writes_and_checks_returned_clock(self) -> None:
        sdk = SimulatedSDK()
        sdk.get_device_time = Mock(return_value=datetime.now().replace(microsecond=0) + timedelta(minutes=2))

        def set_clock(_handle, local_time):
            sdk.get_device_time.return_value = local_time

        sdk.set_device_time = Mock(side_effect=set_clock)
        manager = DeviceManager(sdk)
        device = DeviceConfig(name="测试录像机")
        dialog = None
        try:
            manager.connect_device(device)
            self._wait_until(lambda: manager.get_session(device.id).status == "online")
            dialog = DeviceTimeDialog(manager, device)
            self._wait_until(lambda: "快" in dialog.offset.text())
            with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No):
                dialog.sync_button.click()
            sdk.set_device_time.assert_not_called()

            with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
                dialog.sync_button.click()
                self._wait_until(lambda: "已回读确认" in dialog.status.text())
                sdk.set_device_time.assert_called_once()
                self.assertEqual(sdk.get_device_time.call_count, 2)

                sdk.set_device_time.side_effect = None
                sdk.get_device_time.return_value += timedelta(minutes=2)
                dialog.sync_button.click()
                self._wait_until(lambda: "时差仍超过 3 秒" in dialog.status.text())

                sdk.get_device_time.side_effect = OSError("读取超时")
                dialog.sync_button.click()
                self._wait_until(lambda: "同步未确认" in dialog.status.text())
                self.assertIn("回读失败", dialog.status.text())

                reads = sdk.get_device_time.call_count
                sdk.set_device_time.side_effect = OSError("权限不足")
                dialog.sync_button.click()
                self._wait_until(lambda: "权限不足" in dialog.status.text())
                self.assertEqual(sdk.get_device_time.call_count, reads)
        finally:
            if dialog is not None:
                dialog.close()
            manager.shutdown()

    def test_wall_editor_persists_order_and_login_scopes_passwords(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = ConfigStore(Path(tmp))
            device = DeviceConfig(name="生产录像机", host="production")
            config = AppConfig(
                devices=[device, DeviceConfig(name="无关录像机", host="other")],
                manage_password=hash_password("admin-password", iterations=10),
                auto_connect_on_start=False,
            )
            admin = MainWindow(SimulatedSDK(), store, config)
            try:
                editor = ViewEditor(config, admin.device_manager, None, admin)
                editor._connect_device()
                self._wait_until(lambda: editor.available.count() > 2)
                editor._add_channel(editor.available.item(2))
                editor._add_channel(editor.available.item(0))
                editor._add_channel(editor.available.item(2))
                editor.name.setText("生产大屏")
                editor._save()
                production = editor.result_layout
                self.assertEqual([ref.channel_no for ref in production.channels], [35, 33])
                config.views = [production]
                store.save(config)
                self.assertEqual(store.load().views, [production])
            finally:
                admin.close()

    def test_wall_copy_filter_and_replace_keep_positions_without_password(self):
        dev = DeviceConfig(name="仓库")
        manager = DeviceManager(SimulatedSDK())
        self.addCleanup(manager.shutdown)
        session = manager.get_session(dev.id)
        session.status = "online"
        session.channels = [ChannelInfo(n, "东门 IPC-34" if n == 34 else f"IPC-{n}", display_index=n - 32) for n in (33, 34, 35)]
        wall = WallLayout("a", "生产", hash_password("first-password", iterations=10),
                          (WallChannel(dev.id, 33, "a"), WallChannel(dev.id, 35, "b")), 1, 1, 15)
        cfg = AppConfig(devices=[dev], views=[wall], manage_password=hash_password("admin", iterations=10))
        editor = ViewEditor(cfg, manager, None, template=wall)
        self.addCleanup(editor.close)
        self.assertFalse(hasattr(editor, "password"))
        self.assertEqual(editor.stream.currentData(), 1)
        self.assertTrue(editor.rotate.isChecked())
        self.assertEqual(editor.interval.value(), 15)
        editor.selected.setCurrentRow(0)
        editor.available.setCurrentRow(2)
        with patch.object(QMessageBox, "warning") as warning:
            editor._replace_selected()
            warning.assert_called_once()
        for term in ("东门", "ipc-34", "34"):
            editor.search.setText(term)
            self.assertTrue(editor.available.item(2).isHidden())
            self.assertFalse(editor.available.item(1).isHidden())
        editor.available.setCurrentRow(1)
        editor.replace_button.click()
        self.assertEqual([r.channel_no for r in editor._ordered_channels()], [34, 35])
        editor._save()
        copied = editor.result_layout
        self.assertNotEqual(copied.id, wall.id)
        self.assertFalse(copied.password_hash)
        self.assertEqual((copied.page_count, copied.rotation_seconds, copied.stream_type), (2, 15, 1))
        self.assertEqual(wall.channels[0].channel_no, 33)

    def test_settings_only_apply_after_storage_succeeds(self):
        cfg = AppConfig(grid_size=1, auto_connect_on_start=False)
        store = Mock()
        win = MainWindow(SimulatedSDK(), store, cfg)
        self.addCleanup(win.close)

        def submit(dialog):
            dialog.grid_choice.setCurrentIndex(dialog.grid_choice.findData(9))
            dialog.stream_choice.setCurrentIndex(dialog.stream_choice.findData(AUTO_STREAM))
            dialog.threshold_choice.setCurrentIndex(dialog.threshold_choice.findData(16))
            dialog.download_choice.setCurrentIndex(dialog.download_choice.findData(1))
            dialog.export_path.setText("D:/video")
            dialog.capture_path.setText("D:/images")
            dialog._save()
            return dialog.result()

        with patch.object(SecurityDialog, "exec", submit), patch.object(QMessageBox, "warning"):
            store.save.side_effect = OSError("unavailable")
            win._on_security_settings()
            self.assertEqual((cfg.grid_size, cfg.download_workers, cfg.capture_dir), (1, 2, ""))
            self.assertEqual(win.video_grid.grid_size, 1)
            store.save.side_effect = None
            win._on_security_settings()
        self.assertEqual(win.video_grid.grid_size, 9)
        self.assertEqual(win.video_grid.default_stream, AUTO_STREAM)
        self.assertEqual(win.video_grid._stream_for(0), 0)
        win.video_grid.set_grid_size(16)
        self.assertEqual(win.video_grid._stream_for(0), 1)
        self.assertEqual(win.playback_panel.download_workers, 1)
        self.assertEqual(win.playback_panel.export_dir, Path("D:/video"))
        self.assertEqual(win.playback_panel.capture_dir, Path("D:/images"))
        self.assertEqual(win.video_grid.capture_dir, Path("D:/images"))

    def test_wall_and_display_options_migrate_with_legacy_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = ConfigStore(Path(tmp))
            dev = DeviceConfig(host="NVR")
            wall = WallLayout("id", "大屏", hash_password("wall-pass", iterations=10),
                              (WallChannel(dev.id, 33, "门口"),), 4, AUTO_STREAM, 60)
            cfg = AppConfig(devices=[dev], views=[wall], auto_stream_grid=32, download_workers=1,
                            capture_dir="D:/images", export_dir="D:/recordings")
            path = Path(tmp) / "migration.qrconfig"
            store.export_portable(path, cfg, "test-password")
            saved = store.read_portable(path, "test-password")
            self.assertEqual(saved.views, [replace(wall, password_hash="")])
            self.assertEqual((saved.auto_stream_grid, saved.download_workers), (36, 1))
            self.assertEqual(saved.capture_dir, str(store.default_capture_dir()))
            self.assertEqual(saved.export_dir, str(store.default_export_dir()))
            self.assertFalse(saved.account_mode)
            legacy = store._decode_config(b"{}")
            self.assertEqual((legacy.auto_stream_grid, legacy.download_workers), (16, 2))
            for payload in (b'{"download_workers":3}', b'{"auto_stream_grid":true}'):
                with self.assertRaises(ValueError):
                    store._decode_config(payload)
            for bad in (replace(wall, rotation_seconds=1), replace(wall, stream_type=5)):
                with self.assertRaises(ValueError):
                    store._decode_config(store._encode_config(replace(cfg, views=[bad]), include_local_paths=True))
            duplicate = replace(dev, id="new", host=" nvr ")
            with self.assertRaisesRegex(ValueError, "重复"):
                replace(cfg, devices=[dev, duplicate]).validate_migration()
            with self.assertRaisesRegex(ValueError, "重复"):
                store._decode_config(store._encode_config(replace(cfg, views=[wall, replace(wall, id="new")]), include_local_paths=True))

    def test_manual_disconnect_retires_inflight_health_check(self) -> None:
        sdk = SimulatedSDK()
        probing, release = threading.Event(), threading.Event()

        def probe(_handle, login):
            probing.set()
            release.wait(3)
            return login.channels

        sdk.refresh_channels = probe
        sdk.logout = Mock()
        manager = DeviceManager(sdk)
        device = DeviceConfig(name="录像机", host="recorder")
        try:
            manager.connect_device(device)
            session = manager.get_session(device.id)
            self._wait_until(lambda: session.status == "online")
            manager.refresh_connections()
            self._wait_until(probing.is_set)
            manager.disconnect_device(device.id)
            self.assertEqual(session.status, "offline")
            sdk.logout.assert_not_called()
            release.set()
            self._wait_until(lambda: sdk.logout.call_count == 1)
            self.assertEqual(session.status, "offline")
            self.assertFalse(manager.is_requested(device.id))
            self.assertEqual(sdk.logins, ["recorder"])
        finally:
            release.set()
            manager.shutdown()

    def test_live_grid_retries_failed_and_stalled_streams_and_respects_stop(self) -> None:
        sdk = SimulatedSDK()
        start = sdk.start_realplay
        failed = False
        activity = {}

        def start_preview(user_id, channel, hwnd, *, stream_type):
            nonlocal failed
            if channel == 33 and not failed:
                failed = True
                raise OSError("preview unavailable")
            return start(user_id, channel, hwnd, stream_type=stream_type)

        sdk.start_realplay = start_preview
        sdk.preview_last_data = activity.get
        config = AppConfig(devices=[DeviceConfig(name="录像机", host="recorder")],
                           auto_connect_on_start=False, stream_type=0)
        now = [100.0]
        with tempfile.TemporaryDirectory() as tmp, patch("app.ui.video_grid.monotonic", side_effect=lambda: now[0]):
            window = MainWindow(sdk, ConfigStore(Path(tmp)), config)
            try:
                window.show()
                window._on_connect_all()
                grid = window.video_grid
                first, second = grid.slots[:2]
                self._wait_until(lambda: second.assignment is not None)
                steady = second.assignment.real_handle
                self.assertIsNone(first.assignment)
                self.assertEqual(first.placeholder.text(), "预览恢复中…")

                now[0] += grid.RETRY_DELAYS[0]
                grid._check_previews()
                self._wait_until(lambda: first.assignment is not None)
                old_handle = first.assignment.real_handle
                activity[old_handle] = now[0]
                now[0] += grid.PREVIEW_TIMEOUT
                grid._check_previews()
                self.assertIsNone(first.assignment)
                now[0] += grid.RETRY_DELAYS[0]
                grid._check_previews()
                self._wait_until(lambda: first.assignment is not None)
                self.assertNotEqual(first.assignment.real_handle, old_handle)
                self.assertEqual(second.assignment.real_handle, steady)

                first.close_requested.emit(0)
                renamed = [(dev, name, session, channel, label + " 改名")
                           for dev, name, session, channel, label in grid._playlist]
                grid.set_playlist_and_play(renamed, reset_page=False)
                self.assertIsNone(first.assignment)
                window._on_stop_all_preview()
                grid._check_previews()
                self._wait_until(lambda: not sdk.live)
                self.assertFalse(grid._health_timer.isActive())
            finally:
                window.close()

    def test_menu_icons_and_native_title(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = ConfigStore(Path(tmp))
            win = MainWindow(SimulatedSDK(), store, AppConfig(auto_connect_on_start=False))
            try:
                QApplication.setApplicationName(win.app_title)
                win.show()
                QTest.qWait(30)
                caption = ctypes.create_unicode_buffer(256)
                get_title = ctypes.windll.user32.GetWindowTextW
                get_title.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
                get_title(int(win.winId()), caption, len(caption))
                self.assertEqual(caption.value, f"{win.app_title}  v{win.app_version}")
                self.assertFalse(hasattr(win, "mode_live_btn"))
                self.assertFalse(hasattr(win, "mode_playback_btn"))
                self.assertFalse(win.security_btn.icon().pixmap(16, 16).isNull())
                self.assertFalse(win.playback_panel.back_live_btn.icon().pixmap(16, 16).isNull())
                for action in win.group_menu.actions():
                    self.assertFalse(action.icon().pixmap(16, 16).isNull())
            finally:
                win.close()

    def _video_bounds(self, window, surface, hwnd):
        user32 = ctypes.windll.user32
        user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        user32.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
        actual = wintypes.RECT()
        origin = wintypes.POINT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(actual)):
            raise AssertionError("SDK did not receive a valid window")
        if not user32.ClientToScreen(int(window.winId()), ctypes.byref(origin)):
            raise AssertionError("Could not locate the main window")
        point = surface.mapTo(window, QPoint())
        dpr = surface.devicePixelRatioF()
        expected = (
            origin.x + round(point.x() * dpr), origin.y + round(point.y() * dpr),
            round(surface.width() * dpr), round(surface.height() * dpr),
        )
        return (actual.left, actual.top, actual.right - actual.left, actual.bottom - actual.top), expected

    def _assert_video_bounds(self, bounds) -> None:
        actual, expected = bounds
        for lhs, rhs in zip(actual, expected):
            self.assertAlmostEqual(lhs, rhs, delta=2, msg=f"Native bounds {actual}, expected {expected}")

    def test_playback_can_connect_to_an_offline_recorder_in_place(self) -> None:
        from app.ui.theme import apply_theme
        apply_theme("dark")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = DeviceConfig(name="第一台", host="first")
            second = DeviceConfig(name="第二台", host="second")
            sdk = SimulatedSDK()
            win = MainWindow(sdk, ConfigStore(root), AppConfig(
                devices=[first, second], auto_connect_on_start=False,
            ))
            try:
                win.show()
                win._switch_tab(1)
                panel = win.playback_panel
                self.assertTrue(win.side_panel.isVisible())
                self.assertEqual(sdk.logins, [])
                self.assertFalse(win.video_grid.isVisible())
                self.assertIs(panel.video_stage.currentWidget(), panel.video_placeholder)
                image = panel.video_stage.grab().toImage()
                self.assertEqual(image.pixelColor(12, 12).name(), "#0b0e13")
                self.assertFalse(panel.video_surface.testAttribute(Qt.WidgetAttribute.WA_NativeWindow))

                first_frame = []
                start_playback = sdk.start_playback_by_time

                def capture_playback(user, channel, start, end, hwnd):
                    first_frame.append(self._video_bounds(win, panel.video_surface, hwnd))
                    return start_playback(user, channel, start, end, hwnd)

                second_item = win.device_tree.topLevelItem(1).child(1)
                win.device_tree.setCurrentItem(second_item)
                self.assertTrue(panel.connect_device_btn.isVisible())
                with patch.object(sdk, "start_playback_by_time", side_effect=capture_playback):
                    panel.connect_device_btn.click()
                    self._wait_until(lambda: win.device_tree.topLevelItem(1).child(1).childCount() >= 3)
                    self.assertTrue(panel.choose_channels_btn.isEnabled())
                    self.assertFalse(sdk.playback_starts)
                    win._on_tree_double_clicked(win.device_tree.topLevelItem(1).child(1).child(2), 0)
                    self._wait_until(lambda: bool(sdk.playback_starts))
                self._assert_video_bounds(first_frame[0])
                self.assertEqual(sdk.logins, ["second"])
                self._wait_until(lambda: not sdk.live)
                self.assertIs(win.workspace_stack.currentWidget(), panel)
                self.assertIs(panel.video_stage.currentWidget(), panel.video_surface)
                self.assertFalse(panel.connect_device_btn.isVisible())
                self.assertFalse(panel.testAttribute(Qt.WidgetAttribute.WA_NativeWindow))
            finally:
                win.close()

    def test_playback_uses_the_shared_device_tree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dev = DeviceConfig(name="测试录像机")
            sdk = SimulatedSDK()
            win = MainWindow(sdk, ConfigStore(Path(tmp)), AppConfig(devices=[dev], auto_connect_on_start=False))
            try:
                win.show()
                win._on_connect_all()
                self._wait_until(lambda: win.device_manager.get_session(dev.id).status == "online")
                win._switch_tab(1)
                panel = win.playback_panel
                self.assertTrue(win.side_panel.isVisible())
                self.assertTrue(panel.filter_pane.isVisible())
                self.assertIs(panel.filter_pane.parentWidget(), win.side_panel)
                self.assertFalse(hasattr(panel, "device_combo"))
                self.assertTrue(panel.back_live_btn.isVisible())

                channel_item = win.device_tree.topLevelItem(1).child(0).child(2)
                before = panel._playback_channels
                win.device_tree.setCurrentItem(channel_item)
                self.assertEqual(panel._playback_channels, before)
                win._on_tree_double_clicked(channel_item, 0)
                self._wait_until(lambda: any(channel == 35 for channel, *_ in sdk.playback_starts))
                selection = panel._selected_device_channel()
                self.assertIsNotNone(selection)
                self.assertEqual(selection[1], 35)
                self.assertIn("通道3", panel.camera_title.text())
                primary = panel._play_handle
                panel.edit_group((dev.id, 34))
                self.assertEqual(panel._playback_channels, ((dev.id, 35), (dev.id, 34)))
                panel.edit_group((dev.id, 33), (dev.id, 34))
                self.assertEqual(panel._playback_channels[-1], (dev.id, 33))
                panel.edit_group((dev.id, 33), remove=True)
                self.assertEqual(panel._play_handle, primary)

                def choose_two() -> None:
                    dialog = QApplication.activeModalWidget()
                    cameras = dialog.findChild(QListWidget)
                    cameras.item(2).setCheckState(Qt.CheckState.Unchecked)
                    cameras.item(0).setCheckState(Qt.CheckState.Checked)
                    cameras.item(9).setCheckState(Qt.CheckState.Checked)
                    dialog.findChild(QDialogButtonBox).accepted.emit()

                sdk.playback_starts.clear()
                QTimer.singleShot(0, choose_two)
                panel.choose_channels_btn.click()
                self._wait_until(lambda: len(sdk.playback_starts) == 2)
                self.assertCountEqual([channel for channel, *_ in sdk.playback_starts], [33, 42])
                self.assertEqual(panel._primary_tile.channel, (dev.id, 33))

                sdk.playback_starts.clear()
                find_recordings = sdk.find_recordings
                sdk.find_recordings = lambda user, number, start, end: (
                    [] if number == 33 else find_recordings(user, number, start, end)
                )
                panel.select_channels(dev.id, (33, 42))
                self._wait_until(lambda: panel._secondary_tiles[0].placeholder.text() == "所选时段没有录像")
                self._wait_until(lambda: panel._play_handle >= 0)
                self.assertEqual([channel for channel, *_ in sdk.playback_starts], [42])

                panel.back_live_btn.click()
                self.assertEqual(win.workspace_stack.currentIndex(), 0)
                self.assertEqual(panel._play_handle, -1)
                self.assertFalse(panel.filter_pane.isVisible())
                self.assertTrue(win.hint_lbl.isVisible())
            finally:
                sdk.release_search.set()
                win.close()

    def test_native_live_surface_is_hidden_and_window_icons_are_set(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            device = DeviceConfig(name="测试录像机", host="first")
            sdk = SimulatedSDK()
            win = MainWindow(sdk, ConfigStore(Path(tmp)), AppConfig(
                devices=[device], auto_connect_on_start=False,
            ))
            try:
                win.show()
                # Sample both Qt and Win32 geometry together on the UI thread.
                # The SDK worker can otherwise see two different layout passes.
                prepared = {}
                decoder_hwnd = VideoSurface.decoder_hwnd

                def capture_hwnd(surface):
                    hwnd = decoder_hwnd(surface)
                    prepared[surface] = (hwnd, self._video_bounds(win, surface, hwnd))
                    return hwnd

                with (patch.object(VideoSurface, "decoder_hwnd", capture_hwnd),
                      patch.object(sdk, "start_realplay", wraps=sdk.start_realplay) as start_live):
                    win._on_connect_all()
                    self._wait_until(lambda: len(sdk.live) == 9)
                self.assertCountEqual([call.args[1] for call in start_live.call_args_list], range(33, 42))
                for call in start_live.call_args_list:
                    _, channel, hwnd = call.args
                    surface = win.video_grid.slots[channel - 33].surface
                    expected_hwnd, bounds = prepared[surface]
                    self.assertEqual(hwnd, expected_hwnd)
                    self._assert_video_bounds(bounds)
                    self._assert_video_bounds(self._video_bounds(win, surface, hwnd))
                self.assertFalse(win.video_grid.testAttribute(Qt.WidgetAttribute.WA_NativeWindow))
                surface = win.video_grid.slots[0].surface
                is_visible = ctypes.windll.user32.IsWindowVisible
                is_visible.argtypes = [ctypes.c_void_p]
                self.assertTrue(is_visible(int(surface.winId())))
                win._switch_tab(1)
                QTest.qWait(20)
                self.assertFalse(is_visible(int(surface.winId())))
                self.assertTrue(win.side_panel.isVisible())
                self.assertTrue(win.playback_panel.filter_pane.isVisible())
                win._switch_tab(0)
                QTest.qWait(20)
                self.assertTrue(is_visible(int(surface.winId())))
                self._assert_video_bounds(self._video_bounds(win, surface, int(surface.winId())))

                dialog = DeviceDialog(win.device_manager, parent=win)
                for widget in (win, dialog):
                    self.assertFalse(widget.windowIcon().pixmap(16, 16).isNull())
                dialog.close()
            finally:
                win.close()

    def test_password_hashes_are_salted_and_persisted(self) -> None:
        stored = hash_password("opensesame", iterations=1000)
        self.assertTrue(verify_password("opensesame", stored))
        self.assertFalse(verify_password("wrong", stored))
        self.assertFalse(verify_password("opensesame", ""))
        self.assertFalse(verify_password("opensesame", "plaintext"))
        self.assertNotEqual(stored, hash_password("opensesame", iterations=1000))

        with tempfile.TemporaryDirectory() as tmp:
            store = ConfigStore(Path(tmp))
            cfg = AppConfig(
                manage_password=hash_password("adminpass", iterations=1000),
            )
            store.save(cfg)
            loaded = store.load()
            import json
            self.assertTrue(loaded.account_mode)
            self.assertEqual(store._decode_config(json.dumps({"open_password": stored}).encode()).manage_password, stored)
            both = store._decode_config(json.dumps({"open_password": stored, "manage_password": cfg.manage_password}).encode())
            self.assertEqual(both.manage_password, cfg.manage_password)
            self.assertNotIn("open_password", json.loads(store._encode_config(both, include_local_paths=False)))
            self.assertEqual(loaded.manage_password, cfg.manage_password)
            self.assertTrue(verify_password("adminpass", loaded.manage_password))

    def test_grant_editor_connect_expand_preserves_selection(self):
        from app.ui.accounts import ViewerEditor, ViewerManager
        from app.config import Viewer
        a, b, disabled = DeviceConfig(name="A"), DeviceConfig(name="B"), DeviceConfig(name="C", enabled=False)
        cfg = AppConfig(devices=[a, b, disabled], auto_connect_on_start=False, account_mode=True,
                        manage_password=hash_password("admin-pass", iterations=10))
        sdk = SimulatedSDK()
        win = MainWindow(sdk, Mock(spec=ConfigStore), cfg, admin_authenticated=True)
        self.addCleanup(win.close)
        settings = SecurityDialog(cfg, win)
        manager = ViewerManager(cfg, settings)
        user = Viewer("guard", "guard", hash_password("guard-pass", iterations=10), True, (), 1, ((b.id, 34),))
        editor = ViewerEditor(manager, user)
        self.addCleanup(editor.close)
        editor.show()
        self.assertFalse(sdk.logins)
        editor.roots[a.id].setExpanded(True)
        self._wait_until(lambda: (a.id, 33) in editor.direct)
        self.assertTrue(editor.roots[a.id].isExpanded())
        self.assertTrue(all(editor.direct[a.id, n].checkState(0) == Qt.CheckState.Unchecked for n in (33, 34)))
        editor.direct[a.id, 33].setCheckState(0, Qt.CheckState.Checked)
        editor.connect_all.click()
        self._wait_until(lambda: (b.id, 33) in editor.direct)
        self.assertEqual(len(sdk.logins), 2)
        self.assertTrue(editor.roots[b.id].isExpanded())
        self.assertFalse(sdk.live)
        self.assertEqual(editor.direct[b.id, 34].checkState(0), Qt.CheckState.Checked)
        editor.direct[b.id, 34].setCheckState(0, Qt.CheckState.Unchecked)
        session = win.device_manager.get_session(a.id)
        session.channels = [ChannelInfo(33, "变更"), ChannelInfo(99, "新增")]
        win.device_manager.device_updated.emit(a.id)
        win.device_manager.device_updated.emit(b.id)
        self.assertEqual(editor.direct[a.id, 33].text(0), "变更")
        self.assertEqual(editor.direct[a.id, 99].checkState(0), Qt.CheckState.Unchecked)
        editor.submit()
        self.assertEqual(editor.user.channels, ((a.id, 33),))

    def test_grant_editor_retry_after_failed_login(self):
        from app.ui.accounts import ViewerEditor, ViewerManager
        dev = DeviceConfig(name="A")
        cfg = AppConfig(devices=[dev], auto_connect_on_start=False)
        sdk = SimulatedSDK()
        good = sdk.login
        sdk.login = Mock(side_effect=RuntimeError("连接失败"))
        win = MainWindow(sdk, Mock(spec=ConfigStore), cfg)
        self.addCleanup(win.close)
        editor = ViewerEditor(ViewerManager(cfg, SecurityDialog(cfg, win)), None)
        self.addCleanup(editor.close)
        row = editor.roots[dev.id]
        row.setExpanded(True)
        self._wait_until(lambda: "失败" in row.text(1))
        sdk.login = good
        row.setExpanded(False)
        row.setExpanded(True)
        self._wait_until(lambda: row.childCount() > 0)
        self.assertIn("在线", row.text(1))
        row.setCheckState(0, Qt.CheckState.Checked)
        self.assertTrue(all(item.checkState(0) == Qt.CheckState.Checked for item in editor.direct.values()))

    def test_access_account_editor_and_authorized_client(self):
        from app.config import client_config
        from app.ui.accounts import ViewerManager, ViewerEditor, AccountLogin
        from app.ui.password_dialog import SecurityDialog
        d = DeviceConfig(name="A")
        other = DeviceConfig(name="B")
        cfg = AppConfig(devices=[d, other], account_mode=True,
                        manage_password=hash_password("admin-pass", iterations=10), auto_connect_on_start=False)
        cfg.views = [WallLayout("v", "test", "", (WallChannel(d.id, 33, "secret"), WallChannel(d.id, 34, "gate")))]
        store = Mock(spec=ConfigStore)
        store.session_current.return_value = True
        admin = MainWindow(SimulatedSDK(), store, cfg, admin_authenticated=True)
        self.addCleanup(admin.close)
        admin.device_manager.get_session(d.id).channels = [ChannelInfo(33, "secret"), ChannelInfo(34, "gate")]
        settings = SecurityDialog(cfg, admin)
        editor = ViewerEditor(ViewerManager(cfg, settings), None)
        editor.name.setText("guard")
        editor.password.setText("guard-pass")
        editor.confirm.setText("guard-pass")
        editor.level.setCurrentIndex(editor.level.findData(1))
        self.assertEqual(editor.level.count(), 4)
        editor.startup.setCurrentIndex(editor.startup.findData("v"))
        editor.direct[d.id, 34].setCheckState(0, Qt.CheckState.Checked)
        editor.submit()
        self.assertTrue(editor.result())
        user = editor.user
        self.assertEqual(user.channels, ((d.id, 34),))
        cfg.viewers = (user,)
        login = AccountLogin(cfg)
        login.name.setText("guard")
        login.password.setText("guard-pass")
        login.submit()
        self.assertEqual(login.client, user)
        scoped = client_config(cfg, login.client)
        self.assertEqual(scoped.startup_view, "v")
        self.assertIsNone(scoped.views[0].positions[0])
        self.assertEqual([dev.id for dev in scoped.devices], [d.id])
        self.assertEqual([c.channel_no for c in scoped.views[0].channels], [34])
        sdk = SimulatedSDK()
        win = MainWindow(sdk, store, scoped, viewer=user)
        self.addCleanup(win.close)
        win._on_connect_all()
        self._wait_until(lambda: bool(sdk.live))
        session = win.device_manager.get_session(d.id)
        self.assertEqual([c.channel_no for c in session.channels], [34])
        self.assertEqual({n for n, _ in sdk.live.values()}, {34})
        self.assertFalse(win._require_manage_password())
        self.assertFalse(win.can_export)
        self.assertFalse(win.device_manager.channel_allowed(d.id, session.user_id, 33))
        self.assertFalse(win.device_manager.channel_allowed(other.id, session.user_id, 34))
        self.assertTrue(win.device_manager.channel_allowed(d.id, session.user_id, 34))
        self.assertFalse(win.device_manager.channel_allowed(d.id, session.user_id + 1, 34))
        win._switch_tab(1)
        self.assertEqual([c[0] for c in win.playback_panel._camera_models[d.id][1]], [34])
        store.session_current.return_value = False
        self.assertFalse(win.device_manager.channel_allowed(d.id, session.user_id, 34))
        win._validate_session()
        self.assertTrue(win.switch_login)
        store.save.assert_not_called()

    def test_access_account_persistence_and_legacy(self):
        from app.config import Viewer, parse_viewers, client_config
        from dataclasses import asdict
        dev = DeviceConfig(name="NVR")
        user = Viewer("id", "guard", hash_password("guard-pass", iterations=10), True, (), 2, ((dev.id, 0),))
        cfg = AppConfig(devices=[dev], account_mode=True, viewers=(user,),
                        manage_password=hash_password("admin-pass", iterations=10))
        with tempfile.TemporaryDirectory() as tmp:
            store = ConfigStore(Path(tmp))
            store.save(cfg)
            self.assertEqual(store.load().viewers, (user,))
        raw = dict(asdict(user), grants=[])
        del raw["level"], raw["channels"]
        self.assertEqual(parse_viewers([raw])[0].level, -1)
        for invalid in (True, 4, "admin", -2):
            with self.assertRaises(ValueError):
                parse_viewers([dict(raw, level=invalid)])
        with self.assertRaises(ValueError):
            client_config(cfg, replace(user, level=3))

    def test_access_levels_lock_and_privileged_operations(self):
        for level in range(4):
            cfg = AppConfig(manage_password=hash_password("admin", iterations=10),
                            auto_connect_on_start=False, account_mode=True)
            from app.config import Viewer
            viewer = Viewer("id", "guard", "hash", True, (), level)
            win = MainWindow(SimulatedSDK(), Mock(spec=ConfigStore), cfg, viewer=viewer, admin_authenticated=level == 3)
            try:
                self.assertEqual(win.can_play, level >= 1)
                self.assertEqual(win.can_export, level >= 2)
                self.assertEqual(win.can_manage, level == 3)
                win._switch_tab(1)
                self.assertEqual(win.workspace_stack.currentIndex(), int(level >= 1))
                if not level:
                    self.assertIsNone(win._playback_panel)
                panel = win.playback_panel
                self.assertEqual(panel.export_btn.isHidden(), level < 2)
                if level < 2:
                    with patch("app.ui.playback_panel.ExportDialog") as dialog:
                        panel._on_export_clicked()
                        dialog.assert_not_called()
                    panel.exports.show_tasks()
                    self.assertTrue(panel.exports.isHidden())
                if level < 3:
                    self.assertFalse(win._require_manage_password())
                    self.assertFalse(win._commit_settings(groups=["blocked"]))
                    continue
                self.assertTrue(win.can_manage)
                self.assertEqual(win.access.timer.interval(), 900000)
                win._switch_tab(1)
                panel.exports.show_tasks()
                win.access.timer.timeout.emit()
                self.assertFalse(win.can_manage)
                self.assertEqual(win.centralWidget().isHidden(), level == 3)
                self.assertEqual(panel.exports.isHidden(), level != 2)
                self.assertEqual(panel._active, level in (1, 2))
                self.assertFalse(win._commit_settings(groups=["blocked"]))
            finally:
                win.close()

    def test_access_settings_roundtrip(self):
        cfg = AppConfig(manage_password=hash_password("admin", iterations=10))
        dlg = SecurityDialog(cfg)
        self.addCleanup(dlg.close)
        dlg.timeout_box.setCurrentIndex(dlg.timeout_box.findData(5))
        dlg._save()
        self.assertTrue(dlg.result())
        with tempfile.TemporaryDirectory() as tmp:
            store = ConfigStore(Path(tmp))
            store.save(cfg)
            saved = store.load()
            self.assertEqual(saved.lock_minutes, 5)
            with patch("app.ui.accounts.AccountLogin.exec", return_value=0):
                self.assertEqual(request_session(None, saved), (False, None))

    def test_manage_password_gates_configuration_changes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sdk = SimulatedSDK()
            cfg = AppConfig(
                devices=[DeviceConfig(name="测试录像机")],
                auto_connect_on_start=False,
                manage_password=hash_password("adminpass", iterations=1000),
            )
            win = MainWindow(sdk, ConfigStore(Path(tmp)), cfg)
            try:
                with patch("app.ui.main_window.request_manage_password", return_value=False):
                    self.assertFalse(win._require_manage_password())
                    with patch("app.ui.main_window.DeviceDialog") as dialog:
                        win._on_add_device()
                        dialog.assert_not_called()
                    with patch("app.ui.main_window.DeviceTimeDialog") as dialog:
                        win._open_device_time(cfg.devices[0])
                        dialog.assert_not_called()
                    with patch("app.ui.main_window.QInputDialog") as input_dialog:
                        win._on_add_group()
                        input_dialog.getText.assert_not_called()

                with patch("app.ui.main_window.request_manage_password", return_value=True):
                    self.assertTrue(win._require_manage_password())

                win.config.manage_password = ""
                self.assertTrue(win._require_manage_password())
            finally:
                win.close()

    def test_security_settings_opens_after_one_password_prompt(self) -> None:
        config = AppConfig(manage_password=hash_password("admin-password", iterations=10), auto_connect_on_start=False)
        with tempfile.TemporaryDirectory() as tmp:
            window = MainWindow(SimulatedSDK(), ConfigStore(Path(tmp)), config)
            trace = []
            execute = QDialog.exec

            def enter_password(prompt):
                def submit():
                    trace.append("验证密码")
                    prompt.password_edit.setText("admin-password")
                    QTest.keyClick(prompt.password_edit, Qt.Key.Key_Return)

                QTimer.singleShot(0, prompt, submit)
                timeout = QTimer(prompt, singleShot=True)
                timeout.timeout.connect(prompt.reject)
                timeout.start(2000)
                return execute(prompt)

            def open_settings(dialog):
                trace.append(dialog.windowTitle())
                QTimer.singleShot(0, dialog, dialog.reject)
                return execute(dialog)

            try:
                with patch.object(_PasswordPrompt, "exec", enter_password), patch.object(SecurityDialog, "exec", open_settings):
                    window.security_btn.click()
                self.assertEqual(trace, ["验证密码", "软件设置"])
            finally:
                window.close()

    def test_delete_last_user_then_remove_admin_password_preserves_layout(self):
        from app.ui.accounts import ViewerManager
        cfg = self._account_fixture()
        walls = cfg.views.copy()
        dlg = SecurityDialog(cfg)
        self.addCleanup(dlg.close)
        self.assertFalse(dlg.remove_manage_button.isEnabled())

        def delete_all(manager):
            while manager.users:
                manager.list.setCurrentRow(0)
                manager.edit("delete")
            return 1

        with patch.object(ViewerManager, "exec", delete_all), patch.object(
                QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            dlg.user_button.click()
        self.assertTrue(dlg.remove_manage_button.isEnabled())
        self.assertTrue(cfg.viewers)
        dlg.remove_manage_button.click()
        self.assertFalse(dlg.user_button.isEnabled())
        dlg.remove_manage_button.click()
        self.assertTrue(dlg.user_button.isEnabled())
        dlg.remove_manage_button.click()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No):
            dlg._save()
        self.assertTrue(cfg.manage_password)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            dlg._save()
        self.assertFalse(cfg.manage_password)
        self.assertFalse(cfg.viewers)
        self.assertEqual(request_session(None, cfg), (True, None))
        store = ConfigStore()
        saved = store._decode_config(store._encode_config(cfg, include_local_paths=False))
        self.assertEqual(saved.views, walls)
        self.assertFalse(saved.account_mode)
        next_dialog = SecurityDialog(saved)
        self.addCleanup(next_dialog.close)
        next_dialog.manage_edit.setText("new-admin-pass")
        next_dialog.manage_confirm.setText("new-admin-pass")
        next_dialog._save()
        self.assertTrue(saved.account_mode)
        self.assertTrue(verify_password("new-admin-pass", saved.manage_password))

    def test_remove_manage_password_in_normal_mode(self) -> None:
        config = AppConfig(manage_password=hash_password("admin-password", iterations=10))
        dialog = SecurityDialog(config)
        dialog.remove_manage_button.click()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            dialog._save()
        self.assertEqual(config.manage_password, "")
        self.assertFalse(config.account_mode)

    def test_failed_changes_do_not_leak_into_next_save(self):
        store = Mock(spec=ConfigStore)
        dev = DeviceConfig(name="测试")
        cfg = AppConfig(devices=[dev], grid_size=1, auto_connect_on_start=False)
        win = MainWindow(SimulatedSDK(), store, cfg)
        self.addCleanup(win.close)
        store.save.side_effect = OSError("模拟写入失败")
        with (patch.object(win, "_selected_device_id", return_value=dev.id),
              patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes),
              patch.object(QMessageBox, "warning") as warning,
              patch.object(win.device_manager, "disconnect_device") as disconnect):
            win._on_delete_selected_device()
            win._on_grid_changed(4)
            win._on_grid_changed(9)
            self.assertTrue(win._preference_timer.isActive())
            self.assertEqual(store.save.call_count, 1)
            win._flush_preferences()
            self.assertEqual(store.save.call_count, 2)
            self.assertEqual(warning.call_count, 1)
            self.assertIn("只在本次生效", win.statusBar().currentMessage())
            disconnect.assert_not_called()
        store.save.side_effect = None
        store.save.reset_mock()
        win._set_stream_mode(0)
        store.save.assert_not_called()
        self.assertEqual(win.video_grid.default_stream, 0)
        self.assertEqual(cfg.stream_type, AUTO_STREAM)
        self.assertTrue(win._commit_settings(log_retention_days=7))
        saved = store.save.call_args.args[0]
        self.assertEqual(saved.stream_type, AUTO_STREAM)
        self.assertEqual(saved.devices, [dev])
        self.assertEqual(saved.grid_size, 1)
        self.assertEqual(win.video_grid.grid_size, 9)

    def test_failed_conversion_preserves_original_mp4(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "export.mp4"
            dest.write_bytes(b"previous")
            start = datetime(2026, 1, 1)
            end = start + timedelta(minutes=1)
            dlg = ExportDialog(SimulatedSDK(), 1, 33, "通道", start, end, Path(tmp))
            with (patch.object(dlg, "_download", side_effect=lambda *args: args[-1].write_bytes(b"raw")),
                  patch("app.ui.export_dialog.find_ffmpeg_executable", return_value="ffmpeg"),
                  patch("app.ui.export_dialog.remux_to_mp4", return_value=(False, "error"))):
                result, message = dlg._export_one(33, start, end, dest, True)
            self.assertIsNone(result)
            self.assertIn("原始录像", message)
            self.assertEqual(dest.read_bytes(), b"previous")
            self.assertEqual(next(Path(tmp).glob("*.raw")).read_bytes(), b"raw")

    def test_logout_retires_download_before_device(self):
        backend = Mock()
        backend.login.return_value = LoginResult(45, "test", 0, 0, 0, 0, [])
        backend.start_download_by_time.return_value = 80
        sdk = DeviceSDK(backend, None)
        user = sdk.login("test", 1, "", "").user_id
        handle = sdk.start_download_by_time(user, 33, None, None, None)
        sdk.logout(user)
        self.assertEqual([c[0] for c in backend.method_calls][-2:], ["stop_download", "logout"])
        with self.assertRaises(RuntimeError):
            sdk.get_download_pos(handle)
        sdk.stop_download(handle)
        backend.stop_download.assert_called_once_with(80)

    def test_session_replacement_resumes_and_respects_stop(self):
        sdk = SimulatedSDK()
        dev = DeviceConfig()
        win = MainWindow(sdk, Mock(), AppConfig(devices=[dev], auto_connect_on_start=False))
        self.addCleanup(win.close)
        session = win.device_manager.get_session(dev.id)
        session.status, session.user_id, session.channels = "online", 1, [ChannelInfo(35, "测试")]
        win._jump_to_playback(dev.id, 35)
        panel = win.playback_panel
        self._wait_until(lambda: panel._play_handle >= 0)
        target = panel._current_time + timedelta(minutes=19)
        panel._set_play_time(target)
        panel._speed, panel._is_paused = 2, True

        def relogin(user):
            session.status, session.user_id = "error", -1
            win._rebuild_device_tree()
            session.status, session.user_id = "online", user
            win._rebuild_device_tree()
            self._wait_until(lambda: panel._result_query is not None)

        relogin(2)
        self._wait_until(lambda: panel._play_handle >= 0)
        self.assertEqual(sdk.playback_starts[-1][1], target)
        self.assertEqual((panel._speed, panel._is_paused), (2, True))
        panel._on_stop_clicked()
        relogin(3)
        self.assertFalse(panel._streams)
        self.assertEqual(len(sdk.playback_starts), 2)

    def test_connect_first_after_disconnect_and_suspend_live(self):
        dev = DeviceConfig()
        sdk = SimulatedSDK()
        cfg = AppConfig(devices=[dev], grid_size=1, auto_connect_on_start=False, suspend_live_on_playback=True)
        win = MainWindow(sdk, Mock(), cfg)
        self.addCleanup(win.close)
        win._connect_initial_recorder()
        self._wait_until(lambda: bool(sdk.live))
        win._on_disconnect_all()
        win._connect_initial_recorder()
        self._wait_until(lambda: len(sdk.logins) == 2 and bool(sdk.live))
        win._jump_to_playback(dev.id, 35)
        self._wait_until(lambda: not sdk.live)
        win._switch_tab(0)
        self._wait_until(lambda: bool(sdk.live))

    def test_invalid_import_fields_and_long_retention(self):
        store = ConfigStore()
        for payload in (b'{"devices":[{"id":"a"},{"id":"a"}]}', b'{"devices":null}',
                        b'{"devices":[{"port":65536}]}', b'{"devices":[{"enabled":"false"}]}',
                        b'{"manage_password":"broken"}'):
            with self.assertRaises(ValueError):
                store._decode_config(payload)
        self.assertFalse(verify_password("x", "pbkdf2_sha256$999999999999999999999999$YWJj$YWJj"))
        config = store._decode_config(b'{"log_retention_days":3650,"suspend_live_on_playback":true}')
        self.assertEqual(config.log_retention_days, 3650)
        self.assertTrue(config.suspend_live_on_playback)

    def test_preview_before_names_and_metadata_edit_reuses_session(self):
        sdk = SimulatedSDK()
        dev = DeviceConfig(name="original", host="example")
        login = sdk.login
        sdk.login = lambda *args: replace(login(*args), names_pending=True)
        entered, release = threading.Event(), threading.Event()

        def refresh(user, info):
            entered.set()
            release.wait(5)
            return [replace(ch, name=f"camera-{ch.channel_no}") for ch in info.channels]

        sdk.refresh_channels = refresh
        win = MainWindow(sdk, Mock(), AppConfig(devices=[dev], grid_size=4, auto_connect_on_start=False))
        self.addCleanup(win.close)
        self.addCleanup(release.set)
        win._connect_initial_recorder()
        self._wait_until(lambda: entered.is_set() and len(sdk.live) == 4)
        handles = dict(sdk.live)
        release.set()
        grid = win.video_grid
        self._wait_until(lambda: grid.slots[1].title_label.text() == "camera-34")
        self.assertEqual(grid.slots[0].title_label.text(), "camera-33")
        updated = replace(dev, name="renamed", group="floor", remark="east", web_url="https://example")
        with (patch.object(win, "_selected_device_id", return_value=dev.id),
              patch.object(DeviceDialog, "exec", return_value=True),
              patch.object(DeviceDialog, "build_config", return_value=updated),
              patch.object(win.device_manager, "disconnect_device") as disconnect):
            win._on_edit_selected_device()
            disconnect.assert_not_called()
        self.assertIs(win.device_manager._watches[dev.id].device, updated)
        self.assertEqual(grid.slots[0].assignment.device_name, updated.name)
        self.assertEqual(sdk.live, handles)
        self.assertEqual(sdk.logins, ["example"])

    def test_cancelled_recording_search_closes_hik_and_stops_dahua_split(self):
        start = datetime(2026, 1, 1)
        end = start + timedelta(days=30)
        token = threading.Event()
        hik, dahua = HikSDK(), DahuaSDK()
        dll = Mock()
        dll.NET_DVR_FindFile_V40.return_value = 13
        def next_file(*args):
            token.set()
            return NET_DVR_ISFINDING

        dll.NET_DVR_FindNextFile_V40.side_effect = next_file
        with patch.object(hik, "_require_dll", return_value=dll):
            self.assertEqual(hik.find_recordings(1, 33, start, end, cancelled=token.is_set), [])
        dll.NET_DVR_FindClose_V30.assert_called_once_with(13)
        token.clear()
        dahua._dll = Mock()

        def query(user, channel, kind, first, last, unused, records, size, count, *args):
            count._obj.value = len(records)
            token.set()
            return True

        dahua._dll.CLIENT_QueryRecordFile.side_effect = query
        self.assertEqual(dahua.find_recordings(1, 0, start, end, cancelled=token.is_set), [])
        dahua._dll.CLIENT_QueryRecordFile.assert_called_once()

    def test_hik_quick_enumeration_skips_name_calls(self):
        sdk = HikSDK()
        with (patch.object(sdk, "_require_dll", return_value=Mock()),
              patch.object(sdk, "_query_isapi_channel_names") as names,
              patch.object(sdk, "_get_piccfg_channel_name") as pictures):
            channels = sdk.enumerate_channels(1, 8, 1, 0, 33, retry_names=False)
            self.assertEqual(len(channels), 8)
            names.assert_not_called()
            pictures.assert_not_called()

    def test_cached_day_bypasses_blocked_query_and_refresh_renews_timestamp(self):
        dev, sdk = DeviceConfig(), SimulatedSDK()
        win = MainWindow(sdk, Mock(), AppConfig(devices=[dev], auto_connect_on_start=False))
        self.addCleanup(win.close)
        self.addCleanup(sdk.release_search.set)
        win._on_connect_all()
        self._wait_until(lambda: win.device_manager.get_session(dev.id).status == "online")
        panel = win.playback_panel
        win._jump_to_playback(dev.id, 35)
        self._wait_until(lambda: panel._play_handle >= 0)
        key = panel._result_query
        panel._day_cache[key] = (0, panel._day_cache[key][1])
        panel.search_btn.click()
        self._wait_until(lambda: panel._play_handle >= 0)
        narrower = (*key[:3], key[3] + timedelta(hours=2), key[4] - timedelta(hours=1))
        self.assertIs(panel._cached_range(narrower), panel._day_cache[key][1])
        self.assertIsNone(panel._cached_range((*key[:3], key[3] - timedelta(seconds=1), key[4])))
        self.assertIsNone(panel._cached_range((key[0], key[1]+1, *key[2:])))
        stamp = panel._day_cache[key][0]
        self.assertGreater(stamp, 0)
        panel.select_camera(dev.id, 34)
        self._wait_until(sdk.first_search.is_set)
        token = panel._inflight["day"]
        panel.select_camera(dev.id, 35)
        self.assertTrue(token.is_set())
        self._wait_until(lambda: panel._play_handle >= 0, timeout=1)
        self.assertEqual(panel._day_cache[key][0], stamp)
        self.assertEqual(panel._result_query, key)

    def test_parallel_playback_seek_restarts_only_failed_channel(self):
        backend = SimulatedSDK()
        dev = DeviceConfig()
        win = MainWindow(DeviceSDK(backend, SimulatedSDK()), Mock(), AppConfig(devices=[dev], auto_connect_on_start=False))
        self.addCleanup(win.close)
        win._on_connect_all()
        self._wait_until(lambda: win.device_manager.get_session(dev.id).status == "online")
        win._switch_tab(1, camera=(dev.id, None))
        panel = win.playback_panel
        barrier = threading.Barrier(3)
        original = backend.start_playback_by_time

        def start(user, channel, *args):
            if channel != 33:
                barrier.wait(2)
            return original(user, channel, *args)

        with patch.object(backend, "start_playback_by_time", side_effect=start):
            panel.select_channels(dev.id, (33, 34, 35, 36))
            self.assertEqual(len(panel._secondary_tiles), 3)
            tiles = [panel._primary_tile, *panel._secondary_tiles]
            self._wait_until(lambda: all(tile.handle >= 0 for tile in tiles))
        handles = [tile.handle for tile in tiles]
        target = panel._current_time + timedelta(minutes=5)
        panel._on_timeline_seek(target)
        self._wait_until(lambda: panel._seek_pending is None)
        self.assertEqual(backend.seeks, [target] * 4)
        self.assertEqual([tile.handle for tile in tiles], handles)
        self.assertEqual(len(backend.playback_starts), 4)
        bad = win.device_manager.sdk._target(handles[1])[1]

        def seek(handle, target):
            if handle == bad:
                raise RuntimeError("seek failed")

        backend.playback_seek_time = seek
        panel._on_timeline_seek(target + timedelta(minutes=1))
        self._wait_until(lambda: tiles[1].handle >= 0 and tiles[1].handle != handles[1])
        self.assertEqual([tiles[i].handle for i in (0, 2, 3)], [handles[i] for i in (0, 2, 3)])
        self.assertEqual(len(backend.playback_starts), 5)
        self.assertEqual(backend.playback_starts[-1][0], 34)

    def test_download_stall_checks_file_growth(self):
        sdk = Mock()
        start = datetime(2026, 1, 1)
        end = start + timedelta(hours=8)
        with tempfile.TemporaryDirectory() as tmp:
            raw = Path(tmp) / "raw.mp4"
            dialog = ExportDialog(sdk, 1, 33, "camera", start, end, Path(tmp))
            sdk.get_download_pos.side_effect = [5, 5, 5, 100]
            clock = [0]

            def grow(_):
                clock[0] += 60
                with raw.open("ab") as f:
                    f.write(b"data")

            with (patch("app.ui.export_dialog.time") as timer,
                  patch.object(dialog._cancel, "wait", side_effect=grow)):
                timer.monotonic.side_effect = lambda: clock[0]
                dialog._download(33, start, end, raw)
            sdk.get_download_pos.side_effect = [5, 5]
            with (patch("app.ui.export_dialog.time") as timer,
                  patch.object(dialog._cancel, "wait"), self.assertRaises(TimeoutError)):
                timer.monotonic.side_effect = [0, 0, 91]
                dialog._download(33, start, end, raw)
            self.assertEqual(sdk.stop_download.call_count, 2)

    def test_batch_download_continues_during_remux(self):
        start = datetime(2026, 1, 1)
        end = start + timedelta(hours=1)
        remux_started, third_download = threading.Event(), threading.Event()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dialog = ExportDialog(SimulatedSDK(), 1, 33, "camera", start, end, root,
                                  additional_channels=((34, "b"), (35, "c")))

            def download(channel, first, last, raw):
                if channel == 34:
                    third_download.wait(2)
                if channel == 35 and remux_started.wait(2):
                    third_download.set()
                raw.write_bytes(b"data")

            def remux(source, destination, **kwargs):
                remux_started.set()
                if not third_download.wait(2):
                    raise TimeoutError()
                return simulate_remux(source, destination)

            with (patch.object(dialog, "_download", side_effect=download),
                  patch("app.ui.export_dialog.find_ffmpeg_executable", return_value="ffmpeg"),
                  patch("app.ui.export_dialog.remux_to_mp4", side_effect=remux)):
                dialog._run(start, end, {n: root / f"{n}.mp4" for n in (33, 34, 35)}, False)
            self.assertEqual(len(list(root.glob("*.mp4"))), 3)
            self.assertFalse(list(root.glob(".qr-*")))

    def test_explicit_offline_and_unknown_status(self):
        offline = ChannelInfo(1, "offline", False)
        unknown = ChannelInfo(2, "unknown", False, status_known=False)
        self.assertFalse(DeviceManager._assume_channels_online([offline]))
        self.assertTrue(DeviceManager._assume_channels_online([offline, unknown]))
        self.assertFalse(offline.online)
        self.assertTrue(unknown.online)

    def test_startup_shortcut_requires_manage_password(self):
        cfg = AppConfig(manage_password=hash_password("admin", iterations=10))
        store = Mock()
        win = MainWindow(SimulatedSDK(), store, cfg)
        self.addCleanup(win.close)
        with patch("app.ui.main_window.request_manage_password", return_value=False):
            win._on_security_settings()
        store.save.assert_not_called()
        self.assertFalse(cfg.connect_all_on_start)

    def test_dahua_full_query_splits_and_deduplicates(self):
        sdk = DahuaSDK()
        sdk._dll = Mock()
        start = datetime(2026, 1, 1)
        end = start + timedelta(days=30)
        ranges = []

        def query(user, channel, kind, first, last, unused, records, size, count, *args):
            ranges.append((first._obj.decode(), last._obj.decode()))
            count._obj.value = len(records) if len(ranges) == 1 else 1
            records[0].start = type(records[0].start).encode(start)
            records[0].end = type(records[0].end).encode(end)
            return True

        sdk._dll.CLIENT_QueryRecordFile.side_effect = query
        self.assertEqual(len(sdk.find_recordings(7, 1, start, end)), 1)
        middle = start + timedelta(days=15)
        self.assertEqual(ranges, [(start, end), (start, middle), (middle, end)])

    def test_3d_rejects_explicit_negative_capability(self):
        backend = Mock()
        backend.login.return_value = LoginResult(17, "test", 0, 0, 0, 0, [])
        sdk = DeviceSDK(backend, None)
        user = sdk.login("test", 1, "", "").user_id
        backend.ptz_capabilities.return_value = frozenset({"noPosition3D"})
        with self.assertRaisesRegex(RuntimeError, "不支持"):
            sdk.ptz_3d_zoom(user, 33, 1, 2, 3, 4)
        backend.ptz_3d_zoom.assert_not_called()
        backend.ptz_capabilities.return_value = frozenset({"position3D"})
        sdk.ptz_3d_zoom(user, 33, 1, 2, 3, 4)
        backend.ptz_3d_zoom.assert_called_once_with(17, 33, 1, 2, 3, 4)
        sdk.logout(user)

    def test_missing_ffmpeg_keeps_raw_separate(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "test.mp4"
            start = datetime(2026, 1, 1)
            end = start + timedelta(minutes=1)
            dlg = ExportDialog(SimulatedSDK(), 1, 33, "通道", start, end, Path(tmp))
            with (patch.object(dlg, "_download", side_effect=lambda *args: args[-1].write_bytes(b"raw")),
                  patch("app.ui.export_dialog.find_ffmpeg_executable", return_value=None)):
                result, message = dlg._export_one(33, start, end, dest, False)
            self.assertIsNone(result)
            self.assertFalse(dest.exists())
            self.assertIn(".raw", message)

    def test_preview_without_callback_refills_before_health_poll(self):
        sdk = SimulatedSDK()
        sdk.preview_last_data = lambda _: None
        sdk.preview_frames = Mock(return_value=0)
        sdk.on_first_data = Mock()
        grid = VideoGridWidget(sdk, Path(tempfile.gettempdir()))
        self.addCleanup(grid.shutdown)
        grid.set_preview_mode("compatible")
        grid.set_grid_size(4)
        grid._health_timer.blockSignals(True)
        grid.set_playlist_and_play([("a", "device", 1, i + 33, str(i)) for i in range(4)])
        self._wait_until(lambda: sdk.preview_frames.call_count == 4)
        self.assertFalse(grid._budget.opening)
        sdk.on_first_data.assert_not_called()
        self.assertTrue(all(r.fallback_counter and not r.ready for r in grid._preview_requests.values()))

    def test_preview_limits_and_retry_budget(self):
        sdk = SimulatedSDK()
        grid = VideoGridWidget(sdk, Path(tempfile.gettempdir()))
        grid.set_preview_mode("compatible")
        grid.set_grid_size(9)
        grid.select_slot(4)
        items = [("a" if i < 5 else "b", "device", int(i >= 5), i+33, str(i)) for i in range(9)]
        release = threading.Event()
        original = sdk.start_realplay
        calls = []

        def blocked(user, channel, *args, **kwargs):
            calls.append((user, channel))
            release.wait(5)
            return original(user, channel, *args, **kwargs)

        sdk.start_realplay = blocked
        try:
            grid.set_playlist_and_play(items)
            self._wait_until(lambda: len(calls) >= 4)
            self.assertEqual(sorted(user for user, _ in calls), [0, 0, 1, 1])
            self.assertIn((0, 37), calls)
            release.set()
            self._wait_until(lambda: len(sdk.live) == 9)
            grid.stop_all()
            for idx, item in enumerate(items):
                grid._schedule_preview_retry(idx, item, 0, 0)
            with patch.object(grid, "play_in_slot", return_value=True) as play:
                grid.retry_failed_previews()
                self.assertEqual(sorted(call.args[1] for call in play.call_args_list), ["a", "a", "b", "b"])
        finally:
            release.set()
            grid.shutdown()

    def test_logout_drains_config_reads(self):
        from concurrent.futures import ThreadPoolExecutor
        backend = Mock()
        sdk = DeviceSDK(backend, None)
        handle = sdk._register(backend, 7)
        entered, release = threading.Event(), threading.Event()
        backend.get_channel_motion.side_effect = lambda *_: (entered.set(), release.wait(4))
        with ThreadPoolExecutor(2) as pool:
            read = pool.submit(sdk.get_channel_motion, handle, 33)
            try:
                self.assertTrue(entered.wait(2))
                closed = pool.submit(sdk.logout, handle)
                self._wait_until(lambda: handle not in sdk._session_locks)
                backend.logout.assert_not_called()
                with self.assertRaises(RuntimeError):
                    sdk.get_device_time(handle)
            finally:
                release.set()
            read.result()
            closed.result()
        backend.logout.assert_called_once_with(7)

    def test_ffmpeg_concatenates_aac_parts(self):
        exe = find_ffmpeg_executable()
        self.assertIsNotNone(exe)
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "recording.mp4"
            part = src.with_name("recording_1.mp4")
            out = src.with_name("output.mp4")
            subprocess.run([exe, "-loglevel", "error", "-f", "lavfi", "-i", "color=s=160x120:d=1",
                            "-f", "lavfi", "-i", "sine=sample_rate=8000:duration=1", "-c:v", "libx264",
                            "-c:a", "aac", str(src)], check=True, capture_output=True)
            part.write_bytes(src.read_bytes())
            ok, detail = remux_to_mp4(src, out)
            self.assertTrue(ok, detail)
            self.assertIn("直接保留 AAC", detail)
            ok, detail = remux_to_mp4(src, out, parts=(part,), cancelled=lambda: False)
            self.assertTrue(ok, detail)
            self.assertIn("AAC", detail)
            subprocess.run([exe, "-loglevel", "error", "-xerror", "-i", str(out), "-map", "0:a",
                            "-map", "0:v", "-f", "null", "-"], capture_output=True, check=True)

    def test_split_export_retains_unmergeable_parts(self):
        start = datetime(2026, 1, 1)
        end = start + timedelta(minutes=65)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "saved.mp4"
            path.write_bytes(b"old")
            job = ExportDialog(SimulatedSDK(), 1, 33, "camera", start, end, path.parent)
            job._split_minutes = 30
            windows = []

            def download(ch, first, last, raw):
                windows.append((first, last))
                raw.write_bytes(b"raw")
                raw.with_name("recording_3.mp4").write_bytes(b"unknown")

            with patch.object(job, "_download", side_effect=download):
                output, message = job._export_one(33, start, end, path, True)
            self.assertIsNone(output)
            self.assertIn("编号不连续", message)
            self.assertEqual(path.read_bytes(), b"old")
            self.assertEqual(len(list(next(path.parent.glob("*.parts")).rglob("*.mp4"))), 6)
            times = [start + timedelta(minutes=n) for n in (0, 30, 60, 65)]
            self.assertEqual(windows, list(zip(times, times[1:])))

    def test_shared_queue_refills_during_publication(self):
        from app.export_queue import ExportQueue
        queue = ExportQueue()
        publishing, downloading, release = threading.Event(), threading.Event(), threading.Event()
        one, two = Mock(download_workers=1), Mock(download_workers=1)
        one.channels = two.channels = {33: "camera"}
        one.batch = two.batch = False
        one._stage_download.return_value = Path("raw")
        def publish(*args):
            publishing.set()
            release.wait(3)
            return Path("first.mp4"), "ok"
        one._publish.side_effect = publish
        def download(*args):
            downloading.set()
            return None
        two._stage_download.side_effect = download
        try:
            a = queue.submit(one, None, None, {33: Path("first.mp4")}, False)
            self.assertTrue(publishing.wait(2))
            b = queue.submit(two, None, None, {33: Path("second.mp4")}, False)
            self.assertTrue(downloading.wait(2))
            b.result(timeout=2)
            self.assertFalse(a.done())
        finally:
            release.set()
            queue.shutdown()
        self.assertTrue(a.done())

    def test_background_queue_cancels_waiting_job(self):
        from app.ui.export_center import ExportCenter
        sdk = SimulatedSDK()
        manager = DeviceManager(sdk)
        session = manager.get_session("device")
        session.status, session.user_id = "online", 1
        center = ExportCenter(manager, None)
        start = datetime(2026, 1, 1)
        release, entered = threading.Event(), threading.Event()

        def download(ch, first, last, raw):
            entered.set()
            release.wait(5)
            raw.write_bytes(b"data")

        with (tempfile.TemporaryDirectory() as tmp,
              patch("app.ui.export_dialog.find_ffmpeg_executable", return_value="ffmpeg"),
              patch("app.ui.export_dialog.remux_to_mp4", side_effect=simulate_remux)):
            try:
                jobs = [ExportDialog(sdk, 1, ch, str(ch), start, start+timedelta(minutes=2), Path(tmp))
                        for ch in (33, 34)]
                for job in jobs:
                    job.download_workers = 1
                    job.center, job.device_id = center, "device"
                    job._download = Mock(side_effect=download)
                    QTimer.singleShot(0, job.export_button.click)
                    QTimer.singleShot(10, job.background.click)
                    job.exec()
                self.assertTrue(entered.wait(1))
                center.cancel.click()
                self.assertTrue(jobs[1].future.cancelled())
                release.set()
                self._wait_until(lambda: not jobs[0]._running)
                self.assertEqual(jobs[0].output_path.read_bytes(), b"data")
                jobs[1]._download.assert_not_called()
                center._clear()
                self.assertEqual(center.list.topLevelItemCount(), 0)
            finally:
                release.set()
                center.shutdown()

    def test_wall_template_resolves_only_local_ids(self):
        wall = WallLayout("layout", "test", "sensitive-hash",
                          (WallChannel("a", 33, "private-label"), WallChannel("b", 34, "hidden")),
                          4, AUTO_STREAM, 15, (1,), True)
        data = wall.template_bytes()
        self.assertNotIn(b"sensitive-hash", data)
        self.assertNotIn(b"private-label", data)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "wall.qrwall"
            path.write_bytes(data)
            draft = WallLayout.read_template(path, {"a"})
            self.assertEqual(draft.positions, (WallChannel("a", 33, ""), None, None))
            self.assertEqual((draft.id, draft.password_hash), ("", ""))
            self.assertTrue(draft.start_fullscreen)
            self.assertEqual(draft.rotation_seconds, 15)
            editor = ViewEditor(AppConfig(), DeviceManager(SimulatedSDK()), None, template=draft)
            self.assertEqual(editor._positions(), draft.positions)
            self.assertFalse(hasattr(editor, "password"))
            editor.close()
            path.write_bytes(data.replace(b"QuickReplay.wall.v1", b"other"))
            with self.assertRaises(ValueError):
                WallLayout.read_template(path, {"a"})

    def test_queued_export_preserves_changed_destination(self):
        start = datetime(2026, 1, 1)
        end = start + timedelta(minutes=5)
        with (tempfile.TemporaryDirectory() as tmp,
              patch("app.ui.export_dialog.find_ffmpeg_executable", return_value="ffmpeg"),
              patch("app.ui.export_dialog.remux_to_mp4", side_effect=simulate_remux)):
            root = Path(tmp)
            path = root / "file.mp4"
            path.write_bytes(b"old")
            job = ExportDialog(SimulatedSDK(), 1, 33, "camera", start, end, root)
            job._overwrite_stat = path.stat()
            path.write_bytes(b"updated")
            job._download = lambda ch, first, last, raw: raw.write_bytes(b"new")
            result, detail = job._export_one(33, start, end, path, True)
            self.assertIsNone(result)
            self.assertIn("目标文件已变更", detail)
            self.assertEqual(path.read_bytes(), b"updated")
            self.assertEqual(next(root.glob("*.parts/converted.mp4")).read_bytes(), b"new")

    def test_lazy_video_resources(self):
        with tempfile.TemporaryDirectory() as tmp:
            hik = HikSDK()
            sdk = DeviceSDK(hik, DahuaSDK())
            self.addCleanup(sdk.cleanup)
            hik.set_log_directory(Path(tmp))
            win = MainWindow(sdk, ConfigStore(Path(tmp)), AppConfig(grid_size=4, auto_connect_on_start=False))
            self.addCleanup(win.close)
            grid = win.video_grid
            self.assertEqual(len(grid.slots), 4)
            first = grid.slots[0]
            grid.set_grid_size(9)
            grid.set_grid_size(4)
            self.assertIs(grid.slots[0], first)
            self.assertEqual(len(grid.slots), 9)
            win._switch_tab(0)
            self.assertIsNone(win._playback_panel)
            win._switch_tab(1)
            panel = win._playback_panel
            self.assertEqual(panel._secondary_tiles, [])
            win._switch_tab(0)
            win._switch_tab(1)
            self.assertIs(panel, win._playback_panel)
            self.assertFalse(hik.is_initialized)

    def test_video_preferences(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = ConfigStore(Path(tmp))
            cfg = AppConfig(hardware_decode=True, preview_buffer=6)
            for local in (True, False):
                saved = store._decode_config(store._encode_config(cfg, include_local_paths=local))
                self.assertEqual(saved.hardware_decode, local)
                self.assertEqual(saved.preview_buffer, 6)
            self.assertEqual(saved.substream_timeout, 1.5)
            for timeout in (1.2, 2, 10):
                raw = store._encode_config(replace(cfg, substream_timeout=timeout), include_local_paths=True)
                self.assertEqual(store._decode_config(raw).substream_timeout, timeout)
            for field, value in (("substream_timeout", 1.25), ("substream_timeout", 0), ("substream_timeout", True),
                                 ("detect_streams", 1), ("remember_streams", "true"), ("low_load_preview", None)):
                with self.assertRaises(ValueError):
                    store._decode_config(store._encode_config(replace(cfg, **{field: value}), include_local_paths=True))
            for value in (True, 4, "6"):
                cfg.preview_buffer = value
                with self.assertRaises(ValueError):
                    store._decode_config(store._encode_config(cfg, include_local_paths=True))

    def test_native_buffer_and_decoder_fallback(self):
        hik = HikSDK()
        dll = Mock()
        dll.NET_DVR_RealPlay_V40.return_value = 19
        hik.preview_buffer = 6
        with patch.object(hik, "_require_dll", return_value=dll):
            hik.start_realplay(1, 33, 42)
            info = dll.NET_DVR_RealPlay_V40.call_args.args[1]
            self.assertEqual(ctypes.cast(info, ctypes.POINTER(NET_DVR_PREVIEWINFO)).contents.dwDisplayBufNum, 6)
            hik._decoder = Mock(side_effect=[False, True, True])
            dll.NET_DVR_GetRealPlayerIndex.return_value = 0
            dll.NET_DVR_GetPlayBackPlayerIndex.return_value = 12
            self.assertFalse(hik.try_hardware_decode(19, playback=False))
            self.assertTrue(hik.try_hardware_decode(20, playback=True))
            self.assertEqual([c.args for c in hik._decoder.call_args_list], [(0, 1), (0, 0), (12, 1)])
        dahua = DahuaSDK()
        dahua._dll = Mock()
        dahua._dll.CLIENT_RealPlayEx.return_value = 9
        dahua.start_realplay(1, 0, 123)
        dahua._dll.CLIENT_SetPlayerBufNumber.assert_not_called()
        dahua.preview_buffer = 15
        dahua.start_realplay(1, 0, 123)
        dahua._dll.CLIENT_SetPlayerBufNumber.assert_called_once_with(9, 15)

    def test_decoder_retry_and_cancellation(self):
        backend = SimulatedSDK()
        backend.try_hardware_decode = Mock(side_effect=[None, True])
        log = Mock()
        sdk = DeviceSDK(backend, None, log=log)
        self.addCleanup(sdk.cleanup)
        sdk.configure_video(6, True)
        user = sdk.login("test", 1, "", "").user_id
        stream = sdk.start_realplay(user, 33, 100, stream_type=0)
        cancelled = sdk.start_realplay(user, 34, 101, stream_type=0)
        sdk.stop_realplay(cancelled)
        self._wait_until(lambda: log.called)
        self.assertEqual([c.args for c in backend.try_hardware_decode.call_args_list], [(1,), (1,)])
        self.assertFalse(sdk._decoder_tasks)
        sdk.stop_realplay(stream)

    def _navigation_window(self, **options):
        first = DeviceConfig(name="生产", host="a")
        second = DeviceConfig(name="仓库", host="b")
        cfg = AppConfig(devices=[first, second], auto_connect_on_start=False, grid_size=9, **options)
        sdk = SimulatedSDK()
        win = MainWindow(sdk, Mock(spec=ConfigStore), cfg)
        self.addCleanup(win.close)
        self.addCleanup(setattr, win.views, "dirty", False)
        win.show()
        win._activate_device(first)
        grid = win.video_grid
        self._wait_until(lambda: all(slot.assignment for slot in grid.slots) and (first.id, 33) in win._channel_items)
        return win, grid, first, second

    def test_navigation_single_page_recorders_skip_unavailable_devices(self):
        win, grid, first, second = self._navigation_window()
        win.device_manager.get_session(first.id).channels = win.device_manager.get_session(first.id).channels[:2]
        win._refresh_preview(reset_page=True)
        self.assertFalse(win.next_page_btn.isEnabled())
        win.device_manager.connect_device(second)
        self._wait_until(lambda: win.next_page_btn.isEnabled())
        other = win.device_manager.get_session(second.id)
        other.channels = other.channels[:2]
        second.hidden_channels = tuple(ch.channel_no for ch in other.channels)
        self.assertIsNone(win._neighbor_device(1))
        second.hidden_channels = ()
        win.next_page_btn.click()
        self.assertEqual(win._active_device_id, second.id)
        self.assertEqual(grid.total_pages(), 1)
        win.next_page_btn.click()
        self.assertEqual(win._active_device_id, first.id)
        win.device_manager.disconnect_device(second.id)
        self._wait_until(lambda: not win.next_page_btn.isEnabled())

    def test_navigation_between_connected_recorders(self):
        win, grid, first, second = self._navigation_window()
        win.device_manager.connect_device(second)
        self._wait_until(lambda: win.device_manager.get_session(second.id).status == "online")
        win.preview_sound_btn.click()
        self._wait_until(lambda: grid._sound_slot == 0)
        last = grid.total_pages() - 1
        for page in range(1, last + 1):
            win.next_page_btn.click()
            self.assertEqual(grid.current_page, page)
            self.assertEqual(win._active_device_id, first.id)
        win.next_page_btn.click()
        self.assertEqual(win._active_device_id, second.id)
        self.assertEqual(grid.current_page, 0)
        self._wait_until(lambda: grid.selected_assignment() and not win.sdk.sounding)
        self.assertFalse(grid.selected_sound_state()[1])
        win.prev_page_btn.click()
        self.assertEqual(win._active_device_id, first.id)
        self.assertEqual(grid.current_page, last)
        self._wait_until(lambda: grid._sound_slot == 0)
        self.assertEqual(win.sdk.logins, ["a", "b"])

    def test_navigation_same_page_keeps_sound_and_handles(self):
        win, grid, first, _ = self._navigation_window(highlight_seconds=1)
        sdk = win.sdk
        before = sdk.live.copy()
        grid.toggle_sound(0)
        self._wait_until(lambda: grid._sound_slot == 0)
        channel = win._channel_items[first.id, 35]
        win.device_tree.setCurrentItem(channel)
        self.assertEqual(grid.selected_slot, 0)
        with patch.object(grid, "apply_current_page", wraps=grid.apply_current_page) as refresh:
            for _ in range(2):
                win._on_tree_double_clicked(channel, 0)
            refresh.assert_not_called()
        self.assertEqual(grid.selected_slot, 2)
        self.assertTrue(grid.slots[2].located)
        self.assertFalse(grid.is_zoomed)
        self._wait_until(lambda: grid._sound_slot == 2)
        self.assertEqual(sdk.sounding, {grid.slots[2].assignment.real_handle})
        self.assertEqual(before, sdk.live)
        self.assertEqual(sdk.logins, ["a"])
        self._wait_until(lambda: not grid.slots[2].located)
        self.assertTrue(grid.slots[2]._is_selected)
        self.assertEqual(before, sdk.live)

    def test_navigation_jump_priority_manual_stop_and_zoom(self):
        win, grid, first, _ = self._navigation_window()
        target = win._channel_items[first.id, 44]
        with patch.object(grid, "play_in_slot", wraps=grid.play_in_slot) as start:
            win._on_tree_double_clicked(target, 0)
            self.assertEqual((grid.current_page, grid.selected_slot), (1, 2))
            self.assertTrue(grid.slots[2].located)
            self.assertFalse(grid.is_zoomed)
            self._wait_until(lambda: all(s.assignment for s in grid.slots))
            self.assertEqual(start.call_args_list[0].args[0], 2)
        self.assertEqual(grid.selected_assignment().channel_no, 44)
        self.assertEqual(grid.selected_assignment().stream_type, 0)
        grid._close_slot(2)
        win._on_tree_double_clicked(target, 0)
        self._wait_until(lambda: grid.selected_assignment() is not None)
        self.assertEqual(grid.selected_assignment().channel_no, 44)
        grid._double_click(2)
        self.assertTrue(grid.is_zoomed)
        win._on_tree_double_clicked(target, 0)
        self.assertTrue(grid.is_zoomed)
        win._on_tree_double_clicked(win._channel_items[first.id, 45], 0)
        self.assertFalse(grid.is_zoomed)
        self.assertEqual(grid.selected_slot, 3)
        self.assertFalse(grid.slots[2].located)
        grid.next_page()
        self.assertFalse(grid.slots[3].located)

    def test_navigation_cross_recorder_favorite_only_opens_target_page(self):
        win, grid, _, second = self._navigation_window()
        ref = WallChannel(second.id, 47, "北门")
        win.config.favorites = [WallLayout("fav", "重要", "", (ref,))]
        win._rebuild_device_tree()
        saved = win.device_tree.topLevelItem(0).child(0).child(0)
        with patch.object(grid, "play_in_slot", wraps=grid.play_in_slot) as start:
            win._on_tree_double_clicked(saved, 0)
            self._wait_until(lambda: grid.current_page == 1 and all(s.assignment for s in grid.slots))
            self.assertEqual(start.call_args_list[0].args[0], 5)
            self.assertCountEqual([call.args[4] for call in start.call_args_list], range(42, 51))
        self.assertEqual(grid.grid_size, 9)
        self.assertFalse(grid.is_zoomed)
        self.assertEqual(grid.selected_assignment().device_id, second.id)
        self.assertEqual(grid.selected_assignment().channel_no, 47)
        self.assertEqual(win.sdk.logins, ["a", "b"])

    def test_navigation_custom_position_and_draft_protection(self):
        from app.layouts import Layout
        win, grid, first, second = self._navigation_window()
        spec = replace(Layout.standard(9).change((0, 1, 2, 2), "merge"), name="重点", id="right")
        refs = tuple(WallChannel(first.id, i, str(i)) for i in range(33, 39))
        plan = WallLayout("plan", "车间", "", refs, empty_slots=(1,), layout=spec)
        win.config.layouts = [spec]
        win.config.views = [plan]
        win.views.open(plan)
        win.views.navigate(refs[-1])
        self.assertEqual((grid.current_page, grid.selected_slot), (1, 0))
        self.assertEqual(grid.grid_choice, spec)
        self.assertFalse(win.views.dirty)
        extra = WallChannel(first.id, 45, "额外")
        win.views.navigate(extra)
        self.assertTrue(win.views.dirty)
        self.assertEqual(win.views.current.positions[7], extra)
        self.assertEqual(win.config.views, [plan])
        full = replace(plan, empty_slots=())
        win.views.dirty = False
        win.config.views = [full]
        win.views.open(full)
        with patch.object(win.views, "_placement", return_value=None):
            win.views.navigate(extra)
        self.assertEqual(win.views.current, full)
        self.assertFalse(win.views.dirty)
        with patch.object(win.views, "_placement", return_value="page"):
            win.views.navigate(extra)
        self.assertEqual((grid.current_page, grid.selected_slot), (1, 0))
        self.assertEqual(win.views.current.positions, (*refs, extra))
        self.assertEqual(win.config.views, [full])
        win.views.navigate(refs[0], "current")
        self.assertEqual(win.views.current.positions[0], extra)
        self.assertEqual(win.views.current.positions[6], refs[0])
        self.assertEqual(win.config.views, [full])

    def test_navigation_tree_link_and_interaction_preferences(self):
        win, grid, first, second = self._navigation_window(channel_double_click="zoom",
                                                          highlight_seconds=0, locate_auto_page=False)
        win.device_manager.connect_device(second)
        self._wait_until(lambda: (second.id, 33) in win._channel_items)
        other = win._channel_items[second.id, 33].parent()
        other.setExpanded(True)
        QTest.mouseClick(grid.slots[4].surface, Qt.MouseButton.LeftButton)
        self.assertEqual(win.device_tree.currentItem(), win._channel_items[first.id, 37])
        self.assertTrue(other.isExpanded())
        win.config.sync_channel_tree = False
        QTest.mouseClick(grid.slots[3].surface, Qt.MouseButton.LeftButton)
        self.assertEqual(win.device_tree.currentItem(), win._channel_items[first.id, 37])
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No):
            win.views.navigate(WallChannel(first.id, 44, "12"))
        self.assertEqual(grid.current_page, 0)
        self.assertFalse(grid.is_zoomed)
        win.views.navigate(WallChannel(first.id, 33, "1"))
        self.assertTrue(grid.is_zoomed)
        self.assertFalse(grid.slots[0].located)
        win.views.navigate(WallChannel(first.id, 35, "3"), "locate")
        self.assertFalse(grid.is_zoomed)
        self.assertEqual(grid.selected_slot, 2)

    def test_navigation_offline_and_menu_actions(self):
        from PySide6.QtWidgets import QMenu

        win, grid, first, second = self._navigation_window()
        offline = WallChannel(second.id, 33, "离线通道")
        ref = WallChannel(first.id, 35, "前门")
        plan = WallLayout("plan", "测试", "", (ref, offline), 4, empty_slots=(1,))
        win.config.views = [plan]
        win.views.open(plan)
        self._wait_until(lambda: grid.slots[0].assignment and grid.slots[2].assignment)
        win.device_manager.disconnect_device(second.id)
        win.views.navigate(offline)
        self.assertEqual(grid.selected_slot, 2)
        self.assertIsNone(grid.selected_assignment())
        self.assertTrue(grid.slots[2].located)
        self.assertIn("离线", win.statusBar().currentMessage())
        self.assertFalse(win.views.dirty)
        menu = QMenu(win)
        win.views.navigation_menu(menu, WallChannel(first.id, 37, "后门"))
        actions = {a.text(): a for a in menu.actions()}
        actions["在空闲窗口播放"].trigger()
        self.assertEqual(grid.selected_slot, 1)
        self.assertEqual(win.views.current.positions[2], offline)
        self._wait_until(lambda: grid.selected_assignment() is not None)
        actions["单画面查看"].trigger()
        self.assertTrue(grid.is_zoomed)
        self.assertEqual(win.config.views[0].positions, (ref, None, offline))

    def test_navigation_sorted_channels_and_disabled_priority(self):
        win, grid, first, _ = self._navigation_window(locate_priority=False)
        first.channel_order = (48, 47, 46, 45, 44, 43, 42, 41, 40, 39, 38, 33)
        win._refresh_preview(reset_page=True)
        self._wait_until(lambda: all(slot.assignment for slot in grid.slots))
        with patch.object(grid, "play_in_slot", wraps=grid.play_in_slot) as start:
            win.views.navigate(WallChannel(first.id, 33, "A"))
            self.assertEqual((grid.current_page, grid.selected_slot), (1, 2))
            self._wait_until(lambda: grid.selected_assignment() is not None)
            self.assertEqual(grid.selected_assignment().channel_no, 33)
            self.assertEqual(start.call_args_list[0].args[0], 0)

    def test_navigation_config_roundtrip(self):
        import json
        with tempfile.TemporaryDirectory() as tmp:
            store = ConfigStore(Path(tmp))
            cfg = store._decode_config(b"{}")
            self.assertEqual((cfg.channel_double_click, cfg.highlight_seconds, cfg.missing_channel),
                             ("locate", 3, "empty"))
            cfg = replace(cfg, highlight_seconds=7, locate_auto_page=False, locate_priority=False,
                          sync_channel_tree=False, missing_channel="page")
            dialog = SecurityDialog(cfg)
            self.addCleanup(dialog.close)
            dialog.channel_action.setCurrentIndex(1)
            dialog._save()
            data = store._encode_config(cfg, include_local_paths=False)
            loaded = store._decode_config(data)
            self.assertEqual((loaded.channel_double_click, loaded.highlight_seconds, loaded.missing_channel),
                             ("zoom", 7, "page"))
            self.assertFalse(loaded.locate_auto_page or loaded.locate_priority or loaded.sync_channel_tree)
            for field, value in (("highlight_seconds", 16), ("channel_double_click", "invalid"),
                                 ("sync_channel_tree", 0), ("missing_channel", "overwrite")):
                with self.assertRaises(ValueError):
                    store._decode_config(json.dumps({field: value}).encode())

    def test_layout_editor_drag_merge_split_and_history(self):
        from app.ui.layout_editor import LayoutEditor

        editor = LayoutEditor(None, [])
        self.addCleanup(editor.close)
        editor.show()
        QApplication.processEvents()
        canvas = editor.canvas
        left = Qt.MouseButton.LeftButton
        QTest.mousePress(canvas, left, pos=QPoint(12, 12))
        QTest.mouseRelease(canvas, left, pos=canvas.rect().center())
        editor.buttons["merge"].click()
        self.assertEqual(len(canvas.spec.cells), 6)
        self.assertEqual(canvas.spec.cells[0], (0, 0, 2, 2))
        QTest.mouseClick(canvas, left, pos=QPoint(12, 12))
        editor.buttons["focus"].click()
        self.assertEqual(canvas.spec.focus, (0,))
        QTest.mouseClick(canvas, left, pos=QPoint(12, 12))
        editor.buttons["split"].click()
        self.assertEqual(len(canvas.spec.cells), 9)
        editor.apply("undo")
        self.assertEqual(len(canvas.spec.cells), 6)
        editor.apply("redo")
        self.assertEqual(len(canvas.spec.cells), 9)
        editor.apply("undo")
        with self.assertRaises(ValueError):
            canvas.spec.change((0, 1, 2, 2), "merge")
        editor.name.setText("门卫")
        editor.save()
        self.assertTrue(editor.result_spec.id)

    def test_layout_migration_and_standalone_template(self):
        import json
        from app.layouts import Layout

        spec = replace(Layout.standard(9).change((0, 1, 2, 2), "merge"), id="shape", name="右上重点")
        dev = DeviceConfig(name="test", host="a", password="secret-device-password")
        view = WallLayout("v", "view", "", (WallChannel(dev.id, 33, "sensitive-label"),), layout=spec)
        wall = replace(view, id="w", name="wall", password_hash=hash_password("test-password"))
        cfg = AppConfig(devices=[dev], layouts=[spec], default_layout=spec.id, hd_limit=1,
                        views=[view, wall])
        with tempfile.TemporaryDirectory() as tmp:
            store = ConfigStore(Path(tmp))
            path = Path(tmp) / "a.qrlayout"
            path.write_bytes(spec.export_bytes())
            imported = Layout.read(path)
            self.assertNotEqual(spec.id, imported.id)
            self.assertEqual(imported.geometry(), spec.geometry())
            self.assertEqual(set(json.loads(path.read_bytes())), {"format", "name", "side", "cells", "focus"})
            path.write_bytes(wall.template_bytes())
            detached = WallLayout.read_template(path, {dev.id})
            self.assertEqual(detached.layout.geometry(), spec.geometry())
            self.assertEqual(detached.layout.id, "")
            self.assertNotIn(b"sensitive-label", path.read_bytes())
            backup = Path(tmp) / "layout.qrconfig"
            store.export_portable(backup, cfg, "test-password")
            restored = store.read_portable(backup, "test-password")
            self.assertEqual(restored.default_grid, spec)
            self.assertIs(restored.views[0].layout, restored.layouts[0])
            self.assertIs(restored.views[1].layout, restored.layouts[0])
            self.assertEqual(restored.hd_limit, 1)
            raw = json.loads(store._encode_config(cfg, include_local_paths=False))
            for bad in ([-1, 0, 1, 1], [0, 0, 9, 9], [0, 1, 2, 2], [0, 0, True, 1]):
                raw["layouts"][0]["cells"][0] = bad
                with self.assertRaises(ValueError):
                    store._decode_config(json.dumps(raw).encode())
            raw["layouts"] = []
            raw["default_layout"] = ""
            with self.assertRaises(ValueError):
                store._decode_config(json.dumps(raw).encode())

    def test_layout_page_updates_shared_references(self):
        from app.layouts import Layout
        from app.ui.layout_editor import LayoutEditor

        spec = replace(Layout.standard(9), id="shape", name="监控")
        refs = tuple(WallChannel("a", i, str(i)) for i in range(9))
        view = WallLayout("v", "view", "", refs, layout=spec)
        wall = replace(view, id="w", name="wall", password_hash=hash_password("password"))
        cfg = AppConfig(layouts=[spec], views=[view, wall], default_layout=spec.id)
        dialog = SecurityDialog(cfg)
        self.addCleanup(dialog.close)
        page = dialog.layout_page
        self.assertEqual(len(page.references(spec)), 3)
        with patch.object(QMessageBox, "information") as notice:
            page.action("delete")
            notice.assert_called_once()
        merged = spec.change((0, 0, 2, 2), "merge")

        def accept(editor):
            editor.result_spec = merged
            return 1

        with patch.object(LayoutEditor, "exec", accept), patch.object(
                QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            page.action("edit")
        self.assertEqual(dialog.grid_choice.currentData(), merged)
        self.assertEqual(cfg.views[0], view)
        for changed in dialog._collections["views"]:
            self.assertEqual(changed.layout, merged)
            self.assertEqual(changed.page_count, 2)
            self.assertCountEqual(changed.channels, refs)
            self.assertEqual(changed.channels[:3], (refs[0], refs[2], refs[5]))

    def test_layout_live_grid_priority_and_paging(self):
        from app.layouts import Layout

        spec = Layout.standard(16).change((0, 0, 2, 2), "merge").change((0, 2, 2, 2), "merge")
        spec = replace(spec, name="双重点", id="layout", focus=(1,))
        sdk = SimulatedSDK()
        cfg = AppConfig(stream_type=AUTO_STREAM, auto_stream_grid=9, layouts=[spec], default_layout=spec.id, hd_limit=1, auto_connect_on_start=False)
        win = MainWindow(sdk, Mock(spec=ConfigStore), cfg)
        self.addCleanup(win.close)
        win.show()
        grid = win.video_grid
        self.assertEqual(win.grid_combo.currentData(), spec)
        self.assertEqual(len(grid.slots), 10)
        self.assertEqual(grid.priority_slots, (1,))
        grid.set_playlist_and_play([("a", "a", 1, i, str(i)) for i in range(11)])
        self._wait_until(lambda: len(sdk.live) == 10 and all(s.assignment for s in grid.slots))
        self.assertEqual([s.assignment.stream_type for s in grid.slots], [1, 0] + [1]*8)
        grid.set_default_stream(1)
        self.assertEqual(grid._stream_for(1), 1)
        grid.toggle_zoom(3)
        self.assertEqual(grid._stream_for(3), 0)
        grid.exit_zoom()
        grid.next_page()
        self._wait_until(lambda: len(sdk.live) == 1 and grid.slots[0].assignment is not None)
        self.assertEqual(grid.slots[0].assignment.channel_no, 10)
        grid.configure_streams(replace(cfg, auto_hd=False), win.device_manager)
        self.assertEqual(grid.priority_slots, ())
        win.views.choose(win.views.combo.findData("new"))
        self.assertEqual(grid.grid_choice, spec)
        self.assertEqual(win.views.snapshot().layout, spec)
        win._on_grid_changed(25)
        self.addCleanup(setattr, win.views, "dirty", False)
        self.assertEqual(grid.grid_size, 25)
        self.assertEqual(grid.grid_layout.getItemPosition(24), (4, 4, 1, 1))

    def test_layout_same_count_live_switch_and_view_paging(self):
        from app.layouts import Layout

        dev = DeviceConfig(name="NVR", host="a")
        right = replace(Layout.standard(9).change((0, 1, 2, 2), "merge"), id="right", name="右上")
        left = replace(Layout.standard(9).change((1, 0, 2, 2), "merge"), id="left", name="左下")
        refs = tuple(WallChannel(dev.id, k, str(k)) for k in range(33, 42))
        view = WallLayout("v", "大厅", "", refs, layout=right)
        cfg = AppConfig(devices=[dev], layouts=[right, left], views=[view],
                        auto_connect_on_start=False)
        sdk = SimulatedSDK()
        win = MainWindow(sdk, Mock(spec=ConfigStore), cfg)
        self.addCleanup(win.close)
        self.addCleanup(setattr, win.views, "dirty", False)
        win.show()
        win.views.open(view)
        grid = win.video_grid
        self._wait_until(lambda: all(slot.assignment for slot in grid.slots[:6]))
        self.assertEqual(grid.grid_layout.getItemPosition(1), (0, 1, 2, 2))
        win._on_grid_changed(left)
        self.assertEqual(grid.grid_layout.getItemPosition(3), (1, 0, 2, 2))
        with patch.object(ViewEditor, "exec", lambda e: (e._save(), e.result())[1]):
            self.assertTrue(win.views.save())
        self.assertEqual(cfg.views[0].layout, left)
        grid.next_page()
        self._wait_until(lambda: [slot.assignment.channel_no for slot in grid.slots if slot.assignment] == [39, 40, 41], timeout=6)
        win.close()
        self.assertFalse(sdk.live)

    def test_layout_save_prompt_chinese(self):
        win = MainWindow(SimulatedSDK(), Mock(spec=ConfigStore), AppConfig(auto_connect_on_start=False))
        self.addCleanup(win.close)
        self.addCleanup(setattr, win.views, "dirty", False)
        win.views.dirty = True
        labels = []
        def cancel():
            prompt = QApplication.activeModalWidget()
            labels.extend(b.text() for b in prompt.buttons())
            prompt.reject()
        QTimer.singleShot(0, cancel)
        self.assertFalse(win.views.can_leave())
        self.assertCountEqual(labels, ["保存", "不保存", "取消"])
        self.assertTrue(win.views.dirty)

    def test_upgrade_layouts_and_migration(self):
        import json
        from dataclasses import asdict
        from app.ui.video_grid import grid_cells

        for size, side in ((6, 3), (8, 4), (36, 6)):
            cells = grid_cells(size)
            self.assertEqual(len(cells), size)
            self.assertEqual(cells[0][2:], (side-1, side-1) if size < 9 else (1, 1))
            points = [(i, j) for r, c, h, w in cells for i in range(r, r+h) for j in range(c, c+w)]
            self.assertCountEqual(points, [(i, j) for i in range(side) for j in range(side)])
        dev = DeviceConfig(name="A", host="a")
        ref = WallChannel(dev.id, 33, "门口")
        view = WallLayout("plan", "值班", "", (ref,), 32, empty_slots=(0,))
        groups = [replace(view, id=k, name=k) for k in ("a", "b")]
        cfg = AppConfig(devices=[dev], grid_size=32, auto_stream_grid=32, views=[view],
                        favorites=groups, startup_view="plan")
        with tempfile.TemporaryDirectory() as tmp:
            store = ConfigStore(Path(tmp))
            raw = asdict(cfg)
            loaded = store._decode_config(json.dumps(raw).encode())
            self.assertEqual((loaded.grid_size, loaded.auto_stream_grid, loaded.views[0].grid_size), (36,)*3)
            self.assertEqual(loaded.collection("favorites").channels, (ref,))
            self.assertEqual(loaded.collection("plan").positions[1], ref)
            self.assertEqual(loaded.startup_connect_mode(), "plan")
            self.assertEqual(len(loaded.views), 1)
            path = Path(tmp) / "old.qrwall"
            path.write_bytes(view.template_bytes())
            self.assertEqual(WallLayout.read_template(path, {dev.id}).grid_size, 36)
            raw["devices"] = []
            with self.assertRaises(ValueError):
                store._decode_config(json.dumps(raw).encode())

    def test_upgrade_custom_view_and_favorites(self):
        dev = DeviceConfig(name="A", host="a")
        win = MainWindow(SimulatedSDK(), Mock(spec=ConfigStore), AppConfig(
            devices=[dev], grid_size=6, auto_connect_on_start=False))
        self.addCleanup(win.close)
        views = win.views
        self.addCleanup(setattr, views, "dirty", False)
        win.show()
        views.choose(views.combo.findData("new"))
        ref = WallChannel(dev.id, 33, "门口")
        views.edit(0, "put", ref)
        views.edit(2, "swap", 0)
        self.assertEqual(views.positions(), [None, None, ref])
        self.assertEqual(win.video_grid._stream_for(0), 0)
        self.assertEqual(win.video_grid._stream_for(2), 0)
        with patch.object(ViewEditor, "exec", lambda d: (d._save(), d.result())[1]):
            self.assertTrue(views.save())
        self.assertEqual(win.config.views[0].positions[2].channel_no, 33)
        self.assertFalse(win.config.views[0].password_hash)
        slot = win.video_grid.slots[2]
        self._wait_until(lambda: slot.assignment is not None)
        surface = slot.surface
        for mode, ratio in (("original", 16/9), ("4:3", 4/3)):
            surface.fit_video(mode)
            QApplication.processEvents()
            self.assertAlmostEqual(surface.width(), surface.height() * ratio, delta=2)
            self.assertEqual(surface.windowHandle().size(), surface.size())
        surface.fit_video("stretch")
        QApplication.processEvents()
        self.assertEqual(surface.size(), slot.stage.size())
        for _ in range(2):
            views.edit(2, "favorite", "default")
        self.assertEqual(len(win.config.collection("favorites").channels), 1)
        self.assertEqual(len(win.config.views), 1)

    def test_upgrade_cross_recorder_playback(self):
        devices = [DeviceConfig(name=host, host=host) for host in ("a", "b")]
        first, second = devices
        sdk = SimulatedSDK()
        login = sdk.login
        sdk.login = lambda host, *args: replace(login(host, *args), user_id=1 if host == "a" else 2)
        win = MainWindow(sdk, Mock(spec=ConfigStore), AppConfig(devices=devices, auto_connect_on_start=False))
        self.addCleanup(win.close)
        win.show()
        manager = win.device_manager
        manager.connect_all(devices)
        self._wait_until(lambda: all(manager.get_session(d.id).status == "online" for d in devices))
        win._switch_tab(1, camera=(first.id, None))
        panel = win.playback_panel
        panel.select_cameras(((first.id, 33), (second.id, 33)))
        ready = lambda: len(panel._streams) == 2 and all(t.handle >= 0 for t in panel._streams)
        self._wait_until(ready)
        self.assertCountEqual([r.camera for r in panel._streams.values()], [(first.id, 1, 33), (second.id, 2, 33)])
        target = panel._active_play_start + timedelta(minutes=5)
        panel._on_timeline_seek(target)
        self._wait_until(lambda: len(sdk.seeks) == 2)
        self.assertEqual(sdk.seeks, [target, target])
        other = panel._secondary_tiles[0].handle
        manager.disconnect_device(first.id)
        self._wait_until(lambda: panel._primary_tile.handle < 0)
        self.assertEqual(panel._secondary_tiles[0].handle, other)
        dialogs = []
        with patch.object(ExportDialog, "exec", lambda d: dialogs.append(d)):
            panel._on_export_clicked()
        self.assertFalse(dialogs[0].channel_checks[0].isChecked())
        self.assertTrue(dialogs[0].channel_checks[1].isChecked())
        manager.connect_device(first)
        self._wait_until(ready)
        self.assertEqual(panel._secondary_tiles[0].handle, other)

    def test_upgrade_picker_and_clock_drift(self):
        from app.ui.channel_picker import ChannelPicker

        a, b = (DeviceConfig(name=host, host=host) for host in ("a", "b"))
        sdk = SimulatedSDK()
        sdk.get_device_time = Mock(side_effect=lambda user: datetime.now() + timedelta(seconds=60))
        sdk.set_device_time = Mock()
        win = MainWindow(sdk, Mock(spec=ConfigStore), AppConfig(devices=[a, b], auto_connect_on_start=False))
        self.addCleanup(win.close)
        win.show()
        manager = win.device_manager
        keys = ((a.id, 33), (b.id, 33))
        picker = ChannelPicker([a, b], manager, win, limit=9, selected=keys, candidates=keys)
        picker.connect_selected()
        self._wait_until(lambda: len(picker.selected()) == 2)
        picker.list.item(0).setCheckState(Qt.CheckState.Unchecked)
        picker.device.setCurrentIndex(1)
        picker.refresh()
        self.assertEqual([(c.device_id, c.channel_no) for c in picker.selected()], [keys[1]])
        picker.deleteLater()
        win._switch_tab(1, camera=(a.id, None))
        panel = win.playback_panel
        panel.select_cameras(keys)
        self._wait_until(lambda: len(panel._clock_alerts) == 2)
        sdk.set_device_time.assert_not_called()
        self._wait_until(lambda: len(panel._streams) == 2 and all(t.handle >= 0 for t in panel._streams))
        panel._osd_timer.stop()
        primary, secondary = panel._play_handle, panel._secondary_tiles[0].handle
        reference = panel._active_play_start + timedelta(minutes=2)
        sdk.playback_osd_time = lambda h: reference if h == primary else reference - timedelta(seconds=12)
        sdk.playback_seek_time = Mock()
        for _ in range(6):
            panel._poll_osd_time()
            self._wait_until(lambda: not panel._poll_pending)
        sdk.playback_seek_time.assert_called_once_with(secondary, reference)
        panel._on_pause_clicked()
        self._wait_until(lambda: panel._is_paused)
        from app.hcnetsdk import NET_DVR_PLAYFAST, NET_DVR_PLAYNORMAL
        sdk.playback_control = Mock()
        for speed in (16, 32, 2):
            sdk.playback_control.reset_mock()
            panel._set_speed(speed)
            self._wait_until(lambda: panel._speed == speed)
            for handle in (primary, secondary):
                commands = [call.args[1] for call in sdk.playback_control.call_args_list if call.args[0] == handle]
                self.assertEqual(commands, [NET_DVR_PLAYNORMAL] + [NET_DVR_PLAYFAST] * (speed.bit_length() - 1))

    def test_upgrade_cross_recorder_download(self):
        sdk = Mock()
        sdk.get_download_pos.return_value = 100
        start = datetime.now()
        end = start + timedelta(minutes=5)
        with tempfile.TemporaryDirectory() as tmp:
            dialog = ExportDialog(sdk, 1, 0, "A", start, end, Path(tmp), additional_channels=((1, "B"),),
                                  sources={0: ("a", 1, 33, "NVR"), 1: ("b", 2, 33, "NVR")})
            self.addCleanup(dialog.deleteLater)
            dialog.center = Mock()
            dialog.center.manager.get_session.side_effect = lambda k: Mock(status="online", user_id=3 if k=="a" else 2)
            dialog._start_export()
            jobs = dialog.center.submit.call_args.args[3]
            self.assertNotEqual(jobs[0].parent, jobs[1].parent)
            for key, path in jobs.items():
                dialog._download(key, start, end, path)
            self.assertEqual([c.args[:2] for c in sdk.start_download_by_time.call_args_list], [(3, 33), (2, 33)])
            dialog._lost[0].set()
            with self.assertRaises(RuntimeError):
                dialog._download(0, start, end, jobs[0])
            dialog._download(1, start, end, jobs[1])

    def test_ui_smoke(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = ConfigStore(Path(tmp))
            cfg = store.load()
            cfg.devices.append(
                DeviceConfig(name="测试NVR", host="127.0.0.1", port=8000, username="admin", password="123", enabled=False)
            )
            sdk = HikSDK()
            sdk.init()
            try:
                win = MainWindow(sdk, store, cfg)
                win.video_grid.set_grid_size(1)
                win.video_grid.set_grid_size(16)
                win.video_grid.set_grid_size(4)
                win.video_grid.toggle_zoom(0)
                win.video_grid.toggle_zoom(0)

                win._switch_tab(1)
                win.playback_panel._populate_segments(
                    [
                        RecordSegment(
                            file_name="ch01_001",
                            start_time=datetime(2026, 12, 8, 9, 0, 0),
                            stop_time=datetime(2026, 12, 8, 9, 30, 0),
                            file_size=128 * 1024 * 1024,
                            file_type=0,
                            locked=False,
                        )
                    ]
                )
                self.assertEqual(win.playback_panel.seg_table.rowCount(), 0)
                win.playback_panel.details_btn.setChecked(True)
                self.assertEqual(win.playback_panel.seg_table.rowCount(), 1)

                dlg = DeviceDialog(win.device_manager, cfg.devices[0], win)
                built = dlg.build_config()
                self.assertEqual(built.host, "127.0.0.1")
                dlg.close()
                win.close()
            finally:
                sdk.cleanup()


if __name__ == "__main__":
    unittest.main()
