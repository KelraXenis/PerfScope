"""Low-latency Android Screen Mirror & Touch/Key Control Service (v1.1).

Supports three streaming engines:
  1. `agent` (default, <50ms video + <10ms live touch):
     On-device `perfscope-agent.dex` over `adb forward localabstract:perfscope_agent`
     with `TCP_NODELAY`, MediaCodec 60fps low-latency encoding, live orientation
     auto-rebuild, real-time `ACTION_DOWN/MOVE/UP` touch injection, and UTF-8
     clipboard paste (Chinese supported).
  2. `h264` (fallback): `adb exec-out screenrecord --output-format=h264 --time-limit 0`.
  3. `png`  (compatibility): periodic `adb exec-out screencap -p`.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import queue
import re
import socket
import struct
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable, List, Optional, Set, Tuple

from .adb_manager import CREATE_NO_WINDOW, AdbManager, DeviceProfile, PersistentAdbShell
from .paths import get_agent_dex_path


FRAME_H264_KEY = 1
FRAME_H264_DELTA = 2
FRAME_PNG = 3

AGENT_MAGIC = 0x50
AGENT_PKT_META = 0
AGENT_PKT_CONFIG = 1
AGENT_PKT_KEY = 2
AGENT_PKT_DELTA = 3
AGENT_PKT_ERROR = 4

AGENT_LOCAL_DEX = get_agent_dex_path()
AGENT_REMOTE_DEX = "/data/local/tmp/perfscope-agent.dex"

QUALITY_LEGACY_MAP = {
    "360p": "low",
    "540p": "med",
    "720p": "high",
    "1080p": "native",
}

QUALITY_PRESETS = {
    "low": {"scale": 0.35, "min_short": 360, "fps": 60, "tag": "省流极速"},
    "med": {"scale": 0.50, "min_short": 480, "fps": 60, "tag": "均衡 60fps"},
    "high": {"scale": 0.75, "min_short": 720, "fps": 60, "tag": "高清 60fps"},
    "native": {"scale": 1.00, "min_short": 1080, "fps": 60, "tag": "原画 100%"},
}


def normalize_quality_key(quality: str) -> str:
    q = str(quality or "med").strip().lower()
    q = QUALITY_LEGACY_MAP.get(q, q)
    return q if q in QUALITY_PRESETS else "med"


def _calc_bitrate_for_pixels(w: int, h: int) -> int:
    """Choose sensible 60fps AVC bitrate scaled to pixel count (2M .. 20M)."""
    mp = (w * h) / 1_000_000.0
    if mp <= 0.45:
        return 2_500_000
    if mp <= 0.85:
        return 4_000_000
    if mp <= 1.65:
        return 6_500_000
    if mp <= 2.80:
        return 10_000_000
    if mp <= 4.20:
        return 14_000_000
    return 18_000_000


def build_quality_presets(phys_w: int, phys_h: int) -> List[dict]:
    """Generate 4 resolution presets dynamically tailored to the connected device's native screen."""
    pw = max(360, int(phys_w or 1080))
    ph = max(640, int(phys_h or 2400))
    short_p, long_p = min(pw, ph), max(pw, ph)

    items: List[dict] = []
    for key in ("low", "med", "high", "native"):
        spec = QUALITY_PRESETS[key]
        if key == "native":
            target_short = short_p
        else:
            target_short = min(short_p, max(spec["min_short"], int(round(short_p * spec["scale"]))))
        w, h = compute_aligned_size(short_p, long_p, target_short, align=8)
        bps = _calc_bitrate_for_pixels(w, h)
        pct = int(round((min(w, h) / float(short_p)) * 100))
        items.append(
            {
                "key": key,
                "short_side": min(w, h),
                "width": w,
                "height": h,
                "bitrate": bps,
                "fps": spec["fps"],
                "label": f"{spec['tag']} ({w}×{h})",
                "pct": min(100, pct),
            }
        )
    return items


def resolve_quality_preset(phys_w: int, phys_h: int, quality: str) -> dict:
    key = normalize_quality_key(quality)
    presets = build_quality_presets(phys_w, phys_h)
    for item in presets:
        if item["key"] == key:
            return item
    return presets[1]

KEY_MAP = {
    "back": 4,
    "home": 3,
    "recents": 187,
    "power": 26,
    "wakeup": 224,
    "vol_up": 24,
    "vol_down": 25,
    "enter": 66,
    "backspace": 67,
    "tab": 61,
    "escape": 111,
    "menu": 82,
    "dpad_up": 19,
    "dpad_down": 20,
    "dpad_left": 21,
    "dpad_right": 22,
}


def compute_aligned_size(phys_w: int, phys_h: int, short_side: int, align: int = 4) -> Tuple[int, int]:
    """Scale resolution keeping exact aspect ratio, aligned to multiples of `align` for AVC encoders."""
    if phys_w <= 0 or phys_h <= 0:
        return 540, 1200
    base_short = min(phys_w, phys_h)
    scale = min(1.0, short_side / float(base_short))
    a = float(max(2, align))
    w = max(160, int(round(phys_w * scale / a)) * int(a))
    h = max(160, int(round(phys_h * scale / a)) * int(a))
    return w, h


