"""PerfScope main server: HTTP static/REST API + WebSocket telemetry & screen mirror."""

from __future__ import annotations

import argparse
import asyncio
import json
import mimetypes
import os
import threading
import time
import urllib.parse
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Dict, List, Optional, Set

import websockets
from websockets.asyncio.server import ServerConnection

from . import __version__
from .adb_manager import AdbManager, DeviceProfile, PersistentAdbShell
from .launch_benchmark import LaunchBenchmarkRunner
from .paths import get_data_dir, get_web_dir
from .screen_mirror import ScreenMirrorService, build_quality_presets
from .storage import SessionStorage, compute_session_summary
from .telemetry_engine import TelemetryCollector, TelemetryConfig


WEB_DIR = get_web_dir()
DATA_DIR = get_data_dir()


class PerfScopeRuntime:
    """Central runtime coordinator for device telemetry, recording, mirroring, and benchmarks."""

    def __init__(self, loop: asyncio.AbstractEventLoop, http_port: int, ws_port: int):
        self.loop = loop
        self.http_port = http_port
        self.ws_port = ws_port
        self.adb = AdbManager()
        self.storage = SessionStorage(DATA_DIR)
        self.mirror = ScreenMirrorService(self.adb, loop, on_device_lost=self._on_mirror_device_lost)
        self.launcher = LaunchBenchmarkRunner(self.adb)

        self._lock = threading.Lock()
        self._active_serial: str = ""
        self._active_profile: Optional[DeviceProfile] = None
        self._telemetry_shell: Optional[PersistentAdbShell] = None
        self._collector: Optional[TelemetryCollector] = None
        self._config = TelemetryConfig()
        self._screenshot_target: str = "both"  # "pc" | "device" | "both"

        # Recording state
        self._recording: bool = False
        self._session_id: str = ""
        self._session_title: str = ""
        self._session_scenario: str = "game"
        self._record_start_ts: float = 0.0
        self._record_seq: int = 0
        self._live_samples: list = []

        # Telemetry worker & WS clients
        self._telemetry_clients: Set[ServerConnection] = set()
        self._stop_event = threading.Event()
        self._worker_thread = threading.Thread(
            target=self._telemetry_loop, name="perfscope-telemetry", daemon=True
        )
        self._watchdog_thread = threading.Thread(
            target=self._device_watchdog_loop, name="perfscope-watchdog", daemon=True
        )
        self._last_device_sig: str = ""
        self._last_sample: Optional[dict] = None
        self._last_error: str = ""
        self._consec_errors: int = 0

    def _on_mirror_device_lost(self, serial: str, reason: str) -> None:
        with self._lock:
            is_cur = (self._active_serial == serial) and bool(serial)
        if is_cur:
            devs = [d.to_dict() for d in self.adb.list_devices()]
            self.clear_active_device(reason=reason, devices=devs)

    def clear_active_device(self, reason: str = "设备已断开连接", devices: Optional[List[dict]] = None) -> None:
        """Cleanly detach active device, finalize any recording, stop mirror, and notify console."""
        with self._lock:
            old_serial = self._active_serial
            old_model = self._active_profile.model if self._active_profile else ""
            was_recording = self._recording
        if not old_serial and not self.mirror.is_running:
            return

        if was_recording:
            try:
                self.stop_recording(notes="设备断开自动保存")
            except Exception:
                pass

        if self.mirror.is_running:
            self.mirror.stop()
        self.mirror.notify_disconnected(reason)

        with self._lock:
            if self._telemetry_shell is not None:
                try:
                    self._telemetry_shell.close()
                except Exception:
                    pass
                self._telemetry_shell = None
            self._active_serial = ""
            self._active_profile = None
            self._collector = None
            self._last_sample = None
            self._last_error = ""
            self._consec_errors = 0

        dev_list = devices if devices is not None else [d.to_dict() for d in self.adb.list_devices()]
        self.broadcast_telemetry(
            {
                "type": "device_disconnected",
                "serial": old_serial,
                "model": old_model,
                "reason": reason,
                "devices": dev_list,
                "status": self.get_status(),
            }
        )

    def ensure_online_device(self, allow_auto_switch: bool = True) -> List[dict]:
        """List ADB devices; clear active device if it went offline, or auto-select when idle."""
        devs = self.adb.list_devices()
        dev_dicts = [d.to_dict() for d in devs]
        online = [d for d in devs if d.state == "device"]
        online_serials = {d.serial for d in online}
        with self._lock:
            cur = self._active_serial

        if cur and cur not in online_serials:
            # Active device disconnected! Always clear console & close mirror window first.
            self.clear_active_device(reason="当前设备已断开连接", devices=dev_dicts)
            return dev_dicts

        if allow_auto_switch and not cur and online:
            try:
                self.select_device(online[0].serial)
            except Exception:
                pass
        return dev_dicts

    def _device_watchdog_loop(self) -> None:
        """Fast 1.5s ADB presence watchdog: instantly detects unplugs and newly plugged devices."""
        while not self._stop_event.is_set():
            try:
                devs = self.adb.list_devices()
                dev_dicts = [d.to_dict() for d in devs]
                online = [d for d in devs if d.state == "device"]
                online_serials = {d.serial for d in online}
                sig = "|".join(f"{d.serial}:{d.state}" for d in devs)
                with self._lock:
                    cur = self._active_serial

                if cur and cur not in online_serials:
                    self._last_device_sig = sig
                    self.clear_active_device(reason="设备已断开连接", devices=dev_dicts)
                elif not cur and online:
                    self._last_device_sig = sig
                    try:
                        res = self.select_device(online[0].serial)
                        if res.get("ok"):
                            self.broadcast_telemetry(
                                {
                                    "type": "devices_changed",
                                    "auto_connected": True,
                                    "devices": dev_dicts,
                                    "status": self.get_status(),
                                }
                            )
                    except Exception:
                        pass
                elif sig != self._last_device_sig:
                    self._last_device_sig = sig
                    self.broadcast_telemetry(
                        {
                            "type": "devices_changed",
                            "auto_connected": False,
                            "devices": dev_dicts,
                            "status": self.get_status(),
                        }
                    )
            except Exception:
                pass
            self._stop_event.wait(1.5)

    def start_background(self) -> None:
        # Auto-select first online device if present
        try:
            devs = self.adb.list_devices()
            self._last_device_sig = "|".join(f"{d.serial}:{d.state}" for d in devs)
            online = [d for d in devs if d.state == "device"]
            if online:
                self.select_device(online[0].serial)
        except Exception:
            pass
        self._worker_thread.start()
        self._watchdog_thread.start()

    def shutdown(self) -> None:
        self._stop_event.set()
        self.mirror.stop()
        if self._recording:
            try:
                self.stop_recording()
            except Exception:
                pass
        with self._lock:
            if self._telemetry_shell is not None:
                self._telemetry_shell.close()
                self._telemetry_shell = None

    def get_status(self) -> dict:
        with self._lock:
            return {
                "version": __version__,
                "http_port": self.http_port,
                "ws_port": self.ws_port,
                "adb_bin": self.adb.adb_bin,
                "active_serial": self._active_serial,
                "device_profile": self._active_profile.to_dict() if self._active_profile else None,
                "recording": self._recording,
                "session_id": self._session_id,
                "session_title": self._session_title,
                "session_scenario": self._session_scenario,
                "record_elapsed_s": round(time.time() - self._record_start_ts, 1) if self._recording else 0.0,
                "config": {
                    "interval_s": self._config.interval_s,
                    "target_layer": self._config.target_layer,
                    "target_package": self._config.target_package,
                    "strict_high_refresh_jank": self._config.strict_high_refresh_jank,
                    "idle_gap_ms": self._config.idle_gap_ms,
                    "battery_capacity_mah": self._config.battery_capacity_mah,
                    "collect_pipeline": self._config.collect_pipeline,
                    "screenshot_target": self._screenshot_target,
                },
                "quality_presets": build_quality_presets(
                    self._active_profile.width if self._active_profile else 1080,
                    self._active_profile.height if self._active_profile else 2400,
                ),
                "mirror": self.mirror.get_status(),
                "launch_bench": self.launcher.get_state(),
                "last_error": self._last_error,
            }

    def select_device(self, serial: str) -> dict:
        serial = serial.strip()
        if not serial:
            return {"ok": False, "error": "设备序列号为空"}
        if self._recording:
            self.stop_recording()
        if self.mirror.is_running:
            self.mirror.stop()

        profile = self.adb.probe_device_profile(serial, force=True)
        with self._lock:
            if self._telemetry_shell is not None:
                self._telemetry_shell.close()
            self._active_serial = serial
            self._active_profile = profile
            self._config.battery_capacity_mah = profile.battery_design_mah
            self._config.target_layer = "AUTO"
            self._config.target_package = "AUTO"
            self._telemetry_shell = self.adb.create_shell(serial)
            self._collector = TelemetryCollector(self._telemetry_shell, profile, self._config)
            self._last_error = ""
            self._last_sample = None

        self.broadcast_telemetry({"type": "status", "status": self.get_status()})
        return {"ok": True, "profile": profile.to_dict()}

    def update_config(self, patch: dict) -> dict:
        with self._lock:
            if "interval_s" in patch:
                self._config.interval_s = max(0.4, min(5.0, float(patch["interval_s"])))
            if "target_layer" in patch:
                self._config.target_layer = str(patch["target_layer"] or "AUTO")
            if "target_package" in patch:
                self._config.target_package = str(patch["target_package"] or "AUTO")
            if "strict_high_refresh_jank" in patch:
                self._config.strict_high_refresh_jank = bool(patch["strict_high_refresh_jank"])
            if "idle_gap_ms" in patch:
                self._config.idle_gap_ms = max(200.0, min(5000.0, float(patch["idle_gap_ms"])))
            if "battery_capacity_mah" in patch:
                self._config.battery_capacity_mah = max(500, min(30000, int(patch["battery_capacity_mah"])))
            if "collect_pipeline" in patch:
                self._config.collect_pipeline = bool(patch["collect_pipeline"])
            if "screenshot_target" in patch:
                t = str(patch["screenshot_target"]).strip().lower()
                if t in ("pc", "device", "both"):
                    self._screenshot_target = t
        self.broadcast_telemetry({"type": "status", "status": self.get_status()})
        return {"ok": True, "status": self.get_status()}

    def save_screenshot(self, target_override: Optional[str] = None) -> dict:
        """Capture a screenshot and save to PC, device gallery, or both."""
        self.ensure_online_device()
        with self._lock:
            serial = self._active_serial
            target = (target_override or self._screenshot_target or "both").strip().lower()
        if not serial:
            return {"ok": False, "error": "未连接在线设备"}
        if target not in ("pc", "device", "both"):
            target = "both"

        stamp = time.strftime("%Y%m%d_%H%M%S")
        ms = int((time.time() % 1) * 1000)
        pc_name = f"shot_{stamp}_{ms:03d}.png"
        pc_path = self.storage.screenshots_dir / pc_name
        device_dir = "/sdcard/Pictures/Screenshots"
        device_path = f"{device_dir}/PerfScope_{stamp}_{ms:03d}.png"

        saved_pc = ""
        saved_pc_url = ""
        saved_device = ""

        if target == "device":
            cmd = (
                f"mkdir -p {device_dir} && screencap -p {device_path} && "
                f"am broadcast -a android.intent.action.MEDIA_SCANNER_SCAN_FILE -d file://{device_path} >/dev/null 2>&1"
            )
            code, _, err = self.adb.run_shell(serial, cmd, timeout=10.0)
            if code != 0:
                return {"ok": False, "error": f"手机截屏失败: {err.strip()}"}
            saved_device = device_path
        else:
            png = self.adb.capture_screenshot_png(serial)
            pc_path.write_bytes(png)
            saved_pc = str(pc_path)
            saved_pc_url = f"/screenshots/{pc_name}"
            if target == "both":
                self.adb.run_shell(serial, f"mkdir -p {device_dir}", timeout=4.0)
                c_push, _, _ = self.adb.run_adb(["-s", serial, "push", str(pc_path), device_path], timeout=10.0)
                if c_push == 0:
                    self.adb.run_shell(
                        serial,
                        f"am broadcast -a android.intent.action.MEDIA_SCANNER_SCAN_FILE -d file://{device_path} >/dev/null 2>&1",
                        timeout=4.0,
                    )
                    saved_device = device_path

        label_map = {"pc": "已保存到电脑", "device": "已保存到设备相册", "both": "已同时保存到电脑与设备相册"}
        return {
            "ok": True,
            "target": target,
            "pc_file": pc_name if saved_pc else "",
            "pc_path": saved_pc,
            "pc_url": saved_pc_url,
            "device_path": saved_device,
            "message": label_map.get(target, "已截屏"),
        }

    def start_recording(self, title: str = "", scenario: str = "game") -> dict:
        self.ensure_online_device()
        with self._lock:
            if not self._active_serial or not self._active_profile:
                return {"ok": False, "error": "请先选择一台在线设备"}
            if self._recording:
                return {"ok": False, "error": "正在录制中"}
            pkg = (self._last_sample or {}).get("package", "")
            layer = (self._last_sample or {}).get("layer", "")
            final_title = title.strip() or f"{pkg or '未命名测试'} · {time.strftime('%H:%M:%S')}"
            sid = self.storage.create_session(
                title=final_title,
                scenario=scenario or "game",
                device_serial=self._active_serial,
                device_model=self._active_profile.model,
                package=pkg,
                layer=layer,
                battery_capacity_mah=self._config.battery_capacity_mah,
                device_profile=self._active_profile.to_dict(),
            )
            if self._collector:
                self._collector.reset_session_counters()
            self._recording = True
            self._session_id = sid
            self._session_title = final_title
            self._session_scenario = scenario or "game"
            self._record_start_ts = time.time()
            self._record_seq = 0
            self._live_samples = []

        self.broadcast_telemetry({"type": "status", "status": self.get_status()})
        return {"ok": True, "session_id": sid, "title": final_title}

    def stop_recording(self, notes: str = "") -> dict:
        with self._lock:
            if not self._recording:
                return {"ok": False, "error": "当前未在录制"}
            sid = self._session_id
            pkg = (self._last_sample or {}).get("package", "")
            layer = (self._last_sample or {}).get("layer", "")
            self._recording = False
            self._session_id = ""
            self._session_title = ""
            self._live_samples = []

        meta = self.storage.finalize_session(sid, package=pkg, layer=layer, notes=notes)
        self.broadcast_telemetry({"type": "session_saved", "session": meta, "status": self.get_status()})
        return {"ok": True, "session": meta}

    def add_marker(self, label: str = "", with_screenshot: bool = True) -> dict:
        with self._lock:
            if not self._recording or not self._session_id:
                return {"ok": False, "error": "仅在录制会话期间支持打标"}
            sid = self._session_id
            serial = self._active_serial
            rel_s = max(0.0, time.time() - self._record_start_ts)

        png_bytes = None
        if with_screenshot and serial:
            try:
                png_bytes = self.adb.capture_screenshot_png(serial)
            except Exception:
                png_bytes = None

        marker = self.storage.add_marker(
            sid, rel_s, label.strip() or f"标记 @{rel_s:.1f}s", png_bytes=png_bytes
        )
        self.broadcast_telemetry({"type": "marker", "marker": marker})
        return {"ok": True, "marker": marker}

    def start_mirror(self, mode: str = "agent", quality: str = "med") -> dict:
        self.ensure_online_device()
        with self._lock:
            serial = self._active_serial
            profile = self._active_profile
        if not serial or not profile:
            return {"ok": False, "error": "请先选择在线设备"}
        res = self.mirror.start(serial, profile, mode=mode, quality=quality)
        self.broadcast_telemetry({"type": "status", "status": self.get_status()})
        return res

    def stop_mirror(self) -> dict:
        res = self.mirror.stop()
        self.broadcast_telemetry({"type": "status", "status": self.get_status()})
        return res

    def broadcast_telemetry(self, payload: dict) -> None:
        if not self._telemetry_clients:
            return
        text = json.dumps(payload, ensure_ascii=False)
        clients = list(self._telemetry_clients)

        async def _send_all() -> None:
            dead = []
            for ws in clients:
                try:
                    await ws.send(text)
                except Exception:
                    dead.append(ws)
            for d in dead:
                self._telemetry_clients.discard(d)

        try:
            asyncio.run_coroutine_threadsafe(_send_all(), self.loop)
        except Exception:
            pass

    def _telemetry_loop(self) -> None:
        while not self._stop_event.is_set():
            t0 = time.monotonic()
            collector = None
            interval = 1.0
            with self._lock:
                collector = self._collector
                interval = self._config.interval_s

            if collector is not None and (self._telemetry_clients or self._recording):
                try:
                    sample = collector.sample_once()
                    self.mirror.set_foreground_package(sample.get("package", ""))
                    with self._lock:
                        self._last_sample = sample
                        self._last_error = ""
                        self._consec_errors = 0
                        is_rec = self._recording
                        sid = self._session_id
                        if is_rec and sid:
                            self._record_seq += 1
                            rel_s = round(max(0.0, time.time() - self._record_start_ts), 2)
                            sample["seq"] = self._record_seq
                            sample["rel_s"] = rel_s
                            self._live_samples.append(sample)
                            if len(self._live_samples) > 3600:
                                self._live_samples.pop(0)
                            live_sum = compute_session_summary(
                                self._live_samples,
                                battery_capacity_mah=self._config.battery_capacity_mah,
                            )
                        else:
                            rel_s = 0.0
                            live_sum = None

                    if is_rec and sid:
                        self.storage.append_sample(sid, sample["seq"], rel_s, sample)

                    self.broadcast_telemetry(
                        {
                            "type": "telemetry",
                            "sample": sample,
                            "recording": is_rec,
                            "session_id": sid if is_rec else "",
                            "live_summary": live_sum,
                        }
                    )
                except Exception as exc:
                    with self._lock:
                        cur_serial = self._active_serial
                        self._last_error = str(exc)
                        self._consec_errors += 1
                    # Fast disconnect check immediately on first error
                    if cur_serial and not self.adb.is_device_online(cur_serial):
                        self.clear_active_device(reason="设备已断开连接")
                    else:
                        self.broadcast_telemetry({"type": "error", "error": str(exc)})

            elapsed = time.monotonic() - t0
            wait_s = max(0.05, interval - elapsed)
            self._stop_event.wait(wait_s)


