"""Recognize the continuous 25 fps H.264 + 8 kHz A-law DHAV export profile."""

from struct import unpack_from


def continuous_dhav(path, cancelled=None):
    """Return (start offset, seconds) only for two independently verified clocks."""
    with path.open("rb") as stream:
        # A stale partial SDK block can precede the first complete GOP.
        prefix = stream.read(32768 + 5)
        if prefix.startswith(b"DHAV\xfd"):
            offset = 0
        elif prefix[32768:] == b"DHAV\xfd" and b"DHAV\xfd" not in prefix[:32768]:
            offset = 32768
        else:
            return None
        stream.seek(offset)
        counts = [0, 0]
        previous = [None, None]
        origin = None
        while header := stream.read(24):
            if cancelled and cancelled():
                raise ValueError("已取消导出")
            if (len(header) != 24 or header[:4] != b"DHAV"
                    or sum(header[:23]) % 256 != header[23]):
                return None
            kind, seq, size, tick, ext = unpack_from("<B3xII4xHB", header, 4)
            if size < 32 + ext + 6 or size > 16 * 1024 * 1024:
                return None
            data = stream.read(ext + 6)
            if kind == 0xFD:
                if ext != 16 or data[:4] != b"\x81\x32\x08\x19" or data[ext:ext+5] != b"\0\0\0\1g":
                    return None
            elif kind == 0xFC:
                # Only accept P slices (first_mb_in_slice=0, slice_type=0).
                if ext != 8 or data[ext:ext+5] != b"\0\0\0\1a" or data[-1] & 0xC0 != 0xC0:
                    return None
            elif kind != 0xF0 or ext != 12 or size != 364 or data[:4] != b"\x83\x01\x0e\x02":
                return None
            stream.seek(size - 32 - len(data), 1)
            if stream.read(8) != b"dhav" + size.to_bytes(4, "little"):
                return None
            track = int(kind == 0xF0)
            if previous[track] is not None and seq != (previous[track] + 1) % 2**32:
                return None
            previous[track] = seq
            if origin is None:
                origin = tick
            # The 16-bit millisecond counter wraps. Allow camera jitter but
            # never stretch sparse recordings to fit the requested duration.
            drift = (tick - origin - counts[track] * 40 + 32768) % 65536 - 32768
            if abs(drift) > 60:
                return None
            counts[track] += 1
        if min(counts) >= 25 and abs(counts[0] - counts[1]) <= 1:
            return offset, counts[0] / 25
    return None
