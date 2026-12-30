import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from PySide6.QtWidgets import QApplication

from app.ffmpeg_helper import (
    _clock_delta, _duplicate_packets, _hik_video_tail, _volume_sources, _volume_url, find_ffmpeg_executable,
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
        # The same cut can start on a different PES packet across CPU types.
        for asm in ("auto", "0"):
            with self.subTest(asm=asm):
                self._check_short_tail(asm)

    def _check_short_tail(self, asm):
        exe = find_ffmpeg_executable()
        data = subprocess.check_output([
            exe, "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=25:duration=12",
            "-c:v", "libx264", "-x264-params", f"asm={asm}", "-bf", "0", "-g", "25",
            "-packetsize", "256", "-f", "mpeg", "-",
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
            progress = subprocess.check_output([
                exe, "-v", "error", "-xerror", "-i", str(output), "-progress", "pipe:1",
                "-fps_mode", "passthrough", "-f", "null", "-",
            ], stderr=subprocess.PIPE)
            self.assertIn(b"frame=300", progress.splitlines())
            self.assertEqual(first.read_bytes(), header + data[:-2048])
            self.assertEqual(second.read_bytes(), header + data[-2048:])

    def test_hik_false_mp3_requires_complete_video_only_packets(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "recording_1.mp4"
            header = b"IMKH" + bytes(36)
            video = b"\x00\x00\x01\xe2\x00\x04\x0fabc"
            sig = [("Video", "h264 (High), 160x120")]
            guessed = [("Audio", "mp3 (mp3float), 0 channels, fltp")]
            path.write_bytes(header + video)
            self.assertTrue(_hik_video_tail(path, guessed, sig))
            self.assertFalse(_hik_video_tail(path, [("Audio", "mp3, 44100 Hz, stereo")], sig))
            self.assertFalse(_hik_video_tail(path, guessed, sig + [("Audio", "aac")]))
            for tail in (video[:-1], video + b"junk", video + b"\0\0\1\xc0\0\1a",
                         video + b"\0\0\1\xbd\0\1a", video + b"\0\0\1\xe3\0\1a"):
                path.write_bytes(header + tail)
                self.assertFalse(_hik_video_tail(path, guessed, sig))

    def test_hik_hevc_audio_split_inside_packet(self):
        exe = find_ffmpeg_executable()
        data = subprocess.check_output([
            exe, "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=25:duration=24",
            "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono:d=24", "-c:a", "mp2",
            "-c:v", "libx265", "-preset", "ultrafast", "-x265-params",
            "asm=0:pools=none:frame-threads=1:log-level=error:repeat-headers=1",
            "-bf", "0", "-g", "25", "-packetsize", "256", "-f", "mpeg", "-",
        ], stderr=subprocess.PIPE)
        cut = len(data) * 3 // 5 + 127
        for header in (b"", b"IMKH" + bytes(36)):
            with self.subTest(prefix=len(header)), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                a, b, out = root / "recording.mp4", root / "recording_1.mp4", root / "out.mp4"
                a.write_bytes(header + data[:cut])
                b.write_bytes(header + data[cut:])
                ok, detail = remux_to_mp4(a, out, parts=(b,), expected_seconds=24, slice_seconds=(24,))
                self.assertTrue(ok, detail)
                progress = subprocess.check_output([
                    exe, "-v", "error", "-xerror", "-i", str(out), "-map", "0:v:0", "-map", "0:a:0",
                    "-progress", "pipe:1", "-fps_mode", "passthrough", "-f", "null", "-",
                ], stderr=subprocess.PIPE)
                self.assertIn(b"frame=600", progress.splitlines())
                self.assertEqual(a.read_bytes(), header + data[:cut])
                self.assertEqual(b.read_bytes(), header + data[cut:])

    def test_hik_hevc_alaw_reprobe_keeps_imkh_and_every_frame(self):
        exe = find_ffmpeg_executable()
        video = subprocess.check_output([
            exe, "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=25:duration=12",
            "-c:v", "libx265", "-preset", "ultrafast", "-x265-params",
            "asm=0:pools=none:frame-threads=1:log-level=error:repeat-headers=1:aud=1",
            "-bf", "0", "-g", "25", "-f", "hevc", "-",
        ], stderr=subprocess.PIPE)

        def pes(stream, payload, stamp):
            pts = bytes([0x21 | (stamp >> 29 & 14), stamp >> 22 & 255, 1 | (stamp >> 14 & 254),
                         stamp >> 7 & 255, 1 | (stamp << 1 & 254)])
            return (b"\0\0\1" + bytes([stream]) + (8 + len(payload)).to_bytes(2, "big")
                    + b"\x80\x80\x05" + pts + payload)

        # FFmpeg's MPEG muxer doesn't create Hikvision PS. Interleave each
        # HEVC access unit with 40 ms of 8 kHz G.711 A-law silence.
        aud = b"\0\0\0\1\x46\x01"
        blocks = []
        for i, frame in enumerate(video.split(aud)[1:]):
            stamp = 4152788530 + 3600 * i
            blocks.append(bytes.fromhex("000001ba440004000401000003f8")
                          + pes(0xe0, aud + frame, stamp) + pes(0xc0, b"\xd5" * 320, stamp))
        self.assertEqual(len(blocks), 300)
        data = b"".join(blocks)
        cut = sum(map(len, blocks[:161])) + 93
        header = b"IMKH" + bytes(36)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            a, b, out = root / "recording.mp4", root / "recording_1.mp4", root / "out.mp4"
            a.write_bytes(header + data[:cut])
            b.write_bytes(header + data[cut:])
            ok, detail = remux_to_mp4(a, out, parts=(b,), expected_seconds=12, slice_seconds=(12,))
            self.assertTrue(ok, detail)
            progress = subprocess.check_output([
                exe, "-v", "error", "-xerror", "-i", str(out), "-map", "0:v:0", "-map", "0:a:0",
                "-progress", "pipe:1", "-fps_mode", "passthrough", "-f", "null", "-",
            ], stderr=subprocess.PIPE)
            self.assertIn(b"frame=300", progress.splitlines())
            self.assertEqual(a.read_bytes(), header + data[:cut])
            self.assertEqual(b.read_bytes(), header + data[cut:])

            # Reproduce a video-only repeat without duplicating the audio PES.
            repeated = blocks[200].split(b"\0\0\1\xc0")[0]
            b.write_bytes(header + b"".join(blocks[:201] + [repeated] + blocks[201:])[cut:])
            logs = []
            with (patch("app.ffmpeg_helper._HIK_SCAN_SECONDS", 10),
                  patch("app.ffmpeg_helper.subprocess.Popen", wraps=subprocess.Popen) as launched):
                ok, detail = remux_to_mp4(a, out, parts=(b,), expected_seconds=12,
                                          progress=lambda *_: None, log_cb=logs.append)
            self.assertTrue(ok, detail)
            commands = [c.args[0] for c in launched.call_args_list]
            self.assertEqual([c[-1] for c in commands if "framehash" in c], ["pipe:1"])
            encodes = [c for c in commands if "-c:a" in c]
            self.assertEqual(len(encodes), 1)
            self.assertIn("fast", encodes[0])
            self.assertTrue(any("确认 1 个重复" in msg for msg in logs), logs)
            self.assertFalse(list(root.glob(".remux_*")))
            frames = subprocess.check_output([
                exe, "-v", "error", "-xerror", "-i", str(out), "-progress", "pipe:1",
                "-fps_mode", "passthrough", "-f", "null", "-"], stderr=subprocess.PIPE)
            self.assertIn(b"frame=300", frames.splitlines())

    def test_hik_five_hour_alaw_probe_and_real_audio_conflict(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            a, b = root / "recording.mp4", root / "recording_1.mp4"
            header = b"IMKH" + bytes(36)
            a.write_bytes(header + b"\0\0\1\xba")
            b.write_bytes(header + b"cut" + b"\0\0\1\xe0\0\x10\x21")
            sig = [("Video", "hevc (Main), 2560x1440"), ("Audio", "pcm_alaw, 8000 Hz, mono")]
            probes = {a: (sig, ["pcm_alaw"], 9652.05),
                      b: ([("Video", "hevc, none"), sig[1]], ["pcm_alaw"], None)}
            retry = sig

            def inspect(path, *, timing=False, mpeg=False):
                if not mpeg:
                    return 46142.094778 if path == a else None
                self.assertEqual(path, f"concat:subfile,,end,40,,:{b}|subfile,,start,43,,:{b}")
                return 55794.134778 if timing else (retry, [], 8347.97)

            urls, lengths = _volume_sources([a, b], probes, sig, inspect, None, None, "")
            self.assertEqual(urls, [f"concat:{a}|subfile,,start,40,,:{b}"])
            self.assertAlmostEqual(sum(lengths.values()), 18000.02)
            for retry in ([sig[0], ("Audio", "mp2, 0 channels")],
                          [sig[0], ("Audio", "pcm_alaw, 16000 Hz, mono")], sig[:1]):
                with self.assertRaisesRegex(ValueError, "音频"):
                    _volume_sources([a, b], probes, sig, inspect, None, None, "")

    def test_hik_four_hour_incomplete_probe_requires_verified_format(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            a, b = root / "recording.mp4", root / "recording_1.mp4"
            a.write_bytes(b"\0\0\1\xba")
            b.write_bytes(b"partial PES")
            sig = [("Video", "hevc (Main), 2560x1440"), ("Audio", "aac, 48000 Hz")]
            unknown = [("Video", "hevc, none"), ("Audio", "pcm_alaw, 8000 Hz")]
            probes = {a: (sig, ["aac"], 9652.05), b: (unknown, [], None)}
            retry = sig[::-1]
            def inspect(path, *, timing=False, mpeg=False):
                if timing:
                    return 46142.094778 if path == a else (55794.144778 if mpeg else None)
                return retry, [], 4748.0

            urls, lengths = _volume_sources([a, b], probes, sig, inspect, None, None, "")
            self.assertEqual(urls, [_volume_url([a, b])])
            self.assertAlmostEqual(sum(lengths.values()), 14400.05)
            for retry in (unknown, sig[:1], [sig[0], unknown[1]], [("Video", "hevc, 640x480"), sig[1]]):
                with self.assertRaisesRegex(ValueError, "recording_1.mp4"):
                    _volume_sources([a, b], probes, sig, inspect, None, None, "")
            retry = sig
            probes[b] = ([("Video", "hevc, 640x480"), sig[1]], [], None)
            with self.assertRaisesRegex(ValueError, "视频格式不一致"):
                _volume_sources([a, b], probes, sig, inspect, None, None, "")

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
