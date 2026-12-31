"""Offline validation of QuickReplay device lists. Never log source rows."""
from __future__ import annotations

import csv
from dataclasses import dataclass, field
from io import BytesIO, StringIO
from ipaddress import ip_address
from pathlib import Path
import re
import unicodedata
from zipfile import ZipFile

from app.config import DeviceConfig, VENDOR_PORTS
from app.hcnetsdk import stream_key_bytes

HEADERS = ("设备名称", "设备品牌", "IP或域名", "服务端口", "用户名", "密码", "分组", "列表类型", "启用", "网页管理地址", "备注", "码流解密密钥")
SHEET = "设备清单"
LIMIT = 1000
MAX_BYTES = 5 * 1024 * 1024
VENDORS = {"海康": "hikvision", "海康威视": "hikvision", "hikvision": "hikvision",
           "hik": "hikvision", "大华": "dahua", "大华股份": "dahua", "dahua": "dahua", "dh": "dahua"}
KINDS = {"": "auto", "自动识别": "auto", "自动": "auto", "录像机": "recorder",
         "摄像头": "camera", "单通道摄像头": "camera", "nvr": "recorder", "ipc": "camera",
         "auto": "auto", "recorder": "recorder", "camera": "camera", "dvr": "recorder", "cvr": "recorder"}
ENABLED = {"yes": True, "no": False, "": True, "是": True, "启用": True, "1": True, "true": True,
           "否": False, "禁用": False, "0": False, "false": False}


class ImportFormatError(ValueError):
    """A safe, user-facing error that does not include any file data."""


@dataclass
class ImportRow:
    number: int
    device: DeviceConfig | None = field(default=None, repr=False)
    error: str = ""
    duplicate: str = ""


def template_bytes(devices=()) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.worksheet.datavalidation import DataValidation

    book = Workbook()
    data = book.active
    data.title = SHEET
    guide = book.create_sheet("填写说明")
    for sheet in (data, guide):
        sheet.append(HEADERS)
        sheet.freeze_panes = "C2"
        sheet.sheet_view.showGridLines = False
        sheet.sheet_properties.pageSetUpPr.fitToPage = True
        sheet.sheet_properties.tabColor = "12675F"
        sheet.row_dimensions[1].height = 30
        for cell, width in zip(sheet[1], (23, 16, 27, 14, 16, 20, 18, 17, 10, 36, 30, 26)):
            dim = sheet.column_dimensions[cell.column_letter]
            dim.width = width
            dim.number_format = "@"
            cell.font = Font(name="微软雅黑", color="FFFFFF", bold=True)
            cell.fill = PatternFill("solid", fgColor="12675F" if cell.column in (2, 3) else "1B3553")
            cell.alignment = Alignment(horizontal="center", vertical="center")
    data.sheet_view.showGridLines = True
    for column, choices in (("B", "海康威视,大华"), ("H", "自动识别,录像机,摄像头"), ("I", "是,否")):
        rule = DataValidation(type="list", formula1=f'"{choices}"', allow_blank=True, showErrorMessage=True)
        rule.error = "请选择下拉列表中的值。"
        data.add_data_validation(rule)
        rule.add(f"{column}2:{column}{LIMIT + 1}")
    guide.append(["示例 · 仓库录像机", "海康威视", "192.0.2.10", "8000", "admin", "", "仓库", "录像机", "是", "", "使用导入窗口的统一密码"])
    guide.append(["示例 · 大门", "大华", "192.0.2.11", "37777", "admin", "", "门岗", "摄像头", "否", "https://192.0.2.11", "暂不启用"])
    for i, line in enumerate((
        "QuickReplay   /   设备导入填写说明",
        "只读取「设备清单」工作表，从第 2 行开始，每行一台。保留表头，单次最多 1000 台。此页示例不会导入。",
        "绿色表头必填。品牌选海康威视或大华，地址填 IP 或域名，不带协议和端口。服务端口留空时分别使用 8000、37777。",
        "用户名默认 admin。建议将密码列留空，在导入时统一填写。单行填写的密码优先，保留前后空格。请勿使用公式。",
        "分组留空使用导入时选中的分组，新分组自动创建。列表类型默认自动识别，启用默认是。设备名称留空时自动生成。",
        "网页管理地址可留空，或填写完整的 HTTP/HTTPS 地址，不含账号密码。同品牌、地址和服务端口的设备只保留第一条。",
        "仅海康填写码流解密密钥，可留空。支持 6 位字母或数字验证码、16 字节文本。按设备原值填写，区分大小写，无需补零。",
        "表格中的密码和密钥以明文保存，请妥善保管。导入只新增设备，不覆盖已有设备，不会立即批量连接。",
    ), 5):
        guide.merge_cells(start_row=i, start_column=1, end_row=i, end_column=len(HEADERS))
        cell = guide.cell(i, 1, line)
        cell.font = Font(name="微软雅黑", size=13 if i == 5 else 11, bold=i == 5, color="12675F" if i == 5 else "1B3553")
        cell.fill = PatternFill("solid", fgColor="E6F4F1" if i == 5 else "F3F6FA")
        cell.alignment = Alignment(indent=1, vertical="center")
        guide.row_dimensions[i].height = 32
    for row, device in enumerate(devices, 2):
        # Explicit allowlist. Never populate the password or stream key columns.
        values = (
            device.name, {"hikvision": "海康威视", "dahua": "大华"}[device.vendor],
            device.host, str(device.port), device.username, None, device.group,
            {"auto": "自动识别", "recorder": "录像机", "camera": "摄像头"}[device.device_kind],
            "是" if device.enabled else "否", device.web_url, device.remark, None,
        )
        for column, value in enumerate(values, 1):
            cell = data.cell(row, column, value)
            # Names and remarks beginning with '=' must stay literal text.
            cell.data_type = "s"
            cell.number_format = "@"
    stream = BytesIO()
    book.save(stream)
    return stream.getvalue()