def codec_from_sps(sps_payload: bytes) -> str:
    """Build WebCodecs-safe AVC codec string from SPS NAL payload (first byte = 0x67/0x27).

    Android MediaCodec encoders sometimes stamp a low placeholder level_idc
    (e.g. 0x0a = Level 1.0) even on 540p/1080p streams; clamping to >= 0x28
    (Level 4.0) or 0x2a (Level 4.2 for 1080p60) ensures WebCodecs accepts it.
    """
    # Allow passing either Annex-B prefixed bytes (00 00 00 01 67 ...) or bare NAL (67 ...)
    data = sps_payload
    idx = data.find(b"\x00\x00\x01")
    if idx != -1 and idx < 4:
        data = data[idx + 3 :]
    if len(data) < 4:
        return "avc1.64002a"
    profile_idc = data[1]
    constraint = data[2]
    level_idc = max(data[3], 0x2A)
    return f"avc1.{profile_idc:02x}{constraint:02x}{level_idc:02x}"


def _pick_free_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError("Agent socket closed")
        buf.extend(chunk)
    return bytes(buf)


class AnnexBAccessUnitParser:
    """Incremental H.264 Annex-B stream splitter producing WebCodecs-ready Access Units."""

    def __init__(self) -> None:
        self._buf = bytearray()
        self.sps: Optional[bytes] = None
        self.pps: Optional[bytes] = None
        self.codec: str = "avc1.64002a"
        self.last_keyframe: Optional[bytes] = None

    def reset(self) -> None:
        self._buf.clear()
        self.sps = None
        self.pps = None
        self.last_keyframe = None

    @staticmethod
    def _find_start_code(data: bytearray, start: int) -> Tuple[int, int]:
        n = len(data)
        i = start
        while i + 3 <= n:
            idx = data.find(b"\x00\x00\x01", i)
            if idx == -1:
                return -1, 0
            if idx > 0 and data[idx - 1] == 0:
                return idx - 1, 4
            return idx, 3
        return -1, 0

    def feed(self, chunk: bytes) -> List[Tuple[bool, bytes]]:
        if not chunk:
            return []
        self._buf.extend(chunk)
        frames: List[Tuple[bool, bytes]] = []

        first_pos, _ = self._find_start_code(self._buf, 0)
        if first_pos == -1:
            if len(self._buf) > 1_048_576:
                self._buf.clear()
            return frames
        if first_pos > 0:
            del self._buf[:first_pos]

        while True:
            pos0, len0 = self._find_start_code(self._buf, 0)
            if pos0 != 0:
                break
            pos1, _ = self._find_start_code(self._buf, len0)
            if pos1 == -1:
                break

            nal_payload = bytes(self._buf[len0:pos1])
            del self._buf[:pos1]
            au = self._consume_nal(nal_payload)
            if au is not None:
                frames.append(au)

        return frames

    def flush_pending(self) -> List[Tuple[bool, bytes]]:
        """Flush a complete trailing NAL unit when the encoder pauses on a static screen."""
        if not self._buf:
            return []
        pos0, len0 = self._find_start_code(self._buf, 0)
        if pos0 != 0 or len(self._buf) <= len0:
            return []
        nal_payload = bytes(self._buf[len0:])
        nal_type = nal_payload[0] & 0x1F
        if nal_type in (1, 5, 7, 8):
            self._buf.clear()
            au = self._consume_nal(nal_payload)
            return [au] if au is not None else []
        return []

    def _consume_nal(self, nal_payload: bytes) -> Optional[Tuple[bool, bytes]]:
        if not nal_payload:
            return None
        nal_type = nal_payload[0] & 0x1F
        prefixed = b"\x00\x00\x00\x01" + nal_payload

        if nal_type == 7:  # SPS
            self.sps = prefixed
            self.codec = codec_from_sps(nal_payload)
            return None
        if nal_type == 8:  # PPS
            self.pps = prefixed
            return None
        if nal_type == 5:  # IDR Keyframe
            parts = []
            if self.sps:
                parts.append(self.sps)
            if self.pps:
                parts.append(self.pps)
            parts.append(prefixed)
            au = b"".join(parts)
            self.last_keyframe = au
            return (True, au)
        if nal_type == 1:  # Non-IDR slice
            return (False, prefixed)
        return None


def pack_mirror_frame(
    kind: int,
    payload: bytes,
    width: int,
    height: int,
    seq: int,
    is_landscape: bool = False,
    rotation: int = 0,
) -> bytes:
    flags = (1 if is_landscape else 0) | ((rotation & 0x3) << 1)
    ts_ms = int(time.time() * 1000) & 0xFFFFFFFF
    header = struct.pack(">BBHHII", kind, flags, width & 0xFFFF, height & 0xFFFF, seq & 0xFFFFFFFF, ts_ms)
    return header + payload


