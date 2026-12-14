"use strict";
/* Offline gain page -- talks to lifetime_offline_gui.py (/api/gain/*). */

const SVGNS = "http://www.w3.org/2000/svg";
const cssVar = (n, f) => getComputedStyle(document.documentElement).getPropertyValue(n).trim() || f;
const fmt = (v, d = 2) => (v == null || !isFinite(v)) ? "–" : Number(v).toFixed(d);
const CLS_COLOR = { ac: "#4f9dff", anode: "#f08c2e", all: "#3fb950" };
const CLS_LABEL = { ac: "anode-cathode", anode: "anode-crossing", all: "all" };
function el(tag, attrs, text) {
  const e = document.createElementNS(SVGNS, tag);
  for (const k in attrs || {}) e.setAttribute(k, attrs[k]);
  if (text != null) e.textContent = text;
  return e;
}
function viridis(f) {
  const c = [[68, 1, 84], [59, 82, 139], [33, 145, 140], [94, 201, 98], [253, 231, 37]];
  f = Math.min(1, Math.max(0, f)) * 4;
  const i = Math.min(3, Math.floor(f)), t = f - i;
  return `rgb(${c[i].map((v, k) => Math.round(v + (c[i + 1][k] - v) * t)).join(",")})`;
}

let G = null;          // /api/gain/view payload
let SEL_PIX = null, SEL_CHIP = null;
const FIELDS = ["cls", "method", "win_anode", "win_ac", "charge", "min_chord_mm", "center_dmax_mm",
  "max_pixel_z_mm", "lifetime", "lifetime_us", "muon_p_gev", "recomb", "train_q", "train_gap_us", "scale",
  "min_chip_n", "pedestal", "hits", "seg_max_drift_us", "seg_min_chip_frac", "rr_bin_mm", "rr_edge_mm",
  "rr_cathode_us", "efield_v_cm", "fid_xy_mm", "drift_min_cm", "drift_max_cm"];

function saveForm() {
  try {
    const o = {}; FIELDS.forEach((f) => o[f] = $("g-" + f).value);
    o.map = $("map-what").value;
    localStorage.setItem("offline-gain-form-v2", JSON.stringify(o));
  } catch (e) {}
}
function restoreForm() {
  try {
    const o = JSON.parse(localStorage.getItem("offline-gain-form-v2") || "{}");
    FIELDS.forEach((f) => { if (o[f] != null) $("g-" + f).value = o[f]; });
    if (o.map) $("map-what").value = o.map;
  } catch (e) {}
}

async function compute() {
  saveForm();
  const body = {}; FIELDS.forEach((f) => body[f] = $("g-" + f).value);
  await withBusy($("btn-gain"), "Computing…", async () => {
    try { G = await postJSON("/api/gain/compute", body); TR = null; render(); }
    catch (e) { toast(e.message); }
  });
}

/* --------------------------------------------------------------- render -- */
function render() {
  $("g-results").classList.remove("hidden");
  $("sub").textContent = "Results: " + G.out_dir;
  $("ped-info").innerHTML = G.info.pedestals.map((p) =>
    `pedestal ${p.run}: <span class="mono">${p.file ? p.file.split("/").pop() : "none (flat 78 ADC)"}</span>` +
    (p.file ? ` (${p.n_pixels} px, median ${fmt(p.median_adc, 1)} ADC)` : "")).join("<br>");
  renderKpis(); renderRatio(); renderMethods(); renderTile(); renderChips(); renderLin(); renderEnergy(); renderDedx(); renderAngle(); renderRR(); renderTrains();
  if (SEL_PIX != null) openPixel(SEL_PIX);
}

function renderKpis() {
  const c = G.combine, i = G.info, ok = c.status === "ok";
  const ePerAdc = ok ? 1000 / c.S * G.adc_lsb_mv : null;
  const items = [
    [i.n_tracks, "tracks (" + Object.entries(i.n_tracks_cls).map(([k, v]) => `${v} ${CLS_LABEL[k]}`).join(", ") + ")"],
    [c.n, "measurements (" + G.settings.method + ")"],
    [c.n_pixels ?? "–", "pixels measured"],
    [ok ? `${fmt(c.S, 3)}` : "–", ok ? `S [mV/ke⁻] ± ${fmt(c.S_err_stat, 3)} stat ± ${fmt(c.S_err_shape, 3)} peak shape` : c.status, !ok],
    [ok ? fmt(1000 / c.S, 0) : "–", "e⁻ / mV"],
    [ok ? fmt(ePerAdc, 0) : "–", `e⁻ / ADC (lifetime fit assumes ${fmt(G.lifetime_gain_e_per_adc, 0)})`],
    [ok ? fmt(c.kappa, 3) : "–", `κ = peak / median (${c.kappa_pool || ""})`],
    G.settings.method === "track" ? ["global", "scale only: one ratio per track spans many chips"]
      : [ok ? c.n_chip_scales : "–", `chips with own scale (≥ ${G.settings.min_chip_n} meas.)`, ok && !c.n_chip_scales],
    [c.chip_chi2 != null ? `${fmt(c.chip_chi2, 1)}/${c.chip_ndf}` : "–",
      c.chip_chi2 != null ? `chip scales vs global, p = ${c.chip_p.toPrecision(2)}` : "chip χ² (needs ≥ 2 chip scales)"],
    ...(i.cuts ? [[fmt(100 * i.cuts.q_frac_cut, 1) + " %",
      `charge cut (${[i.cuts.fid_xy_mm > 0 ? `edge ${fmt(i.cuts.fid_xy_mm, 1)} mm` : "",
        i.cuts.drift_min_cm != null || i.cuts.drift_max_cm != null ? `drift ${i.cuts.drift_min_cm ?? 0}–${i.cuts.drift_max_cm ?? "∞"} cm` : ""].filter(Boolean).join(", ")}: ` +
      `${i.cuts.n_hits_cut} of ${i.cuts.n_hits} hits, ${i.cuts.n_tracks_dropped} tracks left with < 3 hits)`]] : []),
    [ok ? fmt(100 * c.width, 0) + " %" : "–", "single-measurement spread"],
    [ok ? fmt(c.n_per_chip_10pct, 0) : "–", "meas. per chip for a 10 % chip scale"],
    [c.pull_rms != null ? fmt(c.pull_rms, 2) : "–",
      c.pull_rms != null ? `pull rms (${c.n_pulls} px) → ${fmt(100 * c.extra_scatter, 0)} % pixel spread` : "pulls (needs ≥ 5 px with ≥ 3 meas.)"],
    [Object.values(i.tau_us).some((t) => t) ? Object.entries(i.tau_us).map(([k, t]) => t ? fmt(t, 0) : "–").join(" / ") : "off",
      "lifetime correction τ [µs]" + (i.tau_track_us && !Object.values(i.tau_us).some((t) => t)
        && Object.values(i.tau_track_us).some((t) => t)
        ? `; whole-track methods and residual range used the fitted τ ${Object.values(i.tau_track_us).map((t) => t ? fmt(t, 0) : "–").join(" / ")}` : "")],
    [i.recomb === "birks" ? "Birks" : "ModBox",
      `recombination at ${(i.efields && i.efields.length > 1 ? i.efields : [i.efield]).map((e) => fmt(e, 1)).join(" / ")} V/cm${i.efield_manual ? " (manual)" : ""}: ` +
      `R = ${fmt(i.recomb_R_mip[i.recomb], 3)} for a MIP (${fmt(i.mip_dedx_mev_cm, 2)} MeV/cm); ` +
      `${i.recomb === "birks" ? "ModBox" : "Birks"} would give ${fmt(i.recomb_R_mip[i.recomb === "birks" ? "modbox" : "birks"], 3)}`],
    [{ sum: "sum", incr: "segments", max: "max", last: "last" }[i.train_q] || "sum",
      `hit-train charge (gap ≤ ${fmt(i.train_gap_us, 1)} µs)` + (G.energy && G.energy.expected
        ? `; energy-test median ${fmt(G.energy.median / G.energy.expected, 2)}× MIP` : ""),
      G.energy && G.energy.expected && Math.abs(G.energy.median / G.energy.expected - 1) > 0.15],
  ];
  $("g-kpis").innerHTML = items.map(([v, l, w]) => '<div class="kpi' + (w ? " warn" : "") + '"><div class="v">' + v +
    '</div><div class="l">' + l + "</div></div>").join("");
}