# Match whole labels only. In particular, "username" is not "name" and
# the RTSP port is not a manufacturer's SDK port.
_ALIASES = {
    "设备名称": ("设备名", "名称", "name", "device name"),
    "设备品牌": ("品牌", "厂商", "设备厂商", "协议类型", "协议", "vendor", "brand", "device brand", "protocol", "protocol type", "manufacturer"),
    "IP或域名": ("设备IP", "IP地址", "设备地址", "地址", "IP", "host", "device ip", "ip address", "address", "IP/域名"),
    "服务端口": ("端口", "管理端口", "设备端口", "SDK端口", "port", "service port", "sdk port", "management port"),
    "用户名": ("账号", "登录账号", "登录用户名", "username", "user", "account", "login account"),
    "密码": ("登录密码", "设备密码", "password", "pwd", "login password"),
    "分组": ("组名", "设备分组", "group", "group name"),
    "列表类型": ("设备类型", "device kind", "device type", "kind"),
    "启用": ("是否启用", "enabled", "enable"),
    "网页管理地址": ("管理网址", "网页地址", "web url"),
    "备注": ("说明", "remark", "remarks", "note", "notes"),
    "码流解密密钥": ("码流密钥", "验证码", "stream key"),
}


def _label(text):
    label = unicodedata.normalize("NFKC", text).casefold()
    label = re.sub(r"[\s_*-]+", "", label)
    return re.sub(r"\((?:必填|选填|可选|required|optional)\)$", "", label)


_HEADER_MAP = {_label(label): field for field, aliases in _ALIASES.items() for label in (field, *aliases)}
_IGNORED = {_label(label) for label in ("序号", "通道号", "通道名称", "RTSP端口", "channel no", "channel name", "rtsp port")}


def _map_headers(columns):
    positions = {}
    for i, column in enumerate(columns):
        label = _label(column)
        if label in _IGNORED:
            continue
        field = _HEADER_MAP.get(label)
        if not field:
            raise ImportFormatError(f"第 {i+1} 列表头为空或无法识别，请核对模板。")
        if field in positions:
            raise ImportFormatError(f"表头重复：{field}（第 {positions[field]+1}、{i+1} 列）。")
        positions[field] = i
    if not {"设备品牌", "IP或域名"} <= positions.keys():
        raise ImportFormatError("表头须包含设备品牌和 IP 或域名。")
    return positions


def _excel_rows(content):
    from openpyxl import DEFUSEDXML, load_workbook

    if not DEFUSEDXML:
        raise ImportError("defusedxml")

    with ZipFile(BytesIO(content)) as archive:
        if len(archive.filelist) > 500 or sum(f.file_size for f in archive.filelist) > 24 * 1024 * 1024:
            raise ImportFormatError("Excel 文件解压后过大，请用空白模板重新填写。")
    book = load_workbook(BytesIO(content), read_only=True, keep_links=False, data_only=False)
    try:
        if SHEET in book.sheetnames:
            sheet = book[SHEET]
        elif len(book.worksheets) == 1 and book.worksheets[0].sheet_state == "visible":
            sheet = book.worksheets[0]
        else:
            raise ImportFormatError("存在多张工作表时，请将要导入的工作表命名为「设备清单」。")
        sheet.reset_dimensions()
        for row in sheet.iter_rows():
            if any(c.data_type in ("f", "e") for c in row):
                yield None
            else:
                yield [c.value if c.value is not None else "" for c in row]
    finally:
        book.close()


