// OrbitEdge console (M7, story strip M9): vanilla JS over SSE. Every panel says where its data came from:
// LINK = down the space link (HK_FRAMEs, catalogue), DEBUG = direct feed, not over link.
"use strict";
const $ = (id) => document.getElementById(id);
const CLS = ["R0", "R1", "R2", "R3", "R4"];
const CLS_COLOR = { R0: "#f85149", R1: "#58a6ff", R2: "#d29922", R3: "#3fb950", R4: "#8b949e" };
const PRESSURE = { green: "green", amber: "amber", red: "red", black: "black" };
let S = null, track = { past: [], future: [] }, catCount = -1, focusAcq = null;

const fmtB = (b) => b == null ? "—" : b >= 1e9 ? (b / 1e9).toFixed(2) + " GB" :
  b >= 1e6 ? (b / 1e6).toFixed(1) + " MB" : b >= 1e3 ? (b / 1e3).toFixed(0) + " kB" : b + " B";
const pct = (x) => x == null ? "—" : (100 * x).toFixed(1) + "%";
function fmtMission(ns, epoch) {
  if (ns == null) return "—";
  const s = Math.floor((ns - epoch) / 1e9), d = Math.floor(s / 86400);
  const hh = String(Math.floor(s % 86400 / 3600)).padStart(2, "0");
  const mm = String(Math.floor(s % 3600 / 60)).padStart(2, "0"), ss = String(s % 60).padStart(2, "0");
  return `T+${d}d ${hh}:${mm}:${ss}`;
}
function esc(s) { return String(s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c])); }

// HK for a component: prefer what came over the link (fresh), else the debug feed.
function hk(comp) {
  const L = S && S.hk_link;
  if (L && !L.stale && L.components[comp] && L.components[comp].fields)
    return { f: L.components[comp].fields, src: "link", age: L.age_s };
  const D = S && S.hk_debug && S.hk_debug[comp];
  if (D) return { f: D.fields, src: "debug", age: D.age_s };
  return { f: null, src: null };
}
function srcTag(el, src) {
  el.className = "src " + (src || "");
  el.textContent = src === "link" ? "LINK" : src === "debug" ? "DEBUG" : "";
}
function kv(el, rows) {
  el.innerHTML = rows.map(([k, v]) => `<span class="k">${esc(k)}</span><span class="v">${v}</span>`).join("");
}

// ------------------------------------------------------------------ header
function renderHeader() {
  $("mtime").textContent = fmtMission(S.mission_time_ns, S.epoch_ns);
  const fc = S.sim.fc || {};
  $("mrate").textContent = fc.rate ? `×${fc.rate}` : "";
  const sup = S.sim.supervisor || {};
  const mode = sup.mode || (S.hk_link && S.hk_link.mode) || fc.mode || "—";
  const m = $("mode");
  m.textContent = mode;
  m.className = "badge " + ({ SAFE: "red", IMAGING: "amber", DOWNLINK: "green", PROCESSING: "blue" }[mode] || "");
  m.title = sup.reason || "";
  const lk = S.sim.link || {};
  const l = $("link");
  if (lk.cut) { l.textContent = "CUT"; l.className = "badge red"; }
  else if (lk.up) { l.textContent = `UP · pass ${lk.pass_id}`; l.className = "badge green"; }
  else { l.textContent = "no pass"; l.className = "badge"; }
  const h = $("hkage"), L = S.hk_link;
  if (!L) { h.textContent = "none yet"; h.className = "badge"; }
  else { h.textContent = `frame ${L.seq} · ${L.age_s}s ago`; h.className = "badge " + (L.stale ? "amber" : "green"); }
}

