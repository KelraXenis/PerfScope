import { ChartSyncGroup, TimeSeriesChart, PipelineBarChart, LaunchBarChart } from "/charts.js";
import { ScreenMirrorClient } from "/mirror.js";

const PRESET_MODULES = {
  game: ["fps", "frametime", "power", "cpu", "thermal"],
  ui: ["fps", "frametime", "pipeline", "memory", "cpu"],
  thermal: ["fps", "cpu", "thermal", "power"],
  battery: ["fps", "power", "thermal", "cpu"],
  all: ["fps", "frametime", "power", "cpu", "thermal", "pipeline", "memory"],
};

const state = {
  status: null,
  devices: [],
  sessions: [],
  activePreset: "game",
  targetFps: 60,
  windowSec: 180,
  liveBuffer: [],
  liveMarkers: [],
  liveOriginTs: 0,
  liveSync: null,
  liveCharts: {},
  pipelineChart: null,
  launchChart: null,
  reviewSync: null,
  reviewCharts: {},
  reviewDetail: null,
  compareChart: null,
  allPackages: [],
  wsTelemetry: null,
  mirror: null,
};

const $ = (id) => document.getElementById(id);

function toast(msg, kind = "") {
  const box = $("toastBox");
  const el = document.createElement("div");
  el.className = `toast ${kind}`;
  el.textContent = msg;
  box.appendChild(el);
  setTimeout(() => el.remove(), 3400);
}

async function apiGet(url) {
  const res = await fetch(url);
  return res.json();
}

async function apiPost(url, body = {}) {
  const res = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  return res.json();
}

// ==================== Theme ====================
function initTheme() {
  const saved = localStorage.getItem("perfscope_theme") || "dark";
  applyTheme(saved);
  $("btnThemeToggle").addEventListener("click", () => {
    const next = document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark";
    applyTheme(next);
  });
}

function applyTheme(mode) {
  document.documentElement.setAttribute("data-theme", mode);
  localStorage.setItem("perfscope_theme", mode);
  $("btnThemeToggle").textContent = mode === "dark" ? "☀️ 亮色" : "🌙 暗色";
  state.liveSync?.redrawAll();
  state.pipelineChart?.render();
  state.reviewSync?.redrawAll();
  state.compareChart?.render();
  state.launchChart?.render();
}

// ==================== Live Charts Setup ====================
function initLiveCharts() {
  state.liveSync = new ChartSyncGroup((x1, x2) => renderRangeStats(x1, x2, state.liveBuffer, "live"));

  state.liveCharts.fps = new TimeSeriesChart($("chartLiveFps"), {
    sync: state.liveSync,
    legendEl: $("legendFps"),
    yUnit: " FPS",
    yMin: 0,
    jankField: "jank",
    series: [
      { label: "实时 FPS", color: "#22d3ee", width: 2.2, fill: "rgba(34,211,238,0.10)", get: (d) => d.fps },
      { label: "1% Low", color: "#f59e0b", width: 1.7, get: (d) => d.fps_1pct_low },
      { label: "屏幕刷新率", color: "#64748b", width: 1.2, dashed: true, get: (d) => d.refresh_hz },
    ],
  });

  state.liveCharts.ft = new TimeSeriesChart($("chartLiveFt"), {
    sync: state.liveSync,
    legendEl: $("legendFt"),
    yUnit: " ms",
    yMin: 0,
    series: [
      { label: "平均帧耗时", color: "#a78bfa", width: 2.0, get: (d) => d.frametime_avg_ms, decimals: 2 },
      { label: "P95 帧耗时", color: "#fb7185", width: 1.5, get: (d) => d.frametime_p95_ms, decimals: 2 },
      { label: "峰值帧耗时", color: "#f59e0b", width: 1.2, dashed: true, get: (d) => d.frametime_max_ms, decimals: 1 },
    ],
  });

  state.liveCharts.power = new TimeSeriesChart($("chartLivePower"), {
    sync: state.liveSync,
    legendEl: $("legendPower"),
    yUnit: " W",
    y2Unit: " FPS/W",
    series: [
      { label: "整机功耗", color: "#fb7185", width: 2.1, fill: "rgba(251,113,133,0.10)", get: (d) => d.power?.power_w, decimals: 2 },
      { label: "能效比", color: "#34d399", width: 1.6, axis: 2, get: (d) => d.power?.efficiency_fps_per_w, decimals: 1 },
    ],
  });

  state.liveCharts.cpu = new TimeSeriesChart($("chartLiveCpu"), {
    sync: state.liveSync,
    legendEl: $("legendCpu"),
    yUnit: " MHz",
    y2Unit: "%",
    yMin: 0,
    y2Min: 0,
    y2Max: 100,
    series: [
      { label: "大核频率", color: "#f97316", width: 1.8, get: (d) => d.cpu_clusters_mhz?.prime ?? d.cpu_clusters_mhz?.big ?? 0, decimals: 0 },
      { label: "中核频率", color: "#38bdf8", width: 1.5, get: (d) => d.cpu_clusters_mhz?.mid ?? 0, decimals: 0 },
      { label: "小核频率", color: "#64748b", width: 1.3, get: (d) => d.cpu_clusters_mhz?.little ?? d.cpu_clusters_mhz?.all ?? 0, decimals: 0 },
      { label: "CPU%", color: "#22d3ee", width: 1.6, axis: 2, dashed: true, get: (d) => d.cpu_total_pct },
      { label: "GPU%", color: "#34d399", width: 1.8, axis: 2, get: (d) => d.gpu_pct },
    ],
  });

  state.liveCharts.thermal = new TimeSeriesChart($("chartLiveThermal"), {
    sync: state.liveSync,
    legendEl: $("legendThermal"),
    yUnit: "°C",
    series: [
      { label: "CPU", color: "#f97316", width: 2.0, get: (d) => d.temps?.cpu },
      { label: "GPU", color: "#eab308", width: 1.7, get: (d) => d.temps?.gpu },
      { label: "DDR", color: "#a78bfa", width: 1.4, get: (d) => d.temps?.ddr },
      { label: "机身", color: "#38bdf8", width: 1.4, get: (d) => d.temps?.board },
      { label: "电池", color: "#2dd4bf", width: 1.8, get: (d) => d.temps?.battery },
    ],
  });

  state.liveCharts.memory = new TimeSeriesChart($("chartLiveMem"), {
    sync: state.liveSync,
    legendEl: $("legendMem"),
    yUnit: " MB",
    yMin: 0,
    series: [
      { label: "App PSS", color: "#38bdf8", width: 2.0, get: (d) => d.mem?.app_pss_mb },
      { label: "App RSS", color: "#a78bfa", width: 1.6, get: (d) => d.mem?.app_rss_mb },
      { label: "Graphics 显存", color: "#34d399", width: 1.6, get: (d) => d.mem?.app_graphics_mb },
    ],
  });

  state.pipelineChart = new PipelineBarChart($("chartLivePipeline"), $("legendPipeline"));
  state.launchChart = new LaunchBarChart($("chartLaunchBench"));

  const redrawAllForViewport = () => {
    state.liveSync?.redrawAll();
    state.pipelineChart?.render();
    state.reviewSync?.redrawAll();
    state.compareChart?.render();
    state.launchChart?.render();
  };

  window.addEventListener("resize", redrawAllForViewport);

  // Re-render HiDPI canvases razor-sharp when dragging window across monitors with different DPI scaling
  let dprMq = null;
  const watchDprChange = () => {
    if (dprMq && dprMq._handler) {
      dprMq.removeEventListener("change", dprMq._handler);
    }
    const q = `(resolution: ${window.devicePixelRatio || 1}dppx)`;
    dprMq = window.matchMedia(q);
    dprMq._handler = () => {
      redrawAllForViewport();
      state.mirror?._syncOverlayRect?.();
      watchDprChange();
    };
    dprMq.addEventListener("change", dprMq._handler);
  };
  if (typeof window.matchMedia === "function") {
    watchDprChange();
  }
}

