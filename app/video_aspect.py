"""Source geometry from encoder metadata, independent of SDK rendering and Qt."""
from dataclasses import dataclass, replace


@dataclass(frozen=True)
class StreamSize:
    width: int
    height: int
    display: float | None = None
    cached: bool = False

    @property
    def encoded(self):
        return self.width / self.height

    def label(self):
        return f"{self.width}×{self.height}" + ("(缓存)" if self.cached else "")


def display_ratio(value):
    # Only accept explicit W:H or W/H pairs. Numeric vendor enums are ambiguous.
    if not isinstance(value, str):
        return None
    try:
        w, h = map(int, value.replace("/", ":").split(":"))
    except ValueError:
        return None
    if 0 < w <= 65535 and 0 < h <= 65535 and 0.1 <= w / h <= 10:
        return w / h
    return None


def merge_sizes(previous, incoming, channels):
    """Keep missing entries on a partial/failed query, never on removed channels."""
    result = {key: replace(value, cached=True) for key, value in previous.items()
              if key[0] in channels and key not in incoming}
    for key, size in incoming.items():
        if key[0] not in channels:
            continue
        old = previous.get(key)
        if (not size.display and old and old.display
                and (old.width, old.height) == (size.width, size.height)):
            size = replace(size, display=old.display, cached=True)
        result[key] = size
    return result


@dataclass(frozen=True)
class VideoAspect:
    user: int
    channel: int
    stream: int
    main: StreamSize | None
    sub: StreamSize | None
    playback: bool = False

    @property
    def current(self):
        return self.sub if self.stream == 1 else self.main

    def choose(self, mode="original"):
        current = self.current
        if mode == "encoded" and current:
            return current.encoded, "按编码分辨率"
        if current and current.display:
            return current.display, "设备显示比例"
        # SD substream raster dimensions alone are ambiguous. Keep the startup
        # fallback until a main stream or explicit display ratio becomes available.
        legacy_sd = self.stream == 1 and current and (current.width, current.height) in {
            (704, 576), (352, 288), (720, 576), (704, 480), (352, 240), (720, 480)
        }
        if self.main:
            reference = self.main.display or self.main.encoded
            # A portrait substream can be a different crop or a rotated image.
            # D1/CIF raster dimensions, on the other hand, need not be square-pixel.
            if self.stream == 1 and current:
                if not legacy_sd and (current.encoded < 1) != (reference < 1):
                    return current.encoded, "子码流方向不同"
                if current.width == current.height:
                    return current.encoded, "方形子码流"
            return reference, "主码流参考" if self.stream else "主码流编码"
        if legacy_sd:
            return 16 / 9, "标清子码流缺少主码流参考"
        if self.sub and self.stream == 1:
            return self.sub.encoded, "子码流编码"
        return 16 / 9, "未知按16:9"
