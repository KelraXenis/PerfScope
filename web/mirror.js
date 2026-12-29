/**
 * PerfScope Low-Latency Screen Mirror & Real-Time Touch Client (v1.1)
 * - 60fps low-latency WebCodecs VideoDecoder (hardware-accelerated)
 * - Real-time ACTION_DOWN / ACTION_MOVE (60Hz) / ACTION_UP touch injection via Agent
 * - Smooth wheel scroll, right-click Back, middle-click Home, UTF-8 Chinese text paste
 * - Automatic portrait <-> landscape rotation for BOTH docked sidebar and floating window
 */

const FRAME_H264_KEY = 1;
const FRAME_H264_DELTA = 2;
const FRAME_PNG = 3;

export class ScreenMirrorClient {
  constructor(opts) {
    this.panel = opts.panel;
    this.stage = opts.stage;
    this.canvas = opts.canvas;
    this.overlay = opts.overlay;
    this.placeholder = opts.placeholder;
    this.statusDot = opts.statusDot;
    this.metaText = opts.metaText;
    this.btnPower = opts.btnPower;
    this.modeSelect = opts.modeSelect;
    this.qualitySelect = opts.qualitySelect;
    this.imeSink = opts.imeSink;
    this.directBadge = opts.directBadge;
    this.textBar = opts.textBar;
    this.textInput = opts.textInput;
    this.btnToggleTextBox = opts.btnToggleTextBox;
    this.chkChatEnter = opts.chkChatEnter;
    this.btnCalibrateSend = opts.btnCalibrateSend;
    this.btnFloat = opts.btnFloat;
    this.btnResize = opts.btnResize;
    this.btnImmersive = opts.btnImmersive;
    this.resizeHandles = opts.resizeHandles;
    this.immersiveBar = opts.immersiveBar;
    this.immStatusDot = opts.immStatusDot;
    this.immMetaText = opts.immMetaText;
    this.btnImmResize = opts.btnImmResize;
    this.btnImmDock = opts.btnImmDock;
    this.btnImmExit = opts.btnImmExit;
    this.btnImmDisconnect = opts.btnImmDisconnect;
    this.subInputDragHandle = opts.subInputDragHandle;
    this.gestureHud = opts.gestureHud;
    this.shutterFlash = opts.shutterFlash;
    this.onToast = opts.onToast || (() => {});
    this.onScreenshot = opts.onScreenshot || null;

    this.ctx = this.canvas.getContext("2d");
    this.octx = this.overlay.getContext("2d");
    this.ws = null;
    this.wsPort = 8766;
    this.isRunning = false;
    this.isLandscape = false;
    this.isImmersive = false;
    this.isResizeMode = false;
    this.liveTouch = false;
    this.foregroundPackage = "";
    this.codec = "avc1.64002a";
    this.decoder = null;
    this.decoderW = 0;
    this.decoderH = 0;
    this.needsKeyFrame = true;
    this.frameCounter = 0;
    this.ripples = [];
    this.dragState = null;
    this._lastMoveSendTs = 0;
    this._overlayDirty = false;
    this._aspectRatio = 540 / 1200;
    this._customStageLong = this._loadCustomLong();
    this._isComposing = false;
    this._calibrating = false;
    this._calibrations = this._loadCalibrations();

    // Right-hold rocker gesture state (all modes):
    // - Right single = Back, Right double = Home, Right hold 500ms (no Left) = Recents
    // - Hold Right + Left single = Screenshot (instant on Right-up or after 260ms)
    // - Hold Right + Left double = Lock / Power (instant)
    this._rDown = false;
    this._rLongTimer = null;
    this._rLongFired = false;
    this._rClickTimer = null;
    this._rClickCount = 0;
    this._rLastPt = { nx: 0.5, ny: 0.5 };
    this._rChordMode = false;
    this._rChordTimer = null;
    this._rChordFired = false;
    this._rLeftClicks = 0;
    this._suppressContextUntil = 0;
    this._gestureHudTimer = null;

    this._bindPointerControl();
    this._bindDirectTyping();
    this._bindFloatingDrag(opts.dragHandle);
    this._bindFloatingDrag(opts.immersiveBar);
    this._bindSubInputDrag(opts.subInputDragHandle);
    this._bindResizeHandles();
    this._bindOverlaySync();
    this._animateOverlay();
  }

  _loadCustomLong() {
    try {
      const v = Number(localStorage.getItem("perfscope_mirror_long") || "0");
      return v >= 260 && v <= 1400 ? v : 0;
    } catch {
      return 0;
    }
  }

  _saveCustomLong(val) {
    this._customStageLong = Math.round(val);
    try {
      localStorage.setItem("perfscope_mirror_long", String(this._customStageLong));
    } catch {}
  }

  _showGestureHud(label) {
    if (!this.gestureHud) return;
    this.gestureHud.textContent = label;
    this.gestureHud.classList.remove("hidden");
    clearTimeout(this._gestureHudTimer);
    this._gestureHudTimer = setTimeout(() => {
      this.gestureHud?.classList.add("hidden");
    }, 680);
  }

  toggleResizeMode(forceVal = null) {
    const next = forceVal !== null ? !!forceVal : !this.isResizeMode;
    if (next && !this.panel.classList.contains("floating")) {
      this.toggleFloating(this.btnFloat);
    }
    this.isResizeMode = next;
    this.panel.classList.toggle("resize-mode", next);
    this.btnResize?.classList.toggle("active", next);
    this.btnImmResize?.classList.toggle("active", next);
    if (next) {
      this.onToast("已进入放缩模式：拖拽浮窗任意边角可等比调整大小，再点 ⤢ 退出", "ok");
    }
  }

  updateQualityPresets(presets, activeKey = null) {
    if (!Array.isArray(presets) || !presets.length || !this.qualitySelect) return;
    const prev = activeKey || this.qualitySelect.value || "med";
    const sig = presets.map((p) => `${p.key}:${p.label}`).join("|");
    if (this.qualitySelect.dataset.sig !== sig) {
      this.qualitySelect.dataset.sig = sig;
      this.qualitySelect.innerHTML = presets
        .map((p) => `<option value="${p.key}">${p.label}</option>`)
        .join("");
    }
    if (presets.some((p) => p.key === prev)) {
      this.qualitySelect.value = prev;
    } else {
      this.qualitySelect.value = "med";
    }
  }

  async disconnectAndClose() {
    if (this.isRunning) {
      await this.stopStream();
    }
    this.isImmersive = false;
    this.isResizeMode = false;
    this.panel.classList.remove("immersive", "resize-mode");
    this.btnImmersive?.classList.remove("active");
    this.btnResize?.classList.remove("active");
    this.btnImmResize?.classList.remove("active");
    this.closePanel();
    this.onToast("已断开投屏连接并关闭窗口", "ok");
  }

