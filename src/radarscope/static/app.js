// radarscope single-page app. No build step: one ES module, plotly from /static/vendor.
/* global Plotly */
import * as svc from "/static/service.js";
import * as scan from "/static/scene3d.js";

const $ = id => document.getElementById(id);
const css = name => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c]));

const SCENES = {
  empty: {label: "Empty", text: "No person detected."},
  still_presence: {label: "Still presence", text: ""},
  still_breathing: {label: "Still person, breathing", text: ""},
  moving: {label: "Person moving", text: ""},
  scan: {label: "Room scan", text: "The room-scan profile is running. It collects static points for the Room view and does not classify people."},
};
const MAPHELP = {
  micro: "Slow motion (breathing band) over the last 24 s. A bright spot is something that stays in one place and moves a little: a still person. Colour: dB above the map's median. The radar is at the bottom centre.",
  activity: "Change from one frame to the next, smoothed over about 1 s. Bright while something moves. Colour: dB above the map's median. The radar is at the bottom centre.",
};
const RGHELP = {
  range_activity: "Each column is one second, the newest on the right. Each row is a distance from the radar. Bright = something changed at that distance in that second. A person who walks draws a slanted line: toward the radar it goes down, away it goes up.",
  range_micro: "Each column is one second, the newest on the right. Each row is a distance from the radar. Bright = slow motion (breathing band) at that distance. A person who sits still draws a level line. It is blank while somebody walks.",
};
const COLORMODES = {
  state: {help: "<b class=\"c-moving\">Orange</b> dots move (toward or away from the radar). Grey dots are static."},
  height: {help: "Colour = height of the dot relative to the radar (blue low, red high). Height is rough: 58° resolution.", idx: 2, scale: "RdBu", rev: true, min: -1.5, max: 1.5, title: "height (m)"},
  speed: {help: "Colour = speed toward (red) or away from (blue) the radar. The speed step is in the System view.", idx: 3, scale: "RdBu", rev: false, min: -2.5, max: 2.5, title: "radial speed (m/s)"},
  snr: {help: "Colour = signal strength of the dot over the noise (dB). Brighter is a stronger return.", idx: 4, scale: "Viridis", rev: false, min: 5, max: 25, title: "signal (dB)"},
};
const CAMERAS = {
  persp: {eye: {x: -0.35, y: -1.9, z: 0.9}, up: {x: 0, y: 0, z: 1}},
  top: {eye: {x: 0, y: -0.001, z: 1.9}, up: {x: 0, y: 1, z: 0}},
  radar: {eye: {x: 0, y: -2.3, z: 0.25}, up: {x: 0, y: 0, z: 1}},
  side: {eye: {x: -2.5, y: 0.2, z: 0.2}, up: {x: 0, y: 0, z: 1}},
};
const PLOTCFG = {displayModeBar: false, responsive: true};
const PRESENCE = "presence_8hz";  // the profile "back to presence" means
const RG_SECONDS = 180;
// Live 3D trace indices
const T = {points: 2, moving: 3, mover: 4, still: 5, trail: 6, body: 7, room: 8, ceiling: 9, walked: 10};

const state = {
  view: "live", hello: null, status: {}, last: null, trail: [], maps: {}, mapKind: "micro",
  timeline: [], events: [], recStarted: null, roomTimer: null, system: null, ws: null,
  colorMode: "state", rgKind: "range_activity", rg: {range_activity: [], range_micro: []},
  room: null, roomFetched: 0, breath: null,
};

// ---- helpers -----------------------------------------------------------------

function toast(msg, err = false) {
  const el = document.createElement("div");
  el.className = "toast" + (err ? " err" : "");
  el.textContent = msg;
  $("toasts").append(el);
  setTimeout(() => el.remove(), err ? 7000 : 3500);
}

// One dialog for confirmations, names and the access token. Resolves to the input text, true, or null on cancel.
function ask({title, text, ok = "OK", danger = false, input = null}) {
  const dlg = $("dlg");
  $("dlgtitle").textContent = title; $("dlgtext").textContent = text;
  $("dlgok").textContent = ok; $("dlgok").className = danger ? "rec" : "";
  $("dlginput").hidden = !input; $("dlginput").value = ""; $("dlginput").type = input === "secret" ? "password" : "text";
  return new Promise(resolve => {
    dlg.onclose = () => resolve(dlg.returnValue === "ok" ? (input ? $("dlginput").value.trim() : true) : null);
    dlg.showModal();
    if (input) $("dlginput").focus();
  });
}

const token = {
  get: () => { try { return localStorage.getItem("radarscope-token") || ""; } catch { return ""; } },
  set: v => { try { localStorage.setItem("radarscope-token", v); } catch { /* private mode: keep it for this call only */ } },
};

async function api(path, opts = {}, retried = false) {
  const init = {method: opts.method || "GET", headers: {}};
  if (init.method !== "GET" && token.get()) init.headers["x-radarscope-token"] = token.get();
  if (opts.body !== undefined) { init.headers["content-type"] = "application/json"; init.body = JSON.stringify(opts.body); }
  const r = await fetch(path, init);
  const data = await r.json().catch(() => ({}));
  if (r.status === 401 && !retried) {
    const t = await ask({title: "Access token needed", text: "This service accepts changes only with its access token. Viewing stays open. The token is kept in this browser.", ok: "Continue", input: "secret"});
    if (t === null) throw new Error("Cancelled: no token given.");
    token.set(t);
    return api(path, opts, true);
  }
  if (r.status === 401) { token.set(""); throw new Error("The access token is wrong."); }
  if (!r.ok) throw new Error(typeof data.detail === "string" ? data.detail : `${r.status} ${r.statusText}`);
  return data;
}

const act = fn => async ev => { ev?.preventDefault?.(); try { await fn(ev); } catch (e) { toast(e.message, true); } };

function layoutBase(extra = {}) {
  return {paper_bgcolor: "rgba(0,0,0,0)", plot_bgcolor: "rgba(0,0,0,0)", font: {color: css("--ink"), size: 12},
          margin: {l: 44, r: 10, t: 6, b: 36}, ...extra};
}
const axis = (title, extra = {}) => ({title: {text: title}, gridcolor: css("--line"), zerolinecolor: css("--line"), color: css("--muted"), ...extra});

