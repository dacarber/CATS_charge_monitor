"use strict";
/* Offline lifetime GUI -- talks to lifetime_offline_gui.py. */

const SVGNS = "http://www.w3.org/2000/svg";
const cssVar = (n, f) =>
  getComputedStyle(document.documentElement).getPropertyValue(n).trim() || f;
const fmt = (v, d = 2) => (v == null || !isFinite(v)) ? "–" : Number(v).toFixed(d);
const tstr = (s) => {
  const d = new Date(s * 1000);
  const p = (n) => String(n).padStart(2, "0");
  return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
};
function el(tag, attrs, text) {
  const e = document.createElementNS(SVGNS, tag);
  for (const k in attrs || {}) e.setAttribute(k, attrs[k]);
  if (text != null) e.textContent = text;
  return e;
}

let VIEW = null;          // /api/view payload
let PT = null;            // { i, data, hover, imgKind }
let lastJobRunning = false;

/* ---------------------------------------------------------------- setup -- */
async function loadRuns() {
  const r = await api("/api/runs");
  const box = $("run-chips");
  box.innerHTML = "";
  r.runs.forEach((run) => {
    const c = document.createElement("span");
    c.className = "chip" + (run.n_files ? "" : " off");
    c.innerHTML = run.name + '<span class="n">' + run.n_files + " files" +
      (run.has_db ? "" : ", no run DB") + "</span>";
    c.title = run.path;
    if (run.n_files) c.onclick = () => addInput(run.path);
    box.appendChild(c);
  });
}
function addInput(p) {
  const ta = $("inputs");
  const lines = ta.value.split("\n").map((s) => s.trim()).filter(Boolean);
  if (!lines.includes(p)) lines.push(p);
  ta.value = lines.join("\n");
  saveForm();
}
const FORM_IDS = ["inputs", "efield_src", "efield", "bin_size", "group_by", "file_seconds", "min_age", "jobs",
  "min_pixels", "eps_pitch", "min_samples", "max_pix_dist", "max_bend_deg", "dqdx", "train_q", "skip_first_bins", "skip_last_bins", "t0_lo", "t0_hi",
  "anode_min_span", "cls", "ev-cls",
  "out_dir", "dt-mode", "dt-window", "dt-max", "tau-max", "t-from", "t-to", "ev-nmin", "ev-nmax", "ev-color",
  "ev-per"];
function saveForm() {
  try {
    const o = {};
    FORM_IDS.forEach((id) => o[id] = $(id).value);
    o["dt-log"] = $("dt-log").checked;
    localStorage.setItem("offline-lifetime-form", JSON.stringify(o));
  } catch (e) {}
}
function restoreForm() {
  try {
    const o = JSON.parse(localStorage.getItem("offline-lifetime-form") || "{}");
    FORM_IDS.forEach((id) => { if (o[id] != null) $(id).value = o[id]; });
    if (o["dt-log"] != null) $("dt-log").checked = o["dt-log"];
  } catch (e) {}
}

async function compute() {
  const body = {
    inputs: $("inputs").value.split("\n"),
    efield: parseFloat($("efield").value),
    efield_db: $("efield_src").value !== "manual",
    bin_size: parseInt($("bin_size").value, 10),
    group_by: $("group_by").value,
    file_seconds: $("file_seconds").value.trim() || "auto",
    min_age: parseFloat($("min_age").value),
    jobs: parseInt($("jobs").value, 10) || 0,
    min_pixels: parseInt($("min_pixels").value, 10) || 0,
    eps_pitch: $("eps_pitch").value.trim(),
    min_samples: parseInt($("min_samples").value, 10) || 4,
    max_pix_dist: parseFloat($("max_pix_dist").value) || 0,
    max_bend_deg: parseFloat($("max_bend_deg").value) || 0,
    dqdx: $("dqdx").value,
    train_q: $("train_q").value,
    skip_first_bins: parseInt($("skip_first_bins").value, 10) || 0,
    skip_last_bins: parseInt($("skip_last_bins").value, 10) || 0,
    t0_lo: parseFloat($("t0_lo").value), t0_hi: parseFloat($("t0_hi").value),
    anode_min_span: parseFloat($("anode_min_span").value),
    out_dir: $("out_dir").value.trim(),
  };
  saveForm();
  try {
    const r = await postJSON("/api/compute", body);
    $("out_dir").value = r.out_dir;
    saveForm();
    pollStatus();
  } catch (e) { toast(e.message); }
}

async function openFolder() {
  const d = prompt("Output folder to open:", $("out_dir").value.trim());
  if (!d) return;
  try {
    const r = await postJSON("/api/open", { out_dir: d });
    $("out_dir").value = r.out_dir;
    saveForm();
    await refreshAll();
  } catch (e) { toast(e.message); }
}

async function pollStatus() {
  let s;
  try { s = await api("/api/status"); } catch (e) { return; }
  const log = $("log");
  const atBottom = log.scrollTop + log.clientHeight >= log.scrollHeight - 20;
  log.textContent = (s.job.log || []).join("\n");
  if (atBottom) log.scrollTop = log.scrollHeight;
  const running = s.job.running;
  $("btn-compute").disabled = running;
  $("btn-stop").classList.toggle("hidden", !running);
  $("job-state").textContent = running ? "computing… (files load from the cache when unchanged)"
    : s.job.code == null ? "" : s.job.code === 0 ? "done" : "failed (exit " + s.job.code + ")";
  $("sub").textContent = s.loaded ? "Loaded: " + s.out_dir : "Nothing loaded yet.";
  if (lastJobRunning && !running && s.loaded) refreshAll();
  lastJobRunning = running;
  if (running) setTimeout(pollStatus, 1500);
  return s;
}

/* -------------------------------------------------------------- results -- */
function dtQuery() {
  return "dt_mode=" + $("dt-mode").value + "&dt_window=" + ($("dt-window").value || 30) +
    "&dt_max=" + ($("dt-max").value || 300) + "&cls=" + $("cls").value;
}
const CLS_COLOR = { ac: "#4f9dff", anode: "#f08c2e", all: "#3fb950" };
const CLS_LABEL = { ac: "anode-cathode", anode: "anode-crossing", all: "combined" };
async function refreshAll() {
  await refreshView();
  refreshHot();
  if (PT) openPoint(PT.i, true);
}
async function refreshView() {
  try { VIEW = await api("/api/view?" + dtQuery()); } catch (e) {
    $("results").classList.add("hidden");
    return;
  }
  $("results").classList.remove("hidden");
  $("dt-win-wrap").style.display = $("dt-mode").value === "window" ? "" : "none";
  renderKpis();
  renderLifetime();
  renderDT();
  renderDiag();
  if (TREND.on) fitTrend(); else renderTrendTable();
}

function renderKpis() {
  const k = VIEW.kpi, m = VIEW.meta;
  const items = [
    [k.files, "files"], [Number(k.clusters).toLocaleString(), "clusters"],
    [k.matched == null ? "–" : Number(k.matched).toLocaleString(),
     k.matched == null ? "no light-trigger matching (old compute)" : "matched to a light trigger"],
    [k.n_ac, "anode-cathode tracks"], [k.n_anode, "anode-crossing tracks"],
    [k.points, CLS_LABEL[VIEW.cls] + " points"],
    [k.cut_pixels == null ? "–" : k.cut_pixels, `cut: < ${k.min_pixels ?? "?"} pixels`],
    [k.cut_quality == null ? "–" : k.cut_quality,
     k.cut_quality == null ? "no skeleton cut (old compute)" : `cut: far pixels > ${fmt(k.max_pix_dist, 0)} mm`],
    [k.cut_bend == null ? "–" : k.cut_bend,
     k.cut_bend == null ? "no direction cut (old compute)" : `cut: direction change > ${fmt(k.max_bend_deg, 0)}°`],
    [k.tracks_excluded, "tracks removed", k.tracks_excluded > 0],
    [k.points_excluded, "points removed", k.points_excluded > 0],
    [k.hot_files + " / " + k.files, "files with hot pixels removed"],
    [(m.efields && m.efields.length > 1 ? m.efields.map((e) => fmt(e, 1)).join(" / ") : fmt(m.efield, 1)) + " V/cm",
     (m.efield_arg === "db" ? "E from run DB HV" : m.efield_arg != null ? "E set by hand" : "E-field") +
       (m.efields && m.efields.length > 1 ? " (varies; grid " + fmt(m.efield, 1) + ")" : "") +
       ", AC window " + fmt(m.ac_win[0], 1) + "–" + fmt(m.ac_win[1], 1) + " µs",
     m.efields && m.efields.length > 1],
    [m.eps_mm != null ? fmt(m.eps_mm, 1) + " mm" : "10 mm",
     `DBSCAN eps (${m.eps_pitch != null ? fmt(m.eps_pitch, 2) + " pitch" : "default"}), ` +
       `min_samples ${m.min_samples ?? 4}`],
    [m.dqdx || "pitch", "dQ/dx path"],
    [{ sum: "sum", incr: "segments", max: "max", last: "last" }[m.train_q || "sum"], "hit-train charge"],
    [m.skip_bins ? `${m.skip_bins[0]} / ${m.skip_bins[1]}` : "0 / 0", "drift bins skipped in each fit (first / last)",
     !!(m.skip_bins && (m.skip_bins[0] || m.skip_bins[1]))],
  ];
  $("kpis").innerHTML = items.map(([v, l, w]) =>
    '<div class="kpi' + (w ? " warn" : "") + '"><div class="v">' + v +
    '</div><div class="l">' + l + "</div></div>").join("");
}

