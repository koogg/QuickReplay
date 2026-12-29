import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from PySide6.QtWidgets import QApplication

from app.ffmpeg_helper import (
    _clock_delta, _duplicate_packets, _volume_sources, _volume_url, find_ffmpeg_executable,
    remux_to_mp4,
)
from app.ui.export_center import ExportCenter
from app.ui.export_dialog import ExportDialog


class TestExportRecovery(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_only_identical_packets_can_be_removed(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = Path(tmp) / "packets"
            first = "#tb 0: 1/90000\n0, 68580000, 68580000, 3600, 123, abc\n"
            report.write_text(first + first.splitlines()[1], encoding="ascii")
            self.assertEqual(_duplicate_packets(report, None), [(1, 762)])
            for other in ("0,68580000,68580000,3600,123,def", "0,10,10,3600,123,abc"):
                report.write_text(first + other, encoding="ascii")
                with self.assertRaises(ValueError):
                    _duplicate_packets(report, None)

    def test_hik_header_and_missing_slice(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first, second = root / "recording.mp4", root / "recording_1.mp4"
            header = b"IMKH" + bytes(36)
            first.write_bytes(header + b"\0\0\1\xba")
            second.write_bytes(header + b"payload")
            self.assertIn("|subfile,,start,40,,:", _volume_url([first, second]))
            second.write_bytes(b"unknown header")
            with self.assertRaises(ValueError):
                _volume_url([first, second])
            (root / "part-00002").mkdir()
            with self.assertRaisesRegex(ValueError, "编号不连续"):
                ExportDialog._extra_parts(root)

    def test_hik_short_tail_recovered_without_rewriting_volumes(self):
        exe = find_ffmpeg_executable()
        data = subprocess.check_output([
            exe, "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=25:duration=12",
            "-c:v", "libx264", "-bf", "0", "-g", "25", "-packetsize", "256", "-f", "mpeg", "-",
        ], stderr=subprocess.PIPE)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first, second = root / "recording.mp4", root / "recording_1.mp4"
            header = b"IMKH" + bytes(36)
            first.write_bytes(header + data[:-2048])
            second.write_bytes(header + data[-2048:])
            output = root / "result.mp4"
            ok, detail = remux_to_mp4(first, output, parts=(second,), expected_seconds=12,
                                      slice_seconds=(12,))
            self.assertTrue(ok, detail)
            subprocess.run([exe, "-v", "error", "-xerror", "-i", str(output), "-f", "null", "-"],
                           check=True, capture_output=True)
            self.assertEqual(first.read_bytes(), header + data[:-2048])
            self.assertEqual(second.read_bytes(), header + data[-2048:])

    def test_hik_reprobe_requires_matching_streams_and_continuous_clocks(self):
        self.assertAlmostEqual(_clock_delta(2**33 / 90000 - 8, 2), 10)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            a, b = root / "recording.mp4", root / "recording_1.mp4"
            for f in (a, b):
                f.write_bytes(b"IMKH" + bytes(36) + b"\0\0\1\xba")
            sig = [("Video", "h264, 1920x1080"), ("Audio", "aac, 8000 Hz")]
            probes = {a: (sig, ["aac"], 10), b: (sig, ["aac"], None)}
            def inspect(path, *, timing=False, mpeg=False):
                if timing:
                    return 0 if path == a else stamp
                return retry, [], 10
            stamp, retry = 10, sig
            urls, lengths = _volume_sources([a, b], probes, sig, inspect, None, None, "")
            self.assertEqual(urls, [_volume_url([a, b])])
            self.assertEqual(lengths[b], 10)
            stamp = 12
            with self.assertRaisesRegex(ValueError, "时间戳"):
                _volume_sources([a, b], probes, sig, inspect, None, None, "")
            for retry in (sig[:1], [("Video", "hevc, 1920x1080"), sig[1]],
                          [("Video", "h264, 640x480"), sig[1]]):
                with self.assertRaisesRegex(ValueError, "recording_1.mp4"):
                    _volume_sources([a, b], probes, sig, inspect, None, None, "")

    def test_recovery_uses_local_publisher_and_keeps_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "摄像头_20261221_000000-20261221_000002.abcdef12.parts"
            folder.mkdir()
            src = folder / "recording.mp4"
            subprocess.run([find_ffmpeg_executable(), "-v", "error", "-f", "lavfi", "-i",
                            "color=s=160x120:d=1", "-c:v", "libx264", str(src)], check=True)
            part = folder / "part-00001" / src.name
            part.parent.mkdir()
            part.write_bytes(src.read_bytes())
            old = folder.parent / (folder.name.split(".")[0] + "_恢复.mp4")
            old.write_bytes(b"keep")
            center = ExportCenter(Mock(), None)
            try:
                with (patch("app.ui.export_center.QFileDialog.getExistingDirectory", return_value=str(folder)),
                      patch.object(ExportDialog, "_stage_download", side_effect=AssertionError) as download):
                    center._recover()
                    job = center._current()
                    job.future.result(timeout=20)
                    for _ in range(10):
                        self.app.processEvents()
                        if not job._running:
                            break
                    download.assert_not_called()
                    self.assertTrue(job.completed_ok, job.status.text())
                    self.assertTrue(job.output_path.is_file())
                    self.assertEqual(old.read_bytes(), b"keep")
                    self.assertEqual(src.read_bytes(), part.read_bytes())
            finally:
                center.shutdown()
