// radarscope single-page app. No build step: one ES module, plotly from /static/vendor.
/* global Plotly */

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
const PLOTCFG = {displayModeBar: false, responsive: true};

const state = {
  view: "live", hello: null, status: {}, last: null, trail: [], maps: {}, mapKind: "micro",
  timeline: [], events: [], recStarted: null, roomTimer: null, roomCamera: null, system: null, ws: null,
};

// ---- helpers -----------------------------------------------------------------

function toast(msg, err = false) {
  const el = document.createElement("div");
  el.className = "toast" + (err ? " err" : "");
  el.textContent = msg;
  $("toasts").append(el);
  setTimeout(() => el.remove(), err ? 7000 : 3500);
}

// One dialog for confirmations and for the access token. Resolves to the input text, true, or null on cancel.
function ask({title, text, ok = "OK", danger = false, input = false}) {
  const dlg = $("dlg");
  $("dlgtitle").textContent = title; $("dlgtext").textContent = text;
  $("dlgok").textContent = ok; $("dlgok").className = danger ? "rec" : "";
  $("dlginput").hidden = !input; $("dlginput").value = "";
  return new Promise(resolve => {
    dlg.onclose = () => resolve(dlg.returnValue === "ok" ? (input ? $("dlginput").value : true) : null);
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
    const t = await ask({title: "Access token needed", text: "This service accepts changes only with its access token. Viewing stays open. The token is kept in this browser.", ok: "Continue", input: true});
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
const scene3d = camera => ({
  aspectmode: "data", camera,
  xaxis: axis("sideways (m)", {range: [-3, 3], backgroundcolor: "rgba(0,0,0,0)"}),
  yaxis: axis("distance (m)", {range: [0, 5], backgroundcolor: "rgba(0,0,0,0)"}),
  zaxis: axis("height vs radar (m)", {range: [-1.6, 1.6], backgroundcolor: "rgba(0,0,0,0)"}),
});

// ---- router ------------------------------------------------------------------

function route() {
  const view = (location.hash.replace("#/", "") || "live").split("?")[0];
  state.view = ["live", "room", "recordings", "system"].includes(view) ? view : "live";
  for (const a of document.querySelectorAll("#nav a")) a.classList.toggle("on", a.dataset.view === state.view);
  for (const s of document.querySelectorAll(".view")) s.hidden = s.id !== "view-" + state.view;
  clearInterval(state.roomTimer);
  if (state.view === "live") { drawEvents(); requestAnimationFrame(() => ["scene3d", "map", "breath"].forEach(id => $(id).data && Plotly.Plots.resize(id))); }
  if (state.view === "room") { loadRoom(); state.roomTimer = setInterval(loadRoom, 3000); }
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
  const scan = st.profile === "room_scan";
  $("roomscan").textContent = scan ? "Back to presence profile" : "Start room scan (more points)";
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

function initLive() {
  const empty = n => ({type: "scatter3d", mode: "markers", x: [], y: [], z: [], name: n});
  Plotly.newPlot("scene3d", [
    frustum(3), radarMark(),
    {...empty("static point"), marker: {size: 2.5, color: css("--s-empty"), opacity: 0.7}, hoverinfo: "skip"},
    {...empty("moving point"), marker: {size: 3.5, color: css("--s-moving"), opacity: 0.85}, hoverinfo: "skip"},
    {...empty("classified: moving person"), mode: "markers+text", textposition: "top center", marker: {size: 12, color: css("--s-moving"), symbol: "circle-open", line: {width: 3}}},
    {...empty("classified: still person"), mode: "markers+text", textposition: "top center", marker: {size: 12, color: css("--s-still_breathing"), symbol: "square-open", line: {width: 3}}},
  ], layoutBase({margin: {l: 0, r: 0, t: 0, b: 0}, uirevision: "keep", legend: {x: 0, y: 1, font: {size: 11}, bgcolor: "rgba(0,0,0,0)"},
                 scene: scene3d({eye: {x: -0.3, y: -1.9, z: 0.9}})}), PLOTCFG);

  const g = state.hello.grid, xs = [], ys = [];
  for (let i = 0; i < g.nx; i++) xs.push(+(g.x0 + i * g.step).toFixed(2));
  for (let j = 0; j < g.ny; j++) ys.push(+(g.y0 + j * g.step).toFixed(2));
  Plotly.newPlot("map", [
    {type: "heatmap", x: xs, y: ys, z: blankMap(), zmin: 0, zmax: 35, colorscale: "Viridis", colorbar: {title: {text: "dB over median", side: "right"}, thickness: 10, len: 0.9}, hovertemplate: "%{x} m, %{y} m: %{z} dB<extra></extra>"},
    {type: "scatter", mode: "markers+text", x: [], y: [], text: [], textposition: "top center", textfont: {color: "#fff", size: 12}, marker: {size: 16, color: "rgba(0,0,0,0)", line: {color: "#fff", width: 2}}, showlegend: false, hoverinfo: "skip"},
    {type: "scatter", mode: "markers", x: [0], y: [0], marker: {size: 9, color: "#fff", symbol: "diamond"}, showlegend: false, hoverinfo: "skip"},
  ], layoutBase({xaxis: axis("sideways (m)", {scaleanchor: "y", constrain: "domain"}), yaxis: axis("distance from the radar (m)")}), PLOTCFG);

  Plotly.newPlot("breath", [{type: "scatter", mode: "lines", x: [], y: [], line: {color: css("--accent"), width: 2}, hoverinfo: "skip"}],
    layoutBase({xaxis: axis("seconds before now"), yaxis: axis("motion (a.u.)", {range: [-1.1, 1.1]})}), PLOTCFG);

  $("maphelp").textContent = MAPHELP[state.mapKind];
  $("timelinelegend").innerHTML = Object.entries(SCENES).map(([k, v]) => `<span><i style="background:${css("--s-" + k)}"></i>${v.label}</span>`).join("") + "<span>last 5 minutes →</span>";
}

function sceneSentence(m) {
  const t = m.targets[0];
  if (m.scene === "scan") return SCENES.scan.text;
  if (!m.ready && m.scene !== "moving") return "Collecting the first 12 seconds of data before the still-person check starts.";
  if (!t) return SCENES.empty.text;
  const where = `${t.range_m} m from the radar, ${Math.abs(t.azimuth_deg)}° ${t.azimuth_deg === 0 ? "ahead" : "off centre"}`;
  if (t.kind === "moving") return `Somebody moves about ${where}. (${t.strength} moving points in the last second.)`;
  if (t.breath_per_min) return `Somebody stays ${where} and a repeating motion shows: ${t.breath_per_min} cycles per minute (repeat score ${t.breath_quality}).`;
  return `Something stays ${where} and moves a little. No repeating breathing pattern (the radar did not detect breathing in tests).`;
}

function drawEvents() {
  if (!state.events.length) { $("events").innerHTML = `<div class="empty">Nothing yet.</div>`; return; }
  $("events").innerHTML = "<table>" + state.events.slice(0, 12).map(e =>
    `<tr><td class="num">${new Date(e.t).toLocaleTimeString()}</td><td><i class="sw" style="background:${css("--s-" + e.scene)}"></i><b>${SCENES[e.scene].label}</b></td><td class="muted">${esc(e.text)}</td></tr>`).join("") + "</table>";
}

function onFrame(m) {
  state.last = m; state.status = m.status;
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
  if (m.maps) { state.maps = {activity: m.maps.activity, micro: m.maps.micro || null}; state.breath = m.breath; }
  if (m.frame_number % 5 === 0) renderStatus();
  if (state.view !== "live" || document.hidden) return;

  $("scenelabel").textContent = warming(m) ? "Starting…" : SCENES[m.scene].label;
  $("scenedot").style.background = warming(m) ? css("--line") : css("--s-" + m.scene);
  $("scenetext").textContent = sceneSentence(m);

  const S = [[], [], []], M = [[], [], []];
  for (const pts of state.trail) for (const p of pts) { const d = p[5] ? M : S; d[0].push(p[0]); d[1].push(p[1]); d[2].push(p[2]); }
  const mv = m.targets.filter(t => t.kind === "moving"), sl = m.targets.filter(t => t.kind === "still");
  Plotly.restyle("scene3d", {
    x: [S[0], M[0], mv.map(t => t.x), sl.map(t => t.x)], y: [S[1], M[1], mv.map(t => t.y), sl.map(t => t.y)],
    z: [S[2], M[2], mv.map(t => t.z), sl.map(() => 0)],
    text: [null, null, mv.map(() => "moving"), sl.map(t => t.breath_per_min ? t.breath_per_min + "/min" : "still")],
  }, [2, 3, 4, 5]);

  if (m.maps) { drawMap(); drawBreath(); drawTargets(m); drawTimeline(); }
}

function drawMap() {
  const z = state.maps[state.mapKind], tg = state.last ? state.last.targets : [];
  Plotly.restyle("map", {z: [z || blankMap()]}, [0]);
  Plotly.restyle("map", {x: [tg.map(t => t.x)], y: [tg.map(t => t.y)], text: [tg.map(t => t.kind === "moving" ? "moving" : (t.breath_per_min ? t.breath_per_min + "/min" : "still"))]}, [1]);
}

function drawBreath() {
  const b = state.breath;
  if (!b) { Plotly.restyle("breath", {x: [[]], y: [[]]}, [0]); $("breathtitle").textContent = "Chest motion: no still target now"; return; }
  const n = b.wave.length;
  Plotly.restyle("breath", {x: [b.wave.map((_, i) => -(n - 1 - i) * b.dt)], y: [b.wave]}, [0]);
  $("breathtitle").textContent = `Chest motion at ${b.range_m} m: ` + (b.rate ? `${b.rate} per minute` : "no repeating pattern") +
    ` (repeat score ${b.quality}, needs ${state.hello.settings.acf_min})`;
}

function drawTargets(m) {
  if (!m.targets.length) { $("targets").innerHTML = `<div class="empty">No target.</div>`; return; }
  $("targets").innerHTML = "<table><tr><th>What</th><th>Distance</th><th>Direction</th><th>Height</th><th>Strength</th><th>Cycles/min</th></tr>" +
    m.targets.map(t => `<tr><td>${t.kind === "moving" ? "Moving person" : "Still target"}</td><td class="num">${t.range_m} m</td><td class="num">${t.azimuth_deg}°</td>
      <td class="num">${t.z == null ? "unknown" : t.z + " m"}</td><td class="num">${t.kind === "moving" ? t.strength + " points/s" : t.strength + " dB"}</td>
      <td class="num">${t.breath_per_min ?? "–"}</td></tr>`).join("") + "</table>";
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

async function loadRoom() {
  let r;
  try { r = await api("/api/room"); } catch (e) { return; }
  if (state.view !== "room") return;
  $("roomstats").innerHTML = [["frames averaged", r.frames], ["time", r.seconds + " s"], ["stable reflectors", r.reflectors.length], ["walked cells", r.walked.length], ["profile", esc(r.profile)]]
    .map(([k, v]) => `<div><b>${v}</b>${k}</div>`).join("");
  const traces = [];
  if (r.image) {
    const X = [], Y = [], Z = [];
    for (const [i, rg] of r.image.ranges.entries()) {
      X.push(r.image.sin.map(s => rg * s)); Y.push(r.image.sin.map(s => rg * Math.sqrt(1 - s * s))); Z.push(r.image.sin.map(() => 0));
    }
    traces.push({type: "surface", x: X, y: Y, z: Z, surfacecolor: r.image.db, cmin: 0, cmax: 40, colorscale: "Viridis", opacity: 0.85, showlegend: true,
                 name: "floor image (no height)", hoverinfo: "skip", colorbar: {title: {text: "floor image, dB over median", side: "right"}, thickness: 10, len: 0.5, y: 0.25}});
  }
  traces.push({type: "scatter3d", mode: "markers", x: r.walked.map(v => v[0]), y: r.walked.map(v => v[1]), z: r.walked.map(v => v[2]),
               marker: {size: 5, symbol: "square", color: "#56B4E9", opacity: 0.25}, name: `walked: a moving body was here (${r.walked.length})`, hoverinfo: "skip"});
  traces.push({type: "scatter3d", mode: "markers", x: r.reflectors.map(p => p.x), y: r.reflectors.map(p => p.y), z: r.reflectors.map(p => p.z),
               marker: {size: r.reflectors.map(p => 4 + 6 * p.share), color: r.reflectors.map(p => p.snr), colorscale: "YlOrRd", cmin: 5, cmax: 20,
                        line: {color: css("--ink"), width: 1}, colorbar: {title: {text: "reflector SNR (dB)", side: "right"}, thickness: 10, len: 0.4, y: 0.78}},
               error_z: {type: "data", array: r.reflectors.map(p => p.sd_z), color: css("--muted"), thickness: 1},
               name: `static reflectors (${r.reflectors.length}); bar = height spread`,
               text: r.reflectors.map(p => `${Math.hypot(p.x, p.y, p.z).toFixed(2)} m away, height ${p.z} m ± ${p.sd_z}, SNR ${p.snr} dB, in ${Math.round(p.share * 100)} % of frames`), hoverinfo: "text"});
  traces.push(frustum(4), radarMark());
  const cam = $("room3d").layout?.scene?.camera || {eye: {x: -0.4, y: -1.8, z: 1.0}};
  const sc = scene3d(cam); sc.xaxis.range = [-3.5, 3.5]; sc.zaxis.range = [-2, 2];
  Plotly.react("room3d", traces, layoutBase({margin: {l: 0, r: 0, t: 0, b: 0}, uirevision: "room", legend: {x: 0, y: 1, font: {size: 11}, bgcolor: "rgba(0,0,0,0)"}, scene: sc}), PLOTCFG);
}

// ---- recordings view ---------------------------------------------------------

const fmtTime = u => u ? new Date(u * 1000).toLocaleString([], {dateStyle: "medium", timeStyle: "short"}) : "unknown";
const fmtBytes = b => b > 1e6 ? (b / 1e6).toFixed(1) + " MB" : Math.round(b / 1e3) + " kB";

async function loadRecordings() {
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
    ["Recordings folder", esc(s.recording_dir)], ["Recording now", esc(st.recording || "no")]]);
  $("profilesel").innerHTML = s.profiles.map(p => `<option value="${esc(p.name)}" ${p.name === s.profile.name ? "selected" : ""}>${esc(p.title)}</option>`).join("");
  $("sysprofile").innerHTML = kv([["Running", esc(s.profile.name)], ["Distance resolution", (s.profile.range_bin_m * 100).toFixed(1) + " cm"],
    ["Frame period", s.profile.frame_period_s * 1000 + " ms"], ["Maximum distance", s.profile.max_range_m + " m"], ["Speed step", "0.81 m/s (one Doppler bin)"]]);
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
      if (first) initLive();
      renderStatus();
      if (state.view === "system") loadSystem();
    } else if (m.type === "frame") onFrame(m);
    else if (m.type === "status") { state.status = m.status; renderStatus(); }
  };
  ws.onclose = () => { renderStatus(); setTimeout(connect, 2000); };
  ws.onopen = renderStatus;
}

// ---- events ------------------------------------------------------------------

addEventListener("hashchange", route);
$("quickrec").onclick = act(() => toggleRecord($("reclabel").value || "quick", $("recnote").value));
$("recform").onsubmit = act(() => toggleRecord($("reclabel").value, $("recnote").value));
$("backlive").onclick = act(() => api("/api/live", {method: "POST", body: {profile: "presence_5hz"}}));
$("recrefresh").onclick = act(loadRecordings);
$("roomreset").onclick = act(async () => { await api("/api/room/reset", {method: "POST"}); toast("Room model reset."); loadRoom(); });
$("roomscan").onclick = act(() => useProfile(state.status.profile === "room_scan" ? "presence_5hz" : "room_scan"));
$("profileapply").onclick = act(() => useProfile($("profilesel").value));
$("mapsel").onclick = ev => {
  const b = ev.target.closest("button"); if (!b) return;
  state.mapKind = b.dataset.map;
  for (const x of $("mapsel").children) x.classList.toggle("on", x === b);
  $("maphelp").textContent = MAPHELP[state.mapKind];
  if (state.hello) drawMap();
};
$("reclist").onclick = act(async ev => {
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
  if (ev.key.toLowerCase() === "r" && !ev.metaKey && !ev.ctrlKey && !/INPUT|SELECT|TEXTAREA/.test(document.activeElement.tagName)) $("quickrec").click();
});
setInterval(() => { if (state.status.recording) renderStatus(); }, 1000);

route();
connect();
api("/api/system").then(s => { $("version").textContent = "version " + s.version; }).catch(() => {});
