const DT_NS = 100000;
const COLORS = ["#88c0d0", "#a3be8c", "#ebcb8b", "#bf616a"];

const state = {
  meta: null, groups: [], events: [], packets: [],
  enabled: [true, true, true, true],
  overlay: true, showPauses: true,
  window: null,
  camera: new Map(),
  selectedReservation: null,
  switchSamples: [],
};

const overview = document.getElementById("overview");
const detail = document.getElementById("detail");

function fitCanvas(canvas) {
  const dpr = window.devicePixelRatio || 1;
  const rect = canvas.getBoundingClientRect();
  canvas.width = Math.max(1, Math.round(rect.width * dpr));
  canvas.height = Math.max(1, Math.round(rect.height * dpr));
  const ctx = canvas.getContext("2d");
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  return { ctx, w: rect.width, h: rect.height };
}

function fmtTime(index) {
  const ns = index * DT_NS;
  const sec = (ns / 1e9).toFixed(6);
  return { ns, sec };
}

async function boot() {
  const [meta, groups, events, packets] = await Promise.all([
    fetch("/api/meta").then(r => r.json()),
    fetch("/api/groups").then(r => r.json()),
    fetch("/api/events").then(r => r.json()),
    fetch("/api/packets").then(r => r.json()),
  ]);
  Object.assign(state, { meta, groups, events, packets });
  state.window = [0, meta.samples_per_channel];
  document.getElementById("stats").textContent =
    `${meta.audio_seconds}s 录制 · ${meta.groups} 次共同敲板 · 峰值RSS ${meta.peak_rss_mib} MiB`;
  document.getElementById("cam-knock").max = String(meta.groups - 1);
  bindControls();
  bindCamera();
  renderOverview();
  renderDetail();
}

function bindControls() {
  document.querySelectorAll(".ch-toggle").forEach(cb => {
    cb.addEventListener("change", () => {
      state.enabled[Number(cb.dataset.ch)] = cb.checked;
      renderOverview();
      renderDetail();
    });
  });
  document.getElementById("overlay").addEventListener("change", e => {
    state.overlay = e.target.checked;
    renderOverview();
    renderDetail();
  });
  document.getElementById("show-pauses").addEventListener("change", e => {
    state.showPauses = e.target.checked;
    renderOverview();
  });
  overview.addEventListener("click", onOverviewClick);
  detail.addEventListener("click", onDetailClick);
  window.addEventListener("resize", () => { renderOverview(); renderDetail(); });
}

function laneGeometry(h) {
  const active = state.enabled.map((on, ch) => (on ? ch : null)).filter(v => v !== null);
  const lanes = state.overlay ? 1 : Math.max(1, active.length);
  const pad = 8;
  const laneH = (h - pad * 2) / lanes;
  const order = state.overlay ? active : active;
  return state.enabled.map((on, ch) => {
    if (!on) return { y: 0, laneH: 0 };
    const position = state.overlay ? 0 : order.indexOf(ch);
    return { y: pad + position * laneH, laneH };
  });
}

function xOf(index, w, range) {
  return ((index - range[0]) / (range[1] - range[0])) * w;
}

