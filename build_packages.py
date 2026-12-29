"""Build clean portable Web package and standalone Windows Desktop Client for PerfScope."""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

from server import __version__
from server.adb_manager import find_adb_binary


ROOT = Path(__file__).resolve().parent
DIST = ROOT / "dist"
BUILD = ROOT / "build"
VENV = ROOT / ".build_venv"

ADB_RUNTIME_FILES = (
    "adb.exe",
    "AdbWinApi.dll",
    "AdbWinUsbApi.dll",
    "libwinpthread-1.dll",
)


def _locate_adb_dir() -> Path:
    adb_exe = Path(find_adb_binary())
    if adb_exe.is_file():
        return adb_exe.parent
    for env_key in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        root = os.environ.get(env_key, "").strip()
        if root:
            candidate = Path(root) / "platform-tools"
            if (candidate / "adb.exe").is_file():
                return candidate
    raise FileNotFoundError(
        "Could not locate adb.exe to bundle into packages. "
        "Please add Android platform-tools to PATH, or set PERFSCOPE_ADB / ANDROID_HOME."
    )


def _copy_adb_runtime(target_dir: Path) -> None:
    src_dir = _locate_adb_dir()
    dst = target_dir / "platform-tools"
    dst.mkdir(parents=True, exist_ok=True)
    for fname in ADB_RUNTIME_FILES:
        src = src_dir / fname
        if src.is_file():
            shutil.copy2(src, dst / fname)
    if not (dst / "adb.exe").is_file():
        raise FileNotFoundError(f"adb.exe missing after copy from {src_dir}")


def _zip_directory(folder: Path, zip_path: Path) -> Path:
    if zip_path.exists():
        zip_path.unlink()
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        base = folder.parent
        for path in sorted(folder.rglob("*")):
            if path.is_file():
                zf.write(path, arcname=str(path.relative_to(base)))
    return zip_path


def build_web_package() -> tuple[Path, Path]:
    name = f"PerfScope-Web-v{__version__}"
    out_dir = DIST / name
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    # 1. Server Python package (excluding __pycache__)
    shutil.copytree(
        ROOT / "server",
        out_dir / "server",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
    )

    # 2. Static web frontend (zero-CDN offline assets)
    shutil.copytree(ROOT / "web", out_dir / "web")

    # 3. Pre-built on-device 60fps DEX agent
    (out_dir / "agent").mkdir(parents=True, exist_ok=True)
    shutil.copy2(ROOT / "agent" / "perfscope-agent.dex", out_dir / "agent" / "perfscope-agent.dex")

    # 4. Bundled portable ADB platform-tools
    _copy_adb_runtime(out_dir)

    # 5. Launchers, requirements & docs
    for fname in ("start_perfscope.bat", "requirements.txt", "README.md"):
        shutil.copy2(ROOT / fname, out_dir / fname)

    # Empty data folder placeholder
    (out_dir / "data").mkdir(exist_ok=True)

    zip_path = _zip_directory(out_dir, DIST / f"{name}.zip")
    print(f"[WEB] Folder : {out_dir}")
    print(f"[WEB] Zip    : {zip_path} ({zip_path.stat().st_size / (1024 * 1024):.2f} MB)")
    return out_dir, zip_path


def _ensure_build_venv() -> Path:
    py_venv = VENV / "Scripts" / "python.exe"
    if not py_venv.is_file():
        print("[DESKTOP] Creating isolated build venv at .build_venv ...")
        subprocess.run([sys.executable, "-m", "venv", str(VENV)], check=True)

    # Check if pyinstaller & pywebview & websockets are installed in .build_venv
    check = subprocess.run(
        [str(py_venv), "-c", "import PyInstaller, webview, websockets"],
        capture_output=True,
        text=True,
    )
    if check.returncode != 0:
        print("[DESKTOP] Installing websockets, pywebview, pyinstaller into isolated .build_venv ...")
        subprocess.run(
            [str(py_venv), "-m", "pip", "install", "--upgrade", "pip"],
            check=True,
        )
        subprocess.run(
            [str(py_venv), "-m", "pip", "install", "websockets>=12.0", "pywebview>=5.0", "pyinstaller>=6.0"],
            check=True,
        )
    return py_venv


