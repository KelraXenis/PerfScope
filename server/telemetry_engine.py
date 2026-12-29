"""High-precision Android frame, pipeline, CPU/GPU, thermal, memory, and power telemetry."""

from __future__ import annotations

import math
import re
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Deque, Dict, List, Optional, Tuple

from .adb_manager import DeviceProfile, PersistentAdbShell


INT64_MAX = 9223372036854775807
INT64_MIN = -(1 << 63)

NOISE_LAYER_KEYWORDS = (
    "InputSink",
    "StatusBar",
    "NavigationBar",
    "RoundCorner",
    "GestureStub",
    "AntiMistakeTouchView",
    "DockAssistantView",
    "DynamicIslandWindow",
    "NotificationShade",
    "animation-leash",
    "transition-leash",
    "ActivityRecord{",
    "Bounds for",
    "WallpaperWindowToken",
    "PointerEventDispatcher",
    "ImePlaceholder",
    "ImeContainer",
    "screenFade-container",
    "com.xiaomi.misubscreenui",
    "SubScreenMainActivity",
    "MirrorRoot",
    "RootWrapper",
)

HEX_WINDOW_PREFIX_RX = re.compile(r"^[0-9a-f]{6,8}\s+")
SUBSCREEN_PACKAGES = ("com.xiaomi.misubscreenui",)


def parse_sf_layer_list(raw: str, primary_only: bool = True) -> List[str]:
    """Parse `dumpsys SurfaceFlinger --list` across Android 10..17 formats.

    - Android 15-17 emits `RequestedLayerState{VRI-pkg/act#2818 parentId=2091}`.
    - Android 10-14 groups layers under `Display 0 name=...`, `Display 2 name=...`
      (e.g. Xiaomi 11 Ultra rear mini subscreen), and `RootWrapper` / `MirrorRoot`
      (virtual displays). When `primary_only=True`, secondary & virtual display
      subtrees are excluded so FPS never locks onto a turned-off rear display.
    """
    layers: List[str] = []
    seen = set()
    req_rx = re.compile(
        r"^RequestedLayerState\{(.+?)(?:\s+(?:parentId|relativeParentId|z)=\S+)*\}$"
    )
    disp_hdr_rx = re.compile(r"^Display\s+(\d+)\b")
    current_display: Optional[int] = None

    for raw_line in raw.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m = req_rx.match(line)
        name = m.group(1).strip() if m else line
        if not name:
            continue

        if primary_only:
            md = disp_hdr_rx.match(name)
            if md:
                current_display = int(md.group(1))
                continue
            if name.startswith("RootWrapper#") or name.startswith("MirrorRoot#"):
                current_display = 999
                continue
            if current_display is not None and current_display != 0:
                continue

        if name not in seen:
            seen.add(name)
            layers.append(name)
    return layers


def _extract_layer_id(layer_name: str) -> int:
    m = re.search(r"#(\d+)$", layer_name)
    return int(m.group(1)) if m else 0


def filter_selectable_layers(layers: List[str]) -> List[str]:
    """Return user-relevant candidate layers for dropdown display."""
    out = []
    for layer in layers:
        if any(bad in layer for bad in NOISE_LAYER_KEYWORDS):
            continue
        if (
            "SurfaceView" in layer
            or layer.startswith("VRI-")
            or "/" in layer
            or "BLAST" in layer
        ):
            out.append(layer)
    # Sort newest (#id descending) first
    out.sort(key=_extract_layer_id, reverse=True)
    return out


def select_best_layers(
    layers: List[str], focus_pkg: str, focus_activity: str = ""
) -> List[str]:
    """Return ranked candidate SurfaceFlinger layers for the foreground app.

    Prefers `SurfaceView` (games / video / Vulkan / GLES) first, then `VRI-`
    main window layer (native Android UI / Compose / Flutter), ranked by newest `#id`.
    """
    if not focus_pkg:
        return filter_selectable_layers(layers)[:3]

    scored: List[Tuple[int, int, str]] = []
    act_short = focus_activity.split(".")[-1] if focus_activity else ""
    for layer in layers:
        if any(bad in layer for bad in NOISE_LAYER_KEYWORDS):
            continue
        if focus_pkg not in layer:
            continue
        score = 10
        is_hex_container = bool(HEX_WINDOW_PREFIX_RX.match(layer))
        if "SurfaceView" in layer:
            score += 100
            if "Background for" in layer:
                score -= 70
        elif layer.startswith("VRI-"):
            score += 85
        elif "/" in layer:
            score += 65
        # Android 12-14 emits BOTH a WindowState container (`f997cfb pkg/act#100`, 0 frames)
        # and a BLAST BufferQueue child (`pkg/act#101`, real frames). Strongly prefer BufferQueue!
        if is_hex_container:
            score -= 45
        else:
            score += 20
        if act_short and act_short in layer:
            score += 15
        if "BLAST" in layer:
            score += 10
        scored.append((score, _extract_layer_id(layer), layer))

    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return [item[2] for item in scored]


def _extract_focus_from_lines(lines: List[str]) -> Tuple[str, str]:
    for key in ("mCurrentFocus", "mFocusedApp"):
        for line in lines:
            if key not in line or "null" in line.lower():
                continue
            m = re.search(r"([a-zA-Z0-9_]+(?:\.[a-zA-Z0-9_]+)+)/([^\s\}]+)", line)
            if m:
                pkg, act = m.group(1), m.group(2)
                if pkg in SUBSCREEN_PACKAGES:
                    continue
                if act.startswith("."):
                    act = pkg + act
                return pkg, act
    return "", ""