function applyPreset(presetName) {
  state.activePreset = presetName;
  document.querySelectorAll("#presetGroup .pill").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.preset === presetName);
  });
  const allowed = new Set(PRESET_MODULES[presetName] || PRESET_MODULES.all);
  document.querySelectorAll("#liveChartsGrid .chart-panel").forEach((panel) => {
    panel.classList.toggle("hidden", !allowed.has(panel.dataset.module));
  });
  setTimeout(() => {
    state.liveSync?.redrawAll();
    state.pipelineChart?.render();
  }, 30);
}

function computeLocalRangeSummary(slice, batteryMah = 5000) {
  if (!slice.length) return null;
  const activeFps = slice.map((s) => s.fps || 0).filter((v) => v > 0.5);
  const avgFps = activeFps.length ? activeFps.reduce((a, b) => a + b, 0) / activeFps.length : 0;
  const fts = [];
  for (const s of slice) {
    if (Array.isArray(s.frametimes) && s.frametimes.length) fts.push(...s.frametimes);
    else if (s.frametime_avg_ms > 0) fts.push(s.frametime_avg_ms);
  }
  fts.sort((a, b) => b - a);
  let low1 = 0;
  if (fts.length) {
    const total = fts.reduce((a, b) => a + b, 0);
    let acc = 0, cnt = 0;
    for (const ft of fts) {
      acc += ft;
      cnt++;
      if (acc >= total * 0.01) break;
    }
    low1 = 1000 / (acc / Math.max(1, cnt));
  }
  const jank = slice.reduce((a, s) => a + (s.jank || 0), 0);
  const drawW = slice.map((s) => s.power?.power_w || 0).filter((w) => w > 0.05);
  const avgW = drawW.length ? drawW.reduce((a, b) => a + b, 0) / drawW.length : 0;
  const eff = avgW > 0.2 && avgFps > 0 ? avgFps / avgW : 0;
  const estH = avgW > 0.3 ? (batteryMah * 3.87 / 1000) / avgW : 0;
  const peakCpuT = Math.max(0, ...slice.map((s) => s.temps?.cpu || 0));
  const peakBatT = Math.max(0, ...slice.map((s) => s.temps?.battery || 0));
  return { avgFps, low1, jank, avgW, eff, estH, peakCpuT, peakBatT, count: slice.length };
}

function renderRangeStats(x1, x2, rows, targetPrefix) {
  const bar = $(targetPrefix === "live" ? "liveRangeBar" : "reviewRangeBar");
  const titleEl = $(targetPrefix === "live" ? "liveRangeTitle" : "reviewRangeTitle");
  const statsEl = $(targetPrefix === "live" ? "liveRangeStats" : "reviewRangeStats");
  if (!bar) return;

  if (x1 == null || x2 == null) {
    bar.classList.add("hidden");
    return;
  }
  const slice = rows.filter((r) => r._x >= x1 && r._x <= x2);
  const mah = state.status?.config?.battery_capacity_mah || 5000;
  const sum = computeLocalRangeSummary(slice, mah);
  if (!sum) {
    bar.classList.add("hidden");
    return;
  }
  bar.classList.remove("hidden");
  titleEl.textContent = `区间分析 ${x1.toFixed(1)}s ~ ${x2.toFixed(1)}s (${(x2 - x1).toFixed(1)}s)`;
  statsEl.innerHTML = `
    <span>平均 FPS: <strong>${sum.avgFps.toFixed(1)}</strong></span>
    <span>1% Low: <strong>${sum.low1.toFixed(1)}</strong></span>
    <span>Jank: <strong>${sum.jank}</strong></span>
    <span>平均功耗: <strong>${sum.avgW.toFixed(2)} W</strong></span>
    <span>能效: <strong>${sum.eff.toFixed(1)} FPS/W</strong></span>
    <span>等效续航: <strong>${sum.estH.toFixed(1)} h</strong></span>
    <span>峰值温(CPU/电池): <strong>${sum.peakCpuT.toFixed(1)} / ${sum.peakBatT.toFixed(1)}°C</strong></span>
  `;
}

function redrawLiveCharts() {
  let rows = state.liveBuffer;
  if (state.windowSec > 0 && rows.length) {
    const maxX = rows[rows.length - 1]._x;
    const minX = maxX - state.windowSec;
    rows = rows.filter((r) => r._x >= minX);
  }
  const refFps = state.targetFps > 0 ? [{ value: state.targetFps, label: `目标 ${state.targetFps} FPS`, color: "#f59e0b" }] : [];
  state.liveCharts.fps.setData(rows, state.liveMarkers, refFps);
  state.liveCharts.ft.setData(rows, state.liveMarkers, [
    { value: 16.67, label: "60Hz(16.7ms)", color: "#64748b" },
  ]);
  state.liveCharts.power.setData(rows, state.liveMarkers);
  state.liveCharts.cpu.setData(rows, state.liveMarkers);
  state.liveCharts.thermal.setData(rows, state.liveMarkers);
  state.liveCharts.memory.setData(rows, state.liveMarkers);
}

// ==================== Incoming Telemetry Handler ====================
function onTelemetrySample(msg) {
  const s = msg.sample;
  if (!s) return;
  if (state.status && !state.status.active_serial) return;

  if (state.liveBuffer.length === 0) state.liveOriginTs = s.ts;
  const relX = msg.recording && s.rel_s != null ? s.rel_s : Math.max(0, s.ts - state.liveOriginTs);
  s._x = Number(relX.toFixed(2));
  state.liveBuffer.push(s);
  if (state.liveBuffer.length > 3600) state.liveBuffer.shift();

  // Update focus & candidate layers dropdown without disrupting manual selection
  $("liveFocusPkg").textContent = s.package || "-";
  $("liveFocusPkg").title = s.activity || s.package || "";
  state.mirror?.setForegroundPackage(s.package || "");
  updateLayerDropdown(s.candidates || [], state.status?.config?.target_layer || "AUTO");

  // Update KPI strip
  $("kpiRefreshHz").textContent = `${(s.refresh_hz || 60).toFixed(0)}Hz`;
  $("kpiFps").textContent = `${(s.fps || 0).toFixed(1)}`;
  $("kpiFpsSource").textContent = `${s.fps_source || "SF"} · ${(s.layer || "-").slice(-26)}`;

  $("kpiLowFps").textContent = `${(s.fps_1pct_low || 0).toFixed(1)} / ${(s.fps_01pct_low || 0).toFixed(1)}`;
  $("kpiSmoothness").textContent = `稳帧方差: ${(s.frametime_stddev || 0).toFixed(2)} ms`;

  $("kpiFrametime").textContent = `${(s.frametime_avg_ms || 0).toFixed(2)} ms`;
  const liveSum = msg.live_summary;
  const totJank = liveSum ? liveSum.total_jank : s.jank || 0;
  const totBig = liveSum ? liveSum.total_big_jank : s.big_jank || 0;
  $("kpiJank").textContent = `Jank: ${totJank} · BigJank: ${totBig}`;

  const p = s.power || {};
  const isPlugged = !!p.is_plugged;
  $("kpiPowerState").textContent = isPlugged ? "插线供电" : "纯电池放电";
  $("kpiPowerW").textContent = `${(p.power_w || 0).toFixed(2)} W`;
  $("kpiCurrentV").textContent = `${(p.current_ma || 0).toFixed(0)} mA · ${(p.voltage_v || 0).toFixed(2)} V · ${p.level ?? "-"}%`;
  $("powerHint").textContent = isPlugged
    ? "当前已插线（负值=充电中）；切无线 ADB 拔线后可测真实放电整机功耗"
    : `纯电池放电模式 · 累计 ${p.cum_mah ?? 0} mAh (${p.cum_wh ?? 0} Wh)`;

  $("kpiEfficiency").textContent = p.efficiency_fps_per_w > 0 ? `${p.efficiency_fps_per_w.toFixed(1)} FPS/W` : "--";
  const mah = state.status?.config?.battery_capacity_mah || 5000;
  $("kpiEstRuntime").textContent =
    p.est_runtime_hours > 0 ? `按 ${mah}mAh 折算续航: ${p.est_runtime_hours.toFixed(1)} h` : `基准 ${mah} mAh (拔线可用)`;

  $("kpiCpu").textContent = `${(s.cpu_total_pct || 0).toFixed(1)}%`;
  const c = s.cpu_clusters_mhz || {};
  $("kpiCpuClusters").textContent = `小${c.little ?? c.all ?? 0} / 中${c.mid ?? "-"} / 大${c.prime ?? c.big ?? 0} MHz`;

  $("kpiGpu").textContent = `${(s.gpu_pct || 0).toFixed(1)}%`;
  const gpuModel = state.status?.device_profile?.gpu_model || "GPU";
  $("kpiGpuSub").textContent = s.gpu_mhz > 0 ? `${gpuModel} · ${s.gpu_mhz} MHz` : gpuModel;

  const t = s.temps || {};
  $("kpiTemp").textContent = `${t.cpu != null ? t.cpu.toFixed(1) : "--"}° / ${t.battery != null ? t.battery.toFixed(1) : "--"}°`;
  $("kpiTempSub").textContent = `GPU ${t.gpu ?? "--"}°C · 机身 ${t.board ?? "--"}°C · DDR ${t.ddr ?? "--"}°C`;

  const m = s.mem || {};
  $("memHint").textContent = `PSS ${m.app_pss_mb ?? 0}MB · Native ${m.app_native_mb ?? 0}MB · Dalvik ${m.app_dalvik_mb ?? 0}MB · 线程 ${s.app_threads ?? 0}`;

  // Recording elapsed badge
  if (msg.recording) {
    const secs = Math.floor(s.rel_s || 0);
    const mm = String(Math.floor(secs / 60)).padStart(2, "0");
    const ss = String(secs % 60).padStart(2, "0");
    $("recordBadge").textContent = `REC ${mm}:${ss}`;
  }

  // Pipeline chart
  if (s.pipeline && Array.isArray(s.pipeline.recent) && s.pipeline.recent.length) {
    const vsyncMs = s.refresh_hz > 0 ? 1000 / s.refresh_hz : 8.33;
    state.pipelineChart.setFrames(s.pipeline.recent, vsyncMs);
    $("pipelineHint").textContent = `最近 ${s.pipeline.count} 帧均值: UI ${s.pipeline.ui_ms}ms · Draw ${s.pipeline.draw_ms}ms · GPU ${s.pipeline.gpu_ms}ms`;
  }

  redrawLiveCharts();
}