/* generic SVG plot frame: returns {svg, xOf, yOf} */
function frame(holder, xr, yr, xlab, ylab, H = 260) {
  holder.innerHTML = "";
  const W = Math.max(380, holder.clientWidth || 560);
  const m = { l: 52, r: 12, t: 10, b: 38 }, iw = W - m.l - m.r, ih = H - m.t - m.b;
  const xOf = (x) => m.l + (x - xr[0]) / (xr[1] - xr[0]) * iw;
  const yOf = (y) => m.t + ih - (y - yr[0]) / (yr[1] - yr[0]) * ih;
  const svg = el("svg", { viewBox: `0 0 ${W} ${H}`, width: "100%", height: H });
  const muted = cssVar("--muted", "#889"), grid = cssVar("--grid", "#333");
  for (let k = 0; k <= 4; k++) {
    const y = yr[0] + (yr[1] - yr[0]) * k / 4, x = xr[0] + (xr[1] - xr[0]) * k / 4;
    svg.appendChild(el("line", { x1: m.l, x2: m.l + iw, y1: yOf(y), y2: yOf(y), stroke: grid }));
    svg.appendChild(el("text", { x: m.l - 5, y: yOf(y) + 4, fill: muted, "font-size": 10, "text-anchor": "end" },
      Math.abs(yr[1]) >= 100 ? y.toFixed(0) : y.toPrecision(2)));
    svg.appendChild(el("text", { x: xOf(x), y: m.t + ih + 14, fill: muted, "font-size": 10, "text-anchor": "middle" },
      Math.abs(xr[1]) >= 100 ? x.toFixed(0) : x.toPrecision(2)));
  }
  svg.appendChild(el("text", { x: m.l + iw / 2, y: H - 4, fill: muted, "font-size": 11, "text-anchor": "middle" }, xlab));
  svg.appendChild(el("text", { x: 12, y: m.t + ih / 2, fill: muted, "font-size": 11, "text-anchor": "middle",
    transform: `rotate(-90 12 ${m.t + ih / 2})` }, ylab));
  holder.appendChild(svg);
  return { svg, xOf, yOf, m, ih, iw };
}
function stepPath(edges, h, xOf, yOf) {
  let d = `M${xOf(edges[0])},${yOf(0)}`;
  h.forEach((v, i) => { d += `L${xOf(edges[i])},${yOf(v)}L${xOf(edges[i + 1])},${yOf(v)}`; });
  return d + `L${xOf(edges[edges.length - 1])},${yOf(0)}`;
}
function vline(f, x, col, dash, label, row = 0) {
  if (x == null || !isFinite(x)) return;
  f.svg.appendChild(el("line", { x1: f.xOf(x), x2: f.xOf(x), y1: f.m.t, y2: f.m.t + f.ih, stroke: col,
    "stroke-width": 1.5, "stroke-dasharray": dash || "" }));
  if (label) f.svg.appendChild(el("text", { x: f.xOf(x) + 4, y: f.m.t + 12 + 13 * row, fill: col, "font-size": 10 }, label));
}

function renderRatio() {
  const rh = G.ratio_hist, sel = G.settings.cls;
  const ymax = Math.max(1, ...Object.values(rh.h).flat()) * 1.1;
  const f = frame($("ratio-plot"), [rh.edges[0], rh.edges[rh.edges.length - 1]], [0, ymax],
    "ratio = dQ/dx ÷ expected MIP  [mV/ke⁻]", "measurements");
  const order = ["ac", "anode"].sort((a) => (sel === a || sel === "both") ? 1 : -1);
  order.forEach((c) => {
    if (!rh.h[c].some((v) => v)) return;
    const bold = sel === "both" || sel === c;
    f.svg.appendChild(el("path", { d: stepPath(rh.edges, rh.h[c], f.xOf, f.yOf), fill: CLS_COLOR[c],
      "fill-opacity": bold ? 0.18 : 0.05, stroke: CLS_COLOR[c], "stroke-width": bold ? 2 : 1, opacity: bold ? 1 : 0.4 }));
  });
  const c = G.combine;
  if (c.status === "ok") {
    vline(f, c.S, cssVar("--text", "#ddd"), "", `S ${fmt(c.S, 2)}`);
    vline(f, c.median, cssVar("--muted", "#889"), "4 3");
  }
  $("rh-sub").textContent = `${G.settings.method}, ${c.n} measurements`;
}