def parse_focus_window(raw: str) -> Tuple[str, str]:
    """Extract foreground (package, activity) strictly preferring primary Display #0.

    Multi-display phones (e.g. Xiaomi 11 Ultra rear subscreen Display #2, virtual
    mirror displays Display #16) often list secondary displays BEFORE Display #0 in
    `dumpsys window displays`. Grouping by `mDisplayId=` ensures Display #0 wins.
    """
    blocks: Dict[int, List[str]] = {}
    cur_disp = -1
    has_disp_headers = False
    disp_rx = re.compile(r"Display:\s*mDisplayId=(\d+)|^\s*Display\s+#?(\d+)\b")

    for line in raw.splitlines():
        md = disp_rx.search(line)
        if md:
            has_disp_headers = True
            cur_disp = int(md.group(1) or md.group(2))
            blocks.setdefault(cur_disp, [])
            continue
        blocks.setdefault(cur_disp, []).append(line)

    if has_disp_headers:
        if 0 in blocks:
            pkg, act = _extract_focus_from_lines(blocks[0])
            if pkg:
                return pkg, act
        # Fallback to other displays only if Display #0 had no focused app
        for did in sorted(blocks.keys()):
            if did == 0:
                continue
            pkg, act = _extract_focus_from_lines(blocks[did])
            if pkg:
                return pkg, act
        return "", ""

    return _extract_focus_from_lines(blocks.get(-1, []))


def parse_sf_latency(raw: str) -> Tuple[int, List[Tuple[int, int, int]]]:
    """Parse `dumpsys SurfaceFlinger --latency` into (refresh_period_ns, rows)."""
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    if not lines:
        return 0, []
    try:
        refresh_period_ns = int(lines[0])
    except ValueError:
        return 0, []

    rows: List[Tuple[int, int, int]] = []
    for ln in lines[1:]:
        parts = ln.split()
        if len(parts) < 3:
            continue
        try:
            desired, actual, ready = int(parts[0]), int(parts[1]), int(parts[2])
        except ValueError:
            continue
        if actual <= 0 or actual >= INT64_MAX:
            continue
        rows.append((desired, actual, ready))
    rows.sort(key=lambda r: r[1])
    return refresh_period_ns, rows


def parse_gfxinfo_framestats(
    raw: str, last_vsync_id: int = 0
) -> Tuple[int, List[dict]]:
    """Parse Android 12-17 `dumpsys gfxinfo <pkg> framestats` PROFILEDATA.

    Returns (max_vsync_id, list of per-frame pipeline breakdowns in ms).
    """
    lines = raw.splitlines()
    header: Optional[List[str]] = None
    frames: List[dict] = []
    max_id = last_vsync_id

    i = 0
    while i < len(lines):
        line = lines[i].strip()
        if line == "---PROFILEDATA---":
            if i + 1 < len(lines) and lines[i + 1].strip().startswith("Flags,"):
                header = [c.strip() for c in lines[i + 1].strip().rstrip(",").split(",")]
                i += 2
                continue
            else:
                header = None
        elif header and line and line[0].isdigit():
            vals = line.rstrip(",").split(",")
            if len(vals) >= len(header):
                row = {}
                valid = True
                for col, val in zip(header, vals):
                    try:
                        row[col] = int(val)
                    except ValueError:
                        valid = False
                        break
                if valid and row.get("Flags", 0) == 0:
                    vid = row.get("FrameTimelineVsyncId") or row.get("IntendedVsync", 0)
                    if vid > last_vsync_id:
                        if vid > max_id:
                            max_id = vid
                        intended = row.get("IntendedVsync", 0)
                        vsync = row.get("Vsync", intended)
                        inp = row.get("HandleInputStart", vsync)
                        anim = row.get("AnimationStart", inp)
                        trav = row.get("PerformTraversalsStart", anim)
                        sync_q = row.get("SyncQueued", row.get("SyncStart", trav))
                        issue = row.get("IssueDrawCommandsStart", sync_q)
                        swap = row.get("SwapBuffers", issue)
                        done = row.get("FrameCompleted", swap)
                        gpu_done = row.get("GpuCompleted", done)
                        present = row.get("DisplayPresentTime", done)

                        def ms_diff(a: int, b: int) -> float:
                            if a <= 0 or b <= 0 or a < b:
                                return 0.0
                            diff = (a - b) / 1_000_000.0
                            return round(diff, 3) if diff < 2000.0 else 0.0

                        total_ms = ms_diff(done, intended)
                        gpu_ms = ms_diff(gpu_done, swap) if gpu_done >= swap else 0.0
                        frames.append(
                            {
                                "vsync_id": vid,
                                "present_ns": present if present > 0 else done,
                                "vsync_miss_ms": ms_diff(vsync, intended),
                                "input_ms": ms_diff(anim, inp),
                                "anim_ms": ms_diff(trav, anim),
                                "ui_ms": ms_diff(sync_q, trav),
                                "sync_ms": ms_diff(issue, sync_q),
                                "draw_ms": ms_diff(swap, issue),
                                "gpu_ms": gpu_ms,
                                "total_ms": total_ms,
                            }
                        )
        i += 1

    return max_id, frames