function frustum(R) {
  const az = 60 * Math.PI / 180, el = 40 * Math.PI / 180, x = [], y = [], z = [], c = [];
  for (const sa of [-1, 1]) for (const se of [-1, 1]) {
    const p = [Math.cos(se * el) * Math.sin(sa * az) * R, Math.cos(se * el) * Math.cos(sa * az) * R, Math.sin(se * el) * R];
    c.push(p); x.push(0, p[0], null); y.push(0, p[1], null); z.push(0, p[2], null);
  }
  for (const [i, j] of [[0, 1], [1, 3], [3, 2], [2, 0]]) { x.push(c[i][0], c[j][0], null); y.push(c[i][1], c[j][1], null); z.push(c[i][2], c[j][2], null); }
  return {type: "scatter3d", mode: "lines", x, y, z, line: {color: css("--muted"), width: 2}, name: "field of view 120° × 80°", hoverinfo: "skip"};
}
const radarMark = () => ({type: "scatter3d", mode: "markers", x: [0], y: [0], z: [0], marker: {size: 5, color: css("--ink"), symbol: "diamond"}, name: "radar", hoverinfo: "name"});
const scene3d = (xr, zr) => ({
  aspectmode: "data", camera: CAMERAS.persp,
  xaxis: axis("sideways (m)", {range: xr, backgroundcolor: "rgba(0,0,0,0)"}),
  yaxis: axis("distance (m)", {range: [0, 5], backgroundcolor: "rgba(0,0,0,0)"}),
  zaxis: axis("height vs radar (m)", {range: zr, backgroundcolor: "rgba(0,0,0,0)"}),
});
// A level rectangle at height z, as a mesh.
const plane = (z, color, name, x0 = -3, x1 = 3, y0 = 0, y1 = 5) => ({
  type: "mesh3d", x: [x0, x1, x1, x0], y: [y0, y0, y1, y1], z: [z, z, z, z], i: [0, 0], j: [1, 2], k: [2, 3],
  color, opacity: 0.16, name, showlegend: true, hoverinfo: "name", flatshading: true,
});

// ---- router ------------------------------------------------------------------

function route() {
  const view = (location.hash.replace("#/", "") || "live").split("?")[0];
  state.view = ["live", "room", "recordings", "service", "system"].includes(view) ? view : "live";
  svc.onRoute(state.view);
  for (const a of document.querySelectorAll("#nav a")) a.classList.toggle("on", a.dataset.view === state.view);
  for (const s of document.querySelectorAll(".view")) s.hidden = s.id !== "view-" + state.view;
  clearInterval(state.roomTimer);
  if (state.view === "live") { drawEvents(); requestAnimationFrame(() => ["scene3d", "map", "breath", "radargram"].forEach(id => $(id).data && Plotly.Plots.resize(id))); }
  if (state.view === "room") { loadRoom(); state.roomTimer = setInterval(loadRoom, 4000); }
  if (state.view === "recordings") loadRecordings();
  if (state.view === "system") loadSystem();
}

// ---- top bar -----------------------------------------------------------------

function renderStatus() {
  const st = state.status, conn = $("conn");
  if (!state.ws || state.ws.readyState !== 1) { conn.className = "pill down"; conn.textContent = "Disconnected from the service"; }
  else if (!st.up) { conn.className = "pill down"; conn.textContent = st.error ? "Radar stream down" : "Starting the radar…"; }
  else if (st.mode === "replay") { conn.className = "pill replay"; conn.textContent = "Replay"; }
  else { conn.className = "pill live"; conn.textContent = "Live"; }
  const bits = [];
  if (st.mode === "replay" && st.replay_file) bits.push(st.replay_file);
  if (st.up) bits.push(`${st.fps} frames/s`);
  if (st.profile) bits.push(`profile ${st.profile}`);
  if (state.last) bits.push(`lost ${state.last.lost_frames}`);
  $("streaminfo").textContent = bits.join(" · ");
  $("backlive").hidden = st.mode !== "replay";
  const banner = $("banner");
  if (!st.up && st.error) { banner.hidden = false; banner.textContent = `The radar stream stopped: ${st.error}. The service tries again every 5 seconds.`; }
  else if (st.mode === "replay") { banner.hidden = false; banner.textContent = `You are watching a recording (${st.replay_file}), not the live radar. The view returns to the live radar when it ends.`; }
  else banner.hidden = true;

  const rec = !!st.recording;
  if (rec && !state.recStarted) state.recStarted = Date.now();
  if (!rec) state.recStarted = null;
  for (const b of [$("quickrec"), $("recbtn")]) b.classList.toggle("rec", rec);
  $("quickrec").textContent = rec ? "■ Stop recording" : "● Record";
  $("recbtn").textContent = rec ? "■ Stop recording" : "● Start recording";
  $("quickrec").disabled = $("recbtn").disabled = !rec && (st.mode !== "live" || !st.up);
  $("recstate").textContent = rec ? `Recording ${st.recording} · ${Math.round((Date.now() - state.recStarted) / 1000)} s` : "";
  $("roomscan").textContent = st.profile === "room_scan" ? "Back to presence profile" : "Start room scan (more points)";
}

async function toggleRecord(label, note) {
  if (state.status.recording) {
    const meta = await api("/api/record/stop", {method: "POST"});
    toast(`Saved ${meta.file} (${meta.frames} frames).`);
    if (state.view === "recordings") loadRecordings();
  } else {
    const r = await api("/api/record/start", {method: "POST", body: {label: label || "capture", note: note || ""}});
    toast(`Recording ${r.file}.`);
  }
}

// ---- live view ---------------------------------------------------------------

// An all-zero map on the full grid, so the axes are right before the first real map arrives.
const blankMap = () => Array.from({length: state.hello.grid.ny}, () => new Array(state.hello.grid.nx).fill(0));
// The still-person check needs 12 s of data. Until then "empty" is not a finding.
const warming = m => !m.ready && m.scene === "empty";
const rangeAxis = () => { const a = state.hello.range_axis; return Array.from({length: a.n}, (_, i) => +(a.first_m + i * a.step_m).toFixed(3)); };