function updateLayerDropdown(candidates, currentTarget) {
  const sel = $("layerSelect");
  const existing = Array.from(sel.options).map((o) => o.value).join("|");
  const nextVals = ["AUTO", ...candidates];
  if (currentTarget !== "AUTO" && !nextVals.includes(currentTarget)) nextVals.push(currentTarget);
  if (existing === nextVals.join("|")) {
    sel.value = currentTarget;
    return;
  }
  sel.innerHTML = nextVals
    .map((v) => {
      const label = v === "AUTO" ? "AUTO（自动锁定活跃层）" : v;
      return `<option value="${escapeHtml(v)}">${escapeHtml(label)}</option>`;
    })
    .join("");
  sel.value = currentTarget;
}

// ==================== Status & Device Management ====================
function resetLiveDashboard() {
  state.liveBuffer = [];
  state.liveMarkers = [];
  state.liveOriginTs = 0;
  state.allPackages = [];
  state.liveSync?.clearSelection();
  redrawLiveCharts();
  state.pipelineChart?.setFrames([], 16.67);
  renderPackageOptions();

  $("liveFocusPkg").textContent = "-";
  $("liveFocusPkg").title = "";
  updateLayerDropdown([], "AUTO");

  $("kpiRefreshHz").textContent = "--Hz";
  $("kpiFps").textContent = "--";
  $("kpiFpsSource").textContent = "未连接设备";
  $("kpiLowFps").textContent = "-- / --";
  $("kpiSmoothness").textContent = "稳帧方差: -- ms";
  $("kpiFrametime").textContent = "-- ms";
  $("kpiJank").textContent = "Jank: 0 · BigJank: 0";

  $("kpiPowerState").textContent = "未连接";
  $("kpiPowerW").textContent = "-- W";
  $("kpiCurrentV").textContent = "-- mA · -- V";
  $("powerHint").textContent = "等待连接在线 ADB 设备...";

  $("kpiEfficiency").textContent = "--";
  $("kpiEstRuntime").textContent = "等待设备连接";
  $("kpiCpu").textContent = "--%";
  $("kpiCpuClusters").textContent = "等待设备连接";
  $("kpiGpu").textContent = "--%";
  $("kpiGpuSub").textContent = "未连接设备";
  $("kpiTemp").textContent = "--° / --°";
  $("kpiTempSub").textContent = "GPU --°C · 机身 --°C · DDR --°C";
  $("memHint").textContent = "等待设备连接";
  $("pipelineHint").textContent = "等待设备连接";
}

function renderDeviceList(devices, activeSerial) {
  state.devices = devices || [];
  const active = activeSerial || "";
  const sel = $("deviceSelect");
  if (!state.devices.length) {
    sel.innerHTML = `<option value="">未检测到 ADB 设备（请插线或无线连接）</option>`;
  } else {
    const placeholderOpt = !active
      ? `<option value="" selected>请选择在线设备...</option>`
      : "";
    sel.innerHTML =
      placeholderOpt +
      state.devices
        .map((d) => {
          const icon = d.is_wireless ? "📶" : "🔌";
          const label = `${icon} ${d.model || d.device || d.serial} (${d.serial}) [${d.state}]`;
          return `<option value="${escapeHtml(d.serial)}" ${d.serial === active ? "selected" : ""}>${escapeHtml(label)}</option>`;
        })
        .join("");
  }

  // Settings tab device cards
  const cards = $("deviceCards");
  if (!state.devices.length) {
    cards.innerHTML = `<div class="muted">未发现已连接设备</div>`;
  } else {
    cards.innerHTML = state.devices
      .map((d) => {
        const isAct = d.serial === active;
        const badge = d.is_wireless ? "Wi-Fi 无线" : "USB 有线";
        return `
          <div class="device-card ${isAct ? "active" : ""}">
            <div>
              <div><strong>${escapeHtml(d.model || d.serial)}</strong> <span class="kpi-chip">${badge}</span></div>
              <div class="muted" style="font-size:11.5px">${escapeHtml(d.serial)} · ${escapeHtml(d.device || "")} · ${escapeHtml(d.state)}</div>
            </div>
            <div class="inline-actions">
              ${!isAct && d.state === "device" ? `<button class="btn btn-primary btn-xs" data-act="select" data-serial="${escapeHtml(d.serial)}">切换</button>` : ""}
              ${!d.is_wireless && d.state === "device" ? `<button class="btn btn-accent-soft btn-xs" data-act="wireless" data-serial="${escapeHtml(d.serial)}">⚡ 转无线</button>` : ""}
            </div>
          </div>`;
      })
      .join("");

    cards.querySelectorAll("button[data-act]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const ser = btn.dataset.serial;
        if (btn.dataset.act === "select") {
          await selectDevice(ser);
        } else if (btn.dataset.act === "wireless") {
          await triggerWirelessSwitch(ser);
        }
      });
    });
  }
}

