from pathlib import Path
import json

import imageio_ffmpeg
import PySide6
from PyInstaller.config import CONF
from PyInstaller.utils.hooks import copy_metadata
from PyInstaller.utils.win32.versioninfo import (
    FixedFileInfo, StringFileInfo, StringStruct, StringTable, VarFileInfo, VarStruct,
    VSVersionInfo,
)


root = Path(SPECPATH)
app_info = json.loads((root / "app_info.json").read_text(encoding="utf-8-sig"))
title = app_info["title"].strip()
version = app_info["version"].strip()
if not title:
    raise ValueError("app_info.json title must be nonempty")
parts = tuple(map(int, version.split(".")))
if not 1 <= len(parts) <= 4 or any(not 0 <= part <= 65535 for part in parts):
    raise ValueError("app_info.json version must contain one to four Windows version numbers")
version_numbers = parts + (0,) * (4 - len(parts))
build_info = Path(CONF["workpath"]) / "_quickreplay_build_info.py"
build_info.write_text(f"TITLE = {title!r}\nVERSION = {version!r}\n", encoding="utf-8")

ffmpeg_dir = Path(imageio_ffmpeg.__file__).resolve().parent / "binaries"
ffmpeg_binaries = sorted(ffmpeg_dir.glob("ffmpeg-win-x86_64-*.exe"))
if len(ffmpeg_binaries) != 1:
    raise RuntimeError("Install a Windows x64 imageio-ffmpeg wheel before packaging")
version_info = VSVersionInfo(
    ffi=FixedFileInfo(filevers=version_numbers, prodvers=version_numbers, OS=0x40004, fileType=1),
    kids=[
        StringFileInfo([StringTable("080404B0", [
            StringStruct("FileDescription", title),
            StringStruct("FileVersion", version),
            StringStruct("InternalName", "QuickReplay"),
            StringStruct("OriginalFilename", "QuickReplay.exe"),
            StringStruct("ProductName", title),
            StringStruct("ProductVersion", version),
        ])]),
        VarFileInfo([VarStruct("Translation", [0x0804, 1200])]),
    ],
)

analysis = Analysis(
    [str(root / "main.py")],
    pathex=[str(build_info.parent)],
    datas=[
        (str(root / "app" / "assets"), "assets"),
        (str(Path(PySide6.__file__).parent / "translations" / "qtbase_zh_CN.qm"), "PySide6/translations"),
        (str(root / "sdk" / "hikvision-6.1.11.40"), "sdk/hikvision-6.1.11.40"),
        *((str(path), "sdk/dahua") for path in (root / "sdk" / "dahua").iterdir() if path.is_file()),
    ],
    excludes=["imageio_ffmpeg"],
    hiddenimports=["PySide6.QtSvg", "_quickreplay_build_info"],
)

# Keep license and supply-chain files together without shipping wheel install records.
runtime_data = [(dest, src, kind) for dest, src, kind in analysis.datas
                if not Path(dest).parts[0].endswith(".dist-info")]
for package in ("imageio-ffmpeg", "PySide6-Essentials", "shiboken6", "cryptography"):
    for source, directory in copy_metadata(package):
        for file in Path(source).rglob("*"):
            relative = file.relative_to(source)
            if file.is_file() and relative.parts[0] in {"licenses", "sboms"}:
                runtime_data.append((str(Path("licenses") / package / relative), str(file), "DATA"))
runtime_data.append(("tools/ffmpeg.exe", str(ffmpeg_binaries[0]), "DATA"))

exe = EXE(
    PYZ(analysis.pure),
    analysis.scripts,
    [],
    exclude_binaries=True,
    name="QuickReplay",
    console=False,
    upx=False,
    icon=str(root / "app" / "assets" / "quickreplay.ico"),
    version=version_info,
)

release = COLLECT(
    exe,
    analysis.binaries,
    runtime_data,
    upx=False,
    name="QuickReplay",
)