function renderOverview() {
  const { ctx, w, h } = fitCanvas(overview);
  const n = state.meta.samples_per_channel;
  const range = [0, n];
  ctx.clearRect(0, 0, w, h);
  const geom = laneGeometry(h);

  if (state.showPauses) {
    state.enabled.forEach((on, ch) => {
      if (!on) return;
      ctx.fillStyle = COLORS[ch] + "22";
      for (const [first, size] of state.packets[ch]) {
        if (size <= 200) {  // short packets mark the stalled / burst regions
          const x = xOf(first, w, range);
          ctx.fillRect(x, geom[ch].y, Math.max(1, (size / n) * w), geom[ch].laneH);
        }
      }
    });
  }

  ctx.font = "10px monospace";
  state.enabled.forEach((on, ch) => {
    if (!on) return;
    const { y, laneH } = geom[ch];
    ctx.strokeStyle = "#2a3440";
    ctx.strokeRect(0.5, y + 0.5, w - 1, laneH - 1);
    ctx.fillStyle = COLORS[ch];
    ctx.fillText(`${ch + 1}路`, 4, y + 12);
    ctx.strokeStyle = COLORS[ch];
    ctx.beginPath();
    for (const index of state.events[ch]) {
      const x = xOf(index, w, range);
      ctx.moveTo(x, y + 4);
      ctx.lineTo(x, y + laneH - 4);
    }
    ctx.stroke();
  });

  // physical-hit markers on top
  ctx.fillStyle = "#eceff4";
  for (const g of state.groups) {
    const x = xOf(g.ref_index, w, range);
    ctx.fillRect(Math.round(x) - 1, 2, 2, h - 4);
  }

  // current detail window
  const x0 = xOf(state.window[0], w, range);
  const x1 = xOf(state.window[1], w, range);
  ctx.fillStyle = "rgba(136,192,208,0.12)";
  ctx.fillRect(x0, 0, x1 - x0, h);
}

function onOverviewClick(e) {
  const rect = overview.getBoundingClientRect();
  const n = state.meta.samples_per_channel;
  const index = Math.round(((e.clientX - rect.left) / rect.width) * n);
  const span = state.window[1] - state.window[0];
  const half = Math.max(200, Math.round(span / 6));
  state.window = [Math.max(0, index - half), Math.min(n, index + half)];
  fillKnockNear(index);
  renderOverview();
  renderDetail();
}

function nearestGroup(index) {
  let best = null;
  for (const g of state.groups) {
    if (!best || Math.abs(g.ref_index - index) < Math.abs(best.ref_index - index)) {
      best = g;
    }
  }
  return best;
}

function fillKnockNear(index) {
  const g = nearestGroup(index);
  if (g) document.getElementById("cam-knock").value = g.id;
}

async function renderDetail() {
  const { ctx, w, h } = fitCanvas(detail);
  const [start, end] = state.window;
  ctx.clearRect(0, 0, w, h);
  const geom = laneGeometry(h);

  const active = state.enabled.map((on, ch) => on ? ch : null).filter(v => v !== null);
  if (active.length === 0) {
    ctx.fillStyle = "#9aa5b1";
    ctx.font = "13px monospace";
    ctx.fillText("未选择任何通道 — 请在顶部勾选至少一路", 12, h / 2);
    return;
  }
  const waves = await Promise.all(
    active.map(ch =>
      fetch(`/api/wave?ch=${ch}&start=${start}&end=${end}&max_points=3000`)
        .then(r => r.json())
    )
  );

  active.forEach((ch, k) => {
    const wave = waves[k];
    const { y, laneH } = geom[ch];
    ctx.strokeStyle = "#2a3440";
    ctx.strokeRect(0.5, y + 0.5, w - 1, laneH - 1);
    const zeroY = y + laneH / 2;
    ctx.strokeStyle = "#3b4754";
    ctx.beginPath();
    ctx.moveTo(0, zeroY);
    ctx.lineTo(w, zeroY);
    ctx.stroke();

    ctx.strokeStyle = COLORS[ch];
    ctx.beginPath();
    const values = wave.values;
    for (let k2 = 0; k2 < values.length; k2++) {
      const idx = start + k2 * wave.step;
      const x = xOf(idx, w, [start, end]);
      const yy = zeroY - (values[k2] / 32768) * (laneH / 2 - 4);
      if (k2 === 0) ctx.moveTo(x, yy); else ctx.lineTo(x, yy);
    }
    ctx.stroke();

    // detected edges inside the window
    ctx.fillStyle = COLORS[ch];
    for (const index of state.events[ch]) {
      if (index < start || index > end) continue;
      const x = xOf(index, w, [start, end]);
      ctx.fillRect(Math.round(x) - 1, y + 2, 2, 6);
    }
  });

  // group markers + click zones
  for (const g of state.groups) {
    if (g.ref_index < start - 5 || g.ref_index > end + 5) continue;
    const x = xOf(g.ref_index, w, [start, end]);
    ctx.strokeStyle = "#eceff4";
    ctx.setLineDash([4, 3]);
    ctx.beginPath();
    ctx.moveTo(x, 2);
    ctx.lineTo(x, h - 2);
    ctx.stroke();
    ctx.setLineDash([]);
    ctx.fillStyle = "#eceff4";
    ctx.font = "10px monospace";
    ctx.fillText(`#${g.id}`, x + 3, 12);
  }

  ctx.fillStyle = "#9aa5b1";
  ctx.font = "11px monospace";
  const t0 = fmtTime(start).sec;
  const t1 = fmtTime(end).sec;
  ctx.fillText(`${t0} s`, 6, h - 6);
  const right = ctx.measureText(`${t1} s`).width;
  ctx.fillText(`${t1} s`, w - right - 6, h - 6);
}

