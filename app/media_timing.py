"""Read MP4 media headers without scanning the video payload or requiring ffprobe."""
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class RecordingPlan:
    """Times are relative to the requested start, never player timestamps."""
    requested: float
    coverage: tuple
    slices: tuple

    @classmethod
    def build(cls, start, end, step, records):
        if end <= start or step.total_seconds() <= 0:
            raise ValueError("录像时间范围无效")
        spans = []
        for first, last in sorted((max(start, r.start_time), min(end, r.stop_time)) for r in records):
            if last <= first:
                continue
            if spans and first <= spans[-1][1]:
                spans[-1] = spans[-1][0], max(last, spans[-1][1])
            else:
                spans.append((first, last))
        # No usable index means there is no evidence for shortening the request.
        spans = spans or [(start, end)]
        slices = []
        cursor = start
        index = 0
        while cursor < end:
            until = cursor + min(end - cursor, step)
            seconds = 0
            while index < len(spans) and spans[index][0] < until:
                first, last = spans[index]
                seconds += (min(last, until) - max(first, cursor)).total_seconds()
                if last > until:
                    break
                index += 1
            if seconds:
                slices.append((cursor, until, seconds))
            cursor = until
        coverage = tuple(((a-start).total_seconds(), (b-start).total_seconds()) for a, b in spans)
        return cls((end-start).total_seconds(), coverage, tuple(slices))

    @property
    def lengths(self):
        return tuple(s[2] for s in self.slices)

    @property
    def expected(self):
        return sum(self.lengths)


def duration_matches(actual, expected):
    return bool(actual and expected and abs(actual - expected) <=
                min(expected * .25, max(2, min(10, expected * .002))))


def _boxes(stream, start, end):
    while start + 8 <= end:
        stream.seek(start)
        header = stream.read(8)
        size = int.from_bytes(header[:4]) or end - start
        payload = start + 8
        if size == 1:
            size = int.from_bytes(stream.read(8))
            payload += 8
        if start + size < payload or start + size > end:
            return
        yield header[4:], payload, start + size
        start += size


def track_lengths(path: Path):
    lengths = {}
    with path.open("rb") as stream:
        for kind, pos, end in _boxes(stream, 0, path.stat().st_size):
            if kind != b"moov":
                continue
            for box, a, b in _boxes(stream, pos, end):
                if box != b"trak":
                    continue
                for sub, left, right in _boxes(stream, a, b):
                    if sub != b"mdia":
                        continue
                    handler = seconds = None
                    for atom, offset, limit in _boxes(stream, left, right):
                        stream.seek(offset)
                        data = stream.read(min(32, limit - offset))
                        if atom == b"hdlr":
                            handler = data[8:12]
                        if atom == b"mdhd" and len(data) >= 20:
                            index, width = (20, 8) if data[0] == 1 else (12, 4)
                            scale = int.from_bytes(data[index:index+4])
                            if scale and len(data) >= index + 4 + width:
                                seconds = int.from_bytes(data[index+4:index+4+width]) / scale
                    if handler in (b"vide", b"soun") and seconds is not None:
                        lengths.setdefault(handler.decode(), []).append(seconds)
            break
    return lengths


def timeline_error(requested, source, container, tracks, *, covered=None):
    videos = tracks.get("vide", [])
    if not videos or not container or videos[0] <= 0:
        return "无法确认 MP4 视频轨道时长"
    video = videos[0]
    if not duration_matches(video, container):
        return f"视频轨道 {video:.3f} 秒与 MP4 时长 {container:.3f} 秒不符"
    expected = covered if covered is not None else requested
    if expected and not duration_matches(video, expected):
        return f"请求 {requested:.1f} 秒，预计有效录像 {expected:.1f} 秒，视频轨道 {video:.3f} 秒，无法确认完整性"
    if source and not duration_matches(video, source):
        return f"视频轨道 {video:.3f} 秒与源录像 {source:.3f} 秒不符"
    for audio in tracks.get("soun", ()):
        if not duration_matches(audio, video):
            return f"音频轨道 {audio:.3f} 秒与视频轨道 {video:.3f} 秒不符"
    return ""