/* y-range: well-measured points (finite upper error) set the scale; points with no
   upper bound are included too unless they are > 5x that scale (non-converged fits
   at ~1e6 ms), which then sit on the top edge as red triangles. Mirrors
   auto_tau_max() in lifetime_offline.py so the GUI and saved PNG agree. */
function autoTauMax(pts) {
  const good = pts.filter((p) => p.tau_err_pos_ms != null);
  let base = good.length ? Math.max(...good.map((p) => p.tau_ms + p.tau_err_pos_ms)) : 0;
  const loose = pts.filter((p) => p.tau_err_pos_ms == null).map((p) => p.tau_ms);
  if (!base && loose.length) base = Math.min(...loose);
  const ok = loose.filter((t) => t <= 5 * base);
  return 1.3 * Math.max(base, ...ok, 1e-3);
}

/* x zoom from the "t from / to" boxes (local time; blank = that end automatic) */
function xZoom(t0, t1) {
  const read = (id) => { const v = $(id).value; return v ? new Date(v).getTime() / 1000 : NaN; };
  const a = read("t-from"), b = read("t-to");
  const lo = isFinite(a) ? a : t0, hi = isFinite(b) ? b : t1;
  return hi > lo ? [lo, hi] : [t0, t1];
}

/* lifetime plot (SVG): all classes overlaid, the selected one bold + clickable */
function renderLifetime() {
  const holder = $("lt-plot");
  holder.innerHTML = "";
  const sel = VIEW.cls, series = VIEW.series || { [sel]: VIEW.points };
  const order = ["ac", "anode", "all"].filter((c) => (series[c] || []).length && c !== sel);
  if ((series[sel] || []).length) order.push(sel);
  const allPts = order.flatMap((c) => series[c]);
  if (!allPts.length) {
    holder.innerHTML = '<div class="muted" style="padding:30px;text-align:center">No lifetime points (too few tracks).</div>';
    return;
  }
  const W = Math.max(600, holder.clientWidth || 1000), H = 380;
  const m = { l: 60, r: 20, t: 14, b: 48 };
  const iw = W - m.l - m.r, ih = H - m.t - m.b;
  const runs = VIEW.meta.runs || [];
  let t0 = Math.min(...allPts.map((p) => p.t_start_s), ...runs.map((r) => r.start));
  let t1 = Math.max(...allPts.map((p) => p.t_end_s));
  if (t1 - t0 < 600) { t0 -= 300; t1 += 300; }
  const pad = (t1 - t0) * 0.03; t0 -= pad; t1 += pad;
  const full0 = t0, full1 = t1;
  [t0, t1] = xZoom(t0, t1);
  const usable = allPts.filter((p) => !p.excluded && !p.fit_failed);
  let ymax = parseFloat($("tau-max").value);
  if (!(ymax > 0)) ymax = autoTauMax(usable);
  const xOf = (t) => m.l + (t - t0) / (t1 - t0) * iw;
  const yOf = (v) => m.t + ih - Math.min(v, ymax) / ymax * ih;
  const svg = el("svg", { viewBox: `0 0 ${W} ${H}`, width: "100%", height: H });
  LT_AX = { W, H, m, iw, ih, t0, t1, full0, full1, xOf, yOf, svg, sel, dataLo: Math.min(...allPts.map((p) => p.time_s)),
            dataHi: Math.max(...allPts.map((p) => p.time_s)) };
  const muted = cssVar("--muted", "#889"), grid = cssVar("--grid", "#333");
  for (let i = 0; i <= 5; i++) {
    const v = ymax * i / 5, y = yOf(v);
    svg.appendChild(el("line", { x1: m.l, x2: m.l + iw, y1: y, y2: y, stroke: grid }));
    svg.appendChild(el("text", { x: m.l - 6, y: y + 4, fill: muted, "font-size": 11,
      "text-anchor": "end" }, fmt(v, ymax < 2 ? 2 : 1)));
  }
  for (let i = 0; i <= 6; i++) {
    const t = t0 + (t1 - t0) * i / 6, x = xOf(t);
    svg.appendChild(el("line", { x1: x, x2: x, y1: m.t, y2: m.t + ih, stroke: grid }));
    svg.appendChild(el("text", { x, y: m.t + ih + 16, fill: muted, "font-size": 11,
      "text-anchor": "middle" }, tstr(t)));
  }
  svg.appendChild(el("text", { x: 14, y: m.t + ih / 2, fill: muted, "font-size": 12,
    transform: `rotate(-90 14 ${m.t + ih / 2})`, "text-anchor": "middle" }, "τ [ms]"));
  const defs = el("defs", {}), clip = el("clipPath", { id: "lt-clip" });
  clip.appendChild(el("rect", { x: m.l - 12, y: 0, width: iw + 24, height: m.t + ih + 1 }));
  defs.appendChild(clip); svg.appendChild(defs);
  const plot = el("g", { "clip-path": "url(#lt-clip)" });
  svg.appendChild(plot);
  const errc = cssVar("--err", "#f55");
  runs.forEach((r) => {
    const x = xOf(r.start);
    plot.appendChild(el("line", { x1: x, x2: x, y1: m.t, y2: m.t + ih, stroke: errc,
      "stroke-dasharray": "4 3" }));
    plot.appendChild(el("text", { x: x + 4, y: m.t + 12, fill: errc, "font-size": 10 }, r.label));
  });
  const warn = cssVar("--warn", "#d29922");
  const dxOf = { ac: -6, anode: 6, all: 0 };
  if (TREND.on) {
    ensureWindow();
    plot.appendChild(drawTrendBand());
    const gc = el("g", { id: "tw-curves" });
    plot.appendChild(gc);
    drawTrendCurves(gc);
  }
  const inWin = (p) => !TREND.on || (p.time_s >= TREND.t_lo && p.time_s <= TREND.t_hi);
  order.forEach((cls) => {
    const isSel = cls === sel, col = CLS_COLOR[cls];
    series[cls].forEach((p) => {
      const x = xOf(p.time_s) + dxOf[cls];
      const g = el("g", { class: "pt", opacity: (isSel ? 1 : 0.35) * (inWin(p) ? 1 : 0.4) });
      const removed = p.excluded || p.fit_failed;
      const over = !removed && p.tau_ms > ymax;
      const yv = removed ? (p.tau_ms_orig ?? p.tau_ms) : p.tau_ms;
      const y = yOf(yv);
      if (!removed && !over) {
        const up = p.tau_err_pos_ms == null ? m.t : yOf(p.tau_ms + p.tau_err_pos_ms);
        const dn = yOf(Math.max(0, p.tau_ms - (p.tau_err_neg_ms || 0)));
        g.appendChild(el("line", { x1: x, x2: x, y1: up, y2: dn, stroke: col,
          "stroke-dasharray": p.tau_err_pos_ms == null ? "3 3" : "" }));
        g.appendChild(el("line", { x1: x - 3, x2: x + 3, y1: dn, y2: dn, stroke: col }));
      }
      if (over) {
        g.appendChild(el("path", { d: `M${x - 6},${m.t + 2} L${x + 6},${m.t + 2} L${x},${m.t + 12} Z`,
          fill: col }));
      } else if (removed) {
        g.appendChild(el("circle", { cx: x, cy: Math.max(y, m.t + 6), r: 5, fill: "none",
          stroke: muted, "stroke-width": 1.5 }));
      } else {
        g.appendChild(el("circle", { cx: x, cy: y, r: isSel ? 5.5 : 4, fill: col,
          stroke: p.n_excluded ? warn : "#000", "stroke-width": p.n_excluded ? 2.5 : 0.5 }));
      }
      if (isSel && PT && PT.i === p.index && PT.cls === cls) {
        g.appendChild(el("circle", { cx: x, cy: over ? m.t + 7 : Math.max(y, m.t + 6), r: 9,
          fill: "none", stroke: col, "stroke-width": 2 }));
      }
      g.appendChild(el("circle", { cx: x, cy: over ? m.t + 7 : Math.max(y, m.t + 6), r: 10,
        fill: "transparent" }));
      const tip = `${CLS_LABEL[cls]} point ${p.index + 1}  ${tstr(p.time_s)}\nτ = ${fmt(p.tau_ms, 3)} ms` +
        ` (+${fmt(p.tau_err_pos_ms, 3)} / -${fmt(p.tau_err_neg_ms, 3)})\n${p.n_tracks} tracks` +
        (p.n_excluded ? `, ${p.n_excluded} removed (was ${fmt(p.tau_ms_orig, 3)} ms)` : "") +
        (p.excluded ? "\nPOINT REMOVED" : "") + (p.fit_failed ? "\nfit failed" : "") +
        (isSel ? "" : "\n(click to switch to this class)");
      g.appendChild(el("title", {}, tip));
      g.onclick = async () => {
        if (!isSel) { $("cls").value = cls; saveForm(); await refreshView(); }
        openPoint(p.index);
      };
      plot.appendChild(g);
    });
  });
  if (TREND.on) plot.appendChild(drawTrendHandles());
  holder.appendChild(svg);
}