function renderMethods() {
  const rows = Object.entries(G.by_method).map(([m, b]) =>
    `<tr class="${m === G.settings.method ? "sel" : ""}"><td>${m}</td><td>${b.n ?? 0}</td><td>${b.n_pixels ?? "–"}</td>` +
    (b.status === "ok" ? `<td>${fmt(b.median, 3)}</td><td>${fmt(b.mpv, 3)}</td><td>${fmt(b.S, 3)} ± ${fmt(b.S_err_stat, 3)}</td>` +
      `<td>${fmt(b.kappa, 3)}</td><td>${fmt(100 * b.width, 0)} %</td>`
      : `<td colspan="5" class="muted">${b.status}</td>`) + "</tr>").join("");
  $("methods").innerHTML = `<table class="t"><tr><th>method</th><th>n</th><th>pixels</th><th>median</th><th>peak</th>` +
    `<th>S [mV/ke⁻]</th><th>κ</th><th>width</th></tr>${rows}</table>`;
}

/* ----------------------------------------------------------------- tile -- */
let TILE = null;     // {px: [[key,x,y,n,t,S,ped]], toPix(x,y)}
function renderTile() {
  const cv = $("tile"), ctx = cv.getContext("2d"), W = cv.width;
  const what = $("map-what").value;
  const col = { track: 4, n: 3, final: 5, ped: 6, dq_mv: 7, dq_ke: 8 }[what];
  const px = G.tile;
  const vals = px.map((p) => p[col]).filter((v) => v != null && isFinite(v) && (what !== "n" || v > 0));
  const sorted = vals.slice().sort((a, b) => a - b);
  const q = (f) => sorted.length ? sorted[Math.min(sorted.length - 1, Math.floor(f * sorted.length))] : 0;
  let lo = what === "n" ? 0 : q(0.02), hi = what === "n" ? Math.max(1, sorted[sorted.length - 1] || 1) : q(0.98);
  if (hi <= lo) hi = lo + 1;
  $("cb-lo").textContent = fmt(lo, what === "n" ? 0 : 2); $("cb-hi").textContent = fmt(hi, what === "n" ? 0 : 2);
  const span = 312, pitch = 4.4, s = W / span;
  const X = (x) => (x + span / 2) * s, Y = (y) => (span / 2 - y) * s;
  ctx.fillStyle = cssVar("--bg", "#111"); ctx.fillRect(0, 0, W, W);
  const empty = cssVar("--panel-2", "#2a2f36");
  px.forEach((p) => {
    const v = p[col];
    const has = v != null && isFinite(v) && (what !== "n" || v > 0);
    ctx.fillStyle = has ? viridis((v - lo) / (hi - lo)) : empty;
    ctx.fillRect(X(p[1] - pitch / 2) + 0.5, Y(p[2] + pitch / 2) + 0.5, pitch * s - 1, pitch * s - 1);
  });
  // chip outlines
  const chips = {};
  px.forEach((p) => {
    const c = Math.floor(p[0] / 64), b = chips[c] || (chips[c] = [1e9, -1e9, 1e9, -1e9]);
    b[0] = Math.min(b[0], p[1]); b[1] = Math.max(b[1], p[1]); b[2] = Math.min(b[2], p[2]); b[3] = Math.max(b[3], p[2]);
  });
  ctx.lineWidth = 1; ctx.strokeStyle = cssVar("--border", "#444");
  Object.entries(chips).forEach(([c, b]) => {
    ctx.strokeRect(X(b[0] - pitch / 2), Y(b[3] + pitch / 2), (b[1] - b[0] + pitch) * s, (b[3] - b[2] + pitch) * s);
  });
  if (SEL_CHIP != null && chips[SEL_CHIP]) {
    const b = chips[SEL_CHIP];
    ctx.lineWidth = 3; ctx.strokeStyle = cssVar("--accent", "#4f9dff");
    ctx.strokeRect(X(b[0] - pitch / 2), Y(b[3] + pitch / 2), (b[1] - b[0] + pitch) * s, (b[3] - b[2] + pitch) * s);
  }
  if (SEL_PIX != null) {
    const p = px.find((r) => r[0] === SEL_PIX);
    if (p) {
      ctx.lineWidth = 2.5; ctx.strokeStyle = "#ff4d6d";
      ctx.strokeRect(X(p[1] - pitch / 2) - 2, Y(p[2] + pitch / 2) - 2, pitch * s + 4, pitch * s + 4);
    }
  }
  TILE = { px, toXY: (cx, cy) => [cx / s - span / 2, span / 2 - cy / s], pitch };
}
$("tile").addEventListener("click", (ev) => {
  if (!TILE) return;
  const r = ev.target.getBoundingClientRect(), k = ev.target.width / r.width;
  const [x, y] = TILE.toXY((ev.clientX - r.left) * k, (ev.clientY - r.top) * k);
  let best = null, bd = 1e9;
  TILE.px.forEach((p) => { const d = Math.hypot(p[1] - x, p[2] - y); if (d < bd) { bd = d; best = p; } });
  if (best && bd < TILE.pitch) openPixel(best[0]);
});

