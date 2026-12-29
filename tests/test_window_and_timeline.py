import json
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from PySide6.QtCore import QEvent, QObject, QPoint, QPointF, QRect, QSettings, Qt, QTimer
from PySide6.QtGui import QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from app.app_info import release_info
from app.config import AppConfig, ConfigStore, _PREFERENCE_FLAGS
from app.ui.export_dialog import ExportDialog
from app.ui.main_window import MainWindow
from app.ui.playback_panel import PlaybackTile
from app.ui.timeline import TimelineWidget
from app.ui.video_grid import SlotAssignment, VideoSlotWidget
from app.ui.window_state import WindowState
from test_client import SimulatedSDK, simulate_remux


class LocalSettingsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_flags_have_consistent_defaults_and_portable_roundtrip(self):
        store = ConfigStore(self.root)
        defaults = store._decode_config(b"{}")
        changed = {key: not getattr(AppConfig, key) for key in _PREFERENCE_FLAGS}
        for name in changed:
            self.assertEqual(getattr(defaults, name), getattr(AppConfig, name))
            with self.assertRaises(ValueError):
                store._decode_config(json.dumps({name: "false"}).encode())
        config = AppConfig(**changed, hardware_decode=True, export_dir="private")
        for local in (True, False):
            payload = store._encode_config(config, include_local_paths=local)
            restored = store._decode_config(payload)
            self.assertEqual({key: getattr(restored, key) for key in changed}, changed)
            self.assertEqual(restored.hardware_decode, local)
            self.assertEqual("export_dir" in json.loads(payload), local)

    def test_invalid_flag_never_replaces_local_config(self):
        store = ConfigStore(self.root)
        store.config_path.write_bytes(b"previous")
        with patch("app.config._dpapi") as protect, self.assertRaisesRegex(OSError, "debug_mode"):
            store.save(AppConfig(debug_mode=1))
        protect.assert_not_called()
        self.assertEqual(store.config_path.read_bytes(), b"previous")

    def test_release_metadata_validated_before_packaging(self):
        path = self.root / "app_info.json"
        path.write_text(json.dumps(dict(title=" Replay ", version="1.2.3")), encoding="utf-8-sig")
        self.assertEqual(release_info(path), ("Replay", "1.2.3", (1, 2, 3, 0)))
        for title, version in ((" ", "1"), ("a", 1), ("a", "1.65536"), ("a", "1.2.3.4.5"), ("a", "1.x")):
            path.write_text(json.dumps(dict(title=title, version=version)))
            with self.assertRaises(ValueError):
                release_info(path)


class WorkspaceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.day = datetime(2026, 12, 22)

    def window(self):
        win = MainWindow(SimulatedSDK(), ConfigStore(self.root), AppConfig(grid_size=4, auto_connect_on_start=False))
        self.addCleanup(lambda: win.close() if not win._closing else None)
        win.show()
        QTest.qWait(30)
        return win

    def timeline(self):
        line = TimelineWidget()
        self.addCleanup(line.close)
        line.resize(1001, 64)
        line.set_data(self.day.date(), [])
        line.show()
        return line

    def test_video_repaint_does_not_cover_native_frames(self):
        class PaintCounter(QObject):
            count = 0

            def eventFilter(self, watched, event):
                if event.type() == QEvent.Type.Paint:
                    self.count += 1
                return False

        live = VideoSlotWidget(0)
        live.set_playing(SlotAssignment("dev", "NVR", 1, 33, "入口"))
        playback = PlaybackTile()
        playback.caption.setText("通道 33")
        playback.stage.setCurrentWidget(playback.surface)
        for tile, header in ((live, live.close_btn), (playback, playback.caption)):
            with self.subTest(tile=type(tile).__name__):
                self.addCleanup(tile.close)
                tile.resize(520, 320)
                tile.show()
                surface = tile.surface
                hwnd = surface.decoder_hwnd()
                QTest.qWait(40)
                paints = PaintCounter(surface)
                surface.installEventFilter(paints)
                for target in (surface, header, surface):
                    QTest.mouseMove(target)
                    tile.repaint()
                    surface.update()
                    QApplication.processEvents()
                self.assertEqual(paints.count, 0)
                self.assertTrue(header.updatesEnabled())
                self.assertTrue(surface.isVisible())
                self.assertEqual(surface.decoder_hwnd(), hwnd)
                tile.close()

    def test_zoom_anchor_high_resolution_wheel_and_day_limits(self):
        line = self.timeline()
        requested = []
        line.seek_requested.connect(requested.append)
        point = QPointF(250, 20)
        expected = line._time_at_x(250)
        for span in (86400, 43200):
            event = QWheelEvent(point, point, QPoint(), QPoint(0, 60), Qt.MouseButton.NoButton,
                                Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.ScrollUpdate, False)
            QApplication.sendEvent(line, event)
            self.assertEqual(line.span, span)
        self.assertEqual(line._time_at_x(250), expected)
        line.zoom(100, 250)
        self.assertEqual(line.span, 30)
        self.assertLessEqual(abs((line._time_at_x(250) - expected).total_seconds()), 1)
        line.pan(-10000)
        self.assertEqual(line._time_at_x(-20), self.day)
        line.pan(10000)
        self.assertEqual(line._time_at_x(1001), self.day + timedelta(seconds=86399))
        self.assertFalse(requested)

    def test_scrub_emits_once_and_keyboard_nudges(self):
        line = self.timeline()
        target = self.day + timedelta(hours=8)
        line.set_cursor_time(target)
        line.zoom(99)
        self.assertEqual(line._time_at_x(500), target)
        requested = []
        line.seek_requested.connect(requested.append)
        QTest.mousePress(line, Qt.MouseButton.LeftButton, pos=QPoint(100, 25))
        QTest.mouseMove(line, QPoint(400, 25))
        self.assertFalse(requested)
        QTest.mouseRelease(line, Qt.MouseButton.LeftButton, pos=QPoint(600, 25))
        QTest.keyClick(line, Qt.Key.Key_Left)
        QTest.keyClick(line, Qt.Key.Key_Right, Qt.KeyboardModifier.ShiftModifier)
        self.assertEqual(requested, [target + timedelta(seconds=n) for n in (3, -1, 10)])

    def test_coverage_refresh_preserves_view_but_day_change_resets(self):
        line = self.timeline()
        line.zoom(5)
        line.pan(1)
        position = line.level, line.offset
        before = line._background_pixmap()
        line.set_data(self.day.date(), [], [(self.day, self.day + timedelta(days=1), True)])
        self.assertEqual((line.level, line.offset), position)
        self.assertIsNot(before, line._background_pixmap())
        image = line._background_pixmap().toImage()
        self.assertEqual(image.pixelColor(50, round(24 * image.devicePixelRatio())).name(), "#2476ed")
        line.set_data((self.day + timedelta(days=1)).date(), [])
        self.assertEqual((line.span, line.offset), (86400, 0))

    def test_layout_restored_after_fullscreen_and_maximize(self):
        win = self.window()
        # Exercise an exact round trip within the current work area, leaving
        # room for the native frame and title bar on small Windows runners.
        available = win.screen().availableGeometry()
        win.resize(min(1270, available.width() - 32), min(750, available.height() - 64))
        win.main_split.setSizes([345, 900])
        win._switch_tab(1)
        panel = win.playback_panel
        panel.details_btn.setChecked(True)
        QTest.qWait(40)
        panel.details_splitter.setSizes([600, 360])
        QTest.qWait(30)
        previous = win.size(), win.side_panel.width(), panel.details_pane.width()
        win.showMaximized()
        QTest.qWait(40)
        win._toggle_fullscreen()
        QTest.qWait(30)
        win.close()
        other = self.window()
        self.assertTrue(other.isMaximized())
        other.showNormal()
        other._switch_tab(1)
        other.playback_panel.details_btn.setChecked(True)
        QTest.qWait(60)
        self.assertEqual((other.size(), other.side_panel.width(), other.playback_panel.details_pane.width()), previous)
        self.assertFalse((self.root / "config.dat").exists())

    def test_saved_window_larger_than_new_work_area(self):
        settings = QSettings(str(self.root / "tree.ini"), QSettings.Format.IniFormat)
        settings.setValue("window/width", 1270)
        settings.setValue("window/height", 750)
        # Check the requested client size before the window manager applies
        # its own decoration and minimum-size constraints.
        window = Mock()
        window.screen.return_value.availableGeometry.return_value = QRect(0, 0, 1024, 728)
        window.side_panel.minimumWidth.return_value = 280
        window.side_panel.maximumWidth.return_value = 600
        WindowState(settings).restore(window)
        window.resize.assert_called_once_with(1024, 728)

    def test_bad_window_sizes_clamped(self):
        settings = QSettings(str(self.root / "tree.ini"), QSettings.Format.IniFormat)
        for key, value in (("sidebar", "bad"), ("height", "999999"), ("width", "999999")):
            settings.setValue("window/" + key, value)
        settings.sync()
        win = self.window()
        self.assertLessEqual(win.width(), win.screen().availableGeometry().width())
        self.assertGreaterEqual(win.side_panel.width(), win.side_panel.minimumWidth())

    def job(self, win):
        session = win.device_manager.get_session("dev")
        session.status, session.user_id = "online", 1
        job = ExportDialog(win.sdk, 1, 33, "A", self.day, self.day + timedelta(minutes=2), self.root, win)
        job.center, job.device_id = win.playback_panel.exports, "dev"
        return job

    def test_native_minimize_restores_editable_draft_without_download(self):
        win = self.window()
        job = self.job(win)
        job.path_edit.setText("draft.mp4")
        QTimer.singleShot(20, job.showMinimized)
        QTimer.singleShot(1500, job, job.hide)
        job.exec()
        center = job.center
        self.assertTrue(center.contains(job))
        self.assertFalse(center.has_active_tasks())
        self.assertIsNone(QApplication.activeModalWidget())
        center._clear()
        win.download_button.click()
        QTest.qWait(30)
        self.assertTrue(job.isVisible() and not job.isMinimized())
        self.assertEqual(job.path_edit.text(), "draft.mp4")
        self.assertIsNone(job.future)
        job.reject()
        self.assertFalse(center.contains(job))

    def test_minimize_running_download_preserves_one_task(self):
        win = self.window()
        job = self.job(win)
        release = threading.Event()
        win._ask_close_action = lambda: "exit"
        self.addCleanup(release.set)
        def download(channel, start, end, path):
            release.wait(3)
            path.write_bytes(b"data")
        job._download = download
        with patch("app.ui.export_dialog.remux_to_mp4", side_effect=simulate_remux):
            QTimer.singleShot(0, job.export_button.click)
            QTimer.singleShot(50, job.background.click)
            QTimer.singleShot(1500, job, job.hide)
            job.exec()
            future = job.future
            self.assertTrue(job.isHidden() and job._running)
            self.assertFalse(job._cancel.is_set())
            win.download_button.click()
            self.assertIs(job.future, future)
            self.assertEqual(job.center.list.topLevelItemCount(), 1)
            self.assertTrue(job.isVisible())
            release.set()
            future.result(timeout=5)
            for _ in range(200):
                if not job._running:
                    break
                QTest.qWait(10)
            self.assertFalse(job._running)
            self.assertTrue(job.completed_ok, job.status.text())
            job.background.click()
            win.download_button.click()
            self.assertTrue(job.isVisible())
            self.assertEqual(job.output_path.read_bytes(), b"data")

    def test_access_timeout_hides_running_download_without_cancel(self):
        from app.security import hash_password
        win = self.window()
        win.config.manage_password = hash_password("temporary", iterations=10)
        win.access.configure(win.config, True)
        job = self.job(win)
        release = threading.Event()
        self.addCleanup(release.set)
        win._ask_close_action = lambda: "exit"

        def download(channel, start, end, path):
            release.wait(4)
            path.write_bytes(b"data")

        job._download = download
        with patch("app.ui.export_dialog.remux_to_mp4", side_effect=simulate_remux):
            QTimer.singleShot(0, job.export_button.click)
            QTimer.singleShot(60, win.access.lock)
            QTimer.singleShot(1500, job, job.hide)
            job.exec()
            self.assertTrue(job._running)
            self.assertFalse(win.can_export)
            self.assertFalse(job._cancel.is_set())
            job.center.show_tasks()
            job.center._details()
            job.center._cancel()
            self.assertTrue(job.center.isHidden() and job.isHidden())
            self.assertFalse(job._cancel.is_set())
            release.set()
            job.future.result(timeout=5)
            for _ in range(200):
                if not job._running:
                    break
                QTest.qWait(10)
            self.assertTrue(job.completed_ok, job.status.text())
            self.assertTrue(job.center.isHidden())
            self.assertEqual(job.output_path.read_bytes(), b"data")

    def test_close_or_escape_never_cancels_a_running_export(self):
        win = self.window()
        job = self.job(win)
        release = threading.Event()
        self.addCleanup(release.set)
        win._ask_close_action = lambda: "exit"

        def download(channel, start, end, path):
            release.wait(5)
            path.write_bytes(b"video")

        job._download = download
        with patch("app.ui.export_dialog.remux_to_mp4", side_effect=simulate_remux):
            job.show()
            job.activateWindow()
            QTest.qWait(50)
            job.export_button.click()
            future = job.future
            QTimer.singleShot(20, lambda: QApplication.activeModalWidget().escapeButton().click())
            QTest.keyClick(job, Qt.Key.Key_Escape)
            self.assertTrue(job.isVisible())
            self.assertFalse(job._cancel.is_set())
            QTimer.singleShot(20, lambda: QApplication.activeModalWidget().defaultButton().click())
            job.close()
            self.assertTrue(job.isHidden() and job._running)
            self.assertFalse(job._cancel.is_set())
            win.download_button.click()
            self.assertTrue(job.isVisible())
            self.assertIs(job.future, future)
            release.set()
            future.result(timeout=5)
            for _ in range(200):
                if not job._running:
                    break
                QTest.qWait(10)
            self.assertTrue(job.completed_ok, job.status.text())
            job.close()
            self.assertTrue(job.isHidden())

    def test_explicit_cancel_button_still_cancels_export(self):
        job = self.job(self.window())
        job._set_running(True)
        self.assertEqual(job.cancel_button.text(), "取消导出")
        job.cancel_button.click()
        self.assertTrue(job._cancel.is_set())
        job._set_running(False)
