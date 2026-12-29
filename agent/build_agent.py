"""Build perfscope-agent.dex using JDK 17+ and Android SDK (android.jar + d8)."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

AGENT_DIR = Path(__file__).resolve().parent
SRC_FILE = AGENT_DIR / "src" / "com" / "perfscope" / "agent" / "Main.java"
BUILD_DIR = AGENT_DIR / "build"
OUT_DEX = AGENT_DIR / "perfscope-agent.dex"


def _find_javac() -> Path:
    java_home = os.environ.get("JAVA_HOME", "").strip()
    exe = "javac.exe" if os.name == "nt" else "javac"
    if java_home:
        candidate = Path(java_home) / "bin" / exe
        if candidate.is_file():
            return candidate
    found = shutil.which("javac")
    if found:
        return Path(found)
    raise FileNotFoundError("javac not found. Please install JDK 17+ and set JAVA_HOME or PATH.")


def _find_android_sdk() -> Path:
    for key in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        val = os.environ.get(key, "").strip()
        if val and Path(val).is_dir():
            return Path(val)
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA", "")
        if local_app:
            candidate = Path(local_app) / "Android" / "Sdk"
            if candidate.is_dir():
                return candidate
    else:
        for candidate in (Path.home() / "Android" / "Sdk", Path.home() / "Library" / "Android" / "sdk"):
            if candidate.is_dir():
                return candidate
    raise FileNotFoundError("Android SDK not found. Please set ANDROID_HOME or ANDROID_SDK_ROOT.")


def _pick_latest(paths: list[Path], label: str) -> Path:
    if not paths:
        raise FileNotFoundError(f"Could not find {label} in Android SDK.")
    return sorted(paths, key=lambda p: p.parent.name, reverse=True)[0]


def main() -> None:
    javac = _find_javac()
    sdk_root = _find_android_sdk()
    android_jar = _pick_latest(list((sdk_root / "platforms").glob("android-*/android.jar")), "android.jar")
    d8_name = "d8.bat" if os.name == "nt" else "d8"
    d8_bin = _pick_latest(list((sdk_root / "build-tools").glob(f"*/{d8_name}")), d8_name)

    if BUILD_DIR.exists():
        shutil.rmtree(BUILD_DIR)
    classes_dir = BUILD_DIR / "classes"
    dex_dir = BUILD_DIR / "dex"
    classes_dir.mkdir(parents=True, exist_ok=True)
    dex_dir.mkdir(parents=True, exist_ok=True)

    print(f"1/2 Compiling Main.java with {javac.name} (target {android_jar.parent.name})...")
    subprocess.run(
        [
            str(javac),
            "-source", "8",
            "-target", "8",
            "-Xlint:-options",
            "-encoding", "UTF-8",
            "-bootclasspath", str(android_jar),
            "-d", str(classes_dir),
            str(SRC_FILE),
        ],
        check=True,
    )

    class_files = [str(p) for p in classes_dir.rglob("*.class")]
    print(f"2/2 Dexing {len(class_files)} class files with {d8_bin.parent.name}/{d8_bin.name}...")
    env = dict(os.environ)
    env.setdefault("JAVA_HOME", str(javac.parent.parent))
    d8_cmd = (["cmd", "/c", str(d8_bin)] if os.name == "nt" else [str(d8_bin)]) + [
        "--min-api", "26",
        "--lib", str(android_jar),
        "--output", str(dex_dir),
        *class_files,
    ]
    subprocess.run(d8_cmd, env=env, check=True)

    built_dex = dex_dir / "classes.dex"
    shutil.copy2(built_dex, OUT_DEX)
    print(f"SUCCESS: {OUT_DEX} ({OUT_DEX.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