function initLive() {
  const empty = (n, extra = {}) => ({type: "scatter3d", mode: "markers", x: [], y: [], z: [], name: n, ...extra});
  Plotly.newPlot("scene3d", [
    frustum(3), radarMark(),
    empty("static point", {marker: {size: 2.5, color: css("--s-empty"), opacity: 0.75}, hoverinfo: "skip"}),
    empty("moving point", {marker: {size: 3.5, color: css("--s-moving"), opacity: 0.85}, hoverinfo: "skip"}),
    empty("moving person", {mode: "markers+text", textposition: "top center", marker: {size: 9, color: css("--s-moving"), symbol: "circle"}}),
    empty("still person", {mode: "markers+text", textposition: "top center", marker: {size: 11, color: css("--s-still_breathing"), symbol: "square-open", line: {width: 3}}}),
    empty("path of the moving person (30 s)", {mode: "lines", line: {color: css("--s-moving"), width: 4}, opacity: 0.6, hoverinfo: "skip"}),
    empty("body extent (from the dots)", {mode: "lines", line: {color: css("--s-moving"), width: 14}, opacity: 0.45, hoverinfo: "skip"}),
    empty("room: steady reflectors", {marker: {size: 3, color: css("--accent"), opacity: 0.35, symbol: "diamond"}, hoverinfo: "skip"}),
    {...plane(0, css("--accent"), "room: ceiling candidate"), x: [], y: [], z: [], i: [], j: [], k: []},
    empty("room: walked before", {marker: {size: 4, symbol: "square", color: "#56B4E9", opacity: 0.12}, hoverinfo: "skip"}),
  ], layoutBase({margin: {l: 0, r: 0, t: 0, b: 0}, uirevision: "keep", legend: {x: 0, y: 1, font: {size: 11}, bgcolor: "rgba(0,0,0,0)"},
                 scene: scene3d([-3, 3], [-1.6, 2.2])}), PLOTCFG);

  const g = state.hello.grid, xs = [], ys = [];
  for (let i = 0; i < g.nx; i++) xs.push(+(g.x0 + i * g.step).toFixed(2));
  for (let j = 0; j < g.ny; j++) ys.push(+(g.y0 + j * g.step).toFixed(2));
  Plotly.newPlot("map", [
    {type: "heatmap", x: xs, y: ys, z: blankMap(), zmin: 0, zmax: 35, colorscale: "Viridis", colorbar: {title: {text: "dB over median", side: "right"}, thickness: 10, len: 0.9}, hovertemplate: "%{x} m, %{y} m: %{z} dB<extra></extra>"},
    {type: "scatter", mode: "lines", x: [], y: [], line: {color: "#fff", width: 2, dash: "dot"}, showlegend: false, hoverinfo: "skip"},
    {type: "scatter", mode: "markers+text", x: [], y: [], text: [], textposition: "top center", textfont: {color: "#fff", size: 12}, marker: {size: 16, color: "rgba(0,0,0,0)", line: {color: "#fff", width: 2}}, showlegend: false, hoverinfo: "skip"},
    {type: "scatter", mode: "markers", x: [0], y: [0], marker: {size: 9, color: "#fff", symbol: "diamond"}, showlegend: false, hoverinfo: "skip"},
  ], layoutBase({xaxis: axis("sideways (m)", {scaleanchor: "y", constrain: "domain"}), yaxis: axis("distance from the radar (m)")}), PLOTCFG);

  Plotly.newPlot("breath", [{type: "scatter", mode: "lines", x: [], y: [], line: {color: css("--accent"), width: 2}, hoverinfo: "skip"}],
    layoutBase({xaxis: axis("seconds before now"), yaxis: axis("motion (a.u.)", {range: [-1.1, 1.1]})}), PLOTCFG);

  Plotly.newPlot("radargram", [{type: "heatmap", x: [0], y: rangeAxis(), z: rangeAxis().map(() => [0]), zmin: 0, zmax: 35, colorscale: "Magma",
                                colorbar: {title: {text: "dB over median", side: "right"}, thickness: 10, len: 0.9}, hovertemplate: "%{x} s, %{y} m: %{z} dB<extra></extra>"}],
    layoutBase({xaxis: axis("seconds before now", {range: [-RG_SECONDS, 0]}), yaxis: axis("distance from the radar (m)")}), PLOTCFG);

  $("maphelp").textContent = MAPHELP[state.mapKind];
  $("rghelp").textContent = RGHELP[state.rgKind];
  setColorMode(state.colorMode);
  $("timelinelegend").innerHTML = Object.entries(SCENES).map(([k, v]) => `<span><i style="background:${css("--s-" + k)}"></i>${v.label}</span>`).join("") + "<span>last 5 minutes →</span>";
}

function setColorMode(mode) {
  state.colorMode = mode;
  const m = COLORMODES[mode];
  $("scenehelp").innerHTML = "One dot is one point the radar detected in the last 2 seconds. " + m.help +
    " The thick bar is a moving person's body as the dots show it, and the line is the path of the last 30 s. The diamond is the radar and the grey frame is its field of view. Drag to rotate.";
  if (!$("scene3d").data) return;
  const marker = mode === "state"
    ? {size: 2.5, color: css("--s-empty"), opacity: 0.75}
    : {size: 3.5, opacity: 0.9, color: [], colorscale: m.scale, reversescale: m.rev, cmin: m.min, cmax: m.max,
       colorbar: {title: {text: m.title, side: "right"}, thickness: 10, len: 0.5, x: 1.0}};
  Plotly.restyle("scene3d", {marker: [marker], name: [mode === "state" ? "static point" : "detected point"]}, [T.points]);
  Plotly.restyle("scene3d", {visible: [mode === "state" ? true : "legendonly"]}, [T.moving]);
}

function sceneSentence(m) {
  const t = m.targets[0];
  if (m.scene === "scan") return SCENES.scan.text;
  if (!m.ready && m.scene !== "moving") return "Collecting the first 12 seconds of data before the still-person check starts.";
  if (!t) return SCENES.empty.text;
  const where = `${t.range_m} m from the radar, ${Math.abs(t.azimuth_deg)}° ${t.azimuth_deg === 0 ? "ahead" : "off centre"}`;
  if (t.kind === "moving") return `Somebody moves about ${where}. (${t.strength} moving points in the last second.)`;
  const stay = t.dwell_s >= 60 ? ` for ${Math.round(t.dwell_s / 60)} min` : t.dwell_s ? ` for ${Math.round(t.dwell_s)} s` : "";
  // The repeating motion is often not at the strongest target (a leaning body: knees near, chest farther).
  const b = m.targets.find(x => x.breath_per_min);
  if (!b) return `Something stays ${where}${stay} and moves a little. No repeating pattern now.`;
  const at = b === t ? "there" : `${b.range_m} m from the radar (${(b.range_m - t.range_m).toFixed(1)} m behind the strongest return)`;
  return `Something stays ${where}${stay}. A repeating motion shows ${at}: ${b.breath_per_min} cycles per minute (repeat score ${b.breath_quality}). That fits breathing. It is not confirmed as breathing.`;
}

function drawEvents() {
  if (!state.events.length) { $("events").innerHTML = `<div class="empty">Nothing yet.</div>`; return; }
  $("events").innerHTML = "<table>" + state.events.slice(0, 12).map(e =>
    `<tr><td class="num">${new Date(e.t).toLocaleTimeString()}</td><td><i class="sw" style="background:${css("--s-" + e.scene)}"></i><b>${SCENES[e.scene].label}</b></td><td class="muted">${esc(e.text)}</td></tr>`).join("") + "</table>";
}

function onFrame(m) {
  state.last = m; state.status = m.status;
  svc.onFrame(m);
  if (m.ready || m.scene === "moving" || m.scene === "scan") {
    if (!state.events.length || state.events[0].scene !== m.scene) {
      const t = m.targets[0];
      state.events.unshift({t: Date.now(), scene: m.scene, text: t ? `${t.range_m} m, ${t.azimuth_deg}°` : ""});
      state.events.length = Math.min(state.events.length, 50);
      document.title = `${SCENES[m.scene].label} · radarscope`;
      if (state.view === "live") drawEvents();
    }
  }
  if (!warming(m)) state.timeline.push([Date.now(), m.scene]);
  while (state.timeline.length && state.timeline[0][0] < Date.now() - 300000) state.timeline.shift();
  state.trail.push(m.points); if (state.trail.length > 10) state.trail.shift();
  if (m.maps) {
    state.maps = {activity: m.maps.activity, micro: m.maps.micro || null}; state.breath = m.breath;
    const blank = () => new Array(state.hello.range_axis.n).fill(0);
    for (const k of ["range_activity", "range_micro"]) {
      state.rg[k].push(m.maps[k] || blank());
      if (state.rg[k].length > RG_SECONDS) state.rg[k].shift();
    }
  }
  if (m.frame_number % 5 === 0) renderStatus();
  if (state.view !== "live" || document.hidden) return;

  $("scenelabel").textContent = warming(m) ? "Starting…" : SCENES[m.scene].label;
  $("scenedot").style.background = warming(m) ? css("--line") : css("--s-" + m.scene);
  $("scenetext").textContent = sceneSentence(m);
  // The 3D scene is the slow picture (more so with a room scan in it). It draws after the frame is handled
  // and always from the newest frame, so a slow draw drops old frames and never queues them.
  // With the scan in it, one draw took about 40 ms in a browser without a graphics card: at most 4 per second then.
  if (!state.scenePending) {
    state.scenePending = true;
    const wait = $("scene3d").data?.length > 11 ? Math.max(0, 250 - (performance.now() - (state.sceneDrawn || 0))) : 0;
    setTimeout(() => { state.scenePending = false; state.sceneDrawn = performance.now(); if (state.last) drawScene(state.last); }, wait);
  }
  if (m.maps) { drawMap(); drawBreath(); drawTargets(m); drawTimeline(); drawRadargram(); }
  if ($("showroom").checked && Date.now() - state.roomFetched > 15000) refreshRoomOverlay();
}

