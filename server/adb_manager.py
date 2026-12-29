"""ADB device discovery, persistent shell sessions, and USB->Wi-Fi switching."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Dict, List, Optional, Tuple


from .paths import get_app_dir, get_bundle_dir

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def find_adb_binary() -> str:
    """Locate adb executable: env override, bundled platform-tools, PATH, or standard SDK paths."""
    env_adb = os.environ.get("PERFSCOPE_ADB", "").strip()
    if env_adb and Path(env_adb).is_file():
        return env_adb

    exe_name = "adb.exe" if os.name == "nt" else "adb"
    bundled_candidates = [
        get_app_dir() / "platform-tools" / exe_name,
        get_bundle_dir() / "platform-tools" / exe_name,
    ]
    for path in bundled_candidates:
        if path.is_file():
            return str(path)

    from_path = shutil.which("adb")
    if from_path:
        return from_path

    sdk_roots = [
        os.environ.get("ANDROID_HOME", ""),
        os.environ.get("ANDROID_SDK_ROOT", ""),
    ]
    candidates = [Path(root) / "platform-tools" / exe_name for root in sdk_roots if root]
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA", "")
        if local_app:
            candidates.append(Path(local_app) / "Android" / "Sdk" / "platform-tools" / exe_name)
    else:
        home = Path.home()
        candidates.extend([
            home / "Android" / "Sdk" / "platform-tools" / exe_name,
            home / "Library" / "Android" / "sdk" / "platform-tools" / exe_name,
        ])

    for path in candidates:
        if path.is_file():
            return str(path)
    return "adb"


@dataclass
class AdbDevice:
    serial: str
    state: str
    model: str = ""
    product: str = ""
    device: str = ""
    transport_id: str = ""
    is_wireless: bool = False

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class DeviceProfile:
    serial: str
    model: str = "Unknown"
    device: str = "Unknown"
    manufacturer: str = ""
    android_version: str = ""
    sdk_int: int = 0
    rom_version: str = ""
    kernel: str = ""
    width: int = 1080
    height: int = 2400
    density: int = 440
    refresh_rate: float = 60.0
    supported_refresh_rates: List[float] = field(default_factory=lambda: [60.0])
    wifi_ip: str = ""
    wifi_iface: str = ""
    cpu_count: int = 8
    cpu_max_freqs_khz: List[int] = field(default_factory=list)
    cpu_clusters: Dict[str, List[int]] = field(default_factory=dict)
    gpu_model: str = ""
    gpu_max_mhz: int = 0
    mem_total_mb: int = 0
    thermal_zones: Dict[str, str] = field(default_factory=dict)
    has_root_shell: bool = False
    battery_design_mah: int = 5000

    def to_dict(self) -> dict:
        return asdict(self)


class PersistentAdbShell:
    """Thread-safe persistent interactive `adb shell` session to avoid fork overhead."""

    def __init__(self, adb_bin: str, serial: str):
        self.adb_bin = adb_bin
        self.serial = serial
        self._proc: Optional[subprocess.Popen] = None
        self._lock = threading.Lock()
        self._closed = False

    def _ensure_started(self) -> subprocess.Popen:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        self._terminate_proc()
        self._proc = subprocess.Popen(
            [self.adb_bin, "-s", self.serial, "shell"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=0,
            creationflags=CREATE_NO_WINDOW,
        )
        # Flush initial shell noise / prompt
        self._exec_unlocked("echo __INIT_OK__", timeout=3.0)
        return self._proc

    def _terminate_proc(self) -> None:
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

    def _exec_unlocked(self, script: str, timeout: float = 4.0) -> str:
        proc = self._proc
        if proc is None or proc.poll() is not None or proc.stdin is None or proc.stdout is None:
            raise RuntimeError("Persistent ADB shell is not running")

        marker = f"__PS_END_{uuid.uuid4().hex[:10]}__"
        payload = script.replace("\r\n", "\n").rstrip("\n") + f"\necho {marker}\n"
        proc.stdin.write(payload.encode("utf-8"))
        proc.stdin.flush()

        lines: List[bytes] = []
        result_box: Dict[str, object] = {"done": False, "error": None}
        marker_bytes = marker.encode("ascii")

        def _reader() -> None:
            try:
                assert proc.stdout is not None
                while True:
                    line = proc.stdout.readline()
                    if not line:
                        break
                    if marker_bytes in line:
                        before = line.split(marker_bytes, 1)[0]
                        if before.strip():
                            lines.append(before)
                        result_box["done"] = True
                        return
                    lines.append(line)
            except Exception as exc:
                result_box["error"] = exc

        reader_thread = threading.Thread(target=_reader, daemon=True)
        reader_thread.start()
        reader_thread.join(timeout=timeout)

        if not result_box["done"]:
            self._terminate_proc()
            if result_box["error"]:
                raise RuntimeError(f"ADB shell read error: {result_box['error']}")
            raise TimeoutError(f"ADB shell command timed out after {timeout:.1f}s")

        raw = b"".join(lines).decode("utf-8", errors="replace")
        return raw.replace("\r\n", "\n")

    def execute(self, script: str, timeout: float = 4.0) -> str:
        with self._lock:
            if self._closed:
                raise RuntimeError("PersistentAdbShell has been closed")
            try:
                self._ensure_started()
                return self._exec_unlocked(script, timeout=timeout)
            except Exception:
                # One transparent reconnect attempt
                self._terminate_proc()
                self._ensure_started()
                return self._exec_unlocked(script, timeout=timeout)

    def send_fire_and_forget(self, command: str) -> None:
        """Fast path for touch/key input commands without waiting for marker."""
        with self._lock:
            if self._closed:
                return
            self._ensure_started()
            assert self._proc is not None and self._proc.stdin is not None
            payload = command.replace("\r\n", "\n").rstrip("\n") + "\n"
            self._proc.stdin.write(payload.encode("utf-8"))
            self._proc.stdin.flush()

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._terminate_proc()


class AdbManager:
    """High-level ADB device manager."""

    def __init__(self, adb_bin: Optional[str] = None):
        self.adb_bin = adb_bin or find_adb_binary()
        self._profiles: Dict[str, DeviceProfile] = {}

    def run_adb(self, args: List[str], timeout: float = 10.0) -> Tuple[int, str, str]:
        proc = subprocess.run(
            [self.adb_bin, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=CREATE_NO_WINDOW,
        )
        return proc.returncode, proc.stdout, proc.stderr

    def run_shell(self, serial: str, script: str, timeout: float = 10.0) -> Tuple[int, str, str]:
        proc = subprocess.run(
            [self.adb_bin, "-s", serial, "shell", "sh"],
            input=script.replace("\r\n", "\n"),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=CREATE_NO_WINDOW,
        )
        return proc.returncode, proc.stdout, proc.stderr

    def list_devices(self) -> List[AdbDevice]:
        code, out, _ = self.run_adb(["devices", "-l"], timeout=6.0)
        if code != 0:
            return []
        devices: List[AdbDevice] = []
        for raw_line in out.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("List of devices") or line.startswith("*"):
                continue
            parts = line.split()
            if len(parts) < 2:
                continue
            serial, state = parts[0], parts[1]
            kv = {}
            for tok in parts[2:]:
                if ":" in tok:
                    k, v = tok.split(":", 1)
                    kv[k] = v
            is_wireless = (":" in serial) or serial.startswith("adb-")
            devices.append(
                AdbDevice(
                    serial=serial,
                    state=state,
                    model=kv.get("model", ""),
                    product=kv.get("product", ""),
                    device=kv.get("device", ""),
                    transport_id=kv.get("transport_id", ""),
                    is_wireless=is_wireless,
                )
            )
        return devices

    def is_device_online(self, serial: str) -> bool:
        """Fast (~15ms) check whether `serial` is currently online in `adb devices`."""
        if not serial:
            return False
        try:
            return any(d.serial == serial and d.state == "device" for d in self.list_devices())
        except Exception:
            return False

    def probe_device_profile(self, serial: str, force: bool = False) -> DeviceProfile:
        if not force and serial in self._profiles:
            return self._profiles[serial]

        probe_script = r"""