  handleDeviceDisconnected(reason = "设备已断开连接") {
    this.isRunning = false;
    this.liveTouch = false;
    this.foregroundPackage = "";
    this._resetDecoder();
    if (this.canvas.width > 0 && this.canvas.height > 0) {
      this.ctx.clearRect(0, 0, this.canvas.width, this.canvas.height);
    }
    if (this.overlay.width > 0 && this.overlay.height > 0) {
      this.octx.clearRect(0, 0, this.overlay.width, this.overlay.height);
    }
    this.dragState = null;
    this.ripples = [];
    clearTimeout(this._rLongTimer);
    clearTimeout(this._rClickTimer);
    clearTimeout(this._rChordTimer);
    this._rDown = false;
    this._rLongFired = false;
    this._rChordMode = false;
    this._rChordFired = false;
    this._rLeftClicks = 0;
    this._rClickCount = 0;

    this.isImmersive = false;
    this.isResizeMode = false;
    this.panel.classList.remove("immersive", "resize-mode");
    this.btnImmersive?.classList.remove("active");
    this.btnResize?.classList.remove("active");
    this.btnImmResize?.classList.remove("active");
    if (this.textBar) {
      this.textBar.classList.add("hidden");
      this.textBar.classList.remove("sub-floating");
      this.textBar.style.left = "";
      this.textBar.style.top = "";
    }
    this.btnToggleTextBox?.classList.remove("active");

    this._updateControlsUi();
    this.metaText.textContent = "已断开";
    if (this.immMetaText) this.immMetaText.textContent = "已断开";
    if (this.placeholder) {
      this.placeholder.classList.remove("hidden");
      this.placeholder.innerHTML = `<div style="font-size:28px;margin-bottom:6px">🔌</div><div>${reason}</div><small class="muted">重新连接设备后点击「▶ 开启」恢复投屏</small>`;
    }
    // Automatically close docked / floating / immersive mirror window on disconnect
    this.closePanel();
  }

  dockFromImmersive() {
    this.isImmersive = false;
    this.isResizeMode = false;
    this.panel.classList.remove("immersive", "resize-mode");
    this.btnImmersive?.classList.remove("active");
    this.btnResize?.classList.remove("active");
    this.btnImmResize?.classList.remove("active");
    if (this.panel.classList.contains("floating")) {
      this.toggleFloating(this.btnFloat);
    }
  }

  triggerShutterFlash() {
    if (!this.shutterFlash) return;
    this.shutterFlash.classList.add("flash");
    requestAnimationFrame(() => {
      requestAnimationFrame(() => {
        this.shutterFlash?.classList.remove("flash");
      });
    });
  }

  async triggerConfiguredScreenshot() {
    this.triggerShutterFlash();
    this._showGestureHud("📷 截屏中...");
    if (this.onScreenshot) {
      await this.onScreenshot();
    }
  }

  toggleImmersiveMode(forceVal = null) {
    const next = forceVal !== null ? !!forceVal : !this.isImmersive;
    if (next && !this.panel.classList.contains("floating")) {
      this.toggleFloating(this.btnFloat);
    }
    this.isImmersive = next;
    this.panel.classList.toggle("immersive", next);
    this.btnImmersive?.classList.toggle("active", next);

    if (next) {
      if (this.textBar) {
        this.textBar.classList.add("hidden");
        this.textBar.classList.remove("sub-floating");
        this.textBar.style.left = "";
        this.textBar.style.top = "";
      }
      this.btnToggleTextBox?.classList.remove("active");
      this.onToast("熟手沉浸模式：右键单/双/长按=三大金刚 · 按住右键+左键单=截屏/双=锁屏 · 中键=打字浮窗", "ok");
    } else {
      if (this.textBar) {
        this.textBar.classList.remove("sub-floating");
        this.textBar.style.left = "";
        this.textBar.style.top = "";
        this.textBar.classList.add("hidden");
      }
      this.btnToggleTextBox?.classList.remove("active");
    }

    if (this.panel.classList.contains("floating")) {
      this._applyFloatingGeometry(this.isLandscape);
    }
    requestAnimationFrame(() => this._syncOverlayRect());
  }

  setForegroundPackage(pkg) {
    if (pkg) this.foregroundPackage = pkg;
  }

  _loadCalibrations() {
    try {
      return JSON.parse(localStorage.getItem("perfscope_send_calibrations") || "{}");
    } catch {
      return {};
    }
  }

  _saveCalibrations() {
    try {
      localStorage.setItem("perfscope_send_calibrations", JSON.stringify(this._calibrations));
    } catch {}
  }

  toggleTextBox() {
    if (!this.textBar) return;
    const willOpen = this.textBar.classList.contains("hidden");
    this.textBar.classList.toggle("hidden", !willOpen);
    this.btnToggleTextBox?.classList.toggle("active", willOpen);
    this.btnImmText?.classList.toggle("active", willOpen);

    if (this.isImmersive) {
      if (willOpen) {
        this.textBar.classList.add("sub-floating");
        this._positionSubInputWindow();
      } else {
        this.textBar.classList.remove("sub-floating");
      }
    } else {
      this.textBar.classList.remove("sub-floating");
      this.textBar.style.left = "";
      this.textBar.style.top = "";
    }

    if (willOpen) {
      this.imeSink?.blur();
      this.textInput?.focus();
    } else if (this.isRunning) {
      this.focusDirectTyping();
    }
    if (this.panel.classList.contains("floating") && !this.isImmersive) {
      this._applyFloatingGeometry(this.isLandscape);
    }
    requestAnimationFrame(() => this._syncOverlayRect());
  }

  _positionSubInputWindow() {
    if (!this.textBar) return;
    const r = this.panel.getBoundingClientRect();
    const vw = window.innerWidth;
    const vh = window.innerHeight;
    const subW = Math.min(340, Math.max(260, Math.round(r.width)));
    const subH = 128;
    this.textBar.style.width = `${subW}px`;

    let left = Math.round(r.left + (r.width - subW) / 2);
    left = Math.max(10, Math.min(vw - subW - 10, left));

    let top = Math.round(r.bottom + 8);
    if (top + subH > vh - 10) {
      // Not enough room below: dock neatly to the left of immersive window, or above it
      if (r.left - subW - 10 >= 10) {
        left = Math.round(r.left - subW - 10);
        top = Math.max(54, Math.min(vh - subH - 10, Math.round(r.bottom - subH)));
      } else {
        top = Math.max(54, Math.round(r.top - subH - 8));
      }
    }
    this.textBar.style.left = `${left}px`;
    this.textBar.style.top = `${top}px`;
  }

  focusDirectTyping() {
    if (!this.imeSink || !this.isRunning) return;
    if (this.textBar && !this.textBar.classList.contains("hidden")) return;
    try {
      this.imeSink.focus({ preventScroll: true });
    } catch {
      this.imeSink.focus();
    }
  }