async function openPixel(key) {
  SEL_PIX = key; SEL_CHIP = Math.floor(key / 64);
  renderTile(); renderChips();
  let d;
  try { d = await api("/api/gain/pixel?key=" + key); } catch (e) { toast(e.message); return; }
  const t = G.tile.find((p) => p[0] === key) || [];
  const p = d.pixel;
  let h = `<div><b class="mono">chip ${d.chip} ch ${d.channel}</b> · (${fmt(t[1], 1)}, ${fmt(t[2], 1)}) mm · pedestal ${fmt(t[6], 1)} ADC</div>`;
  h += `<div style="margin:4px 0 8px">final gain <b>${fmt(t[5], 3)}</b> mV/ke⁻` +
    (p ? ` (${p.source.replace("_", " ")}) · track gain tᵢ ${fmt(p.track_gain, 3)} ± ${fmt(p.track_gain_err, 3)} from ${p.n}` +
      (p.pull != null ? ` · pull ${fmt(p.pull, 2)}` : "") : " · no measurements on this pixel") + "</div>";
  if (t[7] != null) h += `<div style="margin:-4px 0 8px">median dQ/dx <b>${fmt(t[7], 1)}</b> mV/mm → <b>${fmt(t[8], 2)}</b> ke⁻/mm with the final gain` +
    (G.energy && G.energy.expected ? ` (MIP expectation ≈ ${fmt(G.energy.expected, 2)} ke⁻/mm at the peak, median sits higher)` : "") + "</div>";
  if (d.rows.length) {
    h += `<div class="scroll" style="max-height:200px"><table class="t"><tr><th>track</th><th>class</th><th>method</th>` +
      `<th>Q [mV]</th><th>dx [mm]</th><th>ratio</th><th>d⊥ [mm]</th><th>hits</th><th>flags</th></tr>` +
      d.rows.map((r) => `<tr class="${r.method === G.settings.method ? "" : "muted"}"><td class="mono">${String(r.track).replace(/^converted_/, "").slice(-30)}</td>` +
        `<td style="color:${CLS_COLOR[r.cls]}">${r.cls}</td><td>${r.method}</td><td>${fmt(r.q_mv, 0)}</td><td>${fmt(r.dx_mm, 2)}</td>` +
        `<td>${fmt(r.ratio, 2)}</td><td>${fmt(r.d_perp_mm, 1)}</td><td>${r.n_hits}</td>` +
        `<td>${(r.flags & 1 ? "sat " : "") + (r.flags & 2 ? "no ped" : "")}</td></tr>`).join("") + "</table></div>";
  }
  $("pix-panel").innerHTML = h;
  $("pix-panel").classList.remove("muted");
}

function renderChips() {
  const chips = (G.combine.chips || []).slice().sort((a, b) => b.n - a.n);
  $("chip-table").innerHTML = `<table class="t"><tr><th>chip</th><th>meas.</th><th>median</th><th>scale S</th><th>source</th></tr>` +
    chips.map((c) => `<tr class="click${c.chip === SEL_CHIP ? " sel" : ""}" data-chip="${c.chip}"><td>${c.chip}</td><td>${c.n}</td>` +
      `<td>${fmt(c.median, 3)}</td><td>${fmt(c.S, 3)} ± ${fmt(c.S_err, 3)}</td><td>${c.own ? "own" : "global"}</td></tr>`).join("") +
    "</table>";
  $("chip-table").querySelectorAll("tr[data-chip]").forEach((tr) => tr.onclick = () => {
    SEL_CHIP = +tr.dataset.chip; SEL_PIX = null;
    $("pix-panel").textContent = "No pixel selected."; $("pix-panel").classList.add("muted");
    renderTile(); renderChips();
  });
}

function renderLin() {
  const L = G.linearity, cls = Object.keys(L).filter((c) => L[c].bins.length);
  if (!cls.length) { $("lin-plot").innerHTML = '<div class="muted small">Not enough measurements.</div>'; return; }
  const all = cls.flatMap((c) => L[c].bins);
  const xr = [0, Math.max(...all.map((b) => b.dx)) * 1.1], yr = [Math.min(0, ...all.map((b) => b.q)) * 1.1, Math.max(...all.map((b) => b.q)) * 1.15];
  const f = frame($("lin-plot"), xr, yr, "chord dx [mm]", "pixel charge Q [mV] (median)");
  const colOf = (c) => c === "all" ? cssVar("--text", "#ddd") : CLS_COLOR[c];
  cls.forEach((c) => {
    const l = L[c];
    if (l.slope != null) f.svg.appendChild(el("line", { x1: f.xOf(xr[0]), x2: f.xOf(xr[1]), y1: f.yOf(l.intercept + l.slope * xr[0]),
      y2: f.yOf(l.intercept + l.slope * xr[1]), stroke: colOf(c), "stroke-width": 1, opacity: 0.7 }));
    l.bins.forEach((b) => {
      if (b.q_err != null) f.svg.appendChild(el("line", { x1: f.xOf(b.dx), x2: f.xOf(b.dx), y1: f.yOf(b.q - b.q_err), y2: f.yOf(b.q + b.q_err), stroke: colOf(c) }));
      const dot = el("circle", { cx: f.xOf(b.dx), cy: f.yOf(b.q), r: 4, fill: colOf(c) });
      dot.appendChild(el("title", {}, `${c}: dx ${fmt(b.dx, 2)} mm, Q ${fmt(b.q, 0)} mV, ${b.n} meas.`));
      f.svg.appendChild(dot);
    });
  });
  const lm = L[cls[0]].method;
  $("lin-note").innerHTML = (lm && lm !== G.settings.method
    ? `<span class="muted">showing the <b>${lm}</b> pick: ${G.settings.method} pieces all have ~the same dx</span><br>` : "") +
    cls.map((c) => L[c].slope != null
    ? `<span style="color:${colOf(c)}">${c}</span>: Q = ${fmt(L[c].slope, 1)} mV/mm · dx ${L[c].intercept >= 0 ? "+" : "−"} ${fmt(Math.abs(L[c].intercept), 1)} mV ` +
      `(offset ${fmt(L[c].offset_mm, 2)} mm, ${L[c].n} meas.)` + (Math.abs(L[c].offset_mm) >= 2 ? ' <b style="color:var(--warn)">not proportional</b>' : "")
    : `<span style="color:${colOf(c)}">${c}</span>: too few bins for a fit (${L[c].n} meas.)`).join("<br>");
}