function drawScene(m) {
  const S = [[], [], []], M = [[], [], []], C = [];
  const cm = COLORMODES[state.colorMode];
  for (const pts of state.trail) for (const p of pts) {
    const d = state.colorMode === "state" && p[5] ? M : S;
    d[0].push(p[0]); d[1].push(p[1]); d[2].push(p[2]);
    if (cm.idx !== undefined) C.push(p[cm.idx]);
  }
  const mv = m.targets.filter(t => t.kind === "moving"), sl = m.targets.filter(t => t.kind === "still");
  const tr = [[], [], []], body = [[], [], []];
  for (const t of mv) {
    for (const p of t.trail || []) { tr[0].push(p[0]); tr[1].push(p[1]); tr[2].push(p[2]); }
    tr[0].push(null); tr[1].push(null); tr[2].push(null);
    if (t.z_lo != null) { body[0].push(t.x, t.x, null); body[1].push(t.y, t.y, null); body[2].push(t.z_lo, t.z_hi, null); }
  }
  Plotly.restyle("scene3d", {
    x: [S[0], M[0], mv.map(t => t.x), sl.map(t => t.x), tr[0], body[0]],
    y: [S[1], M[1], mv.map(t => t.y), sl.map(t => t.y), tr[1], body[1]],
    z: [S[2], M[2], mv.map(t => t.z), sl.map(() => 0), tr[2], body[2]],
    text: [null, null, mv.map(() => "moving"), sl.map(t => t.breath_per_min ? t.breath_per_min + "/min" : "still"), null, null],
  }, [T.points, T.moving, T.mover, T.still, T.trail, T.body]);
  if (cm.idx !== undefined) Plotly.restyle("scene3d", {"marker.color": [C]}, [T.points]);
}

async function refreshRoomOverlay() {
  state.roomFetched = Date.now();
  let r;
  try { r = await api("/api/room"); } catch { return; }
  state.room = r;
  const on = $("showroom").checked;
  const rf = on ? r.reflectors : [], wk = on ? r.walked : [];
  Plotly.restyle("scene3d", {x: [rf.map(p => p.x), wk.map(v => v[0])], y: [rf.map(p => p.y), wk.map(v => v[1])], z: [rf.map(p => p.z), wk.map(v => v[2])]}, [T.room, T.walked]);
  const c = on && r.ceiling ? plane(r.ceiling.height_m) : {x: [], y: [], z: [], i: [], j: [], k: []};
  Plotly.restyle("scene3d", {x: [c.x], y: [c.y], z: [c.z], i: [c.i], j: [c.j], k: [c.k],
                             name: [r.ceiling ? `room: ceiling candidate, ${r.ceiling.height_m.toFixed(2)} m above the radar` : "room: ceiling candidate"]}, [T.ceiling]);
}

function drawMap() {
  // While somebody walks there is no still-people map: show the change map and say so.
  const noMicro = state.mapKind === "micro" && !state.maps.micro && state.maps.activity;
  const z = noMicro ? state.maps.activity : state.maps[state.mapKind], tg = state.last ? state.last.targets : [];
  $("maphelp").textContent = noMicro ? "Somebody moves, so the still-people map waits. This is the change map: " + MAPHELP.activity : MAPHELP[state.mapKind];
  Plotly.restyle("map", {z: [z || blankMap()]}, [0]);
  const tx = [], ty = [];
  for (const t of tg) if (t.trail) { for (const p of t.trail) { tx.push(p[0]); ty.push(p[1]); } tx.push(null); ty.push(null); }
  Plotly.restyle("map", {x: [tx], y: [ty]}, [1]);
  Plotly.restyle("map", {x: [tg.map(t => t.x)], y: [tg.map(t => t.y)], text: [tg.map(t => t.kind === "moving" ? "moving" : (t.breath_per_min ? t.breath_per_min + "/min" : "still"))]}, [2]);
}

function drawRadargram() {
  const cols = state.rg[state.rgKind], n = cols.length;
  if (!n) return;
  const rows = cols[0].length, z = Array.from({length: rows}, (_, r) => cols.map(c => c[r]));
  Plotly.restyle("radargram", {x: [cols.map((_, i) => i - (n - 1))], z: [z]}, [0]);
}

function drawBreath() {
  const b = state.breath;
  if (!b) { Plotly.restyle("breath", {x: [[]], y: [[]]}, [0]); $("breathtitle").textContent = "Slow motion: no still target now"; return; }
  const n = b.wave.length;
  Plotly.restyle("breath", {x: [b.wave.map((_, i) => -(n - 1 - i) * b.dt)], y: [b.wave]}, [0]);
  $("breathtitle").textContent = `Slow motion at ${b.range_m} m: ` + (b.rate ? `repeats ${b.rate} times per minute` : "no repeating pattern") +
    ` (repeat score ${b.quality}, needs ${state.hello.settings.acf_min})`;
}

function drawTargets(m) {
  if (!m.targets.length) { $("targets").innerHTML = `<div class="empty">No target.</div>`; return; }
  const body = t => t.z_lo == null ? "–" : `${t.z_lo} to ${t.z_hi} m, ${t.width} m wide`;
  $("targets").innerHTML = "<table><tr><th>What</th><th>Distance</th><th>Direction</th><th>Height span vs radar</th><th>Strength</th><th>Here for</th><th>Cycles/min</th></tr>" +
    m.targets.map(t => `<tr><td>${t.kind === "moving" ? "Moving person" : "Still target"}</td><td class="num">${t.range_m} m</td><td class="num">${t.azimuth_deg}°</td>
      <td class="num">${t.kind === "moving" ? body(t) : "unknown"}</td><td class="num">${t.kind === "moving" ? t.strength + " points/s" : t.strength + " dB"}</td>
      <td class="num">${t.dwell_s != null ? Math.round(t.dwell_s) + " s" : "–"}</td><td class="num">${t.breath_per_min ?? "–"}</td></tr>`).join("") + "</table>";
}

function drawTimeline() {
  const c = $("timeline"), w = c.clientWidth * devicePixelRatio, h = 22 * devicePixelRatio;
  if (c.width !== w) { c.width = w; c.height = h; }
  const ctx = c.getContext("2d"), now = Date.now(), span = 300000;
  ctx.clearRect(0, 0, w, h);
  for (let i = 0; i < state.timeline.length; i++) {
    const [t, s] = state.timeline[i], t1 = i + 1 < state.timeline.length ? state.timeline[i + 1][0] : now;
    ctx.fillStyle = css("--s-" + s);
    ctx.fillRect(w * (1 - (now - t) / span), 0, Math.max(1, w * (t1 - t) / span + 1), h);
  }
}