def make_http_handler(runtime: PerfScopeRuntime):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args) -> None:
            # Keep terminal quiet except startup & errors
            pass

        def _send_bytes(
            self,
            body: bytes,
            content_type: str = "application/octet-stream",
            status: int = 200,
            extra_headers: Optional[Dict[str, str]] = None,
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Access-Control-Allow-Origin", "*")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, obj: object, status: int = 200) -> None:
            data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self._send_bytes(data, "application/json; charset=utf-8", status=status)

        def _read_json(self) -> dict:
            length = int(self.headers.get("Content-Length", "0") or 0)
            if length <= 0:
                return {}
            raw = self.rfile.read(min(length, 2_000_000))
            try:
                return json.loads(raw.decode("utf-8"))
            except Exception:
                return {}

        def do_OPTIONS(self) -> None:
            self.send_response(HTTPStatus.NO_CONTENT)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, DELETE, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            try:
                if path == "/api/status":
                    self._send_json(runtime.get_status())
                    return

                if path == "/api/devices":
                    devs = runtime.ensure_online_device()
                    self._send_json(
                        {
                            "devices": devs,
                            "active_serial": runtime.get_status()["active_serial"],
                        }
                    )
                    return

                if path == "/api/packages":
                    serial = (qs.get("serial", [""])[0] or runtime.get_status()["active_serial"]).strip()
                    third_only = qs.get("all", ["0"])[0] != "1"
                    pkgs = runtime.adb.list_packages(serial, third_party_only=third_only) if serial else []
                    self._send_json({"packages": pkgs})
                    return

                if path == "/api/sessions":
                    self._send_json({"sessions": runtime.storage.list_sessions()})
                    return

                if path.startswith("/api/sessions/"):
                    parts = [p for p in path.split("/") if p]
                    # /api/sessions/<sid> | /api/sessions/<sid>/export.csv | /api/sessions/<sid>/report.html
                    if len(parts) == 3:
                        detail = runtime.storage.get_session_detail(parts[2])
                        if not detail:
                            self._send_json({"error": "会话不存在"}, status=404)
                        else:
                            self._send_json(detail)
                        return
                    if len(parts) == 4 and parts[3] == "export.csv":
                        csv_bytes = runtime.storage.export_csv(parts[2])
                        if csv_bytes is None:
                            self._send_json({"error": "会话不存在"}, status=404)
                        else:
                            self._send_bytes(
                                csv_bytes,
                                "text/csv; charset=utf-8",
                                extra_headers={
                                    "Content-Disposition": f'attachment; filename="{parts[2]}.csv"'
                                },
                            )
                        return
                    if len(parts) == 4 and parts[3] == "report.html":
                        html_bytes = runtime.storage.export_html_report(parts[2])
                        if html_bytes is None:
                            self._send_json({"error": "会话不存在"}, status=404)
                        else:
                            self._send_bytes(
                                html_bytes,
                                "text/html; charset=utf-8",
                                extra_headers={
                                    "Content-Disposition": f'attachment; filename="{parts[2]}_report.html"'
                                },
                            )
                        return

                if path == "/api/screenshot":
                    serial = runtime.get_status()["active_serial"]
                    if not serial:
                        self._send_json({"error": "未连接设备"}, status=400)
                        return
                    png = runtime.adb.capture_screenshot_png(serial)
                    self._send_bytes(png, "image/png")
                    return

                if path.startswith("/screenshots/"):
                    fname = Path(path).name
                    fpath = runtime.storage.screenshots_dir / fname
                    if fpath.is_file():
                        self._send_bytes(fpath.read_bytes(), "image/png")
                    else:
                        self._send_json({"error": "截图不存在"}, status=404)
                    return

                if path == "/api/launch/status":
                    self._send_json(runtime.launcher.get_state())
                    return

                # Static web console files
                rel = "index.html" if path in ("/", "") else path.lstrip("/")
                target = (WEB_DIR / rel).resolve()
                if not str(target).startswith(str(WEB_DIR.resolve())) or not target.is_file():
                    self._send_bytes(b"Not Found", "text/plain", status=404)
                    return
                ctype, _ = mimetypes.guess_type(str(target))
                if target.suffix == ".js":
                    ctype = "application/javascript; charset=utf-8"
                elif target.suffix == ".css":
                    ctype = "text/css; charset=utf-8"
                elif target.suffix == ".html":
                    ctype = "text/html; charset=utf-8"
                self._send_bytes(target.read_bytes(), ctype or "application/octet-stream")
            except Exception as exc:
                self._send_json({"error": str(exc)}, status=500)

        def do_POST(self) -> None:
            path = urllib.parse.urlparse(self.path).path
            body = self._read_json()

            try:
                if path == "/api/devices/select":
                    self._send_json(runtime.select_device(body.get("serial", "")))
                    return

                if path == "/api/devices/wireless/enable":
                    serial = body.get("serial") or runtime.get_status()["active_serial"]
                    port = int(body.get("port", 5555))
                    res = runtime.adb.enable_wireless_adb(serial, port=port)
                    self._send_json(res)
                    return

                if path == "/api/devices/wireless/connect":
                    res = runtime.adb.connect_wireless(body.get("address", ""))
                    self._send_json(res)
                    return

                if path == "/api/devices/wireless/disconnect":
                    res = runtime.adb.disconnect_wireless(body.get("address", ""))
                    self._send_json(res)
                    return

                if path == "/api/config":
                    self._send_json(runtime.update_config(body))
                    return

                if path == "/api/record/start":
                    self._send_json(
                        runtime.start_recording(
                            title=body.get("title", ""),
                            scenario=body.get("scenario", "game"),
                        )
                    )
                    return

                if path == "/api/record/stop":
                    self._send_json(runtime.stop_recording(notes=body.get("notes", "")))
                    return

                if path == "/api/record/marker":
                    self._send_json(
                        runtime.add_marker(
                            label=body.get("label", ""),
                            with_screenshot=bool(body.get("screenshot", True)),
                        )
                    )
                    return

                if path == "/api/mirror/start":
                    self._send_json(
                        runtime.start_mirror(
                            mode=body.get("mode", "agent"),
                            quality=body.get("quality", "med"),
                        )
                    )
                    return

                if path == "/api/screenshot/save":
                    self._send_json(runtime.save_screenshot(body.get("target")))
                    return

                if path == "/api/mirror/stop":
                    self._send_json(runtime.stop_mirror())
                    return

                if path == "/api/mirror/control":
                    self._send_json(runtime.mirror.handle_control(body))
                    return

                if path == "/api/launch/start":
                    serial = runtime.get_status()["active_serial"]
                    if not serial:
                        self._send_json({"ok": False, "error": "请先选择在线设备"})
                        return
                    res = runtime.launcher.start(
                        serial=serial,
                        package=body.get("package", ""),
                        mode=body.get("mode", "cold"),
                        rounds=int(body.get("rounds", 5)),
                        on_update=lambda st: runtime.broadcast_telemetry(
                            {"type": "launch_bench", "state": st}
                        ),
                    )
                    self._send_json(res)
                    return

                if path == "/api/launch/stop":
                    runtime.launcher.stop()
                    self._send_json({"ok": True})
                    return

                if path.startswith("/api/sessions/") and path.endswith("/rename"):
                    parts = [p for p in path.split("/") if p]
                    if len(parts) == 4:
                        ok = runtime.storage.rename_session(
                            parts[2], body.get("title", ""), body.get("notes")
                        )
                        self._send_json({"ok": ok})
                        return

                self._send_json({"error": "Not Found"}, status=404)
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=500)

        def do_DELETE(self) -> None:
            path = urllib.parse.urlparse(self.path).path
            parts = [p for p in path.split("/") if p]
            if len(parts) == 3 and parts[0] == "api" and parts[1] == "sessions":
                ok = runtime.storage.delete_session(parts[2])
                self._send_json({"ok": ok})
                return
            self._send_json({"error": "Not Found"}, status=404)

    return Handler


