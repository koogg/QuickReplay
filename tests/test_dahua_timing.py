import re
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path

from app.dahua_timing import continuous_dhav
from app.ffmpeg_helper import _packet_plan, find_ffmpeg_executable, remux_to_mp4


def packet(n, audio=False, drift=0):
    if audio:
        kind, ext, body = 0xF0, b"\x83\x01\x0e\x02" + bytes(8), bytes(320)
    elif n == 0:
        kind, ext, body = 0xFD, b"\x81\x32\x08\x19" + bytes(12), b"\0\0\0\1g\x64"
    else:
        kind, ext, body = 0xFC, bytes(8), b"\0\0\0\1a\xe0"
    length = 32 + len(ext) + len(body)
    header = b"DHAV" + struct.pack("<B3xII4xHB", kind, n, length,
                                   (65500 + n * 40 + drift) % 65536, len(ext))
    return header + bytes([sum(header) % 256]) + ext + body + b"dhav" + struct.pack("<I", length)


class DahuaTimingTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "sample.raw"
        self.blocks = [packet(i) + packet(i, True) for i in range(26)]

    def test_wrapped_clock_and_stale_block(self):
        for offset in (0, 32768, 65536):
            self.path.write_bytes(bytes(offset) + b"".join(self.blocks))
            self.assertEqual(continuous_dhav(self.path), (offset, 1.04, True))
            with self.assertRaises(ValueError):
                continuous_dhav(self.path, lambda: True)

    def test_33ms_backwards_step(self):
        for audio in (False, True):
            self.path.write_bytes(b"".join(
                packet(i, drift=-73 if i == 10 else 0) + (packet(i, True) if audio else b"")
                for i in range(26)))
            self.assertEqual(continuous_dhav(self.path), (0, 1.04, audio))

    def test_alternate_p_slice_and_reject_b_slice(self):
        for header, expected in ((b"\x41\x9a", (0, 1.04, True)), (b"\x41\xa0", None)):
            self.path.write_bytes(b"".join(self.blocks).replace(b"\x61\xe0", header))
            self.assertEqual(continuous_dhav(self.path), expected)

    def test_reject_discontinuities(self):
        for replacement in (b"", packet(9), packet(10, drift=200) + packet(10, True),
                            packet(10) + packet(10, True)[:-1]):
            self.blocks[10] = replacement
            self.path.write_bytes(b"".join(self.blocks))
            self.assertIsNone(continuous_dhav(self.path))

    def test_packet_collision_guards(self):
        timestamps = [i*40 for i in range(100)]
        timestamps[10] = timestamps[9]

        def write_report(values):
            rows = [f"0, {ms}, {ms}, 1, 100, {i:064x}" for i, ms in enumerate(values)]
            self.path.write_text("#tb 0: 1/1000\n#codec_id 0: h264\n" + "\n".join(rows))

        write_report(timestamps)
        self.assertEqual(_packet_plan(self.path, None, dhav_seconds=4), ([], 1))
        for expected in (None, 600):
            with self.assertRaises(ValueError):
                _packet_plan(self.path, None, dhav_seconds=expected)
        for bad in (359, 360, 361, 2000):
            timestamps[11] = bad
            write_report(timestamps)
            with self.assertRaises(ValueError):
                _packet_plan(self.path, None, dhav_seconds=4)

    def test_dhav_equal_dts_preserves_all_decoded_frames(self):
        exe = find_ffmpeg_executable()
        data = subprocess.check_output([
            exe, "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=25:duration=6",
            "-c:v", "libx264", "-bf", "0", "-g", "50", "-f", "h264", "-",
        ])
        frames = re.split(rb"(?=\x00\x00\x00\x01[\x67\x41\x61])", data)[1:]
        self.assertEqual(len(frames), 150)
        with self.path.open("wb") as stream:
            for i, body in enumerate(frames):
                key = body[4] == 0x67
                # An extra field precedes the encoding descriptor. FFmpeg can
                # identify it but our fixed-profile scanner cannot.
                ext = b"\x88" + bytes(7) + b"\x81\x32\x08\x19" + bytes(4) if key else bytes(8)
                size = 32 + len(ext) + len(body)
                tick = 10000 + i*40 - (40 if i == 12 else 0)
                header = b"DHAV" + struct.pack("<B3xIIIHB", 253 if key else 252, i, size,
                                               0x6b2d4000 + i//25, tick, len(ext))
                stream.write(header + bytes([sum(header) % 256]) + ext + body + b"dhav" + struct.pack("<I", size))
        out = self.path.with_suffix(".mp4")
        logs = []
        ok, detail = remux_to_mp4(self.path, out, vendor="dahua", requested_seconds=6, log_cb=logs.append)
        self.assertTrue(ok, detail)
        self.assertTrue(any("顺延 1 毫秒" in line for line in logs))

        def digests(path):
            rows = subprocess.check_output([exe, "-v", "error", "-i", str(path), "-fps_mode", "passthrough",
                                            "-f", "framehash", "-"], stderr=subprocess.PIPE)
            return [row.split(b",")[-1] for row in rows.splitlines() if row.startswith(b"0,")]
        actual = digests(out)
        self.assertEqual(len(actual), 150)
        self.assertEqual(actual, digests(self.path))