function applyServerStatus(st) {
  const prevActive = state.status?.active_serial || "";
  state.status = st;
  if (state.mirror && st.ws_port) state.mirror.setWsPort(st.ws_port);
  if (state.mirror && st.quality_presets) {
    state.mirror.updateQualityPresets(st.quality_presets, st.mirror?.quality || null);
  }
  if (state.mirror && st.mirror) state.mirror.syncStatus(st.mirror);

  // If active device became empty (disconnected), make sure console & mirror are cleanly reset
  if (prevActive && !st.active_serial) {
    state.mirror?.handleDeviceDisconnected("设备已断开连接");
    resetLiveDashboard();
  }

  // Recording UI
  const rec = !!st.recording;
  $("btnRecordToggle").textContent = rec ? "■ 停止录制" : "● 开始录制";
  $("btnRecordToggle").className = rec ? "btn btn-primary btn-sm" : "btn btn-danger btn-sm";
  $("recordBadge").classList.toggle("hidden", !rec);
  $("markerInline").classList.toggle("hidden", !rec);

  // Settings form sync
  if (st.config) {
    $("cfgInterval").value = String(st.config.interval_s);
    $("cfgJankMode").value = st.config.strict_high_refresh_jank ? "strict" : "standard";
    $("cfgBatteryMah").value = String(st.config.battery_capacity_mah);
    $("cfgIdleGap").value = String(st.config.idle_gap_ms);
    $("cfgCollectPipeline").checked = !!st.config.collect_pipeline;
    if (st.config.screenshot_target && $("cfgScreenshotTarget")) {
      $("cfgScreenshotTarget").value = st.config.screenshot_target;
    }
  }

  renderDeviceProfile(st.device_profile);
  if (st.launch_bench) renderLaunchBench(st.launch_bench);
}

async function refreshDevices() {
  const data = await apiGet("/api/devices");
  renderDeviceList(data.devices || [], data.active_serial || "");
}

async function selectDevice(serial) {
  if (!serial) return;
  toast(`正在连接设备 ${serial}...`);
  const res = await apiPost("/api/devices/select", { serial });
  if (res.ok) {
    state.liveBuffer = [];
    state.liveMarkers = [];
    toast(`已切换到 ${res.profile?.model || serial}`, "ok");
    await refreshStatusAndDevices();
  } else {
    toast(res.error || "切换设备失败", "err");
  }
}

async function triggerWirelessSwitch(serial = "") {
  const target = serial || $("deviceSelect").value;
  if (!target) {
    toast("请先插上 USB 设备", "err");
    return;
  }
  toast("正在开启 tcpip 5555 并连接 Wi-Fi 无线 ADB...");
  const res = await apiPost("/api/devices/wireless/enable", { serial: target, port: 5555 });
  if (res.ok) {
    toast(`无线 ADB 已连上 ${res.wireless_serial}！正在自动切换，现在可以拔掉 USB 线了`, "ok");
    $("inputWirelessAddr").value = res.wireless_serial || "";
    await selectDevice(res.wireless_serial);
  } else {
    toast(res.message || "转无线 ADB 失败", "err");
  }
}

function renderDeviceProfile(p) {
  const box = $("deviceProfileTable");
  if (!p) {
    box.innerHTML = `<div class="muted">暂无在线设备硬件信息</div>`;
    return;
  }
  const clusters = Object.entries(p.cpu_clusters || {})
    .map(([k, idxs]) => {
      const mhz = idxs.length ? Math.round((p.cpu_max_freqs_khz?.[idxs[0]] || 0) / 1000) : 0;
      return `${k}(${idxs.length}核@${mhz}MHz)`;
    })
    .join(" · ");
  const zones = Object.entries(p.thermal_zones || {})
    .map(([k, v]) => `${k}:${v}`)
    .join(", ");
  const items = [
    ["设备型号", `${p.manufacturer || ""} ${p.model} (${p.device})`],
    ["系统版本", `Android ${p.android_version} (API ${p.sdk_int}) · ${p.rom_version}`],
    ["内核版本", p.kernel || "-"],
    ["屏幕规格", `${p.width} × ${p.height} @ ${p.refresh_rate}Hz (支持: ${(p.supported_refresh_rates || []).join("/")}Hz)`],
    ["CPU 架构", `${p.cpu_count} 核 · ${clusters || "-"}`],
    ["GPU 型号", `${p.gpu_model || "-"} (Max ${p.gpu_max_mhz || "-"} MHz)`],
    ["总物理内存", `${p.mem_total_mb || "-"} MB`],
    ["Wi-Fi 地址", p.wifi_ip ? `${p.wifi_ip} (${p.wifi_iface})` : "未连接 Wi-Fi"],
    ["已映射温区", zones || "-"],
    ["ADB Shell 权限", p.has_root_shell ? "Root Shell" : "标准免 Root Shell（满血指标已通）"],
  ];
  box.innerHTML = items
    .map(([k, v]) => `<div class="profile-kv"><div class="pk">${escapeHtml(k)}</div><div class="pv">${escapeHtml(String(v))}</div></div>`)
    .join("");
}

// ==================== History & Review ====================
async function refreshSessions() {
  const data = await apiGet("/api/sessions");
  state.sessions = data.sessions || [];
  renderSessionList();
  renderCompareSelectors();
}

function renderSessionList() {
  const list = $("sessionList");
  if (!state.sessions.length) {
    list.innerHTML = `<div class="empty-state">暂无录制记录，请在「实时监测」点击开始录制</div>`;
    return;
  }
  const activeId = state.reviewDetail?.id;
  list.innerHTML = state.sessions
    .map((s) => {
      const sum = s.summary || {};
      const dt = new Date((s.start_ts || 0) * 1000).toLocaleString();
      return `
        <div class="session-item ${s.id === activeId ? "active" : ""}" data-sid="${escapeHtml(s.id)}">
          <div class="session-item-title">${escapeHtml(s.title)}</div>
          <div class="session-item-meta">
            <span>${escapeHtml(s.device_model || "")} · ${(s.duration_s || 0).toFixed(0)}s</span>
            <span>${escapeHtml(dt)}</span>
          </div>
          <div class="session-item-kpis">
            <span class="accent-cyan">FPS ${sum.avg_fps ?? "-"}</span>
            <span class="accent-amber">1%Low ${sum.fps_1pct_low ?? "-"}</span>
            <span class="accent-rose">${sum.avg_power_w ?? "-"}W</span>
            <span class="accent-emerald">${sum.efficiency_fps_per_w ?? "-"} F/W</span>
          </div>
        </div>`;
    })
    .join("");

  list.querySelectorAll(".session-item").forEach((el) => {
    el.addEventListener("click", () => loadSessionReview(el.dataset.sid));
  });
}