// ---- room view ---------------------------------------------------------------

const layerOn = name => document.querySelector(`#roomlayers input[data-layer="${name}"]`).checked;
const rad = d => d * Math.PI / 180;
const polar = (r, az, el) => [r * Math.cos(rad(el)) * Math.sin(rad(az)), r * Math.cos(rad(el)) * Math.cos(rad(az)), r * Math.sin(rad(el))];

// The arc a reflector can be anywhere on: 15 deg in azimuth and 58 deg in elevation at its range.
function resolutionCells(reflectors) {
  const x = [], y = [], z = [];
  const push = p => { x.push(p[0]); y.push(p[1]); z.push(p[2]); };
  for (const p of reflectors) {
    for (let a = -7.5; a <= 7.5; a += 2.5) push(polar(p.range_m, p.az_deg + a, p.el_deg));
    x.push(null); y.push(null); z.push(null);
    for (let e = -29; e <= 29; e += 5.8) push(polar(p.range_m, p.az_deg, Math.max(-89, Math.min(89, p.el_deg + e))));
    x.push(null); y.push(null); z.push(null);
  }
  return {type: "scatter3d", mode: "lines", x, y, z, line: {color: css("--muted"), width: 2}, opacity: 0.55,
          name: "resolution cell: the object is somewhere on this arc", hoverinfo: "skip"};
}

function roomTraces(r) {
  const traces = [];
  if (r.image && layerOn("image")) {
    const X = [], Y = [], Z = [];
    for (const rg of r.image.ranges) { X.push(r.image.sin.map(s => rg * s)); Y.push(r.image.sin.map(s => rg * Math.sqrt(1 - s * s))); Z.push(r.image.sin.map(() => 0)); }
    traces.push({type: "surface", x: X, y: Y, z: Z, surfacecolor: r.image.db, cmin: 0, cmax: 40, colorscale: "Viridis", opacity: 0.8, showlegend: true,
                 name: "floor image (no height)", hoverinfo: "skip", colorbar: {title: {text: "floor image, dB over median", side: "right"}, thickness: 10, len: 0.45, y: 0.22}});
  }
  if (layerOn("walked")) traces.push({type: "scatter3d", mode: "markers", x: r.walked.map(v => v[0]), y: r.walked.map(v => v[1]), z: r.walked.map(v => v[2]),
    marker: {size: 5, symbol: "square", color: "#56B4E9", opacity: 0.25}, name: `walked: a moving body was here (${r.walked.length})`, hoverinfo: "skip"});
  if (layerOn("dwell")) traces.push({type: "scatter3d", mode: "markers", x: r.dwell.map(v => v[0]), y: r.dwell.map(v => v[1]), z: r.dwell.map(() => 0.03),
    marker: {size: 9, symbol: "circle", color: r.dwell.map(v => Math.log10(v[2])), colorscale: "Greens", cmin: 1, cmax: 4, opacity: 0.9, line: {color: "#fff", width: 1}},
    name: `where people stay (${r.dwell.length} cells)`, text: r.dwell.map(v => `a still target for ${v[2] >= 120 ? Math.round(v[2] / 60) + " min" : v[2] + " s"} in total`), hoverinfo: "text"});
  if (r.ceiling && layerOn("ceiling")) traces.push(plane(r.ceiling.height_m, css("--accent"), `ceiling candidate, ${r.ceiling.height_m.toFixed(2)} m above the radar`, -3.5, 3.5));
  if (layerOn("cells")) traces.push(resolutionCells(r.reflectors));
  if (layerOn("reflectors")) traces.push({type: "scatter3d", mode: "markers", x: r.reflectors.map(p => p.x), y: r.reflectors.map(p => p.y), z: r.reflectors.map(p => p.z),
    marker: {size: r.reflectors.map(p => 4 + 6 * p.share), color: r.reflectors.map(p => p.snr), colorscale: "YlOrRd", cmin: 5, cmax: 20, line: {color: css("--ink"), width: 1},
             colorbar: {title: {text: "reflector signal (dB)", side: "right"}, thickness: 10, len: 0.4, y: 0.78}},
    name: `steady reflectors (${r.reflectors.length}) — click one to name it`, customdata: r.reflectors.map(p => [p.x, p.y, p.z]), meta: "reflectors",
    text: r.reflectors.map(p => `${p.range_m.toFixed(2)} m away · ${p.az_deg}° sideways, ${p.el_deg}° up · signal ${p.snr} dB · in ${Math.round(p.share * 100)} % of frames<br>click to name it`), hoverinfo: "text"});
  if (layerOn("names") && r.annotations.length) traces.push({type: "scatter3d", mode: "markers+text", x: r.annotations.map(a => a.x), y: r.annotations.map(a => a.y), z: r.annotations.map(a => a.z),
    text: r.annotations.map(a => a.label), textposition: "top center", textfont: {size: 13, color: css("--ink")},
    marker: {size: 6, color: css("--ink"), symbol: "x"}, name: "named places", hoverinfo: "text"});
  traces.push(frustum(4), radarMark());
  if (scan.present() && layerOn("scan")) traces.unshift(scan.trace({ceiling: layerOn("scanceiling"), back: layerOn("scanback"), pick: true}));
  if (state.picked) traces.push({type: "scatter3d", mode: "markers", x: [state.picked[0]], y: [state.picked[1]], z: [state.picked[2]],
    marker: {size: 7, color: "#ff2d95", symbol: "cross"}, name: "picked point", hoverinfo: "skip"});
  return traces;
}

// A click on the scan keeps that point: its coordinates in both frames, and three things to do with it.
function pickPoint(x, y, z) {
  state.picked = [x, y, z];
  const s = scan.toScan(x, y, z), f = v => v.toFixed(2), r = Math.hypot(x, y, z);
  $("picked").hidden = false;
  $("pickedtext").innerHTML = `<b>Picked point.</b> From the radar: ${f(x)} m sideways, ${f(y)} m away, ${f(z)} m up `
    + `(${f(r)} m, ${(Math.atan2(x, y) * 180 / Math.PI).toFixed(1)}° sideways, ${(Math.asin(z / Math.max(r, 1e-6)) * 180 / Math.PI).toFixed(1)}° up). `
    + `In the scan: <code>${f(s[0])}, ${f(s[1])}, ${f(s[2])}</code>`;
  Plotly.react("room3d", roomTraces(state.room), $("room3d").layout, PLOTCFG);
}

// ---- the room scan in both 3D views ------------------------------------------

const scanRanges = () => { const b = scan.bounds(); return {"scene.xaxis.range": b.x, "scene.yaxis.range": b.y, "scene.zaxis.range": b.z}; };

// Live: the scan is the last trace (index 11), added and removed as a whole.
function syncLiveScan() {
  const el = $("scene3d"); if (!el.data) return;
  if (el.data.length > 11) Plotly.deleteTraces(el, [11]);
  if (scan.present() && $("showscan").checked) { Plotly.addTraces(el, [scan.trace({opacity: 1})]); Plotly.relayout(el, scanRanges()); }
}

