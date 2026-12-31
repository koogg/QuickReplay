import threading
import unittest
from datetime import timedelta
from unittest.mock import Mock, patch

from PySide6.QtCore import QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from app.config import AppConfig, DeviceConfig
from app.dahua_sdk import DahuaSDK
from app.device_manager import DeviceManager, _DeviceWatch
from app.hcnetsdk import ChannelInfo, LoginResult, RecordSegment
from app.ui.main_window import MainWindow
from test_client import SimulatedSDK


class ResilienceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def wait_for(self, condition):
        for _ in range(300):
            if condition():
                return
            QTest.qWait(10)
        self.fail("等待设备状态超时")

    def test_dahua_unsupported_status_uses_only_fresh_packets_and_manual_scan(self):
        sdk = DahuaSDK()
        sdk._dll = Mock()
        sdk._channel_names = Mock(return_value={})
        sdk._dll.CLIENT_QueryDevInfo.return_value = False
        sdk._dll.CLIENT_GetLastError.return_value = 0x8000004F
        sdk._dll.CLIENT_RealPlayEx.side_effect = [101, 102, 103, 104]
        login = LoginResult(7, "nvr", 0, 0, 4, 0, [
            ChannelInfo(i, f"C{i}", status_known=False) for i in range(4)])
        for i in range(4):
            handle = sdk.start_realplay(8 if i == 3 else 7, i, 0)
            activity = sdk._monitor.streams[handle]
            activity.last = (99, 0, 70, 99)[i]
        with patch("app.dahua_sdk.monotonic", return_value=100):
            for _ in range(3):
                login.channels = sdk.refresh_channels(7, login)
                self.assertEqual([c.status_known for c in login.channels], [True, False, False, False])
                self.assertTrue(login.channels[0].stream_confirmed)
            self.assertEqual(sdk._dll.CLIENT_QueryDevInfo.call_count, 4)
            sdk.stop_realplay(101)
            login.channels = sdk.refresh_channels(7, login)
            self.assertFalse(any(c.status_known for c in login.channels))
            sdk._monitor.streams[102].last = 99
            with patch.object(sdk, "_read_states", return_value=({0: 2, 1: 3, 2: 5, 3: 4}, "ok", None)) as read:
                login.channels = sdk.refresh_channels(7, login, force=True)
                read.assert_called_once()
            self.assertEqual([c.online for c in login.channels], [True, False, False])
            self.assertFalse(any(c.stream_confirmed for c in login.channels))
            self.assertNotIn(7, sdk._state_backoff)

    def test_stale_dahua_rows_expire_and_recover(self):
        sdk = DahuaSDK()
        sdk._dll = Mock()
        sdk._channel_names = Mock(return_value={})
        sdk._channel_states = Mock(return_value={0: 2, 1: 3})
        login = LoginResult(7, "nvr", 0, 0, 2, 0, [ChannelInfo(0, "A"), ChannelInfo(1, "B")])
        with patch("app.dahua_sdk.monotonic", return_value=10) as clock:
            login.channels = sdk.refresh_channels(7, login)
            sdk._channel_states.return_value = {}
            clock.return_value = 69
            login.channels = sdk.refresh_channels(7, login)
            self.assertEqual([(c.online, c.status_known) for c in login.channels], [(True, True), (False, True)])
            clock.return_value = 70
            login.channels = sdk.refresh_channels(7, login)
            self.assertTrue(all(c.online and not c.status_known for c in login.channels))
            sdk._channel_states.return_value = {0: 3, 1: 2}
            login.channels = sdk.refresh_channels(7, login)
            self.assertEqual([(c.online, c.status_known) for c in login.channels], [(False, True), (True, True)])
        sdk.logout(7)
        self.assertFalse(sdk._confirmed_at)

    def test_login_limit_and_visible_priority_without_reviving_disconnected(self):
        sdk = SimulatedSDK()
        gate = threading.Event()
        login = sdk.login
        def delayed(*args):
            gate.wait(3)
            return login(*args)
        sdk.login = delayed
        manager = DeviceManager(sdk)
        self.addCleanup(manager.shutdown)
        self.addCleanup(gate.set)
        manager.LOGIN_LIMIT = 1
        devices = [DeviceConfig(host=f"host{i}") for i in range(4)]
        manager.visible_devices = lambda: {devices[-1].id}
        manager.connect_all(devices)
        self.assertEqual(len(manager._logins), 1)
        manager.disconnect_device(devices[1].id)
        gate.set()
        self.wait_for(lambda: len(sdk.logins) == 3)
        self.assertEqual(sdk.logins, ["host0", "host3", "host2"])

    def test_shutdown_pumps_qt_and_retires_late_login_once(self):
        sdk = SimulatedSDK()
        sdk.logout = Mock()
        entered, release = threading.Event(), threading.Event()
        login = sdk.login
        def delayed(*args):
            entered.set()
            release.wait(3)
            return login(*args)
        sdk.login = delayed
        dev = DeviceConfig(host="slow")
        window = MainWindow(sdk, Mock(), AppConfig(devices=[dev], auto_connect_on_start=False))
        window.show()
        window.device_manager.connect_device(dev)
        self.assertTrue(entered.wait(2))
        QTimer.singleShot(450, release.set)
        self.assertTrue(window.close())
        self.assertTrue(release.is_set())
        sdk.logout.assert_called_once_with(1)

    def test_retries_stagger_and_credential_errors_still_stop(self):
        manager = DeviceManager(SimulatedSDK())
        self.addCleanup(manager.shutdown)
        messages = []
        manager.log_emitted.connect(lambda level, message: messages.append(message))
        dev = DeviceConfig(host="nvr")
        watch = _DeviceWatch(dev, 0)
        manager._watches[dev.id] = watch
        manager._watches["other"] = _DeviceWatch(DeviceConfig(host="other"), 0)
        session = manager.get_session(dev.id)
        with patch("app.device_manager.monotonic", return_value=10), patch(
                "app.device_manager.uniform", side_effect=[2.5, 6.5]):
            manager._retry(watch, session, OSError("offline"))
            self.assertEqual(watch.due, 12.5)
            manager._retry(watch, session, OSError("offline"))
            self.assertEqual(watch.due, 16.5)
            self.assertEqual(len(messages), 1)
            denied = RuntimeError("denied")
            denied.retryable = False
            manager._retry(watch, session, denied)
            self.assertIsNone(watch.due)
            self.assertIn("已暂停", messages[-1])

    def test_relogin_rechecks_empty_channel_without_restarting_healthy_playback(self):
        sdk = SimulatedSDK()
        a, b = devices = [DeviceConfig(name=host, host=host) for host in ("a", "b")]
        calls = []

        def find(user, channel, start, end):
            if start.date() == end.date():
                calls.append((user, channel))
            if channel == 35 and user == 1:
                return []
            return [RecordSegment("clip", start, end, 1, 0, False)]

        sdk.find_recordings = find
        window = MainWindow(sdk, Mock(), AppConfig(devices=devices, auto_connect_on_start=False))
        self.addCleanup(window.close)
        manager = window.device_manager
        manager.connect_all(devices)
        self.wait_for(lambda: all(manager.get_session(d.id).status == "online" for d in devices))
        window._switch_tab(1, camera=(a.id, None))
        panel = window.playback_panel
        panel.select_cameras(((a.id, 33), (b.id, 35)))
        other = panel._secondary_tiles[0]
        self.wait_for(lambda: other in panel._gap_tiles and panel._primary_tile.handle >= 0)
        master = panel._primary_tile.handle
        panel._osd_timer.stop()
        panel._is_paused, panel._speed = True, 2
        manager.get_session(b.id).user_id = 2
        panel.refresh_devices(devices)
        self.wait_for(lambda: other.handle >= 0 and panel._channel_ranges.get((b.id, 35)))
        self.assertEqual(calls.count((2, 35)), 1)
        self.assertEqual(calls.count((1, 33)), 1)
        self.assertEqual(panel._primary_tile.handle, master)
        self.assertEqual((panel._speed, panel._is_paused), (2, True))

    def test_connection_test_retries_only_pending_logout_and_reports_exhaustion(self):
        sdk = SimulatedSDK()
        manager = DeviceManager(sdk)
        self.addCleanup(manager.shutdown)
        sdk.retirement_pending = Mock(return_value=True)
        sdk.logout = Mock(side_effect=[OSError("busy"), None])
        with patch("app.device_manager.sleep") as pause:
            manager.test_connection("a", 8000, "", "")
            pause.assert_called_once_with(.15)
            sdk.logout = Mock(side_effect=OSError("busy"))
            with self.assertRaises(OSError):
                manager.test_connection("b", 8000, "", "")
            self.assertEqual(sdk.logout.call_count, 3)
            sdk.retirement_pending.return_value = False
            with self.assertRaises(OSError):
                manager.test_connection("c", 8000, "", "")
            self.assertEqual(sdk.logout.call_count, 4)

    def test_common_gap_rejoins_next_camera_without_losing_controls(self):
        sdk = SimulatedSDK()
        def find(user, channel, start, end):
            spans = [(8, 9), (11 if channel == 33 else 10, 12)]
            return [RecordSegment("clip", start.replace(hour=a), start.replace(hour=b), 1, 0, False)
                    for a, b in spans]
        sdk.find_recordings = find
        dev = DeviceConfig(host="nvr")
        window = MainWindow(sdk, Mock(), AppConfig(devices=[dev], auto_connect_on_start=False))
        self.addCleanup(window.close)
        window._on_connect_all()
        self.wait_for(lambda: window.device_manager.get_session(dev.id).status == "online")
        window._switch_tab(1, camera=(dev.id, None))
        panel = window.playback_panel
        panel.select_channels(dev.id, (33, 35))
        self.wait_for(lambda: len(panel._streams) == 2 and all(t.handle >= 0 for t in panel._streams)
                      and len(panel._day_by_channel) == 2)
        panel._osd_timer.stop()
        panel._is_paused, panel._speed = True, 2
        panel._set_play_time(panel._current_time.replace(hour=9) - timedelta(seconds=1))
        sdk.playback_progress = lambda _: 100
        panel._poll_osd_time()
        self.wait_for(lambda: panel._current_time and panel._current_time.hour == 10 and
                      panel._secondary_tiles[0].handle >= 0)
        self.assertEqual(panel._primary_tile.handle, -1)
        self.assertEqual((panel._speed, panel._is_paused), (2, True))
        panel.stop_by_user()
        panel._finish_playback_if_idle()
        self.assertFalse(panel._streams)