def parse_batteryproperties_parcel(raw: str) -> Optional[int]:
    """Decode signed 64-bit `BatteryProperty.mValueLong` from `service call batteryproperties 1 i32 <prop>`."""
    words: List[int] = []
    for line in raw.splitlines():
        m = re.match(r"^\s*0x[0-9a-fA-F]+:\s*((?:[0-9a-fA-F]{8}\s*)+)", line)
        if m:
            for tok in m.group(1).split():
                words.append(int(tok, 16))
    # Layout: [0]=exception, [1]=status(0=OK), [2]=non-null(1), [3]=val_lo32, [4]=val_hi32
    if len(words) < 5:
        return None
    if words[0] != 0 or words[1] != 0 or words[2] != 1:
        return None
    u64 = (words[4] << 32) | words[3]
    val = u64 - (1 << 64) if u64 >= (1 << 63) else u64
    if val == INT64_MIN or val == INT64_MAX:
        return None
    return val


def parse_dumpsys_battery(raw: str) -> dict:
    info = {
        "ac_powered": False,
        "usb_powered": False,
        "wireless_powered": False,
        "status": 0,
        "level": 0,
        "voltage_mv": 0,
        "temp_c": 0.0,
        "charge_counter_uah": 0,
    }
    for line in raw.splitlines():
        s = line.strip()
        if s.startswith("AC powered:"):
            info["ac_powered"] = "true" in s.lower()
        elif s.startswith("USB powered:"):
            info["usb_powered"] = "true" in s.lower()
        elif s.startswith("Wireless powered:"):
            info["wireless_powered"] = "true" in s.lower()
        elif s.startswith("status:"):
            try:
                info["status"] = int(s.split(":", 1)[1].strip())
            except ValueError:
                pass
        elif s.startswith("level:"):
            try:
                info["level"] = int(s.split(":", 1)[1].strip())
            except ValueError:
                pass
        elif s.startswith("voltage:"):
            try:
                v = int(s.split(":", 1)[1].strip())
                info["voltage_mv"] = v // 1000 if v > 100_000 else v
            except ValueError:
                pass
        elif s.startswith("temperature:"):
            try:
                info["temp_c"] = round(int(s.split(":", 1)[1].strip()) / 10.0, 1)
            except ValueError:
                pass
        elif s.startswith("Charge counter:"):
            try:
                info["charge_counter_uah"] = int(s.split(":", 1)[1].strip())
            except ValueError:
                pass
    return info


def compute_low_fps(frametimes_ms: List[float], fraction: float = 0.01) -> float:
    """Compute 1% Low or 0.1% Low FPS from frametime list (ms)."""
    valid = [ft for ft in frametimes_ms if 0.5 <= ft <= 2000.0]
    if not valid:
        return 0.0
    valid.sort(reverse=True)
    # Time-weighted worst `fraction` (industry standard CapFrameX / PerfDog method)
    total_time = sum(valid)
    target_time = total_time * fraction
    acc = 0.0
    count = 0
    for ft in valid:
        acc += ft
        count += 1
        if acc >= target_time:
            break
    avg_worst_ms = acc / max(1, count)
    return round(1000.0 / avg_worst_ms, 1) if avg_worst_ms > 0 else 0.0


def compute_jank_counts(
    frametimes_ms: List[float],
    prev_tail: List[float],
    vsync_ms: float = 8.333,
    strict_high_refresh: bool = False,
) -> Tuple[int, int, List[float]]:
    """Compute (jank, big_jank, updated_tail3) for a batch of frametimes."""
    jank = 0
    big_jank = 0
    window = list(prev_tail[-3:])

    jank_floor = (2.0 * vsync_ms) if strict_high_refresh else 83.33
    big_floor = (3.0 * vsync_ms) if strict_high_refresh else 125.0

    for ft in frametimes_ms:
        if len(window) >= 3:
            avg3 = (window[-1] + window[-2] + window[-3]) / 3.0
            if ft > 2.0 * avg3:
                if ft > big_floor:
                    big_jank += 1
                    jank += 1
                elif ft > jank_floor:
                    jank += 1
        window.append(ft)
        if len(window) > 3:
            window.pop(0)
    return jank, big_jank, window


def compute_stddev(values: List[float]) -> float:
    if len(values) < 2:
        return 0.0
    mean = sum(values) / len(values)
    var = sum((x - mean) ** 2 for x in values) / len(values)
    return round(math.sqrt(var), 2)


@dataclass
class TelemetryConfig:
    interval_s: float = 1.0
    target_layer: str = "AUTO"
    target_package: str = "AUTO"
    strict_high_refresh_jank: bool = False
    idle_gap_ms: float = 1000.0
    battery_capacity_mah: int = 5000
    battery_nominal_v: float = 3.87
    collect_pipeline: bool = True
    collect_meminfo_every: int = 3


