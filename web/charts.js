/**
 * PerfScope High-DPI Interactive Canvas Charts
 * - Synchronized crosshair across chart groups
 * - Click-and-drag time range selection for local KPI computation
 * - Dual Y-axis support, reference lines, Jank spikes, and Marker pins
 * - DayNight theme-aware rendering
 */

function getChartPalette() {
  const isLight = document.documentElement.getAttribute("data-theme") === "light";
  return isLight
    ? {
        bg: "#ffffff",
        grid: "#e2e8f0",
        axisText: "#64748b",
        crosshair: "rgba(2, 132, 199, 0.55)",
        selectFill: "rgba(37, 99, 235, 0.14)",
        selectStroke: "rgba(37, 99, 235, 0.55)",
        tooltipBg: "rgba(15, 23, 42, 0.92)",
        tooltipText: "#f8fafc",
        markerLine: "rgba(217, 119, 6, 0.8)",
        markerText: "#b45309",
      }
    : {
        bg: "#111827",
        grid: "#1f2b3d",
        axisText: "#94a3b8",
        crosshair: "rgba(56, 189, 248, 0.55)",
        selectFill: "rgba(56, 189, 248, 0.16)",
        selectStroke: "rgba(56, 189, 248, 0.6)",
        tooltipBg: "rgba(9, 14, 26, 0.94)",
        tooltipText: "#e5edf8",
        markerLine: "rgba(245, 158, 11, 0.8)",
        markerText: "#fbbf24",
      };
}

function setupCanvas(canvas) {
  // Capture initial logical CSS height once so HiDPI backing-store scaling
  // never mutates layout height or causes exponential canvas growth.
  if (!canvas.dataset.cssHeight) {
    const initH = parseInt(canvas.getAttribute("height") || "190", 10) || 190;
    canvas.dataset.cssHeight = String(initH);
    canvas.style.height = `${initH}px`;
  }
  const rect = canvas.getBoundingClientRect();
  const dpr = Math.min(3, Math.max(1, window.devicePixelRatio || 1));
  const w = Math.max(200, Math.floor(rect.width));
  const h = Math.max(120, parseInt(canvas.dataset.cssHeight, 10) || 190);
  const targetW = Math.floor(w * dpr);
  const targetH = Math.floor(h * dpr);
  if (canvas.width !== targetW || canvas.height !== targetH) {
    canvas.width = targetW;
    canvas.height = targetH;
  }
  const ctx = canvas.getContext("2d");
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  return { ctx, w, h };
}

export class ChartSyncGroup {
  constructor(onRangeChange = null) {
    this.charts = new Set();
    this.hoverX = null;
    this.selStartX = null;
    this.selEndX = null;
    this.onRangeChange = onRangeChange;
  }

  register(chart) {
    this.charts.add(chart);
  }

  setHover(xVal) {
    this.hoverX = xVal;
    for (const c of this.charts) c.render();
  }

  setSelection(x1, x2, emit = true) {
    if (x1 == null || x2 == null || Math.abs(x2 - x1) < 0.4) {
      this.selStartX = null;
      this.selEndX = null;
    } else {
      this.selStartX = Math.min(x1, x2);
      this.selEndX = Math.max(x1, x2);
    }
    for (const c of this.charts) c.render();
    if (emit && this.onRangeChange) {
      this.onRangeChange(this.selStartX, this.selEndX);
    }
  }

  clearSelection() {
    this.setSelection(null, null, true);
  }

  redrawAll() {
    for (const c of this.charts) c.render();
  }
}

export class TimeSeriesChart {
  constructor(canvas, opts = {}) {
    this.canvas = canvas;
    this.sync = opts.sync || null;
    this.legendEl = opts.legendEl || null;
    this.yUnit = opts.yUnit || "";
    this.y2Unit = opts.y2Unit || "";
    this.yMin = opts.yMin ?? null;
    this.yMax = opts.yMax ?? null;
    this.y2Min = opts.y2Min ?? null;
    this.y2Max = opts.y2Max ?? null;
    this.seriesDefs = opts.series || [];
    this.data = [];
    this.markers = [];
    this.refLines = []; // [{value, label, color, axis}]
    this.jankField = opts.jankField || null;

    this._pad = { l: 48, r: this.y2Unit ? 48 : 16, t: 14, b: 24 };
    this._xRange = [0, 1];
    this._dragging = false;
    this._dragStartX = null;

    if (this.sync) this.sync.register(this);
    this._renderLegend();
    this._bindEvents();
  }