async function loadSessionReview(sid) {
  const detail = await apiGet(`/api/sessions/${sid}`);
  if (detail.error) {
    toast(detail.error, "err");
    return;
  }
  state.reviewDetail = detail;
  renderSessionList();

  const samples = (detail.samples || []).map((s, i) => ({ ...s, _x: s.rel_s != null ? s.rel_s : i }));
  const sum = detail.summary || {};
  const markers = detail.markers || [];

  const throttleText =
    sum.throttle_onset_s != null ? `检测到温控降频拐点 @ ${sum.throttle_onset_s}s` : "全程未触发明显大核温控降频";
  const leakText =
    sum.mem_slope_mb_min > 3
      ? `⚠ 内存上涨斜率 +${sum.mem_slope_mb_min} MB/min`
      : `内存平稳 (${sum.mem_slope_mb_min ?? 0} MB/min)`;

  $("historyDetail").innerHTML = `
    <div class="panel">
      <div class="panel-header">
        <div>
          <h3>${escapeHtml(detail.title)}</h3>
          <span class="panel-hint">${escapeHtml(detail.device_model)} · ${escapeHtml(detail.package || "-")} · 时长 ${(detail.duration_s || 0).toFixed(1)}s · ${throttleText} · ${leakText}</span>
        </div>
        <div class="inline-actions">
          <button id="btnRevRename" class="btn btn-ghost btn-xs">✎ 重命名</button>
          <a class="btn btn-secondary btn-xs" href="/api/sessions/${sid}/export.csv" download>⬇ 导出 CSV</a>
          <a class="btn btn-primary btn-xs" href="/api/sessions/${sid}/report.html" download>📄 导出离线 HTML 报告</a>
          <button id="btnRevDelete" class="btn btn-danger btn-xs">🗑 删除</button>
        </div>
      </div>

      <div class="kpi-grid">
        <div class="kpi-card"><div class="kpi-head"><span>平均 / 中位 FPS</span></div><div class="kpi-val accent-cyan">${sum.avg_fps ?? "-"} / ${sum.median_fps ?? "-"}</div><div class="kpi-sub">最低 ${sum.min_fps ?? "-"} · 最高 ${sum.max_fps ?? "-"}</div></div>
        <div class="kpi-card"><div class="kpi-head"><span>1% Low / 0.1% Low</span></div><div class="kpi-val accent-amber">${sum.fps_1pct_low ?? "-"} / ${sum.fps_01pct_low ?? "-"}</div><div class="kpi-sub">稳帧方差 ${sum.frametime_stddev ?? "-"} ms</div></div>
        <div class="kpi-card"><div class="kpi-head"><span>Jank / BigJank</span></div><div class="kpi-val accent-violet">${sum.total_jank ?? 0} / ${sum.total_big_jank ?? 0}</div><div class="kpi-sub">每10分钟 ${sum.jank_per_10min ?? 0} 次</div></div>
        <div class="kpi-card"><div class="kpi-head"><span>平均 / 峰值功耗</span></div><div class="kpi-val accent-rose">${sum.avg_power_w ?? 0} W</div><div class="kpi-sub">峰值 ${sum.peak_power_w ?? 0} W · 耗电 ${sum.consumed_mah ?? 0} mAh</div></div>
        <div class="kpi-card"><div class="kpi-head"><span>能效比 / 续航</span></div><div class="kpi-val accent-emerald">${sum.efficiency_fps_per_w ?? 0} F/W</div><div class="kpi-sub">按 ${detail.battery_capacity_mah || 5000}mAh 折算 ${sum.est_runtime_hours ?? 0} h</div></div>
        <div class="kpi-card"><div class="kpi-head"><span>峰值温度 (CPU/电池)</span></div><div class="kpi-val accent-orange">${sum.peak_temps?.cpu ?? "-"}° / ${sum.peak_temps?.battery ?? "-"}°</div><div class="kpi-sub">GPU ${sum.peak_temps?.gpu ?? "-"}° · 机身 ${sum.peak_temps?.board ?? "-"}°</div></div>
      </div>

      <div id="reviewRangeBar" class="range-bar hidden">
        <div class="range-bar-title" id="reviewRangeTitle">选区统计</div>
        <div class="range-bar-stats" id="reviewRangeStats"></div>
        <button id="btnClearReviewRange" class="btn btn-ghost btn-xs">清除选区</button>
      </div>

      <div class="charts-grid">
        <div class="panel chart-panel span-2"><div class="panel-header"><h3>帧率 & 1% Low（拖拽框选局部区间）</h3><div class="legend-inline" id="revLegFps"></div></div><canvas id="revChartFps" class="chart-canvas" height="210"></canvas></div>
        <div class="panel chart-panel"><div class="panel-header"><h3>功耗 (W) & 能效</h3><div class="legend-inline" id="revLegPwr"></div></div><canvas id="revChartPwr" class="chart-canvas" height="185"></canvas></div>
        <div class="panel chart-panel"><div class="panel-header"><h3>CPU 簇频率 & GPU 负载</h3><div class="legend-inline" id="revLegCpu"></div></div><canvas id="revChartCpu" class="chart-canvas" height="185"></canvas></div>
        <div class="panel chart-panel"><div class="panel-header"><h3>5 路硬件温区 (°C)</h3><div class="legend-inline" id="revLegTemp"></div></div><canvas id="revChartTemp" class="chart-canvas" height="185"></canvas></div>
        <div class="panel chart-panel"><div class="panel-header"><h3>进程内存 PSS / RSS (MB)</h3><div class="legend-inline" id="revLegMem"></div></div><canvas id="revChartMem" class="chart-canvas" height="185"></canvas></div>
      </div>

      ${markers.length ? `<div class="divider"></div><h3 style="margin:0 0 10px">打标事件与现场截图 (${markers.length})</h3><div class="marker-gallery" id="revMarkers"></div>` : ""}
    </div>
  `;

  state.reviewSync = new ChartSyncGroup((x1, x2) => renderRangeStats(x1, x2, samples, "review"));
  $("btnClearReviewRange").addEventListener("click", () => state.reviewSync.clearSelection());

  const cFps = new TimeSeriesChart($("revChartFps"), {
    sync: state.reviewSync, legendEl: $("revLegFps"), yUnit: " FPS", yMin: 0, jankField: "jank",
    series: [
      { label: "FPS", color: "#22d3ee", width: 2.1, fill: "rgba(34,211,238,0.10)", get: (d) => d.fps },
      { label: "1% Low", color: "#f59e0b", width: 1.6, get: (d) => d.fps_1pct_low },
    ],
  });
  const cPwr = new TimeSeriesChart($("revChartPwr"), {
    sync: state.reviewSync, legendEl: $("revLegPwr"), yUnit: " W", y2Unit: " F/W",
    series: [
      { label: "功耗", color: "#fb7185", width: 2.0, get: (d) => d.power?.power_w, decimals: 2 },
      { label: "能效比", color: "#34d399", width: 1.5, axis: 2, get: (d) => d.power?.efficiency_fps_per_w },
    ],
  });
  const cCpu = new TimeSeriesChart($("revChartCpu"), {
    sync: state.reviewSync, legendEl: $("revLegCpu"), yUnit: " MHz", y2Unit: "%", yMin: 0, y2Min: 0, y2Max: 100,
    series: [
      { label: "大核", color: "#f97316", width: 1.8, get: (d) => d.cpu_clusters_mhz?.prime ?? d.cpu_clusters_mhz?.big ?? 0, decimals: 0 },
      { label: "中核", color: "#38bdf8", width: 1.4, get: (d) => d.cpu_clusters_mhz?.mid ?? 0, decimals: 0 },
      { label: "CPU%", color: "#22d3ee", width: 1.5, axis: 2, dashed: true, get: (d) => d.cpu_total_pct },
      { label: "GPU%", color: "#34d399", width: 1.7, axis: 2, get: (d) => d.gpu_pct },
    ],
  });
  const cTemp = new TimeSeriesChart($("revChartTemp"), {
    sync: state.reviewSync, legendEl: $("revLegTemp"), yUnit: "°C",
    series: [
      { label: "CPU", color: "#f97316", width: 2.0, get: (d) => d.temps?.cpu },
      { label: "GPU", color: "#eab308", width: 1.6, get: (d) => d.temps?.gpu },
      { label: "机身", color: "#38bdf8", width: 1.4, get: (d) => d.temps?.board },
      { label: "电池", color: "#2dd4bf", width: 1.8, get: (d) => d.temps?.battery },
    ],
  });
  const cMem = new TimeSeriesChart($("revChartMem"), {
    sync: state.reviewSync, legendEl: $("revLegMem"), yUnit: " MB", yMin: 0,
    series: [
      { label: "PSS", color: "#38bdf8", width: 1.9, get: (d) => d.mem?.app_pss_mb },
      { label: "RSS", color: "#a78bfa", width: 1.5, get: (d) => d.mem?.app_rss_mb },
    ],
  });

  cFps.setData(samples, markers);
  cPwr.setData(samples, markers);
  cCpu.setData(samples, markers);
  cTemp.setData(samples, markers);
  cMem.setData(samples, markers);

  if (markers.length) {
    const gal = $("revMarkers");
    gal.innerHTML = markers
      .map((mk) => `
        <div class="marker-card">
          <div><strong>@${(mk.rel_s || 0).toFixed(1)}s</strong> · ${escapeHtml(mk.label)}</div>
          ${mk.screenshot_file ? `<img src="/screenshots/${encodeURIComponent(mk.screenshot_file)}" data-cap="@${(mk.rel_s || 0).toFixed(1)}s ${escapeHtml(mk.label)}"/>` : `<div class="muted" style="margin-top:8px">无截图</div>`}
        </div>`)
      .join("");
    gal.querySelectorAll("img").forEach((img) => {
      img.addEventListener("click", () => openLightbox(img.src, img.dataset.cap));
    });
  }

  $("btnRevRename").addEventListener("click", async () => {
    const newTitle = prompt("输入新的测试场次名称:", detail.title);
    if (!newTitle || !newTitle.trim()) return;
    await apiPost(`/api/sessions/${sid}/rename`, { title: newTitle.trim() });
    await refreshSessions();
    await loadSessionReview(sid);
    toast("重命名成功", "ok");
  });

  $("btnRevDelete").addEventListener("click", async () => {
    if (!confirm(`确认删除测试记录「${detail.title}」吗？`)) return;
    await fetch(`/api/sessions/${sid}`, { method: "DELETE" });
    state.reviewDetail = null;
    $("historyDetail").innerHTML = `<div class="panel empty-detail"><p>已删除。请从左侧选择其他场次。</p></div>`;
    await refreshSessions();
    toast("已删除记录", "ok");
  });
}