def _valid_host(host):
    try:
        ip_address(host)
        return "%" not in host
    except ValueError:
        if not host or len(host) > 253 or re.fullmatch(r"[\d.]+", host):
            return False
        try:
            domain = host.encode("idna").decode()
        except UnicodeError:
            return False
        return all(re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", part)
                   for part in domain.split("."))


def _device(values, group, common_password):
    from app.ui.device_dialog import device_management_url

    name, brand, host, port, user, _, folder, kind, enabled, url, note = (v.strip() for v in values[:-1])
    vendor = VENDORS.get(brand.lower())
    if not vendor:
        raise ImportFormatError("品牌请选择海康威视或大华")
    if not _valid_host(host):
        raise ImportFormatError("请填写正确的 IP 或域名，不含协议、路径和端口")
    if port and (not re.fullmatch("[0-9]{1,5}", port) or not 1 <= int(port) <= 65535):
        raise ImportFormatError("服务端口应为 1 至 65535 的整数")
    password = values[5] or common_password
    key = values[-1]
    try:
        stream_key_bytes(key, vendor)
    except ValueError as exc:
        raise ImportFormatError(str(exc)) from exc
    if kind.lower() not in KINDS:
        raise ImportFormatError("列表类型请选择自动识别、录像机或摄像头")
    if enabled.lower() not in ENABLED:
        raise ImportFormatError("启用请选择是或否")
    if url and device_management_url("", url).isEmpty():
        raise ImportFormatError("网页管理地址应为不含账号密码的 HTTP 或 HTTPS 地址")
    device = DeviceConfig(name=name, vendor=vendor, host=host, port=int(port) if port else VENDOR_PORTS[vendor],
                          username=user or "admin", password=password, stream_key=key, group=folder or group,
                          device_kind=KINDS[kind.lower()], enabled=ENABLED[enabled.lower()], web_url=url, remark=note)
    if not name:
        device.name = device.display_name
    return device


def _validate(rows, existing, group, common_password):
    header = next(rows, None)
    columns = [str(s).strip() for s in (header or [])]
    while columns and not columns[-1]:
        columns.pop()
    positions = _map_headers(columns)
    known = {d.endpoint: "已存在" for d in existing}
    results = []
    key_index = positions.get("码流解密密钥")
    for number, row in enumerate(rows, 2):
        if number > LIMIT + 1:
            raise ImportFormatError(f"单次最多导入 {LIMIT} 行，请分批导入。")
        if row is None or (key_index is not None and key_index < len(row) and not isinstance(row[key_index], str)):
            results.append(ImportRow(number, error="存在公式、错误值或非文本密钥，请改为文本"))
            continue
        row = [str(value) for value in row]
        if not any(value.strip() for value in row):
            continue
        if any(row[len(columns):]) or any("\x00" in x or len(x) > 2048 for x in row):
            results.append(ImportRow(number, error="多余列、无效字符或字段过长"))
            continue
        try:
            fields = {name: row[pos] for name, pos in positions.items() if pos < len(row)}
            dev = _device([fields.get(name, "") for name in HEADERS], group, common_password)
        except ImportFormatError as exc:
            results.append(ImportRow(number, error=str(exc)))
            continue
        duplicate = known.get(dev.endpoint, "")
        if not duplicate and not dev.password:
            results.append(ImportRow(number, error="请填写单行密码或统一密码"))
            continue
        if not duplicate:
            known[dev.endpoint] = f"与第 {number} 行重复"
        results.append(ImportRow(number, dev, duplicate=duplicate))
    if not results:
        raise ImportFormatError("设备清单为空，请从第 2 行开始填写。")
    return results


def read_devices(path: Path, existing, group: str, common_password: str = ""):
    with path.open("rb") as source:
        content = source.read(MAX_BYTES + 1)
    if len(content) > MAX_BYTES:
        raise ImportFormatError("导入文件不能超过 5 MB。")
    if path.suffix.lower() == ".csv":
        try:
            text = content.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = content.decode("gb18030")
        return _validate(csv.reader(StringIO(text, newline=""), strict=True), existing, group, common_password)
    if path.suffix.lower() != ".xlsx":
        raise ImportFormatError("请选择 .xlsx 或 .csv 文件。")
    rows = _excel_rows(content)
    try:
        return _validate(rows, existing, group, common_password)
    finally:
        rows.close()
