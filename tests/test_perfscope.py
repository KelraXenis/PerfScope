"""Comprehensive unit and integration tests for PerfScope."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from server.adb_manager import parse_device_profile
from server.launch_benchmark import parse_am_start_output, summarize_launch_rounds
from server.screen_mirror import AnnexBAccessUnitParser, build_quality_presets, codec_from_sps, compute_aligned_size, pack_mirror_frame
from server.storage import SessionStorage, compute_session_summary
from server.telemetry_engine import (
    compute_jank_counts,
    compute_low_fps,
    parse_batteryproperties_parcel,
    parse_focus_window,
    parse_gfxinfo_framestats,
    parse_sf_latency,
    parse_sf_layer_list,
    select_best_layers,
)


class TestTelemetryParsers(unittest.TestCase):
    def test_android17_sf_layer_list_and_selection(self):
        raw = """
RequestedLayerState{StatusBar Container of Task = 2#39 parentId=37 z=2147483636}
RequestedLayerState{1d05ede ActivityRecordInputSink com.miHoYo.Yuanshen/.MainActivity#2083 parentId=2061 z=-2147483648}
RequestedLayerState{VRI-com.miHoYo.Yuanshen/com.miHoYo.Yuanshen.MainActivity#2818 parentId=2091}
RequestedLayerState{SurfaceView[com.miHoYo.Yuanshen/com.miHoYo.Yuanshen.MainActivity](BLAST)#2901 parentId=2818 z=-2}
RequestedLayerState{SurfaceView[com.miHoYo.Yuanshen/com.miHoYo.Yuanshen.MainActivity](BLAST) Background for SurfaceView#2902 parentId=2901}
"""
        layers = parse_sf_layer_list(raw)
        self.assertIn("VRI-com.miHoYo.Yuanshen/com.miHoYo.Yuanshen.MainActivity#2818", layers)
        self.assertIn(
            "SurfaceView[com.miHoYo.Yuanshen/com.miHoYo.Yuanshen.MainActivity](BLAST)#2901",
            layers,
        )
        ranked = select_best_layers(layers, "com.miHoYo.Yuanshen", "com.miHoYo.Yuanshen.MainActivity")
        # Game SurfaceView must rank ahead of VRI main window, and Background must rank behind
        self.assertEqual(
            ranked[0],
            "SurfaceView[com.miHoYo.Yuanshen/com.miHoYo.Yuanshen.MainActivity](BLAST)#2901",
        )
        self.assertEqual(
            ranked[1],
            "VRI-com.miHoYo.Yuanshen/com.miHoYo.Yuanshen.MainActivity#2818",
        )

    def test_focus_window_parsing(self):
        raw = "  mCurrentFocus=Window{cfe8947 u0 com.k40.batterymonitor/com.k40.batterymonitor.ui.MainActivity}\n"
        pkg, act = parse_focus_window(raw)
        self.assertEqual(pkg, "com.k40.batterymonitor")
        self.assertEqual(act, "com.k40.batterymonitor.ui.MainActivity")

    def test_mi11ultra_multidisplay_subscreen_isolation(self):
        # Real Xiaomi 11 Ultra output: Virtual Display #16 and rear SubScreen Display #2 appear BEFORE Display #0!
        focus_raw = """
  Display: mDisplayId=16
  mCurrentFocus=null
  mFocusedApp=null
  Display: mDisplayId=2 (organized)
  mCurrentFocus=null
  mFocusedApp=ActivityRecord{ea2f6ca u0 com.xiaomi.misubscreenui/.SubScreenMainActivity t7869}
  Display: mDisplayId=0 (organized)
  mCurrentFocus=Window{a16bc73 u0 NotificationShade}
  mFocusedApp=ActivityRecord{db909ed u0 com.tencent.mm/.ui.chatting.variants.ChattingMainUI t8194}
"""
        pkg, act = parse_focus_window(focus_raw)
        self.assertEqual(pkg, "com.tencent.mm")
        self.assertEqual(act, "com.tencent.mm.ui.chatting.variants.ChattingMainUI")

        # Real Xiaomi 11 Ultra Android 14 SurfaceFlinger --list: Display 0 + Display 2 + MirrorRoot
        sf_raw = """
Display 0 name="内置屏幕"#3
f997cfb com.tencent.mm/com.tencent.mm.ui.chatting.variants.ChattingMainUI#120999
com.tencent.mm/com.tencent.mm.ui.chatting.variants.ChattingMainUI#120663
Display 2 name="内置屏幕"#47
10b9def com.xiaomi.misubscreenui/com.xiaomi.misubscreenui.SubScreenMainActivity#115422
com.xiaomi.misubscreenui/com.xiaomi.misubscreenui.SubScreenMainActivity#115423
RootWrapper#121140
MirrorRoot#121145
"""
        layers = parse_sf_layer_list(sf_raw, primary_only=True)
        self.assertFalse(any("misubscreenui" in l for l in layers))
        self.assertFalse(any("MirrorRoot" in l for l in layers))
        ranked = select_best_layers(layers, "com.tencent.mm", "com.tencent.mm.ui.chatting.variants.ChattingMainUI")
        # Non-hex BLAST BufferQueue layer must beat hex-prefixed WindowState container even with lower #id
        self.assertEqual(
            ranked[0],
            "com.tencent.mm/com.tencent.mm.ui.chatting.variants.ChattingMainUI#120663",
        )

        # Real Xiaomi 11 Ultra multi-display DisplayDeviceInfo profile probe
        profile_raw = """
===PROPS===
model=M2102K1C
device=star
manufacturer=Xiaomi
release=14
sdk=34
mios=OS2.0
===WM===
Physical size: 1440x3200
Physical density: 560
===DISPLAY===
  DisplayDeviceInfo{"内置屏幕": uniqueId="local:1", 1440 x 3200, modeId 1, renderFrameRate 120.00001, defaultModeId 1, supportedModes [{id=1, width=1440, height=3200, fps=120.00001, alternativeRefreshRates=[60.000004, 90.0]}, {id=2, width=1440, height=3200, fps=90.0}, {id=3, width=1440, height=3200, fps=60.000004}], colorMode 0, type INTERNAL, FLAG_ALLOWED_TO_BE_DEFAULT_DISPLAY}
  DisplayDeviceInfo{"内置屏幕": uniqueId="local:2", 126 x 294, modeId 4, renderFrameRate 60.000004, defaultModeId 4, supportedModes [{id=4, width=126, height=294, fps=60.000004}], colorMode 0, type INTERNAL, FLAG_PRESENTATION, FLAG_OWN_CONTENT_ONLY}
  DisplayDeviceInfo{"perfscope": uniqueId="virtual:com.android.shell", 1440 x 3200, modeId 17, renderFrameRate 60.0, supportedModes [{id=17, width=1440, height=3200, fps=60.0}], colorMode 0, type VIRTUAL}
"""
        prof = parse_device_profile("MOCK_DEV_01", profile_raw)
        self.assertEqual(prof.refresh_rate, 120.0)
        self.assertEqual(prof.supported_refresh_rates, [60.0, 90.0, 120.0])
        self.assertEqual(prof.battery_design_mah, 5000)

    def test_sf_latency_and_jank_and_1pct_low(self):
        raw = """8333333
1000000000\t1000000000\t1000000000
1016666667\t1016666667\t1016666667
1033333334\t1033333334\t1033333334
1050000001\t1050000001\t1050000001
1150000001\t1150000001\t1150000001
0\t9223372036854775807\t0
"""
        period, rows = parse_sf_latency(raw)
        self.assertEqual(period, 8333333)
        self.assertEqual(len(rows), 5)  # INT64_MAX sentinel filtered out

        fts = [16.67, 16.67, 16.67, 100.0, 16.67, 140.0]
        jk, bjk, tail = compute_jank_counts(fts, [], vsync_ms=8.333, strict_high_refresh=False)
        self.assertEqual(jk, 2)
        self.assertEqual(bjk, 1)
        self.assertEqual(len(tail), 3)

        low1 = compute_low_fps([16.67] * 99 + [100.0], 0.01)
        self.assertAlmostEqual(low1, 10.0, delta=0.2)

    def test_batteryproperties_parcel_signed64(self):
        # Exact K40 Android 17 output for CURRENT_NOW (-417480 uA)
        parcel_curr = """Result: Parcel(\t
0x00000000: 00000000 00000000 00000001 fff9a138 '............8...'
0x00000010: ffffffff ffffffff                   '........        ')"""
        self.assertEqual(parse_batteryproperties_parcel(parcel_curr), -417480)

        # Exact K40 output for CHARGE_COUNTER (4320699 uAh)
        parcel_cc = """Result: Parcel(\t
0x00000000: 00000000 00000000 00000001 0041edbb '..............A.'
0x00000010: 00000000 ffffffff                   '........        ')"""
        self.assertEqual(parse_batteryproperties_parcel(parcel_cc), 4320699)

        # Unsupported property returns None
        parcel_unsup = """Result: Parcel(\t
0x00000000: 00000000 00000001 00000001 00000000 '................'
0x00000010: 80000000 ffffffff                   '........        ')"""
        self.assertIsNone(parse_batteryproperties_parcel(parcel_unsup))

    def test_gfxinfo_24col_pipeline(self):
        raw = """---PROFILEDATA---
Flags,FrameTimelineVsyncId,IntendedVsync,Vsync,InputEventId,HandleInputStart,AnimationStart,PerformTraversalsStart,DrawStart,FrameDeadline,FrameStartTime,FrameInterval,WorkloadTarget,AnimationTime,SyncQueued,SyncStart,IssueDrawCommandsStart,SwapBuffers,FrameCompleted,DequeueBufferDuration,QueueBufferDuration,GpuCompleted,SwapBuffersCompleted,DisplayPresentTime,CommandSubmissionCompleted,
0,3369595,14278316000000,14278316500000,0,14278316600000,14278316700000,14278317000000,14278319000000,14278360000000,14278316600000,8260000,11666667,14278316000000,14278321000000,14278321200000,14278322000000,14278325000000,14278328000000,40000,600000,14278328000000,14278326000000,14278332000000,14278325000000,
---PROFILEDATA---
"""
        max_id, frames = parse_gfxinfo_framestats(raw, 0)
        self.assertEqual(max_id, 3369595)
        self.assertEqual(len(frames), 1)
        f = frames[0]
        self.assertAlmostEqual(f["ui_ms"], 4.0, places=2)
        self.assertAlmostEqual(f["draw_ms"], 3.0, places=2)
        self.assertAlmostEqual(f["gpu_ms"], 3.0, places=2)
        self.assertAlmostEqual(f["total_ms"], 12.0, places=2)


class TestScreenMirrorAndStorage(unittest.TestCase):
    def test_h264_annexb_parser_and_level_clamp(self):
        # Simulate K40 MediaCodec SPS with low placeholder level_idc=0x0a
        sps = b"\x00\x00\x00\x01\x67\x64\x00\x0a\xac\xb4"
        pps = b"\x00\x00\x00\x01\x68\xee\x3c\x80"
        idr = b"\x00\x00\x00\x01\x65\x88\x84\x21\xff"
        pframe = b"\x00\x00\x00\x01\x41\x9a\x22\x11"
        tail_marker = b"\x00\x00\x00\x01\x41\x9a\x33"

        self.assertEqual(codec_from_sps(b"\x67\x64\x00\x0a"), "avc1.64002a")
        self.assertEqual(codec_from_sps(b"\x00\x00\x00\x01\x67\x64\x00\x0a"), "avc1.64002a")
        self.assertEqual(compute_aligned_size(1080, 2400, 540), (540, 1200))

        parser = AnnexBAccessUnitParser()
        # Verify static-screen single keyframe flush works without a trailing next start code
        units_initial = parser.feed(sps + pps + idr)
        self.assertEqual(units_initial, [])
        flushed = parser.flush_pending()
        self.assertEqual(len(flushed), 1)
        is_key0, au0 = flushed[0]
        self.assertTrue(is_key0)
        self.assertEqual(parser.codec, "avc1.64002a")
        self.assertTrue(au0.startswith(sps + pps + idr))

        units2 = parser.feed(pframe + tail_marker)
        self.assertEqual(len(units2), 1)
        is_key1, au1 = units2[0]
        self.assertFalse(is_key1)
        self.assertEqual(au1, pframe)

        pkt = pack_mirror_frame(1, au0, 544, 1200, 1, False)
        self.assertEqual(len(pkt), 14 + len(au0))

        # Verify dynamic device-native resolution presets (K Pad 1880x3008, Mi 11 Ultra 1440x3200, K40 1080x2400)
        kpad = {p["key"]: p for p in build_quality_presets(1880, 3008)}
        self.assertEqual((kpad["native"]["width"], kpad["native"]["height"]), (1880, 3008))
        self.assertEqual((kpad["med"]["width"], kpad["med"]["height"]), (944, 1504))
        mi11u = {p["key"]: p for p in build_quality_presets(1440, 3200)}
        self.assertEqual((mi11u["native"]["width"], mi11u["native"]["height"]), (1440, 3200))
        self.assertEqual((mi11u["med"]["width"], mi11u["med"]["height"]), (720, 1600))

    def test_storage_lifecycle_and_exports(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SessionStorage(Path(tmp))
            sid = store.create_session(
                title="原神须弥跑图",
                scenario="game",
                device_serial="MOCK_DEV_02",
                device_model="M2012K11AC",
                package="com.miHoYo.Yuanshen",
                layer="SurfaceView[Yuanshen]#1",
                battery_capacity_mah=5000,
                device_profile={"model": "M2012K11AC"},
            )
            for i in range(1, 25):
                store.append_sample(
                    sid,
                    i,
                    float(i),
                    {
                        "ts": 1000.0 + i,
                        "fps": 59.5 if i < 15 else 54.0,
                        "fps_1pct_low": 48.0,
                        "frametime_avg_ms": 16.8,
                        "frametime_p95_ms": 21.0,
                        "frametime_max_ms": 30.0,
                        "frametime_stddev": 2.1,
                        "frametimes": [16.7, 16.8, 17.0],
                        "jank": 1 if i == 18 else 0,
                        "big_jank": 0,
                        "cpu_total_pct": 48.0,
                        "cpu_clusters_mhz": {"little": 1804, "mid": 2419, "prime": 3187 if i < 16 else 2200},
                        "gpu_pct": 72.0,
                        "temps": {"cpu": 62.0, "gpu": 55.0, "battery": 39.5},
                        "power": {"power_w": 5.2, "current_ma": 1320.0, "voltage_v": 3.94, "level": 80, "efficiency_fps_per_w": 11.2, "cum_mah": i * 0.36, "cum_wh": i * 0.0014},
                        "mem": {"app_pss_mb": 2100.0, "app_rss_mb": 2500.0 + i * 2.0, "app_graphics_mb": 650.0},
                        "pipeline": {"ui_ms": 2.1, "draw_ms": 1.8, "gpu_ms": 4.2},
                    },
                )
            store.add_marker(sid, 12.0, "进入团战", png_bytes=b"\x89PNG\r\n\x1a\nfake")
            meta = store.finalize_session(sid)
            self.assertEqual(meta["sample_count"], 24)
            self.assertGreater(meta["summary"]["avg_fps"], 55.0)
            self.assertIsNotNone(meta["summary"]["throttle_onset_s"])

            csv_bytes = store.export_csv(sid)
            self.assertIsNotNone(csv_bytes)
            assert csv_bytes is not None
            self.assertTrue(csv_bytes.startswith(b"\xef\xbb\xbf"))
            self.assertIn(b"Efficiency_FPS_W", csv_bytes)

            html_bytes = store.export_html_report(sid)
            self.assertIsNotNone(html_bytes)
            assert html_bytes is not None
            self.assertIn("原神须弥跑图".encode("utf-8"), html_bytes)
            self.assertIn(b"<svg", html_bytes)

            self.assertTrue(store.delete_session(sid))
            self.assertIsNone(store.get_session_meta(sid))

    def test_launch_benchmark_parser(self):
        raw = """Starting: Intent { cmp=com.k40.batterymonitor/.ui.MainActivity }
Status: ok
LaunchState: COLD
Activity: com.k40.batterymonitor/.ui.MainActivity
TotalTime: 412
WaitTime: 425
Complete
"""
        r = parse_am_start_output(raw)
        self.assertEqual(r["launch_state"], "COLD")
        self.assertEqual(r["total_time_ms"], 412)
        s = summarize_launch_rounds([r, {"total_time_ms": 388, "wait_time_ms": 400}])
        self.assertEqual(s["avg_ms"], 400.0)
        self.assertEqual(s["min_ms"], 388)

    def test_runtime_clear_active_device_disconnect_cleanup(self):
        import asyncio
        from server.adb_manager import DeviceProfile
        from server.main import PerfScopeRuntime

        loop = asyncio.new_event_loop()
        try:
            rt = PerfScopeRuntime(loop, 8765, 8766)
            rt._active_serial = "MOCK_DEV_01"
            rt._active_profile = DeviceProfile(serial="MOCK_DEV_01", model="M2102K1C", device="star")
            rt._last_sample = {"fps": 120.0}
            sent_telemetry = []
            sent_mirror_disconnect = []
            rt.broadcast_telemetry = lambda payload: sent_telemetry.append(payload)  # type: ignore[method-assign]
            rt.mirror.notify_disconnected = lambda reason="": sent_mirror_disconnect.append(reason)  # type: ignore[method-assign]

            rt.clear_active_device(reason="USB 线已拔出", devices=[])

            self.assertEqual(rt._active_serial, "")
            self.assertIsNone(rt._active_profile)
            self.assertIsNone(rt._collector)
            self.assertIsNone(rt._last_sample)
            self.assertEqual(len(sent_mirror_disconnect), 1)
            self.assertEqual(len(sent_telemetry), 1)
            self.assertEqual(sent_telemetry[0]["type"], "device_disconnected")
            self.assertEqual(sent_telemetry[0]["serial"], "MOCK_DEV_01")
            self.assertEqual(sent_telemetry[0]["model"], "M2102K1C")
            self.assertEqual(sent_telemetry[0]["status"]["active_serial"], "")
            self.assertEqual(sent_telemetry[0]["devices"], [])
        finally:
            loop.close()

    def test_smart_enter_wechat_toggle_vs_qq_always_on(self):
        import asyncio
        from server.adb_manager import AdbManager, DeviceProfile
        from server.screen_mirror import ScreenMirrorService

        loop = asyncio.new_event_loop()
        try:
            svc = ScreenMirrorService(AdbManager(), loop)
            svc._profile = DeviceProfile(serial="test", width=1080, height=2400, density=440)
            svc._phys_w = 1080
            svc._phys_h = 2400
            svc._agent_sock = object()  # type: ignore[assignment]
            sent_lines = []
            svc._send_agent_line = lambda line: (sent_lines.append(line) or True)  # type: ignore[method-assign]
            svc._query_ime_and_nav_bounds = lambda: (False, 2400, 2320)  # type: ignore[method-assign]

            # 1. WeChat with switch OFF + text -> text only, NEVER tap '+' or send K 66
            sent_lines.clear()
            r1 = svc._handle_smart_enter({"package": "com.tencent.mm", "text": "hello", "wechat_enter": False})
            self.assertEqual(r1["via"], "wechat_text_only")
            self.assertEqual(len(sent_lines), 1)
            self.assertTrue(sent_lines[0].startswith("T "))

            # 2. WeChat with switch ON + text -> text + native KEYCODE_ENTER (K 66), NEVER tap screen
            sent_lines.clear()
            r2 = svc._handle_smart_enter({"package": "com.tencent.mm", "text": "hello", "wechat_enter": True})
            self.assertEqual(r2["via"], "wechat_native_enter")
            self.assertEqual(len(sent_lines), 2)
            self.assertTrue(sent_lines[0].startswith("T "))
            self.assertEqual(sent_lines[1], "K 66")

            # 3. QQ with switch OFF -> STILL taps permanent Send button!
            sent_lines.clear()
            r3 = svc._handle_smart_enter({"package": "com.tencent.mobileqq", "text": "hi", "wechat_enter": False})
            self.assertEqual(r3["via"], "chat_send_auto")
            self.assertTrue(sent_lines[0].startswith("T "))
            self.assertTrue(sent_lines[1].startswith("D "))

            # 4. QQ calibrated with switch OFF -> taps exact calibrated coordinate!
            sent_lines.clear()
            r4 = svc._handle_smart_enter(
                {"package": "com.tencent.mobileqq", "text": "", "wechat_enter": False, "custom_send": {"x": 0.92, "y": 0.88}}
            )
            self.assertEqual(r4["via"], "chat_send_calibrated")
            self.assertTrue(sent_lines[0].startswith("D "))
        finally:
            loop.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
