"""1.6.2 regression coverage. No device, credential or local config required."""
import subprocess
import tempfile
import unittest
from concurrent.futures import Future
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from PySide6.QtWidgets import QApplication

from app.config import DeviceConfig
from app.dahua_sdk import DahuaSDK
from app.device_manager import DeviceManager, _DeviceWatch
from app.device_sdk import DeviceSDK
from app.ffmpeg_helper import find_ffmpeg_executable, remux_to_mp4
from app.preview_budget import PreviewBudget
from app.ui.export_dialog import ExportDialog
from app.ui.playback_panel import PlaybackPanel, _PlaybackStream
from app.ui.video_grid import VideoGridWidget, _PreviewStart
from test_client import SimulatedSDK


class StabilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_preview_rolling_limits_are_shared_but_expire(self):
        budget = PreviewBudget()
        for device in ("a", "b", "c"):
            for _ in range(12):
                self.assertEqual(budget.retry_after(device, 1), 1)
            self.assertEqual(budget.retry_after(device, 2), 11)
        self.assertEqual(budget.retry_after("d", 4), 11)
        self.assertEqual(budget.retry_after("a", 11), 11)

    def test_late_clock_and_duplicate_samples_do_not_trigger_seek(self):
        primary, other = Mock(), Mock(corrected_at=0)
        start = datetime(2026, 1, 1)
        end = start + timedelta(hours=1)
        a = _PlaybackStream(("a", 1, 1), start, end)
        b = _PlaybackStream(("b", 2, 1), start, end)
        panel = Mock(_streams={primary: a, other: b}, _poll_pending={"a"}, _resume=None,
                     _control_pending=None, _is_paused=False, _speed=1)
        a.sample = (1, 100, start)
        b.sample = (2, 100, start + timedelta(seconds=20))
        apply = PlaybackPanel._apply_clock_samples
        apply(panel, primary, True, 2, 100)
        panel._set_play_time.assert_not_called()
        apply(panel, primary, True, 2, 100.6)
        panel._set_play_time.assert_called_once_with(b.sample[2])
        a.sample = (2, 100.6, start)
        apply(panel, primary, True, 2, 100.6)
        self.assertEqual(b.drift_count, 0)
        b.sample = (2, 100.65, b.sample[2])
        for _ in range(4):
            apply(panel, primary, True, 2, 100.7)
        self.assertEqual(b.drift_count, 1)
        panel._correct_drift.assert_not_called()

    def test_unreliable_live_counter_needs_progress_before_recovery(self):
        grid = Mock()
        request = _PreviewStart(("a", "nvr", 1, 2, "cam"), 0, 0, 0, has_counter=True,
                                fallback_counter=True, next_probe=1000)
        for now, value, expected in [(1, 5, 0), (30, 5, 0), (32, 8, 32),
                                     (34, None, 0), (62, 8, 0), (64, 9, 64)]:
            request.frame_future = Future()
            request.frame_future.set_result(value)
            VideoGridWidget._probe_frames(grid, 0, request, now)
            self.assertEqual(request.frame_at, expected)

    def test_flapping_device_and_global_admission(self):
        manager = DeviceManager(SimulatedSDK())
        self.addCleanup(manager.shutdown)
        watch = _DeviceWatch(DeviceConfig(host="one"), 0)
        session = manager.get_session(watch.device.id)
        with patch("app.device_manager.monotonic", return_value=300):
            for _ in range(6):
                watch.online_since = 285
                watch.retry_count = 0
                manager._retry(watch, session, OSError("offline"))
            self.assertEqual(watch.due, 480)
            watch.online_since = 100
            manager._retry(watch, session, OSError("offline"))
            self.assertEqual(len(watch.failures), 1)
            manager.RETRIES_PER_MINUTE = 1
            manager._start_job = Mock()
            for i in range(3):
                dev = DeviceConfig(host=str(i))
                manager._watches[dev.id] = _DeviceWatch(dev, 0, retry_count=int(i != 2))
            manager._check_devices()
            self.assertEqual(manager._start_job.call_count, 2)
            manager.refresh_connections(force=True)
            self.assertEqual(manager._start_job.call_count, 5)

    def test_live_frame_counter_only_when_callback_unavailable(self):
        sdk = DahuaSDK()
        sdk._dll = Mock()
        sdk._dll.CLIENT_RealPlayEx.return_value = 72
        sdk._dll.CLIENT_GetRealPlayPort.return_value = 3
        sdk._play_library = Mock()
        sdk._play_library.PLAY_GetPlayedFrames.side_effect = [0xffffffff, 10, 12]
        router = DeviceSDK(None, sdk)
        user = router._register(sdk, 17)
        for registered in (True, False):
            sdk._dll.CLIENT_SetRealDataCallBackEx2.return_value = registered
            stream = router.start_realplay(user, 1, 0)
            self.assertEqual(router.supports_preview_frames(stream), not registered)
            if not registered:
                self.assertEqual([router.preview_frames(stream) for _ in range(3)], [None, 10, 12])
            router.stop_realplay(stream)
            self.assertIsNone(router.preview_frames(stream))
        router.logout(user)
        self.assertEqual(router.resource_snapshot()["dahua_monitors"], 0)

    def test_snapshot_tracks_native_operations_without_credentials(self):
        backend = SimulatedSDK()
        router = DeviceSDK(backend, None)
        self.addCleanup(router.cleanup)
        user = router.login("hidden-host", 8000, "user", "hidden-secret").user_id
        handle = router.start_realplay(user, 33, 0, stream_type=1)
        with patch("app.device_sdk.monotonic", side_effect=[1, 4, 5]):
            with router._operation(backend, "stop_realplay", handle):
                snapshot = router.resource_snapshot()
                self.assertEqual(snapshot["previews"], 1)
                self.assertIn("stop_realplay", snapshot["longest"])
                self.assertNotIn("hidden", repr(snapshot))
        router.logout(user)
        self.assertEqual(router.resource_snapshot()["handles"], 0)
        self.assertEqual(router.resource_snapshot()["operations"], 0)

    def test_incomplete_index_never_shortens_export_and_denied_creates_nothing(self):
        sdk = DahuaSDK()
        sdk._dll = Mock()
        start = datetime(2026, 1, 1)
        end = start + timedelta(minutes=10)
        def query(user, channel, kind, first, last, unused, records, size, count, *args):
            count._obj.value = 2
            stamp = type(records[0].start)
            records[0].start = stamp.encode(start)
            records[0].end = stamp.encode(start + timedelta(seconds=30))
            # The second entry cannot be decoded.
            return True
        sdk._dll.CLIENT_QueryRecordFile.side_effect = query
        index = sdk.find_recordings(1, 0, start, end)
        self.assertEqual((len(index), index.invalid), (1, 1))
        with tempfile.TemporaryDirectory() as tmp:
            job = ExportDialog(sdk, 1, 0, "NVR", start, end, Path(tmp))
            job.center = Mock()
            job.center.channel_guard.return_value = False
            path = Path(tmp) / "new" / "out.mp4"
            with self.assertRaises(PermissionError):
                job._stage_download(0, start, end, path)
            self.assertFalse(list(Path(tmp).iterdir()))
            job.center.channel_guard.return_value = True
            with patch.object(job.space, "estimate", side_effect=OSError("stop")) as estimate:
                with self.assertRaisesRegex(OSError, "stop"):
                    job._stage_download(0, start, end, path)
                estimate.assert_called_once_with([], 600)
            job.deleteLater()

    def test_real_ffmpeg_deep_check(self):
        exe = find_ffmpeg_executable()
        if not exe:
            self.skipTest("FFmpeg unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            source, out = (Path(tmp) / name for name in ("source.mp4", "out.mp4"))
            subprocess.run([exe, "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=96x64:r=25",
                            "-f", "lavfi", "-i", "anullsrc=r=8000:cl=mono", "-t", "5",
                            "-c:v", "libx264", "-c:a", "aac", str(source)], check=True, timeout=20)
            events = []
            ok, detail = remux_to_mp4(source, out, exe, expected_seconds=5, deep_check=True,
                                      progress=lambda pct, msg: events.append(msg))
            self.assertTrue(ok, detail)
            self.assertTrue(any("全量解码" in msg for msg in events))
            self.assertTrue(out.is_file())