/* ------------------------------------------------- windowed trend fit -- */
/* TREND: the fit window [t_lo, t_hi] (unix s) and model, kept in localStorage.
   TFIT: last /api/trend reply ({classes: {cls: {fits: {model: fit}, best}}}). */
let LT_AX = null;
let TREND = { on: false, model: "best", t_lo: null, t_hi: null };
let TFIT = null, TFIT_SEQ = 0, TFIT_TIMER = null, DRAG = null;
function saveTrend() {
  try { localStorage.setItem("offline-lifetime-trend", JSON.stringify(TREND)); } catch (e) {}
}
function restoreTrend() {
  try { Object.assign(TREND, JSON.parse(localStorage.getItem("offline-lifetime-trend") || "{}")); } catch (e) {}
  $("tw-on").checked = !!TREND.on;
  $("tw-model").value = TREND.model || "best";
}
/* default / repair the window: whole series, or clamp into the plotted range
   (a different results folder may have been opened since it was saved) */
function ensureWindow(reset) {
  const a = LT_AX;
  if (!a) return;
  const pad = Math.max(60, (a.dataHi - a.dataLo) * 0.01);
  const bad = TREND.t_lo == null || TREND.t_hi == null || TREND.t_hi <= TREND.t_lo ||
    TREND.t_hi < a.full0 || TREND.t_lo > a.full1;
  if (reset || bad) { TREND.t_lo = a.dataLo - pad; TREND.t_hi = a.dataHi + pad; }
  TREND.t_lo = Math.max(TREND.t_lo, a.full0); TREND.t_hi = Math.min(TREND.t_hi, a.full1);
  $("tw-range").textContent = tstr(TREND.t_lo) + " → " + tstr(TREND.t_hi);
}
function fitFor(cls) {
  const r = TFIT && TFIT.classes[cls];
  if (!r) return null;
  const m = TREND.model === "best" ? r.best : TREND.model;
  const f = m && r.fits[m];
  return f && f.status === "ok" ? f : null;
}
function drawTrendBand() {
  const a = LT_AX, g = el("g", {});
  const x0 = a.xOf(TREND.t_lo), x1 = a.xOf(TREND.t_hi);
  const band = el("rect", { class: "tw-band", x: x0, y: a.m.t, width: Math.max(1, x1 - x0), height: a.ih,
    fill: cssVar("--accent", "#4f9dff"), "fill-opacity": 0.07 });
  band.appendChild(el("title", {}, "drag to move the fit window"));
  band.addEventListener("pointerdown", (e) => startDrag(e, "band"));
  g.appendChild(band);
  return g;
}
function drawTrendHandles() {
  const a = LT_AX, g = el("g", {}), col = cssVar("--accent", "#4f9dff");
  [["lo", TREND.t_lo], ["hi", TREND.t_hi]].forEach(([which, t]) => {
    const x = a.xOf(t);
    const h = el("g", { class: "tw-handle", "data-w": which });
    h.appendChild(el("line", { x1: x, x2: x, y1: a.m.t, y2: a.m.t + a.ih, stroke: col, "stroke-width": 2 }));
    h.appendChild(el("rect", { x: x - 5, y: a.m.t + a.ih / 2 - 14, width: 10, height: 28, rx: 3, fill: col }));
    h.appendChild(el("rect", { x: x - 8, y: a.m.t, width: 16, height: a.ih, fill: "transparent" }));
    h.appendChild(el("title", {}, (which === "lo" ? "window start " : "window end ") + tstr(t) + " (drag)"));
    h.addEventListener("pointerdown", (e) => startDrag(e, which));
    g.appendChild(h);
  });
  return g;
}
function drawTrendCurves(g) {
  const a = LT_AX;
  g.innerHTML = "";
  const order = ["ac", "anode", "all"].filter((c) => c !== a.sel).concat([a.sel]);
  order.forEach((cls) => {
    const f = fitFor(cls);
    if (!f) return;
    const isSel = cls === a.sel;
    const sig = f.curve.sigma_ms;
    if (isSel && sig && sig.every((v) => v != null && isFinite(v))) {   // ±1σ band
      const yc = (v) => a.yOf(Math.min(a.yMax ?? Infinity, Math.max(0, v))).toFixed(1);
      const up = f.curve.t_s.map((t, i) => (i ? "L" : "M") + a.xOf(t).toFixed(1) + "," + yc(f.curve.tau_ms[i] + sig[i]));
      const dn = f.curve.t_s.map((t, i) => "L" + a.xOf(t).toFixed(1) + "," + yc(f.curve.tau_ms[i] - sig[i])).reverse();
      const b = el("path", { class: "tw-sigma", d: up.join("") + dn.join("") + "Z", fill: CLS_COLOR[cls],
        opacity: 0.18, stroke: "none", "pointer-events": "none" });
      b.appendChild(el("title", {}, `${CLS_LABEL[cls]} ${f.label} fit ±1σ`));
      g.appendChild(b);
    }
    const d = f.curve.t_s.map((t, i) => (i ? "L" : "M") + a.xOf(t).toFixed(1) + "," +
      a.yOf(Math.max(0, f.curve.tau_ms[i])).toFixed(1)).join("");
    const p = el("path", { class: "tw-curve", d, fill: "none", stroke: CLS_COLOR[cls],
      "stroke-width": isSel ? 2.5 : 1.2, opacity: isSel ? 1 : 0.4 });
    p.appendChild(el("title", {}, `${CLS_LABEL[cls]}: ${f.label} fit, χ²/ndf ${fmt(f.chi2_ndf, 2)}` +
      (isSel ? "" : "\n(click to switch to this class)")));
    if (!isSel) p.onclick = () => switchClass(cls);
    g.appendChild(p);
  });
}
async function switchClass(cls) {
  $("cls").value = cls; saveForm();
  PT = null; $("point-card").classList.add("hidden");
  await refreshView();
}
/* drag: x in client px -> plot time via the SVG's on-screen scale */
function startDrag(e, which) {
  e.preventDefault(); e.stopPropagation();
  const a = LT_AX, r = a.svg.getBoundingClientRect(), k = a.W / r.width;
  const toT = (cx) => a.t0 + ((cx - r.left) * k - a.m.l) / a.iw * (a.t1 - a.t0);
  DRAG = { which, t: toT(e.clientX), lo: TREND.t_lo, hi: TREND.t_hi, toT };
  $("lt-plot").classList.add("dragging");
  const move = (ev) => {
    const t = Math.min(a.t1, Math.max(a.t0, DRAG.toT(ev.clientX)));
    const minW = (a.t1 - a.t0) * 0.005;
    if (which === "lo") TREND.t_lo = Math.min(t, TREND.t_hi - minW);
    else if (which === "hi") TREND.t_hi = Math.max(t, TREND.t_lo + minW);
    else {
      const w = DRAG.hi - DRAG.lo;
      let lo = DRAG.lo + (t - DRAG.t);
      lo = Math.min(Math.max(lo, a.full0), a.full1 - w);
      TREND.t_lo = lo; TREND.t_hi = lo + w;
    }
    renderLifetime();          // cheap SVG redraw; the old handle is gone, the window listeners stay
    scheduleTrendFit(150);
  };
  const up = () => {
    window.removeEventListener("pointermove", move);
    window.removeEventListener("pointerup", up);
    $("lt-plot").classList.remove("dragging");
    DRAG = null; saveTrend(); scheduleTrendFit(0);
  };
  window.addEventListener("pointermove", move);
  window.addEventListener("pointerup", up);
}
function scheduleTrendFit(ms) {
  clearTimeout(TFIT_TIMER);
  TFIT_TIMER = setTimeout(fitTrend, ms);
}
async function fitTrend() {
  if (!TREND.on || !VIEW) { TFIT = null; renderTrendTable(); return; }
  ensureWindow();
  const seq = ++TFIT_SEQ;
  try {
    const r = await api(`/api/trend?t_lo=${TREND.t_lo}&t_hi=${TREND.t_hi}`);
    if (seq !== TFIT_SEQ) return;            // a newer window is already being fitted
    TFIT = r;
  } catch (e) { TFIT = null; toast(e.message); }
  const gc = document.getElementById("tw-curves");
  if (gc && LT_AX) drawTrendCurves(gc); else renderLifetime();
  renderTrendTable();
}
const fmtP = (v) => {
  if (v == null || !isFinite(v)) return "–";
  const a = Math.abs(v);
  return a !== 0 && (a < 1e-3 || a >= 1e4) ? v.toExponential(2) : v.toPrecision(3);
};
function renderTrendTable() {
  const box = $("tw-table");
  if (!TREND.on || !TFIT) { box.innerHTML = ""; return; }
  const sel = VIEW.cls;
  const models = TREND.model === "best" ? TFIT.models : [TREND.model];
  let html = `<table class="tf"><tr><th>class</th><th>model</th><th>parameters (t in h from ${tstr(TFIT.t_lo)})</th>` +
    `<th>χ² / ndf</th><th>points</th><th>AIC</th></tr>`;
  ["ac", "anode", "all"].forEach((cls) => {
    const r = TFIT.classes[cls];
    models.forEach((m, j) => {
      const f = r.fits[m];
      const shown = TREND.model === "best" ? m === r.best : true;
      const rowCls = (cls === sel ? (shown ? "sel" : "") : "faint");
      const ps = f.status === "ok"
        ? f.params.map((q) => `${q.name} = ${fmtP(q.value)} ± ${fmtP(q.error)} ${q.unit}`).join(", ") +
          (f.at_bound ? ' <span class="muted">(T/c at its limit)</span>' : "") +
          (f.derived ? '<br><span class="muted">' + f.derived.map((q) =>
            `${q.name} ≈ ${fmtP(q.value)} ± ${fmtP(q.error)} ${q.unit}`).join(", ") + "</span>" : "")
        : `<span class="muted">${f.status}</span>`;
      html += `<tr class="${rowCls}" data-cls="${cls}"><td style="color:${CLS_COLOR[cls]}">${j ? "" : CLS_LABEL[cls]}</td>` +
        `<td${f.best ? ' class="best"' : ""} title="${TFIT.formulas[m]}">${TFIT.labels[m]}${f.best ? " ★" : ""}</td>` +
        `<td class="mono">${ps}</td>` +
        `<td>${f.status === "ok" ? fmt(f.chi2, 1) + " / " + f.ndf + " = " + fmt(f.chi2_ndf, 2) : "–"}</td>` +
        `<td>${f.n_points}</td><td>${f.status === "ok" ? fmt(f.aic, 1) : "–"}</td></tr>`;
    });
  });
  html += `</table><div class="muted small" style="margin-top:4px">★ lowest AIC (χ² + 2·parameters) for that class. ` +
    `Formulas (t in hours from the window start): ${TFIT.models.map((m) => TFIT.labels[m] + ": <b>" + TFIT.formulas[m] + "</b>").join(" · ")}. ` +
    `Shaded band: ±1σ of the selected class's curve from the parameter covariance (σ² = J·C·Jᵀ, correlations included). ` +
    `Each lifetime point is itself a fit of dQ/dx(t) = A·exp(−t/τ) to the median dQ/dx per drift bin. ` +
    `Points without an upper error bound, and removed points, are not fitted. ` +
    `Impurity model: ρ [ppb O₂-eq] ≈ 0.3 / τ [ms] (field dependent, estimate); S = ρ∞ / T is the source rate.</div>`;
  box.innerHTML = html;
  box.querySelectorAll("tr[data-cls]").forEach((tr) => {
    if (tr.dataset.cls !== sel) tr.onclick = () => switchClass(tr.dataset.cls);
  });
}

