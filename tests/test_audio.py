import ctypes as c
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, call

from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QPushButton

from app.audio_probe import AudioPort, PcmProbe, _hik_audio, _dahua_audio
from app.config import AppConfig, ConfigStore, DeviceConfig
from app.device_sdk import DeviceSDK
from app.ui.main_window import MainWindow
from test_client import SimulatedSDK


class AudioTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def wait(self, predicate):
        until = time.monotonic() + 5
        while not predicate() and time.monotonic() < until:
            QTest.qWait(15)
        self.assertTrue(predicate())

    def test_native_callbacks_are_bounded_and_tokens_retired(self):
        for dahua in (True, False):
            port = AudioPort(Mock(), 7, dahua=dahua)
            probe = PcmProbe()
            port.attach(probe)
            data = (c.c_short * 4)(0, 2, -78, 10)
            def deliver():
                if dahua:
                    _dahua_audio(7, data, 8, 120, 101, probe.token)
                else:
                    _hik_audio(7, data, 8, None, probe.token)
            deliver()
            data[2] = -90
            probe.push(data, 65538, 0)
            port.detach(probe)
            deliver()
            report = probe.report()
            self.assertEqual((report.packets, report.samples, report.peak, report.dropped), (1, 4, 78, 1))
            self.assertIn("未收到", probe.report().describe())

    def test_router_detaches_before_stop_and_rejects_stale_handle(self):
        backend = SimulatedSDK()
        port = Mock()
        backend.audio_port = Mock(return_value=port)
        backend.stop_playback = port.stop
        sdk = DeviceSDK(backend, None)
        self.addCleanup(sdk.cleanup)
        user = sdk.login("test", 8000, "", "").user_id
        handle = sdk.start_playback_by_time(user, 33, None, None, 1)
        probe = PcmProbe()
        sdk.begin_audio_probe(handle, probe)
        sdk.end_audio_probe(handle, PcmProbe())
        sdk.stop_playback(handle)
        sdk.end_audio_probe(handle, probe)
        self.assertEqual(port.method_calls, [call.attach(probe), call.detach(probe), call.stop(1)])
        with self.assertRaises(RuntimeError):
            sdk.begin_audio_probe(handle, probe)
        sdk.logout(user)

    def test_playback_missing_audio_only_updates_tooltip(self):
        sdk = SimulatedSDK()
        sdk.set_playback_sound = Mock()
        sdk.begin_audio_probe = Mock()
        sdk.end_audio_probe = Mock()
        dev = DeviceConfig(name="测试")
        with tempfile.TemporaryDirectory() as tmp:
            win = MainWindow(sdk, ConfigStore(Path(tmp)), AppConfig(devices=[dev], auto_connect_on_start=False))
            try:
                win.show()
                win._on_connect_all()
                self.wait(lambda: win.device_manager.get_session(dev.id).status == "online")
                win._switch_tab(1, camera=(dev.id, 35))
                panel = win.playback_panel
                self.wait(lambda: bool(panel._audio_channels()))
                handle = panel._play_handle
                panel._audio_timer.setInterval(120)
                panel.sound_btn.click()
                self.wait(lambda: "暂未检测到音频" in panel.sound_btn.toolTip())
                self.assertEqual(panel._listening, handle)
                self.wait(lambda: sdk.end_audio_probe.call_count == 1)
                panel.sound_btn.click()
                self.wait(lambda: panel._listening is None)
                panel._sound_hint = Mock()
                silent = (c.c_short * 4)()
                sdk.begin_audio_probe.side_effect = lambda h, probe: probe.push(silent, 8, 0)
                panel.sound_btn.click()
                self.wait(lambda: sdk.end_audio_probe.call_count == 2)
                panel._sound_hint.assert_not_called()
                panel.sound_btn.click()
                self.wait(lambda: panel._listening is None)
                sdk.begin_audio_probe.side_effect = RuntimeError("unsupported")
                panel.sound_btn.click()
                self.wait(lambda: sdk.begin_audio_probe.call_count == 3 and panel._audio_check is None)
                self.assertEqual(panel._listening, handle)
                panel._sound_hint.assert_not_called()
            finally:
                win.close()

    def test_playback_sound_follows_recorder_not_handle(self):
        sdk = SimulatedSDK()
        sdk.set_playback_sound = Mock()
        a, b = DeviceConfig(host="a"), DeviceConfig(host="b")
        cfg = AppConfig(devices=[a, b], auto_connect_on_start=False)
        win = MainWindow(sdk, Mock(spec=ConfigStore), cfg)
        self.addCleanup(win.close)
        win.show()
        win.device_manager.connect_all(cfg.devices)
        self.wait(lambda: all(win.device_manager.get_session(d.id).status == "online" for d in (a, b)))
        win._switch_tab(1, camera=(a.id, 35))
        panel = win.playback_panel
        self.wait(lambda: bool(panel._audio_channels()))
        panel.sound_btn.click()
        self.wait(lambda: panel._listening is not None)
        for dev, channel in ((a, 33), (b, 35), (a, 35)):
            old = panel._play_handle
            panel.select_channels(dev.id, (channel,))
            self.wait(lambda: panel._play_handle != old and panel._play_handle >= 0
                      and not panel._audio_pending)
            self.assertEqual(panel._listening, panel._play_handle if dev is a else None)
        panel.sound_btn.click()
        self.wait(lambda: panel._listening is None)
        self.assertFalse(panel._sound_devices)

    def test_playback_listening_is_single_and_follows_controls(self):
        sdk = SimulatedSDK()
        sdk.set_playback_sound = Mock()
        sdk.begin_audio_probe = Mock()
        sdk.end_audio_probe = Mock()
        dev = DeviceConfig(name="测试")
        with tempfile.TemporaryDirectory() as tmp:
            win = MainWindow(sdk, ConfigStore(Path(tmp)), AppConfig(devices=[dev], auto_connect_on_start=False))
            try:
                win.show()
                win._on_connect_all()
                self.wait(lambda: win.device_manager.get_session(dev.id).status == "online")
                win._switch_tab(1, camera=(dev.id, None))
                panel = win.playback_panel
                panel.select_channels(dev.id, (35, 33))
                self.wait(lambda: len(panel._audio_channels()) == 2)
                first, second = panel._audio_channels()
                sdk.set_playback_sound.assert_not_called()
                panel.sound_btn.click()
                self.wait(lambda: panel._listening == first)
                self.assertFalse(any(b.text() == "音频…" for b in win.findChildren(QPushButton)))
                panel._focus_tile(next(tile for tile in panel._secondary_tiles if tile.handle == second))
                self.wait(lambda: panel._listening == second)
                self.assertEqual(sdk.set_playback_sound.call_args_list,
                                 [call(first, True), call(first, False), call(second, True)])
                panel.pause_btn.click()
                self.wait(lambda: panel._is_paused and panel._listening is None)
                panel.pause_btn.click()
                self.wait(lambda: panel._listening == second)
                panel._set_speed(2)
                self.wait(lambda: panel._speed == 2 and panel._listening is None)
                panel._set_speed(1)
                self.wait(lambda: panel._listening == second)
                self.wait(panel._audio_timer.isActive)
                panel.stop_playback()
                self.wait(lambda: panel._listening is None)
                self.assertFalse(panel._audio_timer.isActive())
                self.assertEqual(sdk.begin_audio_probe.call_args_list, sdk.end_audio_probe.call_args_list)
                sdk.set_playback_sound.assert_called_with(second, False)
            finally:
                win.close()
