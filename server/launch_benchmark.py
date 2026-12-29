"""Automated Cold / Warm / Hot Android app launch-time benchmark (Scenario 6)."""

from __future__ import annotations

import re
import statistics
import threading
import time
from typing import Callable, List, Optional

from .adb_manager import AdbManager


class LaunchBenchmarkRunner:
    """Runs N automated cold or hot app launches via `am start -W` and collects timing stats."""

    def __init__(self, adb: AdbManager):
        self.adb = adb
        self._lock = threading.Lock()
        self._running = False
        self._stop_flag = False
        self._state: dict = {
            "running": False,
            "package": "",
            "activity": "",
            "mode": "cold",
            "total_rounds": 0,
            "current_round": 0,
            "rounds": [],
            "summary": {},
            "error": "",
        }

    def get_state(self) -> dict:
        with self._lock:
            return dict(self._state)

    def stop(self) -> None:
        with self._lock:
            self._stop_flag = True

    def start(
        self,
        serial: str,
        package: str,
        mode: str = "cold",
        rounds: int = 5,
        on_update: Optional[Callable[[dict], None]] = None,
    ) -> dict:
        with self._lock:
            if self._running:
                return {"ok": False, "error": "已有启动压测任务正在运行"}
            self._running = True
            self._stop_flag = False
            rounds = max(1, min(20, int(rounds)))
            mode = "hot" if mode == "hot" else "cold"
            self._state = {
                "running": True,
                "package": package,
                "activity": "",
                "mode": mode,
                "total_rounds": rounds,
                "current_round": 0,
                "rounds": [],
                "summary": {},
                "error": "",
            }

        th = threading.Thread(
            target=self._run_worker,
            args=(serial, package, mode, rounds, on_update),
            name="perfscope-launch-bench",
            daemon=True,
        )
        th.start()
        return {"ok": True, "state": self.get_state()}

    def _resolve_launcher_activity(self, serial: str, package: str) -> str:
        safe_pkg = re.sub(r"[^a-zA-Z0-9._]", "", package)
        _, out, _ = self.adb.run_shell(
            serial,
            f"cmd package resolve-activity --brief -c android.intent.category.LAUNCHER {safe_pkg} 2>/dev/null | tail -n 1",
            timeout=6.0,
        )
        comp = out.strip()
        if "/" in comp and "No activity" not in comp:
            return comp
        _, out2, _ = self.adb.run_shell(
            serial,
            f"cmd package resolve-activity --brief {safe_pkg} 2>/dev/null | tail -n 1",
            timeout=6.0,
        )
        comp2 = out2.strip()
        return comp2 if "/" in comp2 else ""

    def _run_worker(
        self,
        serial: str,
        package: str,
        mode: str,
        rounds: int,
        on_update: Optional[Callable[[dict], None]],
    ) -> None:
        try:
            component = self._resolve_launcher_activity(serial, package)
            if not component:
                with self._lock:
                    self._state["error"] = f"无法解析 {package} 的启动 Activity"
                    self._state["running"] = False
                    self._running = False
                if on_update:
                    on_update(self.get_state())
                return

            with self._lock:
                self._state["activity"] = component
            if on_update:
                on_update(self.get_state())

            # Warm up once for hot-start mode
            if mode == "hot":
                self.adb.run_shell(serial, f"am start -W {component}", timeout=15.0)
                time.sleep(1.5)
                self.adb.run_shell(serial, "input keyevent 3", timeout=5.0)
                time.sleep(1.0)

            results: List[dict] = []
            for idx in range(1, rounds + 1):
                with self._lock:
                    if self._stop_flag:
                        break
                    self._state["current_round"] = idx

                if mode == "cold":
                    self.adb.run_shell(serial, f"am force-stop {package}", timeout=6.0)
                    time.sleep(1.2)
                else:
                    self.adb.run_shell(serial, "input keyevent 3", timeout=5.0)
                    time.sleep(0.9)

                _, out, _ = self.adb.run_shell(serial, f"am start -W -n {component}", timeout=20.0)
                parsed = parse_am_start_output(out)
                parsed["round"] = idx
                results.append(parsed)

                with self._lock:
                    self._state["rounds"] = list(results)
                    self._state["summary"] = summarize_launch_rounds(results)
                if on_update:
                    on_update(self.get_state())

                time.sleep(1.0)
        except Exception as exc:
            with self._lock:
                self._state["error"] = str(exc)
        finally:
            with self._lock:
                self._state["running"] = False
                self._running = False
            if on_update:
                on_update(self.get_state())


def parse_am_start_output(raw: str) -> dict:
    res = {
        "launch_state": "UNKNOWN",
        "this_time_ms": 0,
        "total_time_ms": 0,
        "wait_time_ms": 0,
    }
    for line in raw.splitlines():
        s = line.strip()
        if s.startswith("LaunchState:"):
            res["launch_state"] = s.split(":", 1)[1].strip()
        elif s.startswith("ThisTime:"):
            try:
                res["this_time_ms"] = int(s.split(":", 1)[1].strip())
            except ValueError:
                pass
        elif s.startswith("TotalTime:"):
            try:
                res["total_time_ms"] = int(s.split(":", 1)[1].strip())
            except ValueError:
                pass
        elif s.startswith("WaitTime:"):
            try:
                res["wait_time_ms"] = int(s.split(":", 1)[1].strip())
            except ValueError:
                pass
    return res


def summarize_launch_rounds(rounds: List[dict]) -> dict:
    totals = [r["total_time_ms"] for r in rounds if r.get("total_time_ms", 0) > 0]
    waits = [r["wait_time_ms"] for r in rounds if r.get("wait_time_ms", 0) > 0]
    if not totals:
        return {}
    st = sorted(totals)
    p90_idx = min(len(st) - 1, int(len(st) * 0.9))
    return {
        "count": len(totals),
        "min_ms": min(totals),
        "max_ms": max(totals),
        "avg_ms": round(sum(totals) / len(totals), 1),
        "median_ms": round(statistics.median(totals), 1),
        "p90_ms": st[p90_idx],
        "avg_wait_ms": round(sum(waits) / len(waits), 1) if waits else 0.0,
    }