/* point inspector */
async function openPoint(i, keepScroll) {
  let data;
  const cls = VIEW ? VIEW.cls : "all";
  try { data = await api(`/api/point?i=${i}&cls=${cls}`); } catch (e) { toast(e.message); return; }
  PT = { i, cls, data, hover: null, imgKind: PT ? PT.imgKind : "fit" };
  $("point-card").classList.remove("hidden");
  renderPoint();
  renderLifetime();
  if (!keepScroll) $("point-card").scrollIntoView({ behavior: "smooth", block: "start" });
}
function trackColor(i, ex) {
  if (ex) return cssVar("--muted", "#888");
  return `hsl(${(i * 47) % 360} 75% 58%)`;
}
function renderPoint() {
  const p = PT.data.point, tr = PT.data.tracks;
  $("pt-title").textContent = `${CLS_LABEL[PT.cls]} point ${p.index + 1}  ·  ${tstr(p.t_start_s)} – ${tstr(p.t_end_s)}`;
  let tau = `τ = ${fmt(p.tau_ms, 3)} +${fmt(p.tau_err_pos_ms, 3)} −${fmt(p.tau_err_neg_ms, 3)} ms`;
  if (p.fit_failed) tau = "fit failed with the remaining tracks";
  if (p.n_excluded && !p.fit_failed) tau += `  (was ${fmt(p.tau_ms_orig, 3)} ms)`;
  if (p.excluded) tau += "  ·  POINT REMOVED from plot / CSV";
  const F = PT.data.fit;
  if (F) tau += `  ·  fit ${F.formula} to the median dQ/dx per drift bin: A = ${fmt(F.A, 1)} ke⁻/cm, ` +
    `τ = ${fmt(F.tau_us, 1)} µs` + (F.chi2 != null ? `, χ²/ndf = ${fmt(F.chi2, 1)} / ${F.ndf}` : "") +
    ` (${F.n_bins} bins; τ errors from MINOS, Δχ² = 1; band ±1σ)`;
  $("pt-tau").textContent = tau;
  const tg = $("pt-toggle");
  tg.textContent = p.excluded ? "Restore point" : "Remove point";
  tg.className = p.excluded ? "" : "danger";
  $("pt-restore-tracks").disabled = !p.n_excluded;
  $("pt-prev").disabled = p.index === 0;
  $("pt-next").disabled = p.index >= VIEW.points.length - 1;
  $("pt-count").textContent = `${tr.length} tracks, ${p.n_excluded} removed — hover to highlight`;
  const list = $("pt-tracks");
  list.innerHTML = "";
  tr.forEach((t, i) => {
    const row = document.createElement("div");
    row.className = "trow" + (t.excluded ? " ex" : "");
    row.innerHTML = `<span class="sw" style="background:${trackColor(i, t.excluded)}"></span>` +
      `<span><span class="mono">#${t.seq}</span> <span style="color:${CLS_COLOR[t.cls]}">${t.cls === "ac" ? "AC" : "anode"}</span>` +
      ` <span class="muted">${t.n_hits} hits · ${fmt(t.span_us, 0)} µs · ` +
      `far px ${fmt(t.max_pix_dist, 0)} mm · bend ${fmt(t.max_bend_deg, 0)}°</span><br>` +
      `<span class="muted small" title="${t.file}">${t.file.replace(/^converted_/, "").slice(0, 46)}</span></span>`;
    const b = document.createElement("button");
    b.textContent = t.excluded ? "Restore" : "Remove";
    b.className = t.excluded ? "secondary" : "danger";
    b.onclick = () => toggleTrack(t, b);
    row.appendChild(b);
    row.onmouseenter = () => { PT.hover = i; drawTracks(); };
    row.onmouseleave = () => { PT.hover = null; drawTracks(); };
    list.appendChild(row);
  });
  drawTracks();
  loadPointImg();
}
function drawView(canvas, getA, getB, rangeA, rangeB, invertB) {
  const ctx = canvas.getContext("2d");
  const W = canvas.width, H = canvas.height, pad = 28;
  ctx.fillStyle = cssVar("--bg", "#0e1116");
  ctx.fillRect(0, 0, W, H);
  ctx.strokeStyle = cssVar("--axis", "#3a4452");
  ctx.strokeRect(pad, 6, W - pad - 6, H - pad - 6);
  ctx.fillStyle = cssVar("--muted", "#889");
  ctx.font = "10px sans-serif";
  ctx.fillText(fmt(rangeA[0], 0), pad, H - 12);
  ctx.fillText(fmt(rangeA[1], 0), W - 30, H - 12);
  ctx.fillText(fmt(invertB ? rangeB[1] : rangeB[0], 0), 2, H - pad);
  ctx.fillText(fmt(invertB ? rangeB[0] : rangeB[1], 0), 2, 16);
  const sx = (v) => pad + (v - rangeA[0]) / (rangeA[1] - rangeA[0] || 1) * (W - pad - 6);
  const sy = (v) => {
    const f = (v - rangeB[0]) / (rangeB[1] - rangeB[0] || 1);
    return invertB ? 6 + f * (H - pad - 6) : H - pad - f * (H - pad - 6);
  };
  const tr = PT.data.tracks;
  const order = tr.map((_, i) => i).filter((i) => i !== PT.hover);
  if (PT.hover != null) order.push(PT.hover);
  order.forEach((i) => {
    const t = tr[i], hov = i === PT.hover;
    ctx.fillStyle = trackColor(i, t.excluded);
    ctx.globalAlpha = PT.hover == null ? (t.excluded ? 0.35 : 0.85) : hov ? 1 : 0.15;
    const r = hov ? 3 : 1.7;
    const A = getA(t), B = getB(t);
    for (let k = 0; k < A.length; k++) ctx.fillRect(sx(A[k]) - r / 2, sy(B[k]) - r / 2, r, r);
  });
  ctx.globalAlpha = 1;
}
function drawTracks() {
  const tr = PT.data.tracks;
  let xs = [], ys = [], zs = [];
  tr.forEach((t) => { xs = xs.concat(t.x); ys = ys.concat(t.y); zs = zs.concat(t.z); });
  const rng = (a) => a.length ? [Math.min(...a), Math.max(...a)] : [0, 1];
  const rx = rng(xs), ry = rng(ys);
  const lo = Math.min(rx[0], ry[0]), hi = Math.max(rx[1], ry[1]);
  drawView($("cv-xy"), (t) => t.x, (t) => t.y, [lo, hi], [lo, hi], false);
  const zmax = Math.max(VIEW.meta.ac_win[1], ...zs);  // anode tracks: drift from t0
  drawView($("cv-xz"), (t) => t.x, (t) => t.z, [lo, hi], [0, zmax], true);
}
async function loadPointImg() {
  const box = $("pt-img");
  document.querySelectorAll(".tabs button").forEach((b) =>
    b.classList.toggle("active", b.dataset.k === PT.imgKind));
  box.innerHTML = loadingHTML("Drawing fit…");
  const url = `/api/point_png?i=${PT.i}&kind=${PT.imgKind}&cls=${PT.cls}&t=${Date.now()}`;
  const res = await fetch(url);
  if (!res.ok) {
    let msg = "no plot";
    try { msg = (await res.json()).error; } catch (e) {}
    box.innerHTML = `<div class="muted small">${msg}</div>`;
    return;
  }
  const blob = await res.blob();
  box.innerHTML = "";
  const img = document.createElement("img");
  img.className = "pimg";
  img.src = URL.createObjectURL(blob);
  box.appendChild(img);
}
async function toggleTrack(t, btn) {
  btn.disabled = true;
  try {
    await postJSON("/api/exclude_track", { key: t.key, excluded: !t.excluded });
    await refreshView();
    await openPoint(PT.i, true);
  } catch (e) { toast(e.message); btn.disabled = false; }
}
async function togglePoint() {
  const p = PT.data.point;
  try {
    await postJSON("/api/exclude_point", { key: p.key, excluded: !p.excluded });
    await refreshView();
    await openPoint(PT.i, true);
  } catch (e) { toast(e.message); }
}
async function restoreTracks() {
  try {
    for (const t of PT.data.tracks.filter((t) => t.excluded))
      await postJSON("/api/exclude_track", { key: t.key, excluded: false });
    await refreshView();
    await openPoint(PT.i, true);
  } catch (e) { toast(e.message); }
}

