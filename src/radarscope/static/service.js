// radarscope: the Service view (ask for a configuration, watch the event stream) and the two
// canvas panels of the Live view (tracks, speed over time). Canvas, not plotly: a frame draws in
// well under a millisecond, so the picture never lags behind the radar.

const $ = id => document.getElementById(id);
const css = name => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c]));

let deps = null;  // {api, toast, act} from app.js
const S = {
  hello: null, last: null, view: "live", dirty: false,
  water: [], waterMax: 240,          // speed-over-time rows, newest last
  spec: null, caps: null, check: null, checkTimer: null, rawMode: false,
  es: null, events: [], counts: {}, lastSeq: null, gaps: 0, paused: false, rate: {}, rateT: performance.now(), rateN: {},
  paintLag: [], labels: null,
};

// ---- colour scale (dark to bright; readable on both themes) ----------------------------------
const RAMP = [[13, 8, 35], [84, 15, 109], [158, 42, 99], [220, 80, 60], [249, 150, 30], [252, 240, 160]];
function ramp(t) {
  t = Math.max(0, Math.min(1, t)) * (RAMP.length - 1);
  const i = Math.min(RAMP.length - 2, Math.floor(t)), f = t - i, a = RAMP[i], b = RAMP[i + 1];
  return `rgb(${Math.round(a[0] + (b[0] - a[0]) * f)},${Math.round(a[1] + (b[1] - a[1]) * f)},${Math.round(a[2] + (b[2] - a[2]) * f)})`;
}
const TRACK_COLORS = ["#D55E00", "#0072B2", "#009E73", "#CC79A7", "#E69F00", "#56B4E9"];
const trackColor = id => TRACK_COLORS[(id - 1) % TRACK_COLORS.length];

function fit(canvas) {
  const r = canvas.getBoundingClientRect(), d = window.devicePixelRatio || 1;
  if (canvas.width !== Math.round(r.width * d) || canvas.height !== Math.round(r.height * d)) {
    canvas.width = Math.round(r.width * d); canvas.height = Math.round(r.height * d);
  }
  const g = canvas.getContext("2d");
  g.setTransform(d, 0, 0, d, 0, 0);
  return [g, r.width, r.height];
}

