import json
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PySide6.QtWidgets import QApplication

from app.dahua_sdk import DahuaSDK, DahuaSDKError
from app.device_sdk import DeviceSDK
from app.export_checkpoint import ExportCheckpoint, archived_plan
from app.ffmpeg_helper import _check_slices, _check_samples, find_ffmpeg_executable
from app.hcnetsdk import HikSDK, HikSDKError, LoginResult
from app.media_timing import RecordingPlan, timeline_error
from app.ui.export_dialog import ExportDialog


class ExportIntegrity(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.target = self.root / "saved.mp4"
        self.start = datetime(2026, 1, 1)
        self.end = self.start + timedelta(seconds=600)

    def span(self, a, b):
        return SimpleNamespace(start_time=self.start + timedelta(seconds=a),
                               stop_time=self.start + timedelta(seconds=b))

    def test_index_clamps_merges_skips_empty_and_splits(self):
        plan = RecordingPlan.build(self.start, self.end, timedelta(seconds=100),
                                   [self.span(450, 700), self.span(70, 110), self.span(-20, 90)])
        self.assertEqual(plan.lengths, (100, 10, 50, 100))
        self.assertEqual(plan.expected, 260)
        self.assertTrue(timeline_error(600, 6, 6, {"vide": [6]}))
        self.assertTrue(timeline_error(600, 600, 600, {"vide": [600], "soun": [10]}))

    def test_different_recorder_and_unconfirmed_identity_never_reuse(self):
        sdk = Mock()
        sdk.login.return_value = LoginResult(42, "serial", 0, 0, 1, 0, [])
        router = DeviceSDK(sdk, None)
        self.addCleanup(router.cleanup)
        def identity(host):
            return router.export_identity(router.login(host, 8000, "admin", "").user_id)
        key = identity("nvr1")
        plan = RecordingPlan.build(self.start, self.end, timedelta(minutes=30), [self.span(10, 420)])
        def checkpoint(token):
            return ExportCheckpoint(self.target, "same-id", 33, self.start, self.end, 30, identity=token, plan=plan)
        folder = self.root / "saved.12345678.parts"
        folder.mkdir()
        src = folder / "recording.mp4"
        src.write_bytes(b"old camera")
        first = checkpoint(key)
        first.remember(0, src)
        first.save(folder)
        self.assertEqual(archived_plan(folder), plan)
        self.assertNotIn("nvr1", (folder / "resume.json").read_text())
        dest = self.root / "recording.mp4"
        for token in (identity("nvr2"), None):
            self.assertFalse(checkpoint(token).restore(0, dest, lambda: False))
        sdk.login.return_value.serial_number = "replacement"
        self.assertFalse(checkpoint(identity("nvr1")).restore(0, dest, lambda: False))
        self.assertTrue(checkpoint(key).restore(0, dest, lambda: False))
        data = json.loads((folder / "resume.json").read_text("utf8"))
        data["vendor"] = "dahua"
        (folder / "resume.json").write_text(json.dumps(data), "utf8")
        other = ExportCheckpoint(self.target, "same-id", 33, self.start, self.end, 30,
                                 identity=key, plan=plan, vendor="hikvision")
        self.assertFalse(other.restore(0, self.root / "mismatch.mp4", lambda: False))

    def test_native_volumes_restore_vendor_channel_and_coverage_without_reuse(self):
        from app.ui.export_center import RecoveryDialog
        sdk = Mock(supports_search_cancel=True)
        sdk.is_dahua.return_value = True
        sdk.find_recordings.return_value = [self.span(10, 420)]
        job = ExportDialog(sdk, 1, 33, "NVR", self.start, self.end, self.root)
        def download(channel, start, end, path):
            path.write_bytes(b"DHAV")
            path.with_name("recording_1.mp4").write_bytes(b"more")
        job._download = download
        with (patch("app.ui.export_dialog.find_ffmpeg_executable", return_value="ffmpeg"),
              patch("app.ui.export_dialog.remux_to_mp4", return_value=(False, "failed")) as live):
            job._export_one(33, self.start, self.end, self.target, False)
        folder, = self.root.glob("*.parts")
        manifest = folder / "resume.json"
        data = json.loads(manifest.read_text("utf8"))
        self.assertEqual((data["vendor"], data["task"][3], data["format"]), ("dahua", 33, "dhav"))
        self.assertEqual(data["records"], {})
        recovery = RecoveryDialog(folder, None)
        with patch("app.ui.export_center.remux_to_mp4", return_value=(False, "failed")) as replay:
            recovery._publish(0, None, self.target, False)
        for call in (live, replay):
            opts = call.call_args.kwargs
            self.assertEqual((opts["vendor"], opts["requested_seconds"], opts["expected_seconds"],
                              opts["slice_seconds"]), ("dahua", 600, 410, (410,)))
        data.pop("vendor")
        data["task"][6] = 30
        manifest.write_text(json.dumps(data), "utf8")
        self.assertEqual(RecoveryDialog(folder, None).vendor, "dahua")
        (folder / "recording.mp4").write_bytes(b"generic")
        self.assertIsNone(RecoveryDialog(folder, None).vendor)
        data["vendor"] = "invalid"
        manifest.write_text(json.dumps(data), "utf8")
        with self.assertRaises(ValueError):
            RecoveryDialog(folder, None)

    def test_native_volumes_grouped_and_bad_slices_rejected(self):
        a, b = self.root / "recording.mp4", self.root / "part-00001/recording.mp4"
        b.parent.mkdir()
        a.write_bytes(b"duplicate")
        b.write_bytes(a.read_bytes())
        invalid = []
        with self.assertRaisesRegex(ValueError, "重复"):
            _check_slices({a: 300, b: 300}, (300, 300), None, invalid.append)
        self.assertEqual(invalid, [0, 1])
        with self.assertRaisesRegex(ValueError, "第 1 段"):
            _check_slices({a: 100, b: 500}, (300, 300), None)
        _check_slices({a: 100, a.with_name("recording_1.mp4"): 200, b: 300}, (300, 300), None)

    def test_real_short_mp4_cannot_overwrite_without_gap_evidence(self):
        sdk = Mock(supports_search_cancel=True)
        sdk.find_recordings.return_value = []
        sdk.get_download_pos.return_value = 100
        src = self.root / "test.mp4"
        subprocess.run([find_ffmpeg_executable(), "-v", "error", "-f", "lavfi", "-i",
                        "color=size=96x64:rate=10:duration=6", "-c:v", "mpeg4", str(src)],
                       check=True, timeout=20)
        sdk.start_download_by_time.side_effect = lambda *args: args[-1].write_bytes(src.read_bytes())
        self.target.write_bytes(b"old")
        for dahua in (True, False):
            sdk.is_dahua.return_value = dahua
            job = ExportDialog(sdk, 1, 33, "NVR", self.start, self.end, self.root)
            job._overwrite_stat = self.target.stat()
            path, detail = job._export_one(33, self.start, self.end, self.target, True)
            self.assertIsNone(path, detail)
            self.assertEqual(self.target.read_bytes(), b"old")
        self.assertEqual(len(list(self.root.glob("*.raw"))), 2)
        sdk.find_recordings.return_value = [self.span(100, 106)]
        path, detail = job._export_one(33, self.start, self.end, self.target, True)
        self.assertEqual(path, self.target, detail)
        self.assertIn("录像空档", detail)

    def test_fast_timestamps_and_broken_tail(self):
        run = Mock()
        run.return_value = SimpleNamespace(returncode=0, stdout="".join(f"0, 0, {n}, 1,\n" for n in range(12)))
        with self.assertRaisesRegex(ValueError, "快进"):
            _check_samples(run, self.target, 600, "", None)
        good = SimpleNamespace(returncode=0, stdout="0, 0, 0, 1,")
        run.side_effect = [good, good, SimpleNamespace(returncode=1, stdout="")]
        with self.assertRaisesRegex(ValueError, "598"):
            _check_samples(run, self.target, 600, "", None)

    def test_split_export_checks_each_window_and_skips_empty_window(self):
        sdk = Mock(supports_search_cancel=True)
        sdk.find_recordings.return_value = [self.span(0, 5), self.span(3600, 3605)]
        sdk.export_identity.return_value = "recorder"
        end = self.start + timedelta(minutes=90)
        job = ExportDialog(sdk, 1, 33, "NVR", self.start, end, self.root)
        job.device_id = "nvr"
        job._split_minutes = 30
        starts = []
        def download(channel, first, last, path):
            starts.append(first)
            color = "red" if first == self.start else "blue"
            subprocess.run([find_ffmpeg_executable(), "-v", "error", "-f", "lavfi", "-i",
                            f"color=c={color}:s=96x64:r=10:d=5", "-c:v", "libx264", str(path)],
                           check=True, timeout=20)
        job._download = download
        path, detail = job._export_one(33, self.start, end, self.target, False)
        self.assertEqual(starts, [self.start, self.start + timedelta(hours=1)])
        self.assertEqual(path, self.target, detail)
        self.assertIn("录像空档", detail)

    def test_unconfirmed_stop_preserves_staging_and_previous_file(self):
        sdk = Mock()
        sdk.get_download_pos.return_value = 100
        sdk.start_download_by_time.side_effect = lambda *args: args[-1].write_bytes(b"still open")
        sdk.stop_download.side_effect = RuntimeError("stop failed")
        job = ExportDialog(sdk, 1, 33, "NVR", self.start, self.end, self.root)
        self.target.write_bytes(b"previous")
        with self.assertRaisesRegex(RuntimeError, "未确认下载停止"):
            job._export_one(33, self.start, self.end, self.target, True)
        self.assertEqual(self.target.read_bytes(), b"previous")
        self.assertEqual(next(self.root.glob(".qr-*.tmp/recording.mp4")).read_bytes(), b"still open")

    def test_hik_failed_stop_is_retryable(self):
        sdk = HikSDK()
        sdk._dll = Mock()
        sdk._dll.NET_DVR_GetLastError.return_value = 10
        sdk._dll.NET_DVR_StopPlayBack.return_value = False
        sdk._dll.NET_DVR_StopGetFile.return_value = False
        sdk._playback_sessions[7] = (1, False)
        with self.assertRaises(HikSDKError):
            sdk.stop_playback(7)
        self.assertIn(7, sdk._playback_sessions)
        with self.assertRaises(HikSDKError):
            sdk.stop_download(9)

    def test_dahua_failed_stop_retains_router_mapping_until_logout(self):
        sdk = DahuaSDK()
        sdk._dll = Mock()
        sdk._dll.CLIENT_GetLastError.return_value = 108
        sdk._dll.CLIENT_DownloadByTimeEx.return_value = 77
        sdk._dll.CLIENT_StopDownload.return_value = 0
        router = DeviceSDK(None, sdk)
        user = router._register(sdk, 1)
        stream = router.start_download_by_time(user, 0, self.start, self.end, self.target)
        with patch("app.device_sdk.sleep"):
            with self.assertRaises(DahuaSDKError):
                router.stop_download(stream)
            self.assertEqual(sdk._dll.CLIENT_StopDownload.call_count, 2)
            self.assertIn(stream, router._handles)
            self.assertIn(("download", 77), sdk._callbacks)
            with self.assertRaises(DahuaSDKError):
                router.logout(user)
        self.assertNotIn(stream, router._handles)
        self.assertFalse(sdk._callbacks)
        self.assertFalse(sdk._states)