/* dT slices (SVG small multiples) */
function renderDT() {
  const grid = $("dt-grid");
  grid.innerHTML = "";
  const E = VIEW.dt_edges, win = VIEW.meta.ac_win, logy = $("dt-log").checked;
  const W = 280, H = 150, m = { l: 34, r: 6, t: 4, b: 20 };
  const iw = W - m.l - m.r, ih = H - m.t - m.b;
  const muted = cssVar("--muted", "#889"), text = cssVar("--text", "#ddd");
  const orange = "#f08c2e", green = cssVar("--ok", "#3fb950");
  VIEW.h_all.forEach((ha, s) => {
    const hac = VIEW.h_ac[s];
    const card = document.createElement("div");
    card.className = "dtc click" + (VIEW.slice_excluded[s] ? " ex" : "") +
      (EV && EV.slice === s ? " sel" : "");
    const n_all = ha.reduce((a, b) => a + b, 0), n_ac = hac.reduce((a, b) => a + b, 0);
    card.innerHTML = `<div class="tt">${VIEW.titles[s]} · ${n_all} cl, ${n_ac} AC</div>`;
    const vmax = Math.max(1, ...ha, ...hac);
    const yOf = (v) => {
      if (logy) return m.t + ih - (v > 0 ? Math.log10(v) / Math.log10(vmax * 1.5) : -1) * ih;
      return m.t + ih - v / (vmax * 1.1) * ih;
    };
    const xOf = (v) => m.l + (v - E[0]) / (E[E.length - 1] - E[0]) * iw;
    const svg = el("svg", { viewBox: `0 0 ${W} ${H}`, width: "100%" });
    svg.appendChild(el("rect", { x: xOf(win[0]), y: m.t, width: xOf(win[1]) - xOf(win[0]),
      height: ih, fill: green, opacity: 0.15 }));
    const step = (h, close) => {
      let d = "", y0 = m.t + ih;
      for (let i = 0; i < h.length; i++) {
        const y = h[i] > 0 ? Math.min(yOf(h[i]), m.t + ih) : m.t + ih;
        d += (i === 0 ? `M${xOf(E[0])},${y0}` : "") + ` L${xOf(E[i])},${y} L${xOf(E[i + 1])},${y}`;
      }
      return d + (close ? ` L${xOf(E[E.length - 1])},${y0} Z` : "");
    };
    svg.appendChild(el("path", { d: step(hac, true), fill: orange, opacity: 0.85, stroke: "none" }));
    svg.appendChild(el("path", { d: step(ha, false), fill: "none", stroke: text, "stroke-width": 1 }));
    svg.appendChild(el("line", { x1: m.l, x2: m.l + iw, y1: m.t + ih, y2: m.t + ih, stroke: muted }));
    [0, 100, 200, 300, 400, 500].filter((v) => v <= E[E.length - 1]).forEach((v) =>
      svg.appendChild(el("text", { x: xOf(v), y: H - 6, fill: muted, "font-size": 9,
        "text-anchor": "middle" }, v)));
    svg.appendChild(el("text", { x: m.l - 4, y: m.t + 9, fill: muted, "font-size": 9,
      "text-anchor": "end" }, vmax));
    card.appendChild(svg);
    card.onclick = () => openEvents(s, 0);
    grid.appendChild(card);
  });
}