// ---- Live: tracks, top view ------------------------------------------------------------------
function drawTracks() {
  const m = S.last, c = $("trackmap");
  if (!c || !m || !S.hello) return;
  const [g, W, H] = fit(c);
  if (W < 80 || H < 80) return;  // the view is hidden
  const rMax = S.hello.settings.r_max_m, pad = 22;
  const k = Math.min((W - 2 * pad) / (2 * rMax * Math.sin(Math.PI / 3)), (H - 2 * pad) / rMax);
  const ox = W / 2, oy = H - pad, X = x => ox + x * k, Y = y => oy - y * k;
  S.map = {k, ox, oy};  // for the mouse read-out
  g.clearRect(0, 0, W, H);
  g.font = "11px system-ui"; g.textBaseline = "middle";
  // field of view and range rings
  g.strokeStyle = css("--line"); g.fillStyle = css("--muted"); g.lineWidth = 1;
  for (let r = 1; r <= rMax; r++) {
    g.beginPath(); g.arc(ox, oy, r * k, -Math.PI / 2 - Math.PI / 3, -Math.PI / 2 + Math.PI / 3); g.stroke();
    g.fillText(r + " m", X(r * Math.sin(Math.PI / 3)) + 4, Y(r * Math.cos(Math.PI / 3)));
  }
  for (const s of [-1, 1]) { g.beginPath(); g.moveTo(ox, oy); g.lineTo(X(s * rMax * Math.sin(Math.PI / 3)), Y(rMax * Math.cos(Math.PI / 3))); g.stroke(); }
  // points
  for (const p of m.points) {
    g.fillStyle = p[5] ? css("--s-moving") : css("--muted"); g.globalAlpha = p[5] ? 0.75 : 0.35;
    g.fillRect(X(p[0]) - 1.5, Y(p[1]) - 1.5, 3, 3);
  }
  g.globalAlpha = 1;
  // still targets and parked places
  for (const t of m.targets) if (t.kind === "still") {
    g.strokeStyle = css(t.breath_per_min ? "--s-still_breathing" : "--s-still_presence"); g.lineWidth = 2;
    g.beginPath(); g.arc(X(t.x), Y(t.y), 9, 0, 7); g.stroke();
    g.fillStyle = css("--ink"); g.fillText(t.breath_per_min ? `still, ${t.breath_per_min}/min` : "still", X(t.x) + 13, Y(t.y));
  }
  for (const p of m.parked || []) {
    g.setLineDash([3, 3]); g.strokeStyle = css("--s-still_presence"); g.lineWidth = 1.5;
    g.beginPath(); g.arc(X(p.x), Y(p.y), 9, 0, 7); g.stroke(); g.setLineDash([]);
    g.fillStyle = css("--muted"); g.fillText(`stopped here ${Math.round(m.t - p.since)} s ago`, X(p.x) + 13, Y(p.y));
  }
  // tracks: trail, body, velocity arrow, label
  for (const t of m.tracks || []) {
    const col = trackColor(t.id);
    g.globalAlpha = t.shadow ? 0.35 : 1;
    g.strokeStyle = col; g.lineWidth = 2; g.beginPath();
    (t.trail || []).forEach((p, i) => (i ? g.lineTo(X(p[0]), Y(p[1])) : g.moveTo(X(p[0]), Y(p[1])))); g.stroke();
    g.fillStyle = col; g.beginPath(); g.arc(X(t.x), Y(t.y), t.coasting ? 5 : 8, 0, 7); g.fill();
    g.beginPath(); g.moveTo(X(t.x), Y(t.y)); g.lineTo(X(t.x + t.vx), Y(t.y + t.vy)); g.lineWidth = 3; g.stroke();
    g.fillStyle = css("--ink");
    const what = t.shadow ? "echo" : t.speed_ms < 0.25 ? "moves in place" : `${t.speed_ms.toFixed(1)} m/s`;
    g.fillText(`#${t.id}  ${what}`, X(t.x) + 12, Y(t.y) - 10);
    g.globalAlpha = 1;
  }
  g.fillStyle = css("--ink"); g.beginPath(); g.moveTo(ox, oy - 7); g.lineTo(ox + 6, oy + 4); g.lineTo(ox - 6, oy + 4); g.fill();
}

// ---- Live: speed over time -------------------------------------------------------------------
function drawWater() {
  const c = $("water");
  if (!c || !S.hello) return;
  const [g, W, H] = fit(c), ax = S.hello.speed_axis, n = ax.n, padL = 46, padB = 18;
  if (W < 80 || H < 80) return;
  const vMax = Math.min(ax.step_ms * n / 2, 3.0), rows = S.water.length;
  g.clearRect(0, 0, W, H);
  g.fillStyle = "rgb(13,8,35)"; g.fillRect(padL, 0, W - padL, H - padB);
  const cw = (W - padL) / S.waterMax, k0 = Math.round(n / 2 - vMax / ax.step_ms), k1 = Math.round(n / 2 + vMax / ax.step_ms);
  const ch = (H - padB) / (k1 - k0 + 1);
  for (let i = 0; i < rows; i++) {
    const row = S.water[i], x = W - (rows - i) * cw;
    for (let k = k0; k <= k1; k++) {
      const v = row[k]; if (!v) continue;
      g.fillStyle = ramp(v / 35); g.fillRect(x, (H - padB) - (k - k0 + 1) * ch, Math.ceil(cw), Math.ceil(ch));
    }
  }
  g.strokeStyle = "rgba(255,255,255,.35)"; g.beginPath(); g.moveTo(padL, (H - padB) / 2); g.lineTo(W, (H - padB) / 2); g.stroke();
  g.fillStyle = css("--muted"); g.font = "11px system-ui"; g.textBaseline = "middle";
  for (const v of [-vMax, -vMax / 2, 0, vMax / 2, vMax]) g.fillText((v > 0 ? "+" : "") + v.toFixed(1), 4, (H - padB) / 2 - v / vMax * (H - padB) / 2 + (v === vMax ? 7 : v === -vMax ? -7 : 0));
  const secs = S.waterMax / S.hello.frame_rate_hz;
  g.fillText(`${secs.toFixed(0)} s ago`, padL, H - 7); g.fillText("now", W - 24, H - 7);
}

