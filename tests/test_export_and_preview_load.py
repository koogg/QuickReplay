"""Regression tests for disk and worker limits, real-time views and DVR timestamps."""
import io
import json
import subprocess
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from app import diagnostics
from app.dahua_sdk import DahuaSDK
from app.export_checkpoint import ExportCheckpoint
from app.export_queue import ExportSpace
from app.ffmpeg_helper import _Capture, remux_to_mp4
from app.media_timing import RecordingPlan
from app.preview_budget import PreviewBudget
from app.runtime_logs import RuntimeLogs
from app.ui.export_center import ExportCenter
from app.ui.export_dialog import ExportDialog
from app.ui.playback_panel import PlaybackPanel
from app.ui.video_grid import VideoGridWidget
from test_client import SimulatedSDK


class LoadTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.start = datetime(2026, 12, 22, 8)
        self.end = self.start + timedelta(seconds=600)

    def grid(self, sdk, count=4):
        grid = VideoGridWidget(sdk, self.root, grid_size=count)
        self.addCleanup(grid.close)
        self.addCleanup(grid.shutdown)
        return grid

    def wait_for(self, ready):
        for _ in range(400):
            if ready():
                return
            QTest.qWait(10)
        self.fail("等待画面超时")

    def test_batch_root_and_open_folder(self):
        job = Mock(destination=self.root, output_path=self.root / "recorder" / "video.mp4")
        center = Mock(_closing=False)
        center._current.return_value = job
        ExportCenter._completed(center, job)
        center.saved.emit.assert_called_once_with(self.root)
        with patch("app.ui.export_center.QDesktopServices.openUrl") as opened:
            ExportCenter._folder(center)
            self.assertEqual(Path(opened.call_args.args[0].toLocalFile()), self.root)

    def test_shared_space_rejects_overcommit_and_releases_on_error(self):
        space = ExportSpace()
        record = SimpleNamespace(start_time=self.start, stop_time=self.end, file_size=12000)
        self.assertEqual(space.estimate([record, record], 300), 6000)
        with patch("shutil.disk_usage", return_value=SimpleNamespace(free=space.MARGIN + 30000)):
            space.check(1, self.root, 12000)
            with self.assertRaisesRegex(OSError, "空间不足"):
                space.check(2, self.root, 12000)
            space.release(1)
            space.check(2, self.root, 12000)
            space.release(2)
            sdk = Mock(supports_search_cancel=True)
            sdk.find_recordings.return_value = [record]
            job = ExportDialog(sdk, 1, 0, "A", self.start, self.end, self.root)
            job.space = space
            job._download = Mock(side_effect=RuntimeError("offline"))
            with self.assertRaisesRegex(RuntimeError, "offline"):
                job._stage_download(0, self.start, self.end, self.root / "out.mp4")
            self.assertFalse(space._reserved)
            record.file_size = 40000
            with self.assertRaisesRegex(OSError, "空间不足"):
                job._stage_download(0, self.start, self.end, self.root / "out.mp4")
            job._download.assert_called_once()

    def test_cancel_saves_verified_only_without_rehash(self):
        end = self.start + timedelta(hours=1)
        plan = RecordingPlan.build(self.start, end, timedelta(minutes=30), [])
        def checkpoint():
            return ExportCheckpoint(self.root / "x.mp4", "dev", 0, self.start, end, 30,
                                    identity="test", plan=plan)
        first = checkpoint()
        folder = self.root / "x.12345678.parts"
        (folder / "part-00001").mkdir(parents=True)
        for i, parent in enumerate((folder, folder / "part-00001")):
            src = parent / "recording.mp4"
            src.write_bytes(b"test")
            first.remember(i, src)
        first.verify(0, folder, lambda: False)
        with patch("app.export_checkpoint._digest", side_effect=AssertionError("cancelled")):
            first.save(folder, lambda: True)
        info = json.loads((folder / "resume.json").read_text())
        self.assertEqual(info["pending"], ["1"])
        retry = checkpoint()
        self.assertTrue(retry.restore(0, self.root / "recording.mp4", lambda: False))
        self.assertFalse(retry.restore(1, self.root / "recording.mp4", lambda: False))

    def test_pipe_retains_header_tail_and_split_marker(self):
        data = b"Input" + b"a" * (32768 * 6 - 8) + b"Non-monotonic DTS\n" + b"z" * 300000 + b"invalid"
        capture = _Capture(io.BytesIO(data))
        output = capture.result()
        self.assertTrue(output.startswith("Input") and output.endswith("invalid"))
        self.assertLess(len(output), 132000)
        self.assertEqual(capture.counts[b"non-monotonic"], 1)
        self.assertEqual(capture.counts[b"invalid"], 1)

    def test_dahua_short_timeline_and_conflicting_dts_never_replace_target(self):
        raw, out = self.root / "recording.mp4", self.root / "out.mp4"
        raw.write_bytes(b"source")
        out.write_bytes(b"existing")
        for bad_dts in (False, True):
            def inspect(path):
                seconds = (600 if bad_dts else None) if path == raw else 1.9
                return [("Video", "h264")], [], seconds
            def run(args, **kwargs):
                path = Path(args[-1])
                if "framehash" in args:
                    path.write_text("#tb 0: 1/1000\n0,100,100,1,2,aa\n0,100,100,1,2,bb\n")
                    return subprocess.CompletedProcess(args, 0, "", "")
                path.write_bytes(b"abnormal")
                return subprocess.CompletedProcess(args, -22 if bad_dts else 0, "", "Non-monotonic DTS")
            with patch("app.ffmpeg_helper._tools", return_value=(run, inspect)), patch(
                    "app.ffmpeg_helper.track_lengths", return_value={"vide": [1.895]}), patch(
                    "app.ffmpeg_helper.enabled", return_value=False):
                ok, detail = remux_to_mp4(raw, out, "ffmpeg", vendor="dahua", requested_seconds=600)
            self.assertFalse(ok)
            self.assertIn("时间戳" if bad_dts else "1.895", detail)
            self.assertEqual(out.read_bytes(), b"existing")
            self.assertEqual(raw.read_bytes(), b"source")
            self.assertFalse(list(self.root.glob(".remux_*")))

    def test_dahua_backoff_is_scoped_and_clears_after_success(self):
        sdk = DahuaSDK()
        sdk._dll = Mock()
        sdk._dll.CLIENT_QueryDevInfo.return_value = 0
        sdk._dll.CLIENT_GetLastError.return_value = 0x8000004F
        with patch("app.dahua_sdk.monotonic", return_value=10) as clock:
            for _ in range(10):
                self.assertEqual(sdk._channel_states(11, 4), {})
            self.assertEqual(sdk._dll.CLIENT_QueryDevInfo.call_count, 4)
            sdk._channel_states(12, 4)
            self.assertEqual(sdk._dll.CLIENT_QueryDevInfo.call_count, 6)
            clock.return_value = 71
            with patch.object(sdk, "_read_states", return_value=({0: 2}, "ok", None)):
                self.assertEqual(sdk._channel_states(11, 1), {0: 2})
            self.assertNotIn(11, sdk._state_backoff)
            sdk.logout(12)
            self.assertFalse(sdk._state_backoff)

    def test_debug_scan_is_bounded_but_enforces_limit(self):
        logs = RuntimeLogs(self.root)
        with patch.object(diagnostics, "prune", wraps=diagnostics.prune) as prune:
            for _ in range(100):
                logs.write("DEBUG", "test")
            self.assertEqual(prune.call_count, 1)
            with patch.object(diagnostics, "LIMIT", 1):
                logs.write("DEBUG", "limit")
                self.assertFalse(diagnostics.files(logs.app_dir))

    def test_device_status_parallel_across_devices_and_ordered_within_device(self):
        release = threading.Event()
        seen, delivered = [], []
        def read(item):
            if item[0] == 0:
                release.wait(3)
            seen.append(item[0])
            return (item[0],)
        streams = [(n, SimpleNamespace(camera=(str(n % 2), 0, n))) for n in range(4)]
        with ThreadPoolExecutor(4) as pool:
            owner = SimpleNamespace(_status_devices=pool, _poll_pending=set(), MAX_CHANNELS=9,
                                    _playback_finished=SimpleNamespace(emit=lambda cb, *args: cb(*args)))
            def receive(rows, error):
                delivered.append([row[0] for row in rows])
            try:
                PlaybackPanel._poll_devices(owner, streams, read, receive)
                self.wait_for(lambda: delivered == [[1, 3]])
                PlaybackPanel._poll_devices(owner, streams[::2], read, receive)
            finally:
                release.set()
        self.assertEqual(delivered, [[1, 3], [0, 2]])
        self.assertEqual(seen, [1, 3, 0, 2])
        self.assertFalse(owner._poll_pending)

    def test_large_grid_yields_and_discards_stale_page(self):
        sdk = SimulatedSDK()
        grid = self.grid(sdk, 64)
        self.assertEqual(len(grid.slots), 16)
        grid.set_playlist_and_play([("a", "A", 1, n, str(n)) for n in range(64)])
        grid.stop_device_streams("a")
        self.wait_for(lambda: len(grid.slots) == 64)
        self.assertEqual(grid.grid_layout.getItemPosition(63), (7, 7, 1, 1))
        self.assertFalse(sdk.live)
        grid.set_playlist_and_play([("a", "A", 1, n, str(n)) for n in range(64)])
        self.wait_for(lambda: len(sdk.live) == 64)
        grid.set_grid_size(4)
        self.wait_for(lambda: len(sdk.live) == 4)

    def test_immediate_zoom_return_and_short_page_reuse(self):
        sdk = SimulatedSDK()
        sdk.preview_last_data = lambda handle: 10**10
        grid = self.grid(sdk)
        grid.set_default_stream(1)
        items = [("a", "A", 1, n, str(n)) for n in range(4)]
        grid.set_playlist_and_play(items + [items[3]])
        self.wait_for(lambda: len(grid._preview_requests) == 4 and all(r.ready for r in grid._preview_requests.values()))
        grid.toggle_zoom(3)
        grid.exit_zoom()
        QTest.qWait(200)
        old = grid.slots[3].assignment.real_handle
        grid.next_page()
        self.assertEqual(len(set(grid.slots)), 4)
        self.assertEqual(grid.slots[0].assignment.real_handle, old)
        self.assertEqual(sdk.next_handle, 4)

    def test_two_grids_share_admission_even_during_cancel(self):
        sdk = SimulatedSDK()
        sdk.preview_budget = PreviewBudget()
        first, second = self.grid(sdk), self.grid(sdk)
        first.set_preview_mode("compatible")
        second.set_preview_mode("compatible")
        entered = threading.Barrier(5, timeout=3)
        release = threading.Event()
        self.addCleanup(release.set)
        original = sdk.start_realplay
        def blocked(*args, **kwargs):
            if not release.is_set():
                entered.wait()
                release.wait(3)
            return original(*args, **kwargs)
        sdk.start_realplay = blocked
        for n in range(4):
            first.play_in_slot(n, str(n), "A", 1, n, str(n))
        entered.wait()
        first.stop_all()
        second.play_in_slot(0, "b", "B", 2, 1, "B")
        self.assertIn(0, second._retries)
        release.set()
        self.wait_for(lambda: second.slots[0].assignment is not None)
        self.wait_for(lambda: len(sdk.live) == 1)