/* ------------------------------------------- trigger match + quality -- */
function histSVG(edges, series, opts) {
  // series: [{h, color, fill}] ; opts: {logy, bands:[{lo,hi,color}], lines:[{x,color}], xlabel}
  const W = 380, H = 170, m = { l: 36, r: 8, t: 6, b: 26 };
  const iw = W - m.l - m.r, ih = H - m.t - m.b;
  const muted = cssVar("--muted", "#889");
  const vmax = Math.max(1, ...series.flatMap((s) => s.h));
  const x0 = edges[0], x1 = edges[edges.length - 1];
  const xOf = (v) => m.l + (v - x0) / (x1 - x0) * iw;
  const yOf = (v) => opts.logy
    ? m.t + ih - (v > 0 ? Math.log10(v + 1) / Math.log10(vmax + 1) : 0) * ih
    : m.t + ih - v / vmax * ih;
  const svg = el("svg", { viewBox: `0 0 ${W} ${H}`, width: "100%" });
  (opts.bands || []).forEach((b) => svg.appendChild(el("rect", { x: xOf(b.lo), y: m.t,
    width: Math.max(1, xOf(b.hi) - xOf(b.lo)), height: ih, fill: b.color, opacity: 0.25 })));
  series.forEach((s) => {
    let d = `M${xOf(edges[0])},${m.t + ih}`;
    s.h.forEach((v, i) => { const y = yOf(v); d += ` L${xOf(edges[i])},${y} L${xOf(edges[i + 1])},${y}`; });
    d += ` L${xOf(x1)},${m.t + ih}`;
    svg.appendChild(el("path", { d: s.fill ? d + " Z" : d, fill: s.fill ? s.color : "none",
      "fill-opacity": 0.35, stroke: s.color, "stroke-width": 1.3 }));
  });
  (opts.lines || []).forEach((l) => svg.appendChild(el("line", { x1: xOf(l.x), x2: xOf(l.x),
    y1: m.t, y2: m.t + ih, stroke: l.color, "stroke-dasharray": "4 3" })));
  svg.appendChild(el("line", { x1: m.l, x2: m.l + iw, y1: m.t + ih, y2: m.t + ih, stroke: muted }));
  for (let i = 0; i <= 4; i++) {
    const v = x0 + (x1 - x0) * i / 4;
    svg.appendChild(el("text", { x: xOf(v), y: H - 12, fill: muted, "font-size": 9,
      "text-anchor": "middle" }, fmt(v, 0)));
  }
  svg.appendChild(el("text", { x: m.l + iw / 2, y: H - 1, fill: muted, "font-size": 9,
    "text-anchor": "middle" }, opts.xlabel || ""));
  svg.appendChild(el("text", { x: m.l - 4, y: m.t + 9, fill: muted, "font-size": 9,
    "text-anchor": "end" }, vmax));
  return svg;
}
function renderDiag() {
  const d = VIEW.diag || {};
  const card = $("diag-card");
  card.classList.toggle("hidden", !d.t0 && !d.quality);
  const m = VIEW.meta, win = m.t0_win || [-2, 2];
  const orange = CLS_COLOR.anode, err = cssVar("--err", "#f55"), text = cssVar("--text", "#ddd");
  ["t0-plot", "t0z-plot", "q-plot", "b-plot"].forEach((id) => $(id).innerHTML = "");
  if (d.t0) {
    const fullDrift = (m.ac_win[0] + m.ac_win[1]) / 2;
    $("t0-title").textContent = `Cluster start − light trigger: ${d.t0.n_matched} of ` +
      `${d.t0.n_clusters} clusters matched (log y; dashed = full drift)`;
    $("t0-plot").appendChild(histSVG(d.t0.edges, [{ h: d.t0.h, color: text }],
      { logy: true, bands: [{ lo: win[0], hi: win[1], color: orange }],
        lines: [{ x: fullDrift, color: err }], xlabel: "t_min − t0 [µs]" }));
    $("t0z-plot").appendChild(histSVG(d.t0.edges_zoom, [{ h: d.t0.h_zoom, color: text, fill: true }],
      { bands: [{ lo: win[0], hi: win[1], color: orange }], xlabel: "t_min − t0 [µs]" }));
  } else {
    $("t0-title").textContent = "No light-trigger matching in this output (old compute).";
  }
  if (d.quality) {
    const q = d.quality.by_cls;
    $("q-title").innerHTML = "Farthest pixel from the track skeleton (pixel-cut survivors): " +
      ["ac", "anode"].map((c) => `<span style="color:${CLS_COLOR[c]}">${CLS_LABEL[c]} ` +
        `${q[c].n} (${q[c].n_cut} cut)</span>`).join(", ");
    $("q-plot").appendChild(histSVG(d.quality.edges,
      ["ac", "anode"].map((c) => ({ h: q[c].h, color: CLS_COLOR[c] })),
      { lines: m.max_pix_dist ? [{ x: m.max_pix_dist, color: err }] : [],
        xlabel: "farthest pixel [mm] (80 = overflow)" }));
  } else {
    $("q-title").textContent = "";
  }
  if (d.bend) {
    const b = d.bend.by_cls;
    $("b-title").innerHTML = "Largest direction change along the skeleton: " +
      ["ac", "anode"].map((c) => `<span style="color:${CLS_COLOR[c]}">${CLS_LABEL[c]} ` +
        `${b[c].n} (${b[c].n_cut} cut)</span>`).join(", ");
    $("b-plot").appendChild(histSVG(d.bend.edges,
      ["ac", "anode"].map((c) => ({ h: b[c].h, color: CLS_COLOR[c] })),
      { lines: m.max_bend_deg ? [{ x: m.max_bend_deg, color: err }] : [],
        xlabel: "direction change [deg]" }));
  } else {
    $("b-title").textContent = "";
  }
}

/* ---------------------------------------------------- event displays -- */
let EV = null;            // { slice, page, data, sel }
const VIRIDIS = [[68, 1, 84], [59, 82, 139], [33, 145, 140], [94, 201, 98], [253, 231, 37]];
function viridis(f) {
  f = Math.min(1, Math.max(0, f)) * (VIRIDIS.length - 1);
  const i = Math.min(VIRIDIS.length - 2, Math.floor(f)), u = f - i;
  const c = VIRIDIS[i].map((a, k) => Math.round(a + (VIRIDIS[i + 1][k] - a) * u));
  return `rgb(${c[0]},${c[1]},${c[2]})`;
}
function evQuery() {
  const v = (id) => $(id).value.trim();
  return `${dtQuery()}&slice=${EV.slice}&page=${EV.page}&per_page=${v("ev-per")}` +
    `&nhit_min=${v("ev-nmin")}&nhit_max=${v("ev-nmax")}&dt_lo=${v("ev-dlo")}&dt_hi=${v("ev-dhi")}` +
    `&ev_cls=${$("ev-cls").value}`;
}
async function openEvents(s, page) {
  const fresh = !EV || EV.slice !== s;
  EV = { slice: s, page: page || 0, data: fresh ? null : EV.data, sel: fresh ? null : EV.sel };
  $("ev-card").classList.remove("hidden");
  $("ev-title").textContent = VIEW.titles[s];
  $("ev-msg").textContent = "Loading clusters… (the first look at a file re-clusters it, ~10 s per file)";
  if (fresh) { $("ev-grid").innerHTML = ""; $("ev-sel").classList.add("hidden"); }
  renderDT();
  if (fresh) $("ev-card").scrollIntoView({ behavior: "smooth", block: "start" });
  let r;
  try { r = await api("/api/events?" + evQuery()); } catch (e) {
    $("ev-msg").textContent = "Error: " + e.message;
    return;
  }
  if (!EV || EV.slice !== s) return;          // user moved on meanwhile
  EV.data = r;
  EV.page = r.page;
  if (EV.sel != null && !r.events.some((e) => e.j === EV.sel)) EV.sel = null;
  renderEvents();
}
function renderEvents() {
  const r = EV.data;
  $("ev-title").textContent = r.title;
  $("ev-count").textContent = `${r.n_match} of ${r.n_slice} clusters pass the filter`;
  $("ev-page").textContent = `page ${r.page + 1} / ${r.pages}`;
  $("ev-prev").disabled = r.page <= 0;
  $("ev-next").disabled = r.page >= r.pages - 1;
  $("ev-point").classList.toggle("hidden", r.dt_mode !== "lifetime");
  $("ev-nmin").placeholder = r.nhit_range[0];
  $("ev-nmax").placeholder = r.nhit_range[1];
  $("ev-msg").textContent = r.events.length ? "" : "No clusters pass the filter.";
  const byZ = $("ev-color").value === "z";
  const byD = $("ev-color").value === "d";
  $("ev-cb-lo").textContent = byD ? "0 mm" : byZ ? "0 µs" : "low q";
  $("ev-cb-hi").textContent = byD ? `${fmt(r.max_pix_dist || 13, 0)} mm (red = beyond)` :
    byZ ? `${fmt(r.ac_win[1], 0)} µs` : "high q";
  const grid = $("ev-grid");
  grid.innerHTML = "";
  r.events.forEach((e) => {
    const card = document.createElement("div");
    card.className = "evc" + (e.j === EV.sel ? " sel" : "");
    card.innerHTML = `<div class="tt">${tstr(e.time_s)} · #${e.k} · ${e.nhit} hits · ` +
      `${e.npx} px · ΔT ${fmt(e.span_us, 1)} µs` +
      (e.t0_dt != null ? ` · t<sub>min</sub>−t<sub>0</sub> ${fmt(e.t0_dt, 1)} µs` : "") +
      evTag(e, r) + "</div>";
    const cv = document.createElement("canvas");
    cv.width = 560; cv.height = 270;
    card.appendChild(cv);
    card.onclick = () => { EV.sel = e.j; renderEvents(); };
    grid.appendChild(card);
    drawEventCard(cv, e, r);
  });
  const sel = r.events.find((e) => e.j === EV.sel);
  $("ev-sel").classList.toggle("hidden", !sel);
  if (sel) drawEventBig(sel, r);
}
function evTag(e, r) {
  if (!e.cls) return "";
  const name = e.cls === "ac" ? "AC" : "anode";
  if (e.reason === "ok")
    return ` · <b style="color:${CLS_COLOR[e.cls]}">${name}</b> (far px ${fmt(e.max_pix_dist, 0)} mm, ` +
      `bend ${fmt(e.max_bend_deg, 0)}°)`;
  const why = e.reason === "pixels" ? `&lt; ${r.min_pixels} pixels`
    : e.reason === "bend" ? `direction change ${fmt(e.max_bend_deg, 0)}° &gt; ${fmt(r.max_bend_deg, 0)}°`
    : `far pixels (max ${fmt(e.max_pix_dist, 0)} mm)`;
  return ` · <span style="color:var(--err)">${name} candidate, cut: ${why}</span>`;
}
function evColors(e, r) {
  if ($("ev-color").value === "d")
    return e.hit_dist.map((d) => d > (r.max_pix_dist || 13) ? "#ff4d4d" : viridis(d / (r.max_pix_dist || 13)));
  if ($("ev-color").value === "z") return e.z.map((z) => viridis(z / r.ac_win[1]));
  const qs = e.q.slice().sort((a, b) => a - b);
  const lo = qs[Math.floor(qs.length * 0.05)], hi = qs[Math.floor(qs.length * 0.95)] || lo + 1;
  return e.q.map((q) => viridis((q - lo) / (hi - lo || 1)));
}
/* one scatter panel: hits (A, B) into box (x0, y0, w, h) with ranges ra / rb */
function evPanel(ctx, A, B, cols, box, ra, rb, invertB, r, opts) {
  const [x0, y0, w, h] = box;
  ctx.fillStyle = cssVar("--bg", "#0e1116");
  ctx.fillRect(x0, y0, w, h);
  ctx.strokeStyle = cssVar("--axis", "#3a4452");
  ctx.lineWidth = 1;
  ctx.strokeRect(x0 + 0.5, y0 + 0.5, w - 1, h - 1);
  const sx = (v) => x0 + (v - ra[0]) / (ra[1] - ra[0]) * w;
  const sy = (v) => {
    const f = (v - rb[0]) / (rb[1] - rb[0]);
    return invertB ? y0 + f * h : y0 + h - f * h;
  };
  if (opts.acBand) {          // AC window: where a full-drift track should end
    ctx.fillStyle = cssVar("--ok", "#3fb950");
    ctx.globalAlpha = 0.12;
    ctx.fillRect(x0, sy(r.ac_win[0]), w, sy(r.ac_win[1]) - sy(r.ac_win[0]));
    ctx.globalAlpha = 1;
  }
  const rad = opts.rad || 2.2;
  for (let k = 0; k < A.length; k++) {
    ctx.fillStyle = cols[k];
    ctx.fillRect(sx(A[k]) - rad / 2, sy(B[k]) - rad / 2, rad, rad);
  }
  if (opts.poly && opts.poly[0].length > 1) {   // track skeleton
    const [PA, PB] = opts.poly;
    ctx.save();
    ctx.beginPath();
    ctx.rect(x0, y0, w, h);
    ctx.clip();
    ctx.strokeStyle = cssVar("--text", "#fff");
    ctx.globalAlpha = 0.85;
    ctx.lineWidth = opts.lw || 1.2;
    ctx.beginPath();
    PA.forEach((a, i) => (i ? ctx.lineTo : ctx.moveTo).call(ctx, sx(a), sy(PB[i])));
    ctx.stroke();
    ctx.restore();
  }
  if (opts.labels) {
    ctx.fillStyle = cssVar("--muted", "#889");
    ctx.font = "11px sans-serif";
    ctx.fillText(fmt(ra[0], 0), x0 + 2, y0 + h + 13);
    ctx.fillText(fmt(ra[1], 0), x0 + w - 24, y0 + h + 13);
    ctx.fillText(fmt(invertB ? rb[0] : rb[1], 0), x0 - 30, y0 + 10);
    ctx.fillText(fmt(invertB ? rb[1] : rb[0], 0), x0 - 30, y0 + h);
  }
}
function zRange(e, r) { return [0, Math.max(r.ac_win[1] + 10, ...e.z)]; }
function drawEventCard(cv, e, r) {
  const ctx = cv.getContext("2d"), ext = r.extent, cols = evColors(e, r);
  ctx.clearRect(0, 0, cv.width, cv.height);
  const H = cv.height - 4, W = (cv.width - 10) / 2;
  const P = e.poly;
  evPanel(ctx, e.x, e.y, cols, [0, 2, H, H], [ext[0], ext[1]], [ext[2], ext[3]], false, r,
    { rad: 3, poly: [P.x, P.y] });
  evPanel(ctx, e.x, e.z, cols, [W + 10, 2, W, H], [ext[0], ext[1]], zRange(e, r), true, r,
    { rad: 3, acBand: true, poly: [P.x, P.z] });
}
function drawEventBig(e, r) {
  const ext = r.extent, cols = evColors(e, r), zr = zRange(e, r);
  $("ev-sel-info").innerHTML = `<b>${e.file}</b> · cluster #${e.k} · ${tstr(e.time_s)} · ` +
    `${e.nhit} hits on ${e.npx} pixels · ΔT ${fmt(e.span_us, 1)} µs · ` +
    `Σq ${fmt(e.q.reduce((a, b) => a + b, 0), 0)} ADC` +
    (e.t0_dt != null ? ` · t<sub>min</sub>−t<sub>0</sub> = ${fmt(e.t0_dt, 2)} µs` : " · no light trigger") +
    evTag(e, r) + ` · farthest hit from skeleton ${fmt(Math.max(...e.hit_dist), 1)} mm`;
  // the full view zooms onto the cluster (with a margin) so delta rays are visible
  const span = (a) => { const lo = Math.min(...a), hi = Math.max(...a); return [lo, hi]; };
  const sx_ = span(e.x), sy_ = span(e.y);
  const half = Math.max(sx_[1] - sx_[0], sy_[1] - sy_[0], 20) / 2 + 10;
  const cx = (sx_[0] + sx_[1]) / 2, cy = (sy_[0] + sy_[1]) / 2;
  const rx = [cx - half, cx + half], ry = [cy - half, cy + half];
  const P = e.poly;
  [["ev-xy", e.x, e.y, rx, ry, false, false, [P.x, P.y]],
   ["ev-xz", e.x, e.z, rx, zr, true, true, [P.x, P.z]],
   ["ev-yz", e.y, e.z, ry, zr, true, true, [P.y, P.z]]].forEach(([id, A, B, ra, rb, inv, band, poly]) => {
    const cv = $(id), ctx = cv.getContext("2d");
    ctx.clearRect(0, 0, cv.width, cv.height);
    evPanel(ctx, A, B, cols, [34, 6, cv.width - 42, cv.height - 26], ra, rb, inv, r,
      { rad: 4, acBand: band, labels: true, poly, lw: 1.8 });
  });
}

