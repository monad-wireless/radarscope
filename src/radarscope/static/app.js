// radarscope single-page app. No build step: ES modules, plotly and three.js from /static/vendor.
// Live: the room (twin.js). Signals: the plots of the radar's own frame (this file and service.js).
/* global Plotly */
import * as svc from "./service.js";
import * as scan from "./scene3d.js";
import * as twin from "./twin.js";

const $ = id => document.getElementById(id);
const css = name => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c]));

const SCENES = {
  empty: {label: "Empty", text: "No person detected."},
  still_presence: {label: "Still presence", text: ""},
  still_breathing: {label: "Still person, breathing", text: ""},
  moving: {label: "Person moving", text: ""},
  scan: {label: "Room scan", text: "The room-scan profile is running. It collects static points and does not classify people."},
};
const MAPHELP = {
  micro: "Slow motion (breathing band) over the last 24 s. A bright spot is something that stays in one place and moves a little. Colour: dB above the map's median. The radar is at the bottom centre.",
  activity: "Change from one frame to the next, smoothed over about 1 s. Bright while something moves. Colour: dB above the map's median.",
};
const RGHELP = {
  range_activity: "Each column is one second, the newest on the right. Each row is a distance from the radar. A person who walks draws a slanted line.",
  range_micro: "Each column is one second. Bright = slow motion at that distance. A person who sits still draws a level line. It is blank while somebody walks.",
};
const PLOTCFG = {displayModeBar: false, responsive: true};
const PRESENCE = "presence_8hz";  // the profile "back to live sensor" means
const RG_SECONDS = 180;
const VIEWS = ["live", "signals", "recordings", "service", "system"];