def build_desktop_package() -> tuple[Path, Path]:
    py_venv = _ensure_build_venv()
    ico_path = ROOT / "assets" / "perfscope.ico"
    manifest_path = ROOT / "assets" / "PerfScope.manifest"
    if not ico_path.is_file():
        subprocess.run([sys.executable, str(ROOT / "build_icon.py")], check=True)

    stage_adb = BUILD / "stage_platform_tools"
    if stage_adb.exists():
        shutil.rmtree(stage_adb)
    _copy_adb_runtime(stage_adb)
    adb_bundle_dir = stage_adb / "platform-tools"

    name = f"PerfScope-Desktop-v{__version__}"
    out_dir = DIST / name
    if out_dir.exists():
        shutil.rmtree(out_dir)

    pyi_dist = BUILD / "pyi_dist"
    pyi_work = BUILD / "pyi_work"
    if pyi_dist.exists():
        shutil.rmtree(pyi_dist)

    cmd = [
        str(py_venv),
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onedir",
        "--windowed",
        "--name",
        "PerfScope",
        "--icon",
        str(ico_path),
        "--manifest",
        str(manifest_path),
        "--distpath",
        str(pyi_dist),
        "--workpath",
        str(pyi_work),
        "--specpath",
        str(BUILD),
        "--add-data",
        f"{ROOT / 'web'}{os.pathsep}web",
        "--add-data",
        f"{ROOT / 'agent' / 'perfscope-agent.dex'}{os.pathsep}agent",
        "--add-data",
        f"{adb_bundle_dir}{os.pathsep}platform-tools",
        "--collect-all",
        "webview",
        "--hidden-import",
        "websockets.asyncio.server",
        "--hidden-import",
        "websockets.legacy",
        "--hidden-import",
        "clr",
        "--hidden-import",
        "pythonnet",
        str(ROOT / "desktop_app.py"),
    ]
    print("[DESKTOP] Running PyInstaller ...")
    subprocess.run(cmd, cwd=str(ROOT), check=True)

    built_app = pyi_dist / "PerfScope"
    shutil.move(str(built_app), str(out_dir))

    # Add desktop quick-start README
    (out_dir / "README_Desktop.txt").write_text(
        f"PerfScope v{__version__} 独立桌面客户端 (Windows)\n"
        "=============================================\n"
        "1. 免安装 Python、免安装 Android SDK，直接双击 PerfScope.exe 启动。\n"
        "2. 支持有线 / 无线 ADB 即插即用、实时帧率/功耗/温控监测与 60fps 低延迟投屏控屏。\n"
        "3. 录制数据、截图与浏览器配置自动保存在同级 data\\ 目录中。\n"
        "4. 关闭桌面窗口时自动停止投屏、保存录制并释放全部后台进程。\n",
        encoding="utf-8",
    )

    zip_path = _zip_directory(out_dir, DIST / f"{name}.zip")
    print(f"[DESKTOP] Folder : {out_dir}")
    print(f"[DESKTOP] Zip    : {zip_path} ({zip_path.stat().st_size / (1024 * 1024):.2f} MB)")
    return out_dir, zip_path


def main() -> int:
    parser = argparse.ArgumentParser(description="Package PerfScope Web and Desktop distributions")
    parser.add_argument("--web-only", action="store_true")
    parser.add_argument("--desktop-only", action="store_true")
    args = parser.parse_args()

    DIST.mkdir(parents=True, exist_ok=True)
    if not args.desktop_only:
        build_web_package()
    if not args.web_only:
        build_desktop_package()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