  _renderLegend() {
    if (!this.legendEl) return;
    this.legendEl.innerHTML = this.seriesDefs
      .map(
        (s) =>
          `<span class="legend-item"><i class="legend-dot" style="background:${s.color}"></i>${s.label}</span>`
      )
      .join("");
  }

  setData(rows, markers = [], refLines = []) {
    this.data = rows || [];
    this.markers = markers || [];
    this.refLines = refLines || [];
    this.render();
  }

  _pixelToX(px) {
    const rect = this.canvas.getBoundingClientRect();
    const cw = Math.max(10, rect.width - this._pad.l - this._pad.r);
    const ratio = Math.max(0, Math.min(1, (px - this._pad.l) / cw));
    return this._xRange[0] + ratio * (this._xRange[1] - this._xRange[0]);
  }

  _bindEvents() {
    this.canvas.addEventListener("mousemove", (e) => {
      if (!this.data.length) return;
      const rect = this.canvas.getBoundingClientRect();
      const px = e.clientX - rect.left;
      const xVal = this._pixelToX(px);
      if (this._dragging && this._dragStartX != null) {
        if (this.sync) this.sync.setSelection(this._dragStartX, xVal, false);
      }
      if (this.sync) this.sync.setHover(xVal);
      else {
        this._localHoverX = xVal;
        this.render();
      }
    });

    this.canvas.addEventListener("mousedown", (e) => {
      if (e.button !== 0 || !this.data.length) return;
      const rect = this.canvas.getBoundingClientRect();
      this._dragging = true;
      this._dragStartX = this._pixelToX(e.clientX - rect.left);
    });

    window.addEventListener("mouseup", (e) => {
      if (!this._dragging) return;
      this._dragging = false;
      const rect = this.canvas.getBoundingClientRect();
      const endX = this._pixelToX(e.clientX - rect.left);
      if (this.sync) {
        if (Math.abs(endX - this._dragStartX) >= 0.8) {
          this.sync.setSelection(this._dragStartX, endX, true);
        }
      }
      this._dragStartX = null;
    });

    this.canvas.addEventListener("dblclick", () => {
      if (this.sync) this.sync.clearSelection();
    });

    this.canvas.addEventListener("mouseleave", () => {
      if (this.sync) this.sync.setHover(null);
      else {
        this._localHoverX = null;
        this.render();
      }
    });
  }

  _computeBounds(axis) {
    const vals = [];
    for (const s of this.seriesDefs) {
      if ((s.axis || 1) !== axis) continue;
      for (const row of this.data) {
        const v = s.get(row);
        if (v != null && Number.isFinite(v)) vals.push(v);
      }
    }
    for (const rl of this.refLines) {
      if ((rl.axis || 1) === axis && Number.isFinite(rl.value)) vals.push(rl.value);
    }
    const fixedMin = axis === 1 ? this.yMin : this.y2Min;
    const fixedMax = axis === 1 ? this.yMax : this.y2Max;
    let mn = fixedMin != null ? fixedMin : vals.length ? Math.min(...vals) : 0;
    let mx = fixedMax != null ? fixedMax : vals.length ? Math.max(...vals) : 10;
    if (fixedMax == null && vals.length) {
      mx = mx + Math.max(1, (mx - mn) * 0.14);
    }
    if (fixedMin == null && vals.length && mn > 0 && mn === mx) {
      mn = Math.max(0, mn - 1);
    }
    if (mx <= mn) mx = mn + 1;
    return [mn, mx];
  }