function renderEnergy() {
  const e = G.energy;
  if (!e) { $("en-plot").innerHTML = '<div class="muted small">No gains yet.</div>'; $("E-plot").innerHTML = ""; return; }
  const ymax = Math.max(1, ...e.h) * 1.1;
  const f = frame($("en-plot"), [e.edges[0], e.edges[e.edges.length - 1]], [0, ymax],
    "gain-corrected dQ/dx [ke⁻/mm]", "drift bins", 220);
  f.svg.appendChild(el("path", { d: stepPath(e.edges, e.h, f.xOf, f.yOf), fill: CLS_COLOR.all, "fill-opacity": 0.15,
    stroke: CLS_COLOR.all, "stroke-width": 1.8 }));
  vline(f, e.expected, cssVar("--err", "#f55"), "", `MIP ${fmt(e.expected, 2)}`);
  vline(f, e.mpv, cssVar("--text", "#ddd"), "4 3", `peak ${fmt(e.mpv, 2)}`, 1);
  const ym = Math.max(1, ...e.E_h) * 1.1;
  const g = frame($("E-plot"), [e.E_edges[0], e.E_edges[e.E_edges.length - 1]], [0, ym],
    `track energy [MeV] (${e.n_tracks} tracks)`, "tracks", 180);
  g.svg.appendChild(el("path", { d: stepPath(e.E_edges, e.E_h, g.xOf, g.yOf), fill: CLS_COLOR.anode, "fill-opacity": 0.15,
    stroke: CLS_COLOR.anode, "stroke-width": 1.8 }));
}

function renderDedx() {
  const d = G.dedx;
  if (!d) { $("dedx-plot").innerHTML = '<div class="muted small">No gains yet.</div>'; $("dedx-prof").innerHTML = ""; $("dedx-note").textContent = ""; return; }
  const f = frame($("dedx-plot"), [d.edges[0], d.edges[d.edges.length - 1]], [0, Math.max(1, ...d.h) * 1.1],
    "dE/dx [MeV/cm]", "drift bins", 240);
  f.svg.appendChild(el("path", { d: stepPath(d.edges, d.h, f.xOf, f.yOf), fill: CLS_COLOR.all, "fill-opacity": 0.15,
    stroke: CLS_COLOR.all, "stroke-width": 1.8 }));
  vline(f, d.expected, cssVar("--err", "#f55"), "", `MIP MPV ${fmt(d.expected, 2)}`);
  vline(f, d.mpv, cssVar("--text", "#ddd"), "4 3", `peak ${fmt(d.mpv, 2)}`, 1);
  // median dE/dx vs drift time, per class: flat if the lifetime correction is right
  const P = d.profile, cls = Object.keys(P).filter((c) => P[c].length);
  if (cls.length) {
    const pts = cls.flatMap((c) => P[c]);
    const ys = pts.map((p) => p[1]).concat(d.expected ? [d.expected] : []);
    const xmax = Math.max(...pts.map((p) => p[0])) * 1.05;
    const g = frame($("dedx-prof"), [0, xmax],
      [Math.min(...ys) * 0.9, Math.max(...ys) * 1.1], "drift time [µs]", "median dE/dx [MeV/cm]", 240);
    if (d.expected) g.svg.appendChild(el("line", { x1: g.xOf(0), x2: g.xOf(xmax),
      y1: g.yOf(d.expected), y2: g.yOf(d.expected), stroke: cssVar("--err", "#f55"), "stroke-dasharray": "4 3" }));
    cls.forEach((c, k) => {
      const col = CLS_COLOR[c] || cssVar("--text", "#ddd");
      g.svg.appendChild(el("path", { d: P[c].map((p, i) => `${i ? "L" : "M"}${g.xOf(p[0])},${g.yOf(p[1])}`).join(""),
        fill: "none", stroke: col, "stroke-width": 1.5 }));
      P[c].forEach((p) => {
        const dot = el("circle", { cx: g.xOf(p[0]), cy: g.yOf(p[1]), r: 3, fill: col });
        dot.appendChild(el("title", {}, `${c}: ${fmt(p[0], 0)} µs, median ${fmt(p[1], 3)} MeV/cm, ${p[2]} bins`));
        g.svg.appendChild(dot);
      });
      g.svg.appendChild(el("text", { x: g.m.l + g.iw - 4, y: g.m.t + 12 + 13 * k, fill: col, "font-size": 10, "text-anchor": "end" }, c));
    });
  } else $("dedx-prof").innerHTML = "";
  $("dedx-note").innerHTML = `${d.n} drift bins` + (d.n_over ? ` (${d.n_over} above ${fmt(d.edges[d.edges.length - 1], 0)} MeV/cm not shown)` : "") +
    `; median ${fmt(d.median, 3)}, peak ${fmt(d.mpv, 3)} vs Landau-Vavilov MPV ${fmt(d.expected, 3)} MeV/cm` +
    ` (${G.settings.muon_p_gev} GeV µ, ${G.settings.recomb})` +
    (d.n_beyond_birks ? `; ${d.n_beyond_birks} bins beyond the recombination model's saturation dropped` : "") +
    `. Right: the median per drift-time bin should be flat if the lifetime correction is right.`;
}

/* ------------------------------------------------------- dE/dx vs angle -- */
const ANG_COLOR = { x: "#4f9dff", y: "#3fb950", z: "#f08c2e" };

function renderAngle() {
  const a = G.angle;
  if (!a) { $("ang-prof").innerHTML = '<div class="muted small">No gains yet.</div>'; $("ang-sel").innerHTML = ""; $("ang-note").textContent = ""; return; }
  const rows = Object.values(a.profile).flat();
  const ys = rows.flatMap((p) => [p[1], p[6]]).filter((v) => v != null && isFinite(v));
  const lo = Math.min(...ys, ...rows.map((p) => p[3])), hi = Math.max(...ys, ...rows.map((p) => p[4]));
  const f = frame($("ang-prof"), [0, 90], [Math.max(0, lo * 0.95), hi * 1.03], "angle to axis [°]", "dE/dx [MeV/cm]", 260);
  Object.entries(a.profile).forEach(([ax, P]) => {
    if (!P.length) return;
    const col = ANG_COLOR[ax];
    const up = P.map((p) => `${f.xOf(p[0])},${f.yOf(p[4])}`), dn = P.map((p) => `${f.xOf(p[0])},${f.yOf(p[3])}`).reverse();
    f.svg.appendChild(el("polygon", { points: up.concat(dn).join(" "), fill: col, "fill-opacity": 0.08, stroke: "none" }));
    const line = (k, extra) => {
      const q = P.filter((p) => p[k] != null);
      if (q.length) f.svg.appendChild(el("path", { d: q.map((p, i) => `${i ? "L" : "M"}${f.xOf(p[0])},${f.yOf(p[k])}`).join(""),
        fill: "none", stroke: col, ...extra }));
    };
    line(6, { "stroke-width": 1, "stroke-dasharray": "4 3", opacity: 0.8 });
    line(1, { "stroke-width": 2 });
    P.forEach((p) => {
      if (p[1] == null) return;
      const c = el("circle", { cx: f.xOf(p[0]), cy: f.yOf(p[1]), r: 3, fill: col });
      c.appendChild(el("title", {}, `θ${ax} ${fmt(p[0] - a.step / 2, 0)}–${fmt(p[0] + a.step / 2, 0)}°: peak ${fmt(p[1], 3)}, ` +
        `median ${fmt(p[2], 3)} (IQR ${fmt(p[3], 2)}–${fmt(p[4], 2)}), expected ${fmt(p[6], 3)} MeV/cm, ${p[5]} bins`));
      f.svg.appendChild(c);
    });
  });
  renderAngleSel();
}