function syncScan() {
  const has = scan.present();
  for (const e of document.querySelectorAll(".scanonly")) e.hidden = !has;
  $("showscanbox").hidden = !has;
  if (!has) return;
  // The floor image is a flat sheet at the radar's height and hides the scan under it: off at first, once.
  if (!state.scanSeen) { state.scanSeen = true; document.querySelector('#roomlayers input[data-layer="image"]').checked = false; }
  const p = scan.pose();
  for (const i of document.querySelectorAll("#scanpose [data-pose]")) { if (i.type === "checkbox") i.checked = p[i.dataset.pose]; else if (document.activeElement !== i) i.value = p[i.dataset.pose]; }
  const s = scan.info();
  $("poseinfo").textContent = `${s.source}: ${s.vertices.toLocaleString()} points in ${(s.cell_m * 100).toFixed(0)} cm cells`;
  syncLiveScan();
  if (state.view === "room" && state.room) Plotly.react("room3d", roomTraces(state.room), {...$("room3d").layout, ...unflat(scanRanges())}, PLOTCFG);
}
const unflat = r => ({scene: {...$("room3d").layout.scene, xaxis: {...$("room3d").layout.scene.xaxis, range: r["scene.xaxis.range"]},
  yaxis: {...$("room3d").layout.scene.yaxis, range: r["scene.yaxis.range"]}, zaxis: {...$("room3d").layout.scene.zaxis, range: r["scene.zaxis.range"]}}});

async function loadRoom() {
  let r;
  try { r = await api("/api/room"); } catch { return; }
  if (state.view !== "room") return;
  state.room = r;
  const since = r.frames ? new Date(r.started_unix * 1000).toLocaleString([], {dateStyle: "medium", timeStyle: "short"}) : "–";
  const dur = r.seconds >= 3600 ? (r.seconds / 3600).toFixed(1) + " h" : r.seconds >= 120 ? Math.round(r.seconds / 60) + " min" : r.seconds + " s";
  $("roomstats").innerHTML = [["radar time in the model", dur], ["collecting since", since], ["steady reflectors", r.reflectors.length], ["walked cells", r.walked.length],
    ["places people stay", r.dwell.length], ["profile", esc(r.profile)]].map(([k, v]) => `<div><b>${v}</b>${k}</div>`).join("");
  $("roomfind").innerHTML = r.ceiling
    ? `<b>Ceiling candidate: ${r.ceiling.height_m.toFixed(2)} m above the radar</b> (${r.ceiling.reflectors} steady return${r.ceiling.reflectors > 1 ? "s" : ""} between ${r.ceiling.low_m.toFixed(2)} and ${r.ceiling.high_m.toFixed(2)} m, pointing ${r.ceiling.el_deg}° up, signal ${r.ceiling.snr} dB). Check it: measure from the radar board straight up to the ceiling.`
    : "";
  const cam = $("room3d").layout?.scene?.camera;
  const sc = scene3d([-3.5, 3.5], [-2, 2.4]); if (cam) sc.camera = cam;
  if (scan.present() && layerOn("scan")) { const b = scan.bounds(); sc.xaxis.range = b.x; sc.yaxis.range = b.y; sc.zaxis.range = b.z; }
  await Plotly.react("room3d", roomTraces(r), layoutBase({margin: {l: 0, r: 0, t: 0, b: 0}, uirevision: "room", legend: {x: 0, y: 1, font: {size: 11}, bgcolor: "rgba(0,0,0,0)"}, scene: sc}), PLOTCFG);
  if (!$("room3d").dataset.bound) {
    $("room3d").dataset.bound = "1";
    $("room3d").on("plotly_click", act(async ev => {
      const pt = ev.points && ev.points[0];
      if (pt && pt.data.meta === "scan") { pickPoint(pt.x, pt.y, pt.z); return; }
      if (!pt || pt.data.meta !== "reflectors") return;
      const [x, y, z] = pt.customdata;
      const label = await ask({title: "Name this place", text: `The reflector ${Math.hypot(x, y, z).toFixed(2)} m from the radar. Give it the name of the thing you know is there, for example "couch" or "back wall".`, ok: "Save name", input: "text"});
      if (!label) return;
      await api("/api/room/annotations", {method: "POST", body: {label, x, y, z}});
      toast(`Named "${label}".`); loadRoom();
    }));
  }
  $("roomnames").innerHTML = r.annotations.length
    ? "<table><tr><th>Name</th><th>Distance</th><th>Position (sideways, distance, height)</th><th></th></tr>" + r.annotations.map(a =>
        `<tr><td><b>${esc(a.label)}</b></td><td class="num">${Math.hypot(a.x, a.y, a.z).toFixed(2)} m</td><td class="num">${a.x}, ${a.y}, ${a.z} m</td>
         <td class="num"><button class="small danger" data-unname="${a.id}" data-label="${esc(a.label)}">Remove</button></td></tr>`).join("") + "</table>"
    : `<div class="empty">No names yet. Click a reflector in the 3D view to say what it is.</div>`;
}

// ---- recordings view ---------------------------------------------------------

const fmtTime = u => u ? new Date(u * 1000).toLocaleString([], {dateStyle: "medium", timeStyle: "short"}) : "unknown";
const fmtBytes = b => b > 1e9 ? (b / 1e9).toFixed(2) + " GB" : b > 1e6 ? (b / 1e6).toFixed(1) + " MB" : Math.round(b / 1e3) + " kB";
const fmtLen = s => !s ? "–" : s >= 120 ? Math.round(s / 60) + " min" : s + " s";

async function loadArchive() {
  const a = await api("/api/archive").catch(e => { toast(e.message, true); return null; });
  if (!a) return;
  if (!a.enabled) { $("arcstate").textContent = "Off. The service keeps a frame only while a recording runs. Set [archive] enabled = true in the service config to keep every frame."; $("arclist").innerHTML = ""; return; }
  $("arcstate").innerHTML = `The service stores every frame of the live sensor, one file per ${a.segment_minutes} minutes: ${a.segments} files, ${fmtBytes(a.bytes)}.
    It removes the oldest files when the archive is older than ${a.max_days} days, larger than ${a.max_gb} GB, or when the disk has less than ${a.min_free_gb} GB free
    (now ${fmtBytes(a.free_bytes ?? 0)} free, ${a.removed} files removed since the service started).
    ${a.writing ? `It writes <b>${esc(a.writing)}</b> now.` : "It writes no file now."} ${a.error ? `<b>Last write error: ${esc(a.error)}</b>` : ""}`;
  $("arclist").innerHTML = !a.items.length ? `<div class="empty">No closed file yet. The first file closes at the next full segment.</div>` :
    "<table><tr><th>Started</th><th>Length</th><th>Frames</th><th>Profile</th><th>Size</th><th></th></tr>" +
    a.items.map(r => `<tr><td class="num">${fmtTime(r.started_unix)}</td><td class="num">${fmtLen(r.seconds)}</td><td class="num">${r.frames ?? "–"}</td>
      <td>${esc(r.profile)}</td><td class="num">${fmtBytes(r.bytes)}</td>
      <td class="num"><button class="small" data-act="analyze" data-name="${esc(r.name)}">Summary</button>
        <button class="small ghost" data-act="replay" data-name="${esc(r.name)}">Replay</button>
        <a href="/api/recordings/${encodeURIComponent(r.name)}/file"><button class="small ghost">Download</button></a>
        <button class="small danger" data-act="delete" data-name="${esc(r.name)}" data-label="${esc(r.name)}">Delete</button></td></tr>`).join("") +
    `</table>${a.segments - (a.writing ? 1 : 0) > a.items.length ? `<p class="help">The newest ${a.items.length} files. All files are in ${esc(a.dir)} on the radar host.</p>` : ""}`;
}