class RemoteController:
    """Fallback persistent ADB shell input controller (used when Agent is unavailable)."""

    def __init__(self, adb: AdbManager, serial: str, profile: DeviceProfile):
        self.adb = adb
        self.serial = serial
        self.profile = profile
        self._shell: Optional[PersistentAdbShell] = None
        self._lock = threading.Lock()

    def _get_shell(self) -> PersistentAdbShell:
        with self._lock:
            if self._shell is None:
                self._shell = self.adb.create_shell(self.serial)
            return self._shell

    def _map_coords(self, nx: float, ny: float, is_landscape: bool) -> Tuple[int, int]:
        nx = max(0.0, min(1.0, float(nx)))
        ny = max(0.0, min(1.0, float(ny)))
        pw, ph = self.profile.width, self.profile.height
        short_s, long_s = min(pw, ph), max(pw, ph)
        w, h = (long_s, short_s) if is_landscape else (short_s, long_s)
        return int(round(nx * w)), int(round(ny * h))

    def handle_action(self, msg: dict) -> dict:
        action = msg.get("action", "")
        is_landscape = bool(msg.get("landscape", False))
        shell = self._get_shell()

        if action == "tap":
            x, y = self._map_coords(msg.get("x", 0.5), msg.get("y", 0.5), is_landscape)
            shell.send_fire_and_forget(f"input tap {x} {y}")
            return {"ok": True, "cmd": f"tap {x},{y}"}

        if action == "swipe":
            x1, y1 = self._map_coords(msg.get("x1", 0.5), msg.get("y1", 0.5), is_landscape)
            x2, y2 = self._map_coords(msg.get("x2", 0.5), msg.get("y2", 0.5), is_landscape)
            dur = max(30, min(2000, int(msg.get("duration_ms", 160))))
            shell.send_fire_and_forget(f"input swipe {x1} {y1} {x2} {y2} {dur}")
            return {"ok": True, "cmd": f"swipe {x1},{y1}->{x2},{y2}"}

        if action == "long_press":
            x, y = self._map_coords(msg.get("x", 0.5), msg.get("y", 0.5), is_landscape)
            dur = max(350, min(3000, int(msg.get("duration_ms", 650))))
            shell.send_fire_and_forget(f"input swipe {x} {y} {x} {y} {dur}")
            return {"ok": True, "cmd": f"long_press {x},{y}"}

        if action == "scroll":
            x, y = self._map_coords(msg.get("x", 0.5), msg.get("y", 0.5), is_landscape)
            dy = float(msg.get("dy", -1.0))
            step = int(round((280 if dy > 0 else -280)))
            y2 = max(10, y + step)
            shell.send_fire_and_forget(f"input swipe {x} {y} {x} {y2} 140")
            return {"ok": True, "cmd": "scroll"}

        if action in ("key", "key_down", "key_up"):
            if action == "key_up":
                return {"ok": True}
            key_name = str(msg.get("key", "")).lower()
            code = KEY_MAP.get(key_name)
            if code is None:
                try:
                    code = int(key_name)
                except ValueError:
                    return {"ok": False, "error": f"Unknown key: {key_name}"}
            shell.send_fire_and_forget(f"input keyevent {code}")
            return {"ok": True, "cmd": f"keyevent {code}"}

        if action == "text":
            raw_text = str(msg.get("text", ""))
            if not raw_text:
                return {"ok": False, "error": "Empty text"}
            safe = raw_text.replace(" ", "%s")
            safe = re.sub(r"([\"'`$\\;&|<>()!#*?\[\]{}])", r"\\\1", safe)
            shell.send_fire_and_forget(f"input text {safe}")
            return {"ok": True, "cmd": "text"}

        return {"ok": False, "error": f"Unknown action: {action}"}

    def close(self) -> None:
        with self._lock:
            if self._shell is not None:
                self._shell.close()
                self._shell = None