// ------------------------------------------------------------------ store / rings / pipeline
function renderStore() {
  const { f, src } = hk("oe-stored");
  srcTag($("store-src"), src);
  if (!f) return;
  const p = $("pressure");
  p.textContent = (f.pressure || "?").toUpperCase();
  p.className = "badge big " + (PRESSURE[f.pressure] || "");
  const usable = f.usable || f.capacity || 1;
  $("store-nums").textContent = `${pct(f.fill)} of ${fmtB(usable)} usable`;
  $("segs").innerHTML = CLS.map((c) => {
    const used = (f.by_class || {})[c] || 0;
    return `<div class="seg" title="${c}: ${fmtB(used)}" style="width:${(100 * used / usable).toFixed(2)}%;background:${CLS_COLOR[c]}"></div>`;
  }).join("");
  $("classlegend").innerHTML = CLS.map((c) => `<span><b style="background:${CLS_COLOR[c]}"></b>${c} ${fmtB((f.by_class || {})[c] || 0)} / ${pct((f.quotas || {})[c])}</span>`).join("");
  const ev = f.evictions_by_reason || {};
  kv($("store-kv"), [
    ["products", f.products], ["quarantined", f.quarantined], ["ack backlog", f.ack_backlog ?? "—"],
    ["evictions", Object.keys(ev).length ? Object.entries(ev).map(([k, v]) => `${esc(k)} ${v}`).join(", ") : "none"],
    ["boot count", f.boot_count], ["reserve", f.reserve_released ? "released (Black)" : fmtB(f.reserve)],
  ]);
}
function renderRings() {
  const fp = hk("oe-sim-fpga"), rings = (fp.f && fp.f.rings) || {};
  srcTag($("ring-src"), fp.src);
  const out = [];
  for (const [name, comp] of [["sar0", "oe-adapter-sar"], ["msi0", "oe-adapter-msi"]]) {
    const r = rings[name] || {}, a = hk(comp).f || {};
    const fill = r.fill ?? a.fill ?? 0;
    out.push(`<div class="ring"><div class="row" style="margin:0 0 3px"><b>${name}</b>
      <span class="dim">${pct(fill)} · dropped ${r.blocks_dropped ?? "—"} · gaps ${a.gaps ?? "—"} · crc ${a.crc_errors ?? "—"}${r.active ? " · <span style='color:#d29922'>streaming</span>" : ""}</span></div>
      <div class="bar"><div style="width:${(100 * fill).toFixed(1)}%"></div></div></div>`);
  }
  $("rings").innerHTML = out.join("");
}
function renderPipeline() {
  const p = hk("oe-pipeline"), d = hk("oe-downlink");
  srcTag($("pipe-src"), p.src || d.src);
  const f = p.f || {}, g = d.f || {};
  kv($("pipe-kv"), [["pipeline runs", `${f.running ?? "—"} running · ${f.runs_completed ?? 0} done · ${f.runs_failed ?? 0} failed`],
    ["steps", `${f.steps_ok ?? 0} ok · ${f.failed ?? 0} failed · ${f.steps_skipped ?? 0} skipped`],
    ["last latency", f.last_latency_ms != null ? f.last_latency_ms + " ms" : "—"]]);
  kv($("dl-kv"), [["downlink", g.in_pass ? `pass ${g.pass_id} · link ${g.link_up ? "up" : "down"}` : "between passes"],
    ["sent this pass", `${fmtB(g.bytes_sent)} / ${fmtB(g.budget)}`],
    ["queue", `${g.queue_depth ?? "—"} queued · ${g.waiting ?? "—"} waiting`],
    ["ACK / NAK", `${g.acks ?? 0} / ${g.naks ?? 0} · resent ${g.chunks_resent ?? 0} chunks`],
    ["ack overdue", g.ack_overdue ?? 0]]);
  $("passbar").style.width = g.budget ? Math.min(100, 100 * g.bytes_sent / g.budget).toFixed(1) + "%" : "0";
}
function renderServices() {
  const sup = S.sim.supervisor, L = S.hk_link;
  const rows = [];
  const names = new Set([...Object.keys((sup && sup.children) || {}), ...Object.keys((L && L.components) || {})]);
  srcTag($("svc-src"), sup ? "debug" : L ? "link" : null);
  for (const n of [...names].sort()) {
    const ch = (sup && sup.children && sup.children[n]) || {};
    const c = (L && L.components[n]) || (S.hk_debug[n] ? { age_ms: S.hk_debug[n].age_s * 1000 } : {});
    const st = ch.state || (c.stale ? "stale" : "alive");
    const cls = st === "running" || st === "alive" ? "ok" : st === "backoff" ? "warn" : "bad";
    rows.push(`<span>${esc(n)}</span><span class="${cls}">${esc(st)}</span><span class="dim">${ch.restarts ? "restarts " + ch.restarts : ""}</span>`);
  }
  $("services").innerHTML = rows.join("") || '<span class="empty">waiting…</span>';
  const sys = (hk("oe-supervisor").f || {}).sys;
  if (sys) {
    const temps = Object.entries(sys.temps || {}).sort((a, b) => b[1] - a[1]).slice(0, 3)
      .map(([k, v]) => `${esc(k)} ${v.toFixed(0)}°C`).join(" · ");
    kv($("syshealth"), [["RAM", `${fmtB((sys.ram_used_mb || 0) * 1e6)} / ${fmtB((sys.ram_total_mb || 0) * 1e6)}`],
      ["CPU", sys.cpu_pct != null ? `${sys.cpu_pct}% · load ${sys.load1}` : "—"], ["temps", temps || "—"]]);
  }
}