echo "===PROPS==="
echo "model=$(getprop ro.product.model)"
echo "device=$(getprop ro.product.device)"
echo "manufacturer=$(getprop ro.product.manufacturer)"
echo "release=$(getprop ro.build.version.release)"
echo "sdk=$(getprop ro.build.version.sdk)"
echo "mios=$(getprop ro.mi.os.version.name)"
echo "miui=$(getprop ro.miui.ui.version.name)"
echo "kernel=$(uname -r)"
echo "===WM==="
wm size 2>/dev/null
wm density 2>/dev/null
echo "===DISPLAY==="
dumpsys display | grep -E "DisplayDeviceInfo|mActiveSfDisplayMode|supportedRefreshRates|renderFrameRate" | head -n 12
echo "===NET==="
ip -4 addr 2>/dev/null | grep -E "^[0-9]+:|inet "
echo "===CPU==="
for c in /sys/devices/system/cpu/cpu[0-9]*; do
  n=$(basename "$c")
  mx=$(cat "$c/cpufreq/cpuinfo_max_freq" 2>/dev/null)
  [ -n "$mx" ] && echo "$n=$mx"
done
echo "===GPU==="
echo "model=$(cat /sys/class/kgsl/kgsl-3d0/gpu_model 2>/dev/null)"
echo "gles=$(dumpsys SurfaceFlinger | grep -i 'GLES:' | head -n 1)"
echo "max=$(cat /sys/class/kgsl/kgsl-3d0/max_gpuclk 2>/dev/null)"
echo "===MEM==="
grep -E "^MemTotal:" /proc/meminfo 2>/dev/null
echo "===THERMAL==="
for z in /sys/class/thermal/thermal_zone*; do
  t=$(cat "$z/type" 2>/dev/null)
  v=$(cat "$z/temp" 2>/dev/null)
  [ -n "$t" ] && [ -n "$v" ] && echo "$(basename "$z")|$t|$v"
