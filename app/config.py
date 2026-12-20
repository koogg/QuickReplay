from __future__ import annotations

import ctypes
import ctypes.wintypes
import hashlib
import hmac
import json
import os
import uuid
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from tempfile import NamedTemporaryFile

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.hcnetsdk import ChannelInfo, stream_key_bytes
from app.security import parse_hash
from app.layouts import Layout, remap_positions


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", ctypes.wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_ubyte)),
    ]


_CONFIG_HEADER = b"QUICKREPLAY-DPAPI-V1\x00"
_CONFIG_DIGEST_SIZE = hashlib.sha256().digest_size
_CRYPTPROTECT_UI_FORBIDDEN = 0x01
_PORTABLE_HEADER = b"QUICKREPLAY-PORTABLE-V1\x00"
_PORTABLE_SALT_SIZE = 16
_PORTABLE_NONCE_SIZE = 12
_PORTABLE_MAX_SIZE = 16 * 1024 * 1024
PORTABLE_CONFIG_SUFFIX = ".qrconfig"
PORTABLE_PASSWORD_MIN_LENGTH = 12
PORTABLE_PASSWORD_MAX_LENGTH = 128


def _portable_key(password: str, salt: bytes) -> bytes:
    if not PORTABLE_PASSWORD_MIN_LENGTH <= len(password) <= PORTABLE_PASSWORD_MAX_LENGTH:
        raise ValueError(f"迁移密码须为 {PORTABLE_PASSWORD_MIN_LENGTH} 至 {PORTABLE_PASSWORD_MAX_LENGTH} 个字符。")
    return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**17, r=8, p=1, maxmem=160 * 1024**2, dklen=32)