  toggleCalibration() {
    this._calibrating = !this._calibrating;
    if (this.btnCalibrateSend) {
      this.btnCalibrateSend.classList.toggle("btn-accent-soft", this._calibrating);
      this.btnCalibrateSend.textContent = this._calibrating ? "点击 QQ 发送键..." : "🎯 校准 QQ";
    }
    if (this._calibrating) {
      this.onToast("请在投屏画面上点击一次 QQ 的常驻「发送」按钮完成校准（右键取消）", "ok");
    }
  }

  sendSmartEnter(text = "") {
    const pkg = this.foregroundPackage || "";
    const wechatEnter = this.chkChatEnter ? this.chkChatEnter.checked : false;
    const orientKey = `${pkg}:${this.isLandscape ? "L" : "P"}`;
    const customSend = this._calibrations[orientKey] || null;
    this.sendControl({
      action: "smart_enter",
      text,
      package: pkg,
      wechat_enter: wechatEnter,
      custom_send: customSend,
    });
  }

  setWsPort(port) {
    this.wsPort = port;
  }

  openPanel() {
    this.panel.classList.remove("hidden");
    this._ensureWs();
    this._syncOverlayRect();
  }

  closePanel() {
    this.panel.classList.add("hidden");
    if (this.textBar?.classList.contains("sub-floating")) {
      this.textBar.classList.add("hidden");
      this.textBar.classList.remove("sub-floating");
      this.btnImmText?.classList.remove("active");
    }
  }

  togglePanel() {
    if (this.panel.classList.contains("hidden")) {
      this.openPanel();
    } else {
      this.closePanel();
    }
  }

  toggleFloating(btnFloat) {
    const isFloat = this.panel.classList.toggle("floating");
    const bodyEl = this.stage.parentElement;
    if (!isFloat) {
      this.isImmersive = false;
      this.isResizeMode = false;
      this.panel.classList.remove("immersive", "resize-mode");
      this.btnImmersive?.classList.remove("active");
      this.btnResize?.classList.remove("active");
      this.btnImmResize?.classList.remove("active");
      if (this.textBar) {
        this.textBar.classList.remove("sub-floating");
        this.textBar.style.left = "";
        this.textBar.style.top = "";
      }
      this.panel.style.left = "";
      this.panel.style.top = "";
      this.panel.style.right = "";
      this.panel.style.width = "";
      if (bodyEl) bodyEl.style.height = "";
    } else {
      this._applyFloatingGeometry(this.isLandscape);
    }
    const targetBtn = btnFloat || this.btnFloat;
    if (targetBtn) targetBtn.textContent = isFloat ? "◧ 停靠" : "❐ 浮窗";
    requestAnimationFrame(() => this._syncOverlayRect());
  }