/* peak of a binned histogram: 3-bin smoothed maximum, refined by a parabola */
function histPeak(edges, h) {
  if (h.length < 3) return null;
  const s = h.map((v, i) => (h[i - 1] || 0) + 2 * v + (h[i + 1] || 0));
  let k = 1;
  for (let i = 1; i < s.length - 1; i++) if (s[i] > s[k]) k = i;
  const den = s[k - 1] - 2 * s[k] + s[k + 1], w = edges[1] - edges[0];
  const off = den !== 0 ? Math.max(-0.5, Math.min(0.5, 0.5 * (s[k - 1] - s[k + 1]) / den)) : 0;
  return 0.5 * (edges[k] + edges[k + 1]) + off * w;
}

function renderAngleSel() {
  const a = G && G.angle;
  if (!a) return;
  const rng = (ax) => {
    let v0 = +$(`ang-${ax}0`).value || 0, v1 = $(`ang-${ax}1`).value === "" ? 90 : +$(`ang-${ax}1`).value;
    if (v1 < v0) [v0, v1] = [v1, v0];
    return [v0, v1];
  };
  const R = { x: rng("x"), y: rng("y"), z: rng("z") };
  // a 10° bin is in when its centre lies inside the range
  const inBin = (i, r) => { const c = (i + 0.5) * a.step; return c >= r[0] && c <= r[1]; };
  const pass = (c) => inBin(c[0], R.x) && inBin(c[1], R.y) && inBin(c[2], R.z);
  const ne = a.edges.length - 1, hAll = new Array(ne).fill(0), hSel = new Array(ne).fill(0);
  a.cube.forEach((c) => { hAll[c[3]] += c[4]; if (pass(c)) hSel[c[3]] += c[4]; });
  let ew = 0, en = 0;
  a.cell_exp.forEach((c) => { if (pass(c)) { ew += c[3] * c[4]; en += c[3]; } });
  const nAll = hAll.reduce((s, v) => s + v, 0), nSel = hSel.reduce((s, v) => s + v, 0);
  const nA = hAll.map((v) => v / Math.max(1, nAll)), nS = hSel.map((v) => v / Math.max(1, nSel));
  const f = frame($("ang-sel"), [a.edges[0], a.edges[ne]], [0, Math.max(1e-6, ...nA, ...nS) * 1.1],
    "dE/dx [MeV/cm]", "fraction of bins", 260);
  f.svg.appendChild(el("path", { d: stepPath(a.edges, nA, f.xOf, f.yOf), fill: "none",
    stroke: cssVar("--muted", "#889"), "stroke-width": 1.2 }));
  const pkAll = histPeak(a.edges, hAll);
  if (!nSel) {
    f.svg.appendChild(el("text", { x: f.m.l + f.iw / 2, y: f.m.t + 30, fill: cssVar("--warn", "#d29922"), "font-size": 12,
      "text-anchor": "middle" }, "no tracks in this angle range"));
    $("ang-note").innerHTML = `No drift bins in θx ${R.x.join("–")}°, θy ${R.y.join("–")}°, θz ${R.z.join("–")}° ` +
      `(the three angles are tied: cos²θx + cos²θy + cos²θz = 1). All tracks: peak ${fmt(pkAll, 3)} MeV/cm.`;
    return;
  }
  f.svg.appendChild(el("path", { d: stepPath(a.edges, nS, f.xOf, f.yOf), fill: CLS_COLOR.all, "fill-opacity": 0.15,
    stroke: CLS_COLOR.all, "stroke-width": 1.8 }));
  const pk = histPeak(a.edges, hSel), ex = en ? ew / en : null;
  vline(f, ex, cssVar("--err", "#f55"), "", `expected ${fmt(ex, 2)}`);
  vline(f, pk, cssVar("--text", "#ddd"), "4 3", `peak ${fmt(pk, 2)}`, 1);
  $("ang-note").innerHTML = `Selection θx ${R.x.join("–")}°, θy ${R.y.join("–")}°, θz ${R.z.join("–")}° (10° bins, a bin counts when its centre is inside): ` +
    `<b>${nSel}</b> of ${nAll} drift bins (${fmt(100 * nSel / Math.max(1, nAll), 1)} %). Peak <b>${fmt(pk, 3)}</b> MeV/cm vs expected ${fmt(ex, 3)}` +
    (ex ? ` (${pk >= ex ? "+" : ""}${fmt(100 * (pk / ex - 1), 1)} %)` : "") + `; all tracks: peak ${fmt(pkAll, 3)}. ` +
    `Green: selection, grey: all tracks, both normalised. Left: peak per 10° of angle to each axis; the expected MPV rises where the drift bins are thicker.`;
}