// ------------------------------------------------------------------ story strip (demo, M9)
let lookEl = null, lookKey = null;
function renderStory() {
  const st = S.story || {}, box = $("story");
  box.hidden = !st.active;
  if (lookEl) { lookEl.classList.remove("look"); lookEl = null; }
  if (!st.active) return;
  $("st-n").textContent = st.step != null ? `${st.step}/${st.total || "?"}` : "—";
  $("st-title").textContent = st.title || "";
  $("st-say").textContent = st.say || "";
  $("st-look").textContent = st.look ? `look at: ${st.look}` : "";
  $("st-status").textContent = st.status || "";
  $("st-next").hidden = !st.manual;
  if (st.look) {
    lookEl = document.querySelector(`[data-look="${st.look}"]`);
    if (lookEl) lookEl.classList.add("look");
    const key = `${st.step}:${st.look}`;   // bring the panel on screen once per step
    if (lookEl && key !== lookKey) lookEl.scrollIntoView({ behavior: "smooth", block: "nearest" });
    lookKey = key;
  }
}
$("st-next").onclick = async () => {
  $("st-next").disabled = true;
  try { await fetch("/api/story/next", { method: "POST" }); } finally { setTimeout(() => $("st-next").disabled = false, 800); }
};

// ------------------------------------------------------------------ map
function mapCtx(canvas) {
  const dpr = window.devicePixelRatio || 1, w = canvas.clientWidth, h = canvas.clientHeight;
  if (canvas.width !== w * dpr) { canvas.width = w * dpr; canvas.height = h * dpr; }
  const c = canvas.getContext("2d"); c.setTransform(dpr, 0, 0, dpr, 0, 0); return [c, w, h];
}
function drawWorld(c, w, h, view) {
  const [lo0, lo1, la0, la1] = view;
  const X = (lon) => (lon - lo0) / (lo1 - lo0) * w, Y = (lat) => (la1 - lat) / (la1 - la0) * h;
  c.fillStyle = "#0a1a2a"; c.fillRect(0, 0, w, h);
  const span = lo1 - lo0, step = span > 90 ? 30 : span > 20 ? 5 : span > 5 ? 1 : 0.25;
  c.strokeStyle = "rgba(120,160,200,.16)"; c.lineWidth = 1; c.font = "10px system-ui"; c.fillStyle = "rgba(160,190,220,.5)";
  for (let lon = Math.ceil(lo0 / step) * step; lon <= lo1; lon += step) {
    c.beginPath(); c.moveTo(X(lon), 0); c.lineTo(X(lon), h); c.stroke(); c.fillText(+lon.toFixed(2) + "°", X(lon) + 2, h - 3);
  }
  for (let lat = Math.ceil(la0 / step) * step; lat <= la1; lat += step) {
    c.beginPath(); c.moveTo(0, Y(lat)); c.lineTo(w, Y(lat)); c.stroke();
    if (Y(lat) < h - 14) c.fillText(+lat.toFixed(2) + "°", 2, Y(lat) - 2);
  }
  if (lo0 <= 0 && lo1 >= 0) { c.strokeStyle = "rgba(120,160,200,.3)"; c.beginPath(); c.moveTo(0, Y(0)); c.lineTo(w, Y(0)); c.stroke(); }
  return [X, Y];
}
function line(c, pts, X, Y, style, width, dash) {
  c.strokeStyle = style; c.lineWidth = width; c.setLineDash(dash || []); c.beginPath();
  let prev = null;
  for (const [la, lo] of pts) {
    if (prev && Math.abs(lo - prev[1]) > 180) c.moveTo(X(lo), Y(la)); else if (!prev) c.moveTo(X(lo), Y(la)); else c.lineTo(X(lo), Y(la));
    prev = [la, lo];
  }
  c.stroke(); c.setLineDash([]);
}
function poly(c, pts, X, Y, stroke, fill, hatch) {
  c.beginPath(); pts.forEach(([la, lo], i) => i ? c.lineTo(X(lo), Y(la)) : c.moveTo(X(lo), Y(la))); c.closePath();
  c.fillStyle = fill; c.fill(); c.strokeStyle = stroke; c.lineWidth = 1.5; c.stroke();
  if (hatch) { c.save(); c.clip(); c.strokeStyle = "rgba(200,200,200,.35)"; c.lineWidth = 1;
    for (let x = -c.canvas.width; x < c.canvas.width; x += 6) { c.beginPath(); c.moveTo(x, 0); c.lineTo(x + 400, 400); c.stroke(); } c.restore(); }
}
function dot(c, x, y, r, color, label) {
  c.beginPath(); c.arc(x, y, r, 0, 7); c.fillStyle = color; c.fill();
  if (label) { c.fillStyle = "#e6edf3"; c.font = "11px system-ui"; c.fillText(label, x + r + 3, y + 4); }
}
function drawLayers(c, X, Y, inset) {
  line(c, track.past, X, Y, "rgba(255,255,255,.35)", 1.2);
  line(c, track.future, X, Y, "rgba(255,255,255,.35)", 1.2, [4, 4]);
  for (const a of S.acquisitions) {
    if (!a.footprint) continue;
    const col = a.sensor === "SAR" ? ["#f0883e", "rgba(240,136,62,.25)"] : ["#56d4dd", "rgba(86,212,221,.25)"];
    if (!a.on_ground) {   // commanded; data still onboard: dashed outline only
      c.setLineDash([5, 4]); poly(c, a.footprint, X, Y, col[0], "rgba(0,0,0,0)", false); c.setLineDash([]);
    } else poly(c, a.footprint, X, Y, a.rejected ? "#8b949e" : col[0], a.rejected ? "rgba(120,120,120,.2)" : col[1], a.rejected);
    if (!inset) { const [la, lo] = a.footprint[0]; dot(c, X(lo), Y(la), 3, col[0]); }
  }
  for (const ships of Object.values(S.ships)) for (const s of ships) dot(c, X(s.lon), Y(s.lat), inset ? 4 : 2.5, "#f85149");
  const gs = S.ground_station;
  if (gs) dot(c, X(gs.lon), Y(gs.lat), 4, "#3fb950", inset ? null : gs.name);
  if (S.sat) dot(c, X(S.sat[1]), Y(S.sat[0]), 5, "#ffffff", inset ? null : "sat");
}
function renderMap() {
  const canvas = $("map"), [c, w, h] = mapCtx(canvas);
  const [X, Y] = drawWorld(c, w, h, [-180, 180, -90, 90]);
  drawLayers(c, X, Y, false);
  // Zoom view (own canvas, so it hides nothing): the focused (or latest) acquisition.
  const zc = $("zoom"), [z, zw, zh] = mapCtx(zc);
  const acqs = S.acquisitions.filter((a) => a.footprint);
  const a = acqs.find((x) => x.acq_hex === focusAcq) || acqs.sort((p, q) => (q.start_ns || 0) - (p.start_ns || 0))[0];
  if (!a) {
    z.fillStyle = "#0a1a2a"; z.fillRect(0, 0, zw, zh); z.fillStyle = "#8b949e"; z.font = "12px system-ui";
    z.fillText("zoom: the latest acquisition appears here", 12, 22); return;
  }
  const lats = a.footprint.map((p) => p[0]), lons = a.footprint.map((p) => p[1]);
  const cla = (Math.min(...lats) + Math.max(...lats)) / 2, clo = (Math.min(...lons) + Math.max(...lons)) / 2;
  const half = Math.max(0.6, (Math.max(...lats) - Math.min(...lats)) * 0.9);
  const asp = zw / zh;
  const [Xi, Yi] = drawWorld(z, zw, zh, [clo - half * asp, clo + half * asp, cla - half, cla + half]);
  drawLayers(z, Xi, Yi, true);
  z.fillStyle = "rgba(10,26,42,.85)"; z.fillRect(0, 0, zw, 24);
  z.fillStyle = "#e6edf3"; z.font = "12px system-ui";
  const ns = (S.ships[a.acq_hex] || []).length;
  z.fillText(`zoom · acq ${a.acq_hex.slice(-8)} · ${a.sensor}${a.on_ground ? "" : " · commanded, data still onboard"}${a.rejected ? " · REJECTED (" + pct(a.cloud_fraction) + " cloud)" : a.cloud_fraction != null ? " · " + pct(a.cloud_fraction) + " cloud" : ""}${ns ? " · " + ns + " ships" : ""}  (click a card to change)`, 8, 16);
}

