# Changelog

All notable changes to **PerfScope** will be documented in this file.

## [v1.2.0] - 2026-12-26

### Added
- **Standalone Windows Desktop Client (`PerfScope.exe`)**: Zero-Python, zero-SDK Edge WebView2 desktop app with embedded `PerMonitorV2` + `gdiScaling` manifest, work-area adaptive window sizing, live DPR canvas redraw, and bundled portable `adb.exe`.
- **Portable Web Console Package (`PerfScope-Web-v1.2.0.zip`)**: Offline zero-CDN frontend with bundled `platform-tools` and auto-setup launcher.
- **All-Mode Right-Hold Rocker Mouse Gestures**:
  - Right single-click → Back, Right double-click → Home, Right hold → Recents.
  - Hold Right + Left single-click → Configurable Screenshot (device / PC / both) without sending stray touch events.
  - Hold Right + Left double-click → Lock / Power.
- **Power-User Immersive Mirror Mode**: Frameless floating mirror with middle-click floating text input, quick dock, and disconnect-and-close controls.
- **Device Disconnect Watchdog & Auto-Cleanup**: Automatic 1.5s ADB presence check + instant mirror socket disconnect detection; safely finalizes recordings, resets live telemetry dashboard, and closes active mirror windows.
- **WeChat / QQ Smart Enter-to-Send**: Persistent toggle for WeChat Enter-to-Send (native Enter only when enabled) while QQ always uses its permanent Send button.
- **Dynamic Native-Resolution Mirror Presets**: Automatically computes mirror quality tiers from each connected device's actual screen resolution (phones & high-res tablets).

### Fixed
- **Multi-Display FPS = 0 Bug** (e.g. phones with rear mini subscreens): Isolated focus and SurfaceFlinger layer discovery to Primary Display (`Display #0`), deprioritized Android 12–14 WindowState container layers in favor of BLAST BufferQueue layers, and fixed Android 14 `supportedModes` refresh rate parsing.
- **Cross-Device Neutrality**: Removed all single-device prompts, hardcoded local paths, and personal test fixtures.
