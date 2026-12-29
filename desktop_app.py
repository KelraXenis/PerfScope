"""PerfScope Standalone Windows Desktop Client (Edge WebView2 + Local Telemetry/Mirror Engine)."""

from __future__ import annotations

import argparse
import asyncio
import ctypes
import json
import os
import socket
import sys
import threading
import time
import urllib.request
from ctypes import wintypes
from pathlib import Path
from typing import Tuple

from server import __version__
from server.main import run_server
from server.paths import get_app_dir, get_data_dir, get_web_dir


def _enable_windows_per_monitor_v2_dpi() -> float:
    """Enable Windows Per-Monitor V2 DPI awareness before any Win32/WinForms/WebView2 init."""
    if os.name != "nt":
        return 1.0
    try:
        user32 = ctypes.windll.user32
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = (DPI_AWARENESS_CONTEXT)-4
        if hasattr(user32, "SetProcessDpiAwarenessContext"):
            user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        else:
            try:
                ctypes.windll.shcore.SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE
            except Exception:
                user32.SetProcessDPIAware()
    except Exception:
        pass
    try:
        dpi = ctypes.windll.user32.GetDpiForSystem()
        return max(1.0, float(dpi) / 96.0)
    except Exception:
        return 1.0


def _compute_initial_window_geometry(scale: float) -> Tuple[int, int, int, int]:
    """Compute logical (width, height, min_w, min_h) adapted to monitor DPI & work area."""
    logical_work_w, logical_work_h = 1600, 960
    if os.name == "nt":
        try:
            rect = wintypes.RECT()
            # SPI_GETWORKAREA = 0x0030 (physical pixels when PerMonitorV2 aware)
            if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0):
                phys_w = max(640, rect.right - rect.left)
                phys_h = max(480, rect.bottom - rect.top)
                logical_work_w = max(640, int(round(phys_w / max(1.0, scale))))
                logical_work_h = max(480, int(round(phys_h / max(1.0, scale))))
        except Exception:
            pass

    target_w = min(1440, max(960, int(round(logical_work_w * 0.88))))
    target_h = min(900, max(620, int(round(logical_work_h * 0.90))))
    target_w = min(target_w, max(640, logical_work_w - 24))
    target_h = min(target_h, max(480, logical_work_h - 24))
    min_w = min(960, target_w)
    min_h = min(620, target_h)
    return target_w, target_h, min_w, min_h


def _is_port_free(host: str, port: int) -> bool:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind((host, port))
            return True
    except OSError:
        return False


def _pick_free_port(host: str, preferred: int) -> int:
    if _is_port_free(host, preferred):
        return preferred
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((host, 0))
        return int(s.getsockname()[1])


def _allocate_ports(host: str, preferred_http: int = 18765, preferred_ws: int = 18766) -> Tuple[int, int]:
    http_port = _pick_free_port(host, preferred_http)
    ws_port = _pick_free_port(host, preferred_ws if preferred_ws != http_port else preferred_ws + 1)
    while ws_port == http_port:
        ws_port = _pick_free_port(host, 0)
    return http_port, ws_port


def _start_backend_thread(
    host: str, http_port: int, ws_port: int
) -> Tuple[threading.Thread, threading.Event, threading.Event, list]:
    stop_signal = threading.Event()
    ready_event = threading.Event()
    errors: list = []

    def _runner() -> None:
        try:
            asyncio.run(
                run_server(
                    host=host,
                    http_port=http_port,
                    ws_port=ws_port,
                    open_browser=False,
                    stop_signal=stop_signal,
                    ready_event=ready_event,
                )
            )
        except Exception as exc:
            errors.append(exc)
            ready_event.set()

    th = threading.Thread(target=_runner, name="perfscope-backend", daemon=True)
    th.start()
    return th, stop_signal, ready_event, errors


def _wait_http_ready(url: str, timeout_s: float = 8.0) -> dict:
    deadline = time.monotonic() + timeout_s
    last_err = None
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"{url}/api/status", timeout=1.5) as resp:
                if resp.status == 200:
                    return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            last_err = exc
            time.sleep(0.1)
    raise RuntimeError(f"PerfScope backend failed to start: {last_err}")


def main() -> int:
    parser = argparse.ArgumentParser(description="PerfScope Desktop Client")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18765)
    parser.add_argument("--ws-port", type=int, default=18766)
    parser.add_argument("--smoke-test", action="store_true", help="Verify server + WebView module then exit")
    args = parser.parse_args()

    # Enable Per-Monitor V2 HiDPI awareness BEFORE any WinForms / WebView2 initialization
    dpi_scale = _enable_windows_per_monitor_v2_dpi()
    win_w, win_h, min_w, min_h = _compute_initial_window_geometry(dpi_scale)

    # Ensure writable data directory exists next to executable
    data_dir = get_data_dir()
    data_dir.mkdir(parents=True, exist_ok=True)
    storage_dir = data_dir / "webview_profile"
    storage_dir.mkdir(parents=True, exist_ok=True)

    http_port, ws_port = _allocate_ports(args.host, args.port, args.ws_port)
    url = f"http://{args.host}:{http_port}"

    th, stop_signal, ready_event, errors = _start_backend_thread(args.host, http_port, ws_port)
    ready_event.wait(timeout=10.0)
    if errors:
        raise errors[0]

    status = _wait_http_ready(url, timeout_s=8.0)

    if args.smoke_test:
        import webview  # noqa: F401

        assert (get_web_dir() / "index.html").is_file(), "index.html missing"
        print(
            json.dumps(
                {
                    "ok": True,
                    "version": status.get("version"),
                    "http_port": http_port,
                    "ws_port": ws_port,
                    "dpi_scale": round(dpi_scale, 2),
                    "window_logical": [win_w, win_h],
                    "adb_bin": status.get("adb_bin"),
                    "active_serial": status.get("active_serial"),
                    "app_dir": str(get_app_dir()),
                },
                ensure_ascii=False,
            )
        )
        stop_signal.set()
        th.join(timeout=3.0)
        return 0

    try:
        import webview

        webview.settings["ALLOW_DOWNLOADS"] = True
        window = webview.create_window(
            title=f"PerfScope v{__version__} — Android 实时性能监测与投屏工作台",
            url=url,
            width=win_w,
            height=win_h,
            min_size=(min_w, min_h),
            resizable=True,
            background_color="#0b101b",
            confirm_close=False,
        )

        def _on_closed() -> None:
            stop_signal.set()

        window.events.closed += _on_closed
        webview.start(
            gui="edgechromium",
            private_mode=False,
            storage_path=str(storage_dir),
            debug=False,
        )
    finally:
        stop_signal.set()
        th.join(timeout=3.0)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