function onDetailClick(e) {
  const rect = detail.getBoundingClientRect();
  const [start, end] = state.window;
  const index = start + ((e.clientX - rect.left) / rect.width) * (end - start);
  // pick the nearest physical hit, so adjacent knocks (a few dozen samples
  // apart) remain independently clickable even at a wide zoom level
  let best = null;
  for (const g of state.groups) {
    if (g.ref_index < start || g.ref_index > end) continue;
    const d = Math.abs(g.ref_index - index);
    if (!best || d < Math.abs(best.ref_index - index)) best = g;
  }
  if (best) {
    fillReadout(best);
    document.getElementById("cam-knock").value = best.id;
  }
}

function fillReadout(group) {
  const tbody = document.querySelector("#readout-table tbody");
  const rows = [];
  const entries = Object.entries(group.channels);
  entries.forEach(([chStr, index], k) => {
    const ch = Number(chStr);
    const t = fmtTime(index);
    rows.push(
      `<tr>${k === 0
        ? `<td rowspan="${entries.length}">#${group.id}<br>跨度 ${group.spread} 采样` +
          `（${group.spread * DT_NS / 1000} μs）</td>` : ""}` +
      `<td><span style="color:${COLORS[ch]}">${ch + 1}路</span></td>` +
      `<td>${index}</td><td>${t.ns} ns<br>${t.sec} s</td></tr>`
    );
  });
  tbody.innerHTML = rows.join("");
}

function bindCamera() {
  document.getElementById("camera-form").addEventListener("submit", onReserve);
}

async function onReserve(e) {
  e.preventDefault();
  const status = document.getElementById("cam-status");
  const payload = {
    camera: Number(document.getElementById("cam-instrument").value),
    knock: Number(document.getElementById("cam-knock").value),
    half_width: Number(document.getElementById("cam-half").value),
    owner: document.getElementById("cam-owner").value.trim(),
  };
  status.textContent = "预约中…";
  try {
    const resp = await fetch("/api/camera/reserve", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const info = await resp.json();
    if (!resp.ok) throw new Error(info.error || "预约被拒绝");
    state.camera.set(info.id, info);
    renderCameraTable();
    status.textContent = `预约号 #${info.id} 已排队`;
    pollReservation(info.id);
  } catch (err) {
    status.textContent = `预约失败：${err.message}`;
  }
}

function pollReservation(rid) {
  const timer = setInterval(async () => {
    try {
      const resp = await fetch(`/api/camera/poll?id=${rid}`);
      const info = await resp.json();
      if (!resp.ok) {
        clearInterval(timer);
        return;
      }
      const known = state.camera.get(rid);
      if (known && known.status === info.status && known.ticket === info.ticket) return;
      state.camera.set(rid, info);
      renderCameraTable();
      if (info.status === "ready" || info.status === "failed") {
        clearInterval(timer);
        // a notification only ever updates its own reservation row
        if (info.status === "ready" && state.selectedReservation === null) {
          showPreview(rid);
        }
      }
    } catch {
      // transient fetch failure: keep polling this reservation only
    }
  }, 500);
}

function renderCameraTable() {
  const tbody = document.querySelector("#camera-table tbody");
  const rows = [];
  for (const info of state.camera.values()) {
    const selected = state.selectedReservation === info.id;
    rows.push(
      `<tr class="${selected ? "selected" : ""}">` +
      `<td>#${info.id}</td>` +
      `<td>机位 ${info.camera + 1}</td>` +
      `<td>第 ${info.knock} 次</td>` +
      `<td>±${info.half_width}</td>` +
      `<td>${info.owner || "—"}</td>` +
      `<td>${statusLabel(info)}</td>` +
      `<td>${info.ticket ? info.ticket.slice(0, 12) : "—"}</td>` +
      `<td>${info.status === "ready"
        ? `<button data-rid="${info.id}">领取影像</button>` : ""}</td>` +
      `</tr>`
    );
  }
  tbody.innerHTML = rows.join("");
  tbody.querySelectorAll("button[data-rid]").forEach(btn => {
    btn.addEventListener("click", () => showPreview(Number(btn.dataset.rid)));
  });
}

function statusLabel(info) {
  if (info.status === "ready") return "已就绪";
  if (info.status === "failed") return `失败：${info.error || ""}`;
  return "排队中";
}

async function showPreview(rid) {
  const info = state.camera.get(rid);
  if (!info || info.status !== "ready") return;
  const t0 = performance.now();
  const resp = await fetch(`/api/camera/claim?id=${rid}`);
  const record = await resp.json();
  if (!resp.ok) return;
  state.selectedReservation = rid;
  drawExposure(record);
  fillCameraReadout(record);
  renderCameraTable();
  const elapsed = performance.now() - t0;
  state.switchSamples.push(elapsed);
  drawTimingSummary();
}

function drawExposure(record) {
  const canvas = document.getElementById("cam-canvas");
  const ctx = canvas.getContext("2d");
  const bytes = Uint8Array.from(atob(record.pixels_b64), c => c.charCodeAt(0));
  const image = ctx.createImageData(record.width, record.height);
  for (let i = 0; i < bytes.length; i++) {
    image.data[i * 4] = bytes[i];
    image.data[i * 4 + 1] = bytes[i];
    image.data[i * 4 + 2] = bytes[i];
    image.data[i * 4 + 3] = 255;
  }
  // put the small bitmap on an offscreen canvas so drawImage scales it up
  const off = document.createElement("canvas");
  off.width = record.width;
  off.height = record.height;
  off.getContext("2d").putImageData(image, 0, 0);
  ctx.imageSmoothingEnabled = false;
  ctx.clearRect(0, 0, canvas.width, canvas.height);
  ctx.drawImage(off, 0, 0, canvas.width, canvas.height);
}

function fillCameraReadout(record) {
  const lead = record.ref_index - record.start;
  document.getElementById("cam-readout").innerHTML =
    `预约 #${state.selectedReservation} · 机位 ${record.camera + 1} · ` +
    `第 ${record.knock} 次敲板<br>` +
    `曝光签：${record.ticket}`;
  document.getElementById("cam-timing").innerHTML =
    `实际曝光起点：采样 <b>${record.start}</b>（${fmtTime(record.start).sec} s）<br>` +
    `敲板参考点：采样 <b>${record.ref_index}</b>（${fmtTime(record.ref_index).sec} s）<br>` +
    `起点领先参考点 <b>${lead}</b> 采样（${lead * DT_NS / 1000} μs），` +
    `窗口止于 ${record.end}`;
}

function drawTimingSummary() {
  const samples = state.switchSamples;
  if (!samples.length) return;
  const sorted = [...samples].sort((a, b) => a - b);
  const median = sorted[Math.floor(sorted.length / 2)];
  const max = sorted[sorted.length - 1];
  const timing = document.getElementById("cam-timing");
  timing.insertAdjacentHTML(
    "beforeend",
    `<br>切到正确预览：中位 <b>${median.toFixed(1)}</b> ms，` +
    `最慢 <b>${max.toFixed(1)}</b> ms（${samples.length} 次）`
  );
}

boot().catch(err => {
  document.body.insertAdjacentHTML("afterbegin",
    `<pre style="color:#bf616a;padding:12px">${err.stack || err}</pre>`);
});