  render() {
    if (!this.canvas || this.canvas.offsetParent === null) return;
    const { ctx, w, h } = setupCanvas(this.canvas);
    const pal = getChartPalette();
    const { l, r, t, b } = this._pad;
    const cw = Math.max(10, w - l - r);
    const ch = Math.max(10, h - t - b);

    ctx.clearRect(0, 0, w, h);

    if (!this.data.length) {
      ctx.fillStyle = pal.axisText;
      ctx.font = "12px sans-serif";
      ctx.textAlign = "center";
      ctx.fillText("等待实时遥测数据...", w / 2, h / 2);
      return;
    }

    const xs = this.data.map((d, i) => (d._x != null ? d._x : i));
    const xmin = xs[0];
    const xmax = xs[xs.length - 1] > xmin ? xs[xs.length - 1] : xmin + 1;
    this._xRange = [xmin, xmax];

    const [y1Min, y1Max] = this._computeBounds(1);
    const hasY2 = this.seriesDefs.some((s) => s.axis === 2);
    const [y2Min, y2Max] = hasY2 ? this._computeBounds(2) : [0, 100];

    const xToPx = (x) => l + ((x - xmin) / (xmax - xmin)) * cw;
    const y1ToPx = (y) => t + (1 - (Math.max(y1Min, Math.min(y1Max, y)) - y1Min) / (y1Max - y1Min)) * ch;
    const y2ToPx = (y) => t + (1 - (Math.max(y2Min, Math.min(y2Max, y)) - y2Min) / (y2Max - y2Min)) * ch;

    // Grid & Y1/Y2 ticks
    ctx.font = "10.5px ui-monospace, Consolas, monospace";
    const gridSteps = 4;
    for (let i = 0; i <= gridSteps; i++) {
      const frac = i / gridSteps;
      const py = t + frac * ch;
      ctx.strokeStyle = pal.grid;
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(l, py);
      ctx.lineTo(w - r, py);
      ctx.stroke();

      const v1 = y1Max - frac * (y1Max - y1Min);
      ctx.fillStyle = pal.axisText;
      ctx.textAlign = "right";
      ctx.fillText(formatTick(v1), l - 6, py + 3.5);

      if (hasY2) {
        const v2 = y2Max - frac * (y2Max - y2Min);
        ctx.textAlign = "left";
        ctx.fillText(formatTick(v2), w - r + 6, py + 3.5);
      }
    }

    // X axis labels
    const xTicks = 5;
    ctx.fillStyle = pal.axisText;
    ctx.textAlign = "center";
    for (let i = 0; i <= xTicks; i++) {
      const frac = i / xTicks;
      const xv = xmin + frac * (xmax - xmin);
      const px = l + frac * cw;
      ctx.fillText(`${xv.toFixed(0)}s`, px, h - 6);
    }

    // Range selection highlight
    if (this.sync && this.sync.selStartX != null && this.sync.selEndX != null) {
      const sx1 = Math.max(l, xToPx(this.sync.selStartX));
      const sx2 = Math.min(w - r, xToPx(this.sync.selEndX));
      if (sx2 > sx1) {
        ctx.fillStyle = pal.selectFill;
        ctx.fillRect(sx1, t, sx2 - sx1, ch);
        ctx.strokeStyle = pal.selectStroke;
        ctx.lineWidth = 1;
        ctx.strokeRect(sx1, t, sx2 - sx1, ch);
      }
    }

    // Reference lines
    for (const rl of this.refLines) {
      if (!Number.isFinite(rl.value)) continue;
      const py = (rl.axis === 2 ? y2ToPx : y1ToPx)(rl.value);
      if (py < t || py > t + ch) continue;
      ctx.save();
      ctx.setLineDash([5, 4]);
      ctx.strokeStyle = rl.color || "#f59e0b";
      ctx.lineWidth = 1.2;
      ctx.beginPath();
      ctx.moveTo(l, py);
      ctx.lineTo(w - r, py);
      ctx.stroke();
      ctx.restore();
      if (rl.label) {
        ctx.fillStyle = rl.color || "#f59e0b";
        ctx.textAlign = "right";
        ctx.fillText(rl.label, w - r - 4, py - 4);
      }
    }

    // Series lines / area
    for (const s of this.seriesDefs) {
      const yMap = s.axis === 2 ? y2ToPx : y1ToPx;
      ctx.save();
      ctx.strokeStyle = s.color;
      ctx.lineWidth = s.width || 1.8;
      if (s.dashed) ctx.setLineDash([4, 3]);
      ctx.beginPath();
      let started = false;
      let firstPx = null;
      let lastPx = null;
      for (let i = 0; i < this.data.length; i++) {
        const v = s.get(this.data[i]);
        if (v == null || !Number.isFinite(v)) {
          started = false;
          continue;
        }
        const px = xToPx(xs[i]);
        const py = yMap(v);
        if (!started) {
          ctx.moveTo(px, py);
          started = true;
          if (firstPx === null) firstPx = px;
        } else {
          ctx.lineTo(px, py);
        }
        lastPx = px;
      }
      ctx.stroke();

      if (s.fill && firstPx !== null && lastPx !== null) {
        ctx.lineTo(lastPx, t + ch);
        ctx.lineTo(firstPx, t + ch);
        ctx.closePath();
        ctx.fillStyle = s.fill;
        ctx.fill();
      }
      ctx.restore();
    }

    // Jank markers (red triangles near top)
    if (this.jankField) {
      for (let i = 0; i < this.data.length; i++) {
        const jk = this.data[i][this.jankField] || 0;
        const bjk = this.data[i].big_jank || 0;
        if (jk > 0) {
          const px = xToPx(xs[i]);
          ctx.fillStyle = bjk > 0 ? "#ef4444" : "#f97316";
          ctx.beginPath();
          ctx.moveTo(px, t + 11);
          ctx.lineTo(px - 4, t + 3);
          ctx.lineTo(px + 4, t + 3);
          ctx.closePath();
          ctx.fill();
        }
      }
    }

    // User event markers
    for (const mk of this.markers) {
      const mx = mk.rel_s;
      if (mx < xmin || mx > xmax) continue;
      const px = xToPx(mx);
      ctx.save();
      ctx.setLineDash([3, 3]);
      ctx.strokeStyle = pal.markerLine;
      ctx.lineWidth = 1.2;
      ctx.beginPath();
      ctx.moveTo(px, t);
      ctx.lineTo(px, t + ch);
      ctx.stroke();
      ctx.restore();
      ctx.fillStyle = pal.markerText;
      ctx.textAlign = "left";
      ctx.fillText(`📌${mk.label.slice(0, 10)}`, Math.min(px + 3, w - r - 64), t + 11);
    }

    // Synchronized crosshair + tooltip
    const hoverX = this.sync ? this.sync.hoverX : this._localHoverX;
    if (hoverX != null && hoverX >= xmin && hoverX <= xmax) {
      let bestIdx = 0;
      let bestDist = Infinity;
      for (let i = 0; i < xs.length; i++) {
        const d = Math.abs(xs[i] - hoverX);
        if (d < bestDist) {
          bestDist = d;
          bestIdx = i;
        }
      }
      const row = this.data[bestIdx];
      const px = xToPx(xs[bestIdx]);

      ctx.strokeStyle = pal.crosshair;
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(px, t);
      ctx.lineTo(px, t + ch);
      ctx.stroke();

      // Highlight dots
      const lines = [`t = ${xs[bestIdx].toFixed(1)}s`];
      for (const s of this.seriesDefs) {
        const v = s.get(row);
        if (v == null || !Number.isFinite(v)) continue;
        const py = (s.axis === 2 ? y2ToPx : y1ToPx)(v);
        ctx.fillStyle = s.color;
        ctx.beginPath();
        ctx.arc(px, py, 3.2, 0, Math.PI * 2);
        ctx.fill();
        const unit = s.unit ?? (s.axis === 2 ? this.y2Unit : this.yUnit);
        lines.push(`${s.label}: ${Number(v).toFixed(s.decimals ?? 1)}${unit}`);
      }
      if (this.jankField && row[this.jankField] > 0) {
        lines.push(`Jank: ${row[this.jankField]} (Big: ${row.big_jank || 0})`);
      }

      // Draw tooltip box
      ctx.font = "11px ui-monospace, Consolas, monospace";
      const boxW = Math.max(...lines.map((ln) => ctx.measureText(ln).width)) + 16;
      const boxH = lines.length * 15 + 10;
      let bx = px + 10;
      if (bx + boxW > w - r) bx = px - boxW - 10;
      bx = Math.max(l + 2, bx);
      const by = t + 4;

      ctx.fillStyle = pal.tooltipBg;
      roundRect(ctx, bx, by, boxW, boxH, 6);
      ctx.fill();
      ctx.fillStyle = pal.tooltipText;
      ctx.textAlign = "left";
      lines.forEach((ln, idx) => {
        ctx.fillText(ln, bx + 8, by + 15 + idx * 15);
      });
    }
  }
}