function renderRR() {
  const r = G.rr;
  if (!r) { $("rr-q").innerHTML = '<div class="muted small">No gains yet.</div>'; $("rr-e").innerHTML = ""; $("rr-note").textContent = ""; return; }
  const one = (holder, d, expKey, mip, ylab) => {
    const ex = r.expected;
    const vals = [...d.through.map((p) => p[3]), ...d.stop.map((p) => p[3]), mip * 1.6];
    const ymax = Math.min(d.vedges[d.vedges.length - 1], Math.max(...vals) * 1.15);
    const xmax = r.redges[r.redges.length - 1];
    const f = frame(holder, [0, xmax], [0, ymax], "residual range [mm]", ylab, 260);
    // stopping-candidate heat map
    if (d.h2) {
      const hmax = Math.max(1, ...d.h2.flat());
      d.h2.forEach((row, i) => row.forEach((n, j) => {
        if (!n || d.vedges[j] >= ymax) return;
        f.svg.appendChild(el("rect", { x: f.xOf(r.redges[i]), width: f.xOf(r.redges[i + 1]) - f.xOf(r.redges[i]),
          y: f.yOf(Math.min(d.vedges[j + 1], ymax)), height: f.yOf(d.vedges[j]) - f.yOf(Math.min(d.vedges[j + 1], ymax)),
          fill: CLS_COLOR.anode, "fill-opacity": 0.45 * Math.sqrt(n / hmax) }));
      }));
    }
    const band = (rows, col) => {
      if (!rows.length) return;
      const up = rows.map((p) => `${f.xOf(p[0])},${f.yOf(Math.min(p[3], ymax))}`), lo = rows.map((p) => `${f.xOf(p[0])},${f.yOf(p[1])}`).reverse();
      f.svg.appendChild(el("polygon", { points: up.concat(lo).join(" "), fill: col, "fill-opacity": 0.15, stroke: "none" }));
      f.svg.appendChild(el("path", { d: rows.map((p, i) => `${i ? "L" : "M"}${f.xOf(p[0])},${f.yOf(Math.min(p[2], ymax))}`).join(""),
        fill: "none", stroke: col, "stroke-width": 1.2, "stroke-dasharray": "3 2" }));
      // peak (MPV) per RR bin: the like-for-like comparison with the MPV curves
      const pk = rows.filter((p) => p[5] != null);
      if (pk.length) f.svg.appendChild(el("path", { d: pk.map((p, i) => `${i ? "L" : "M"}${f.xOf(p[0])},${f.yOf(Math.min(p[5], ymax))}`).join(""),
        fill: "none", stroke: col, "stroke-width": 2.2 }));
      rows.forEach((p) => { const y = p[5] != null ? p[5] : p[2];
        const c = el("circle", { cx: f.xOf(p[0]), cy: f.yOf(Math.min(y, ymax)), r: 2.8, fill: col });
        c.appendChild(el("title", {}, `RR ${fmt(p[0], 0)} mm: peak ${p[5] != null ? fmt(p[5], 2) : "–"}, median ${fmt(p[2], 2)} (IQR ${fmt(p[1], 2)}–${fmt(p[3], 2)}), ${p[4]} bins`)); f.svg.appendChild(c); });
    };
    band(d.through, cssVar("--muted", "#889"));
    band(d.stop, CLS_COLOR.anode);
    const pts = ex.rr.map((x, i) => [x, ex[expKey][i]]).filter((p) => p[1] <= ymax);
    f.svg.appendChild(el("path", { d: pts.map((p, i) => `${i ? "L" : "M"}${f.xOf(p[0])},${f.yOf(p[1])}`).join(""),
      fill: "none", stroke: cssVar("--err", "#f55"), "stroke-width": 1.6, "stroke-dasharray": "5 3" }));
    f.svg.appendChild(el("line", { x1: f.xOf(0), x2: f.xOf(xmax), y1: f.yOf(mip), y2: f.yOf(mip), stroke: cssVar("--err", "#f55"),
      "stroke-width": 0.8, opacity: 0.5 }));
  };
  one($("rr-q"), r.dqdx, "dqdx", r.mip_dqdx, "dQ/dx [ke⁻/mm]");
  one($("rr-e"), r.dedx, "dedx", r.mip_dedx, "dE/dx [MeV/cm]");
  $("rr-note").innerHTML = `<b>${r.n_stop}</b> stopping candidates (anode-crossing tracks whose far end is ≥ ${fmt(r.edge_mm, 0)} mm inside the tile ` +
    `and ≥ ${fmt(r.cathode_us, 0)} µs before the cathode), ${r.n_through} through-going. ${fmt(r.bin_mm, 0)} mm bins of hit charge projected on the skeleton (bins much shorter than ~2 pixel pitches only hold 2–3 pixels' charge: the extra scatter pushes the peak up), ` +
    `gains, recombination inverted and always lifetime-corrected; ${r.n_sat} bins beyond the recombination model's saturation dropped. ` +
    `A stopping muon should rise along the dashed curve over the last few cm; through-going tracks should stay flat on the faint MIP line. ` +
    `The expected curve is approximate below ~1 cm.` + (r.n_stop < 50 ? ' <b style="color:var(--warn)">Few stopping candidates: the track sample only holds tracks that cross the anode.</b>' : "");
}

/* ----------------------------------------------------------- hit trains -- */
let TR = null;         // /api/gain/trains payload
const EST_COLOR = { sum: "#e5534b", incr: "#d29922", max: "#a371f7", last: "#3fb950" };

async function analyseTrains() {
  await withBusy($("btn-trains"), "Analysing…", async () => {
    try { TR = await postJSON("/api/gain/trains", {}); renderTrains(); }
    catch (e) { toast(e.message); }
  });
}

/* one line per estimator through points {x, est: {e: y}}; the chosen one bold */
function estLines(holder, pts, xr, xlab, ylab, xLabelOf, refY) {
  const ys = pts.flatMap((p) => TR.estimators.map((e) => p.est[e])).filter(isFinite);
  const f = frame(holder, xr, [0, Math.max(1, ...ys) * 1.12], xlab, ylab, 220);
  if (refY != null) {
    f.svg.appendChild(el("line", { x1: f.xOf(xr[0]), x2: f.xOf(xr[1]), y1: f.yOf(refY), y2: f.yOf(refY),
      stroke: cssVar("--muted", "#889"), "stroke-dasharray": "4 3" }));
    f.svg.appendChild(el("text", { x: f.xOf(xr[1]) - 4, y: f.yOf(refY) - 4, fill: cssVar("--muted", "#889"),
      "font-size": 10, "text-anchor": "end" }, `single-hit ${fmt(refY, 1)}`));
  }
  const sel = G ? G.settings.train_q : "sum";
  [...TR.estimators].sort((a) => a === sel ? 1 : -1).forEach((e) => {
    const on = e === sel, col = EST_COLOR[e];
    const d = pts.map((p, i) => `${i ? "L" : "M"}${f.xOf(p.x)},${f.yOf(p.est[e])}`).join("");
    f.svg.appendChild(el("path", { d, fill: "none", stroke: col, "stroke-width": on ? 2.6 : 1.4, opacity: on ? 1 : 0.55 }));
    pts.forEach((p) => {
      const c = el("circle", { cx: f.xOf(p.x), cy: f.yOf(p.est[e]), r: on ? 4 : 3, fill: col, opacity: on ? 1 : 0.55 });
      c.appendChild(el("title", {}, `${TR.labels[e]}: ${fmt(p.est[e], 1)} mV/mm at ${xLabelOf(p)} (${p.n} entries)`));
      f.svg.appendChild(c);
    });
  });
  return f;
}