// ------------------------------------------------------------------ timeline
function renderTimeline() {
  const canvas = $("timeline"), [c, w, h] = mapCtx(canvas);
  c.fillStyle = "#0d1117"; c.fillRect(0, 0, w, h);
  const now = S.mission_time_ns; if (now == null) return;
  const t0 = now - 20 * 60e9, t1 = now + 40 * 60e9, X = (t) => (t - t0) / (t1 - t0) * w;
  c.strokeStyle = "rgba(255,255,255,.08)"; c.fillStyle = "#8b949e"; c.font = "10px system-ui";
  for (let m = -20; m <= 40; m += 5) { const x = X(now + m * 60e9); c.beginPath(); c.moveTo(x, 0); c.lineTo(x, h); c.stroke(); c.fillText((m > 0 ? "+" : "") + m + "m", x + 2, h - 4); }
  c.fillText("passes", 4, 14); c.fillText("acquisitions", 4, 62);
  for (const p of (S.sim.fc && S.sim.fc.passes) || []) {
    const x0 = X(p.aos_ns), x1 = X(p.los_ns); if (x1 < 0 || x0 > w) continue;
    c.fillStyle = "rgba(63,185,80,.35)"; c.fillRect(x0, 20, Math.max(2, x1 - x0), 26);
    c.strokeStyle = "#3fb950"; c.strokeRect(x0, 20, Math.max(2, x1 - x0), 26);
    c.fillStyle = "#e6edf3"; c.fillText(`pass ${p.pass_id} · ${fmtB(p.rate_bytes_per_s)}/s`, x0 + 3, 37);
  }
  for (const a of S.acquisitions) {
    if (!a.start_ns) continue;
    const x0 = X(a.start_ns), x1 = X(a.end_ns || a.start_ns);
    c.fillStyle = a.sensor === "SAR" ? "#f0883e" : "#56d4dd";
    if (a.on_ground) c.fillRect(x0, 68, Math.max(3, x1 - x0), 18);
    else { c.strokeStyle = c.fillStyle; c.setLineDash([3, 3]); c.strokeRect(x0, 68, Math.max(3, x1 - x0), 18); c.setLineDash([]); }
    c.fillStyle = "#e6edf3"; c.fillText(a.sensor + (a.rejected ? " ✗" : ""), x0, 98);
  }
  c.strokeStyle = "#fff"; c.lineWidth = 1.5; c.beginPath(); c.moveTo(X(now), 0); c.lineTo(X(now), h); c.stroke();
}