/* hot pixels */
async function refreshHot() {
  let r;
  try { r = await api("/api/hotpixels"); } catch (e) { return; }
  const files = r.files;
  const nHot = files.filter((f) => f.hot_pixels.length).length;
  const nDrop = files.reduce((a, f) => a + f.n_dropped, 0);
  $("hp-sum").textContent = `— ${nHot} of ${files.length} files had tagged pixels removed, ` +
    `${nDrop.toLocaleString()} hits dropped in total`;
  $("hp-runs").innerHTML = r.runs.map((run) =>
    `<b>${run.label}</b>: hot pixels from <span class="mono">${run.hot_source}</span>` +
    (run.hot_source === "none" ? ' <span style="color:var(--warn)">(no run DB found — nothing removed)</span>' : ""))
    .join(" &nbsp;·&nbsp; ");
  const notInDb = files.filter((f) => f.in_db === false).length;
  const banner = $("stale-banner");
  const msgs = [];
  if (r.n_stale) msgs.push(`${r.n_stale} file(s) have different hot-pixel tags in the run DB than when ` +
    `this was computed — press Compute again to apply them (only those files are re-parsed).`);
  if (notInDb) msgs.push(`${notInDb} file(s) have no run-DB entry, so no hot pixels could be applied to them.`);
  banner.innerHTML = msgs.join("<br>");
  banner.classList.toggle("hidden", !msgs.length);
  const only = $("hp-only").checked;
  const rows = files.filter((f) => !only || f.hot_pixels.length || f.stale);
  let h = "<tr><th>file</th><th>run</th><th>time</th><th>in DB</th><th>E [V/cm]</th><th>hot pixels removed</th>" +
    "<th>hits dropped</th><th>hits kept</th><th>clusters</th><th>AC</th></tr>";
  rows.forEach((f) => {
    const tot = f.n_hits + f.n_dropped;
    const frac = tot ? f.n_dropped / tot : 0;
    const sorted = f.hot_pixels.slice().sort((a, b) => (f.dropped[b] || 0) - (f.dropped[a] || 0));
    const lab = (k) => `${k} (${(f.dropped[k] || 0).toLocaleString()})`;
    let px = sorted.map(lab).join(", ");
    if (sorted.length > 4)
      px = `<details><summary>${sorted.length} pixels: ${sorted.slice(0, 4).map(lab).join(", ")} …</summary>` +
        `${sorted.slice(4).map(lab).join(", ")}</details>`;
    h += `<tr class="${f.stale ? "stale" : ""} ${frac > 0.2 ? "big" : ""}">` +
      `<td class="mono" title="${f.path}">${f.name.replace(/^converted_/, "")}</td>` +
      `<td>${f.run}</td><td>${tstr(f.time_s)}</td>` +
      `<td>${f.in_db == null ? "–" : f.in_db ? "yes" : "no"}</td>` +
      `<td title="${f.efield_source === "run DB" ? "HV " + f.hv + " in run DB" : f.efield_source === "fallback" ? "no HV in run DB: fallback" : f.efield_source === "manual" ? "set by hand" : ""}"` +
      `${f.efield_source === "fallback" ? ' style="color:var(--warn)"' : ""}>${f.efield == null ? "–" : fmt(f.efield, 1)}</td>` +
      `<td class="px">${px || '<span class="muted">none</span>'}` +
      (f.stale ? `<br>DB now: ${f.db_now.join(", ") || "none"}` : "") + "</td>" +
      `<td class="drop">${f.n_dropped.toLocaleString()}${f.n_dropped ? ` (${(100 * frac).toFixed(1)}%)` : ""}</td>` +
      `<td>${f.n_hits.toLocaleString()}</td><td>${f.n_clusters}</td><td>${f.n_ac}</td></tr>`;
  });
  $("hp-table").innerHTML = h;
}

