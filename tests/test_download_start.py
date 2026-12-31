import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, call, patch

from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from app.config import AppConfig, ConfigStore, DeviceConfig
from app.dahua_sdk import DahuaSDK, DahuaSDKError
from app.device_sdk import DeviceSDK
from app.sdk_errors import DownloadError, SDKError
from app.export_queue import ExportQueue
from app.hcnetsdk import HikSDK, HikSDKError
from app.ui.export_dialog import ExportDialog, PlaybackRelease
from app.ui.main_window import MainWindow
from test_client import SimulatedSDK


class DownloadStartTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.start = datetime(2026, 12, 21, 2, 43, 3)
        self.end = self.start + timedelta(minutes=5)
        self.raw = self.root / "recording.mp4"

    def job(self, sdk):
        return ExportDialog(sdk, 1, 35, "NVR", self.start, self.end, self.root)

    def wait(self, condition):
        deadline = time.monotonic() + 5
        while not condition() and time.monotonic() < deadline:
            QTest.qWait(15)
        self.assertTrue(condition())

    def test_hik_and_dahua_native_start_errors_are_retried(self):
        for sdk in (DahuaSDK(), HikSDK()):
            sdk._dll = dll = Mock()
            if isinstance(sdk, HikSDK):
                sdk._require_dll = lambda: dll
                create = dll.NET_DVR_GetFileByTime_V40
                dll.NET_DVR_GetLastError.return_value = 10
                create.side_effect = [-1, -1, -1, 88]
            else:
                create = dll.CLIENT_DownloadByTimeEx
                dll.CLIENT_GetLastError.return_value = 0x80000409
                create.side_effect = [0, 0, 0, 88]
            sdk.get_download_pos = Mock(return_value=100)
            sdk.stop_download = Mock()
            job = self.job(sdk)
            job.device_id = "a"
            checks = []
            job.check_connection.connect(lambda *args: checks.append(args))
            with patch.object(job._cancel, "wait", return_value=False) as wait:
                job._download(35, self.start, self.end, self.raw)
            self.assertEqual(wait.call_args_list, [call(1), call(3), call(6)])
            self.assertEqual(checks, [("a", 1)] if isinstance(sdk, HikSDK) else [])
            self.assertEqual(create.call_count, 4)
            sdk.stop_download.assert_called_once_with(88)

    def test_adapter_classification_keeps_native_code_and_vendor_scope(self):
        for exception, code, expected in (
            (HikSDKError, 10, DownloadError.RECEIVE_TIMEOUT),
            (DahuaSDKError, 10, DownloadError.OTHER),
            (DahuaSDKError, 0x80000409, DownloadError.CHANNEL_BUSY),
            (DahuaSDKError, -2147482615, DownloadError.CHANNEL_BUSY),
            (HikSDKError, 1033, DownloadError.OTHER),
            (HikSDKError, 13, DownloadError.PERMISSION_DENIED),
            (DahuaSDKError, 25, DownloadError.PERMISSION_DENIED),
            (HikSDKError, 7, DownloadError.CONNECTION_FAILED),
            (DahuaSDKError, 107, DownloadError.CONNECTION_FAILED),
        ):
            with self.subTest(exception=exception, code=code):
                exc = exception("download", code)
                self.assertIsInstance(exc, SDKError)
                self.assertEqual(exc.error_code, code)
                self.assertIs(exc.download_error, expected)

    def test_no_retry_on_other_codes_or_cancel(self):
        for exc in (DahuaSDKError("拒绝", 10), HikSDKError("拒绝", 1033), HikSDKError("权限", 2)):
            sdk = Mock()
            sdk.start_download_by_time.side_effect = exc
            with self.assertRaises(type(exc)):
                self.job(sdk)._download(35, self.start, self.end, self.raw)
            self.assertEqual(sdk.start_download_by_time.call_count, 1)
        sdk = Mock()
        sdk.start_download_by_time.side_effect = HikSDKError("超时", 10)
        job = self.job(sdk)
        with patch.object(job._cancel, "wait", side_effect=lambda _: job._cancel.set()):
            job._download(35, self.start, self.end, self.raw)
        self.assertEqual(sdk.start_download_by_time.call_count, 1)
        sdk.stop_download.assert_not_called()

    def test_exhaustion_keeps_existing_output_and_does_not_publish(self):
        sdk = Mock()
        sdk.start_download_by_time.side_effect = DahuaSDKError("通道已打开", 1033)
        job = self.job(sdk)
        job.RETRY_DELAYS = (0, 0, 0)
        dest = self.root / "previous.mp4"
        dest.write_bytes(b"keep")
        with self.assertRaisesRegex(RuntimeError, "重试 3 次"):
            job._stage_download(35, self.start, self.end, dest)
        self.assertEqual(sdk.start_download_by_time.call_count, 4)
        self.assertEqual(list(self.root.iterdir()), [dest])
        self.assertEqual(dest.read_bytes(), b"keep")

    def test_completion_wakes_download_and_cancel_stops_polling(self):
        for cancel in (False, True):
            sdk = Mock()
            sdk.start_download_by_time.return_value = 72
            sdk.get_download_pos.side_effect = [20, 100]
            done = sdk.download_completion.return_value = threading.Event()
            job = self.job(sdk)

            def wake(timeout):
                self.assertLessEqual(timeout, .05)
                if cancel:
                    job._cancel.set()
                else:
                    done.set()
                return done.is_set()

            with patch.object(done, "wait", side_effect=wake) as wait:
                job._download(35, self.start, self.end, self.raw)
            wait.assert_called_once()
            self.assertEqual(sdk.get_download_pos.call_count, 1 if cancel else 2)
            sdk.stop_download.assert_called_once_with(72)

    def test_hik_failed_start_and_stop_preserve_writer_until_logout(self):
        sdk = HikSDK()
        sdk._dll = dll = Mock()
        sdk._require_dll = lambda: dll
        router = DeviceSDK(sdk, None)
        self.addCleanup(router.cleanup)
        user = router._register(sdk, 8)
        job = self.job(router)
        job.user_id = user
        router.find_recordings = Mock(return_value=[])

        def create(_user, name, _cond):
            Path(name.decode("mbcs")).write_bytes(b"partial")
            return 0

        dll.NET_DVR_GetFileByTime_V40.side_effect = create
        dll.NET_DVR_GetLastError.return_value = 10
        dll.NET_DVR_PlayBackControl_V40.return_value = 0
        dll.NET_DVR_StopGetFile.side_effect = [0, 1]
        target = self.root / "old.mp4"
        target.write_bytes(b"old")
        with self.assertRaisesRegex(RuntimeError, "未移动或删除"):
            job._stage_download(35, self.start, self.end, target)
        self.assertEqual(dll.NET_DVR_GetFileByTime_V40.call_count, 1)
        self.assertEqual(router.resource_snapshot()["downloads"], 1)
        self.assertEqual(target.read_bytes(), b"old")
        raw, = self.root.glob(".qr-*.tmp/recording.mp4")
        self.assertEqual(raw.read_bytes(), b"partial")
        router.logout(user)
        self.assertEqual(dll.NET_DVR_StopGetFile.call_args_list, [call(0), call(0)])
        self.assertEqual(router.resource_snapshot()["handles"], 0)

    def test_partial_files_from_failed_start_are_not_merged(self):
        sdk = Mock()
        def start(*args):
            path = args[-1]
            if sdk.start_download_by_time.call_count == 1:
                path.write_bytes(b"old")
                path.with_name("recording_1.mp4").write_bytes(b"old")
                raise HikSDKError("超时", 10)
            self.assertFalse(path.exists())
            path.write_bytes(b"new")
            return 88
        sdk.start_download_by_time.side_effect = start
        sdk.get_download_pos.return_value = 100
        job = self.job(sdk)
        job.RETRY_DELAYS = (0,)
        raw = job._stage_download(35, self.start, self.end, self.root / "output.mp4")
        self.assertEqual(raw.read_bytes(), b"new")
        self.assertEqual(job._extra_parts(raw.parent), ())

    def test_lost_session_does_not_retry_old_handle(self):
        sdk = Mock()
        job = self.job(sdk)
        lost = job._lost[35] = threading.Event()
        sdk.start_download_by_time.side_effect = HikSDKError("超时", 10)
        with patch.object(job._cancel, "wait", side_effect=lambda _: lost.set()):
            with self.assertRaisesRegex(RuntimeError, "连接已变更"):
                job._download(35, self.start, self.end, self.raw)
        self.assertEqual(sdk.start_download_by_time.call_count, 1)

    def test_same_physical_channel_waits_across_batches(self):
        queue = ExportQueue()
        entered, release = threading.Event(), threading.Event()
        order = []
        def submit(index, channel):
            job = Mock(batch=False, download_workers=2, sources={index: ("a", 99, channel)})
            job.channels = {index: "camera"}
            def stage(*args):
                order.append(index)
                if index == 1:
                    entered.set()
                    release.wait(4)
            job._stage_download.side_effect = stage
            return queue.submit(job, self.start, self.end, {index: self.raw}, False)
        try:
            first = submit(1, 35)
            self.assertTrue(entered.wait(2))
            second = submit(2, 35)
            submit(3, 36).result(2)
            self.assertEqual(order, [1, 3])
            release.set()
            first.result(2)
            second.result(2)
            self.assertEqual(order, [1, 3, 2])
        finally:
            release.set()
            queue.shutdown()

    def test_hik_timeout_limits_only_affected_recorder_during_retry(self):
        queue = ExportQueue()
        waiting, resume = threading.Event(), threading.Event()
        sdk = Mock()
        sdk.start_download_by_time.side_effect = HikSDKError("超时", 10)
        job = self.job(sdk)
        job.device_id, job.download_workers = "a", 2
        job.RETRY_DELAYS = (1,)
        def backoff(_):
            waiting.set()
            return resume.wait(5)
        def submit(device):
            other = Mock(device_id=device, batch=False, sources={}, channels={36: "camera"})
            other._stage_download.return_value = None
            return queue.submit(other, self.start, self.end, {36: self.raw}, False)
        try:
            with patch.object(job._cancel, "wait", side_effect=backoff):
                first = queue.submit(job, self.start, self.end, {35: self.raw}, False)
                self.assertTrue(waiting.wait(2))
                same = submit("a")
                submit("b").result(2)
                self.assertFalse(same.done())
                resume.set()
                first.result(2)
                same.result(2)
        finally:
            resume.set()
            queue.shutdown()

    def test_dahua_releases_only_matching_playback_and_resumes(self):
        dev, sdk = DeviceConfig(name="test"), SimulatedSDK()
        win = MainWindow(sdk, ConfigStore(self.root), AppConfig(devices=[dev], auto_connect_on_start=False))
        self.addCleanup(win.close)
        win.show()
        win._on_connect_all()
        self.wait(lambda: win.device_manager.get_session(dev.id).status == "online")
        win._switch_tab(1, camera=(dev.id, None))
        panel = win.playback_panel
        panel.select_channels(dev.id, (35, 33))
        self.wait(lambda: len(panel._audio_channels()) == 2)
        old = panel._play_handle
        other = panel._secondary_tiles[0].handle
        stopped = []
        sdk.stop_playback = stopped.append
        panel.pause_btn.click()
        self.wait(lambda: panel._is_paused)
        position = panel._current_time
        def start(*args):
            if old not in stopped:
                raise DahuaSDKError("通道已打开", 1033)
            args[-1].write_bytes(b"new")
            return 88
        sdk.start_download_by_time = Mock(side_effect=start)
        sdk.get_download_pos = Mock(return_value=100)
        sdk.stop_download = Mock()
        job = self.job(sdk)
        job.device_id, job.center = dev.id, panel.exports
        job.release_requested.connect(panel._release_for_export)
        job.release_finished.connect(panel._restore_after_export)
        job.RETRY_DELAYS = (0, 0, 0)
        with patch.object(job, "_publish", return_value=(None, "test")):
            future = panel.exports._queue.submit(job, self.start, self.end, {35: self.raw}, False)
            self.wait(future.done)
            self.wait(lambda: panel._play_handle >= 0 and panel._play_handle != old)
        self.assertEqual(stopped, [old])
        self.assertEqual(panel._secondary_tiles[0].handle, other)
        self.assertEqual(sdk.playback_starts[-1][1], position)
        self.assertTrue(panel._is_paused)
        self.assertEqual(sdk.start_download_by_time.call_count, 3)
        sdk.stop_download.assert_called_once_with(88)

        release = PlaybackRelease((dev.id, 1, 35))
        panel._release_for_export(release)
        self.wait(release.ready.is_set)
        self.assertTrue(panel._export_holds)
        panel.stop_by_user()
        panel._restore_after_export(release)
        self.assertFalse(panel._export_holds)
        self.assertFalse(panel._streams)
