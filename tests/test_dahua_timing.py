import struct
import tempfile
import unittest
from pathlib import Path

from app.dahua_timing import continuous_dhav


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