// ==================== A/B Compare ====================
function renderCompareSelectors() {
  const opts = state.sessions
    .map((s) => `<option value="${escapeHtml(s.id)}">${escapeHtml(s.title)} (${(s.duration_s || 0).toFixed(0)}s)</option>`)
    .join("");
  $("compareSelectA").innerHTML = opts || `<option value="">暂无历史记录</option>`;
  $("compareSelectB").innerHTML = opts || `<option value="">暂无历史记录</option>`;
  if (state.sessions.length >= 2) {
    $("compareSelectA").value = state.sessions[1].id;
    $("compareSelectB").value = state.sessions[0].id;
  }
}

async function runABCompare() {
  const idA = $("compareSelectA").value;
  const idB = $("compareSelectB").value;
  if (!idA || !idB) {
    toast("请先选择两场测试记录", "err");
    return;
  }
  const [detA, detB] = await Promise.all([apiGet(`/api/sessions/${idA}`), apiGet(`/api/sessions/${idB}`)]);
  const sA = detA.summary || {};
  const sB = detB.summary || {};
  const metric = $("compareMetricSelect").value;

  const metricsSpec = [
    ["平均 FPS", sA.avg_fps || 0, sB.avg_fps || 0, " FPS", true],
    ["1% Low FPS", sA.fps_1pct_low || 0, sB.fps_1pct_low || 0, " FPS", true],
    ["平均帧耗时", sA.frametime_avg_ms || 0, sB.frametime_avg_ms || 0, " ms", false],
    ["Jank 次数", sA.total_jank || 0, sB.total_jank || 0, " 次", false],
    ["平均功耗", sA.avg_power_w || 0, sB.avg_power_w || 0, " W", false],
    ["能效比", sA.efficiency_fps_per_w || 0, sB.efficiency_fps_per_w || 0, " FPS/W", true],
    ["等效满电续航", sA.est_runtime_hours || 0, sB.est_runtime_hours || 0, " h", true],
    ["CPU 峰值温度", sA.peak_temps?.cpu || 0, sB.peak_temps?.cpu || 0, " °C", false],
    ["电池峰值温度", sA.peak_temps?.battery || 0, sB.peak_temps?.battery || 0, " °C", false],
  ];

  const rowsHtml = metricsSpec
    .map(([name, a, b, unit, higherBetter]) => {
      const diff = b - a;
      const pct = a > 0 ? (diff / a) * 100 : 0;
      const isGood = higherBetter ? diff >= 0 : diff <= 0;
      const cls = Math.abs(diff) < 0.01 ? "" : isGood ? "delta-good" : "delta-bad";
      const sign = diff > 0 ? "+" : "";
      return `<tr><td>${name}</td><td>${a.toFixed(2)}${unit}</td><td>${b.toFixed(2)}${unit}</td><td class="${cls}">${sign}${diff.toFixed(2)}${unit} (${sign}${pct.toFixed(1)}%)</td></tr>`;
    })
    .join("");

  $("compareResult").innerHTML = `
    <div class="panel">
      <div class="panel-header">
        <h3>核心指标 A/B 对比（B 相对 A 变化）</h3>
        <div class="legend-inline" id="compareLeg"></div>
      </div>
      <canvas id="compareCanvas" class="chart-canvas" height="250"></canvas>
      <div class="table-wrap" style="margin-top:14px">
        <table class="data-table">
          <thead><tr><th>指标</th><th style="color:var(--c-cyan)">A: ${escapeHtml(detA.title)}</th><th style="color:var(--c-amber)">B: ${escapeHtml(detB.title)}</th><th>B 相对 A 差值</th></tr></thead>
          <tbody>${rowsHtml}</tbody>
        </table>
      </div>
    </div>
  `;

  const extractVal = (sample) => {
    if (!sample) return null;
    if (metric === "power_w") return sample.power?.power_w ?? null;
    if (metric === "temp_cpu") return sample.temps?.cpu ?? null;
    if (metric === "temp_battery") return sample.temps?.battery ?? null;
    return sample[metric] ?? null;
  };

  // Merge by integer elapsed second
  const mapA = new Map();
  const mapB = new Map();
  let maxSec = 1;
  (detA.samples || []).forEach((s, i) => {
    const sec = Math.round(s.rel_s ?? i);
    mapA.set(sec, extractVal(s));
    if (sec > maxSec) maxSec = sec;
  });
  (detB.samples || []).forEach((s, i) => {
    const sec = Math.round(s.rel_s ?? i);
    mapB.set(sec, extractVal(s));
    if (sec > maxSec) maxSec = sec;
  });
  const merged = [];
  for (let sec = 0; sec <= maxSec; sec++) {
    if (mapA.has(sec) || mapB.has(sec)) {
      merged.push({ _x: sec, a: mapA.get(sec) ?? null, b: mapB.get(sec) ?? null });
    }
  }

  state.compareChart = new TimeSeriesChart($("compareCanvas"), {
    legendEl: $("compareLeg"),
    yUnit: "",
    series: [
      { label: `A: ${detA.title}`, color: "#22d3ee", width: 2.1, get: (d) => d.a },
      { label: `B: ${detB.title}`, color: "#f59e0b", width: 2.1, get: (d) => d.b },
    ],
  });
  state.compareChart.setData(merged);
}

// ==================== Launch Benchmark (Scenario 6) ====================
async function loadPackagesList() {
  toast("正在读取设备第三方应用列表...");
  const data = await apiGet("/api/packages");
  state.allPackages = data.packages || [];
  renderPackageOptions();
  toast(`已加载 ${state.allPackages.length} 个应用`, "ok");
}

function renderPackageOptions() {
  const kw = ($("launchPkgFilter").value || "").trim().toLowerCase();
  const filtered = state.allPackages.filter((p) => !kw || p.toLowerCase().includes(kw));
  $("launchPkgSelect").innerHTML = filtered.length
    ? filtered.map((p) => `<option value="${escapeHtml(p)}">${escapeHtml(p)}</option>`).join("")
    : `<option value="">点击右侧「加载应用列表」</option>`;
}