class TelemetryCollector:
    """Stateful high-precision telemetry collector bound to one ADB device."""

    def __init__(
        self,
        shell: PersistentAdbShell,
        profile: DeviceProfile,
        config: Optional[TelemetryConfig] = None,
    ):
        self.shell = shell
        self.profile = profile
        self.config = config or TelemetryConfig(battery_capacity_mah=profile.battery_design_mah)

        # Frame state
        self._active_layer: str = ""
        self._last_present_ns: int = 0
        self._jank_tail: List[float] = []
        self._rolling_frametimes: Deque[float] = deque(maxlen=600)
        self._last_gfx_vsync_id: int = 0
        self._last_gfx_pkg: str = ""
        self._last_tick_mono: float = 0.0

        # CPU / process / GPU delta state
        self._prev_cpu_totals: Dict[str, Tuple[int, int]] = {}
        self._prev_proc_ticks: Optional[Tuple[int, int, int]] = None  # (pid, proc_jiffies, total_jiffies)

        # Power integration state
        self._cum_mah: float = 0.0
        self._cum_wh: float = 0.0
        self._detected_qcom_inverted: Optional[bool] = None

        # Cached slower-rate metrics
        self._tick_index: int = 0
        self._cached_mem_detail: dict = {
            "pss_mb": 0.0,
            "native_mb": 0.0,
            "dalvik_mb": 0.0,
            "graphics_mb": 0.0,
        }
        self._last_candidates: List[str] = []

    def reset_session_counters(self) -> None:
        self._rolling_frametimes.clear()
        self._jank_tail.clear()
        self._cum_mah = 0.0
        self._cum_wh = 0.0
        self._last_present_ns = 0
        self._last_gfx_vsync_id = 0
        self._tick_index = 0
        self._last_tick_mono = 0.0

    def _build_base_batch_script(self) -> str:
        # Build thermal read lines once from discovered profile zones
        thermal_cmds = []
        for name, zone in self.profile.thermal_zones.items():
            thermal_cmds.append(
                f'echo "{name}=$(cat /sys/class/thermal/{zone}/temp 2>/dev/null)"'
            )
        if thermal_cmds:
            thermal_block = "\n".join(thermal_cmds)
        else:
            # Universal Android 11-17 fallback (MTK / non-root SELinux devices like Redmi K Pad)
            thermal_block = "dumpsys thermalservice 2>/dev/null | grep -E 'Current temperatures from HAL:|Temperature\\{'"

        cpu_count = max(1, self.profile.cpu_count)
        return f"""
echo "===FOCUS==="
dumpsys window displays | grep -E "Display: mDisplayId=|mCurrentFocus=|mFocusedApp="
echo "===SFLIST==="
dumpsys SurfaceFlinger --list
echo "===DISPLAY==="
dumpsys display | grep -E "DisplayDeviceInfo|mActiveSfDisplayMode|renderFrameRate|mCurrentOrientation|rotation=" | head -n 12
echo "===CPUFREQ==="
for c in $(seq 0 {cpu_count - 1}); do
  echo "c$c=$(cat /sys/devices/system/cpu/cpu$c/cpufreq/scaling_cur_freq 2>/dev/null)"
done
echo "===CPUSTAT==="
head -n {cpu_count + 2} /proc/stat 2>/dev/null
echo "===GPU==="
echo "busy=$(cat /sys/class/kgsl/kgsl-3d0/gpubusy 2>/dev/null)"
echo "clk=$(cat /sys/class/kgsl/kgsl-3d0/gpuclk 2>/dev/null)"
echo "===THERMAL==="
{thermal_block}
echo "===BATTERY==="
dumpsys battery | grep -E "powered:|status:|level:|voltage:|temperature:|Charge counter:"
echo "===BATT_CURR==="
service call batteryproperties 1 i32 2 2>/dev/null
echo "===MEMINFO_SYS==="
grep -E "^(MemTotal|MemAvailable|MemFree):" /proc/meminfo 2>/dev/null
"""

    def sample_once(self) -> dict:
        now_wall = time.time()
        now_mono = time.perf_counter()
        dt_s = (now_mono - self._last_tick_mono) if self._last_tick_mono > 0 else self.config.interval_s
        dt_s = max(0.2, min(dt_s, 10.0))
        self._last_tick_mono = now_mono
        self._tick_index += 1

        # Phase 1: Base telemetry + active focus + SF layer list (single shell round-trip)
        raw1 = self.shell.execute(self._build_base_batch_script(), timeout=5.0)
        sec1 = _split_batch_sections(raw1)

        focus_pkg, focus_act = parse_focus_window(sec1.get("FOCUS", ""))
        target_pkg = (
            self.config.target_package
            if self.config.target_package and self.config.target_package != "AUTO"
            else focus_pkg
        )

        all_layers = parse_sf_layer_list(sec1.get("SFLIST", ""))
        self._last_candidates = filter_selectable_layers(all_layers)

        if self.config.target_layer and self.config.target_layer != "AUTO":
            candidate_layers = [self.config.target_layer]
        else:
            candidate_layers = select_best_layers(all_layers, target_pkg, focus_act)
            if not candidate_layers and self._last_candidates:
                candidate_layers = self._last_candidates[:3]

        # Phase 2: Latency (up to 3 top candidates in one round-trip) + gfxinfo + proc stat/meminfo
        p2_cmds = []
        probe_layers = candidate_layers[:3]
        for idx, lyr in enumerate(probe_layers, start=1):
            safe_l = lyr.replace('"', '\\"')
            p2_cmds.append(f'echo "===SFLAT{idx}==="')
            p2_cmds.append(f'dumpsys SurfaceFlinger --latency "{safe_l}" 2>/dev/null')

        if target_pkg:
            safe_pkg = re.sub(r"[^a-zA-Z0-9._:-]", "", target_pkg)
            p2_cmds.append('echo "===PROC==="')
            p2_cmds.append(
                f'P=$(pidof {safe_pkg} 2>/dev/null | cut -d" " -f1); echo "pid=$P"; '
                f'if [ -n "$P" ]; then cat /proc/$P/stat 2>/dev/null | cut -d" " -f14-17; '
                f'grep -E "^(VmRSS|Threads):" /proc/$P/status 2>/dev/null; fi'
            )
            if self.config.collect_pipeline:
                p2_cmds.append('echo "===GFXINFO==="')
                p2_cmds.append(f"dumpsys gfxinfo {safe_pkg} framestats 2>/dev/null")
            if self._tick_index == 1 or (self._tick_index % max(1, self.config.collect_meminfo_every) == 0):
                p2_cmds.append('echo "===MEMDETAIL==="')
                p2_cmds.append(
                    f'dumpsys meminfo {safe_pkg} 2>/dev/null | grep -E "TOTAL PSS|Native Heap:|Dalvik Heap:|Graphics:" | head -n 6'
                )

        raw2 = self.shell.execute("\n".join(p2_cmds), timeout=5.0) if p2_cmds else ""
        sec2 = _split_batch_sections(raw2)

        # ---- Parse Frame Metrics ----
        chosen_layer = probe_layers[0] if probe_layers else ""
        period_ns = 0
        rows: List[Tuple[int, int, int]] = []
        for idx, lyr in enumerate(probe_layers, start=1):
            p_ns, r_list = parse_sf_latency(sec2.get(f"SFLAT{idx}", ""))
            if idx == 1:
                period_ns = p_ns
            if r_list:
                chosen_layer = lyr
                period_ns, rows = p_ns, r_list
                break

        if chosen_layer != self._active_layer:
            self._active_layer = chosen_layer
            self._last_present_ns = 0
            self._jank_tail.clear()

        # Refresh rate from SF period or display dump
        refresh_hz = self.profile.refresh_rate or 60.0
        if period_ns > 1_000_000:
            refresh_hz = round(1_000_000_000.0 / period_ns, 1)
        else:
            m_rr = re.search(r"renderFrameRate\s+([\d.]+)", sec1.get("DISPLAY", ""))
            if m_rr:
                refresh_hz = round(float(m_rr.group(1)), 1)
        vsync_ms = 1000.0 / refresh_hz if refresh_hz > 0 else 16.667

        # Extract new frames & frametimes from SF latency
        new_frametimes: List[float] = []
        new_frame_count = 0
        fps_source = "SurfaceFlinger"
        if rows:
            if self._last_present_ns == 0:
                # First poll on a new layer: use only frames within the last `dt_s` window
                latest_ns = rows[-1][1]
                cutoff_ns = latest_ns - int(dt_s * 1_000_000_000)
                recent = [r[1] for r in rows if r[1] >= cutoff_ns]
                new_frame_count = len(recent)
                for a, b in zip(recent, recent[1:]):
                    ft = (b - a) / 1_000_000.0
                    if 0.5 <= ft <= self.config.idle_gap_ms:
                        new_frametimes.append(round(ft, 2))
                self._last_present_ns = latest_ns
            else:
                prev_ns = self._last_present_ns
                for _, actual_ns, _ in rows:
                    if actual_ns > self._last_present_ns:
                        new_frame_count += 1
                        ft = (actual_ns - prev_ns) / 1_000_000.0
                        if 0.5 <= ft <= self.config.idle_gap_ms:
                            new_frametimes.append(round(ft, 2))
                        prev_ns = actual_ns
                        self._last_present_ns = actual_ns

        # Parse 24-column gfxinfo pipeline breakdown
        if target_pkg != self._last_gfx_pkg:
            self._last_gfx_pkg = target_pkg
            self._last_gfx_vsync_id = 0
        pipeline_frames: List[dict] = []
        if "GFXINFO" in sec2:
            prev_gfx_id = self._last_gfx_vsync_id
            self._last_gfx_vsync_id, pipeline_frames = parse_gfxinfo_framestats(
                sec2["GFXINFO"], prev_gfx_id
            )
            # Fallback FPS from gfxinfo only for incremental newly-rendered frames (not historical ring seed)
            if new_frame_count == 0 and prev_gfx_id > 0 and pipeline_frames:
                fps_source = "gfxinfo"
                new_frame_count = len(pipeline_frames)
                pts = [f["present_ns"] for f in pipeline_frames if f.get("present_ns", 0) > 0]
                for a, b in zip(pts, pts[1:]):
                    ft = (b - a) / 1_000_000.0
                    if 0.5 <= ft <= self.config.idle_gap_ms:
                        new_frametimes.append(round(ft, 2))

        fps = round(min(refresh_hz + 1.0, new_frame_count / dt_s), 1) if new_frame_count > 0 else 0.0
        for ft in new_frametimes:
            self._rolling_frametimes.append(ft)

        jank, big_jank, self._jank_tail = compute_jank_counts(
            new_frametimes,
            self._jank_tail,
            vsync_ms=vsync_ms,
            strict_high_refresh=self.config.strict_high_refresh_jank,
        )

        ft_avg = round(sum(new_frametimes) / len(new_frametimes), 2) if new_frametimes else 0.0
        ft_max = round(max(new_frametimes), 2) if new_frametimes else 0.0
        ft_p95 = (
            round(sorted(new_frametimes)[int(len(new_frametimes) * 0.95)], 2)
            if new_frametimes
            else 0.0
        )
        fps_1pct_low = compute_low_fps(list(self._rolling_frametimes), 0.01)
        fps_01pct_low = compute_low_fps(list(self._rolling_frametimes), 0.001)
        ft_stddev = compute_stddev(new_frametimes)

        pipeline_summary = _summarize_pipeline(pipeline_frames)

        # ---- Parse CPU Frequency & Load ----
        cpu_freqs_mhz = self._parse_cpu_freqs(sec1.get("CPUFREQ", ""))
        cpu_total_pct, cpu_core_pcts, delta_total_jiffies = self._parse_cpu_stat(sec1.get("CPUSTAT", ""))
        cluster_freqs = self._group_cluster_freqs(cpu_freqs_mhz)

        # ---- Parse Target Process CPU & Memory ----
        proc_info = self._parse_proc_info(sec2.get("PROC", ""), delta_total_jiffies)
        if "MEMDETAIL" in sec2 and sec2["MEMDETAIL"].strip():
            self._cached_mem_detail = _parse_meminfo_detail(sec2["MEMDETAIL"])

        sys_mem = _parse_sys_meminfo(sec1.get("MEMINFO_SYS", ""))

        # ---- Parse GPU ----
        gpu_pct, gpu_mhz = _parse_gpu(sec1.get("GPU", ""))

        # ---- Parse Thermal ----
        temps = _parse_thermals(sec1.get("THERMAL", ""))

        # ---- Parse Battery & Power ----
        batt = parse_dumpsys_battery(sec1.get("BATTERY", ""))
        raw_curr_ua = parse_batteryproperties_parcel(sec1.get("BATT_CURR", ""))
        power_data = self._compute_power(batt, raw_curr_ua, dt_s, fps)

        if "battery" not in temps and batt["temp_c"] > 0:
            temps["battery"] = batt["temp_c"]

        # Orientation
        orientation = 0
        m_rot = re.search(r"rotation=(\d)", sec1.get("DISPLAY", "")) or re.search(
            r"mCurrentOrientation=(\d)", sec1.get("DISPLAY", "")
        )
        if m_rot:
            orientation = int(m_rot.group(1))

        return {
            "ts": round(now_wall, 3),
            "dt": round(dt_s, 3),
            "package": target_pkg,
            "focus_package": focus_pkg,
            "activity": focus_act,
            "layer": chosen_layer,
            "fps_source": fps_source,
            "candidates": self._last_candidates[:20],
            "refresh_hz": refresh_hz,
            "orientation": orientation,
            # Frame metrics
            "fps": fps,
            "frame_count": new_frame_count,
            "fps_1pct_low": fps_1pct_low,
            "fps_01pct_low": fps_01pct_low,
            "frametime_avg_ms": ft_avg,
            "frametime_max_ms": ft_max,
            "frametime_p95_ms": ft_p95,
            "frametime_stddev": ft_stddev,
            "frametimes": new_frametimes[-40:],
            "jank": jank,
            "big_jank": big_jank,
            "pipeline": pipeline_summary,
            # CPU
            "cpu_total_pct": cpu_total_pct,
            "cpu_core_pcts": cpu_core_pcts,
            "cpu_freqs_mhz": cpu_freqs_mhz,
            "cpu_clusters_mhz": cluster_freqs,
            "app_pid": proc_info["pid"],
            "app_cpu_pct": proc_info["cpu_pct"],
            "app_threads": proc_info["threads"],
            # GPU
            "gpu_pct": gpu_pct,
            "gpu_mhz": gpu_mhz,
            # Thermal
            "temps": temps,
            # Power
            "power": power_data,
            # Memory
            "mem": {
                "sys_total_mb": sys_mem["total_mb"],
                "sys_used_mb": sys_mem["used_mb"],
                "sys_avail_mb": sys_mem["avail_mb"],
                "app_rss_mb": proc_info["rss_mb"],
                "app_pss_mb": self._cached_mem_detail["pss_mb"],
                "app_native_mb": self._cached_mem_detail["native_mb"],
                "app_dalvik_mb": self._cached_mem_detail["dalvik_mb"],
                "app_graphics_mb": self._cached_mem_detail["graphics_mb"],
            },
        }

    def _parse_cpu_freqs(self, raw: str) -> List[int]:
        freqs = [0] * max(1, self.profile.cpu_count)
        for line in raw.splitlines():
            m = re.match(r"c(\d+)=(\d+)", line.strip())
            if m:
                idx = int(m.group(1))
                if 0 <= idx < len(freqs):
                    freqs[idx] = round(int(m.group(2)) / 1000.0)
        return freqs

    def _group_cluster_freqs(self, freqs_mhz: List[int]) -> Dict[str, int]:
        out: Dict[str, int] = {}
        for name, indices in self.profile.cpu_clusters.items():
            vals = [freqs_mhz[i] for i in indices if i < len(freqs_mhz) and freqs_mhz[i] > 0]
            out[name] = max(vals) if vals else 0
        return out

    def _parse_cpu_stat(self, raw: str) -> Tuple[float, List[float], int]:
        total_pct = 0.0
        core_pcts = [0.0] * max(1, self.profile.cpu_count)
        delta_total_all = 0

        for line in raw.splitlines():
            parts = line.split()
            if not parts or not parts[0].startswith("cpu"):
                continue
            label = parts[0]
            try:
                nums = [int(x) for x in parts[1:9]]
            except ValueError:
                continue
            if len(nums) < 4:
                continue
            idle = nums[3] + (nums[4] if len(nums) > 4 else 0)
            total = sum(nums)
            prev = self._prev_cpu_totals.get(label)
            self._prev_cpu_totals[label] = (total, idle)
            if prev is not None:
                dt_tot = total - prev[0]
                dt_idle = idle - prev[1]
                pct = round(max(0.0, min(100.0, (dt_tot - dt_idle) * 100.0 / dt_tot)), 1) if dt_tot > 0 else 0.0
                if label == "cpu":
                    total_pct = pct
                    delta_total_all = dt_tot
                else:
                    try:
                        idx = int(label[3:])
                        if 0 <= idx < len(core_pcts):
                            core_pcts[idx] = pct
                    except ValueError:
                        pass
        return total_pct, core_pcts, delta_total_all

    def _parse_proc_info(self, raw: str, delta_total_jiffies: int) -> dict:
        res = {"pid": 0, "cpu_pct": 0.0, "rss_mb": 0.0, "threads": 0}
        lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
        pid = 0
        proc_jiffies = None
        for ln in lines:
            if ln.startswith("pid="):
                try:
                    pid = int(ln.split("=", 1)[1].strip())
                except ValueError:
                    pid = 0
            elif ln.startswith("VmRSS:"):
                m = re.search(r"(\d+)", ln)
                if m:
                    res["rss_mb"] = round(int(m.group(1)) / 1024.0, 1)
            elif ln.startswith("Threads:"):
                m = re.search(r"(\d+)", ln)
                if m:
                    res["threads"] = int(m.group(1))
            elif re.match(r"^\d+\s+\d+\s+\d+\s+\d+$", ln):
                nums = [int(x) for x in ln.split()]
                proc_jiffies = nums[0] + nums[1]

        res["pid"] = pid
        if pid > 0 and proc_jiffies is not None:
            if self._prev_proc_ticks and self._prev_proc_ticks[0] == pid and delta_total_jiffies > 0:
                dp = max(0, proc_jiffies - self._prev_proc_ticks[1])
                # Normalized to 0..100% of whole device (or * cpu_count for single-core equivalent; whole-device % matches total_pct)
                res["cpu_pct"] = round(min(100.0, dp * 100.0 / delta_total_jiffies), 1)
            self._prev_proc_ticks = (pid, proc_jiffies, delta_total_jiffies)
        else:
            self._prev_proc_ticks = None
        return res

    def _compute_power(
        self, batt: dict, raw_curr_ua: Optional[int], dt_s: float, fps: float
    ) -> dict:
        status = batt["status"]  # 2=Charging, 3=Discharging, 4=NotCharging, 5=Full
        is_plugged = batt["ac_powered"] or batt["usb_powered"] or batt["wireless_powered"]
        voltage_v = batt["voltage_mv"] / 1000.0 if batt["voltage_mv"] > 0 else self.config.battery_nominal_v

        # Auto-detect Qualcomm inverted polarity (charging<0, discharging>0)
        if raw_curr_ua is not None and abs(raw_curr_ua) > 20_000:
            if status == 2 and raw_curr_ua < 0:
                self._detected_qcom_inverted = True
            elif status == 3 and raw_curr_ua > 0:
                self._detected_qcom_inverted = True
            elif status == 2 and raw_curr_ua > 0:
                self._detected_qcom_inverted = False
            elif status == 3 and raw_curr_ua < 0:
                self._detected_qcom_inverted = False

        inverted = self._detected_qcom_inverted if self._detected_qcom_inverted is not None else True

        # Convention for PerfScope UI:
        # `discharge_ma` > 0 means battery discharging (system draw); < 0 means battery charging!
        discharge_ma = 0.0
        if raw_curr_ua is not None:
            ma = raw_curr_ua / 1000.0
            discharge_ma = round(ma if inverted else -ma, 1)

        power_w = round(discharge_ma * voltage_v / 1000.0, 2)  # positive = discharging draw, negative = charging
        abs_draw_w = power_w if power_w > 0.05 else 0.0

        # Integrate positive discharge energy for battery life estimation
        if discharge_ma > 0:
            self._cum_mah += discharge_ma * (dt_s / 3600.0)
            self._cum_wh += abs_draw_w * (dt_s / 3600.0)

        efficiency = round(fps / abs_draw_w, 1) if (abs_draw_w > 0.2 and fps > 0) else 0.0
        est_hours = (
            round((self.config.battery_capacity_mah * self.config.battery_nominal_v / 1000.0) / abs_draw_w, 1)
            if abs_draw_w > 0.3
            else 0.0
        )

        return {
            "voltage_v": round(voltage_v, 3),
            "current_ma": discharge_ma,
            "power_w": power_w,
            "is_plugged": is_plugged,
            "is_charging": status == 2 or discharge_ma < -15.0,
            "level": batt["level"],
            "temp_c": batt["temp_c"],
            "charge_counter_mah": round(batt["charge_counter_uah"] / 1000.0, 1),
            "efficiency_fps_per_w": efficiency,
            "cum_mah": round(self._cum_mah, 2),
            "cum_wh": round(self._cum_wh, 3),
            "est_runtime_hours": est_hours,
        }