async def ws_router(websocket: ServerConnection, runtime: PerfScopeRuntime) -> None:
    path = websocket.request.path if websocket.request else "/ws/telemetry"

    if path.startswith("/ws/screen"):
        runtime.mirror.add_client(websocket)
        try:
            async for message in websocket:
                if isinstance(message, str):
                    try:
                        msg = json.loads(message)
                    except Exception:
                        continue
                    if msg.get("type") == "control":
                        res = runtime.mirror.handle_control(msg)
                        await websocket.send(json.dumps({"type": "control_ack", **res}))
        except Exception:
            pass
        finally:
            runtime.mirror.remove_client(websocket)
        return

    # Default: /ws/telemetry
    runtime._telemetry_clients.add(websocket)
    try:
        await websocket.send(json.dumps({"type": "status", "status": runtime.get_status()}, ensure_ascii=False))
        async for message in websocket:
            if isinstance(message, str):
                try:
                    msg = json.loads(message)
                except Exception:
                    continue
                if msg.get("type") == "ping":
                    await websocket.send(json.dumps({"type": "pong", "ts": time.time()}))
                elif msg.get("type") == "config":
                    runtime.update_config(msg.get("patch", {}))
    except Exception:
        pass
    finally:
        runtime._telemetry_clients.discard(websocket)