// ------------------------------------------------------------------ catalogue / alerts / events
let catBusy = false;
async function renderCatalogue() {
  if (S.catalogue_count === catCount || catBusy) return;
  const want = S.catalogue_count;
  catBusy = true;
  let items;
  try { items = await (await fetch("/api/catalogue")).json(); } finally { catBusy = false; }
  catCount = want;   // only once fetched: a failed or slow fetch is retried on the next render
  $("catcount").textContent = `${items.length} verified`;
  $("catalogue").innerHTML = items.slice(0, 120).map((i) => `<div class="card" data-acq="${i.acq_hex}" title="${esc(i.type)} · ${esc(i.id)} · passes ${i.pass_ids.join(",")}">
    <div class="thumb">${i.preview ? `<img loading="lazy" src="${i.preview}">` : esc(i.level)}</div>
    <div class="ty"><span class="rc" style="color:${CLS_COLOR[i.retention_class]}">${i.retention_class}</span>${esc(i.type)}</div>
    <div class="dim">${fmtB(i.size)} · acq ${i.acq_hex.slice(-8)}</div></div>`).join("") || '<div class="empty">Nothing verified yet.</div>';
  document.querySelectorAll(".card").forEach((e) => e.onclick = () => { focusAcq = e.dataset.acq; renderMap(); });
}
function renderAlerts() {
  if (!S.alerts.length) return;
  $("alerts").innerHTML = S.alerts.slice().reverse().map((a) => `<div class="alert" data-acq="${a.acq_hex}">
    <div class="t">⚠ ${esc(a.type)} · ${a.n_detections} detection(s)</div>
    ${a.preview ? `<img src="${a.preview}">` : ""}
    <div class="dim">acq ${a.acq_hex} · passes ${a.pass_ids.join(",")}</div></div>`).join("");
  document.querySelectorAll(".alert").forEach((e) => e.onclick = () => { focusAcq = e.dataset.acq; renderMap(); });
}
function addEvent(e) {
  const box = $("events"), d = document.createElement("div");
  const t = new Date(e.ts_wall_ns / 1e6).toLocaleTimeString();
  d.className = e.kind === "alert" ? "alert-ev" : e.kind === "story" ? "story-ev" : e.kind;
  const tag = e.source === "link" ? "link" : e.source === "demo" ? "" : "debug";
  d.innerHTML = `<span class="dim">${t}</span> <span class="src ${tag}">${e.source.toUpperCase()}</span> ${esc(e.text)}`;
  box.insertBefore(d, box.firstChild);
  while (box.children.length > 300) box.removeChild(box.lastChild);
}