function drawLatency(m) {
  const el = $("latency"); if (!el || !S.hello?.config) return;
  const b = S.hello.config.derived.budget_ms, r = m.radar;
  const radar = r ? b.chirps + r.processing_ms + r.uart_ms : b.total;
  const lag = S.paintLag.length ? S.paintLag.slice().sort((a, c) => a - c)[Math.floor(S.paintLag.length / 2)] : 0;
  const total = radar + (m.service_ms || 0) + lag;
  el.hidden = false;
  el.textContent = `${total.toFixed(0)} ms old`;
  el.title = `Age of the picture when it is drawn.\nRadar: ${b.chirps} ms chirps + ${r ? r.processing_ms : b.processing} ms processing + ${r ? r.uart_ms : b.uart} ms UART`
    + `\nService: ${(m.service_ms ?? 0).toFixed(1)} ms\nBrowser (message to paint): ${lag.toFixed(1)} ms\nNot counted: the network between the service and this browser.`
    + (r ? `\nRadar time left in each frame: ${r.slack_ms} ms. Radar temperature: ${r.temp_c} °C.` : "");
  el.className = "pill " + (r && r.slack_ms < 8 ? "down" : "live");
}

// ---- Service view: the designer ----------------------------------------------------------------
const FIELDS = [
  ["max_range_m", "How far", "m", 1, 9, 0.5], ["range_resolution_m", "Distance step", "m", 0.044, 0.2, 0.002],
  ["max_speed_ms", "Fastest speed", "m/s", 1, 13, 0.5], ["speed_resolution_ms", "Speed step", "m/s", 0.03, 1, 0.01],
  ["frame_rate_hz", "Frames per second", "Hz", 1, 30, 0.5], ["cfar_db", "Detection threshold", "dB", 5, 20, 1],
];
const TOGGLES = [["points", "Points (movers, tracks)"], ["azimuth_heatmap", "Azimuth heatmap (still people, room)"],
  ["range_doppler_heatmap", "Range-Doppler heatmap"], ["range_profile", "Range profile"]];

function renderDesigner() {
  const sp = S.spec;
  $("svcform").innerHTML = FIELDS.map(([k, label, unit, lo, hi, step]) =>
    `<label class="slider"><span>${label} <b id="v-${k}">${sp[k]}</b> ${unit}</span><input type="range" data-k="${k}" min="${lo}" max="${hi}" step="${step}" value="${sp[k]}"></label>`).join("")
    + `<div class="toggles">` + TOGGLES.map(([k, label]) => `<label class="check"><input type="checkbox" data-k="${k}" ${sp[k] ? "checked" : ""}> ${label}</label>`).join("")
    + `<label class="check"><input type="checkbox" data-k="clutter_removal" ${sp.clutter_removal === "firmware" ? "checked" : ""}> Radar removes the static room (movers only)</label></div>`;
}

function requestBody() {
  return S.rawMode ? {cfg: $("svcraw").value} : {spec: S.spec};
}

async function validate() {
  const r = await fetch("/api/v1/config/validate", {method: "POST", headers: {"content-type": "application/json"}, body: JSON.stringify(requestBody())});
  S.check = await r.json();
  if (r.status === 422) S.check = {valid: false, problems: (S.check.detail || []).map(d => `${d.loc?.slice(-1)[0]}: ${d.msg}`), notes: [], config: null};
  renderCheck();
}