function renderTrains() {
  if (!TR) { $("tr-body").classList.add("hidden"); $("tr-status").textContent = ""; return; }
  $("tr-body").classList.remove("hidden");
  $("tr-status").textContent = `gap ≤ ${fmt(TR.gap_us, 1)} µs · ${TR.n_tracks} tracks`;
  const sel = G ? G.settings.train_q : "sum", pr = TR.pairs, dt = TR.dt_hist;
  $("tr-summary").innerHTML =
    `Repeat hits on one pixel: median spacing <b>${fmt(dt.median, 2)} µs</b> (${dt.n} pairs). ` +
    `Inside a train the later hit reads more in <b>${fmt(100 * pr.frac_rising, 0)} %</b> of ${pr.n} pairs ` +
    `(median later/earlier ${fmt(pr.median_ratio, 2)}); independent readings of a falling charge would mostly read less.`;
  $("tr-legend").innerHTML = TR.estimators.map((e) =>
    `<span style="${e === sel ? "font-weight:700;color:var(--text)" : ""}"><span class="sw" style="background:${EST_COLOR[e]}"></span>` +
    `${TR.labels[e]}${TR.apparent_tau_us[e] ? ` (τ ≈ ${fmt(TR.apparent_tau_us[e], 0)} µs)` : ""}</span>`).join("");
  const nh = TR.by_nhits.map((b, i) => ({ x: i + 1, n: b.n, est: b.est, lab: `${b.label} hits, chord ${fmt(b.chord_mm, 1)} mm` }));
  const ref = TR.by_nhits.length ? TR.by_nhits[0].est.sum : null;
  const f1 = estLines($("tr-nhits"), nh, [0.5, nh.length + 0.5], "hits on the pixel", "Q / chord [mV/mm]", (p) => p.lab, ref);
  // categorical x labels: cover the numeric ticks
  f1.svg.querySelectorAll("text").forEach((t) => {
    if (t.getAttribute("text-anchor") === "middle" && +t.getAttribute("y") === f1.m.t + f1.ih + 14) t.remove();
  });
  TR.by_nhits.forEach((b, i) => f1.svg.appendChild(el("text", { x: f1.xOf(i + 1), y: f1.m.t + f1.ih + 14, fill: cssVar("--muted", "#889"),
    "font-size": 10, "text-anchor": "middle" }, `${b.label} (${b.n})`)));
  const an = TR.by_angle.map((b) => ({ x: 0.5 * (b.lo + b.hi), n: b.n, est: b.est, lo: b.lo, hi: b.hi }));
  estLines($("tr-angle"), an, [0, 1], `|cos θ| to the drift axis (bins in the first ${fmt(TR.angle_bins_us, 0)} µs)`,
    "dQ/dx [mV/mm]", (p) => `|cos θ| ${fmt(p.lo, 1)}–${fmt(p.hi, 1)}`, ref);
  const dr = TR.by_drift.map((b) => ({ x: 0.5 * (b.t0 + b.t1), n: b.n, est: b.est, t0: b.t0, t1: b.t1, mf: b.multi_frac }));
  const f3 = estLines($("tr-drift"), dr, [0, Math.max(10, ...TR.by_drift.map((b) => b.t1))], "drift time [µs]", "dQ/dx [mV/mm] (median)",
    (p) => `${fmt(p.t0, 0)}–${fmt(p.t1, 0)} µs, ${fmt(100 * p.mf, 0)} % of hits in trains`, null);
  const ymax = Math.max(1, ...dt.h) * 1.1;
  const f4 = frame($("tr-dt"), [dt.edges[0], dt.edges[dt.edges.length - 1]], [0, ymax], "Δt to the previous hit on the pixel [µs]", "pairs", 220);
  f4.svg.appendChild(el("path", { d: stepPath(dt.edges, dt.h, f4.xOf, f4.yOf), fill: cssVar("--accent", "#4f9dff"), "fill-opacity": 0.15,
    stroke: cssVar("--accent", "#4f9dff"), "stroke-width": 1.6 }));
  vline(f4, TR.gap_us, cssVar("--err", "#f55"), "4 3", `train gap ${fmt(TR.gap_us, 1)} µs`);
}

async function exportGain() {
  await withBusy($("btn-gexport"), "Saving…", async () => {
    try { const r = await postJSON("/api/gain/export", {}); toast("Saved " + r.written.join(", ") + " to " + r.dir); }
    catch (e) { toast(e.message); }
  });
}

/* --------------------------------------------------------------- wiring -- */
mountThemeToggle($("theme-slot"));
document.addEventListener("themechange", () => G && render());
$("btn-gain").onclick = compute;
$("btn-gexport").onclick = exportGain;
$("btn-trains").onclick = analyseTrains;
$("map-what").addEventListener("change", () => { saveForm(); G && renderTile(); });
FIELDS.forEach((f) => $("g-" + f).addEventListener("change", saveForm));
["x", "y", "z"].forEach((ax) => [0, 1].forEach((k) => $(`ang-${ax}${k}`).addEventListener("input", renderAngleSel)));
window.addEventListener("resize", () => { if (G) { renderRatio(); renderLin(); renderEnergy(); renderDedx(); renderAngle(); renderRR(); renderTrains(); } });
restoreForm();
(async () => {
  try {
    const s = await api("/api/status");
    if (!s.loaded) { $("sub").textContent = "Open or compute a results folder on the Lifetime page first."; return; }
    $("sub").textContent = "Results: " + s.out_dir;
    const v = await api("/api/gain/view");
    if (!v.empty) { G = v; render(); }
  } catch (e) { toast(e.message); }
})();