def _split_batch_sections(raw: str) -> Dict[str, str]:
    sections: Dict[str, List[str]] = {}
    current = ""
    for line in raw.splitlines():
        m = re.match(r"^===([A-Z0-9_]+)===$", line.strip())
        if m:
            current = m.group(1)
            sections.setdefault(current, [])
        elif current:
            sections[current].append(line)
    return {k: "\n".join(v) for k, v in sections.items()}


def _parse_gpu(raw: str) -> Tuple[float, int]:
    pct = 0.0
    mhz = 0
    for line in raw.splitlines():
        s = line.strip()
        if s.startswith("busy="):
            parts = s.split("=", 1)[1].strip().split()
            if len(parts) >= 2:
                try:
                    busy, total = int(parts[0]), int(parts[1])
                    if total > 0:
                        pct = round(max(0.0, min(100.0, busy * 100.0 / total)), 1)
                except ValueError:
                    pass
        elif s.startswith("clk="):
            val = s.split("=", 1)[1].strip()
            if val.isdigit():
                v = int(val)
                mhz = v // 1_000_000 if v > 10_000 else v
    return pct, mhz


def _parse_thermals(raw: str) -> Dict[str, float]:
    out: Dict[str, float] = {}
    if "Current temperatures from HAL:" in raw or "Temperature{" in raw:
        # Parse Android `dumpsys thermalservice` live HAL section (after 'Current temperatures from HAL:')
        in_hal = "Current temperatures from HAL:" not in raw
        for line in raw.splitlines():
            s = line.strip()
            if "Current temperatures from HAL:" in s:
                in_hal = True
                continue
            if not in_hal or "Temperature{" not in s:
                continue
            m_val = re.search(r"mValue=([-\d.]+)", s)
            m_name = re.search(r"mName=([^,}\s]+)", s)
            m_type = re.search(r"mType=(\d+)", s)
            if not m_val:
                continue
            try:
                val = float(m_val.group(1))
            except ValueError:
                continue
            if not (5.0 <= val <= 125.0):
                continue
            tname = (m_name.group(1) if m_name else "").upper()
            ttype = int(m_type.group(1)) if m_type else -1
            if ttype == 0 or "CPU" in tname:
                out["cpu"] = round(max(out.get("cpu", 0.0), val), 1)
            elif ttype == 1 or "GPU" in tname:
                out["gpu"] = round(max(out.get("gpu", 0.0), val), 1)
            elif ttype == 2 or "BATT" in tname:
                out["battery"] = round(val, 1)
            elif ttype == 3 or "SKIN" in tname or "BOARD" in tname:
                out["board"] = round(val, 1)
        return out

    for line in raw.splitlines():
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip()
        if not k or k == "none" or not v:
            continue
        try:
            iv = int(v)
        except ValueError:
            continue
        c = iv / 1000.0 if abs(iv) >= 1000 else float(iv)
        if 5.0 <= c <= 125.0:
            out[k] = round(c, 1)
    return out