function renderCheck() {
  const c = S.check; if (!c) return;
  const d = c.config?.derived, same = d && S.hello?.config && d.config_id === S.hello.config.id;
  $("svcapply").disabled = !c.valid || same;
  $("svcapply").textContent = same ? "This configuration is running" : "Apply to the radar";
  if (!c.valid) {
    $("svcresult").innerHTML = `<div class="problem"><b>The radar cannot run this.</b><ul class="plain">${c.problems.map(p => `<li>${esc(p)}</li>`).join("")}</ul></div>`;
    return;
  }
  const b = d.budget_ms, P = b.total / b.load, pc = v => (100 * v / P).toFixed(1) + "%";
  const lab = Object.entries(d.labels).map(([k, on]) => `<span class="chip ${on ? "on" : "off"}">${on ? "✓" : "✗"} ${k.replace("_", " ")}</span>`).join("");
  $("svcresult").innerHTML = `
    <div class="stats">
      <div><b>${(d.range_bin_m * 100).toFixed(1)} cm</b>distance step</div><div><b>${d.usable_range_m} m</b>usable distance</div>
      <div><b>${d.speed_bin_ms.toFixed(2)} m/s</b>speed step</div><div><b>±${d.max_speed_ms} m/s</b>fastest speed</div>
      <div><b>${d.frame_rate_hz} Hz</b>frames</div><div><b>${b.total.toFixed(0)} ms</b>age of a frame on arrival</div>
    </div>
    <div class="budget" title="One frame must fit its period. A frame that does not fit halts the radar until its reset switch is pressed.">
      <div class="bar"><span style="width:${pc(b.chirps)};background:#0072B2"></span><span style="width:${pc(b.processing)};background:#009E73"></span><span style="width:${pc(b.uart)};background:#E69F00"></span></div>
      <div class="limit" style="left:90%"></div>
    </div>
    <div class="legend"><span><i style="background:#0072B2"></i>chirps ${b.chirps} ms</span><span><i style="background:#009E73"></i>radar processing ${b.processing} ms</span>
      <span><i style="background:#E69F00"></i>UART output ${b.uart} ms (with 150 points)</span><span>free ${(P - b.total).toFixed(0)} ms of ${P.toFixed(0)} ms · limit 90 %</span></div>
    <div class="chips">${lab}</div>
    ${c.notes.length ? `<ul class="plain muted">${c.notes.map(n => `<li>${esc(n)}</li>`).join("")}</ul>` : ""}`;
  if (!S.rawMode) $("svcraw").value = c.config.cfg;
  $("svccurl").textContent = `curl -X PUT http://${location.host}/api/v1/config \\\n  -H 'content-type: application/json' \\\n  -d '${JSON.stringify(requestBody())}'`;
}

function scheduleValidate() { clearTimeout(S.checkTimer); S.checkTimer = setTimeout(() => validate().catch(e => deps.toast(e.message, true)), 120); }

async function loadService() {
  if (!S.caps) {
    S.caps = await (await fetch("/api/v1/capabilities")).json();
    $("svcpresets").innerHTML = S.caps.profiles.map(p => `<button class="ghost small" data-preset="${esc(p.name)}" title="${esc(p.title)}">${esc(p.name)}</button>`).join("");
    $("svcurls").innerHTML = snippet();
  }
  if (!S.spec) {
    const cur = S.hello?.config;
    S.spec = {...S.caps.spec.defaults, ...(cur?.origin === "designed" ? cur.spec : {})};
    renderDesigner();
  }
  scheduleValidate();
  openStream();
}

function snippet() {
  const h = location.host;
  return `<pre># labels once per second, as Server-Sent Events (reconnects and resumes by itself)
curl -N 'http://${h}/api/v1/events?types=labels,config'

# Python: every frame with points and tracks
import json, websockets, asyncio
async def main():
    async with websockets.connect('ws://${h}/api/v1/ws?types=frame,config') as ws:
        async for raw in ws:
            ev = json.loads(raw)            # a CloudEvent
            print(ev['sequence'], ev['type'], ev['data'].get('people'))
asyncio.run(main())</pre>
<p class="help">Descriptions for machines: <a href="/openapi.json" target="_blank">OpenAPI</a> (control), <a href="/api/v1/asyncapi.json" target="_blank">AsyncAPI</a> (stream), <a href="/docs" target="_blank">interactive reference</a>, <a href="/api/v1/capabilities" target="_blank">capabilities</a>.</p>`;
}