def _write_encrypted_config(path: Path, content: bytes, *, create: bool = False) -> None:
    file = NamedTemporaryFile(mode="wb", dir=path.parent, delete=False)
    temporary = Path(file.name)
    try:
        with file:
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
        if create:
            # Windows rename fails if another instance already created the config.
            temporary.rename(path)
        else:
            temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _dpapi(data: bytes, *, protect: bool) -> bytes:
    """Transform a config blob using current-user Windows DPAPI."""
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    if protect:
        transform = crypt32.CryptProtectData
        description_type = ctypes.wintypes.LPCWSTR
        description = "QuickReplay 配置"
    else:
        transform = crypt32.CryptUnprotectData
        description_type = ctypes.POINTER(ctypes.wintypes.LPWSTR)
        description = None
    blob_pointer = ctypes.POINTER(_DATA_BLOB)
    transform.argtypes = [
        blob_pointer, description_type, blob_pointer, ctypes.c_void_p,
        ctypes.c_void_p, ctypes.wintypes.DWORD, blob_pointer,
    ]
    transform.restype = ctypes.wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    buffer = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    entropy_buffer = (ctypes.c_ubyte * len(_CONFIG_HEADER)).from_buffer_copy(_CONFIG_HEADER)
    source = _DATA_BLOB(len(data), buffer)
    entropy = _DATA_BLOB(len(_CONFIG_HEADER), entropy_buffer)
    output = _DATA_BLOB()
    if not transform(
        ctypes.byref(source), description, ctypes.byref(entropy), None, None,
        _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(output),
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(output.pbData, output.cbData)
    finally:
        kernel32.LocalFree(output.pbData)


GRID_SIZES = (1, 4, 6, 8, 9, 16, 25, 36, 64)
ASPECT_MODES = ("original", "stretch", "16:9", "4:3")


def upgrade_grid(value):
    return 36 if type(value) is int and value == 32 else value

DEFAULT_GRID_SIZE = 9
AUTO_STREAM_GRIDS = GRID_SIZES[1:]
DEFAULT_AUTO_GRID = 16
# (global starts per grid, starts per recorder)
PREVIEW_LIMITS = {"compatible": (4, 2), "balanced": (6, 4), "fast": (8, 4)}
DEFAULT_SUBSTREAM_TIMEOUT = 1.5
AUTO_STREAM = 2  # UI preference only. Vendor calls always receive 0 or 1.
DEFAULT_STREAM = AUTO_STREAM
DEFAULT_GROUP = "默认分组"
STARTUP_CONNECT_MODES = ("first", "all", "none")
DEFAULT_STARTUP_CONNECT_MODE = "first"
DEFAULT_LOG_RETENTION_DAYS = 7
LOG_RETENTION_RANGE = (1, 3650)
VENDOR_PORTS = {"hikvision": 8000, "dahua": 37777}

@dataclass
class DeviceConfig:
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    name: str = ""
    host: str = ""
    port: int = 8000
    username: str = "admin"
    password: str = field(default="", repr=False)
    group: str = "默认分组"
    enabled: bool = True
    remark: str = ""
    channel_remarks: dict[str, str] = field(default_factory=dict)
    vendor: str = "hikvision"
    web_url: str = ""
    channel_order: tuple[int, ...] = ()
    hidden_channels: tuple[int, ...] = ()
    device_kind: str = "auto"
    stream_key: str = field(default="", repr=False)

    @property
    def display_name(self):
        return self.name if self.name.strip() and self.name.strip() != self.host else f"设备 {self.id[:6]}"

    @property
    def endpoint(self) -> tuple[str, str, int]:
        return self.vendor, self.host.strip().casefold(), self.port

    def ordered_channels(self, channels: list[ChannelInfo]) -> list[ChannelInfo]:
        if not self.channel_order:
            return channels
        positions = {number: index for index, number in enumerate(self.channel_order)}
        return sorted(channels, key=lambda channel: positions.get(channel.channel_no, len(positions)))

    def channel_label(self, channel: ChannelInfo) -> str:
        custom = self.channel_remarks.get(str(channel.channel_no), "").strip()
        if custom:
            return custom
        return channel.name

    @classmethod
    def from_dict(cls, raw: dict) -> "DeviceConfig":
        vendor = raw.get("vendor", "hikvision")
        if not isinstance(vendor, str) or vendor not in VENDOR_PORTS:
            vendor = "hikvision"
        order = raw.get("channel_order")
        hidden = raw.get("hidden_channels")
        stream_key = raw.get("stream_key", "")
        stream_key_bytes(stream_key, vendor)
        return cls(
            vendor=vendor,
            device_kind=raw.get("device_kind") if raw.get("device_kind") in ("camera", "recorder") else "auto",
            id=str(raw.get("id") or uuid.uuid4().hex[:12]),
            name=str(raw.get("name") or ""),
            host=str(raw.get("host") or ""),
            web_url=str(raw.get("web_url") or ""),
            port=int(raw.get("port") or VENDOR_PORTS[vendor]),
            username=str(raw.get("username") or "admin"),
            password=str(raw.get("password") or ""), stream_key=stream_key,
            group=str(raw.get("group") or "默认分组"),
            enabled=bool(raw.get("enabled", True)),
            remark=str(raw.get("remark") or ""),
            channel_remarks={
                str(key): value for key, value in raw["channel_remarks"].items()
                if isinstance(value, str)
            } if isinstance(raw.get("channel_remarks"), dict) else {},
            hidden_channels=tuple(dict.fromkeys(
                number for number in hidden if type(number) is int and number >= 0
            )) if isinstance(hidden, list) else (),
            channel_order=tuple(dict.fromkeys(
                number for number in order if type(number) is int and number >= 0
            )) if isinstance(order, list) else (),
        )


@dataclass(frozen=True)
class WallChannel:
    device_id: str
    channel_no: int
    label: str


@dataclass(frozen=True)
class WallLayout:
    id: str
    name: str
    password_hash: str
    channels: tuple[WallChannel, ...]
    grid_size: int = 0
    stream_type: int = -1  # -1 follows the global setting
    rotation_seconds: int = 0
    empty_slots: tuple[int, ...] = ()
    start_fullscreen: bool = False
    layout: Layout | None = None
    source_view: str = ""

    def with_layout(self, layout: Layout):
        items = remap_positions(self.layout, layout, self.positions) if self.layout else self.positions
        return replace(self, layout=layout, grid_size=0, channels=tuple(c for c in items if c),
                       empty_slots=tuple(i for i, c in enumerate(items) if not c))

    def config_dict(self):
        data = asdict(self)
        if self.layout:
            data["layout"] = self.layout.id or self.layout.geometry()
        return data

    @property
    def positions(self) -> tuple[WallChannel | None, ...]:
        empty = set(self.empty_slots)
        channels = iter(self.channels)
        return tuple(None if i in empty else next(channels)
                     for i in range(len(self.channels) + len(empty)))

    @property
    def page_size(self) -> int:
        if self.layout:
            return len(self.layout.cells)
        return self.grid_size or next((n for n in GRID_SIZES if n >= len(self.channels) + len(self.empty_slots)), GRID_SIZES[-1])

    @property
    def page_count(self) -> int:
        return (len(self.channels) + len(self.empty_slots) + self.page_size - 1) // self.page_size

    @classmethod
    def from_dict(cls, data: dict, *, account_mode=False) -> "WallLayout":
        layout_id, name, password_hash = (data.get(key) for key in ("id", "name", "password_hash"))
        required = (layout_id, name) if account_mode else (layout_id, name, password_hash)
        if account_mode:
            password_hash = ""
        if not all(isinstance(value, str) and value.strip() for value in required):
            raise ValueError("大屏布局缺少标识、名称或密码")
        source = data.get("source_view", "")
        if not isinstance(source, str):
            raise ValueError("大屏关联方案无效")
        return replace(cls._parse_layout(data, layout_id, password_hash), source_view=source)

    def template_bytes(self) -> bytes:
        # Explicit allowlist. Templates are plaintext and contain no credentials or channel labels.
        payload = {
            "format": "QuickReplay.wall.v1", "name": self.name,
            "grid_size": self.grid_size, "stream_type": self.stream_type,
            "rotation_seconds": self.rotation_seconds, "empty_slots": self.empty_slots,
            "start_fullscreen": self.start_fullscreen,
            "channels": [{"device_id": ref.device_id, "channel_no": ref.channel_no} for ref in self.channels],
        }
        if self.layout:
            payload["layout"] = self.layout.geometry()
        return json.dumps(payload, ensure_ascii=False).encode()

    @classmethod
    def read_template(cls, path: Path, device_ids: set[str]) -> "WallLayout":
        with path.open("rb") as stream:
            data = stream.read(2_097_153)
        if len(data) > 2_097_152:
            raise ValueError("模板不能超过 2 MiB")
        try:
            raw = json.loads(data.decode("utf-8-sig"))
            if (not isinstance(raw, dict) or raw.get("format") != "QuickReplay.wall.v1"
                    or not isinstance(raw.get("name"), str) or not raw["name"].strip()
                    or not isinstance(raw.get("channels"), list)
                    or not isinstance(raw.get("empty_slots", []), list)
                    or len(raw["channels"]) + len(raw.get("empty_slots", [])) > 8192):
                raise ValueError("模板格式错误或超过 8192 格")
            draft = cls._parse_layout(raw, "", "")
        except (KeyError, TypeError, AttributeError, RecursionError, UnicodeError, json.JSONDecodeError) as exc:
            raise ValueError("大屏模板格式错误") from exc
        positions = [WallChannel(ref.device_id, ref.channel_no, "")
                     if ref and ref.device_id in device_ids else None for ref in draft.positions]
        return cls("", draft.name, "", tuple(ref for ref in positions if ref), draft.grid_size,
                   draft.stream_type, draft.rotation_seconds, tuple(i for i, ref in enumerate(positions) if not ref),
                   draft.start_fullscreen, draft.layout)

    @classmethod
    def _parse_layout(cls, data: dict, layout_id: str, password_hash: str, *, allow_empty=False) -> "WallLayout":
        name = data["name"]
        grid_size = upgrade_grid(data.get("grid_size", 0))
        if type(grid_size) is not int or grid_size not in (0, *GRID_SIZES):
            raise ValueError("大屏布局分屏数无效")
        stream = data.get("stream_type", -1)
        rotation = data.get("rotation_seconds", 0)
        if type(stream) is not int or stream not in (-1, 0, 1, AUTO_STREAM):
            raise ValueError("大屏码流选项无效")
        if type(rotation) is not int or (rotation != 0 and not 5 <= rotation <= 3600):
            raise ValueError("大屏轮巡间隔无效")
        channels = []
        seen = set()
        for raw in data["channels"]:
            device_id, channel_no = raw["device_id"], raw["channel_no"]
            if not isinstance(device_id, str) or not device_id or type(channel_no) is not int or channel_no < 0:
                raise ValueError("大屏布局包含无效通道")
            if (device_id, channel_no) in seen:
                raise ValueError("大屏布局包含重复通道")
            seen.add((device_id, channel_no))
            channels.append(WallChannel(device_id, channel_no, str(raw.get("label") or "")))
        if not channels and not allow_empty:
            raise ValueError("大屏布局至少需要一个通道")
        empty = data.get("empty_slots", [])
        fullscreen = data.get("start_fullscreen", False)
        if (not isinstance(empty, list) or any(type(i) is not int or not 0 <= i < len(channels) + len(empty)
                                               for i in empty) or len(set(empty)) != len(empty)):
            raise ValueError("大屏预留位置无效")
        if type(fullscreen) is not bool:
            raise ValueError("大屏全屏设置无效")
        layout = data.get("layout")
        if layout is not None and not isinstance(layout, Layout):
            layout = Layout.parse(layout, external=True)
        return cls(layout_id, name.strip(), password_hash, tuple(channels), 0 if layout else grid_size, stream, rotation,
                   tuple(sorted(empty)), fullscreen, layout)


@dataclass(frozen=True)
class Viewer:
    id: str
    name: str
    password_hash: str
    enabled: bool
    grants: tuple[tuple[str, str, int], ...]


def parse_viewers(raw):
    if not isinstance(raw, list):
        raise ValueError("查看账号列表无效")
    users, names, ids = [], {"admin", "管理员"}, set()
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError("查看账号无效")
        uid, name, password, enabled, grants = (item.get(k) for k in
            ("id", "name", "password_hash", "enabled", "grants"))
        if (not isinstance(uid, str) or not uid.strip() or uid in ids or
                not isinstance(name, str) or not name.strip() or name.strip().casefold() in names or
                not isinstance(password, str) or not parse_hash(password) or type(enabled) is not bool or
                not isinstance(grants, list)):
            raise ValueError("查看账号、密码或授权格式无效")
        for grant in grants:
            if (not isinstance(grant, list) or len(grant) != 3 or
                    not all(isinstance(k, str) and k for k in grant[:2]) or
                    type(grant[2]) is not int or grant[2] < 0):
                raise ValueError("大屏通道授权无效")
        names.add(name.strip().casefold())
        ids.add(uid)
        users.append(Viewer(uid, name.strip(), password, enabled, tuple(dict.fromkeys(map(tuple, grants)))))
    return tuple(users)


def resolve_walls(walls, views):
    """Resolve geometry before pruning grants. Never expand a filtered viewer session."""
    sources = {v.id: v for v in views}
    resolved = []
    for wall in walls:
        if wall.source_view:
            view = sources.get(wall.source_view)
            if view is None:
                raise ValueError(f"大屏「{wall.name}」引用的画面方案不存在")
            wall = replace(wall, channels=view.channels, empty_slots=view.empty_slots,
                           grid_size=view.grid_size, layout=view.layout)
        resolved.append(wall)
    return resolved


def prune_grants(users, walls, devices):
    ids = {dev.id for dev in devices}
    allowed = {(wall.id, ch.device_id, ch.channel_no) for wall in walls
               for ch in wall.channels if ch.device_id in ids}
    return tuple(replace(user, grants=tuple(g for g in user.grants if g in allowed)) for user in users)


def permitted_walls(cfg, user):
    if not cfg.account_mode or not cfg.wall_access_enabled or not user.enabled or user not in cfg.viewers:
        return []
    enabled = {dev.id for dev in cfg.devices if dev.enabled}
    grants = set(user.grants)
    result = []
    for wall in cfg.wall_layouts:
        positions = [ref if ref and ref.device_id in enabled and
                     (wall.id, ref.device_id, ref.channel_no) in grants else None for ref in wall.positions]
        # Preserve the layout but omit pages containing no authorized channels.
        size = wall.page_size
        pages = [positions[i:i+size] for i in range(0, len(positions), size)]
        visible = [ref for page in pages if any(page) for ref in page]
        if visible:
            result.append(replace(wall, password_hash="", channels=tuple(filter(None, visible)),
                                  empty_slots=tuple(i for i, ref in enumerate(visible) if not ref)))
    return result

@dataclass
class AppConfig:
    devices: list[DeviceConfig] = field(default_factory=list)
    grid_size: int = DEFAULT_GRID_SIZE
    stream_type: int = DEFAULT_STREAM  # 0=主码流, 1=子码流, 2=按分屏自动选择
    auto_connect_on_start: bool = True
    suspend_live_on_playback: bool = False
    export_dir: str = ""
    capture_dir: str = ""
    groups: list[str] = field(default_factory=list)
    default_group: str = DEFAULT_GROUP
    open_password: str = ""
    manage_password: str = ""
    wall_access_enabled: bool = False
    account_mode: bool = False
    viewers: tuple[Viewer, ...] = ()
    wall_layouts: list[WallLayout] = field(default_factory=list)
    connect_all_on_start: bool = False
    log_retention_days: int = DEFAULT_LOG_RETENTION_DAYS
    auto_stream_grid: int = DEFAULT_AUTO_GRID
    download_workers: int = 2
    split_minutes: int = 0
    preview_mode: str = "balanced"
    close_action: str = "ask"
    preview_buffer: int = 0  # 0 keeps the existing per-vendor defaults
    hardware_decode: bool = False
    detect_streams: bool = True
    remember_streams: bool = True
    substream_timeout: float = DEFAULT_SUBSTREAM_TIMEOUT
    first_frame_timeout: int = 8
    preview_stall_timeout: int = 20
    tree_mode: str = "remember"
    compact_cameras: bool = True
    expand_new_groups: bool = True
    expand_new_recorders: bool = False
    remember_selection: bool = True
    show_device_ip: bool = False
    low_load_preview: bool = True
    hide_motion_grid: bool = True
    aspect_mode: str = "original"
    views: list[WallLayout] = field(default_factory=list)
    favorites: list[WallLayout] = field(default_factory=lambda: [WallLayout("default", "我的收藏", "", ())])
    patrol_seconds: int = 10
    patrol_targets: tuple[str, ...] = ()
    startup_view: str = ""
    last_view: str = ""
    layouts: list[Layout] = field(default_factory=list)
    remember_grid: bool = True
    default_layout: str = ""
    theme: str = "dark"
    auto_hd: bool = True
    hd_limit: int = 4
    channel_double_click: str = "locate"
    highlight_seconds: int = 3
    locate_auto_page: bool = True
    locate_priority: bool = True
    sync_channel_tree: bool = True
    missing_channel: str = "empty"

    def layout_by_id(self, key):
        return next((item for item in self.layouts if item.id == key), None)

    @property
    def default_grid(self):
        return self.layout_by_id(self.default_layout) or self.grid_size


    def collection(self, key):
        if key == "favorites":
            unique = {(c.device_id, c.channel_no): c for group in self.favorites for c in group.channels}
            return WallLayout(key, "全部收藏", "", tuple(unique.values()))
        return next((item for item in (*self.views, *self.favorites) if item.id == key), None)


    def wall_usage(self, device_id: str) -> list[tuple[str, int]]:
        return [(wall.name, count) for wall in self.wall_layouts
                if (count := sum(ref.device_id == device_id for ref in wall.channels))]

    def validate_migration(self) -> None:
        # Old local configurations must remain accessible for repair.
        endpoints = {}
        for dev in self.devices:
            if dev.endpoint in endpoints:
                raise ValueError(f"设备“{dev.name}”与“{endpoints[dev.endpoint]}”的品牌、地址和端口重复。")
            endpoints[dev.endpoint] = dev.name
        names = {"管理员"}
        for wall in self.wall_layouts:
            name = wall.name.strip().casefold()
            if name in names:
                raise ValueError(f"大屏名称“{wall.name}”重复或与管理员名称冲突。")
            names.add(name)

    def group_names(self) -> list[str]:
        names = [*self.groups, *(device.group for device in self.devices)]
        if self.default_group not in self.groups:
            names.insert(0, self.default_group)
        return list(dict.fromkeys(name.strip() for name in names if name.strip()))

    def startup_connect_mode(self) -> str:
        if self.startup_view:
            return self.startup_view
        if not self.auto_connect_on_start:
            return "none"
        return "all" if self.connect_all_on_start else "first"

    def set_startup_connect_mode(self, mode: str) -> None:
        self.startup_view = mode if mode == "last" or self.collection(mode) else ""
        if self.startup_view:
            self.auto_connect_on_start, self.connect_all_on_start = True, False
            return
        if mode not in STARTUP_CONNECT_MODES:
            mode = DEFAULT_STARTUP_CONNECT_MODE
        self.auto_connect_on_start = mode != "none"
        self.connect_all_on_start = mode == "all"


class ConfigStore:
    def __init__(self, data_dir: Path | None = None):
        base = Path(__file__).resolve().parent.parent
        self.data_dir = (data_dir or (base / "Data")).resolve()
        self.config_path = self.data_dir / "config.dat"

    def default_export_dir(self) -> Path:
        return self.data_dir / "exports"

    def default_capture_dir(self) -> Path:
        return self.data_dir / "captures"

    def _read_current(self):
        with self.config_path.open("rb") as source:
            self._loaded_stat = os.fstat(source.fileno())
            return source.read()

    def session_current(self):
        try:
            now = self.config_path.stat()
        except OSError:
            return False
        old = getattr(self, "_loaded_stat", None)
        return (old is not None and old.st_ino == now.st_ino and old.st_size == now.st_size
                and old.st_mtime_ns == now.st_mtime_ns)

    def load(self) -> AppConfig:
        try:
            content = self._read_current()
        except FileNotFoundError:
            if self.config_path.is_symlink():
                raise ValueError("配置文件链接无效，无法加载配置。")
            legacy_path = self.data_dir / "config.json"
            try:
                legacy_path.lstat()
            except FileNotFoundError:
                pass
            else:
                raise ValueError("检测到旧版 config.json。请先将它移出 Data 目录，再重新启动并录入设备。")
            cfg = AppConfig(
                export_dir=str(self.default_export_dir()),
                capture_dir=str(self.default_capture_dir()),
            )
            try:
                self._save(cfg, create=True)
            except FileExistsError:
                content = self._read_current()
            else:
                return cfg

        encrypted = content[len(_CONFIG_HEADER):]
        if not content.startswith(_CONFIG_HEADER) or not encrypted:
            raise ValueError("配置文件格式无效，无法加载 config.dat。")
        try:
            decrypted = _dpapi(encrypted, protect=False)
        except OSError as exc:
            raise ValueError("配置文件无法解密或已被修改，请检查文件和当前 Windows 账户。") from exc
        digest, payload = decrypted[:_CONFIG_DIGEST_SIZE], decrypted[_CONFIG_DIGEST_SIZE:]
        if not hmac.compare_digest(digest, hashlib.sha256(payload).digest()):
            raise ValueError("配置文件完整性校验失败。")
        return self._decode_config(payload)

    def _decode_config(self, payload: bytes) -> AppConfig:
        try:
            raw = json.loads(payload.decode("utf-8"))
        except (UnicodeError, ValueError) as exc:
            raise ValueError("配置文件数据无效。") from exc
        if not isinstance(raw, dict):
            raise ValueError("配置文件必须包含一个对象")
        rows = raw.get("layouts", [])
        if not isinstance(rows, list):
            raise ValueError("自定义布局列表无效")
        layouts = [Layout.parse(row) for row in rows]
        library = {item.id: item for item in layouts}
        if len(library) != len(layouts) or len({item.name.casefold() for item in layouts}) != len(layouts):
            raise ValueError("自定义布局标识或名称重复")
        default_layout = raw.get("default_layout", "")
        auto_hd, hd_limit = raw.get("auto_hd", True), raw.get("hd_limit", 4)
        if not isinstance(default_layout, str) or default_layout and default_layout not in library:
            raise ValueError("默认布局不存在")
        if type(auto_hd) is not bool or type(hd_limit) is not int or not 1 <= hd_limit <= 64:
            raise ValueError("自动高清设置无效")

        interaction = {key: raw.get(key, True) for key in ("locate_auto_page", "locate_priority", "sync_channel_tree")}
        interaction.update({key: raw.get(key, default) for key, default in (
            ("expand_new_groups", True), ("expand_new_recorders", False),
            ("compact_cameras", True), ("remember_selection", True), ("show_device_ip", False)
        )})
        tree_mode = raw.get("tree_mode", "remember")
        if tree_mode not in ("remember", "expand", "collapse"):
            raise ValueError("设备列表展开方式无效")
        click = raw.get("channel_double_click", "locate")
        highlight = raw.get("highlight_seconds", 3)
        missing = raw.get("missing_channel", "empty")
        if (click not in ("locate", "zoom") or missing not in ("empty", "ask", "page")
                or type(highlight) is not int or not 0 <= highlight <= 15
                or any(type(v) is not bool for v in interaction.values())):
            raise ValueError("画面交互设置无效")

        def resolve(row):
            if not isinstance(row, dict):
                raise ValueError("方案数据无效")
            key = row.get("layout")
            if isinstance(key, str):
                if key not in library:
                    raise ValueError("方案引用的布局不存在")
                return dict(row, layout=library[key])
            return row

        try:
            wall_layouts = [WallLayout.from_dict(resolve(item), account_mode=raw.get("account_mode") is True) for item in raw.get("wall_layouts", [])]
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise ValueError("大屏布局配置无效") from exc
        if len({wall.id for wall in wall_layouts}) != len(wall_layouts):
            raise ValueError("配置包含重复的大屏标识")
        wall_access_enabled = raw.get("wall_access_enabled", bool(wall_layouts))
        if type(wall_access_enabled) is not bool:
            raise ValueError("大屏登录状态无效")
        if wall_access_enabled and not raw.get("manage_password"):
            raise ValueError("大屏权限已启用，但缺少管理密码")
        account_mode = raw.get("account_mode", False)
        if type(account_mode) is not bool or (account_mode and not wall_access_enabled):
            raise ValueError("账号模式必须启用管理员登录")
        viewers = parse_viewers(raw.get("viewers", []))
        if viewers and not account_mode:
            raise ValueError("查看账号必须使用账号登录模式")
        default_group = str(raw.get("default_group") or DEFAULT_GROUP).strip() or DEFAULT_GROUP
        passwords = [raw.get("open_password", ""), raw.get("manage_password", "")]
        passwords.extend(wall.password_hash for wall in wall_layouts)
        if any(value != "" and parse_hash(value) is None for value in passwords):
            raise ValueError("访问密码格式无效")
        for key in ("auto_connect_on_start", "connect_all_on_start", "remember_grid", "suspend_live_on_playback"):
            if key in raw and type(raw[key]) is not bool:
                raise ValueError("启动或显示选项无效")
        devices = []
        seen = set()
        if not isinstance(raw.get("devices", []), list):
            raise ValueError("设备列表无效")
        for item in raw.get("devices", []):
            if not isinstance(item, dict) or type(item.get("enabled", True)) is not bool:
                raise ValueError("设备配置无效")
            if "port" in item and (type(item["port"]) is not int or not 1 <= item["port"] <= 65535):
                raise ValueError("设备端口无效")
            device = DeviceConfig.from_dict(item)
            if device.id in seen:
                raise ValueError("配置包含重复的设备标识")
            seen.add(device.id)
            if not str(item.get("group") or "").strip():
                device.group = default_group
            devices.append(device)
        aspect = raw.get("aspect_mode", "original")
        if aspect not in ASPECT_MODES:
            raise ValueError("显示比例无效")
        ids = {"new", "last", "favorites", *STARTUP_CONNECT_MODES}

        def collections(field):
            values = raw.get(field, [])
            if not isinstance(values, list):
                raise ValueError("画面方案或收藏组格式无效")
            result, names = [], set()
            for row in values:
                if not isinstance(row, dict) or not isinstance(row.get("channels"), list):
                    raise ValueError("画面方案或收藏组格式无效")
                key, name = row.get("id"), row.get("name")
                if (not isinstance(key, str) or not key.strip() or key in ids or not isinstance(name, str)
                        or not name.strip() or name.strip().casefold() in names):
                    raise ValueError("画面方案或收藏组标识无效或名称重复")
                ids.add(key)
                names.add(name.strip().casefold())
                try:
                    layout = WallLayout._parse_layout(resolve(row), key, "", allow_empty=field == "favorites")
                except (KeyError, TypeError, AttributeError) as exc:
                    raise ValueError("画面方案或收藏组通道格式无效") from exc
                if any(c.device_id not in seen for c in layout.channels):
                    raise ValueError("画面方案或收藏组引用了不存在的录像机")
                if field == "favorites":
                    layout = WallLayout(layout.id, layout.name, "", layout.channels)
                result.append(layout)
            return result

        views = collections("views")
        wall_layouts = resolve_walls(wall_layouts, views)
        viewers = prune_grants(viewers, wall_layouts, devices)
        favorites = collections("favorites") if "favorites" in raw else AppConfig().favorites
        targets = [v.id for v in views + favorites]
        seconds = raw.get("patrol_seconds", 10)
        if type(seconds) is not int or not 5 <= seconds <= 3600:
            raise ValueError("轮巡间隔应在 5 至 3600 秒之间")
        route = raw.get("patrol_targets", [])
        if not isinstance(route, list) or not all(isinstance(key, str) for key in route):
            raise ValueError("轮巡顺序无效")
        allowed = {"device:" + dev.id for dev in devices} | {"group:" + k for k in [*targets, "favorites"]}
        route = tuple(dict.fromkeys(key for key in route if key in allowed))
        startup = raw.get("startup_view", "")
        last = raw.get("last_view", "")
        try:
            grid_size = upgrade_grid(int(raw.get("grid_size", DEFAULT_GRID_SIZE)))
        except (TypeError, ValueError):
            grid_size = DEFAULT_GRID_SIZE
        if grid_size not in GRID_SIZES:
            grid_size = DEFAULT_GRID_SIZE
        stream_type = raw.get("stream_type", DEFAULT_STREAM)
        if type(stream_type) is not int or stream_type not in (0, 1, AUTO_STREAM):
            stream_type = DEFAULT_STREAM
        close_action = raw.get("close_action", "ask")
        if close_action not in ("ask", "tray", "exit"):
            close_action = "ask"
        try:
            log_retention_days = int(raw.get("log_retention_days", DEFAULT_LOG_RETENTION_DAYS))
        except (TypeError, ValueError):
            log_retention_days = DEFAULT_LOG_RETENTION_DAYS
        log_retention_days = max(LOG_RETENTION_RANGE[0], min(LOG_RETENTION_RANGE[1], log_retention_days))

        auto_grid = upgrade_grid(raw.get("auto_stream_grid", DEFAULT_AUTO_GRID))
        workers = raw.get("download_workers", 2)
        split = raw.get("split_minutes", 0)
        if type(split) is not int or split not in (0, 30, 60):
            raise ValueError("导出分段设置无效")
        buffer = raw.get("preview_buffer", 0)
        hardware = raw.get("hardware_decode", False)
        timeout = raw.get("substream_timeout", DEFAULT_SUBSTREAM_TIMEOUT)
        first = raw.get("first_frame_timeout", 8)
        stall = raw.get("preview_stall_timeout", 20)
        if type(first) is not int or not 3 <= first <= 30 or type(stall) is not int or not 10 <= stall <= 120:
            raise ValueError("预览超时时间无效")
        options = {key: raw.get(key, True) for key in ("detect_streams", "remember_streams", "low_load_preview", "hide_motion_grid")}
        if (type(timeout) not in (int, float) or not 1 <= timeout <= 10 or round(timeout, 1) != timeout
                or any(type(value) is not bool for value in options.values())):
            raise ValueError("码流检测或低负载预览设置无效")
        if type(buffer) is not int or buffer not in (0, 1, 6, 15) or type(hardware) is not bool:
            raise ValueError("视频解码或预览缓冲设置无效")
        mode = raw.get("preview_mode", "balanced")
        if not isinstance(mode, str) or mode not in PREVIEW_LIMITS:
            raise ValueError("预览性能模式无效")
        if type(auto_grid) is not int or auto_grid not in AUTO_STREAM_GRIDS:
            raise ValueError("自动码流分屏设置无效")
        if type(workers) is not int or workers not in (1, 2):
            raise ValueError("下载并发设置无效")
        export_dir = str(raw.get("export_dir") or self.default_export_dir())
        capture_dir = str(raw.get("capture_dir") or self.default_capture_dir())
        saved_groups = raw.get("groups")
        groups = []
        if isinstance(saved_groups, list):
            groups = [name.strip() for name in saved_groups if isinstance(name, str) and name.strip()]
        theme = raw.get("theme", "dark")
        if theme not in ("dark", "light"):
            raise ValueError("界面主题无效")
        # Migrate legacy factory settings once, preserving custom layouts and explicit rules.
        if "theme" not in raw and not default_layout and (grid_size, stream_type, auto_grid) in (
            (16, 1, 9), (9, 1, 9)
        ):
            grid_size, stream_type, auto_grid = DEFAULT_GRID_SIZE, DEFAULT_STREAM, DEFAULT_AUTO_GRID
        return AppConfig(
            theme=theme,
            devices=devices,
            remember_grid=raw.get("remember_grid", True), layouts=layouts, default_layout=default_layout, auto_hd=auto_hd, hd_limit=hd_limit,
            tree_mode=tree_mode, first_frame_timeout=first, preview_stall_timeout=stall,
            channel_double_click=click, highlight_seconds=highlight, missing_channel=missing, **interaction,
            aspect_mode=aspect, views=views, favorites=favorites,
            patrol_seconds=seconds, patrol_targets=route,
            startup_view=startup if startup in [*targets, "last", "favorites"] else "",
            last_view=last if last in targets else "",
            groups=groups,
            default_group=default_group,
            grid_size=grid_size, auto_stream_grid=auto_grid, download_workers=workers, split_minutes=split, preview_mode=mode,
            suspend_live_on_playback=raw.get("suspend_live_on_playback", False),
            stream_type=stream_type, close_action=close_action,
            preview_buffer=buffer, hardware_decode=hardware, substream_timeout=timeout, **options,
            auto_connect_on_start=bool(raw.get("auto_connect_on_start", True)),
            connect_all_on_start=raw.get("connect_all_on_start") is True,
            log_retention_days=log_retention_days,
            export_dir=export_dir,
            capture_dir=capture_dir,
            open_password=str(raw.get("open_password") or ""),
            manage_password=str(raw.get("manage_password") or ""),
            wall_access_enabled=wall_access_enabled, account_mode=account_mode, viewers=viewers,
            wall_layouts=wall_layouts,
        )

    @staticmethod
    def _encode_config(cfg: AppConfig, *, include_local_paths: bool) -> bytes:
        walls = resolve_walls(cfg.wall_layouts, cfg.views)
        payload = {
            "grid_size": cfg.grid_size,
            "aspect_mode": cfg.aspect_mode,
            "layouts": [asdict(item) for item in cfg.layouts],
            "default_layout": cfg.default_layout, "remember_grid": cfg.remember_grid,
            "theme": cfg.theme,
            "auto_hd": cfg.auto_hd, "hd_limit": cfg.hd_limit,
            "channel_double_click": cfg.channel_double_click, "highlight_seconds": cfg.highlight_seconds,
            "locate_auto_page": cfg.locate_auto_page, "locate_priority": cfg.locate_priority,
            "sync_channel_tree": cfg.sync_channel_tree, "missing_channel": cfg.missing_channel,
            "views": [item.config_dict() for item in cfg.views],
            "favorites": [asdict(item) for item in cfg.favorites],
            "patrol_seconds": cfg.patrol_seconds, "patrol_targets": list(cfg.patrol_targets),
            "startup_view": cfg.startup_view,
            "last_view": cfg.last_view,
            "auto_stream_grid": cfg.auto_stream_grid,
            "download_workers": cfg.download_workers, "split_minutes": cfg.split_minutes,
            "preview_mode": cfg.preview_mode,
            "preview_buffer": cfg.preview_buffer,
            "substream_timeout": cfg.substream_timeout,
            "first_frame_timeout": cfg.first_frame_timeout, "preview_stall_timeout": cfg.preview_stall_timeout,
            "expand_new_groups": cfg.expand_new_groups, "expand_new_recorders": cfg.expand_new_recorders,
            "tree_mode": cfg.tree_mode, "compact_cameras": cfg.compact_cameras,
            "remember_selection": cfg.remember_selection, "show_device_ip": cfg.show_device_ip,
            "detect_streams": cfg.detect_streams,
            "remember_streams": cfg.remember_streams,
            "low_load_preview": cfg.low_load_preview,
            "hide_motion_grid": cfg.hide_motion_grid,
            "suspend_live_on_playback": cfg.suspend_live_on_playback,
            "groups": cfg.group_names(),
            "default_group": cfg.default_group,
            "stream_type": cfg.stream_type,
            "close_action": cfg.close_action,
            "auto_connect_on_start": cfg.auto_connect_on_start,
            "connect_all_on_start": cfg.connect_all_on_start,
            "log_retention_days": cfg.log_retention_days,
            "open_password": cfg.open_password,
            "manage_password": cfg.manage_password,
            "wall_access_enabled": cfg.wall_access_enabled,
            "account_mode": cfg.account_mode,
            "viewers": [asdict(u) for u in prune_grants(cfg.viewers, walls, cfg.devices)],
            "wall_layouts": [dict(wall.config_dict(), password_hash="" if cfg.account_mode else wall.password_hash)
                             for wall in walls],
            "devices": [asdict(device) for device in cfg.devices],
        }
        if include_local_paths:
            payload.update(export_dir=cfg.export_dir, capture_dir=cfg.capture_dir, hardware_decode=cfg.hardware_decode)
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    def save(self, cfg: AppConfig) -> None:
        self._save(cfg)

    def _save(self, cfg: AppConfig, *, create: bool = False) -> None:
        encoded = self._encode_config(cfg, include_local_paths=True)
        try:
            encrypted = _dpapi(hashlib.sha256(encoded).digest() + encoded, protect=True)
        except OSError as exc:
            raise OSError("Windows 无法加密配置，本次更改尚未保存。") from exc
        self.data_dir.mkdir(parents=True, exist_ok=True)
        _write_encrypted_config(self.config_path, _CONFIG_HEADER + encrypted, create=create)

    def export_portable(self, path: Path, cfg: AppConfig, password: str) -> None:
        if path.suffix.lower() != PORTABLE_CONFIG_SUFFIX:
            raise ValueError(f"配置备份文件须使用 {PORTABLE_CONFIG_SUFFIX} 扩展名。")
        cfg.validate_migration()
        payload = self._encode_config(cfg, include_local_paths=False)
        salt = os.urandom(_PORTABLE_SALT_SIZE)
        nonce = os.urandom(_PORTABLE_NONCE_SIZE)
        metadata = _PORTABLE_HEADER + salt + nonce
        if len(metadata) + len(payload) + 16 > _PORTABLE_MAX_SIZE:
            raise ValueError("配置文件超过 16 MB，无法导出。")
        encrypted = AESGCM(_portable_key(password, salt)).encrypt(nonce, payload, metadata)
        _write_encrypted_config(path, metadata + encrypted)

    def read_portable(self, path: Path, password: str) -> AppConfig:
        with path.open("rb") as file:
            content = file.read(_PORTABLE_MAX_SIZE + 1)
        if len(content) > _PORTABLE_MAX_SIZE:
            raise ValueError("配置文件超过 16 MB，无法导入。")
        salt_start = len(_PORTABLE_HEADER)
        nonce_start = salt_start + _PORTABLE_SALT_SIZE
        encrypted_start = nonce_start + _PORTABLE_NONCE_SIZE
        if not content.startswith(_PORTABLE_HEADER) or len(content) <= encrypted_start + 16:
            raise ValueError("请选择 QuickReplay 导出的加密配置备份（.qrconfig）。")
        salt = content[salt_start:nonce_start]
        nonce = content[nonce_start:encrypted_start]
        key = _portable_key(password, salt)
        try:
            payload = AESGCM(key).decrypt(nonce, content[encrypted_start:], content[:encrypted_start])
        except InvalidTag as exc:
            raise ValueError("迁移密码不正确，或备份文件已损坏。") from exc
        try:
            cfg = self._decode_config(payload)
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("备份中的配置数据无效。") from exc
        cfg.validate_migration()
        cfg.export_dir = str(self.default_export_dir())
        cfg.capture_dir = str(self.default_capture_dir())
        return cfg
