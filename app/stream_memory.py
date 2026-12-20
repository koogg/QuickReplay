"""Local stream hints. Only the GUI thread changes entries, never the SDK callbacks."""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
from pathlib import Path
from time import time

from PySide6.QtCore import QTimer

from app import config


class StreamMemory:
    LIMIT = 8192
    DAY = 86400
    WEEK = 7 * DAY
    MONTH = 30 * DAY
    # Retain expired hints for the next independent trial. The original three
    # mode names keep existing encrypted cache files readable.
    TTL = {"trial": DAY, "main": WEEK, "confirmed": MONTH, "missing": MONTH, "sub": MONTH}

    def __init__(self, path: Path | None = None, log=None):
        self.path = path
        self.log = log
        self.entries = {}
        self.devices = {}
        self.identities = {}
        self.bound = {}
        self.enabled = True
        self._writer = None
        self._future = None
        self._timer = QTimer(singleShot=True, interval=1500)
        self._timer.timeout.connect(self._flush)
        if path and path.is_file():
            try:
                if path.stat().st_size > 2_000_000:
                    raise ValueError("缓存过大")
                rows = json.loads(config._dpapi(path.read_bytes(), protect=False))
                now = time()
                for key, mode, stamp in rows[-self.LIMIT:]:
                    if (isinstance(key, str) and len(key) <= 90 and mode in self.TTL
                            and type(stamp) in (float, int) and now - self.MONTH < stamp <= now):
                        self.entries[key] = (mode, stamp)
            except (OSError, ValueError, TypeError, KeyError):
                self.entries.clear()
                if log:
                    log("WARN", "码流缓存无法读取，将重新检测")

        self._reindex()

    def _reindex(self):
        self._hints = {}
        for key, (mode, stamp) in self.entries.items():
            if mode in ("sub", "missing"):
                self._hints.setdefault(key.rpartition(":")[0], {})[key] = mode, stamp

    def _drop_hint(self, key):
        device = key.rpartition(":")[0]
        hints = self._hints.get(device)
        if hints:
            hints.pop(key, None)
            if not hints:
                del self._hints[device]

    def configure(self, cfg, *, edited=False):
        devices = {d.id: sha256(repr((d.id, d.endpoint, d.username)).encode()).hexdigest()
                   for d in cfg.devices}
        # Retain only serial-verified fingerprints across deletion/reimport.
        removed = {key for dev, key in self.devices.items() if devices.get(dev) != key and dev not in self.bound}
        self.bound = {dev: key for dev, key in self.bound.items()
                      if dev in devices and self.identities.get(dev) == devices[dev]}
        self.identities = devices
        self.devices = devices | self.bound
        self.endpoints = {d.id: (d.endpoint, d.username) for d in cfg.devices}
        if edited and removed:
            self.entries = {k: v for k, v in self.entries.items() if k.partition(":")[0] not in removed}
            self._reindex()
            self._changed()
        if self.enabled and not cfg.remember_streams:
            self.clear()
        self.enabled = cfg.remember_streams

    def bind(self, device, serial):
        if device not in self.identities:
            return
        if serial and serial.strip(" 0-") and serial.lower() not in ("unknown", "未知"):
            key = sha256(repr((self.endpoints[device], serial)).encode()).hexdigest()
            self.bound[device] = key
            self.devices[device] = key
        else:
            self.bound.pop(device, None)
            self.devices[device] = self.identities[device]

    def main_preferred(self, device, channel, *, infer=True):
        direct = self.preferred(device, channel)
        if direct is not None or not self.enabled or not infer:
            return direct == 0
        # Only hard rejections from distinct channels justify a short recorder hint.
        identity = self.devices.get(device, device)
        now = time()
        count = 0
        for mode, stamp in self._hints.get(identity, {}).values():
            if not 0 <= now - stamp < self.MONTH:
                continue
            if mode == "sub":
                return False
            if mode == "missing" and now - stamp < self.DAY:
                count += 1
        return count >= 4

    def forget_device(self, device):
        prefix = self.devices.get(device, device) + ":"
        self.entries = {k: v for k, v in self.entries.items() if not k.startswith(prefix)}
        self._hints.pop(prefix[:-1], None)
        self._changed()

    def clear(self):
        self.entries.clear()
        self._hints.clear()
        self._changed()

    def _key(self, device, channel):
        return f"{self.devices.get(device, device)}:{channel}"

    def preferred(self, device, channel):
        if not self.enabled:
            return None
        mode, stamp = self.entries.get(self._key(device, channel), ("", 0))
        age = time() - stamp
        if not 0 <= age < self.TTL.get(mode, 0):
            return None
        return int(mode == "sub") if mode else None

    def observe(self, device, channel, *, sub, explicit=False, missing=False):
        if not self.enabled:
            return
        key = self._key(device, channel)
        old, stamp = self.entries.get(key, ("", 0))
        now = time()
        age = now - stamp
        if sub:
            if old == "sub" and 0 <= age < self.DAY:
                return
            mode = "sub"
        elif missing or explicit:
            mode = "missing" if missing else "confirmed"
            if old in (mode, "missing") and 0 <= age < self.MONTH:
                return
        else:
            # Simultaneous views of one channel count as one failed attempt.
            if old in ("trial", "main", "confirmed", "missing") and 0 <= age < self.TTL[old]:
                return
            if not 0 <= age < self.MONTH:
                old = ""
            mode = {"trial": "main", "main": "confirmed"}.get(old, "trial")
        self.entries.pop(key, None)
        self.entries[key] = (mode, now)
        self._drop_hint(key)
        if mode in ("sub", "missing"):
            self._hints.setdefault(self.devices.get(device, device), {})[key] = (mode, now)
        if len(self.entries) > self.LIMIT:
            victim = next(iter(self.entries))
            self._drop_hint(victim)
            del self.entries[victim]
        self._changed()

    def _changed(self):
        if self.path and not self._timer.isActive():
            self._timer.start()

    def _save(self, rows):
        try:
            if not rows:
                self.path.unlink(missing_ok=True)
                return
            encrypted = config._dpapi(json.dumps(rows).encode(), protect=True)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            config._write_encrypted_config(self.path, encrypted)
        except OSError as exc:
            if self.log:
                self.log("WARN", f"无法保存本机码流缓存：{exc}")

    def _flush(self):
        if self._future and not self._future.done():
            self._timer.start()
            return
        if self._writer is None:
            self._writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="stream-cache")
        now = time()
        self._future = self._writer.submit(self._save, [
            (key, mode, stamp) for key, (mode, stamp) in self.entries.items() if 0 <= now - stamp < self.MONTH
        ])

    def close(self):
        if self._future:
            self._future.result()
        if self._timer.isActive():
            self._timer.stop()
            self._flush()
        if self._writer:
            self._writer.shutdown(wait=True)