// ---- Service view: the stream inspector ------------------------------------------------------
function streamTypes() { return [...document.querySelectorAll("#svctypes input:checked")].map(i => i.value); }

function openStream() {
  S.es?.close();
  const types = streamTypes();
  if (!types.length || S.view !== "service") { S.es = null; return; }
  S.es = new EventSource(`/api/v1/events?types=${types.join(",")}`);
  for (const t of types) S.es.addEventListener(t, ev => onEvent(JSON.parse(ev.data), ev.data.length));
  S.es.onerror = () => { $("svcstate").textContent = "reconnecting…"; };
  S.es.onopen = () => { $("svcstate").textContent = "connected"; };
}

function onEvent(ev, bytes) {
  const seq = +ev.sequence, kind = ev.type.split(".")[2];
  S.counts[kind] = (S.counts[kind] || 0) + 1; S.rateN[kind] = (S.rateN[kind] || 0) + 1;
  S.lastSeq = seq;
  if (kind === "labels") S.labels = ev.data;
  if (S.paused) return;
  S.events.unshift({seq, kind, time: ev.time, bytes, data: ev.data});
  S.events.length = Math.min(S.events.length, 40);
  S.dirty = true;
}

function summary(e) {
  const d = e.data;
  if (e.kind === "labels") return `${d.scene} · people ${d.people} · tracks ${d.tracks.length} · still ${d.still.length} · ${d.quality.fps} fps`;
  if (e.kind === "frame") return `frame ${d.frame_number} · ${d.points.length} points · tracks ${d.tracks.length} · service ${d.service_ms ?? "–"} ms`;
  if (e.kind === "config") return `${d.name} (${d.origin}) · id ${d.id} · ${d.derived.frame_rate_hz} Hz`;
  return `up ${d.up} · ${d.mode} · ${d.error || "no error"}`;
}

function renderStream() {
  const now = performance.now();
  if (now - S.rateT > 2000) { for (const k in S.rateN) S.rate[k] = S.rateN[k] / ((now - S.rateT) / 1000); S.rateN = {}; S.rateT = now; }
  $("svcrates").innerHTML = Object.keys(S.counts).map(k => `<div><b>${(S.rate[k] ?? 0).toFixed(1)}/s</b>${k} (${S.counts[k]})</div>`).join("")
    + `<div><b>${S.lastSeq ?? "–"}</b>last sequence</div>`;
  $("svcevents").innerHTML = "<table><tr><th>Sequence</th><th>Type</th><th>Radar time</th><th>Bytes</th><th>Content</th></tr>" + S.events.map(e =>
    `<tr><td class="num">${e.seq}</td><td><span class="chip k-${e.kind}">${e.kind}</span></td><td class="num">${e.time.slice(11, 23)}</td><td class="num">${e.bytes}</td><td>${esc(summary(e))}</td></tr>`).join("") + "</table>";
  if (S.labels) $("svclabels").textContent = JSON.stringify(S.labels, null, 1);
}