function renderLaunchBench(st) {
  if (!st) return;
  $("btnStartLaunchBench").classList.toggle("hidden", !!st.running);
  $("btnStopLaunchBench").classList.toggle("hidden", !st.running);

  if (st.error) {
    $("launchBenchStatus").textContent = `压测失败: ${st.error}`;
  } else if (st.running) {
    $("launchBenchStatus").textContent = `正在测试 ${st.package} (${st.mode === "cold" ? "冷启动" : "热启动"}) — 第 ${st.current_round}/${st.total_rounds} 轮`;
  } else if (st.rounds && st.rounds.length) {
    $("launchBenchStatus").textContent = `已完成 ${st.package} (${st.mode === "cold" ? "冷启动" : "热启动"}) 共 ${st.rounds.length} 轮`;
  }

  const sum = st.summary || {};
  $("launchSummaryKpis").innerHTML = sum.count
    ? `
      <div class="kpi-card"><div class="kpi-head"><span>平均 TotalTime</span></div><div class="kpi-val accent-cyan">${sum.avg_ms} ms</div></div>
      <div class="kpi-card"><div class="kpi-head"><span>中位数 / P90</span></div><div class="kpi-val accent-amber">${sum.median_ms} / ${sum.p90_ms} ms</div></div>
      <div class="kpi-card"><div class="kpi-head"><span>最快 / 最慢</span></div><div class="kpi-val accent-emerald">${sum.min_ms} / ${sum.max_ms} ms</div></div>
      <div class="kpi-card"><div class="kpi-head"><span>平均 WaitTime</span></div><div class="kpi-val accent-violet">${sum.avg_wait_ms} ms</div></div>
    `
    : "";

  state.launchChart?.setData(st.rounds || [], sum.avg_ms || 0);

  if (st.rounds && st.rounds.length) {
    $("launchRoundsTable").innerHTML = `
      <table class="data-table">
        <thead><tr><th>轮次</th><th>启动类型</th><th>TotalTime (ms)</th><th>ThisTime (ms)</th><th>WaitTime (ms)</th></tr></thead>
        <tbody>
          ${st.rounds.map((r) => `<tr><td>第 ${r.round} 轮</td><td>${escapeHtml(r.launch_state)}</td><td><strong>${r.total_time_ms}</strong></td><td>${r.this_time_ms}</td><td>${r.wait_time_ms}</td></tr>`).join("")}
        </tbody>
      </table>`;
  } else {
    $("launchRoundsTable").innerHTML = "";
  }
}

// ==================== Telemetry WebSocket ====================
function connectTelemetryWs(wsPort) {
  if (state.wsTelemetry) {
    try { state.wsTelemetry.close(); } catch {}
  }
  const proto = location.protocol === "https:" ? "wss" : "ws";
  const ws = new WebSocket(`${proto}://${location.hostname}:${wsPort}/ws/telemetry`);
  state.wsTelemetry = ws;

  ws.onopen = () => {
    $("wsIndicator").classList.add("online");
  };
  ws.onmessage = (ev) => {
    try {
      const msg = JSON.parse(ev.data);
      if (msg.type === "telemetry") onTelemetrySample(msg);
      else if (msg.type === "status") applyServerStatus(msg.status);
      else if (msg.type === "device_disconnected") {
        state.mirror?.handleDeviceDisconnected(msg.reason || "设备已断开连接");
        if (msg.status) applyServerStatus(msg.status);
        if (Array.isArray(msg.devices)) renderDeviceList(msg.devices, msg.status?.active_serial || "");
        resetLiveDashboard();
        const label = msg.model || msg.serial || "设备";
        toast(`🔌 ${label} 已断开连接，已清空操作台并关闭投屏窗口`, "err");
      } else if (msg.type === "devices_changed") {
        const prevSerial = state.status?.active_serial || "";
        if (msg.status) applyServerStatus(msg.status);
        if (Array.isArray(msg.devices)) renderDeviceList(msg.devices, msg.status?.active_serial || "");
        if (msg.auto_connected && msg.status?.active_serial && msg.status.active_serial !== prevSerial) {
          state.liveBuffer = [];
          state.liveMarkers = [];
          state.liveOriginTs = 0;
          state.liveSync?.clearSelection();
          redrawLiveCharts();
          const name = msg.status?.device_profile?.model || msg.status.active_serial;
          toast(`🔌 检测到设备 ${name}，已自动连接`, "ok");
        }
      } else if (msg.type === "marker" && msg.marker) {
        state.liveMarkers.push(msg.marker);
        toast(`已打标: ${msg.marker.label}`, "ok");
      } else if (msg.type === "session_saved") {
        applyServerStatus(msg.status);
        toast(`录制已保存: ${msg.session?.title || ""}`, "ok");
        refreshSessions();
      } else if (msg.type === "launch_bench") {
        renderLaunchBench(msg.state);
      } else if (msg.type === "error") {
        console.warn("Telemetry error:", msg.error);
      }
    } catch {}
  };
  ws.onclose = () => {
    $("wsIndicator").classList.remove("online");
    setTimeout(() => connectTelemetryWs(wsPort), 1500);
  };
}

// ==================== Lightbox & Utils ====================
function openLightbox(src, caption) {
  $("lightboxImg").src = src;
  $("lightboxCaption").textContent = caption || "";
  $("lightbox").classList.remove("hidden");
}