/* drift field from the AC peak */
async function computeEfield() {
  const sel = $("ef-len").value;
  const L = sel === "custom" ? $("ef-len-custom").value : sel;
  const qs = new URLSearchParams({ drift_len_cm: L || "model", t0_only: $("ef-t0").checked ? "1" : "0" });
  await withBusy($("btn-ef"), "Fitting…", async () => {
    let r;
    try { r = await api("/api/efield?" + qs); } catch (e) { toast(e.message); return; }
    renderEfield(r);
  });
}
function renderEfield(r) {
  $("ef-body").classList.remove("hidden");
  const o = r.overall;
  const eStr = (e) => e ? `${fmt(e.efield, 1)} ± ${fmt(e.efield_err, 1)}` : "–";
  const tStr = (e) => e ? `${fmt(e.t_us, 2)} ± ${fmt(e.t_err, 2)}` : "–";
  if (o.status !== "ok") {
    $("ef-kpis").innerHTML = `<div class="kpi"><div class="v">–</div><div class="l">${o.status}</div></div>`;
  } else {
    const k = [[eStr(o.est.median), "E from median t [V/cm]"], [eStr(o.est.mean), "E from mean t [V/cm]"],
      [tStr(o.est.median), "median drift time [µs]"], [tStr(o.est.mean), "mean drift time [µs]"],
      [fmt(o.efield_nominal, 1), `nominal E [V/cm] (model t ${fmt(o.t_model_us, 1)} µs)`],
      [`${Math.round(o.n_signal)}`, `AC tracks in the peak (σ ${fmt(o.sigma_us, 2)} µs, ${Math.round(o.n_bkg_window)} background)`]];
    $("ef-kpis").innerHTML = k.map(([v, l]) => `<div class="kpi"><div class="v">${v}</div><div class="l">${l}</div></div>`).join("");
  }
  const holder = $("ef-plot");
  holder.innerHTML = "";
  if (r.hist) {
    const muted = cssVar("--muted", "#889"), text = cssVar("--text", "#ddd");
    holder.appendChild(histSVG(r.hist.edges, [
      { h: r.hist.h, color: text }, { h: r.hist.bkg, color: muted }, { h: r.hist.fit, color: "#f08c2e" }],
      { xlabel: "cluster ΔT [µs]", lines: o.est ? [{ x: o.est.mean.t_us, color: cssVar("--accent", "#58a6ff") },
        { x: o.est.median.t_us, color: cssVar("--ok", "#3fb950") }] : [] }));
  }
  let h = "<tr><th>run</th><th>nominal E</th><th>AC in peak</th><th>median t [µs]</th><th>E (median)</th>" +
    "<th>mean t [µs]</th><th>E (mean)</th><th>fit μ [µs]</th><th>E (μ)</th><th title='tracks in the AC window: biased by the window and the background'>AC-window tracks: median t → E</th></tr>";
  [o, ...r.runs].forEach((w, i) => {
    const ok = w.status === "ok", a = w.ac_tracks;
    h += `<tr class="${i === 0 ? "sel" : ""}"><td>${w.label}</td><td>${fmt(w.efield_nominal, 1)}</td>` +
      (ok ? `<td>${Math.round(w.n_signal)}</td><td>${tStr(w.est.median)}</td><td>${eStr(w.est.median)}</td>` +
        `<td>${tStr(w.est.mean)}</td><td>${eStr(w.est.mean)}</td><td>${tStr(w.est.mu)}</td><td>${eStr(w.est.mu)}</td>`
        : `<td colspan="7" class="muted">${w.status}</td>`) +
      `<td class="muted">${a ? `${a.n}: ${fmt(a.median.t_us, 2)} → ${fmt(a.median.efield, 1)}` : "–"}</td></tr>`;
  });
  $("ef-table").innerHTML = h;
  $("ef-note").innerHTML = `Drift length ${fmt(r.drift_len_cm, 2)} cm (model ${fmt(r.model_len_cm, 2)}, geometric ${fmt(r.geom_len_cm, 2)}). ` +
    "Errors are statistical only (Poisson resampling of the histogram). The drift length dominates: 5% in L moves E by ~12%.";
}

/* export */
async function exportAll() {
  const mt = parseFloat($("tau-max").value);
  await withBusy($("btn-export"), "Saving…", async () => {
    try {
      const r = await postJSON("/api/export", {
        dt_mode: $("dt-mode").value, dt_window: parseFloat($("dt-window").value) || 30,
        dt_max: parseFloat($("dt-max").value) || 300, max_tau_ms: mt > 0 ? mt : null,
        cls: $("cls").value,
        trend: TREND.on ? { t_lo: TREND.t_lo, t_hi: TREND.t_hi, model: TREND.model } : null });
      toast("Saved " + r.written.length + " files to " + r.out_dir);
    } catch (e) { toast(e.message); }
  });
}

/* ---------------------------------------------------------------- wiring -- */
mountThemeToggle($("theme-slot"));
document.addEventListener("themechange", () => { if (VIEW) { renderLifetime(); renderDT(); } if (PT) drawTracks(); });
$("btn-compute").onclick = compute;
$("btn-stop").onclick = () => postJSON("/api/stop", {});
$("btn-open").onclick = openFolder;
$("btn-export").onclick = exportAll;
$("btn-clear-all").onclick = async () => {
  if (!confirm("Restore every removed track and point?")) return;
  await postJSON("/api/exclude_clear", { which: "all" });
  await refreshAll();
};
$("pt-close").onclick = () => { PT = null; $("point-card").classList.add("hidden"); renderLifetime(); };
$("pt-toggle").onclick = togglePoint;
$("pt-restore-tracks").onclick = restoreTracks;
$("pt-prev").onclick = () => openPoint(PT.i - 1, true);
$("pt-next").onclick = () => openPoint(PT.i + 1, true);
document.querySelectorAll(".tabs button").forEach((b) =>
  b.onclick = () => { PT.imgKind = b.dataset.k; loadPointImg(); });
$("cls").addEventListener("change", () => {
  saveForm();
  PT = null; $("point-card").classList.add("hidden");
  EV = null; $("ev-card").classList.add("hidden");
  refreshView();
});
["dt-mode", "dt-window", "dt-max"].forEach((id) =>
  $(id).addEventListener("change", () => {
    saveForm();
    if (id !== "dt-max") { EV = null; $("ev-card").classList.add("hidden"); }  // slices changed
    refreshView();
  }));
$("dt-log").addEventListener("change", () => { saveForm(); renderDT(); });
$("tau-max").addEventListener("change", () => { saveForm(); renderLifetime(); });
["t-from", "t-to"].forEach((id) => $(id).addEventListener("change", () => { saveForm(); renderLifetime(); }));
$("btn-xreset").onclick = () => { $("t-from").value = ""; $("t-to").value = ""; saveForm(); renderLifetime(); };
$("hp-only").addEventListener("change", refreshHot);
$("btn-ef").addEventListener("click", computeEfield);
$("ef-len").addEventListener("change", () => { $("ef-len-custom").style.display = $("ef-len").value === "custom" ? "" : "none"; });
$("ef-len-custom").style.display = "none";
$("ev-close").onclick = () => { EV = null; $("ev-card").classList.add("hidden"); renderDT(); };
$("ev-apply").onclick = () => EV && openEvents(EV.slice, 0);
["ev-nmin", "ev-nmax", "ev-dlo", "ev-dhi"].forEach((id) =>
  $(id).addEventListener("keydown", (k) => { if (k.key === "Enter" && EV) openEvents(EV.slice, 0); }));
["ev-cls", "ev-per"].forEach((id) =>
  $(id).addEventListener("change", () => EV && openEvents(EV.slice, 0)));
$("ev-color").addEventListener("change", () => EV && EV.data && renderEvents());
$("ev-prev").onclick = () => EV && openEvents(EV.slice, EV.page - 1);
$("ev-next").onclick = () => EV && openEvents(EV.slice, EV.page + 1);
$("ev-point").onclick = () => EV && openPoint(EV.slice);
FORM_IDS.forEach((id) => $(id).addEventListener("change", saveForm));
window.addEventListener("resize", () => { if (VIEW) renderLifetime(); });

$("tw-on").addEventListener("change", () => {
  TREND.on = $("tw-on").checked; saveTrend();
  renderLifetime(); fitTrend();
});
$("tw-model").addEventListener("change", () => {
  TREND.model = $("tw-model").value; saveTrend();
  if (LT_AX && document.getElementById("tw-curves")) drawTrendCurves(document.getElementById("tw-curves"));
  renderTrendTable();
});
$("tw-reset").onclick = () => { ensureWindow(true); saveTrend(); renderLifetime(); fitTrend(); };

restoreForm();
restoreTrend();
loadRuns();
pollStatus().then((s) => { if (s && s.loaded) refreshAll(); });
