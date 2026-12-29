"""SQLite session storage, KPI aggregation, CSV export, and offline HTML report generator."""

from __future__ import annotations

import base64
import csv
import html
import io
import json
import math
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Dict, List, Optional

from .telemetry_engine import compute_low_fps, compute_stddev


class SessionStorage:
    """Thread-safe SQLite storage for PerfScope recording sessions and markers."""

    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.screenshots_dir = self.data_dir / "screenshots"
        self.screenshots_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "perfscope.db"
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _init_db(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS sessions (
                        id TEXT PRIMARY KEY,
                        title TEXT NOT NULL,
                        scenario TEXT NOT NULL DEFAULT 'game',
                        device_serial TEXT NOT NULL DEFAULT '',
                        device_model TEXT NOT NULL DEFAULT '',
                        package TEXT NOT NULL DEFAULT '',
                        layer TEXT NOT NULL DEFAULT '',
                        start_ts REAL NOT NULL,
                        end_ts REAL NOT NULL DEFAULT 0,
                        duration_s REAL NOT NULL DEFAULT 0,
                        sample_count INTEGER NOT NULL DEFAULT 0,
                        battery_capacity_mah INTEGER NOT NULL DEFAULT 5000,
                        summary_json TEXT NOT NULL DEFAULT '{}',
                        device_profile_json TEXT NOT NULL DEFAULT '{}',
                        notes TEXT NOT NULL DEFAULT ''
                    );

                    CREATE TABLE IF NOT EXISTS samples (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        session_id TEXT NOT NULL,
                        seq INTEGER NOT NULL,
                        rel_s REAL NOT NULL,
                        data_json TEXT NOT NULL,
                        FOREIGN KEY(session_id) REFERENCES sessions(id) ON DELETE CASCADE
                    );
                    CREATE INDEX IF NOT EXISTS idx_samples_session_seq ON samples(session_id, seq);

                    CREATE TABLE IF NOT EXISTS markers (
                        id TEXT PRIMARY KEY,
                        session_id TEXT NOT NULL,
                        rel_s REAL NOT NULL,
                        ts REAL NOT NULL,
                        label TEXT NOT NULL,
                        screenshot_file TEXT NOT NULL DEFAULT '',
                        FOREIGN KEY(session_id) REFERENCES sessions(id) ON DELETE CASCADE
                    );
                    CREATE INDEX IF NOT EXISTS idx_markers_session ON markers(session_id, rel_s);
                    """
                )
                conn.commit()
            finally:
                conn.close()

    def create_session(
        self,
        title: str,
        scenario: str,
        device_serial: str,
        device_model: str,
        package: str,
        layer: str,
        battery_capacity_mah: int,
        device_profile: dict,
    ) -> str:
        sid = f"sess_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
        now = time.time()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO sessions (
                        id, title, scenario, device_serial, device_model,
                        package, layer, start_ts, end_ts, duration_s,
                        sample_count, battery_capacity_mah, summary_json, device_profile_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?, '{}', ?)
                    """,
                    (
                        sid,
                        title,
                        scenario,
                        device_serial,
                        device_model,
                        package,
                        layer,
                        now,
                        now,
                        battery_capacity_mah,
                        json.dumps(device_profile, ensure_ascii=False),
                    ),
                )
                conn.commit()
            finally:
                conn.close()
        return sid

    def append_sample(self, session_id: str, seq: int, rel_s: float, sample: dict) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    "INSERT INTO samples (session_id, seq, rel_s, data_json) VALUES (?, ?, ?, ?)",
                    (session_id, seq, round(rel_s, 3), json.dumps(sample, ensure_ascii=False)),
                )
                conn.commit()
            finally:
                conn.close()

    def add_marker(
        self,
        session_id: str,
        rel_s: float,
        label: str,
        png_bytes: Optional[bytes] = None,
    ) -> dict:
        mid = f"mk_{uuid.uuid4().hex[:8]}"
        ts = time.time()
        shot_name = ""
        if png_bytes:
            shot_name = f"{session_id}_{mid}.png"
            (self.screenshots_dir / shot_name).write_bytes(png_bytes)

        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    "INSERT INTO markers (id, session_id, rel_s, ts, label, screenshot_file) VALUES (?, ?, ?, ?, ?, ?)",
                    (mid, session_id, round(rel_s, 2), ts, label, shot_name),
                )
                conn.commit()
            finally:
                conn.close()
        return {
            "id": mid,
            "session_id": session_id,
            "rel_s": round(rel_s, 2),
            "ts": ts,
            "label": label,
            "screenshot_file": shot_name,
        }

    def finalize_session(
        self,
        session_id: str,
        package: str = "",
        layer: str = "",
        notes: str = "",
    ) -> dict:
        detail = self.get_session_detail(session_id)
        if not detail:
            return {}
        samples = detail["samples"]
        bat_mah = detail["battery_capacity_mah"]
        summary = compute_session_summary(samples, battery_capacity_mah=bat_mah)
        end_ts = time.time()
        dur = samples[-1]["rel_s"] if samples else max(0.0, end_ts - detail["start_ts"])
        final_pkg = package or detail["package"] or (samples[-1].get("package", "") if samples else "")
        final_layer = layer or detail["layer"] or (samples[-1].get("layer", "") if samples else "")

        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    UPDATE sessions
                    SET end_ts=?, duration_s=?, sample_count=?, package=?, layer=?,
                        summary_json=?, notes=CASE WHEN ?!='' THEN ? ELSE notes END
                    WHERE id=?
                    """,
                    (
                        end_ts,
                        round(dur, 2),
                        len(samples),
                        final_pkg,
                        final_layer,
                        json.dumps(summary, ensure_ascii=False),
                        notes,
                        notes,
                        session_id,
                    ),
                )
                conn.commit()
            finally:
                conn.close()
        return self.get_session_meta(session_id) or {}

    def get_session_meta(self, session_id: str) -> Optional[dict]:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
                if not row:
                    return None
                return _row_to_session_meta(row)
            finally:
                conn.close()

    def list_sessions(self, limit: int = 100) -> List[dict]:
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT * FROM sessions ORDER BY start_ts DESC LIMIT ?", (limit,)
                ).fetchall()
                return [_row_to_session_meta(r) for r in rows]
            finally:
                conn.close()

    def get_session_detail(self, session_id: str) -> Optional[dict]:
        with self._lock:
            conn = self._connect()
            try:
                srow = conn.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
                if not srow:
                    return None
                meta = _row_to_session_meta(srow)
                sample_rows = conn.execute(
                    "SELECT seq, rel_s, data_json FROM samples WHERE session_id=? ORDER BY seq ASC",
                    (session_id,),
                ).fetchall()
                samples = []
                for sr in sample_rows:
                    d = json.loads(sr["data_json"])
                    d["seq"] = sr["seq"]
                    d["rel_s"] = sr["rel_s"]
                    samples.append(d)

                marker_rows = conn.execute(
                    "SELECT id, rel_s, ts, label, screenshot_file FROM markers WHERE session_id=? ORDER BY rel_s ASC",
                    (session_id,),
                ).fetchall()
                markers = [dict(mr) for mr in marker_rows]

                meta["samples"] = samples
                meta["markers"] = markers
                return meta
            finally:
                conn.close()

    def rename_session(self, session_id: str, title: str, notes: Optional[str] = None) -> bool:
        with self._lock:
            conn = self._connect()
            try:
                if notes is None:
                    cur = conn.execute("UPDATE sessions SET title=? WHERE id=?", (title, session_id))
                else:
                    cur = conn.execute(
                        "UPDATE sessions SET title=?, notes=? WHERE id=?",
                        (title, notes, session_id),
                    )
                conn.commit()
                return cur.rowcount > 0
            finally:
                conn.close()

    def delete_session(self, session_id: str) -> bool:
        with self._lock:
            conn = self._connect()
            try:
                mrows = conn.execute(
                    "SELECT screenshot_file FROM markers WHERE session_id=?", (session_id,)
                ).fetchall()
                for mr in mrows:
                    fn = mr["screenshot_file"]
                    if fn:
                        p = self.screenshots_dir / fn
                        if p.is_file():
                            try:
                                p.unlink()
                            except OSError:
                                pass
                conn.execute("DELETE FROM samples WHERE session_id=?", (session_id,))
                conn.execute("DELETE FROM markers WHERE session_id=?", (session_id,))
                cur = conn.execute("DELETE FROM sessions WHERE id=?", (session_id,))
                conn.commit()
                return cur.rowcount > 0
            finally:
                conn.close()

    def export_csv(self, session_id: str) -> Optional[bytes]:
        detail = self.get_session_detail(session_id)
        if not detail:
            return None
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            [
                "Seq",
                "Elapsed_s",
                "Timestamp",
                "Package",
                "Layer",
                "RefreshHz",
                "FPS",
                "FPS_1Pct_Low",
                "Frametime_Avg_ms",
                "Frametime_P95_ms",
                "Frametime_Max_ms",
                "Frametime_StdDev",
                "Jank",
                "BigJank",
                "CPU_Total_Pct",
                "App_CPU_Pct",
                "CPU_Little_MHz",
                "CPU_Mid_MHz",
                "CPU_Prime_MHz",
                "GPU_Pct",
                "GPU_MHz",
                "Power_W",
                "Current_mA",
                "Voltage_V",
                "Battery_Pct",
                "Efficiency_FPS_W",
                "Temp_CPU_C",
                "Temp_GPU_C",
                "Temp_DDR_C",
                "Temp_Board_C",
                "Temp_Battery_C",
                "App_PSS_MB",
                "App_RSS_MB",
                "App_Graphics_MB",
                "App_Threads",
                "Pipe_UI_ms",
                "Pipe_Draw_ms",
                "Pipe_GPU_ms",
            ]
        )
        for s in detail["samples"]:
            clusters = s.get("cpu_clusters_mhz", {})
            pwr = s.get("power", {})
            temps = s.get("temps", {})
            mem = s.get("mem", {})
            pipe = s.get("pipeline", {})
            writer.writerow(
                [
                    s.get("seq", 0),
                    s.get("rel_s", 0.0),
                    s.get("ts", 0.0),
                    s.get("package", ""),
                    s.get("layer", ""),
                    s.get("refresh_hz", 0),
                    s.get("fps", 0),
                    s.get("fps_1pct_low", 0),
                    s.get("frametime_avg_ms", 0),
                    s.get("frametime_p95_ms", 0),
                    s.get("frametime_max_ms", 0),
                    s.get("frametime_stddev", 0),
                    s.get("jank", 0),
                    s.get("big_jank", 0),
                    s.get("cpu_total_pct", 0),
                    s.get("app_cpu_pct", 0),
                    clusters.get("little", clusters.get("all", 0)),
                    clusters.get("mid", clusters.get("big", 0)),
                    clusters.get("prime", clusters.get("big", 0)),
                    s.get("gpu_pct", 0),
                    s.get("gpu_mhz", 0),
                    pwr.get("power_w", 0),
                    pwr.get("current_ma", 0),
                    pwr.get("voltage_v", 0),
                    pwr.get("level", 0),
                    pwr.get("efficiency_fps_per_w", 0),
                    temps.get("cpu", ""),
                    temps.get("gpu", ""),
                    temps.get("ddr", ""),
                    temps.get("board", ""),
                    temps.get("battery", ""),
                    mem.get("app_pss_mb", 0),
                    mem.get("app_rss_mb", 0),
                    mem.get("app_graphics_mb", 0),
                    s.get("app_threads", 0),
                    pipe.get("ui_ms", 0),
                    pipe.get("draw_ms", 0),
                    pipe.get("gpu_ms", 0),
                ]
            )
        return ("\ufeff" + buf.getvalue()).encode("utf-8")

    def export_html_report(self, session_id: str) -> Optional[bytes]:
        detail = self.get_session_detail(session_id)
        if not detail:
            return None
        return build_offline_html_report(detail, self.screenshots_dir).encode("utf-8")


def _row_to_session_meta(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "title": row["title"],
        "scenario": row["scenario"],
        "device_serial": row["device_serial"],
        "device_model": row["device_model"],
        "package": row["package"],
        "layer": row["layer"],
        "start_ts": row["start_ts"],
        "end_ts": row["end_ts"],
        "duration_s": row["duration_s"],
        "sample_count": row["sample_count"],
        "battery_capacity_mah": row["battery_capacity_mah"],
        "summary": json.loads(row["summary_json"] or "{}"),
        "device_profile": json.loads(row["device_profile_json"] or "{}"),
        "notes": row["notes"],
    }


def compute_session_summary(
    samples: List[dict], battery_capacity_mah: int = 5000, nominal_v: float = 3.87
) -> dict:
    """Compute comprehensive PerfDog-grade summary statistics over a list of samples."""
    if not samples:
        return {}

    fps_vals = [float(s.get("fps", 0.0)) for s in samples]
    active_fps = [v for v in fps_vals if v > 0.5]
    all_fts: List[float] = []
    for s in samples:
        fts = s.get("frametimes")
        if isinstance(fts, list) and fts:
            all_fts.extend(float(x) for x in fts)
        elif s.get("frametime_avg_ms", 0) > 0:
            all_fts.append(float(s["frametime_avg_ms"]))

    avg_fps = round(sum(active_fps) / len(active_fps), 1) if active_fps else 0.0
    sorted_active = sorted(active_fps)
    median_fps = (
        round(sorted_active[len(sorted_active) // 2], 1) if sorted_active else 0.0
    )
    min_fps = round(min(active_fps), 1) if active_fps else 0.0
    max_fps = round(max(active_fps), 1) if active_fps else 0.0
    fps_1pct = compute_low_fps(all_fts, 0.01) if all_fts else min_fps
    fps_01pct = compute_low_fps(all_fts, 0.001) if all_fts else min_fps
    ft_avg = round(sum(all_fts) / len(all_fts), 2) if all_fts else 0.0
    ft_max = round(max(all_fts), 2) if all_fts else 0.0
    ft_std = compute_stddev(all_fts)

    total_jank = sum(int(s.get("jank", 0)) for s in samples)
    total_big_jank = sum(int(s.get("big_jank", 0)) for s in samples)
    dur_s = max(1.0, float(samples[-1].get("rel_s", len(samples))) - float(samples[0].get("rel_s", 0.0)))
    jank_per_10min = round(total_jank * 600.0 / dur_s, 1)

    # Power (only positive discharge power counts for true draw)
    draw_w = [
        float(s.get("power", {}).get("power_w", 0.0))
        for s in samples
        if float(s.get("power", {}).get("power_w", 0.0)) > 0.05
    ]
    avg_power_w = round(sum(draw_w) / len(draw_w), 2) if draw_w else 0.0
    peak_power_w = round(max(draw_w), 2) if draw_w else 0.0
    efficiency = round(avg_fps / avg_power_w, 1) if (avg_power_w > 0.2 and avg_fps > 0) else 0.0
    est_hours = (
        round((battery_capacity_mah * nominal_v / 1000.0) / avg_power_w, 2)
        if avg_power_w > 0.3
        else 0.0
    )
    last_pwr = samples[-1].get("power", {})
    first_pwr = samples[0].get("power", {})
    consumed_mah = round(
        max(0.0, float(last_pwr.get("cum_mah", 0.0)) - float(first_pwr.get("cum_mah", 0.0))), 2
    )
    consumed_wh = round(
        max(0.0, float(last_pwr.get("cum_wh", 0.0)) - float(first_pwr.get("cum_wh", 0.0))), 3
    )

    # CPU & GPU
    cpu_pcts = [float(s.get("cpu_total_pct", 0.0)) for s in samples]
    gpu_pcts = [float(s.get("gpu_pct", 0.0)) for s in samples]
    avg_cpu = round(sum(cpu_pcts) / len(cpu_pcts), 1)
    peak_cpu = round(max(cpu_pcts), 1)
    avg_gpu = round(sum(gpu_pcts) / len(gpu_pcts), 1)
    peak_gpu = round(max(gpu_pcts), 1)

    # Thermal peaks
    peak_temps: Dict[str, float] = {}
    for k in ("cpu", "gpu", "ddr", "board", "battery"):
        vals = [
            float(s.get("temps", {}).get(k, 0.0))
            for s in samples
            if s.get("temps", {}).get(k) is not None
        ]
        if vals:
            peak_temps[k] = round(max(vals), 1)

    # Memory & Leak Slope (MB/min on App RSS)
    pss_vals = [float(s.get("mem", {}).get("app_pss_mb", 0.0)) for s in samples if s.get("mem", {}).get("app_pss_mb", 0) > 0]
    rss_vals = [float(s.get("mem", {}).get("app_rss_mb", 0.0)) for s in samples if s.get("mem", {}).get("app_rss_mb", 0) > 0]
    peak_pss = round(max(pss_vals), 1) if pss_vals else 0.0
    peak_rss = round(max(rss_vals), 1) if rss_vals else 0.0
    mem_slope_mb_min = 0.0
    if len(rss_vals) >= 10 and dur_s >= 15.0:
        half = len(rss_vals) // 2
        early_avg = sum(rss_vals[:half]) / half
        late_avg = sum(rss_vals[half:]) / max(1, len(rss_vals) - half)
        mem_slope_mb_min = round((late_avg - early_avg) / (dur_s / 120.0), 2)

    # Thermal Throttling onset detection (prime cluster drops >15% below early peak while hot)
    throttle_onset_s = None
    prime_freqs = [
        int(s.get("cpu_clusters_mhz", {}).get("prime", s.get("cpu_clusters_mhz", {}).get("big", 0)))
        for s in samples
    ]
    if len(prime_freqs) >= 20:
        early_peak = max(prime_freqs[: min(30, len(prime_freqs))])
        if early_peak >= 1800:
            streak = 0
            for idx, f in enumerate(prime_freqs):
                cpu_t = float(samples[idx].get("temps", {}).get("cpu", 0.0))
                if f > 0 and f < early_peak * 0.82 and cpu_t >= 58.0:
                    streak += 1
                    if streak >= 5:
                        throttle_onset_s = round(float(samples[idx - 4].get("rel_s", idx - 4)), 1)
                        break
                else:
                    streak = 0

    return {
        "duration_s": round(dur_s, 1),
        "sample_count": len(samples),
        "avg_fps": avg_fps,
        "median_fps": median_fps,
        "min_fps": min_fps,
        "max_fps": max_fps,
        "fps_1pct_low": fps_1pct,
        "fps_01pct_low": fps_01pct,
        "frametime_avg_ms": ft_avg,
        "frametime_max_ms": ft_max,
        "frametime_stddev": ft_std,
        "total_jank": total_jank,
        "total_big_jank": total_big_jank,
        "jank_per_10min": jank_per_10min,
        "avg_power_w": avg_power_w,
        "peak_power_w": peak_power_w,
        "efficiency_fps_per_w": efficiency,
        "consumed_mah": consumed_mah,
        "consumed_wh": consumed_wh,
        "est_runtime_hours": est_hours,
        "avg_cpu_pct": avg_cpu,
        "peak_cpu_pct": peak_cpu,
        "avg_gpu_pct": avg_gpu,
        "peak_gpu_pct": peak_gpu,
        "peak_temps": peak_temps,
        "peak_pss_mb": peak_pss,
        "peak_rss_mb": peak_rss,
        "mem_slope_mb_min": mem_slope_mb_min,
        "throttle_onset_s": throttle_onset_s,
    }


def _svg_polyline_chart(
    title: str,
    series: List[tuple],  # [(label, color, [(x, y), ...])]
    unit: str,
    y_min: Optional[float] = None,
    y_max: Optional[float] = None,
    width: int = 920,
    height: int = 210,
) -> str:
    pad_l, pad_r, pad_t, pad_b = 54, 20, 28, 28
    cw = width - pad_l - pad_r
    ch = height - pad_t - pad_b

    all_x = [p[0] for _, _, pts in series for p in pts]
    all_y = [p[1] for _, _, pts in series for p in pts]
    if not all_x or not all_y:
        return f'<div class="chart-card"><h4>{html.escape(title)}</h4><p class="muted">无数据</p></div>'

    xmin, xmax = min(all_x), max(all_x)
    if xmax <= xmin:
        xmax = xmin + 1.0
    ymin = y_min if y_min is not None else min(all_y)
    ymax = y_max if y_max is not None else max(all_y)
    if ymax <= ymin:
        ymax = ymin + 1.0

    grid = []
    for i in range(5):
        frac = i / 4.0
        yv = ymax - frac * (ymax - ymin)
        py = pad_t + frac * ch
        grid.append(
            f'<line x1="{pad_l}" y1="{py:.1f}" x2="{width - pad_r}" y2="{py:.1f}" stroke="#273244" stroke-dasharray="3,3"/>'
            f'<text x="{pad_l - 8}" y="{py + 4:.1f}" text-anchor="end" fill="#94a3b8" font-size="11">{yv:.1f}</text>'
        )

    lines_svg = []
    legends = []
    for label, color, pts in series:
        if not pts:
            continue
        coords = []
        for x, y in pts:
            px = pad_l + (x - xmin) / (xmax - xmin) * cw
            py = pad_t + (1.0 - (max(ymin, min(ymax, y)) - ymin) / (ymax - ymin)) * ch
            coords.append(f"{px:.1f},{py:.1f}")
        lines_svg.append(
            f'<polyline fill="none" stroke="{color}" stroke-width="2" points="{" ".join(coords)}"/>'
        )
        legends.append(
            f'<span style="margin-right:14px;font-size:12px;"><i style="display:inline-block;width:10px;height:10px;border-radius:2px;background:{color};margin-right:5px;"></i>{html.escape(label)}</span>'
        )

    return f"""
    <div class="chart-card">
      <div class="chart-hdr"><strong>{html.escape(title)}</strong> <span>({html.escape(unit)})</span><div class="legend">{"".join(legends)}</div></div>
      <svg viewBox="0 0 {width} {height}" width="100%" height="auto">
        {"".join(grid)}
        {"".join(lines_svg)}
        <text x="{pad_l}" y="{height - 6}" fill="#94a3b8" font-size="11">{xmin:.0f}s</text>
        <text x="{width - pad_r}" y="{height - 6}" text-anchor="end" fill="#94a3b8" font-size="11">{xmax:.0f}s</text>
      </svg>
    </div>
    """


def build_offline_html_report(detail: dict, screenshots_dir: Path) -> str:
    samples = detail.get("samples", [])
    summary = detail.get("summary") or compute_session_summary(
        samples, battery_capacity_mah=detail.get("battery_capacity_mah", 5000)
    )
    markers = detail.get("markers", [])

    fps_pts = [(s.get("rel_s", i), float(s.get("fps", 0))) for i, s in enumerate(samples)]
    low_pts = [(s.get("rel_s", i), float(s.get("fps_1pct_low", 0))) for i, s in enumerate(samples)]
    ft_pts = [(s.get("rel_s", i), float(s.get("frametime_avg_ms", 0))) for i, s in enumerate(samples)]
    pwr_pts = [(s.get("rel_s", i), float(s.get("power", {}).get("power_w", 0))) for i, s in enumerate(samples)]
    cpu_pts = [(s.get("rel_s", i), float(s.get("cpu_total_pct", 0))) for i, s in enumerate(samples)]
    gpu_pts = [(s.get("rel_s", i), float(s.get("gpu_pct", 0))) for i, s in enumerate(samples)]
    t_cpu = [(s.get("rel_s", i), float(s.get("temps", {}).get("cpu", 0))) for i, s in enumerate(samples) if s.get("temps", {}).get("cpu")]
    t_gpu = [(s.get("rel_s", i), float(s.get("temps", {}).get("gpu", 0))) for i, s in enumerate(samples) if s.get("temps", {}).get("gpu")]
    t_bat = [(s.get("rel_s", i), float(s.get("temps", {}).get("battery", 0))) for i, s in enumerate(samples) if s.get("temps", {}).get("battery")]

    max_fps_y = max(65.0, max((p[1] for p in fps_pts), default=60.0) + 10.0)
    charts_html = (
        _svg_polyline_chart("帧率与 1% Low 曲线", [("FPS", "#22d3ee", fps_pts), ("1% Low", "#f59e0b", low_pts)], "FPS", 0.0, max_fps_y)
        + _svg_polyline_chart("平均帧耗时 Frametime", [("Frametime", "#a78bfa", ft_pts)], "ms", 0.0, None)
        + _svg_polyline_chart("实时整机功耗", [("功耗 (W)", "#fb7185", pwr_pts)], "W")
        + _svg_polyline_chart("CPU & GPU 负载", [("CPU%", "#38bdf8", cpu_pts), ("GPU%", "#34d399", gpu_pts)], "%", 0.0, 100.0)
        + _svg_polyline_chart("核心温区趋势", [("CPU", "#f97316", t_cpu), ("GPU", "#eab308", t_gpu), ("电池", "#2dd4bf", t_bat)], "°C")
    )

    markers_html = ""
    if markers:
        cards = []
        for mk in markers:
            img_tag = ""
            fn = mk.get("screenshot_file", "")
            if fn and (screenshots_dir / fn).is_file():
                b64 = base64.b64encode((screenshots_dir / fn).read_bytes()).decode("ascii")
                img_tag = f'<img src="data:image/png;base64,{b64}" alt="screenshot"/>'
            cards.append(
                f'<div class="mk-card"><div><strong>{mk.get("rel_s", 0):.1f}s</strong> — {html.escape(mk.get("label", ""))}</div>{img_tag}</div>'
            )
        markers_html = f'<section><h3>打标事件与截图</h3><div class="mk-grid">{"".join(cards)}</div></section>'

    kpis = [
        ("平均帧率", f'{summary.get("avg_fps", 0):.1f} FPS'),
        ("1% Low FPS", f'{summary.get("fps_1pct_low", 0):.1f} FPS'),
        ("平均帧耗时", f'{summary.get("frametime_avg_ms", 0):.2f} ms'),
        ("Jank / BigJank", f'{summary.get("total_jank", 0)} / {summary.get("total_big_jank", 0)}'),
        ("平均功耗", f'{summary.get("avg_power_w", 0):.2f} W'),
        ("能效比", f'{summary.get("efficiency_fps_per_w", 0):.1f} FPS/W'),
        ("等效满电续航", f'{summary.get("est_runtime_hours", 0):.2f} h'),
        ("CPU / 电池峰值温度", f'{summary.get("peak_temps", {}).get("cpu", 0):.1f} / {summary.get("peak_temps", {}).get("battery", 0):.1f} °C'),
    ]
    kpi_html = "".join(
        f'<div class="kpi"><div class="kpi-l">{html.escape(k)}</div><div class="kpi-v">{html.escape(v)}</div></div>'
        for k, v in kpis
    )

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>PerfScope 报告 - {html.escape(detail.get("title", ""))}</title>
<style>
  body{{margin:0;padding:24px;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;background:#0b1120;color:#e2e8f0;}}
  .wrap{{max-width:1040px;margin:0 auto;}}
  h1{{margin:0 0 6px;font-size:24px;}}
  .meta{{color:#94a3b8;font-size:13px;margin-bottom:20px;}}
  .kpi-grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:12px;margin-bottom:20px;}}
  .kpi{{background:#111827;border:1px solid #1f2937;border-radius:12px;padding:14px;}}
  .kpi-l{{color:#94a3b8;font-size:12px;}}
  .kpi-v{{font-size:20px;font-weight:700;margin-top:4px;color:#38bdf8;}}
  .chart-card{{background:#111827;border:1px solid #1f2937;border-radius:12px;padding:16px;margin-bottom:14px;}}
  .chart-hdr{{display:flex;align-items:center;gap:8px;margin-bottom:8px;flex-wrap:wrap;}}
  .legend{{margin-left:auto;}}
  .mk-grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:12px;}}
  .mk-card{{background:#111827;border:1px solid #1f2937;border-radius:10px;padding:10px;}}
  .mk-card img{{width:100%;border-radius:6px;margin-top:8px;}}
</style>
</head>
<body>
<div class="wrap">
  <h1>PerfScope 性能测评报告 — {html.escape(detail.get("title", ""))}</h1>
  <div class="meta">
    设备: {html.escape(detail.get("device_model", ""))} ({html.escape(detail.get("device_serial", ""))}) ·
    应用: {html.escape(detail.get("package", "-"))} ·
    时长: {summary.get("duration_s", 0):.1f}s ·
    电池基准: {detail.get("battery_capacity_mah", 5000)} mAh
  </div>
  <div class="kpi-grid">{kpi_html}</div>
  {charts_html}
  {markers_html}
</div>
</body>
</html>"""