class ScreenMirrorService:
    """Manages Agent 60fps / H.264 / PNG live streaming + millisecond touch injection."""

    def __init__(
        self,
        adb: AdbManager,
        loop: asyncio.AbstractEventLoop,
        on_device_lost: Optional[Callable[[str, str], None]] = None,
    ):
        self.adb = adb
        self.loop = loop
        self._on_device_lost = on_device_lost
        self._serial: str = ""
        self._profile: Optional[DeviceProfile] = None
        self._mode: str = "agent"  # "agent", "h264", or "png"
        self._quality: str = "med"
        self._running: bool = False
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._proc: Optional[subprocess.Popen] = None
        self._agent_sock: Optional[socket.socket] = None
        self._agent_sock_lock = threading.Lock()
        self._forward_port: int = 0
        self._agent_config_nal: Optional[bytes] = None
        self._agent_last_keyframe: Optional[bytes] = None
        self._engine_name: str = ""

        self._parser = AnnexBAccessUnitParser()
        self._seq: int = 0
        self._stream_w: int = 540
        self._stream_h: int = 1200
        self._phys_w: int = 1080
        self._phys_h: int = 2400
        self._rotation: int = 0
        self._landscape: bool = False
        self._screen_on: bool = True
        self._current_package: str = ""
        self._ime_shell: Optional[PersistentAdbShell] = None
        self._ime_lock = threading.Lock()
        self._fps_est: float = 0.0
        self._frame_times: List[float] = []
        self._clients: Set[object] = set()
        self._controller: Optional[RemoteController] = None
        self._state_lock = threading.Lock()

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def has_live_agent_touch(self) -> bool:
        return self._agent_sock is not None

    def set_foreground_package(self, package: str) -> None:
        if package:
            self._current_package = package

    def get_status(self) -> dict:
        pw = self._profile.width if self._profile else self._phys_w
        ph = self._profile.height if self._profile else self._phys_h
        return {
            "running": self._running,
            "serial": self._serial,
            "mode": self._mode,
            "engine": self._engine_name or self._mode,
            "quality": self._quality,
            "quality_presets": build_quality_presets(pw, ph),
            "width": self._stream_w,
            "height": self._stream_h,
            "phys_width": self._phys_w,
            "phys_height": self._phys_h,
            "rotation": self._rotation,
            "codec": self._parser.codec,
            "landscape": self._landscape,
            "screen_on": self._screen_on,
            "live_touch": self.has_live_agent_touch,
            "stream_fps": round(self._fps_est, 1),
            "clients": len(self._clients),
        }

    def add_client(self, ws: object) -> None:
        self._clients.add(ws)
        if self._running:
            meta = json.dumps({"type": "mirror_meta", **self.get_status()})
            self._schedule_send(ws, meta)
            kf = self._agent_last_keyframe or self._parser.last_keyframe
            if self._mode in ("agent", "h264") and kf:
                pkt = pack_mirror_frame(
                    FRAME_H264_KEY,
                    kf,
                    self._stream_w,
                    self._stream_h,
                    self._seq,
                    self._landscape,
                    self._rotation,
                )
                self._schedule_send(ws, pkt)

    def remove_client(self, ws: object) -> None:
        self._clients.discard(ws)

    def start(
        self,
        serial: str,
        profile: DeviceProfile,
        mode: str = "agent",
        quality: str = "med",
    ) -> dict:
        req_mode = mode if mode in ("agent", "h264", "png") else "agent"
        req_quality = normalize_quality_key(quality)
        preset = resolve_quality_preset(profile.width, profile.height, req_quality)

        # Fast-path: live reconfigure quality on an already-running Agent without disconnect!
        if (
            self._running
            and self._serial == serial
            and self._mode == "agent"
            and req_mode == "agent"
            and self._agent_sock is not None
        ):
            self._quality = req_quality
            self._send_agent_line(f"V {preset['short_side']} {preset['bitrate']} {preset['fps']}")
            self._broadcast_meta()
            return {"ok": True, **self.get_status()}

        self.stop()
        with self._state_lock:
            self._serial = serial
            self._profile = profile
            self._mode = req_mode
            if self._mode == "agent" and not AGENT_LOCAL_DEX.is_file():
                self._mode = "h264"
            self._quality = req_quality
            self._phys_w = profile.width
            self._phys_h = profile.height
            self._stream_w, self._stream_h = compute_aligned_size(
                profile.width, profile.height, preset["short_side"], align=8
            )
            self._landscape = self._phys_w > self._phys_h
            self._rotation = 0
            self._screen_on = True
            self._engine_name = self._mode
            self._parser.reset()
            self._agent_config_nal = None
            self._agent_last_keyframe = None
            self._seq = 0
            self._frame_times.clear()
            self._fps_est = 0.0
            self._controller = RemoteController(self.adb, serial, profile)
            self._stop_event.clear()
            self._running = True

            if self._mode == "agent":
                target = self._run_agent_loop
            elif self._mode == "h264":
                target = self._run_h264_loop
            else:
                target = self._run_png_loop

            self._thread = threading.Thread(target=target, name="perfscope-mirror", daemon=True)
            self._thread.start()

        self._broadcast_meta()
        return {"ok": True, **self.get_status()}

    def stop(self) -> dict:
        with self._state_lock:
            self._running = False
            self._stop_event.set()
            self._close_agent_socket()
            proc = self._proc
            self._proc = None
            if proc is not None:
                try:
                    proc.terminate()
                    proc.wait(timeout=1.0)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
            if self._forward_port > 0 and self._serial:
                try:
                    self.adb.run_adb(["-s", self._serial, "forward", "--remove", f"tcp:{self._forward_port}"], timeout=3.0)
                except Exception:
                    pass
                self._forward_port = 0
            if self._controller is not None:
                self._controller.close()
                self._controller = None
            with self._ime_lock:
                if self._ime_shell is not None:
                    self._ime_shell.close()
                    self._ime_shell = None
            th = self._thread
            self._thread = None

        if th is not None and th.is_alive():
            th.join(timeout=1.8)
        self._broadcast_meta()
        return {"ok": True, "running": False}

    def _close_agent_socket(self) -> None:
        with self._agent_sock_lock:
            sock = self._agent_sock
            self._agent_sock = None
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except Exception:
                    pass
                try:
                    sock.close()
                except Exception:
                    pass

    def _send_agent_line(self, line: str) -> bool:
        with self._agent_sock_lock:
            sock = self._agent_sock
            if sock is None:
                return False
            try:
                sock.sendall((line + "\n").encode("utf-8"))
                return True
            except Exception:
                return False

    def _norm_to_agent_px(self, nx: float, ny: float) -> Tuple[float, float]:
        nx = max(0.0, min(1.0, float(nx)))
        ny = max(0.0, min(1.0, float(ny)))
        return round(nx * self._phys_w, 1), round(ny * self._phys_h, 1)

    def handle_control(self, msg: dict) -> dict:
        action = msg.get("action", "")

        # Fast-path: real-time <10ms Agent injection over TCP_NODELAY
        if self._agent_sock is not None:
            if action == "touch_down":
                x, y = self._norm_to_agent_px(msg.get("x", 0.5), msg.get("y", 0.5))
                if self._send_agent_line(f"D {x} {y}"):
                    return {"ok": True, "via": "agent"}
            elif action == "touch_move":
                x, y = self._norm_to_agent_px(msg.get("x", 0.5), msg.get("y", 0.5))
                if self._send_agent_line(f"M {x} {y}"):
                    return {"ok": True, "via": "agent"}
            elif action == "touch_up":
                x, y = self._norm_to_agent_px(msg.get("x", 0.5), msg.get("y", 0.5))
                if self._send_agent_line(f"U {x} {y}"):
                    return {"ok": True, "via": "agent"}
            elif action == "touch_cancel":
                x, y = self._norm_to_agent_px(msg.get("x", 0.5), msg.get("y", 0.5))
                if self._send_agent_line(f"C {x} {y}"):
                    return {"ok": True, "via": "agent"}
            elif action == "tap":
                x, y = self._norm_to_agent_px(msg.get("x", 0.5), msg.get("y", 0.5))
                if self._send_agent_line(f"D {x} {y}\nU {x} {y}"):
                    return {"ok": True, "via": "agent"}
            elif action == "scroll":
                x, y = self._norm_to_agent_px(msg.get("x", 0.5), msg.get("y", 0.5))
                dy = float(msg.get("dy", -1.5))
                if self._send_agent_line(f"S {x} {y} {dy:.2f}"):
                    return {"ok": True, "via": "agent"}
            elif action == "key":
                code = _resolve_keycode(msg.get("key", ""))
                if code is not None and self._send_agent_line(f"K {code}"):
                    return {"ok": True, "via": "agent"}
            elif action == "key_down":
                code = _resolve_keycode(msg.get("key", ""))
                if code is not None and self._send_agent_line(f"KD {code}"):
                    return {"ok": True, "via": "agent"}
            elif action == "key_up":
                code = _resolve_keycode(msg.get("key", ""))
                if code is not None and self._send_agent_line(f"KU {code}"):
                    return {"ok": True, "via": "agent"}
            elif action == "text":
                raw_text = str(msg.get("text", ""))
                if raw_text:
                    b64 = base64.b64encode(raw_text.encode("utf-8")).decode("ascii")
                    if self._send_agent_line(f"T {b64}"):
                        return {"ok": True, "via": "agent"}
            elif action == "refresh_orientation":
                if self._send_agent_line("R"):
                    return {"ok": True, "via": "agent"}
            elif action == "request_keyframe":
                if self._send_agent_line("F"):
                    return {"ok": True, "via": "agent"}
            elif action == "smart_enter":
                return self._handle_smart_enter(msg)

        # Fallback: persistent adb shell `input`
        if action == "smart_enter":
            return self._handle_smart_enter(msg)
        ctrl = self._controller
        if ctrl is None:
            return {"ok": False, "error": "投屏未启动"}
        if action in ("touch_down", "touch_move", "touch_up", "touch_cancel"):
            # Fallback mode uses tap/swipe on pointerup; ignore incremental move
            return {"ok": True, "via": "noop_fallback"}
        return ctrl.handle_action(msg)

    def _query_ime_and_nav_bounds(self) -> Tuple[bool, int, int]:
        """Return (ime_visible, ime_top_px, nav_top_px) rapidly (~30ms) via persistent shell."""
        phys_h = self._phys_h or (self._profile.height if self._profile else 2400)
        nav_top = phys_h
        ime_visible = False
        ime_top = phys_h
        if not self._serial:
            return ime_visible, ime_top, nav_top
        try:
            with self._ime_lock:
                if self._ime_shell is None:
                    self._ime_shell = self.adb.create_shell(self._serial)
                out = self._ime_shell.execute(
                    "dumpsys window windows | grep -E 'Window #|mHasSurface=|isVisible=|Frames:|mGivenContentInsets='",
                    timeout=2.0,
                )
            cur_win = ""
            ime_frame_top = 0
            ime_has_surf = False
            ime_vis = False
            ime_inset_top = 0
            for raw_ln in out.splitlines():
                ln = raw_ln.strip()
                if ln.startswith("Window #"):
                    cur_win = "ime" if "InputMethod" in ln else ("nav" if "NavigationBar" in ln else "")
                    continue
                if cur_win == "nav":
                    m_f = re.search(r"frame=\[\d+,(\d+)\]\[\d+,(\d+)\]", ln)
                    if m_f:
                        t_y, b_y = int(m_f.group(1)), int(m_f.group(2))
                        if b_y >= phys_h - 10 and t_y > phys_h // 2:
                            nav_top = min(nav_top, t_y)
                elif cur_win == "ime":
                    if "mHasSurface=true" in ln:
                        ime_has_surf = True
                    if "isVisible=true" in ln:
                        ime_vis = True
                    m_f = re.search(r"frame=\[\d+,(\d+)\]\[\d+,(\d+)\]", ln)
                    if m_f:
                        ime_frame_top = int(m_f.group(1))
                    m_in = re.search(r"mGivenContentInsets=\[\d+,(\d+)\]", ln)
                    if m_in:
                        ime_inset_top = int(m_in.group(1))
            if ime_has_surf and ime_vis and ime_inset_top > 0:
                calc_top = ime_frame_top + ime_inset_top
                if 100 < calc_top < phys_h - 120:
                    ime_visible = True
                    ime_top = calc_top
        except Exception:
            pass
        return ime_visible, ime_top, nav_top

    def _inject_tap_px(self, x: float, y: float) -> bool:
        if self._agent_sock is not None:
            return self._send_agent_line(f"D {x:.1f} {y:.1f}\nU {x:.1f} {y:.1f}")
        if self._controller is not None:
            w = max(1, self._phys_w)
            h = max(1, self._phys_h)
            self._controller.handle_action(
                {"action": "tap", "x": x / w, "y": y / h, "landscape": self._landscape}
            )
            return True
        return False

    def _handle_smart_enter(self, msg: dict) -> dict:
        """Handle Enter key with optional text injection + WeChat/QQ send adaptation.

        - QQ (`com.tencent.mobileqq` / `com.tencent.tim`): has a permanent Send button,
          so Enter ALWAYS taps Send (calibrated or auto-geometry) regardless of toggle.
        - WeChat (`com.tencent.mm`): no permanent Send button when empty; never blindly
          taps coordinates (prevents mis-tapping '+'). When `wechat_enter` is ON (user
          enabled WeChat's Settings -> Chats -> Enter key to send), sends native KEYCODE_ENTER.
        """
        text = str(msg.get("text", "") or "")
        wechat_enter = bool(msg.get("wechat_enter", False))
        pkg = str(msg.get("package", "") or self._current_package or "").strip()
        custom = msg.get("custom_send")

        is_wechat = pkg == "com.tencent.mm"
        is_qq = pkg in ("com.tencent.mobileqq", "com.tencent.tim")

        # 1. Inject text first if provided (e.g., Enter from expanded textarea)
        if text:
            if self._agent_sock is not None:
                b64 = base64.b64encode(text.encode("utf-8")).decode("ascii")
                self._send_agent_line(f"T {b64}")
            elif self._controller is not None:
                self._controller.handle_action({"action": "text", "text": text})
            if is_qq or (is_wechat and wechat_enter):
                time.sleep(0.085)

        # 2. QQ: permanent Send button -> always tap Send regardless of WeChat Enter toggle
        if is_qq:
            if isinstance(custom, dict) and "x" in custom and "y" in custom:
                cx, cy = self._norm_to_agent_px(custom["x"], custom["y"])
                self._inject_tap_px(cx, cy)
                return {
                    "ok": True,
                    "via": "chat_send_calibrated",
                    "package": pkg,
                    "nx": float(custom["x"]),
                    "ny": float(custom["y"]),
                }

            ime_vis, ime_top, nav_top = self._query_ime_and_nav_bounds()
            density = (self._profile.density if self._profile else 440) or 440
            dp = density / 160.0
            anchor_y = ime_top if ime_vis else nav_top

            # QQ chat bar has bottom icon strip (~44dp) + input row (~48dp) above it; blue Send on right
            cx = max(20.0, self._phys_w - 36.0 * dp)
            cy = max(20.0, anchor_y - (68.0 if not self._landscape else 28.0) * dp)
            self._inject_tap_px(cx, cy)
            return {
                "ok": True,
                "via": "chat_send_auto",
                "package": pkg,
                "ime_visible": ime_vis,
                "nx": round(cx / max(1, self._phys_w), 4),
                "ny": round(cy / max(1, self._phys_h), 4),
            }

        # 3. WeChat: native KEYCODE_ENTER only when switch is ON (never tap '+' coordinates)
        if is_wechat:
            if not wechat_enter and text:
                return {"ok": True, "via": "wechat_text_only", "package": pkg}
            if self._agent_sock is not None:
                self._send_agent_line("K 66")
                return {
                    "ok": True,
                    "via": "wechat_native_enter" if wechat_enter else "agent_enter",
                    "package": pkg,
                }
            if self._controller is not None:
                return self._controller.handle_action({"action": "key", "key": "enter"})
            return {"ok": False, "error": "投屏未启动"}

        # 4. Standard Enter key for all other apps
        if self._agent_sock is not None:
            self._send_agent_line("K 66")
            return {"ok": True, "via": "agent_enter"}
        if self._controller is not None:
            return self._controller.handle_action({"action": "key", "key": "enter"})
        return {"ok": False, "error": "投屏未启动"}

    def _schedule_send(self, ws: object, data: object) -> None:
        async def _send() -> None:
            try:
                await ws.send(data)  # type: ignore[attr-defined]
            except Exception:
                self._clients.discard(ws)

        try:
            asyncio.run_coroutine_threadsafe(_send(), self.loop)
        except Exception:
            pass

    def _broadcast(self, data: object) -> None:
        if not self._clients:
            return
        clients = list(self._clients)

        async def _send_all() -> None:
            dead = []
            for ws in clients:
                try:
                    await ws.send(data)  # type: ignore[attr-defined]
                except Exception:
                    dead.append(ws)
            for d in dead:
                self._clients.discard(d)

        try:
            asyncio.run_coroutine_threadsafe(_send_all(), self.loop)
        except Exception:
            pass

    def _broadcast_meta(self) -> None:
        self._broadcast(json.dumps({"type": "mirror_meta", **self.get_status()}))

    def notify_disconnected(self, reason: str = "设备已断开连接") -> None:
        """Notify all `/ws/screen` clients that the device disconnected so mirror panels close."""
        self._broadcast(
            json.dumps(
                {
                    "type": "mirror_disconnected",
                    "reason": reason,
                    **self.get_status(),
                },
                ensure_ascii=False,
            )
        )

    def _trigger_device_lost(self, reason: str = "设备已断开连接") -> None:
        serial = self._serial
        self._running = False
        self._stop_event.set()
        self.notify_disconnected(reason)
        if self._on_device_lost and serial:
            threading.Thread(
                target=self._on_device_lost,
                args=(serial, reason),
                daemon=True,
            ).start()

    def _note_frame_tick(self) -> None:
        now = time.monotonic()
        self._frame_times.append(now)
        cutoff = now - 2.0
        while self._frame_times and self._frame_times[0] < cutoff:
            self._frame_times.pop(0)
        self._fps_est = len(self._frame_times) / 2.0

    def _detect_display_state(self) -> Tuple[bool, bool]:
        is_land = False
        is_awake = True
        try:
            _, out, _ = self.adb.run_shell(
                self._serial,
                "dumpsys input | grep SurfaceOrientation | head -n 1; dumpsys power | grep mWakefulness= | head -n 2",
                timeout=2.0,
            )
            m = re.search(r"SurfaceOrientation:\s*(\d)", out)
            if m:
                is_land = int(m.group(1)) in (1, 3)
            if "mWakefulness=Dozing" in out or "mWakefulness=Asleep" in out:
                is_awake = False
        except Exception:
            pass
        return is_land, is_awake

    # ==================== Engine 1: On-Device Low-Latency Agent ====================
    def _run_agent_loop(self) -> None:
        pw = self._profile.width if self._profile else 1080
        ph = self._profile.height if self._profile else 2400
        preset = resolve_quality_preset(pw, ph, self._quality)
        fallback_needed = False

        try:
            # 1. Push perfscope-agent.dex to device (19KB, ~15ms)
            code, _, err = self.adb.run_adb(
                ["-s", self._serial, "push", str(AGENT_LOCAL_DEX), AGENT_REMOTE_DEX],
                timeout=8.0,
            )
            if code != 0:
                raise RuntimeError(f"Push agent dex failed: {err.strip()}")
            self.adb.run_shell(self._serial, f"chmod 644 {AGENT_REMOTE_DEX}", timeout=4.0)

            # 2. Check initial screen state
            _, self._screen_on = self._detect_display_state()

            # 3. Forward localabstract socket to free local TCP port
            port = _pick_free_local_port()
            c_fwd, _, e_fwd = self.adb.run_adb(
                ["-s", self._serial, "forward", f"tcp:{port}", "localabstract:perfscope_agent"],
                timeout=6.0,
            )
            if c_fwd != 0:
                raise RuntimeError(f"adb forward failed: {e_fwd.strip()}")
            self._forward_port = port

            # 4. Launch on-device agent process
            cmd = [
                self.adb.adb_bin,
                "-s",
                self._serial,
                "shell",
                f"CLASSPATH={AGENT_REMOTE_DEX} app_process / com.perfscope.agent.Main "
                f"{preset['short_side']} {preset['bitrate']} {preset['fps']} 1",
            ]
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
                creationflags=CREATE_NO_WINDOW,
            )
            self._proc = proc

            # Wait up to 3s for PERFSCOPE_AGENT_READY
            ready_ok = False
            assert proc.stdout is not None
            t_wait = time.monotonic()
            while time.monotonic() - t_wait < 3.0 and not self._stop_event.is_set():
                line = proc.stdout.readline()
                if not line:
                    break
                if b"PERFSCOPE_AGENT_READY" in line:
                    ready_ok = True
                    break
            if not ready_ok:
                raise RuntimeError("Agent did not report READY")

            # 5. Connect TCP socket with TCP_NODELAY (zero Nagle lag)
            sock = None
            for _ in range(15):
                if self._stop_event.is_set():
                    return
                try:
                    sock = socket.create_connection(("127.0.0.1", port), timeout=2.0)
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    sock.settimeout(2.0)
                    break
                except OSError:
                    time.sleep(0.1)
            if sock is None:
                raise RuntimeError("Failed to connect to forwarded agent socket")

            with self._agent_sock_lock:
                self._agent_sock = sock
            self._engine_name = "agent_60fps"
            self._broadcast_meta()

            last_fps_meta = time.monotonic()

            # 6. Binary framed receive loop
            while not self._stop_event.is_set():
                try:
                    hdr = _recv_exact(sock, 16)
                except socket.timeout:
                    # Periodically refresh fps meta even when screen is static
                    now = time.monotonic()
                    if now - last_fps_meta >= 1.2:
                        last_fps_meta = now
                        self._broadcast_meta()
                    continue

                magic, ptype, flags, _, w, h, pw, ph, plen = struct.unpack(">BBBBHHHHI", hdr)
                if magic != AGENT_MAGIC or plen > 8_000_000:
                    raise RuntimeError(f"Protocol desync: magic={magic} len={plen}")
                payload = _recv_exact(sock, plen) if plen > 0 else b""

                is_land = (flags & 1) == 1
                rot = (flags >> 1) & 0x3
                dim_changed = (
                    (w > 0 and (w != self._stream_w or h != self._stream_h))
                    or (pw > 0 and (pw != self._phys_w or ph != self._phys_h))
                    or (is_land != self._landscape)
                    or (rot != self._rotation)
                )
                if w > 0 and h > 0:
                    self._stream_w, self._stream_h = w, h
                if pw > 0 and ph > 0:
                    self._phys_w, self._phys_h = pw, ph
                self._landscape = is_land
                self._rotation = rot

                if ptype == AGENT_PKT_META:
                    try:
                        info = json.loads(payload.decode("utf-8", "replace"))
                        if not info.get("video_ok", True):
                            fallback_needed = True
                            break
                    except Exception:
                        pass
                    self._broadcast_meta()
                elif ptype == AGENT_PKT_CONFIG:
                    self._agent_config_nal = payload
                    self._parser.codec = codec_from_sps(payload)
                    self._broadcast_meta()
                elif ptype == AGENT_PKT_KEY:
                    full_key = (self._agent_config_nal or b"") + payload
                    self._agent_last_keyframe = full_key
                    self._seq += 1
                    self._screen_on = True
                    self._note_frame_tick()
                    if dim_changed:
                        self._broadcast_meta()
                    pkt = pack_mirror_frame(
                        FRAME_H264_KEY,
                        full_key,
                        self._stream_w,
                        self._stream_h,
                        self._seq,
                        self._landscape,
                        self._rotation,
                    )
                    self._broadcast(pkt)
                elif ptype == AGENT_PKT_DELTA:
                    self._seq += 1
                    self._screen_on = True
                    self._note_frame_tick()
                    pkt = pack_mirror_frame(
                        FRAME_H264_DELTA,
                        payload,
                        self._stream_w,
                        self._stream_h,
                        self._seq,
                        self._landscape,
                        self._rotation,
                    )
                    self._broadcast(pkt)
                    now = time.monotonic()
                    if now - last_fps_meta >= 1.5:
                        last_fps_meta = now
                        self._broadcast_meta()
                elif ptype == AGENT_PKT_ERROR:
                    msg = payload.decode("utf-8", "replace")
                    if "VIRTUAL_DISPLAY_UNAVAILABLE" in msg:
                        fallback_needed = True
                        break
                    self._broadcast(json.dumps({"type": "mirror_error", "error": msg}))

        except Exception as exc:
            if not self._stop_event.is_set():
                if not self.adb.is_device_online(self._serial):
                    self._trigger_device_lost("设备已断开连接")
                    return
                fallback_needed = True
                self._broadcast(
                    json.dumps(
                        {
                            "type": "mirror_error",
                            "error": f"Agent 启动受限({exc})，已自动切换兼容 H.264 模式",
                        }
                    )
                )
        finally:
            self._close_agent_socket()
            if self._proc is not None:
                try:
                    self._proc.terminate()
                except Exception:
                    pass
                self._proc = None
            if self._forward_port > 0:
                try:
                    self.adb.run_adb(
                        ["-s", self._serial, "forward", "--remove", f"tcp:{self._forward_port}"],
                        timeout=3.0,
                    )
                except Exception:
                    pass
                self._forward_port = 0

        if fallback_needed and not self._stop_event.is_set():
            self._mode = "h264"
            self._engine_name = "screenrecord_fallback"
            self._run_h264_loop()
            return

        self._running = False

    # ==================== Engine 2: screenrecord H.264 Fallback ====================
    def _run_h264_loop(self) -> None:
        pw = self._profile.width if self._profile else 1080
        ph = self._profile.height if self._profile else 2400
        preset = resolve_quality_preset(pw, ph, self._quality)
        bitrate = preset["bitrate"]

        while not self._stop_event.is_set():
            if not self._profile:
                break
            self._landscape, self._screen_on = self._detect_display_state()
            short_s = preset["short_side"]
            w_p, h_p = compute_aligned_size(self._profile.width, self._profile.height, short_s)
            if self._landscape:
                self._stream_w, self._stream_h = max(w_p, h_p), min(w_p, h_p)
                self._phys_w, self._phys_h = max(self._profile.width, self._profile.height), min(self._profile.width, self._profile.height)
            else:
                self._stream_w, self._stream_h = min(w_p, h_p), max(w_p, h_p)
                self._phys_w, self._phys_h = min(self._profile.width, self._profile.height), max(self._profile.width, self._profile.height)

            self._parser.reset()
            cmd = [
                self.adb.adb_bin,
                "-s",
                self._serial,
                "exec-out",
                "screenrecord",
                "--output-format=h264",
                "--time-limit",
                "0",
                "--size",
                f"{self._stream_w}x{self._stream_h}",
                "--bit-rate",
                str(bitrate),
                "-",
            ]
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    bufsize=0,
                    creationflags=CREATE_NO_WINDOW,
                )
                self._proc = proc
                last_codec = self._parser.codec
                self._broadcast_meta()

                chunk_q: "queue.Queue[Optional[bytes]]" = queue.Queue(maxsize=128)

                def _stdout_reader() -> None:
                    try:
                        assert proc.stdout is not None
                        while not self._stop_event.is_set():
                            data = proc.stdout.read(8192)
                            if not data:
                                break
                            chunk_q.put(data)
                    except Exception:
                        pass
                    finally:
                        chunk_q.put(None)

                r_thread = threading.Thread(target=_stdout_reader, daemon=True)
                r_thread.start()

                def _emit_units(units: List[Tuple[bool, bytes]]) -> None:
                    nonlocal last_codec
                    if self._parser.codec != last_codec:
                        last_codec = self._parser.codec
                        self._broadcast_meta()
                    for is_key, au in units:
                        self._seq += 1
                        self._screen_on = True
                        self._note_frame_tick()
                        pkt = pack_mirror_frame(
                            FRAME_H264_KEY if is_key else FRAME_H264_DELTA,
                            au,
                            self._stream_w,
                            self._stream_h,
                            self._seq,
                            self._landscape,
                            self._rotation,
                        )
                        self._broadcast(pkt)

                while not self._stop_event.is_set():
                    try:
                        chunk = chunk_q.get(timeout=0.04)
                    except queue.Empty:
                        flushed = self._parser.flush_pending()
                        if flushed:
                            _emit_units(flushed)
                        continue
                    if chunk is None:
                        flushed = self._parser.flush_pending()
                        if flushed:
                            _emit_units(flushed)
                        break
                    _emit_units(self._parser.feed(chunk))
            except Exception as exc:
                self._broadcast(json.dumps({"type": "mirror_error", "error": str(exc)}))
            finally:
                if self._proc is not None:
                    try:
                        self._proc.terminate()
                    except Exception:
                        pass
                    self._proc = None

            if not self._stop_event.is_set():
                if not self.adb.is_device_online(self._serial):
                    self._trigger_device_lost("设备已断开连接")
                    return
                self._stop_event.wait(0.35)

        self._running = False

    # ==================== Engine 3: PNG Snapshot Compatibility ====================
    def _run_png_loop(self) -> None:
        self._engine_name = "png_compat"
        self._broadcast_meta()
        while not self._stop_event.is_set():
            t0 = time.monotonic()
            try:
                if self._clients:
                    png = self.adb.capture_screenshot_png(self._serial)
                    self._seq += 1
                    self._note_frame_tick()
                    w = self._profile.width if self._profile else 1080
                    h = self._profile.height if self._profile else 2400
                    pkt = pack_mirror_frame(FRAME_PNG, png, w, h, self._seq, self._landscape, self._rotation)
                    self._broadcast(pkt)
            except Exception as exc:
                if not self.adb.is_device_online(self._serial):
                    self._trigger_device_lost("设备已断开连接")
                    return
                self._broadcast(json.dumps({"type": "mirror_error", "error": str(exc)}))
                self._stop_event.wait(1.0)
                continue
            elapsed = time.monotonic() - t0
            self._stop_event.wait(max(0.05, 0.22 - elapsed))
        self._running = False


def _resolve_keycode(key_val: object) -> Optional[int]:
    k = str(key_val or "").lower().strip()
    if k in KEY_MAP:
        return KEY_MAP[k]
    try:
        return int(k)
    except ValueError:
        return None