function escapeHtml(s) {
  return String(s ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

async function refreshStatusAndDevices() {
  const st = await apiGet("/api/status");
  applyServerStatus(st);
  await refreshDevices();
  return st;
}

// ==================== Event Bindings & Bootstrap ====================
async function bootstrap() {
  initTheme();
  initLiveCharts();

  // Mirror client setup
  const performConfiguredScreenshot = async () => {
    const res = await apiPost("/api/screenshot/save", {});
    if (res.ok) {
      toast(`📷 ${res.message}`, "ok");
      state.mirror?._showGestureHud(`📷 ${res.message}`);
    } else {
      toast(res.error || "截屏失败", "err");
    }
  };

  state.mirror = new ScreenMirrorClient({
    panel: $("mirrorPanel"),
    stage: $("mirrorStage"),
    canvas: $("mirrorCanvas"),
    overlay: $("mirrorOverlay"),
    placeholder: $("mirrorPlaceholder"),
    statusDot: $("mirrorStatusDot"),
    metaText: $("mirrorMetaText"),
    btnPower: $("btnMirrorPower"),
    modeSelect: $("mirrorModeSelect"),
    qualitySelect: $("mirrorQualitySelect"),
    dragHandle: $("mirrorDragHandle"),
    imeSink: $("mirrorImeSink"),
    directBadge: $("mirrorDirectBadge"),
    textBar: $("mirrorTextBar"),
    textInput: $("mirrorTextInput"),
    btnToggleTextBox: $("btnToggleTextBox"),
    chkChatEnter: $("chkChatEnter"),
    btnCalibrateSend: $("btnCalibrateSend"),
    btnFloat: $("btnMirrorFloat"),
    btnResize: $("btnMirrorResize"),
    btnImmersive: $("btnMirrorImmersive"),
    resizeHandles: $("mirrorResizeHandles"),
    immersiveBar: $("mirrorImmersiveBar"),
    immStatusDot: $("immStatusDot"),
    immMetaText: $("immMetaText"),
    btnImmResize: $("btnImmResize"),
    btnImmDock: $("btnImmDock"),
    btnImmExit: $("btnImmExit"),
    btnImmDisconnect: $("btnImmDisconnect"),
    subInputDragHandle: $("subInputDragHandle"),
    gestureHud: $("mirrorGestureHud"),
    shutterFlash: $("mirrorShutterFlash"),
    onToast: toast,
    onScreenshot: performConfiguredScreenshot,
  });

  // Tab navigation
  document.querySelectorAll("#navTabs .nav-tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      const tab = btn.dataset.tab;
      document.querySelectorAll("#navTabs .nav-tab").forEach((b) => b.classList.toggle("active", b === btn));
      document.querySelectorAll(".tab-view").forEach((v) => v.classList.toggle("active", v.id === `tab-${tab}`));
      if (tab === "history" || tab === "compare") refreshSessions();
      if (tab === "settings") refreshDevices();
      if (tab === "live") setTimeout(() => { state.liveSync?.redrawAll(); state.pipelineChart?.render(); }, 30);
      if (tab === "launch") setTimeout(() => state.launchChart?.render(), 30);
    });
  });

  // Scenario presets
  document.querySelectorAll("#presetGroup .pill").forEach((btn) => {
    btn.addEventListener("click", () => applyPreset(btn.dataset.preset));
  });
  applyPreset("game");

  // Topbar actions
  $("btnRefreshDevices").addEventListener("click", refreshDevices);
  $("btnSettingsRefreshDev").addEventListener("click", refreshDevices);
  $("deviceSelect").addEventListener("change", (e) => selectDevice(e.target.value));
  $("btnQuickWireless").addEventListener("click", () => triggerWirelessSwitch());

  // Live controls
  $("layerSelect").addEventListener("change", (e) => {
    apiPost("/api/config", { target_layer: e.target.value });
  });
  $("targetFpsSelect").addEventListener("change", (e) => {
    state.targetFps = Number(e.target.value) || 0;
    redrawLiveCharts();
  });
  $("windowSecSelect").addEventListener("change", (e) => {
    state.windowSec = Number(e.target.value) || 0;
    redrawLiveCharts();
  });
  $("btnClearLive").addEventListener("click", () => {
    state.liveBuffer = [];
    state.liveMarkers = [];
    state.liveSync?.clearSelection();
    redrawLiveCharts();
  });
  $("btnClearLiveRange").addEventListener("click", () => state.liveSync?.clearSelection());
  $("btnQuickShot").addEventListener("click", () => {
    openLightbox(`/api/screenshot?t=${Date.now()}`, "当前设备实时高清截屏");
  });

  // Recording & Marker
  $("btnRecordToggle").addEventListener("click", async () => {
    if (state.status?.recording) {
      await apiPost("/api/record/stop");
    } else {
      state.liveBuffer = [];
      state.liveMarkers = [];
      const res = await apiPost("/api/record/start", {
        title: $("inputSessionTitle").value,
        scenario: state.activePreset,
      });
      if (res.ok) toast(`开始录制: ${res.title}`, "ok");
      else toast(res.error || "开始录制失败", "err");
    }
  });
  $("btnAddMarker").addEventListener("click", async () => {
    const label = $("inputMarkerLabel").value.trim();
    const res = await apiPost("/api/record/marker", { label, screenshot: true });
    if (res.ok) $("inputMarkerLabel").value = "";
    else toast(res.error || "打标失败", "err");
  });

  // Mirror panel buttons
  $("btnToggleMirror").addEventListener("click", () => state.mirror.togglePanel());
  $("btnMirrorClose").addEventListener("click", () => state.mirror.closePanel());
  $("btnMirrorFloat").addEventListener("click", (e) => state.mirror.toggleFloating(e.currentTarget));
  $("btnMirrorPower").addEventListener("click", () => state.mirror.toggleStream());
  $("btnMirrorRotate").addEventListener("click", () => state.mirror.restartForOrientation());
  $("mirrorModeSelect").addEventListener("change", () => { if (state.mirror.isRunning) state.mirror.startStream(); });
  $("mirrorQualitySelect").addEventListener("change", () => { if (state.mirror.isRunning) state.mirror.startStream(); });
  $("btnMirrorShot").addEventListener("click", () => state.mirror.triggerConfiguredScreenshot());

  document.querySelectorAll(".mkey[data-key]").forEach((btn) => {
    btn.addEventListener("click", () => state.mirror.sendControl({ action: "key", key: btn.dataset.key }));
  });
  $("btnToggleTextBox").addEventListener("click", () => state.mirror.toggleTextBox());
  $("btnCloseSubInput").addEventListener("click", () => state.mirror.toggleTextBox());
  $("btnCalibrateSend").addEventListener("click", () => state.mirror.toggleCalibration());
  $("btnMirrorResize").addEventListener("click", () => state.mirror.toggleResizeMode());
  $("btnMirrorImmersive").addEventListener("click", () => state.mirror.toggleImmersiveMode());
  $("btnImmResize").addEventListener("click", () => state.mirror.toggleResizeMode());
  $("btnImmDock").addEventListener("click", () => state.mirror.dockFromImmersive());
  $("btnImmExit").addEventListener("click", () => state.mirror.toggleImmersiveMode(false));
  $("btnImmDisconnect").addEventListener("click", () => state.mirror.disconnectAndClose());

  // Sync WeChat native Enter-to-send toggle between mirror input bar & Settings tab (persisted in localStorage)
  const syncWechatEnterToggle = (checked, notify = false) => {
    const on = !!checked;
    if ($("chkChatEnter")) $("chkChatEnter").checked = on;
    if ($("cfgWechatEnter")) $("cfgWechatEnter").checked = on;
    try {
      localStorage.setItem("perfscope_wechat_enter", on ? "1" : "0");
    } catch {}
    if (notify) {
      toast(
        on
          ? "已开启微信回车发送（请确认手机微信「设置 → 聊天 → 回车键发送消息」已打开）"
          : "已关闭微信回车发送（QQ 常驻发送键仍支持直接回车发送）",
        "ok"
      );
    }
  };
  syncWechatEnterToggle(localStorage.getItem("perfscope_wechat_enter") === "1", false);
  $("chkChatEnter")?.addEventListener("change", (e) => syncWechatEnterToggle(e.target.checked, true));
  $("cfgWechatEnter")?.addEventListener("change", (e) => syncWechatEnterToggle(e.target.checked, true));

  const sendMirrorText = () => {
    const v = $("mirrorTextInput").value;
    if (!v) return;
    const pkg = state.mirror.foregroundPackage || "";
    const isWechat = pkg === "com.tencent.mm";
    const isQQ = pkg === "com.tencent.mobileqq" || pkg === "com.tencent.tim";
    if (isQQ || (isWechat && $("chkChatEnter")?.checked)) {
      state.mirror.sendSmartEnter(v);
    } else {
      state.mirror.sendControl({ action: "text", text: v });
    }
    $("mirrorTextInput").value = "";
  };
  $("btnMirrorSendText").addEventListener("click", sendMirrorText);
  $("mirrorTextInput").addEventListener("keydown", (e) => {
    if (e.isComposing || e.keyCode === 229) return;
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      sendMirrorText();
    }
  });

  // History & Compare
  $("btnRefreshSessions").addEventListener("click", refreshSessions);
  $("btnRunCompare").addEventListener("click", runABCompare);
  $("compareMetricSelect").addEventListener("change", () => {
    if ($("compareCanvas")) runABCompare();
  });

  // Launch Benchmark
  $("btnLoadPackages").addEventListener("click", loadPackagesList);
  $("launchPkgFilter").addEventListener("input", renderPackageOptions);
  $("btnStartLaunchBench").addEventListener("click", async () => {
    const pkg = $("launchPkgSelect").value;
    if (!pkg) {
      toast("请先加载并选择一个应用", "err");
      return;
    }
    const res = await apiPost("/api/launch/start", {
      package: pkg,
      mode: $("launchModeSelect").value,
      rounds: Number($("launchRoundsInput").value) || 5,
    });
    if (!res.ok) toast(res.error || "启动压测失败", "err");
  });
  $("btnStopLaunchBench").addEventListener("click", () => apiPost("/api/launch/stop"));

  // Settings & Wireless manual connect
  $("btnConnectWireless").addEventListener("click", async () => {
    const addr = $("inputWirelessAddr").value.trim();
    const res = await apiPost("/api/devices/wireless/connect", { address: addr });
    toast(res.message || (res.ok ? "连接成功" : "连接失败"), res.ok ? "ok" : "err");
    if (res.ok) await selectDevice(res.serial);
  });
  $("btnDisconnectWireless").addEventListener("click", async () => {
    const addr = $("inputWirelessAddr").value.trim();
    const res = await apiPost("/api/devices/wireless/disconnect", { address: addr });
    toast(res.message || "已断开", "ok");
    await refreshDevices();
  });
  $("btnSaveSettings").addEventListener("click", async () => {
    const res = await apiPost("/api/config", {
      interval_s: Number($("cfgInterval").value),
      strict_high_refresh_jank: $("cfgJankMode").value === "strict",
      battery_capacity_mah: Number($("cfgBatteryMah").value),
      idle_gap_ms: Number($("cfgIdleGap").value),
      collect_pipeline: $("cfgCollectPipeline").checked,
      screenshot_target: $("cfgScreenshotTarget").value,
    });
    if (res.ok) toast("配置已保存并立即生效", "ok");
  });

  // Lightbox close
  $("btnCloseLightbox").addEventListener("click", () => $("lightbox").classList.add("hidden"));
  $("lightbox").addEventListener("click", (e) => {
    if (e.target === $("lightbox")) $("lightbox").classList.add("hidden");
  });

  // Initial load
  const st = await refreshStatusAndDevices();
  await refreshSessions();
  connectTelemetryWs(st.ws_port || 8766);
}

bootstrap();