export class PipelineBarChart {
  constructor(canvas, legendEl) {
    this.canvas = canvas;
    this.legendEl = legendEl;
    this.frames = [];
    this.vsyncMs = 8.33;
    this.stages = [
      { key: "input_ms", label: "Input", color: "#38bdf8" },
      { key: "anim_ms", label: "Anim", color: "#818cf8" },
      { key: "ui_ms", label: "UI(Measure/Layout)", color: "#a78bfa" },
      { key: "sync_ms", label: "Sync", color: "#f59e0b" },
      { key: "draw_ms", label: "DrawCmd", color: "#fb7185" },
      { key: "gpu_ms", label: "GPU", color: "#34d399" },
    ];
    if (this.legendEl) {
      this.legendEl.innerHTML = this.stages
        .map(
          (s) =>
            `<span class="legend-item"><i class="legend-dot" style="background:${s.color}"></i>${s.label}</span>`
        )
        .join("");
    }
  }

  setFrames(frames, vsyncMs = 8.33) {
    this.frames = frames || [];
    this.vsyncMs = vsyncMs || 8.33;
    this.render();
  }

  render() {
    if (!this.canvas || this.canvas.offsetParent === null) return;
    const { ctx, w, h } = setupCanvas(this.canvas);
    const pal = getChartPalette();
    const l = 42, r = 14, t = 14, b = 22;
    const cw = Math.max(10, w - l - r);
    const ch = Math.max(10, h - t - b);

    ctx.clearRect(0, 0, w, h);
    if (!this.frames.length) {
      ctx.fillStyle = pal.axisText;
      ctx.font = "12px sans-serif";
      ctx.textAlign = "center";
      ctx.fillText("等待 App 原生渲染管线帧数据 (滑动界面或操作 App 触发)...", w / 2, h / 2);
      return;
    }

    const totals = this.frames.map((f) =>
      this.stages.reduce((acc, st) => acc + (Number(f[st.key]) || 0), 0)
    );
    const ymax = Math.max(this.vsyncMs * 2.2, Math.max(...totals) * 1.18, 20);
    const yToPx = (y) => t + (1 - Math.min(ymax, y) / ymax) * ch;

    ctx.font = "10.5px ui-monospace, Consolas, monospace";
    for (let i = 0; i <= 4; i++) {
      const py = t + (i / 4) * ch;
      const val = ymax * (1 - i / 4);
      ctx.strokeStyle = pal.grid;
      ctx.beginPath();
      ctx.moveTo(l, py);
      ctx.lineTo(w - r, py);
      ctx.stroke();
      ctx.fillStyle = pal.axisText;
      ctx.textAlign = "right";
      ctx.fillText(`${val.toFixed(0)}ms`, l - 5, py + 3.5);
    }

    const n = this.frames.length;
    const step = cw / Math.max(1, n);
    const barW = Math.max(4, Math.min(26, step * 0.68));

    for (let i = 0; i < n; i++) {
      const f = this.frames[i];
      const cx = l + i * step + (step - barW) / 2;
      let acc = 0;
      for (const st of this.stages) {
        const v = Number(f[st.key]) || 0;
        if (v <= 0) continue;
        const yTop = yToPx(acc + v);
        const yBot = yToPx(acc);
        ctx.fillStyle = st.color;
        ctx.fillRect(cx, yTop, barW, Math.max(1, yBot - yTop));
        acc += v;
      }
      ctx.fillStyle = pal.axisText;
      ctx.textAlign = "center";
      if (n <= 15 || i % 2 === 0) {
        ctx.fillText(`#${i + 1}`, cx + barW / 2, h - 6);
      }
    }

    // VSync budget reference line
    const pyBudget = yToPx(this.vsyncMs);
    ctx.save();
    ctx.setLineDash([5, 4]);
    ctx.strokeStyle = "#ef4444";
    ctx.lineWidth = 1.3;
    ctx.beginPath();
    ctx.moveTo(l, pyBudget);
    ctx.lineTo(w - r, pyBudget);
    ctx.stroke();
    ctx.restore();
    ctx.fillStyle = "#ef4444";
    ctx.textAlign = "right";
    ctx.fillText(`VSync 预算 ${this.vsyncMs.toFixed(1)}ms`, w - r - 4, pyBudget - 4);
  }
}