async function loadRecordings() {
  loadArchive();
  const list = await api("/api/recordings").catch(e => { toast(e.message, true); return []; });
  if (!list.length) { $("reclist").innerHTML = `<div class="empty">No recording yet. Give a label above and start one.</div>`; return; }
  $("reclist").innerHTML = "<table><tr><th>Label</th><th>Started</th><th>Length</th><th>Frames</th><th>Profile</th><th>Size</th><th></th></tr>" +
    list.map(r => `<tr><td><b>${esc(r.label || r.name)}</b><div class="muted">${esc(r.note || (r.has_sidecar ? "" : "no note file"))}</div></td>
      <td class="num">${fmtTime(r.started_unix)}</td><td class="num">${r.seconds ? r.seconds + " s" : "–"}</td><td class="num">${r.frames ?? "–"}</td>
      <td>${esc(r.profile)}</td><td class="num">${fmtBytes(r.bytes)}</td>
      <td class="num"><button class="small" data-act="analyze" data-name="${esc(r.name)}">Summary</button>
        <button class="small ghost" data-act="replay" data-name="${esc(r.name)}">Replay</button>
        <a href="/api/recordings/${encodeURIComponent(r.name)}/file"><button class="small ghost">Download</button></a>
        <button class="small danger" data-act="delete" data-name="${esc(r.name)}" data-label="${esc(r.label || r.name)}">Delete</button></td></tr>`).join("") + "</table>";
}

function renderAnalysis(a) {
  const bar = Object.entries(a.scene_share).map(([k, v]) => `<span title="${SCENES[k]?.label}: ${Math.round(v * 100)} %" style="width:${v * 100}%;background:${css("--s-" + k)}"></span>`).join("");
  const shares = Object.entries(a.scene_share).map(([k, v]) => `<span><i style="background:${css("--s-" + k)}"></i>${SCENES[k]?.label || k} ${Math.round(v * 1000) / 10} %</span>`).join("");
  const br = a.breath_per_min_p10_p50_p90;
  $("analysis").innerHTML = `<div class="card"><h2>Summary of ${esc(a.file)}</h2>
    <div class="stats"><div><b>${a.seconds} s</b>length</div><div><b>${a.frames}</b>frames</div><div><b>${a.lost_frames}</b>lost frames</div>
      <div><b>${a.still_range_m_median ?? "–"}${a.still_range_m_median ? " m" : ""}</b>still target, median distance</div>
      <div><b>${br ? br[1] + "/min" : "none"}</b>repeating motion (median)</div></div>
    <div class="bar">${bar || ""}</div><div class="legend">${shares || "The recording is shorter than the 12 s the classifier needs."}</div>
    <p class="help">Share of the classified frames per scene. The first 12 seconds are not classified. ${br ? `Repeating-motion rate, 10th to 90th percentile: ${br[0]} to ${br[2]} per minute over ${a.breath_estimates} one-second updates (repeat score ${a.breath_quality_median}).` : "No update reached the repeat score that a breathing rate needs."}</p></div>`;
}

// ---- system view -------------------------------------------------------------

async function loadSystem() {
  const s = state.system = await api("/api/system").catch(e => { toast(e.message, true); return null; });
  if (!s) return;
  $("version").textContent = "version " + s.version;
  $("authnote").textContent = s.token_required
    ? "Anyone who reaches this port can view the stream. Recording, replay, profile switch and delete need the access token."
    : "Anyone who reaches this port can view the stream, record, replay and delete. Set an access token in the service config to protect changes.";
  const st = s.status, kv = rows => "<table>" + rows.map(([k, v]) => `<tr><th>${k}</th><td>${v}</td></tr>`).join("") + "</table>";
  $("sysstream").innerHTML = kv([["Source", esc(st.source)], ["Mode", st.mode], ["Frames arrive", st.up ? "yes" : "no"], ["Frame rate", st.fps + " per second"],
    ["Lost frames", state.last ? state.last.lost_frames : "–"], ["Damaged packets", st.bad_packets], ["Last error", esc(st.error || "none")],
    ["Frames since service start", s.counters.frames], ["Stream starts / errors", `${s.counters.stream_starts} / ${s.counters.stream_errors}`],
    ["Service version", esc(s.version)], ["Changes need a token", s.token_required ? "yes" : "no"],
    ["Recordings folder", esc(s.recording_dir)], ["Recording now", esc(st.recording || "no")],
    ["Continuous archive", s.archive.enabled ? `${s.archive.segments} files, ${fmtBytes(s.archive.bytes)}, limits ${s.archive.max_days} days / ${s.archive.max_gb} GB${s.archive.error ? ", write error: " + esc(s.archive.error) : ""}` : "off"]]);
  $("profilesel").innerHTML = s.profiles.map(p => `<option value="${esc(p.name)}" ${p.name === s.profile.name ? "selected" : ""}>${esc(p.title)}</option>`).join("");
  $("sysprofile").innerHTML = kv([["Running", esc(s.profile.name)], ["Distance resolution", (s.profile.range_bin_m * 100).toFixed(1) + " cm"],
    ["Frame period", s.profile.frame_period_s * 1000 + " ms"], ["Maximum distance", s.profile.max_range_m + " m"], ["Speed step", s.profile.derived.speed_bin_ms.toFixed(2) + " m/s (one Doppler bin)"],
    ["Fastest speed", "±" + s.profile.derived.max_speed_ms + " m/s"],
    ["One frame on the radar", `${s.profile.derived.budget_ms.chirps} ms chirps + ${s.profile.derived.budget_ms.processing} ms processing + up to ${s.profile.derived.budget_ms.uart} ms UART`],
    ["Radar now", state.last?.radar ? `${state.last.radar.temp_c} °C, ${state.last.radar.uart_ms} ms UART, ${state.last.radar.slack_ms} ms free per frame` : "–"]]);
  $("profiletext").textContent = s.profile.text;
  const c = s.settings;
  $("sysrules").innerHTML = "<table><tr><th>Scene</th><th>Rule</th></tr>" + [
    ["Person moving", `At least ${c.moving_points_min} moving points (speed ≥ ${c.point_speed_min} m/s, distance ≥ ${c.r_min_m} m) in the last second.`],
    ["Still person, breathing", `No mover for ${c.quiet_s} s, a spot in the slow-motion map at least ${c.micro_db} dB over the median, and its motion repeats (score ≥ ${c.acf_min}).`],
    ["Still presence", "The same spot, but the motion does not repeat."],
    ["Empty", "None of these."],
    ["Room scan", "The room-scan profile runs. No classification."],
  ].map(([a, b]) => `<tr><td><b>${a}</b></td><td>${b}</td></tr>`).join("") + "</table>" +
    `<p class="help">The thresholds come from one evening of captures in one room. Treat them as provisional.</p>`;
}