// ------------------------------------------------------------------ wiring
function render() {
  if (!S) return;
  for (const f of [renderHeader, renderStory, renderStore, renderRings, renderPipeline, renderServices, renderMap, renderTimeline, renderAlerts]) {
    try { f(); } catch (err) { console.error(f.name, err); }
  }
  renderCatalogue().catch(console.error);
}
async function refreshTrack() { try { track = await (await fetch("/api/track")).json(); render(); } catch (e) { /* retry */ } }
document.querySelectorAll("button[data-fault]").forEach((b) => b.onclick = async () => {
  const name = b.dataset.fault;
  if (["kill_store", "fill_black"].includes(name) && !confirm(`Inject fault: ${name}?`)) return;
  $("fault-msg").textContent = `${name}…`;
  const r = await (await fetch(`/api/fault/${name}`, { method: "POST" })).json();
  $("fault-msg").textContent = `${name}: ${r.ok ? "sent" : "failed " + JSON.stringify(r.reply)}`;
});
const es = new EventSource("/events");
es.addEventListener("state", (m) => { S = JSON.parse(m.data); render(); });
es.addEventListener("log", (m) => addEvent(JSON.parse(m.data)));
// The track needs mission time: retry quickly until the first one arrives, then every 10 s.
(async function trackLoop() { await refreshTrack(); setTimeout(trackLoop, track.past.length ? 10000 : 1500); })();
window.addEventListener("resize", render);
