"""Portable path resolution for both source/web runs and PyInstaller frozen desktop builds."""

from __future__ import annotations

import sys
from pathlib import Path


def get_bundle_dir() -> Path:
    """Return directory containing read-only bundled assets (`web/`, `agent/`, `platform-tools/`)."""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS).resolve()  # type: ignore[attr-defined]
    return Path(__file__).resolve().parent.parent


def get_app_dir() -> Path:
    """Return writable application directory (`data/`, user logs/screenshots)."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def get_web_dir() -> Path:
    return get_bundle_dir() / "web"


def get_data_dir() -> Path:
    return get_app_dir() / "data"


def get_agent_dex_path() -> Path:
    return get_bundle_dir() / "agent" / "perfscope-agent.dex"