async function useProfile(name) {
  await api("/api/live", {method: "POST", body: {profile: name}});
  toast(`Switching the radar to ${name}. This takes about 3 seconds.`);
}

// ---- socket ------------------------------------------------------------------

function connect() {
  const ws = state.ws = new WebSocket((location.protocol === "https:" ? "wss://" : "ws://") + location.host + "/ws");
  ws.onmessage = ev => {
    const m = JSON.parse(ev.data);
    if (m.type === "hello") {
      const first = !state.hello;
      state.hello = m; state.status = m.status; state.trail = []; state.maps = {}; state.breath = null; state.last = null;
      state.rg = {range_activity: [], range_micro: []};
      svc.onHello(m);
      if (first) { initLive(); refreshRoomOverlay(); scan.load().catch(() => {}); }
      renderStatus();
      if (state.view === "system") loadSystem();
    } else if (m.type === "frame") onFrame(m);
    else if (m.type === "status") { state.status = m.status; renderStatus(); }
  };
  ws.onclose = () => { renderStatus(); setTimeout(connect, 2000); };
  ws.onopen = renderStatus;
}

// ---- events ------------------------------------------------------------------

function segmented(el, attr, fn) {
  el.onclick = ev => {
    const b = ev.target.closest("button"); if (!b) return;
    for (const x of el.children) x.classList.toggle("on", x === b);
    fn(b.dataset[attr]);
  };
}

addEventListener("hashchange", route);
$("quickrec").onclick = act(() => toggleRecord($("reclabel").value || "quick", $("recnote").value));
$("recform").onsubmit = act(() => toggleRecord($("reclabel").value, $("recnote").value));
svc.initService({api, toast, act, token: token.get});
scan.onChange(syncScan);
$("showscan").onchange = syncLiveScan;
$("scanpose").oninput = ev => {
  const k = ev.target.dataset.pose; if (!k) return;
  const v = ev.target.type === "checkbox" ? ev.target.checked : parseFloat(ev.target.value);
  if (typeof v === "number" && !Number.isFinite(v)) return;
  $("posesave").disabled = false;
  scan.setPose({...scan.pose(), [k]: v});
};
$("pickcopy").onclick = act(async () => {
  const [x, y, z] = state.picked, s = scan.toScan(x, y, z);
  await navigator.clipboard.writeText(JSON.stringify({radar: {x: +x.toFixed(3), y: +y.toFixed(3), z: +z.toFixed(3)}, scan: {x: +s[0].toFixed(3), y: +s[1].toFixed(3), z: +s[2].toFixed(3)}}));
  toast("Coordinates copied.");
});
$("pickname").onclick = act(async () => {
  const label = await ask({title: "Name this place", text: "The name shows in the Room view at the picked point.", ok: "Save name", input: "text"});
  if (!label) return;
  const [x, y, z] = state.picked;
  await api("/api/room/annotations", {method: "POST", body: {label, x: +x.toFixed(2), y: +y.toFixed(2), z: +z.toFixed(2)}});
  toast(`Named "${label}".`); loadRoom();
});
$("pickradar").onclick = () => {
  const [x, y, z] = state.picked, s = scan.toScan(x, y, z);
  state.picked = null; $("picked").hidden = true; $("posesave").disabled = false;
  scan.setPose({...scan.pose(), x: +s[0].toFixed(2), y: +s[1].toFixed(2), z: +s[2].toFixed(2)});
  toast("The radar is now at the picked point. Check the picture, then save the pose.");
};
$("posesave").onclick = act(async () => {
  await api("/api/scene/pose", {method: "PUT", body: scan.pose()});
  $("posesave").disabled = true; toast("Pose saved. Every viewer sees it after a reload.");
});
$("backlive").onclick = act(() => api("/api/live", {method: "POST", body: {profile: PRESENCE}}));
$("recrefresh").onclick = act(loadRecordings);
$("roomreset").onclick = act(async () => {
  const yes = await ask({title: "Reset the room model?", text: "Everything the radar collected about the room in this profile is removed. The names you gave stay.", ok: "Reset", danger: true});
  if (!yes) return;
  await api("/api/room/reset", {method: "POST"}); toast("Room model reset."); loadRoom();
});
$("roomscan").onclick = act(() => useProfile(state.status.profile === "room_scan" ? PRESENCE : "room_scan"));
$("profileapply").onclick = act(() => useProfile($("profilesel").value));
$("colormode").onchange = ev => { setColorMode(ev.target.value); if (state.last) drawScene(state.last); };
$("showroom").onchange = () => refreshRoomOverlay();
$("roomlayers").onchange = () => { if (state.room) Plotly.react("room3d", roomTraces(state.room), $("room3d").layout, PLOTCFG); };
segmented($("mapsel"), "map", k => { state.mapKind = k; $("maphelp").textContent = MAPHELP[k]; if (state.hello) drawMap(); });
segmented($("rgsel"), "rg", k => { state.rgKind = k; $("rghelp").textContent = RGHELP[k]; if (state.hello) drawRadargram(); });
for (const el of document.querySelectorAll(".seg[data-cam]")) segmented(el, "eye", k => { if ($(el.dataset.cam).data) Plotly.relayout(el.dataset.cam, {"scene.camera": CAMERAS[k]}); });
$("roomnames").onclick = act(async ev => {
  const b = ev.target.closest("button[data-unname]"); if (!b) return;
  await api(`/api/room/annotations/${b.dataset.unname}`, {method: "DELETE"});
  toast(`Removed the name "${b.dataset.label}".`); loadRoom();
});
$("reclist").onclick = $("arclist").onclick = act(async ev => {
  const b = ev.target.closest("button[data-act]"); if (!b) return;
  const name = encodeURIComponent(b.dataset.name);
  if (b.dataset.act === "analyze") { $("analysis").innerHTML = `<div class="card muted">Reading the recording…</div>`; renderAnalysis(await api(`/api/recordings/${name}/analysis`)); }
  if (b.dataset.act === "delete") {
    const yes = await ask({title: `Delete "${b.dataset.label}"?`, text: "The recording and its note are removed from the radar host. This cannot be undone.", ok: "Delete", danger: true});
    if (!yes) return;
    await api(`/api/recordings/${name}`, {method: "DELETE"});
    toast("Recording deleted."); $("analysis").innerHTML = ""; loadRecordings();
  }
  if (b.dataset.act === "replay") { await api(`/api/recordings/${name}/replay`, {method: "POST"}); toast("Replay starts. The Live view now shows the recording."); location.hash = "#/live"; }
});
addEventListener("keydown", ev => {
  if (ev.key.toLowerCase() === "r" && !ev.metaKey && !ev.ctrlKey && !/INPUT|SELECT|TEXTAREA/.test(document.activeElement.tagName) && !$("dlg").open) $("quickrec").click();
});
setInterval(() => { if (state.status.recording) renderStatus(); }, 1000);

route();
connect();
api("/api/system").then(s => { $("version").textContent = "version " + s.version; }).catch(() => {});