const state = {
  view: "live", hello: null, status: {}, last: null, maps: {}, mapKind: "micro", timeline: [], recStarted: null, system: null, ws: null,
  rgKind: "range_activity", rg: {range_activity: [], range_micro: []}, breath: null, plots: false,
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

// ---- router ------------------------------------------------------------------

function route() {
  const view = (location.hash.replace("#/", "") || "live").split("?")[0];
  state.view = VIEWS.includes(view) ? view : "live";
  for (const a of document.querySelectorAll("#nav a")) a.classList.toggle("on", a.dataset.view === state.view);
  for (const s of document.querySelectorAll("section.view")) s.hidden = s.id !== "view-" + state.view;  // before a view measures its canvas
  svc.onRoute(state.view);
  twin.onRoute(state.view);
  if (state.view === "signals" && state.hello) { initPlots(); requestAnimationFrame(() => { ["map", "breath", "radargram"].forEach(id => Plotly.Plots.resize(id)); drawPlots(); }); }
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

// ---- live: the line under the scene name ----------------------------------------

// The still-person check needs 12 s of data. Until then "empty" is not a finding.
const warming = m => !m.ready && m.scene === "empty";

function sceneSentence(m) {
  const t = m.targets[0];
  if (m.scene === "scan") return SCENES.scan.text;
  if (!m.ready && m.scene !== "moving") return "Collecting the first 12 seconds of data before the still-person check starts.";
  if (!t) return m.parked?.length ? "A body walked to a place in view and did not walk away. It gives no signal now." : SCENES.empty.text;
  const where = `${t.range_m} m from the radar, ${Math.abs(t.azimuth_deg)}° ${t.azimuth_deg === 0 ? "ahead" : "off centre"}`;
  if (t.kind === "moving") return `Somebody moves about ${where}.`;
  const stay = t.dwell_s >= 60 ? ` for ${Math.round(t.dwell_s / 60)} min` : t.dwell_s ? ` for ${Math.round(t.dwell_s)} s` : "";
  // The repeating motion is often not at the strongest target (a leaning body: knees near, chest farther).
  const b = m.targets.find(x => x.breath_per_min);
  if (!b) return `Something stays ${where}${stay} and moves a little. No repeating pattern now.`;
  const at = b === t ? "there" : `${b.range_m} m from the radar`;
  return `Something stays ${where}${stay}. A repeating motion shows ${at}: ${b.breath_per_min} per minute. That fits breathing. It is not confirmed as breathing.`;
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

function onFrame(m) {
  state.last = m; state.status = m.status;
  svc.onFrame(m);
  twin.onFrame(m);
  if ((m.ready || m.scene === "moving" || m.scene === "scan") && state.scene !== m.scene) { state.scene = m.scene; document.title = `${SCENES[m.scene].label} · radarscope`; }
  if (!warming(m)) state.timeline.push([Date.now(), m.scene]);
  while (state.timeline.length && state.timeline[0][0] < Date.now() - 300000) state.timeline.shift();
  if (m.maps) {
    state.maps = {activity: m.maps.activity, micro: m.maps.micro || null}; state.breath = m.breath;
    const blank = () => new Array(state.hello.range_axis.n).fill(0);
    for (const k of ["range_activity", "range_micro"]) {
      state.rg[k].push(m.maps[k] || blank());
      if (state.rg[k].length > RG_SECONDS) state.rg[k].shift();
    }
  }
  if (m.frame_number % 5 === 0) renderStatus();
  if (document.hidden) return;
  if (state.view === "live") {
    $("scenelabel").textContent = warming(m) ? "Starting…" : SCENES[m.scene].label;
    $("scenedot").style.background = warming(m) ? css("--line") : css("--s-" + m.scene);
    $("scenetext").textContent = sceneSentence(m);
    $("people").textContent = m.scene === "scan" ? "–" : m.people;
    if (m.maps) drawTimeline();
  }
  if (state.view === "signals" && m.maps) drawPlots();  // the plots change once per second, with the maps
}

// ---- signals: the plots of the radar's own frame ---------------------------------

const blankMap = () => Array.from({length: state.hello.grid.ny}, () => new Array(state.hello.grid.nx).fill(0));
const rangeAxis = () => { const a = state.hello.range_axis; return Array.from({length: a.n}, (_, i) => +(a.first_m + i * a.step_m).toFixed(3)); };

// The plots are made when the Signals view is first opened: a page that shows the room pays nothing for them.
function initPlots() {
  if (state.plots) return;
  state.plots = true;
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
  Plotly.newPlot("radargram", [{type: "heatmap", x: [0], y: rangeAxis(), z: rangeAxis().map(() => [0]), zmin: 0, zmax: 35, colorscale: "Magma",
                                colorbar: {title: {text: "dB over median", side: "right"}, thickness: 10, len: 0.9}, hovertemplate: "%{x} s, %{y} m: %{z} dB<extra></extra>"}],
    layoutBase({xaxis: axis("seconds before now", {range: [-RG_SECONDS, 0]}), yaxis: axis("distance from the radar (m)")}), PLOTCFG);
  $("rghelp").textContent = RGHELP[state.rgKind];
}

function drawPlots() {
  if (!state.plots) return;
  // While somebody walks there is no still-people map: show the change map and say so.
  const noMicro = state.mapKind === "micro" && !state.maps.micro && state.maps.activity;
  const tg = state.last ? state.last.targets : [];
  $("maphelp").textContent = noMicro ? "Somebody moves, so the still-people map waits. This is the change map: " + MAPHELP.activity : MAPHELP[state.mapKind];
  Plotly.restyle("map", {z: [(noMicro ? state.maps.activity : state.maps[state.mapKind]) || blankMap()]}, [0]);
  Plotly.restyle("map", {x: [tg.map(t => t.x)], y: [tg.map(t => t.y)], text: [tg.map(t => t.kind === "moving" ? "moving" : (t.breath_per_min ? t.breath_per_min + "/min" : "still"))]}, [1]);
  const cols = state.rg[state.rgKind], n = cols.length;
  if (n) Plotly.restyle("radargram", {x: [cols.map((_, i) => i - (n - 1))], z: [Array.from({length: cols[0].length}, (_, r) => cols.map(c => c[r]))]}, [0]);
  const b = state.breath;
  if (!b) { Plotly.restyle("breath", {x: [[]], y: [[]]}, [0]); $("breathtitle").textContent = "Slow motion: no still target now"; }
  else {
    Plotly.restyle("breath", {x: [b.wave.map((_, i) => -(b.wave.length - 1 - i) * b.dt)], y: [b.wave]}, [0]);
    $("breathtitle").textContent = `Slow motion at ${b.range_m} m: ` + (b.rate ? `repeats ${b.rate} times per minute` : "no repeating pattern") + ` (repeat score ${b.quality}, needs ${state.hello.settings.acf_min})`;
  }
  const m = state.last;
  if (!m?.targets.length) { $("targets").innerHTML = `<div class="empty">No target.</div>`; return; }
  const body = t => t.z_lo == null ? "–" : `${t.z_lo} to ${t.z_hi} m, ${t.width} m wide`;
  $("targets").innerHTML = "<table><tr><th>What</th><th>Distance</th><th>Direction</th><th>Height span vs radar</th><th>Strength</th><th>Here for</th><th>Cycles/min</th></tr>" +
    m.targets.map(t => `<tr><td>${t.kind === "moving" ? "Moving person" : "Still target"}</td><td class="num">${t.range_m} m</td><td class="num">${t.azimuth_deg}°</td>
      <td class="num">${t.kind === "moving" ? body(t) : "unknown"}</td><td class="num">${t.kind === "moving" ? t.strength + " points/s" : t.strength + " dB"}</td>
      <td class="num">${t.dwell_s != null ? Math.round(t.dwell_s) + " s" : "–"}</td><td class="num">${t.breath_per_min ?? "–"}</td></tr>`).join("") + "</table>";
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
    ? "Anyone who reaches this port can view the stream. Recording, replay, profile switch, plan edits and delete need the access token."
    : "Anyone who reaches this port can view the stream, record, replay, edit the plan and delete. Set an access token in the service config to protect changes.";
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
      state.hello = m; state.status = m.status; state.maps = {}; state.breath = null; state.last = null;
      state.rg = {range_activity: [], range_micro: []};
      svc.onHello(m); twin.onHello(m);
      if (first) {
        $("timelinelegend").innerHTML = Object.entries(SCENES).map(([k, v]) => `<span><i style="background:${css("--s-" + k)}"></i>${v.label}</span>`).join("") + "<span>last 5 minutes →</span>";
        scan.load().then(twin.onScan).catch(() => twin.onScan());
        if (state.view === "signals") route();
      }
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
twin.initTwin({api, toast, act, ask});
$("backlive").onclick = act(() => api("/api/live", {method: "POST", body: {profile: PRESENCE}}));
$("recrefresh").onclick = act(loadRecordings);
$("roomreset").onclick = act(async () => {
  const yes = await ask({title: "Reset the room model?", text: "The walked cells, the stay cells and the reflectors that the radar collected in this profile are removed. The activity journal and the room plan stay.", ok: "Reset", danger: true});
  if (!yes) return;
  await api("/api/room/reset", {method: "POST"}); toast("Room model reset.");
});
$("profileapply").onclick = act(() => useProfile($("profilesel").value));
segmented($("mapsel"), "map", k => { state.mapKind = k; if (state.hello) drawPlots(); });
segmented($("rgsel"), "rg", k => { state.rgKind = k; $("rghelp").textContent = RGHELP[k]; if (state.hello) drawPlots(); });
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