async def run_server(
    host: str,
    http_port: int,
    ws_port: int,
    open_browser: bool,
    stop_signal: Optional[threading.Event] = None,
    ready_event: Optional[threading.Event] = None,
) -> None:
    loop = asyncio.get_running_loop()
    runtime = PerfScopeRuntime(loop, http_port, ws_port)
    runtime.start_background()

    httpd = ThreadingHTTPServer((host, http_port), make_http_handler(runtime))
    http_thread = threading.Thread(target=httpd.serve_forever, name="perfscope-http", daemon=True)
    http_thread.start()

    url = f"http://{host}:{http_port}"
    print(f"====================================================")
    print(f"  PerfScope v{__version__} Web Console is running!")
    print(f"  HTTP Console : {url}")
    print(f"  WebSocket    : ws://{host}:{ws_port}")
    print(f"  ADB Binary   : {runtime.adb.adb_bin}")
    print(f"====================================================")

    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()

    try:
        async with websockets.serve(
            lambda ws: ws_router(ws, runtime),
            host,
            ws_port,
            max_size=4 * 1024 * 1024,
            ping_interval=20,
            ping_timeout=20,
        ):
            if ready_event is not None:
                ready_event.set()
            if stop_signal is None:
                await asyncio.Future()  # run forever until Ctrl+C
            else:
                while not stop_signal.is_set():
                    await asyncio.sleep(0.15)
    finally:
        httpd.shutdown()
        httpd.server_close()
        runtime.shutdown()


def main() -> None:
    parser = argparse.ArgumentParser(description="PerfScope Android Performance Web Console")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--ws-port", type=int, default=8766)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()

    try:
        asyncio.run(run_server(args.host, args.port, args.ws_port, not args.no_browser))
    except KeyboardInterrupt:
        print("\nPerfScope stopped.")


if __name__ == "__main__":
    main()