  async startStream() {
    const mode = this.modeSelect.value;
    const quality = this.qualitySelect.value;
    if ((mode === "agent" || mode === "h264") && typeof window.VideoDecoder === "undefined") {
      this.modeSelect.value = "png";
      this.onToast("当前浏览器不支持 WebCodecs，已自动切换 PNG 兼容模式", "err");
    }
    this._ensureWs();
    const res = await fetch("/api/mirror/start", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ mode: this.modeSelect.value, quality }),
    }).then((r) => r.json());
    if (!res.ok) {
      this.onToast(res.error || "启动投屏失败", "err");
      return;
    }
    this.isRunning = true;
    this.liveTouch = !!res.live_touch;
    this._updateControlsUi();
    this.placeholder.classList.add("hidden");
  }

  async stopStream() {
    await fetch("/api/mirror/stop", { method: "POST" });
    this.isRunning = false;
    this.liveTouch = false;
    this._resetDecoder();
    if (this.canvas.width > 0 && this.canvas.height > 0) {
      this.ctx.clearRect(0, 0, this.canvas.width, this.canvas.height);
    }
    this._updateControlsUi();
    this.placeholder.classList.remove("hidden");
    this.placeholder.innerHTML = `<div style="font-size:28px;margin-bottom:6px">📱</div><div>点击上方「▶ 开启」启动实时投屏</div><small class="muted">Agent 60fps 硬编 + 毫秒级跟手触控</small>`;
    this.metaText.textContent = "已停止";
  }

  async toggleStream() {
    if (this.isRunning) await this.stopStream();
    else await this.startStream();
  }

  async restartForOrientation() {
    if (!this.isRunning) {
      await this.startStream();
      return;
    }
    if (this.liveTouch) {
      this.sendControl({ action: "refresh_orientation" });
      this.onToast("已请求手机端立即同步当前屏幕方向", "ok");
    } else {
      await this.startStream();
      this.onToast("已按当前屏幕方向重拉流", "ok");
    }
  }

  sendControl(payload) {
    const msg = { type: "control", landscape: this.isLandscape, ...payload };
    if (this.ws && this.ws.readyState === WebSocket.OPEN) {
      this.ws.send(JSON.stringify(msg));
    } else {
      fetch("/api/mirror/control", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(msg),
      }).catch(() => {});
    }
  }

  syncStatus(meta) {
    if (!meta) return;
    this.isRunning = !!meta.running;
    this.liveTouch = !!meta.live_touch;
    if (Array.isArray(meta.quality_presets) && meta.quality_presets.length) {
      this.updateQualityPresets(meta.quality_presets, meta.quality || null);
    }

    if (meta.width > 0 && meta.height > 0) {
      this._aspectRatio = meta.width / meta.height;
    }
    const isLand = !!meta.landscape || (meta.width > 0 && meta.height > 0 && meta.width > meta.height);
    this._applyOrientationLayout(isLand);

    if (meta.codec && meta.codec !== this.codec) {
      this.codec = meta.codec;
      this._resetDecoder();
    }
    this._updateControlsUi();

    if (this.isRunning) {
      if (meta.screen_on === false) {
        this.placeholder.classList.remove("hidden");
        this.placeholder.innerHTML = `<div style="font-size:28px;margin-bottom:6px">🌙</div><div>手机当前处于息屏状态</div><small class="muted">点击下方「⏻ 电源」即可唤醒屏幕并出画面</small>`;
      } else {
        this.placeholder.classList.add("hidden");
      }
      const tag = meta.engine === "agent_60fps" ? "⚡" : (meta.mode || "h264").toUpperCase();
      const fpsStr = meta.stream_fps ? `· ${Math.round(meta.stream_fps)}fps` : "";
      const txt = `${tag} ${meta.width}×${meta.height} ${fpsStr}`.trim();
      this.metaText.textContent = txt;
      if (this.immMetaText) this.immMetaText.textContent = txt;
    } else {
      this.metaText.textContent = "未启动";
      if (this.immMetaText) this.immMetaText.textContent = "未启动";
    }
  }

  _updateControlsUi() {
    this.statusDot.classList.toggle("live", this.isRunning);
    this.immStatusDot?.classList.toggle("live", this.isRunning);
    this.btnPower.textContent = this.isRunning ? "■ 停止" : "▶ 开启";
    this.btnPower.className = this.isRunning ? "btn btn-danger btn-xs" : "btn btn-primary btn-xs";
  }

  _applyOrientationLayout(isLand) {
    const changed = isLand !== this.isLandscape;
    this.isLandscape = isLand;
    this.panel.classList.toggle("landscape-dock", isLand);

    if (this.panel.classList.contains("floating")) {
      this._applyFloatingGeometry(isLand);
    }
    if (changed) {
      requestAnimationFrame(() => this._syncOverlayRect());
    }
  }

  _getChromeMetrics() {
    if (this.isImmersive) {
      return { chromeW: 2, chromeH: 24, minPanelW: 190 };
    }
    const textOpen = this.textBar && !this.textBar.classList.contains("hidden") && !this.textBar.classList.contains("sub-floating");
    return {
      chromeW: 58, // 28px side-keys + 6px gap + 20px padding + borders
      chromeH: textOpen ? 285 : 175,
      minPanelW: 368,
    };
  }

  _getEffectiveAspect(isLand) {
    const raw = this._aspectRatio > 0 ? this._aspectRatio : 540 / 1200;
    if (isLand) {
      return Math.max(1.35, Math.min(2.5, raw > 1 ? raw : 1 / Math.max(0.4, raw)));
    }
    return Math.max(0.4, Math.min(0.75, raw < 1 ? raw : 1 / Math.max(1.35, raw)));
  }

  _applyFloatingGeometry(isLand) {
    const vw = window.innerWidth;
    const vh = window.innerHeight;
    const { chromeW, chromeH, minPanelW } = this._getChromeMetrics();
    const aspect = this._getEffectiveAspect(isLand);
    const bodyEl = this.stage.parentElement;

    const maxAvailW = Math.max(220, vw - chromeW - 24);
    const maxAvailH = Math.max(200, vh - chromeH - 24);

    let stageW, stageH;
    if (isLand) {
      const targetLong = this._customStageLong > 0 ? this._customStageLong : Math.min(720, maxAvailW);
      stageW = Math.max(320, Math.min(maxAvailW, targetLong));
      stageH = Math.round(stageW / aspect);
      if (stageH > maxAvailH) {
        stageH = maxAvailH;
        stageW = Math.round(stageH * aspect);
      }
    } else {
      const targetLong = this._customStageLong > 0 ? this._customStageLong : Math.min(540, maxAvailH);
      stageH = Math.max(260, Math.min(maxAvailH, targetLong));
      stageW = Math.round(stageH * aspect);
      if (stageW > maxAvailW) {
        stageW = maxAvailW;
        stageH = Math.round(stageW / aspect);
      }
    }

    const panelW = Math.max(minPanelW, stageW + chromeW);
    this.panel.style.width = `${panelW}px`;
    if (bodyEl) bodyEl.style.height = `${stageH}px`;

    // Clamp floating window inside viewport so rotation never clips off-screen
    requestAnimationFrame(() => {
      const r = this.panel.getBoundingClientRect();
      if (r.right > vw - 8) {
        this.panel.style.right = "auto";
        this.panel.style.left = `${Math.max(8, vw - r.width - 10)}px`;
      }
      if (r.bottom > vh - 8) {
        this.panel.style.top = `${Math.max(10, vh - r.height - 10)}px`;
      }
      this._syncOverlayRect();
    });
  }

  _ensureWs() {
    if (this.ws && (this.ws.readyState === WebSocket.OPEN || this.ws.readyState === WebSocket.CONNECTING)) {
      return;
    }
    const proto = location.protocol === "https:" ? "wss" : "ws";
    const url = `${proto}://${location.hostname}:${this.wsPort}/ws/screen`;
    const ws = new WebSocket(url);
    ws.binaryType = "arraybuffer";
    ws.onmessage = (ev) => {
      if (typeof ev.data === "string") {
        try {
          const msg = JSON.parse(ev.data);
          if (msg.type === "mirror_meta") this.syncStatus(msg);
          else if (msg.type === "mirror_disconnected") this.handleDeviceDisconnected(msg.reason || "设备已断开连接");
          else if (msg.type === "mirror_error") this.onToast(`投屏提示: ${msg.error}`, "err");
          else if (msg.type === "control_ack" && (msg.via === "chat_send_auto" || msg.via === "chat_send_calibrated")) {
            if (typeof msg.nx === "number" && typeof msg.ny === "number") {
              this._pushRipple(msg.nx, msg.ny, "#34d399");
            }
          }
        } catch {}
      } else {
        this._handleBinaryFrame(ev.data);
      }
    };
    ws.onclose = () => {
      if (this.ws === ws) this.ws = null;
      if (!this.panel.classList.contains("hidden")) {
        setTimeout(() => this._ensureWs(), 1500);
      }
    };
    this.ws = ws;
  }

  _resetDecoder() {
    if (this.decoder) {
      try {
        this.decoder.close();
      } catch {}
      this.decoder = null;
    }
    this.decoderW = 0;
    this.decoderH = 0;
    this.needsKeyFrame = true;
  }

  async _ensureDecoder(width, height) {
    if (
      this.decoder &&
      this.decoder.state === "configured" &&
      this.decoderW === width &&
      this.decoderH === height
    ) {
      return true;
    }
    if (typeof window.VideoDecoder === "undefined") return false;

    const candidates = [this.codec, "avc1.64002a", "avc1.640028", "avc1.42e02a", "avc1.42e028"];
    let chosenCodec = null;
    for (const c of candidates) {
      if (!c) continue;
      try {
        const sup = await VideoDecoder.isConfigSupported({
          codec: c,
          codedWidth: width,
          codedHeight: height,
          hardwareAcceleration: "prefer-hardware",
          optimizeForLatency: true,
        });
        if (sup && sup.supported) {
          chosenCodec = c;
          break;
        }
      } catch {}
    }
    if (!chosenCodec) {
      this.onToast("浏览器不支持当前 H.264 硬件解码，请切换到 PNG 兼容模式", "err");
      return false;
    }

    this._resetDecoder();
    this.decoderW = width;
    this.decoderH = height;
    this.decoder = new VideoDecoder({
      output: (frame) => {
        try {
          const fw = frame.displayWidth || frame.codedWidth;
          const fh = frame.displayHeight || frame.codedHeight;
          this._resizeCanvas(fw, fh);
          this.ctx.drawImage(frame, 0, 0, fw, fh);
          this.placeholder.classList.add("hidden");
        } finally {
          frame.close();
        }
      },
      error: (err) => {
        console.warn("WebCodecs VideoDecoder error:", err);
        this._resetDecoder();
      },
    });
    this.decoder.configure({
      codec: chosenCodec,
      codedWidth: width,
      codedHeight: height,
      hardwareAcceleration: "prefer-hardware",
      optimizeForLatency: true,
    });
    return true;
  }

  _resizeCanvas(w, h) {
    if (this.canvas.width !== w || this.canvas.height !== h) {
      this.canvas.width = w;
      this.canvas.height = h;
      this.overlay.width = w;
      this.overlay.height = h;
      this._aspectRatio = w / Math.max(1, h);
      const isLand = w > h;
      if (isLand !== this.isLandscape) {
        this._applyOrientationLayout(isLand);
      }
      requestAnimationFrame(() => this._syncOverlayRect());
    } else {
      this._syncOverlayRect();
    }
  }

  _syncOverlayRect() {
    const cw = this.canvas.clientWidth;
    const ch = this.canvas.clientHeight;
    if (cw > 0 && ch > 0) {
      this.overlay.style.width = `${cw}px`;
      this.overlay.style.height = `${ch}px`;
    }
  }

  _bindOverlaySync() {
    if (typeof ResizeObserver !== "undefined") {
      const ro = new ResizeObserver(() => this._syncOverlayRect());
      ro.observe(this.canvas);
      ro.observe(this.stage);
    }
    window.addEventListener("resize", () => {
      if (this.panel.classList.contains("floating")) {
        this._applyFloatingGeometry(this.isLandscape);
      } else {
        this._syncOverlayRect();
      }
    });
  }

  async _handleBinaryFrame(buf) {
    if (buf.byteLength < 14) return;
    const view = new DataView(buf);
    const kind = view.getUint8(0);
    const flags = view.getUint8(1);
    const width = view.getUint16(2, false);
    const height = view.getUint16(4, false);
    const payload = new Uint8Array(buf, 14);

    const isLand = (flags & 1) === 1 || (width > 0 && height > 0 && width > height);
    if (width > 0 && height > 0) this._aspectRatio = width / height;
    if (isLand !== this.isLandscape) {
      this._applyOrientationLayout(isLand);
    }

    if (kind === FRAME_PNG) {
      try {
        const blob = new Blob([payload], { type: "image/png" });
        const bmp = await createImageBitmap(blob);
        this._resizeCanvas(bmp.width, bmp.height);
        this.ctx.drawImage(bmp, 0, 0);
        bmp.close();
        this.placeholder.classList.add("hidden");
      } catch {}
      return;
    }

    if (kind === FRAME_H264_KEY || kind === FRAME_H264_DELTA) {
      const targetW = width || 544;
      const targetH = height || 1200;
      // On resolution / orientation change, wait for fresh keyframe
      if (this.decoderW > 0 && (targetW !== this.decoderW || targetH !== this.decoderH)) {
        this._resetDecoder();
      }
      if (kind === FRAME_H264_DELTA && this.needsKeyFrame) return;
      const ok = await this._ensureDecoder(targetW, targetH);
      if (!ok || !this.decoder || this.decoder.state !== "configured") return;
      if (kind === FRAME_H264_KEY) this.needsKeyFrame = false;

      // NEVER drop individual P-frames while continuing to decode subsequent P-frames
      // (causes broken reference chains -> solid green YUV corruption!).
      // Only on severe decoder stall (>12 queued frames), flush and request an instant IDR keyframe.
      if (kind === FRAME_H264_DELTA && this.decoder.decodeQueueSize > 12) {
        this.needsKeyFrame = true;
        this.sendControl({ action: "request_keyframe" });
        return;
      }

      try {
        const chunk = new EncodedVideoChunk({
          type: kind === FRAME_H264_KEY ? "key" : "delta",
          timestamp: (++this.frameCounter) * 16667,
          data: payload,
        });
        this.decoder.decode(chunk);
      } catch (err) {
        console.warn("Decode chunk failed:", err);
        this._resetDecoder();
      }
    }
  }

  _eventToNorm(e) {
    const rect = this.overlay.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return null;
    const nx = Math.max(0, Math.min(1, (e.clientX - rect.left) / rect.width));
    const ny = Math.max(0, Math.min(1, (e.clientY - rect.top) / rect.height));
    return { nx, ny };
  }

  _bindPointerControl() {
    const RIGHT_LONG_MS = 500;
    const RIGHT_DBL_MS = 220;
    const ROCKER_DBL_MS = 260;

    const resetRightTimers = () => {
      clearTimeout(this._rLongTimer);
      clearTimeout(this._rChordTimer);
      this._rLongTimer = null;
      this._rChordTimer = null;
    };

    const fireRockerScreenshot = (pt) => {
      if (this._rChordFired) return;
      this._rChordFired = true;
      clearTimeout(this._rChordTimer);
      this._rChordTimer = null;
      const p = pt || this._rLastPt || { nx: 0.5, ny: 0.5 };
      this._pushRipple(p.nx, p.ny, "#38bdf8");
      this.triggerConfiguredScreenshot();
    };

    const fireRockerPower = (pt) => {
      if (this._rChordFired) return;
      this._rChordFired = true;
      clearTimeout(this._rChordTimer);
      this._rChordTimer = null;
      const p = pt || this._rLastPt || { nx: 0.5, ny: 0.5 };
      this.sendControl({ action: "key", key: "power" });
      this._pushRipple(p.nx, p.ny, "#fb7185");
      this._showGestureHud("⏻ 锁屏 / 电源");
    };

    const startLeftTouch = (pt, pointerId = null) => {
      // One-click Send button calibration capture
      if (this._calibrating) {
        const pkg = this.foregroundPackage || "default";
        const key = `${pkg}:${this.isLandscape ? "L" : "P"}`;
        this._calibrations[key] = { x: Number(pt.nx.toFixed(4)), y: Number(pt.ny.toFixed(4)) };
        this._saveCalibrations();
        this._pushRipple(pt.nx, pt.ny, "#34d399");
        this.toggleCalibration();
        this.onToast(`已记住 ${pkg} 的发送键位置 (${Math.round(pt.nx * 100)}%, ${Math.round(pt.ny * 100)}%)`, "ok");
        return;
      }

      // Focus invisible IME catcher so user can immediately type into phone chat box without expanding textarea
      this.focusDirectTyping();

      if (pointerId !== null) {
        try {
          this.overlay.setPointerCapture(pointerId);
        } catch {}
      }
      this.dragState = {
        x1: pt.nx,
        y1: pt.ny,
        x2: pt.nx,
        y2: pt.ny,
        t0: performance.now(),
        sentLiveDown: this.liveTouch,
      };
      this._lastMoveSendTs = performance.now();

      if (this.liveTouch) {
        // Real-time <10ms touch down injection!
        this.sendControl({ action: "touch_down", x: pt.nx, y: pt.ny });
        this._pushRipple(pt.nx, pt.ny, "#22d3ee");
      }
    };

    const moveLeftTouch = (pt) => {
      if (!this.dragState || !pt) return;
      this.dragState.x2 = pt.nx;
      this.dragState.y2 = pt.ny;

      if (this.dragState.sentLiveDown) {
        const now = performance.now();
        if (now - this._lastMoveSendTs >= 14) {
          this._lastMoveSendTs = now;
          this.sendControl({ action: "touch_move", x: pt.nx, y: pt.ny });
        }
      }
    };

    const endLeftTouch = (pt) => {
      if (!this.dragState) return;
      const ds = this.dragState;
      this.dragState = null;
      const endPt = pt || { nx: ds.x2, ny: ds.y2 };

      if (ds.sentLiveDown) {
        this.sendControl({ action: "touch_up", x: endPt.nx, y: endPt.ny });
        return;
      }

      // Fallback shell `input` mode
      const dt = Math.round(performance.now() - ds.t0);
      const dist = Math.hypot(endPt.nx - ds.x1, endPt.ny - ds.y1);
      if (dist < 0.025) {
        if (dt >= 450) {
          this.sendControl({ action: "long_press", x: ds.x1, y: ds.y1, duration_ms: Math.min(2000, dt) });
          this._pushRipple(ds.x1, ds.y1, "#a78bfa");
        } else {
          this.sendControl({ action: "tap", x: ds.x1, y: ds.y1 });
          this._pushRipple(ds.x1, ds.y1, "#22d3ee");
        }
      } else {
        this.sendControl({
          action: "swipe",
          x1: ds.x1,
          y1: ds.y1,
          x2: endPt.nx,
          y2: endPt.ny,
          duration_ms: Math.max(80, Math.min(1200, dt)),
        });
        this._pushRipple(endPt.nx, endPt.ny, "#34d399");
      }
    };

    this.overlay.addEventListener("contextmenu", (e) => {
      e.preventDefault();
    });
    window.addEventListener("contextmenu", (e) => {
      if (this._rDown || performance.now() < this._suppressContextUntil) {
        e.preventDefault();
      }
    });
    this.overlay.addEventListener("auxclick", (e) => {
      if (e.button === 1 || e.button === 2) e.preventDefault();
    });

    // Mouse buttons use mousedown/mousemove/mouseup because W3C Pointer Events suppress
    // pointerdown/pointerup for chorded mouse button presses (firing pointermove instead).
    this.overlay.addEventListener("mousedown", (e) => {
      // Middle-click: in Immersive Mode toggles secondary floating input box; in standard mode -> Home
      if (e.button === 1) {
        e.preventDefault();
        if (this.isImmersive) {
          this.toggleTextBox();
          this._showGestureHud(this.textBar?.classList.contains("hidden") ? "⌨ 收起输入" : "⌨ 快捷输入");
        } else if (this.isRunning) {
          this.sendControl({ action: "key", key: "home" });
          this._showGestureHud("○ 桌面");
        }
        return;
      }

      if (!this.isRunning) return;
      const pt = this._eventToNorm(e) || { nx: 0.5, ny: 0.5 };

      // Right mouse button down -> begin Right-hold modifier / rocker window (500ms)
      if (e.button === 2) {
        e.preventDefault();
        if (this._calibrating) {
          this.toggleCalibration();
          return;
        }
        // Do not disturb an active left touch drag
        if (this.dragState) return;

        // Pause pending single-click Back timer in case this is a double-click, hold, or rocker chord
        clearTimeout(this._rClickTimer);
        this._rClickTimer = null;

        this._rLastPt = pt;
        this._rDown = true;
        this._rLongFired = false;
        this._rChordMode = false;
        this._rChordFired = false;
        this._rLeftClicks = 0;
        resetRightTimers();

        this._rLongTimer = setTimeout(() => {
          if (!this._rDown || this._rChordMode) return;
          this._rLongFired = true;
          this._rClickCount = 0;
          this.sendControl({ action: "key", key: "recents" });
          this._pushRipple(this._rLastPt.nx, this._rLastPt.ny, "#a78bfa");
          this._showGestureHud("▢ 多任务");
        }, RIGHT_LONG_MS);
        return;
      }

      if (e.button !== 0) return;

      // Right button is held down -> Rocker Gesture (intercepted locally, ZERO touch sent to Android!)
      if (this._rDown) {
        e.preventDefault();
        if (this._rLongFired || this._rChordFired) return;

        clearTimeout(this._rLongTimer);
        this._rLongTimer = null;
        clearTimeout(this._rClickTimer);
        this._rClickTimer = null;
        this._rClickCount = 0;

        this._rChordMode = true;
        this._rLeftClicks += 1;
        this._rLastPt = pt;

        if (this._rLeftClicks === 1) {
          // Wait briefly for possible 2nd Left click (Lock); releasing Right early triggers Screenshot immediately
          clearTimeout(this._rChordTimer);
          this._rChordTimer = setTimeout(() => {
            if (!this._rChordMode || this._rChordFired) return;
            fireRockerScreenshot(this._rLastPt);
          }, ROCKER_DBL_MS);
        } else {
          // 2nd Left click while holding Right -> Instant Power / Lock!
          fireRockerPower(pt);
        }
        return;
      }

      // Normal Left touch down
      e.preventDefault();
      startLeftTouch(pt, null);
    });

    window.addEventListener("mousemove", (e) => {
      if (!this.dragState) return;
      const pt = this._eventToNorm(e);
      if (pt) moveLeftTouch(pt);
    });

    const handleRightUp = (e) => {
      if (!this._rDown) return;
      this._rDown = false;
      this._suppressContextUntil = performance.now() + 80;
      clearTimeout(this._rLongTimer);
      this._rLongTimer = null;

      // Case 1: Right + Left rocker chord
      if (this._rChordMode) {
        clearTimeout(this._rChordTimer);
        this._rChordTimer = null;
        if (!this._rChordFired && this._rLeftClicks === 1) {
          const pt = this._eventToNorm(e) || this._rLastPt;
          fireRockerScreenshot(pt);
        }
        this._rChordMode = false;
        this._rChordFired = false;
        this._rLeftClicks = 0;
        this._rClickCount = 0;
        return;
      }

      // Case 2: Long-hold already fired Recents
      if (this._rLongFired) {
        this._rLongFired = false;
        this._rClickCount = 0;
        return;
      }

      // Case 3: Clean short Right click -> single=Back (220ms), double=Home
      const pt = this._eventToNorm(e) || this._rLastPt;
      this._rClickCount += 1;
      if (this._rClickCount === 1) {
        clearTimeout(this._rClickTimer);
        this._rClickTimer = setTimeout(() => {
          this._rClickCount = 0;
          this.sendControl({ action: "key", key: "back" });
          this._pushRipple(pt.nx, pt.ny, "#f59e0b");
          this._showGestureHud("◁ 返回");
        }, RIGHT_DBL_MS);
      } else {
        clearTimeout(this._rClickTimer);
        this._rClickTimer = null;
        this._rClickCount = 0;
        this.sendControl({ action: "key", key: "home" });
        this._pushRipple(pt.nx, pt.ny, "#34d399");
        this._showGestureHud("○ 桌面");
      }
    };

    window.addEventListener("mouseup", (e) => {
      if (e.button === 2 && this._rDown) {
        handleRightUp(e);
        return;
      }
      if (e.button === 0 && this.dragState) {
        endLeftTouch(this._eventToNorm(e));
      }
    });

    window.addEventListener("blur", () => {
      resetRightTimers();
      clearTimeout(this._rClickTimer);
      this._rClickTimer = null;
      this._rDown = false;
      this._rLongFired = false;
      this._rChordMode = false;
      this._rChordFired = false;
      this._rLeftClicks = 0;
      this._rClickCount = 0;
      if (this.dragState) {
        endLeftTouch(null);
      }
    });

    // Non-mouse touch/pen fallback via Pointer Events
    this.overlay.addEventListener("pointerdown", (e) => {
      if (e.pointerType === "mouse" || !this.isRunning) return;
      e.preventDefault();
      const pt = this._eventToNorm(e) || { nx: 0.5, ny: 0.5 };
      startLeftTouch(pt, e.pointerId);
    });

    this.overlay.addEventListener("pointermove", (e) => {
      if (e.pointerType === "mouse" || !this.dragState) return;
      const pt = this._eventToNorm(e);
      if (pt) moveLeftTouch(pt);
    });

    const finishTouchPointer = (e) => {
      if (e.pointerType === "mouse" || !this.dragState) return;
      endLeftTouch(this._eventToNorm(e));
    };

    this.overlay.addEventListener("pointerup", finishTouchPointer);
    this.overlay.addEventListener("pointercancel", finishTouchPointer);

    this.overlay.addEventListener(
      "wheel",
      (e) => {
        if (!this.isRunning) return;
        e.preventDefault();
        const pt = this._eventToNorm(e) || { nx: 0.5, ny: 0.5 };
        if (this.liveTouch) {
          // Smooth native AXIS_VSCROLL injection (<1ms)
          const dy = e.deltaY > 0 ? -2.2 : 2.2;
          this.sendControl({ action: "scroll", x: pt.nx, y: pt.ny, dy });
        } else {
          const dy = e.deltaY > 0 ? -0.24 : 0.24;
          const y2 = Math.max(0.05, Math.min(0.95, pt.ny + dy));
          this.sendControl({
            action: "swipe",
            x1: pt.nx,
            y1: pt.ny,
            x2: pt.nx,
            y2,
            duration_ms: 150,
          });
        }
      },
      { passive: false }
    );
  }

  _bindDirectTyping() {
    if (!this.imeSink) return;

    this.imeSink.addEventListener("focus", () => {
      if (this.isRunning) this.directBadge?.classList.remove("hidden");
    });
    this.imeSink.addEventListener("blur", () => {
      this.directBadge?.classList.add("hidden");
    });

    this.imeSink.addEventListener("compositionstart", () => {
      this._isComposing = true;
    });

    this.imeSink.addEventListener("compositionend", (e) => {
      this._isComposing = false;
      const committed = (e.data || this.imeSink.value || "").replace(/\r\n/g, "\n");
      this.imeSink.value = "";
      if (committed && this.isRunning) {
        this.sendControl({ action: "text", text: committed });
      }
    });

    this.imeSink.addEventListener("input", () => {
      if (this._isComposing) return;
      const v = this.imeSink.value;
      if (!v) return;
      this.imeSink.value = "";
      if (this.isRunning) {
        this.sendControl({ action: "text", text: v });
      }
    });

    this.imeSink.addEventListener("paste", (e) => {
      e.preventDefault();
      const text = e.clipboardData?.getData("text");
      if (text && this.isRunning) {
        this.sendControl({ action: "text", text });
      }
    });

    this.imeSink.addEventListener("keydown", (e) => {
      if (!this.isRunning) return;
      if (e.isComposing || this._isComposing || e.keyCode === 229) return;

      if (e.key === "Enter") {
        e.preventDefault();
        if (e.shiftKey) {
          // Shift+Enter inserts newline; in WeChat native Enter-to-send mode, paste '\n' so it won't trigger Send
          if (this.foregroundPackage === "com.tencent.mm" && this.chkChatEnter?.checked) {
            this.sendControl({ action: "text", text: "\n" });
          } else {
            this.sendControl({ action: "key", key: "enter" });
          }
        } else {
          // QQ always clicks permanent Send; WeChat sends natively only when wechat_enter toggle is ON
          this.sendSmartEnter("");
        }
        return;
      }
      if (e.key === "Backspace") {
        e.preventDefault();
        this.sendControl({ action: "key", key: "backspace" });
        return;
      }
      if (e.key === "Escape") {
        e.preventDefault();
        this.sendControl({ action: "key", key: "back" });
        return;
      }
      if (e.key === "Tab") {
        e.preventDefault();
        this.sendControl({ action: "key", key: "tab" });
        return;
      }
      const arrowMap = {
        ArrowUp: "dpad_up",
        ArrowDown: "dpad_down",
        ArrowLeft: "dpad_left",
        ArrowRight: "dpad_right",
      };
      if (arrowMap[e.key]) {
        e.preventDefault();
        this.sendControl({ action: "key", key: arrowMap[e.key] });
      }
    });
  }

  _pushRipple(nx, ny, color) {
    this.ripples.push({ nx, ny, color, born: performance.now() });
  }

  _animateOverlay() {
    const draw = () => {
      const hasWork = this.dragState || this.ripples.length > 0;
      const w = this.overlay.width;
      const h = this.overlay.height;
      if (w > 0 && h > 0 && (hasWork || this._overlayDirty)) {
        this.octx.clearRect(0, 0, w, h);
        this._overlayDirty = false;
        const now = performance.now();

        if (this.dragState) {
          this._overlayDirty = true;
          const { x1, y1, x2, y2, sentLiveDown } = this.dragState;
          if (sentLiveDown) {
            // Live finger dot at current cursor
            this.octx.fillStyle = "rgba(34, 211, 238, 0.35)";
            this.octx.strokeStyle = "#22d3ee";
            this.octx.lineWidth = Math.max(2, w * 0.005);
            this.octx.beginPath();
            this.octx.arc(x2 * w, y2 * h, Math.max(10, Math.min(w, h) * 0.028), 0, Math.PI * 2);
            this.octx.fill();
            this.octx.stroke();
          } else {
            this.octx.strokeStyle = "#34d399";
            this.octx.lineWidth = Math.max(2, w * 0.006);
            this.octx.beginPath();
            this.octx.moveTo(x1 * w, y1 * h);
            this.octx.lineTo(x2 * w, y2 * h);
            this.octx.stroke();
          }
        }

        this.ripples = this.ripples.filter((rp) => now - rp.born < 360);
        if (this.ripples.length > 0) this._overlayDirty = true;
        for (const rp of this.ripples) {
          const p = (now - rp.born) / 360;
          this.octx.save();
          this.octx.globalAlpha = 1 - p;
          this.octx.strokeStyle = rp.color;
          this.octx.lineWidth = Math.max(2, Math.min(w, h) * 0.006);
          this.octx.beginPath();
          this.octx.arc(rp.nx * w, rp.ny * h, 7 + p * Math.max(20, Math.min(w, h) * 0.055), 0, Math.PI * 2);
          this.octx.stroke();
          this.octx.restore();
        }
      }
      requestAnimationFrame(draw);
    };
    requestAnimationFrame(draw);
  }

  _bindFloatingDrag(handle) {
    if (!handle) return;
    let dragging = false;
    let ox = 0, oy = 0;
    handle.addEventListener("mousedown", (e) => {
      if (!this.panel.classList.contains("floating")) return;
      if (e.target.closest("button")) return;
      dragging = true;
      const r = this.panel.getBoundingClientRect();
      ox = e.clientX - r.left;
      oy = e.clientY - r.top;
    });
    window.addEventListener("mousemove", (e) => {
      if (!dragging) return;
      const r = this.panel.getBoundingClientRect();
      this.panel.style.right = "auto";
      this.panel.style.left = `${Math.max(6, Math.min(window.innerWidth - Math.min(r.width, 180), e.clientX - ox))}px`;
      this.panel.style.top = `${Math.max(8, Math.min(window.innerHeight - 60, e.clientY - oy))}px`;
    });
    window.addEventListener("mouseup", () => {
      dragging = false;
    });
  }

  _bindSubInputDrag(handle) {
    if (!handle || !this.textBar) return;
    let dragging = false;
    let ox = 0, oy = 0;
    handle.addEventListener("mousedown", (e) => {
      if (!this.textBar.classList.contains("sub-floating")) return;
      if (e.target.closest("button")) return;
      dragging = true;
      const r = this.textBar.getBoundingClientRect();
      ox = e.clientX - r.left;
      oy = e.clientY - r.top;
    });
    window.addEventListener("mousemove", (e) => {
      if (!dragging) return;
      const r = this.textBar.getBoundingClientRect();
      this.textBar.style.left = `${Math.max(8, Math.min(window.innerWidth - r.width - 8, e.clientX - ox))}px`;
      this.textBar.style.top = `${Math.max(8, Math.min(window.innerHeight - r.height - 8, e.clientY - oy))}px`;
    });
    window.addEventListener("mouseup", () => {
      dragging = false;
    });
  }

  _bindResizeHandles() {
    if (!this.resizeHandles) return;
    let state = null;
    const bodyEl = this.stage.parentElement;

    this.resizeHandles.addEventListener("mousedown", (e) => {
      const el = e.target.closest(".rh");
      if (!el || !this.panel.classList.contains("floating")) return;
      e.preventDefault();
      e.stopPropagation();
      const pr = this.panel.getBoundingClientRect();
      const br = bodyEl ? bodyEl.getBoundingClientRect() : this.stage.getBoundingClientRect();
      const { chromeW, chromeH, minPanelW } = this._getChromeMetrics();
      const aspect = this._getEffectiveAspect(this.isLandscape);
      state = {
        dir: el.dataset.dir || "se",
        sx: e.clientX,
        sy: e.clientY,
        left: pr.left,
        top: pr.top,
        right: pr.right,
        bottom: pr.bottom,
        stageW: br.width - (this.isImmersive ? 0 : 34),
        stageH: br.height,
        chromeW,
        chromeH,
        minPanelW,
        aspect,
      };
      this.panel.classList.add("resizing");
    });

    window.addEventListener("mousemove", (e) => {
      if (!state) return;
      const dx = e.clientX - state.sx;
      const dy = e.clientY - state.sy;
      const d = state.dir;
      const vw = window.innerWidth;
      const vh = window.innerHeight;
      const maxStageW = Math.max(220, vw - state.chromeW - 18);
      const maxStageH = Math.max(200, vh - state.chromeH - 18);

      let newStageW = state.stageW;
      let newStageH = state.stageH;

      const hasH = d.includes("e") || d.includes("w");
      const hasV = d.includes("n") || d.includes("s");
      const dW = d.includes("e") ? dx : d.includes("w") ? -dx : 0;
      const dH = d.includes("s") ? dy : d.includes("n") ? -dy : 0;

      if (hasH && !hasV) {
        newStageW = state.stageW + dW;
        newStageH = newStageW / state.aspect;
      } else if (hasV && !hasH) {
        newStageH = state.stageH + dH;
        newStageW = newStageH * state.aspect;
      } else {
        // Corner drag: follow dominant axis while locking phone aspect ratio
        if (Math.abs(dW) >= Math.abs(dH * state.aspect)) {
          newStageW = state.stageW + dW;
          newStageH = newStageW / state.aspect;
        } else {
          newStageH = state.stageH + dH;
          newStageW = newStageH * state.aspect;
        }
      }

      // Clamp preserving exact aspect ratio
      const minStageH = this.isLandscape ? 160 : 240;
      const minStageW = this.isLandscape ? 280 : 150;
      if (newStageH < minStageH) {
        newStageH = minStageH;
        newStageW = newStageH * state.aspect;
      }
      if (newStageW < minStageW) {
        newStageW = minStageW;
        newStageH = newStageW / state.aspect;
      }
      if (newStageW > maxStageW) {
        newStageW = maxStageW;
        newStageH = newStageW / state.aspect;
      }
      if (newStageH > maxStageH) {
        newStageH = maxStageH;
        newStageW = newStageH * state.aspect;
      }

      const newPanelW = Math.max(state.minPanelW, Math.round(newStageW + state.chromeW));
      const newBodyH = Math.round(newStageH);
      const estPanelH = newBodyH + (state.bottom - state.top - state.stageH);

      this.panel.style.right = "auto";
      this.panel.style.width = `${newPanelW}px`;
      if (bodyEl) bodyEl.style.height = `${newBodyH}px`;

      if (d.includes("w")) {
        this.panel.style.left = `${Math.max(6, Math.round(state.right - newPanelW))}px`;
      } else {
        this.panel.style.left = `${Math.max(6, Math.min(vw - newPanelW - 6, Math.round(state.left)))}px`;
      }
      if (d.includes("n")) {
        this.panel.style.top = `${Math.max(8, Math.round(state.bottom - estPanelH))}px`;
      } else {
        this.panel.style.top = `${Math.max(8, Math.round(state.top))}px`;
      }

      this._saveCustomLong(Math.max(newStageW, newStageH));
      this._syncOverlayRect();
    });

    window.addEventListener("mouseup", () => {
      if (!state) return;
      state = null;
      this.panel.classList.remove("resizing");
      this._syncOverlayRect();
    });

    window.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && this.isResizeMode) {
        this.toggleResizeMode(false);
      }
    });
  }
}
