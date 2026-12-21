import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from PySide6.QtWidgets import QApplication

from app.ffmpeg_helper import _duplicate_packets, _volume_url, find_ffmpeg_executable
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
