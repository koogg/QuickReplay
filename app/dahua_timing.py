"""Verify continuous 25 fps H.264 DHAV with optional 8 kHz A-law."""

from struct import unpack_from


def continuous_dhav(path, cancelled=None):
    """Return (start offset, seconds, has_audio) for verified tracks."""
    with path.open("rb") as stream:
        # A stale partial SDK block can precede the first complete GOP.
        prefix = stream.read(256 * 1024 + 5)
        offset = prefix.find(b"DHAV\xfd")
        if offset < 0 or (offset and prefix.startswith(b"DHAV")):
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
            if len(data) != ext + 6:
                return None
            if kind == 0xFD:
                if ext < 4 or data[:4] != b"\x81\x32\x08\x19" or data[ext:ext+5] != b"\0\0\0\1g":
                    return None
            elif kind == 0xFC:
                # H.264 first_mb_in_slice=0 and P slice_type=0 or 5 (Exp-Golomb).
                if (data[ext:ext+4] != b"\0\0\0\1" or data[-2] not in (0x41, 0x61)
                        or not (data[-1] & 0xC0 == 0xC0 or data[-1] & 0xFC == 0x98)):
                    return None
            elif kind != 0xF0 or ext < 4 or size != 352 + ext or data[:4] != b"\x83\x01\x0e\x02":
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
            # A 33 ms backwards step at 25 fps is 73 ms behind schedule.
            if abs(drift) > 100:
                return None
            counts[track] += 1
        if counts[0] >= 25 and (not counts[1] or abs(counts[0] - counts[1]) <= 1):
            return offset, counts[0] / 25, bool(counts[1])
    return None