export class LaunchBarChart {
  constructor(canvas) {
    this.canvas = canvas;
    this.rounds = [];
    this.avgMs = 0;
  }

  setData(rounds, avgMs = 0) {
    this.rounds = rounds || [];
    this.avgMs = avgMs || 0;
    this.render();
  }

  render() {
    if (!this.canvas || this.canvas.offsetParent === null) return;
    const { ctx, w, h } = setupCanvas(this.canvas);
    const pal = getChartPalette();
    const l = 52, r = 18, t = 18, b = 26;
    const cw = Math.max(10, w - l - r);
    const ch = Math.max(10, h - t - b);
    ctx.clearRect(0, 0, w, h);

    if (!this.rounds.length) {
      ctx.fillStyle = pal.axisText;
      ctx.font = "12px sans-serif";
      ctx.textAlign = "center";
      ctx.fillText("选择应用后点击「开始压测」，将自动绘制各轮启动耗时柱状图", w / 2, h / 2);
      return;
    }

    const ymax = Math.max(300, ...this.rounds.map((x) => Math.max(x.total_time_ms, x.wait_time_ms))) * 1.18;
    const yToPx = (y) => t + (1 - y / ymax) * ch;

    ctx.font = "11px ui-monospace, Consolas, monospace";
    for (let i = 0; i <= 4; i++) {
      const py = t + (i / 4) * ch;
      ctx.strokeStyle = pal.grid;
      ctx.beginPath();
      ctx.moveTo(l, py);
      ctx.lineTo(w - r, py);
      ctx.stroke();
      ctx.fillStyle = pal.axisText;
      ctx.textAlign = "right";
      ctx.fillText(`${Math.round(ymax * (1 - i / 4))}ms`, l - 6, py + 4);
    }

    const step = cw / this.rounds.length;
    const bw = Math.max(14, Math.min(44, step * 0.48));
    this.rounds.forEach((rd, i) => {
      const x = l + i * step + (step - bw) / 2;
      const y = yToPx(rd.total_time_ms);
      ctx.fillStyle = "#38bdf8";
      roundRect(ctx, x, y, bw, t + ch - y, 4);
      ctx.fill();
      ctx.fillStyle = pal.axisText;
      ctx.textAlign = "center";
      ctx.fillText(`R${rd.round}`, x + bw / 2, h - 7);
      ctx.fillText(`${rd.total_time_ms}`, x + bw / 2, y - 5);
    });

    if (this.avgMs > 0) {
      const pyAvg = yToPx(this.avgMs);
      ctx.save();
      ctx.setLineDash([5, 4]);
      ctx.strokeStyle = "#f59e0b";
      ctx.lineWidth = 1.5;
      ctx.beginPath();
      ctx.moveTo(l, pyAvg);
      ctx.lineTo(w - r, pyAvg);
      ctx.stroke();
      ctx.restore();
      ctx.fillStyle = "#f59e0b";
      ctx.textAlign = "right";
      ctx.fillText(`均值 ${this.avgMs} ms`, w - r - 4, pyAvg - 5);
    }
  }
}

function formatTick(v) {
  if (Math.abs(v) >= 1000) return `${Math.round(v)}`;
  if (Math.abs(v) >= 100) return v.toFixed(0);
  if (Math.abs(v) >= 10) return v.toFixed(1);
  return v.toFixed(2);
}

function roundRect(ctx, x, y, w, h, r) {
  ctx.beginPath();
  ctx.moveTo(x + r, y);
  ctx.arcTo(x + w, y, x + w, y + h, r);
  ctx.arcTo(x + w, y + h, x, y + h, r);
  ctx.arcTo(x, y + h, x, y, r);
  ctx.arcTo(x, y, x + w, y, r);
  ctx.closePath();
}