done
echo "===ROOT==="
if command -v su >/dev/null 2>&1; then
  su -c id 2>/dev/null
fi
"""
        _, out, _ = self.run_shell(serial, probe_script, timeout=10.0)
        profile = parse_device_profile(serial, out)
        self._profiles[serial] = profile
        return profile

    def enable_wireless_adb(self, usb_serial: str, port: int = 5555) -> dict:
        """Switch a USB-connected device to TCP/IP wireless ADB and connect."""
        profile = self.probe_device_profile(usb_serial, force=True)
        ip = profile.wifi_ip
        if not ip:
            return {
                "ok": False,
                "message": "未检测到手机 Wi-Fi 局域网 IP，请确认手机与电脑连接在同一 Wi-Fi。",
            }

        code, out, err = self.run_adb(["-s", usb_serial, "tcpip", str(port)], timeout=8.0)
        if code != 0:
            return {
                "ok": False,
                "message": f"开启 tcpip {port} 失败: {(err or out).strip()}",
            }

        time.sleep(1.4)
        target = f"{ip}:{port}"
        c2, o2, e2 = self.run_adb(["connect", target], timeout=8.0)
        msg = (o2 or e2).strip()
        ok = c2 == 0 and ("connected" in msg.lower() or "already connected" in msg.lower())
        return {
            "ok": ok,
            "ip": ip,
            "port": port,
            "wireless_serial": target,
            "wifi_iface": profile.wifi_iface,
            "message": msg or ("已连接无线 ADB，现在可以拔掉 USB 线测真实整机功耗" if ok else "无线连接失败"),
        }

    def connect_wireless(self, address: str) -> dict:
        addr = address.strip()
        if not addr:
            return {"ok": False, "message": "请输入 IP:端口（如 192.168.1.100:5555）"}
        if ":" not in addr:
            addr = f"{addr}:5555"
        code, out, err = self.run_adb(["connect", addr], timeout=8.0)
        msg = (out or err).strip()
        ok = code == 0 and ("connected" in msg.lower() or "already connected" in msg.lower())
        return {"ok": ok, "serial": addr, "message": msg}

    def disconnect_wireless(self, address: str) -> dict:
        code, out, err = self.run_adb(["disconnect", address.strip()], timeout=6.0)
        msg = (out or err).strip()
        return {"ok": code == 0, "message": msg or "已断开"}

    def list_packages(self, serial: str, third_party_only: bool = True) -> List[str]:
        flag = "-3" if third_party_only else ""
        code, out, _ = self.run_shell(serial, f"pm list packages {flag} | sort", timeout=8.0)
        if code != 0:
            return []
        pkgs = []
        for line in out.splitlines():
            line = line.strip()
            if line.startswith("package:"):
                pkgs.append(line[len("package:") :].strip())
        return pkgs

    def capture_screenshot_png(self, serial: str) -> bytes:
        proc = subprocess.run(
            [self.adb_bin, "-s", serial, "exec-out", "screencap", "-p"],
            capture_output=True,
            timeout=10.0,
            creationflags=CREATE_NO_WINDOW,
        )
        if proc.returncode != 0 or not proc.stdout.startswith(b"\x89PNG"):
            raise RuntimeError("screencap failed")
        return proc.stdout

    def create_shell(self, serial: str) -> PersistentAdbShell:
        return PersistentAdbShell(self.adb_bin, serial)


def _split_sections(text: str) -> Dict[str, str]:
    sections: Dict[str, List[str]] = {}
    current = ""
    for line in text.splitlines():
        m = re.match(r"^===([A-Z0-9_]+)===$", line.strip())
        if m:
            current = m.group(1)
            sections.setdefault(current, [])
        elif current:
            sections[current].append(line)
    return {k: "\n".join(v) for k, v in sections.items()}


def _classify_cpu_clusters(max_freqs_khz: List[int]) -> Dict[str, List[int]]:
    if not max_freqs_khz:
        return {}
    unique_sorted = sorted(set(max_freqs_khz))
    if len(unique_sorted) == 1:
        return {"all": list(range(len(max_freqs_khz)))}
    if len(unique_sorted) == 2:
        low, high = unique_sorted[0], unique_sorted[1]
        return {
            "little": [i for i, f in enumerate(max_freqs_khz) if f == low],
            "big": [i for i, f in enumerate(max_freqs_khz) if f == high],
        }
    # 3+ tiers (e.g. Snapdragon 870: 1.80GHz / 2.42GHz / 3.19GHz)
    low, mid, high = unique_sorted[0], unique_sorted[1], unique_sorted[-1]
    return {
        "little": [i for i, f in enumerate(max_freqs_khz) if f <= low],
        "mid": [i for i, f in enumerate(max_freqs_khz) if low < f < high],
        "prime": [i for i, f in enumerate(max_freqs_khz) if f >= high],
    }


def _pick_thermal_zones(raw_lines: str) -> Dict[str, str]:
    entries: List[Tuple[str, str, int]] = []
    for line in raw_lines.splitlines():
        parts = line.strip().split("|")
        if len(parts) != 3:
            continue
        zone, ztype, zval = parts[0], parts[1].strip(), parts[2].strip()
        try:
            v = int(zval)
        except ValueError:
            continue
        # Normalize millidegree vs degree check: filter dead sensors (-40000, -273000, 0)
        temp_c = v / 1000.0 if abs(v) >= 1000 else float(v)
        if temp_c < 5.0 or temp_c > 125.0:
            continue
        entries.append((zone, ztype, v))

    def find_best(patterns: List[str]) -> Optional[str]:
        for pat in patterns:
            rx = re.compile(pat, re.IGNORECASE)
            for zone, ztype, _ in entries:
                if rx.search(ztype):
                    return zone
        return None

    chosen: Dict[str, str] = {}
    mapping = {
        "cpu": [r"^apc-1-max-step$", r"^cpuss-0-usr$", r"^cpu_therm$", r"^cpu-1-5-usr$", r"^cpu-0-0-usr$", r"cpu.*max", r"cpu"],
        "gpu": [r"^gpuss-max-step$", r"^gpuss-0-usr$", r"^gpuss-1-usr$", r"gpu"],
        "ddr": [r"^ddr-usr$", r"^ddr-step$", r"^pop-mem-step$", r"ddr"],
        "board": [r"^quiet_therm$", r"^skin", r"^board", r"^xo-therm", r"^aoss0-usr$"],
        "battery": [r"^battery$", r"^batt"],
    }
    for key, pats in mapping.items():
        z = find_best(pats)
        if z:
            chosen[key] = z
    return chosen


def parse_device_profile(serial: str, raw_output: str) -> DeviceProfile:
    sec = _split_sections(raw_output)
    profile = DeviceProfile(serial=serial)

    props: Dict[str, str] = {}
    for line in sec.get("PROPS", "").splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            props[k.strip()] = v.strip()

    profile.model = props.get("model") or serial
    profile.device = props.get("device") or ""
    profile.manufacturer = props.get("manufacturer") or ""
    profile.android_version = props.get("release") or ""
    try:
        profile.sdk_int = int(props.get("sdk", "0") or 0)
    except ValueError:
        profile.sdk_int = 0
    mios = props.get("mios", "")
    miui = props.get("miui", "")
    profile.rom_version = f"HyperOS {mios}" if mios else (f"MIUI {miui}" if miui else f"Android {profile.android_version}")
    profile.kernel = props.get("kernel", "")

    wm_text = sec.get("WM", "")
    m_size = re.search(r"Override size:\s*(\d+)x(\d+)", wm_text) or re.search(r"Physical size:\s*(\d+)x(\d+)", wm_text)
    if m_size:
        profile.width, profile.height = int(m_size.group(1)), int(m_size.group(2))
    m_den = re.search(r"Override density:\s*(\d+)", wm_text) or re.search(r"Physical density:\s*(\d+)", wm_text)
    if m_den:
        profile.density = int(m_den.group(1))

    disp_text = sec.get("DISPLAY", "")
    # Prefer the primary physical DisplayDeviceInfo (exclude VIRTUAL / subscreen FLAG_OWN_CONTENT_ONLY)
    primary_disp_text = disp_text
    dev_info_lines = [ln for ln in disp_text.splitlines() if "DisplayDeviceInfo{" in ln]
    if dev_info_lines:
        scored_disp = []
        for ln in dev_info_lines:
            if "type VIRTUAL" in ln:
                continue
            score = 0
            if "type INTERNAL" in ln:
                score += 100
            if "FLAG_ALLOWED_TO_BE_DEFAULT_DISPLAY" in ln:
                score += 40
            if "FLAG_OWN_CONTENT_ONLY" in ln or "FLAG_PRESENTATION" in ln:
                score -= 80
            m_wh = re.search(r",\s*(\d+)\s*x\s*(\d+),", ln)
            area = (int(m_wh.group(1)) * int(m_wh.group(2))) if m_wh else 0
            scored_disp.append((score, area, ln))
        if scored_disp:
            scored_disp.sort(key=lambda x: (x[0], x[1]), reverse=True)
            primary_disp_text = scored_disp[0][2]

    m_rr = (
        re.search(r"renderFrameRate\s+([\d.]+)", primary_disp_text)
        or re.search(r"refreshRate=([\d.]+)", disp_text)
        or re.search(r"peakRefreshRate=([\d.]+)", disp_text)
    )
    if m_rr:
        profile.refresh_rate = round(float(m_rr.group(1)), 1)

    rates: List[float] = []
    m_sup = re.search(r"supportedRefreshRates\s*\[([^\]]+)\]", primary_disp_text) or re.search(
        r"supportedRefreshRates\s*\[([^\]]+)\]", disp_text
    )
    if m_sup:
        for tok in m_sup.group(1).split(","):
            try:
                rates.append(round(float(tok.strip()), 1))
            except ValueError:
                pass
    else:
        m_modes = re.search(r"supportedModes\s*\[(.+?)\](?:,\s*colorMode|$)", primary_disp_text)
        if m_modes:
            modes_str = m_modes.group(1)
            for m_fps in re.finditer(r"fps=([\d.]+)", modes_str):
                try:
                    rates.append(round(float(m_fps.group(1)), 1))
                except ValueError:
                    pass
            for m_alt in re.finditer(r"alternativeRefreshRates=\[([^\]]*)\]", modes_str):
                for tok in m_alt.group(1).split(","):
                    tok = tok.strip()
                    if tok:
                        try:
                            rates.append(round(float(tok), 1))
                        except ValueError:
                            pass
    if rates:
        profile.supported_refresh_rates = sorted(set(r for r in rates if 10.0 <= r <= 360.0))

    # Network interfaces: scan all wlan* first (handles wlan0, wlan1, etc.)
    cur_iface = ""
    fallback_ip = ""
    fallback_iface = ""
    for line in sec.get("NET", "").splitlines():
        m_if = re.match(r"^\d+:\s*([^:@]+)", line.strip())
        if m_if:
            cur_iface = m_if.group(1).strip()
            continue
        m_ip = re.search(r"inet\s+(\d+\.\d+\.\d+\.\d+)/", line)
        if m_ip:
            ip = m_ip.group(1)
            if ip.startswith("127."):
                continue
            if cur_iface.startswith("wlan"):
                profile.wifi_ip = ip
                profile.wifi_iface = cur_iface
                break
            if not fallback_ip and not cur_iface.startswith(("rmnet", "tun", "ccmni", "dummy")):
                fallback_ip = ip
                fallback_iface = cur_iface
    if not profile.wifi_ip and fallback_ip:
        profile.wifi_ip = fallback_ip
        profile.wifi_iface = fallback_iface

    # CPU topology
    cpu_freqs: Dict[int, int] = {}
    for line in sec.get("CPU", "").splitlines():
        m_c = re.match(r"cpu(\d+)=(\d+)", line.strip())
        if m_c:
            cpu_freqs[int(m_c.group(1))] = int(m_c.group(2))
    if cpu_freqs:
        n_cpus = max(cpu_freqs.keys()) + 1
        profile.cpu_count = n_cpus
        profile.cpu_max_freqs_khz = [cpu_freqs.get(i, 0) for i in range(n_cpus)]
        profile.cpu_clusters = _classify_cpu_clusters(profile.cpu_max_freqs_khz)

    # GPU (Qualcomm kgsl or fallback to SurfaceFlinger GLES renderer string for MTK/Mali/etc.)
    gles_line = ""
    for line in sec.get("GPU", "").splitlines():
        if line.startswith("model="):
            profile.gpu_model = line.split("=", 1)[1].strip()
        elif line.startswith("gles="):
            gles_line = line.split("=", 1)[1].strip()
        elif line.startswith("max="):
            try:
                v = int(line.split("=", 1)[1].strip())
                profile.gpu_max_mhz = v // 1_000_000 if v > 10_000 else v
            except ValueError:
                pass
    if not profile.gpu_model and gles_line:
        # Format: "GLES: ARM, Mali-G925-Immortalis MC12, OpenGL ES 3.2 ..."
        parts = [p.strip() for p in gles_line.replace("GLES:", "").split(",")]
        if len(parts) >= 2 and parts[1]:
            profile.gpu_model = parts[1]
        elif parts and parts[0]:
            profile.gpu_model = parts[0]

    # Memory
    m_mem = re.search(r"MemTotal:\s*(\d+)\s*kB", sec.get("MEM", ""))
    if m_mem:
        profile.mem_total_mb = round(int(m_mem.group(1)) / 1024.0)

    # Thermal zones
    profile.thermal_zones = _pick_thermal_zones(sec.get("THERMAL", ""))

    # Root shell availability
    profile.has_root_shell = "uid=0(" in sec.get("ROOT", "")

    # Default design capacity fallback (users can override in Settings)
    dev_l = profile.device.lower()
    if dev_l == "alioth":
        profile.battery_design_mah = 4520
    elif dev_l == "turner":
        profile.battery_design_mah = 7500
    elif dev_l in ("star", "mars"):
        profile.battery_design_mah = 5000
    else:
        profile.battery_design_mah = 5000

    return profile