def _parse_sys_meminfo(raw: str) -> dict:
    total_kb = avail_kb = free_kb = 0
    for line in raw.splitlines():
        m = re.match(r"^(MemTotal|MemAvailable|MemFree):\s*(\d+)", line.strip())
        if m:
            k, v = m.group(1), int(m.group(2))
            if k == "MemTotal":
                total_kb = v
            elif k == "MemAvailable":
                avail_kb = v
            elif k == "MemFree":
                free_kb = v
    avail = avail_kb if avail_kb > 0 else free_kb
    used = max(0, total_kb - avail)
    return {
        "total_mb": round(total_kb / 1024.0),
        "used_mb": round(used / 1024.0),
        "avail_mb": round(avail / 1024.0),
    }


def _parse_meminfo_detail(raw: str) -> dict:
    res = {"pss_mb": 0.0, "native_mb": 0.0, "dalvik_mb": 0.0, "graphics_mb": 0.0}
    for line in raw.splitlines():
        s = line.strip()
        if "TOTAL PSS:" in s:
            m = re.search(r"TOTAL PSS:\s*(\d+)", s)
            if m:
                res["pss_mb"] = round(int(m.group(1)) / 1024.0, 1)
        elif s.startswith("Native Heap:"):
            m = re.search(r"Native Heap:\s*(\d+)", s)
            if m:
                res["native_mb"] = round(int(m.group(1)) / 1024.0, 1)
        elif s.startswith("Dalvik Heap:"):
            m = re.search(r"Dalvik Heap:\s*(\d+)", s)
            if m:
                res["dalvik_mb"] = round(int(m.group(1)) / 1024.0, 1)
        elif s.startswith("Graphics:"):
            m = re.search(r"Graphics:\s*(\d+)", s)
            if m:
                res["graphics_mb"] = round(int(m.group(1)) / 1024.0, 1)
    return res


def _summarize_pipeline(frames: List[dict]) -> dict:
    if not frames:
        return {
            "count": 0,
            "input_ms": 0.0,
            "anim_ms": 0.0,
            "ui_ms": 0.0,
            "sync_ms": 0.0,
            "draw_ms": 0.0,
            "gpu_ms": 0.0,
            "total_ms": 0.0,
            "vsync_miss_ms": 0.0,
            "recent": [],
        }
    n = len(frames)

    def avg(key: str) -> float:
        return round(sum(f[key] for f in frames) / n, 2)

    return {
        "count": n,
        "input_ms": avg("input_ms"),
        "anim_ms": avg("anim_ms"),
        "ui_ms": avg("ui_ms"),
        "sync_ms": avg("sync_ms"),
        "draw_ms": avg("draw_ms"),
        "gpu_ms": avg("gpu_ms"),
        "total_ms": avg("total_ms"),
        "vsync_miss_ms": avg("vsync_miss_ms"),
        "recent": frames[-20:],
    }