// ---- wiring --------------------------------------------------------------------------------
export function initService(d) {
  deps = d;
  $("svcform").oninput = ev => {
    const k = ev.target.dataset.k; if (!k) return;
    if (ev.target.type === "checkbox") S.spec[k] = k === "clutter_removal" ? (ev.target.checked ? "firmware" : "host") : ev.target.checked;
    else { S.spec[k] = +ev.target.value; $("v-" + k).textContent = ev.target.value; }
    S.rawMode = false; scheduleValidate();
  };
  $("svcraw").oninput = () => { S.rawMode = true; scheduleValidate(); };
  $("svcpresets").onclick = d.act(async ev => {
    const b = ev.target.closest("button[data-preset]"); if (!b) return;
    await d.api("/api/v1/config", {method: "PUT", body: {profile: b.dataset.preset}});
    d.toast(`Switching the radar to ${b.dataset.preset}. The stream stays open and sends the new config.`);
  });
  $("svcapply").onclick = d.act(async () => {
    const r = await fetch("/api/v1/config", {method: "PUT", headers: {"content-type": "application/json", ...(d.token() ? {"x-radarscope-token": d.token()} : {})}, body: JSON.stringify(requestBody())});
    const j = await r.json();
    if (!r.ok) throw new Error((j.problems || [j.detail || j.title]).join(" "));
    d.toast(`Applied ${j.id}. The radar restarts (about 3 seconds).`);
  });
  $("svcreset").onclick = () => { S.spec = {...S.caps.spec.defaults}; S.rawMode = false; renderDesigner(); scheduleValidate(); };
  $("svctypes").onchange = openStream;
  $("svcpause").onclick = () => { S.paused = !S.paused; $("svcpause").textContent = S.paused ? "Resume" : "Pause"; };
  setInterval(() => { if (S.view === "service" && S.dirty && !document.hidden) { S.dirty = false; renderStream(); } }, 250);
  addEventListener("resize", () => { drawTracks(); drawWater(); });
  const read = ev => {
    if (!S.map) return null;
    const r = $("trackmap").getBoundingClientRect(), x = (ev.clientX - r.left - S.map.ox) / S.map.k, y = (S.map.oy - (ev.clientY - r.top)) / S.map.k;
    return {x, y, text: `${x.toFixed(2)} m sideways, ${y.toFixed(2)} m away · ${Math.hypot(x, y).toFixed(2)} m from the radar, ${(Math.atan2(x, y) * 180 / Math.PI).toFixed(1)}°`};
  };
  $("trackmap").onmousemove = ev => { const p = read(ev); if (p) $("trackxy").textContent = p.text + " · click to copy"; };
  $("trackmap").onclick = ev => { const p = read(ev); if (p) navigator.clipboard?.writeText(`${p.x.toFixed(2)}, ${p.y.toFixed(2)}`).then(() => d.toast(`Copied ${p.x.toFixed(2)}, ${p.y.toFixed(2)}`)).catch(() => {}); };
}

export function onRoute(view) {
  S.view = view;
  if (view === "service") loadService().catch(e => deps.toast(e.message, true));
  else { S.es?.close(); S.es = null; }
  if (view === "live") requestAnimationFrame(() => { drawTracks(); drawWater(); });
}

export function onHello(m) {
  S.hello = m; S.water = []; S.last = null;
  S.waterMax = Math.round(30 * m.frame_rate_hz);
  const c = m.config;
  if ($("waterhelp")) $("waterhelp").textContent = `Each column is one frame, the newest on the right. Each row is a radial speed: up = away from the radar, down = toward it. A bright cell = moving points at that speed (their summed signal). A walking person draws a band that swings as the limbs swing. Speed step ${m.speed_axis.step_ms.toFixed(2)} m/s; a point counts as moving from ${m.speed_axis.moving_from_ms} m/s.`;
  if (c && $("svcrunning")) $("svcrunning").innerHTML = `Running: <b>${esc(c.name)}</b> (${esc(c.origin)}), id <code>${esc(c.id)}</code>`;
  if (S.check) renderCheck();
}

export function onFrame(m) {
  S.last = m;
  if (m.doppler) { S.water.push(m.doppler); if (S.water.length > S.waterMax) S.water.shift(); }
  if (S.view !== "live" || document.hidden) return;
  // Drawn at once, not in an animation frame: the two canvases take under a millisecond, and this way
  // they never wait behind the 3D scene.
  const t0 = performance.now();
  drawTracks(); drawWater();
  const p = $("people"); if (p) p.textContent = m.scene === "scan" ? "–" : m.people;
  requestAnimationFrame(() => {
    S.paintLag.push(performance.now() - t0); if (S.paintLag.length > 60) S.paintLag.shift();
    drawLatency(m);
  });
}
