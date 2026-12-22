"""一键打包 QuickReplay Windows 目录版并生成 ZIP。

    python build.py          清理并构建目录版和 ZIP
    python build.py --clean  仅清理构建缓存和目录产物
"""

import argparse
import io
import json
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from zipfile import BadZipFile, ZIP_DEFLATED, ZipFile

from app.app_info import release_info


ROOT = Path(__file__).resolve().parent
SPEC = ROOT / "QuickReplay.spec"
BUILD = ROOT / "build"
DIST = ROOT / "dist"
APP_DIR = DIST / "QuickReplay"
DEPENDENCIES = {
    "openpyxl": "openpyxl==3.1.5",
    "defusedxml": "defusedxml==0.7.1",
    "PyInstaller": "PyInstaller==6.22.0",
    "PySide6": "PySide6==6.12.1",
    "imageio_ffmpeg": "imageio-ffmpeg==0.8.2",
    "cryptography": "cryptography==51.0.1",
}


def emit(text: str) -> None:
    """Write UTF-8 so CI logs keep the Chinese self-test messages readable."""
    data = (text + "\n").encode("utf-8", "replace")
    try:
        sys.stderr.buffer.write(data)
        sys.stderr.buffer.flush()
    except (AttributeError, OSError):
        print(text, file=sys.stderr)


def emit_self_test_logs(root: Path) -> None:
    logs = root / "Data" / "logs"
    for path in sorted(logs.glob("*.log")) if logs.is_dir() else ():
        emit(f"[build] {path.name}")
        emit(path.read_text(encoding="utf-8", errors="replace").rstrip())


def run(*command: str) -> None:
    print(f"[build] > {subprocess.list2cmdline(command)}", flush=True)
    subprocess.run(command, cwd=ROOT, check=True)


def check_prerequisites() -> str:
    for path in (SPEC, ROOT / "README.md", ROOT / "app" / "assets" / "quickreplay.ico",
                 ROOT / "sdk" / "hikvision-6.1.11.40" / "HCNetSDK.dll",
                 ROOT / "sdk" / "dahua" / "dhnetsdk.dll"):
        if not path.is_file():
            raise FileNotFoundError(f"缺少构建文件 {path}")

    venv_python = ROOT / ".venv" / "Scripts" / "python.exe"
    python = str(venv_python) if venv_python.is_file() else sys.executable
    probe = (
        "import importlib.util, json, sys, sysconfig; "
        "print(json.dumps([sysconfig.get_platform(), "
        "[name for name in sys.argv[1:] if importlib.util.find_spec(name) is None]]))"
    )
    platform, missing = json.loads(subprocess.check_output([python, "-c", probe, *DEPENDENCIES], cwd=ROOT))
    if platform != "win-amd64":
        raise ValueError("请使用 Windows x64 Python 打包。")
    if missing:
        requirements = [DEPENDENCIES[name] for name in missing]
        uv = shutil.which("uv")
        if uv:
            run(uv, "pip", "install", "--python", python, *requirements)
        else:
            pip_check = subprocess.run([python, "-m", "pip", "--version"],
                                       cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if pip_check.returncode:
                run(python, "-m", "ensurepip", "--upgrade")
            run(python, "-m", "pip", "install", *requirements)
    return python


def clean() -> None:
    targets = (BUILD / "QuickReplay", APP_DIR)
    for path in (BUILD, DIST, *targets):
        if path.is_symlink() or path.is_junction() or path.resolve() != path:
            raise ValueError(f"构建路径指向其他位置：{path}")
        if path.exists() and not path.is_dir():
            raise ValueError(f"构建路径不是目录：{path}")
    data_dir = APP_DIR / "Data"
    if (data_dir.is_symlink() or data_dir.is_junction()
            or (data_dir.exists() and (not data_dir.is_dir() or any(data_dir.iterdir())))):
        raise ValueError(f"构建目录中有运行数据，请先移到其他位置：{data_dir}")
    app_info = APP_DIR / "app_info.json"
    if app_info.exists() or app_info.is_symlink() or app_info.is_junction():
        raise ValueError(f"构建目录中有运行配置，请先移到其他位置：{app_info}")
    for path in targets:
        if path.is_dir():
            print(f"[build] 清理 {path}", flush=True)
            shutil.rmtree(path)


def build() -> None:
    _, version, _ = release_info(ROOT / "app_info.json")

    python = check_prerequisites()
    clean()
    run(python, "-m", "PyInstaller", "--noconfirm", "--workpath", str(BUILD), "--distpath", str(DIST), str(SPEC))
    executable = APP_DIR / "QuickReplay.exe"
    if not executable.is_file() or not (APP_DIR / "_internal").is_dir():
        raise FileNotFoundError("构建完成但未找到 QuickReplay.exe 或 _internal 运行组件。")
    (APP_DIR / "Data").mkdir(exist_ok=True)
    readme = APP_DIR / "README.md"
    shutil.copyfile(ROOT / "README.md", readme)

    archive = DIST / f"QuickReplay-{version}-windows-x64.zip"
    with NamedTemporaryFile(dir=DIST, suffix=".zip", delete=False) as file:
        temporary = Path(file.name)
    try:
        with ZipFile(temporary, "w", compression=ZIP_DEFLATED) as package:
            package.mkdir("QuickReplay/Data/")
            for path in (executable, readme, *sorted((APP_DIR / "_internal").rglob("*"))):
                if path.is_file():
                    package.write(path, path.relative_to(DIST))
        # Do not replace the last good archive until the extracted copy runs.
        with TemporaryDirectory(prefix="quickreplay-check-") as folder:
            with ZipFile(temporary) as package:
                package.extractall(folder)
            extracted = Path(folder) / "QuickReplay"
            data = extracted / "Data"
            if not data.is_dir() or any(data.iterdir()):
                raise ValueError("发布包必须包含空 Data 目录")
            command = [str(extracted / executable.name), "--self-test"]
            print(f"[build] > {subprocess.list2cmdline(command)}", flush=True)
            try:
                subprocess.run(command, cwd=extracted, check=True, timeout=90,
                               creationflags=subprocess.CREATE_NO_WINDOW)
            except subprocess.CalledProcessError as exc:
                emit(f"[build] 自检退出码 {exc.returncode}，解压目录：{extracted}")
                emit_self_test_logs(extracted)
                raise
            except subprocess.TimeoutExpired:
                emit(f"[build] 自检超时，解压目录：{extracted}")
                emit_self_test_logs(extracted)
                raise
            print("[build] ZIP 解压自检通过")
        temporary.replace(archive)
    finally:
        temporary.unlink(missing_ok=True)

    print(f"[build] 目录：{APP_DIR}")
    print(f"[build] ZIP：{archive}（{archive.stat().st_size / 1024**2:.1f} MiB）")


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(errors="backslashreplace")
    parser = argparse.ArgumentParser(description="打包 QuickReplay Windows 目录版及 ZIP")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--clean", action="store_true", help="仅清理构建缓存和目录产物")
    mode.add_argument("--prepare", action="store_true", help="校验发布信息并准备构建依赖，不清理或生成发布包")
    args = parser.parse_args()
    try:
        if args.clean:
            clean()
        elif args.prepare:
            _, version, _ = release_info(ROOT / "app_info.json")
            check_prerequisites()
            print(f"[build] QuickReplay {version} 构建依赖检查通过")
        else:
            build()
    except (OSError, ValueError, BadZipFile, subprocess.SubprocessError) as exc:
        emit(f"[build] 失败：{exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
