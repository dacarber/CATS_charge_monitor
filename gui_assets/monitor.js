"use strict";
// Live monitor -- one page of compact, read-only panels for watching a run:
// self-trigger rate (5 s bins), conversion + clustering data rate, pixel map,
// newest event, electron lifetime and the cluster charge spectrum. Lighter
// than the dedicated pages on purpose; it is for spotting trouble, not analysis.
//
// The whole file is one IIFE: the other pages' scripts declare the same
// top-level names (SVGNS, VIEW, cssVar, project, ...), so nothing may leak out.
(function () {

mountThemeToggle($("theme-slot"));

/* ---- small helpers ------------------------------------------------------- */
const SVGNS = "http://www.w3.org/2000/svg";
const css = (name, fb) =>
  getComputedStyle(document.documentElement).getPropertyValue(name).trim() || fb;

function svgEl(tag, attrs, text) {
  const e = document.createElementNS(SVGNS, tag);
  for (const k in (attrs || {})) e.setAttribute(k, attrs[k]);
  if (text != null) e.textContent = text;
  return e;
}
function esc(s) {
  return String(s == null ? "" : s).replace(/[&<>"]/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
}
function fmtNum(v, digits) {
  if (v == null || !isFinite(v)) return "—";
  const a = Math.abs(v);
  if (digits == null) digits = a >= 100 ? 0 : a >= 10 ? 1 : 2;
  return Number(v).toLocaleString(undefined, { maximumFractionDigits: digits });
}
function niceStep(range, target) {
  const raw = range / Math.max(1, target);
  if (!(raw > 0)) return 1;
  const pow = Math.pow(10, Math.floor(Math.log10(raw)));
  const n = raw / pow;
  return (n <= 1 ? 1 : n <= 2 ? 2 : n <= 5 ? 5 : 10) * pow;
}
function emptyMsg(holder, msg) {
  holder.innerHTML = '<div class="empty">' + esc(msg) + "</div>";
}
const parseT = (iso) => (iso ? new Date(iso).getTime() : NaN);   // naive ISO = local
const pad2 = (n) => String(n).padStart(2, "0");
function clock(ms, withSec) {
  const d = new Date(ms);
  return pad2(d.getHours()) + ":" + pad2(d.getMinutes()) +
         (withSec ? ":" + pad2(d.getSeconds()) : "");
}
function median(xs) {
  if (!xs.length) return null;
  const s = xs.slice().sort((a, b) => a - b), h = s.length >> 1;
  return s.length % 2 ? s[h] : (s[h - 1] + s[h]) / 2;
}

/* ---- time-series chart (numeric time axis, gaps, error bars) ------------- */
const DAY = 86400e3;
const TIME_STEPS = [5e3, 15e3, 30e3, 60e3, 120e3, 300e3, 600e3, 900e3, 1800e3,
                    3600e3, 7200e3, 10800e3, 21600e3, 43200e3, DAY, 2 * DAY,
                    7 * DAY, 14 * DAY, 30 * DAY, 91 * DAY, 182 * DAY, 365 * DAY];

function timeTickLabel(t, step, span) {
  const d = new Date(t);
  if (step >= 30 * DAY) return d.getFullYear() + "-" + pad2(d.getMonth() + 1);
  if (step >= DAY) return (d.getMonth() + 1) + "/" + d.getDate();
  const lab = clock(t, step < 60e3);
  return span > DAY ? (d.getMonth() + 1) + "/" + d.getDate() + " " + lab : lab;
}

// series: [{name, color, kind: "line"|"dots"|"segments", gapMs, markers, points}]
//   line/dots points: {t (ms), y, lo?, hi?, tip?}   segments: {t0, t1, y, tip?}
//   markers: true / false, or "auto" = dots (with tooltips) once <= 60 points
//   are visible, so zooming in brings the per-bin tooltips back.
//   Points are expected in time order.
// opts: {yLabel, height, yCap,
//        xRange: [t0, t1]  -> show only this time range (zoomed view),
//        onZoom(range|null) -> make the x-axis zoomable: drag selects a range,
//                              the wheel zooms about the cursor, shift-drag pans
//                              and double-click resets (onZoom(null))}
//   -> false if there was nothing to draw
const ZOOM_MIN_SPAN = 30e3;              // narrowest zoom: 6 five-second bins
const AUTO_MARKER_MAX = 60;

// [i0, i1) of the points to draw for [tMin, tMax], keeping one neighbour on
// each side so a line runs on to the plot edge instead of stopping short.
function visibleSlice(points, tMin, tMax) {
  let i0 = 0, i1 = points.length;
  while (i0 < i1 && !(points[i0].t >= tMin)) i0++;
  while (i1 > i0 && !(points[i1 - 1].t <= tMax)) i1--;
  return [Math.max(0, i0 - 1), Math.min(points.length, i1 + 1), i1 - i0];
}

// Min/max decimation: per pixel column keep the first, lowest, highest and
// last point (in time order), so spikes and dips survive but a 14k-bin run is
// drawn with a few points per pixel. Gaps (> gapMs) and null values still
// break the line because a bucket never spans one.
function decimate(points, X, gapMs) {
  const out = [];
  let bucket = null;
  const flush = () => {
    if (!bucket) return;
    const keep = new Set([bucket.first, bucket.lo, bucket.hi, bucket.last]);
    [...keep].sort((a, b) => a.t - b.t).forEach((p) => out.push(p));
    bucket = null;
  };
  let prev = null;
  points.forEach((p) => {
    if (p.y == null || !isFinite(p.y)) { flush(); out.push(p); prev = null; return; }
    const col = Math.floor(X(p.t));
    const gap = prev && gapMs && (p.t - prev.t) > gapMs;
    if (bucket && (bucket.col !== col || gap)) flush();
    if (!bucket) bucket = { col: col, first: p, lo: p, hi: p, last: p };
    else {
      if (p.y < bucket.lo.y) bucket.lo = p;
      if (p.y > bucket.hi.y) bucket.hi = p;
      bucket.last = p;
    }
    prev = p;
  });
  flush();
  return out;
}

// Fit a requested range inside the data extent with at least ZOOM_MIN_SPAN;
// null when it would cover everything (= not zoomed).
function clampRange(a, b, full) {
  const fullSpan = full[1] - full[0];
  let span = Math.max(b - a, ZOOM_MIN_SPAN);
  if (span >= fullSpan) return null;
  const mid = (a + b) / 2;
  let t0 = mid - span / 2, t1 = mid + span / 2;
  if (t0 < full[0]) { t0 = full[0]; t1 = t0 + span; }
  if (t1 > full[1]) { t1 = full[1]; t0 = t1 - span; }
  return [t0, t1];
}

function timeChart(holder, series, opts) {
  opts = opts || {};
  const W = Math.max(280, holder.clientWidth || 600), H = opts.height || 230;
  const m = { l: 62, r: 14, t: 10, b: 30 };
  const iw = W - m.l - m.r, ih = H - m.t - m.b;
  let tMin = Infinity, tMax = -Infinity;
  series.forEach((s) => s.points.forEach((p) => {
    (s.kind === "segments" ? [p.t0, p.t1] : [p.t]).forEach((t) => {
      if (isFinite(t)) { tMin = Math.min(tMin, t); tMax = Math.max(tMax, t); }
    });
  }));
  if (!isFinite(tMin)) return false;
  const full = [tMin, tMax];                       // data extent, for zoom clamping
  const xr = opts.xRange;
  const zoomed = !!(xr && xr[1] > xr[0] && xr[0] < tMax && xr[1] > tMin);
  if (zoomed) {
    tMin = xr[0]; tMax = xr[1];
  } else {
    if (tMax - tMin < 60e3) { const c = (tMin + tMax) / 2; tMin = c - 30e3; tMax = c + 30e3; }
    const padT = (tMax - tMin) * 0.02;
    tMin -= padT; tMax += padT;
  }
  const X = (t) => m.l + (t - tMin) / (tMax - tMin) * iw;

  // what each series draws in this range (segments: those overlapping it)
  const vis = series.map((s) => {
    if (s.kind === "segments") {
      return { s: s, pts: s.points.filter((p) => p.t1 >= tMin && p.t0 <= tMax), n: 0 };
    }
    const [i0, i1, n] = visibleSlice(s.points, tMin, tMax);
    let pts = s.points.slice(i0, i1);
    const markers = s.markers === "auto" ? n <= AUTO_MARKER_MAX : !!s.markers;
    if (s.kind === "line" && !markers && pts.length > 2 * iw) pts = decimate(pts, X, s.gapMs);
    return { s: s, pts: pts, markers: markers };
  });
  let yMax = 0;
  vis.forEach((v) => v.pts.forEach((p) => {
    const inside = v.s.kind === "segments" || (p.t >= tMin && p.t <= tMax);
    if (!inside) return;
    [p.y, p.hi].forEach((y) => { if (y != null && isFinite(y)) yMax = Math.max(yMax, y); });
  }));
  if (opts.yCap) yMax = Math.min(yMax, opts.yCap);
  const yStep = niceStep(yMax > 0 ? yMax * 1.08 : 1, 4);
  const yHi = Math.max(yStep, Math.ceil((yMax > 0 ? yMax * 1.08 : 1) / yStep) * yStep);
  const Y = (v) => Math.max(m.t, m.t + ih - (v / yHi) * ih);   // clamp to top
  const grid = css("--grid", "#2b3340"), axis = css("--axis", "#3a4452"),
        muted = css("--muted", "#8b97a8");
  const root = svgEl("svg", { viewBox: "0 0 " + W + " " + H, width: "100%", height: H });

  for (let v = 0; v <= yHi + yStep * 1e-6; v += yStep) {
    root.appendChild(svgEl("line", { x1: m.l, x2: m.l + iw, y1: Y(v), y2: Y(v), stroke: grid }));
    root.appendChild(svgEl("text", { x: m.l - 6, y: Y(v) + 4, fill: muted,
      "font-size": 11, "text-anchor": "end" }, fmtNum(v)));
  }
  const span = tMax - tMin;
  const maxTicks = Math.max(2, iw / 95);
  let step = TIME_STEPS.find((s) => span / s <= maxTicks) || TIME_STEPS[TIME_STEPS.length - 1];
  while (span / step > maxTicks) step *= 2;          // spans beyond a few years
  for (let t = Math.ceil(tMin / step) * step; t <= tMax; t += step) {
    root.appendChild(svgEl("line", { x1: X(t), x2: X(t), y1: m.t, y2: m.t + ih, stroke: grid }));
    root.appendChild(svgEl("text", { x: X(t), y: H - 10, fill: muted,
      "font-size": 11, "text-anchor": "middle" }, timeTickLabel(t, step, span)));
  }
  root.appendChild(svgEl("line", { x1: m.l, x2: m.l, y1: m.t, y2: m.t + ih, stroke: axis }));
  root.appendChild(svgEl("line", { x1: m.l, x2: m.l + iw, y1: m.t + ih, y2: m.t + ih, stroke: axis }));
  if (opts.yLabel) {
    root.appendChild(svgEl("text", { x: 13, y: m.t + ih / 2, fill: muted, "font-size": 11,
      "text-anchor": "middle", transform: "rotate(-90 13 " + (m.t + ih / 2) + ")" }, opts.yLabel));
  }

  // hit area for the zoom gestures; sits under the data so marker tooltips still work
  if (opts.onZoom) {
    root.appendChild(svgEl("rect", { x: m.l, y: m.t, width: iw, height: ih,
      fill: "transparent", "pointer-events": "all" }));
  }
  // data are clipped to the plot area (a zoomed line runs past both edges)
  const clipId = "clip-" + (holder.id || "chart") + "-" + (++timeChart.seq);
  const defs = svgEl("defs");
  const cp = svgEl("clipPath", { id: clipId });
  cp.appendChild(svgEl("rect", { x: m.l, y: m.t - 4, width: iw, height: ih + 8 }));
  defs.appendChild(cp);
  root.appendChild(defs);
  const plot = svgEl("g", { "clip-path": "url(#" + clipId + ")" });
  root.appendChild(plot);

  vis.forEach((v) => {
    const s = v.s;
    if (s.kind === "segments") {
      v.pts.forEach((p) => {
        const ln = svgEl("line", { x1: X(p.t0), x2: X(p.t1), y1: Y(p.y), y2: Y(p.y),
          stroke: s.color, "stroke-width": 2, "stroke-dasharray": "6 3", opacity: 0.9 });
        if (p.tip) ln.appendChild(svgEl("title", {}, p.tip));
        plot.appendChild(ln);
      });
      return;
    }
    // error bars first so markers sit on top
    v.pts.forEach((p) => {
      if (p.lo == null && p.hi == null) return;
      const lo = p.lo != null ? p.lo : p.y, hi = p.hi != null ? p.hi : yHi * 2;
      plot.appendChild(svgEl("line", { x1: X(p.t), x2: X(p.t), y1: Y(Math.max(0, lo)),
        y2: Y(hi), stroke: s.color, "stroke-width": 1.2, opacity: 0.7 }));
    });
    if (s.kind === "line") {
      let d = "", prev = null;
      v.pts.forEach((p) => {
        if (p.y == null || !isFinite(p.y)) { prev = null; return; }
        const gap = prev && s.gapMs && (p.t - prev.t) > s.gapMs;
        d += (prev && !gap ? " L" : " M") + X(p.t).toFixed(1) + " " + Y(p.y).toFixed(1);
        prev = p;
      });
      if (d) plot.appendChild(svgEl("path", { d: d.trim(), fill: "none", stroke: s.color,
        "stroke-width": 1.6, "stroke-linejoin": "round" }));
    }
    if (s.kind === "dots" || v.markers) {
      v.pts.forEach((p) => {
        if (p.y == null || !isFinite(p.y)) return;
        const c = svgEl("circle", { cx: X(p.t), cy: Y(p.y), r: 3.2, fill: s.color });
        if (p.tip) c.appendChild(svgEl("title", {}, p.tip));
        plot.appendChild(c);
      });
    }
  });
  holder.innerHTML = "";
  holder.appendChild(root);
  if (opts.onZoom) attachZoom(holder, root, { m: m, iw: iw, ih: ih, W: W, tMin: tMin,
    tMax: tMax, full: full, onZoom: opts.onZoom });
  return true;
}
timeChart.seq = 0;

// Mouse gestures for a zoomable timeChart (see its opts.onZoom).
function attachZoom(holder, root, z) {
  const { m, iw, ih, tMin, tMax, full, onZoom } = z;
  const span = tMax - tMin;
  // client px -> SVG user units (the SVG is drawn 100% wide, so allow for scaling)
  const svgX = (clientX) => {
    const r = root.getBoundingClientRect();
    return (clientX - r.left) * z.W / (r.width || z.W);
  };
  const svgY = (clientY) => {
    const r = root.getBoundingClientRect();
    return (clientY - r.top) * (root.viewBox.baseVal.height / (r.height || 1));
  };
  const inPlot = (e) => {
    const x = svgX(e.clientX), y = svgY(e.clientY);
    return x >= m.l && x <= m.l + iw && y >= m.t && y <= m.t + ih;
  };
  const tOf = (x) => tMin + (Math.min(Math.max(x, m.l), m.l + iw) - m.l) / iw * span;

  root.addEventListener("mousedown", (e) => {
    if (e.button !== 0 || !inPlot(e)) return;
    e.preventDefault();
    // Measure once: a pan redraws the chart, which detaches this <svg>, and a
    // detached element reports an all-zero bounding rect.
    const box = root.getBoundingClientRect();
    const k = z.W / (box.width || z.W);
    const dragX = (clientX) => (clientX - box.left) * k;
    const x0 = dragX(e.clientX);
    const pan = e.shiftKey;
    let sel = null, raf = 0, lastX = x0;
    if (pan) holder.classList.add("panning");
    else {
      sel = svgEl("rect", { x: x0, y: m.t, width: 0, height: ih, fill: css("--accent", "#4f9dff"),
        "fill-opacity": 0.18, stroke: css("--accent", "#4f9dff"), "stroke-opacity": 0.6,
        "pointer-events": "none" });
      root.appendChild(sel);
    }
    const move = (ev) => {
      lastX = dragX(ev.clientX);
      if (sel) {
        const a = Math.min(Math.max(Math.min(x0, lastX), m.l), m.l + iw);
        const b = Math.min(Math.max(Math.max(x0, lastX), m.l), m.l + iw);
        sel.setAttribute("x", a); sel.setAttribute("width", b - a);
        return;
      }
      if (raf) return;                       // pan: at most one redraw per frame
      raf = requestAnimationFrame(() => {
        raf = 0;
        const dt = -(lastX - x0) / iw * span;
        onZoom(clampRange(tMin + dt, tMax + dt, full));
      });
    };
    const up = () => {
      window.removeEventListener("mousemove", move);
      window.removeEventListener("mouseup", up);
      holder.classList.remove("panning");
      if (raf) { cancelAnimationFrame(raf); raf = 0; }
      if (sel) {
        sel.remove();
        if (Math.abs(lastX - x0) >= 5) {
          const a = tOf(Math.min(x0, lastX)), b = tOf(Math.max(x0, lastX));
          onZoom(clampRange(a, b, full));
        }
      } else if (lastX !== x0) {
        const dt = -(lastX - x0) / iw * span;
        onZoom(clampRange(tMin + dt, tMax + dt, full));
      }
    };
    window.addEventListener("mousemove", move);
    window.addEventListener("mouseup", up);
  });
  root.addEventListener("wheel", (e) => {
    if (!inPlot(e) || !e.deltaY) return;
    e.preventDefault();
    const c = tOf(svgX(e.clientX));
    const k = e.deltaY > 0 ? 1.25 : 1 / 1.25;      // wheel down = zoom out
    onZoom(clampRange(c - (c - tMin) * k, c + (tMax - c) * k, full));
  }, { passive: false });
  root.addEventListener("dblclick", (e) => {
    if (!inPlot(e)) return;
    e.preventDefault();
    onZoom(null);
  });
}

/* ---- step histogram ------------------------------------------------------- */
// series: [{name, color, counts, fill}]  -> false if every bin is empty
function histChart(holder, edges, series, opts) {
  opts = opts || {};
  const W = Math.max(280, holder.clientWidth || 600), H = opts.height || 230;
  const m = { l: 62, r: 14, t: 10, b: 34 };
  const iw = W - m.l - m.r, ih = H - m.t - m.b;
  const n = edges.length - 1, x0 = edges[0], x1 = edges[n];
  let yMax = 0;
  series.forEach((s) => (s.counts || []).forEach((c) => { yMax = Math.max(yMax, c); }));
  if (!(yMax > 0)) return false;
  const grid = css("--grid", "#2b3340"), axis = css("--axis", "#3a4452"),
        muted = css("--muted", "#8b97a8");
  const X = (v) => m.l + (v - x0) / (x1 - x0) * iw;
  let Y, ticks = [];
  if (opts.logY) {
    const lo = -0.3, top = Math.ceil(Math.log10(yMax * 1.3));
    Y = (v) => (v > 0 ? m.t + ih - (Math.log10(v) - lo) / (top - lo) * ih : m.t + ih);
    for (let e = 0; e <= top; e++) ticks.push([Math.pow(10, e), e <= 3 ? String(Math.pow(10, e)) : "1e" + e]);
  } else {
    const st = niceStep(yMax * 1.08, 4), hi = Math.ceil(yMax * 1.08 / st) * st;
    Y = (v) => m.t + ih - (v / hi) * ih;
    for (let v = 0; v <= hi + st * 1e-6; v += st) ticks.push([v, fmtNum(v)]);
  }
  const root = svgEl("svg", { viewBox: "0 0 " + W + " " + H, width: "100%", height: H });
  ticks.forEach(([v, lab]) => {
    root.appendChild(svgEl("line", { x1: m.l, x2: m.l + iw, y1: Y(v), y2: Y(v), stroke: grid }));
    root.appendChild(svgEl("text", { x: m.l - 6, y: Y(v) + 4, fill: muted, "font-size": 11,
      "text-anchor": "end" }, lab));
  });
  const xs = niceStep(x1 - x0, Math.max(2, iw / 70));
  for (let v = Math.ceil(x0 / xs) * xs; v <= x1 + xs * 1e-6; v += xs) {
    root.appendChild(svgEl("text", { x: X(v), y: m.t + ih + 15, fill: muted, "font-size": 11,
      "text-anchor": "middle" }, fmtNum(v)));
  }
  root.appendChild(svgEl("line", { x1: m.l, x2: m.l, y1: m.t, y2: m.t + ih, stroke: axis }));
  root.appendChild(svgEl("line", { x1: m.l, x2: m.l + iw, y1: m.t + ih, y2: m.t + ih, stroke: axis }));
  if (opts.xLabel) root.appendChild(svgEl("text", { x: m.l + iw / 2, y: H - 3, fill: muted,
    "font-size": 11, "text-anchor": "middle" }, opts.xLabel));
  if (opts.yLabel) root.appendChild(svgEl("text", { x: 13, y: m.t + ih / 2, fill: muted,
    "font-size": 11, "text-anchor": "middle",
    transform: "rotate(-90 13 " + (m.t + ih / 2) + ")" }, opts.yLabel));
  series.forEach((s) => {
    if (!s.counts) return;
    const base = m.t + ih;
    let d = "M" + X(edges[0]).toFixed(1) + " " + base;
    s.counts.forEach((c, i) => {
      const y = Y(c).toFixed(1);
      d += " L" + X(edges[i]).toFixed(1) + " " + y + " L" + X(edges[i + 1]).toFixed(1) + " " + y;
    });
    d += " L" + X(edges[n]).toFixed(1) + " " + base;
    root.appendChild(svgEl("path", { d: d, stroke: s.color, "stroke-width": 1.5,
      fill: s.fill ? s.color : "none", "fill-opacity": s.fill ? 0.15 : 0 }));
  });
  holder.innerHTML = "";
  holder.appendChild(root);
  return true;
}

/* ---- state ---------------------------------------------------------------- */
const S = {
  summary: null, lifetime: null, spec: null, density: null, event: null,
  geo: null, pix: null,                 // pixel-map geometry + built SVG
  lastConvRecords: null, lastAutoLt: 0, booted: false, bannerKey: null,
};
const ACCENT = () => css("--accent", "#4f9dff");
const ACCENT2 = () => css("--accent-2", "#2ea043");
const WARN = () => css("--warn", "#d29922");
const LT_AUTO_MIN_MS = 5 * 60e3;        // auto lifetime: at most every 5 min

/* ---- external triggers (PACMAN packet type 7) ----------------------------- */
// Hidden trigger_types (e.g. the DG645 PPS) and the "light system expected"
// switch are per-viewer preferences, so they live in localStorage.
const TRIG_COLORS = ["#4f9dff", "#d29922", "#a371f7", "#2ea043", "#f85149", "#39c5cf",
                     "#db61a2", "#8b949e"];
function loadPref(key, fb) {
  try { const v = localStorage.getItem(key); return v == null ? fb : JSON.parse(v); }
  catch (e) { return fb; }
}
function savePref(key, v) { try { localStorage.setItem(key, JSON.stringify(v)); } catch (e) {} }
S.trigHidden = new Set(loadPref("larpix-trig-hidden", []));
S.lightExpected = !!loadPref("larpix-light-expected", false);

S.ptypeHidden = new Set(loadPref("larpix-ptype-hidden", []));
const PTYPES = [["data", "data (0)"], ["timestamp", "timestamp (4)"], ["sync", "sync (6)"],
                ["trigger", "trigger (7)"], ["other", "other"]];
const PTYPE_COLORS = { data: "#4f9dff", timestamp: "#8b949e", sync: "#a371f7",
                       trigger: "#d29922", other: "#f85149" };

const trigLabel = (k) => "T" + k;
// Sorted numerically ("?" last) so a type keeps its colour between polls.
function trigTypesSeen(d) {
  const seen = new Set();
  (d.packet_history_5s || []).forEach((b) => Object.keys(b.trig || {}).forEach((k) => seen.add(k)));
  (d.convert || []).forEach((r) => Object.keys(r.trig || {}).forEach((k) => seen.add(k)));
  const cur = d.live && d.live.current && d.live.current.trig;
  if (cur) Object.keys(cur).forEach((k) => seen.add(k));
  return [...seen].sort((a, b) => (a === "?") - (b === "?") || Number(a) - Number(b));
}
const trigColor = (types, k) => TRIG_COLORS[types.indexOf(k) % TRIG_COLORS.length];
function visibleTrig(trig) {
  let n = 0;
  Object.entries(trig || {}).forEach(([k, v]) => { if (!S.trigHidden.has(k)) n += v; });
  return n;
}

// Colour of the "External triggers" KPI.
// bins: closed, non-partial 5 s bins of packet history, oldest first.
// Returns "ok" / "warn" / "bad", or "" (no colour) when the alarm isn't armed or
// there are fewer than 2 full bins to judge.
//   bad : no visible triggers in either of the last 2 bins (10 s of silence)
//   warn: the newest bin is empty, or its rate is < 25% of the window median
//   ok  : otherwise
function triggerHealth(bins, expected, running) {
  if (!expected || !running || bins.length < 2) return "";
  const counts = bins.map((b) => visibleTrig(b.trig));
  const last = counts[counts.length - 1], prev = counts[counts.length - 2];
  if (last === 0 && prev === 0) return "bad";
  if (last === 0) return "warn";
  const base = median(counts.slice(-120));
  if (base > 0 && last < 0.25 * base) return "warn";
  return "ok";
}

function trigFullBins(d) {
  return (d.packet_history_5s || []).filter((b) => !b.partial);
}

/* ---- rate health (drives the colour of the live-rate KPI tile) ------------ */
// latest: the newest closed 5 s bin's rate in Hz.
// recent: rates (Hz) of the full 5 s bins in the current time window, oldest
//         first (partial end-of-file bins are already left out). May be short
//         right after a run starts.
// Return "ok", "warn", "bad", or "" for no colour.
//
// Baseline = median of the last ~10 min of bins (a lone spike can't drag it).
// A change is flagged only if it is BOTH large (ratio) and statistically real
// (Poisson z-score of the 5 s counts), so a quiet tile's natural bin-to-bin
// wobble isn't painted amber. Zero hits is "bad" unless the baseline is so low
// that an empty 5 s bin is expected now and then.
function rateHealth(latest, recent) {
  if (latest == null || !isFinite(latest)) return "";
  const base = recent.length >= 6 ? median(recent.slice(-120)) : null;  // >= 30 s
  if (latest === 0) return base != null && base * 5 < 5 ? "warn" : "bad";
  if (base == null) return "";               // too little baseline to judge yet
  if (!(base > 0)) return "warn";            // back from a silent stretch
  const ratio = latest / base;
  const z = Math.abs(latest - base) * 5 / Math.sqrt(base * 5);
  if ((ratio < 0.25 || ratio > 5) && z > 5) return "bad";
  if ((ratio < 0.6 || ratio > 2) && z > 3) return "warn";
  return "ok";
}

/* ---- KPIs + banner ------------------------------------------------------- */
function kpi(label, value, sub, cls) {
  return '<div class="kpi ' + (cls || "") + '"><div class="v">' + value +
    '</div><div class="l">' + esc(label) + '</div>' +
    (sub ? '<div class="s" title="' + esc(sub) + '">' + esc(sub) + "</div>" : "") + "</div>";
}

function renderKpis() {
  const d = S.summary || {}, f = d.files || {}, r = d.running || {};
  const hist = d.history_5s || [];
  const full = hist.filter((b) => !b.partial);
  const last = full.length ? full[full.length - 1] : null;
  let html = kpi("Self-trigger", r.self_trigger ? "Running" : "Idle",
    d.live && d.live.file ? d.live.file : "", r.self_trigger ? "ok" : "");
  html += kpi("Live rate (5 s bins)", last ? fmtNum(last.rate) + " Hz" : "—",
    last ? "bin at " + clock(parseT(last.t), true) + (r.self_trigger ? "" : " (last run)")
         : "no 5 s data yet",
    last ? rateHealth(last.rate, full.map((b) => b.rate)) : "");
  const tb = trigFullBins(d), tLast = tb.length ? tb[tb.length - 1] : null;
  const tHealth = triggerHealth(tb, S.lightExpected, !!r.self_trigger);
  html += kpi("External triggers",
    tLast ? fmtNum(visibleTrig(tLast.trig) / (tLast.covered_s || 5)) + " Hz" : "—",
    tLast ? (Object.entries(tLast.trig || {}).filter(([k]) => !S.trigHidden.has(k))
              .map(([k, v]) => trigLabel(k) + " " + v + "/5 s").join(" · ") || "none in last bin")
          : "no packet data yet",
    tHealth);
  html += kpi("Raw files", f.raw != null ? f.raw : "—", f.newest_raw || "");
  html += kpi("Waiting to convert", f.backlog_convert != null ? f.backlog_convert : "—",
    r.convert_watch ? "convert watch running" : "convert watch off",
    f.backlog_convert >= 3 ? "warn" : "");
  html += kpi("Waiting to cluster", f.backlog_cluster != null ? f.backlog_cluster : "—",
    r.clustering_watch ? "cluster watch running" : "cluster watch off",
    f.backlog_cluster >= 3 ? "warn" : "");
  const lt = ltPoints();
  const lastLt = lt.length ? lt[lt.length - 1] : null;
  html += kpi("Latest τ", lastLt ? fmtNum(lastLt.y) + " ms" : "—",
    lastLt ? clock(lastLt.t) + " · " + lastLt.n + " tracks" : (r.lifetime ? "computing…" : ""));
  const sp = S.spec && !S.spec.error ? S.spec : null;
  html += kpi("Clusters", sp ? fmtNum(sp.n_clusters, 0) : "—",
    sp ? sp.n_files + " clustered file(s)" : "");
  $("kpis").innerHTML = html;
}

function renderBanner() {
  const d = S.summary || {}, f = d.files || {}, r = d.running || {};
  const needed = r.self_trigger || f.backlog_convert || f.backlog_cluster;
  const missing = [];
  if (!r.convert_watch) missing.push(["convert", "Start convert watch"]);
  if (!r.clustering_watch) missing.push(["clustering", "Start cluster watch"]);
  const box = $("pipe-banner");
  const show = !!(d.descriptor && needed && missing.length);
  // Rebuild only when it changes: re-rendering every poll would swap the
  // buttons out from under a click that lands mid-refresh.
  const key = show ? missing.map((m) => m[0]).join(",") : "";
  if (key === S.bannerKey) return;
  S.bannerKey = key;
  if (!show) { box.style.display = "none"; return; }
  box.style.display = "";
  box.innerHTML = "<span>" + esc(missing.length === 2
      ? "Convert and cluster watch jobs are not running — the conversion, clustering, " +
        "spectrum and lifetime panels won't get new files."
      : missing[0][0] === "convert"
        ? "Convert watch job is not running — new raw files won't be converted."
        : "Cluster watch job is not running — new converted files won't be clustered.") +
    "</span>" +
    missing.map(([a, lab]) => '<button class="secondary" data-start="' + a + '">' +
      lab + "</button>").join("");
  box.querySelectorAll("button[data-start]").forEach((b) => {
    b.onclick = () => withBusy(b, "Starting…", async () => {
      try {
        await postJSON("/api/run/" + b.dataset.start, { mode: "all" });
        toast("Started " + b.dataset.start + " watch");
        refreshSummary();
      } catch (e) { toast(e.message); }
    });
  });
}

/* ---- panels: rates ------------------------------------------------------- */
function drawRate() {
  const d = S.summary || {}, holder = $("rate-plot");
  const hist = d.history_5s || [];
  const accent = ACCENT(), accent2 = ACCENT2();
  let legend = "";
  if (hist.length) {
    const pts = hist.map((b) => ({ t: parseT(b.t), y: b.rate,
      tip: clock(parseT(b.t), true) + "  " + fmtNum(b.rate) + " Hz  (" + b.hits +
           " hits" + (b.partial ? ", partial bin" : "") + ")\n" + b.file }));
    // per-file average over that file's bins, drawn across its time span
    const byFile = new Map();
    hist.forEach((b) => {
      const g = byFile.get(b.file) || { t0: parseT(b.t), t1: parseT(b.t), hits: 0, secs: 0 };
      g.t1 = parseT(b.t) + 5e3;
      g.hits += b.hits;
      g.secs += b.partial && b.rate > 0 ? b.hits / b.rate : 5;
      byFile.set(b.file, g);
    });
    const segs = [];
    byFile.forEach((g, file) => segs.push({ t0: g.t0, t1: g.t1, y: g.secs ? g.hits / g.secs : 0,
      tip: file + "\naverage " + fmtNum(g.secs ? g.hits / g.secs : 0) + " Hz" }));
    timeChart(holder, [
      { name: "5 s bins", color: accent, kind: "line", gapMs: 12.5e3, points: pts,
        markers: pts.length <= 60 },
      { name: "file average", color: accent2, kind: "segments", points: segs },
    ], { yLabel: "hits / s" });
    legend = '<span><i style="background:' + accent + '"></i>hits/s per 5 s bin</span>' +
             '<span><i style="background:' + accent2 + '"></i>per-file average</span>';
  } else if ((d.self_trigger_files || []).length) {
    const pts = d.self_trigger_files.map((r) => ({ t: parseT(r.t), y: r.rate,
      tip: r.file + "\n" + fmtNum(r.rate) + " messages/s" }));
    timeChart(holder, [{ name: "per file", color: WARN(), kind: "dots", points: pts }],
              { yLabel: "messages / s" });
    legend = '<span><i style="background:' + WARN() + '"></i>messages/s per file ' +
             "(no 5 s data in this window yet)</span>";
  } else {
    emptyMsg(holder, d.descriptor ? "No self-trigger data yet — start a run (step 9)."
                                  : "No descriptor set — set one on the flow page.");
  }
  $("rate-legend").innerHTML = legend;
  const cur = d.live && d.live.running && d.live.current;
  $("rate-sub").textContent = "hits / s in 5 s bins" +
    (cur ? " · current bin: " + cur.hits + " hits so far" : "");
}

/* ---- packets tab: data source (live window or a whole run) ---------------- */
// The Packets & triggers tab shows either the live summary (current descriptor,
// last N minutes) or a whole run fetched from /api/monitor/run_packets -- a past
// run picked in "Run", or the current descriptor with Window = "Whole run".
// KPIs, the banner and the tab dot always use the live summary.
S.pktRun = loadPref("larpix-pkt-run", "");     // "" = live / current descriptor
S.archive = null;                               // last /api/monitor/run_packets reply
S.archiveSeq = 0;                               // drops out-of-order replies
S.pktZoom = null;                               // [t0, t1] ms shared by both charts
S.runsKey = null;

function pktArchiveMode() {
  return S.pktRun !== "" || $("pkt-window").value === "run";
}
// Name of the run the archive view should show (null if there isn't one yet).
function pktArchiveRun() {
  return S.pktRun || (S.summary && S.summary.descriptor) || null;
}
function pktArchiveReady() {
  return !!(S.archive && S.archive.run === pktArchiveRun() && !S.archive.error);
}
function pktData() {
  if (!pktArchiveMode()) return S.summary || {};
  return pktArchiveReady() ? S.archive : {};
}
// Message for an empty packets chart, by mode.
function pktEmptyMsg(what) {
  const d = S.summary || {};
  if (pktArchiveMode()) {
    const run = pktArchiveRun();
    if (!run) return "No descriptor set — pick a run or set one on the flow page.";
    if (S.archive && S.archive.run === run && S.archive.error) return "Could not load " + run + ": " + S.archive.error;
    if (!pktArchiveReady()) return "Loading " + run + "…";
    return "No 5 s " + what + " data recorded for " + run + ".";
  }
  return d.descriptor ? "No live 5 s " + what + " data in this window — start a self-trigger run (step 9)."
                      : "No descriptor set — set one on the flow page.";
}

const fmtStamp = (ms) => { const d = new Date(ms); return (d.getMonth() + 1) + "/" + d.getDate() + " " + clock(ms, true); };
function fmtDur(ms) {
  const s = Math.round(ms / 1000);
  if (s < 120) return s + " s";
  if (s < 7200) return Math.round(s / 60) + " min";
  if (s < 2 * 86400) return (s / 3600).toFixed(1) + " h";
  return (s / 86400).toFixed(1) + " d";
}

// Time extent [t0, t1] of the 5 s packet bins in d (null if there are none).
function pktExtent(d) {
  const h = d.packet_history_5s || [];
  if (!h.length) return null;
  return [parseT(h[0].t), parseT(h[h.length - 1].t)];
}
// Drop a zoom that no longer overlaps the data (e.g. a live window that moved on).
function checkPktZoom() {
  const ext = pktExtent(pktData());
  if (S.pktZoom && (!ext || S.pktZoom[1] < ext[0] || S.pktZoom[0] > ext[1])) S.pktZoom = null;
}
function setPktZoom(range) {
  S.pktZoom = range;
  redrawPackets();
}
function renderZoomInfo() {
  const z = S.pktZoom;
  const ext = pktExtent(pktData());
  $("pkt-zoom-info").textContent = z
    ? fmtStamp(z[0]) + " – " + fmtStamp(z[1]) + " · " + fmtDur(z[1] - z[0])
    : ext ? "full range · " + fmtStamp(ext[0]) + " – " + fmtStamp(ext[1]) + " · " + fmtDur(ext[1] - ext[0])
          : "full range";
  $("pkt-zoom-reset").disabled = !z;
}
// Everything on the packets tab that depends on the data source or zoom.
function redrawPackets() {
  checkPktZoom();
  drawTriggers();
  drawPacketTypes();
  drawFileTable();
  renderZoomInfo();
}

async function refreshArchive() {
  if (!pktArchiveMode()) return;
  const run = pktArchiveRun();
  if (!run) { redrawPackets(); return; }
  const seq = ++S.archiveSeq;
  const url = "/api/monitor/run_packets?run=" + encodeURIComponent(run);
  const get = async (files) => {
    let reply;
    try { reply = await api(url + "&files=" + (files ? 1 : 0)); }
    catch (e) { reply = { run: run, error: e.message }; }
    if (seq !== S.archiveSeq) return false;      // a newer request superseded this one
    reply.run = reply.run || run;
    // keep the file rows already shown while the bins-only reply refreshes the charts
    if (!files && !reply.error && S.archive && S.archive.run === run && S.archive.convert) {
      reply.convert = S.archive.convert;
    }
    S.archive = reply;
    redrawPackets();
    return !reply.error;
  };
  // the 5 s bins come back at once; the per-file table can take a while the
  // first time a long run is opened (every converted file is read), so it follows
  if (await get(false)) await get(true);
}

// Fill the Run select; keeps the selection, falls back to live if the saved run is gone.
async function loadRuns() {
  let reply;
  try { reply = await api("/api/monitor/runs"); } catch (e) { return; }
  const runs = reply.runs || [];
  const key = JSON.stringify(runs.map((r) => [r.name, r.n_bins, r.last, r.current]));
  if (S.pktRun && !runs.some((r) => r.name === S.pktRun)) {
    S.pktRun = "";
    savePref("larpix-pkt-run", "");
    S.pktZoom = null;
    if (S.tab === "packets") redrawPackets();
  }
  if (key === S.runsKey) { $("pkt-run").value = S.pktRun; return; }
  S.runsKey = key;
  const day = (iso) => { const t = parseT(iso); return isFinite(t) ? fmtStamp(t).slice(0, -3) : "?"; };
  $("pkt-run").innerHTML = '<option value="">Live (current descriptor)</option>' + runs.map((r) =>
    '<option value="' + esc(r.name) + '">' + esc(r.name + (r.current ? " (current)" : "") +
    " — " + fmtNum(r.n_bins, 0) + " bins, " + day(r.first) + " → " + day(r.last)) + "</option>").join("");
  $("pkt-run").value = S.pktRun;
}

/* ---- panel: packet types / external triggers ------------------------------ */
function renderTrigChips(types) {
  const key = types.join(",") + "|" + [...S.trigHidden].sort().join(",") + "|" + pktArchiveMode();
  if (key === S.trigChipKey) return;        // don't swap buttons under a click
  S.trigChipKey = key;
  const box = $("trig-chips");
  if (!types.length) {
    box.innerHTML = '<span class="muted" style="font-size:12px">No trigger types seen in this ' +
      (pktArchiveMode() ? "run" : "window") + ".</span>";
    return;
  }
  box.innerHTML = '<span class="muted">Show:</span>' + types.map((k) =>
    '<button class="chip' + (S.trigHidden.has(k) ? " off" : "") + '" data-tt="' + esc(k) +
    '" title="Click to ' + (S.trigHidden.has(k) ? "show" : "hide") + ' trigger_type ' + esc(k) +
    '"><i style="background:' + trigColor(types, k) + '"></i>' + esc(trigLabel(k)) + "</button>").join("");
  box.querySelectorAll("button[data-tt]").forEach((b) => {
    b.onclick = () => {
      const k = b.dataset.tt;
      if (S.trigHidden.has(k)) S.trigHidden.delete(k); else S.trigHidden.add(k);
      savePref("larpix-trig-hidden", [...S.trigHidden]);
      drawTriggers(); renderKpis(); renderTrigBanner(); renderTabDot(); drawFileTable();
    };
  });
}

function drawTriggers() {
  const d = pktData(), holder = $("trig-plot");
  const types = trigTypesSeen(d);
  renderTrigChips(types);
  const shown = types.filter((k) => !S.trigHidden.has(k));
  const hist = d.packet_history_5s || [];
  const zoom = { xRange: S.pktZoom, onZoom: setPktZoom };
  let drawn = false;
  if (hist.length) {
    const series = shown.map((k) => ({
      name: trigLabel(k), color: trigColor(types, k), kind: "line", gapMs: 12.5e3,
      markers: "auto",
      points: hist.map((b) => {
        const n = (b.trig || {})[k] || 0;
        return { t: parseT(b.t), y: n / (b.covered_s || 5),
                 tip: clock(parseT(b.t), true) + "  " + trigLabel(k) + ": " + n + " in " +
                      (b.covered_s || 5) + " s" + (b.partial ? " (partial bin)" : "") + "\n" + b.file };
      }) }));
    // with no trigger types at all, still draw the zero line so silence is visible
    if (!series.length) series.push({ name: "triggers", color: WARN(), kind: "line", gapMs: 12.5e3,
      points: hist.map((b) => ({ t: parseT(b.t), y: visibleTrig(b.trig) / (b.covered_s || 5),
        tip: clock(parseT(b.t), true) + "  no visible triggers\n" + b.file })) });
    drawn = timeChart(holder, series, Object.assign({ yLabel: "triggers / s" }, zoom));
  } else {
    // older runs: one point per converted file (no 5 s packet history)
    const rows = (d.convert || []).filter((r) => r.trig && r.seconds);
    if (rows.length) {
      const series = (shown.length ? shown : ["none"]).map((k) => ({
        name: trigLabel(k), color: k === "none" ? WARN() : trigColor(types, k), kind: "line", markers: true,
        points: rows.map((r) => {
          const n = k === "none" ? 0 : (r.trig[k] || 0);
          return { t: parseT(r.t), y: n / r.seconds,
                   tip: r.file + "\n" + (k === "none" ? "no triggers" : trigLabel(k) + ": " + n) +
                        " over " + fmtNum(r.seconds, 0) + " s" };
        }) }));
      drawn = timeChart(holder, series, Object.assign({ yLabel: "triggers / s (per file)" }, zoom));
    }
  }
  if (!drawn) emptyMsg(holder, pktEmptyMsg("packet"));
  const where = pktArchiveMode() && pktArchiveRun() ? "whole run " + pktArchiveRun() + " · " : "";
  $("trig-sub").textContent = pktArchiveMode() && !pktArchiveReady() ? where + "loading…" : where + (hist.length
    ? "trigger packets (type 7) / s in 5 s bins, by trigger_type"
    : "per converted file (no 5 s packet data" + (where ? "" : " in this window") + ")");
  drawPacketTable();
}

function sumBins(bins) {
  const types = {}, trig = {};
  bins.forEach((b) => {
    Object.entries(b.types || {}).forEach(([k, v]) => { types[k] = (types[k] || 0) + v; });
    Object.entries(b.trig || {}).forEach(([k, v]) => { trig[k] = (trig[k] || 0) + v; });
  });
  return [types, trig];
}

function drawPacketTable() {
  const d = pktData(), archive = pktArchiveMode();
  const cur = !archive && d.live && d.live.running && d.live.current && d.live.current.types
    ? d.live.current : null;
  const hist = trigFullBins(d), last = hist.length ? hist[hist.length - 1] : null;
  const cols = [];
  if (cur) cols.push(["Current bin (so far)", cur.types, cur.trig]);
  if (last && !archive) cols.push(["Last full 5 s bin", last.types, last.trig]);
  const all = d.packet_history_5s || [];
  if (all.length && S.pktZoom) {
    const z = S.pktZoom;
    const inZoom = all.filter((b) => { const t = parseT(b.t); return t >= z[0] && t <= z[1]; });
    cols.push(["Zoomed range (" + inZoom.length + " bins)"].concat(sumBins(inZoom)));
  }
  if (all.length) cols.push([archive ? "Whole run" : "Window total"].concat(sumBins(all)));
  $("pkt-table-sub").textContent = archive
    ? "whole run" + (S.pktZoom ? " and the zoomed range" : "")
    : "current bin, last full bin" + (S.pktZoom ? ", zoomed range" : "") + " and the whole window";
  if (!cols.length) {
    $("pkt-table").innerHTML = '<tr><td class="muted">No 5 s packet data in this ' +
      (archive ? "run" : "window") + ".</td></tr>";
    return;
  }
  const rows = [["data", "LArPix data (0)"], ["timestamp", "PACMAN timestamp (4)"],
                ["sync", "sync (6)"], ["trigger", "external trigger (7)"], ["other", "other"]];
  let html = "<tr><th>packet type</th>" + cols.map((c) => "<th>" + esc(c[0]) + "</th>").join("") + "</tr>";
  rows.forEach(([key, label]) => {
    html += "<tr><td>" + esc(label) + "</td>" +
      cols.map((c) => "<td>" + fmtNum((c[1] || {})[key] || 0, 0) + "</td>").join("") + "</tr>";
  });
  html += "<tr><td>trigger types</td>" + cols.map((c) => "<td>" + esc(Object.entries(c[2] || {})
    .map(([k, v]) => trigLabel(k) + " " + v).join(", ") || "—") + "</td>").join("") + "</tr>";
  $("pkt-table").innerHTML = html;
}

function renderPtypeChips() {
  const key = [...S.ptypeHidden].sort().join(",");
  if (key === S.ptypeChipKey) return;
  S.ptypeChipKey = key;
  const box = $("ptype-chips");
  box.innerHTML = '<span class="muted">Show:</span>' + PTYPES.map(([k, lab]) =>
    '<button class="chip' + (S.ptypeHidden.has(k) ? " off" : "") + '" data-pt="' + k +
    '"><i style="background:' + PTYPE_COLORS[k] + '"></i>' + esc(lab) + "</button>").join("");
  box.querySelectorAll("button[data-pt]").forEach((b) => {
    b.onclick = () => {
      const k = b.dataset.pt;
      if (S.ptypeHidden.has(k)) S.ptypeHidden.delete(k); else S.ptypeHidden.add(k);
      savePref("larpix-ptype-hidden", [...S.ptypeHidden]);
      drawPacketTypes();
    };
  });
}

// Every packet_type per 5 s bin. Data packets outnumber sync by ~10^5, so the
// chips let you hide data/timestamp to see the small ones on a linear axis.
function drawPacketTypes() {
  const d = pktData(), holder = $("ptype-plot");
  renderPtypeChips();
  const hist = d.packet_history_5s || [];
  const shown = PTYPES.filter(([k]) => !S.ptypeHidden.has(k));
  if (!hist.length || !shown.length) {
    emptyMsg(holder, !hist.length ? pktEmptyMsg("packet")
                                  : "All packet types hidden — click a chip to show one.");
    return;
  }
  const series = shown.map(([k, lab]) => ({
    name: lab, color: PTYPE_COLORS[k], kind: "line", gapMs: 12.5e3, markers: "auto",
    points: hist.map((b) => {
      const n = (b.types || {})[k] || 0, sec = b.covered_s || 5;
      return { t: parseT(b.t), y: n / sec,
               tip: clock(parseT(b.t), true) + "  " + lab + ": " + fmtNum(n, 0) + " in " + sec + " s" +
                    (b.partial ? " (partial bin)" : "") + "\n" + b.file };
    }) }));
  timeChart(holder, series, { yLabel: "packets / s", xRange: S.pktZoom, onZoom: setPktZoom });
}

// One row per converted file that has packet-type counts (newest first).
function drawFileTable() {
  const d = pktData(), archive = pktArchiveMode();
  const rows = (d.convert || []).filter((r) => r.trig).slice().reverse();
  $("pfile-sub").textContent = rows.length
    ? rows.length + " converted file(s) in this " + (archive ? "run" : "window")
    : "sync and trigger packets per converted file";
  if (!rows.length) {
    $("pfile-table").innerHTML = '<tr><td class="muted">' +
      esc(archive && !pktArchiveReady() ? pktEmptyMsg("packet")
          : archive && !d.convert ? "Reading the run's converted files…"
          : "No converted files in this " + (archive ? "run" : "window") + ".") + "</td></tr>";
    return;
  }
  let html = "<tr><th>file</th><th>start</th><th>run time</th><th>data</th><th>sync</th>" +
             "<th>triggers</th><th>trig / s</th><th>by type</th></tr>";
  rows.forEach((r) => {
    const vis = visibleTrig(r.trig);
    const byType = Object.entries(r.trig).map(([k, v]) =>
      (S.trigHidden.has(k) ? "(" + trigLabel(k) + " " + v + ")" : trigLabel(k) + " " + v)).join(", ");
    const t = r.t ? parseT(r.t) : NaN;
    html += '<tr><td title="' + esc(r.file) + '">' + esc(r.file.replace(/^converted_/, "")) + "</td>" +
      "<td>" + (isFinite(t) ? (archive ? fmtStamp(t) : clock(t, true)) : "—") + "</td>" +
      "<td>" + (r.seconds ? fmtNum(r.seconds, 0) + " s" : "—") + "</td>" +
      "<td>" + (r.count != null ? fmtNum(r.count, 0) : "—") + "</td>" +
      "<td>" + fmtNum(r.sync || 0, 0) + "</td>" +
      '<td style="' + (vis === 0 && S.lightExpected ? "color:var(--err)" : "") + '">' + fmtNum(vis, 0) + "</td>" +
      "<td>" + (r.seconds ? fmtNum(vis / r.seconds) : "—") + "</td>" +
      "<td>" + esc(byType || "—") + "</td></tr>";
  });
  $("pfile-table").innerHTML = html;
}

// Coloured dot on the "Packets & triggers" tab so the alarm shows from Overview too.
function renderTabDot() {
  const d = S.summary || {};
  const h = triggerHealth(trigFullBins(d), S.lightExpected, !!(d.running && d.running.self_trigger));
  const dot = $("pkt-tab-dot");
  dot.style.display = h ? "" : "none";
  dot.style.background = h === "bad" ? "var(--err)" : h === "warn" ? "var(--warn)" : "var(--ok)";
}

function renderTrigBanner() {
  const d = S.summary || {}, box = $("trig-banner");
  const tb = trigFullBins(d);
  if (triggerHealth(tb, S.lightExpected, !!(d.running && d.running.self_trigger)) !== "bad") {
    box.style.display = "none";
    return;
  }
  let quiet = 0;
  for (let i = tb.length - 1; i >= 0 && visibleTrig(tb[i].trig) === 0; i--) quiet += tb[i].covered_s || 5;
  box.style.display = "";
  box.textContent = "No light-system triggers in the last " + quiet + " s" +
    (S.trigHidden.size ? " (hidden types ignored: " + [...S.trigHidden].map(trigLabel).join(", ") + ")" : "") +
    " — check the light system, its trigger cable into the PACMAN, and the PPS/DG645.";
  if (S.tab !== "packets") {
    const a = document.createElement("a");
    a.href = "#packets"; a.textContent = "Open Packets & triggers tab";
    box.appendChild(document.createTextNode(" "));
    box.appendChild(a);
  }
}

function drawStage(rows, holder, unit, color) {
  rows = rows || [];
  const pts = rows.filter((r) => r.rate != null).map((r) => ({
    t: parseT(r.t), y: r.rate,
    tip: r.file + "\n" + fmtNum(r.rate) + " " + unit + "/s  (" + fmtNum(r.count, 0) + " " +
         unit + " / " + fmtNum(r.seconds, 0) + " s from " + r.seconds_source + ")" }));
  if (!timeChart(holder, [{ name: unit, color: color, kind: "line", markers: true, points: pts }],
                 { yLabel: unit + " / s" })) {
    emptyMsg(holder, rows.length ? "Files found but no run time to divide by yet."
                                 : "No files at this stage yet.");
  }
}

/* ---- pixel map ------------------------------------------------------------ */
const zeroColor = () => (document.documentElement.getAttribute("data-theme") === "dark"
  ? "#232a36" : "#e3e8ef");
const rampColor = (t) => "hsl(" + (220 - 220 * t) + " 85% 52%)";   // as pixelmap.js

function buildPixmap(holder) {
  const pts = S.geo.pixels;
  const xs = [...new Set(pts.map((p) => p.x))].sort((a, b) => a - b);
  let pitch = Infinity;
  for (let i = 1; i < xs.length; i++) pitch = Math.min(pitch, xs[i] - xs[i - 1]);
  if (!isFinite(pitch) || pitch <= 0) pitch = 4.434;
  const minX = Math.min(...pts.map((p) => p.x)) - pitch / 2,
        maxX = Math.max(...pts.map((p) => p.x)) + pitch / 2,
        minY = Math.min(...pts.map((p) => p.y)) - pitch / 2,
        maxY = Math.max(...pts.map((p) => p.y)) + pitch / 2;
  const root = svgEl("svg", { viewBox: [minX, -maxY, maxX - minX, maxY - minY].join(" "),
    width: "100%", height: 330 });
  const rects = new Map(), s = pitch * 0.92;
  pts.forEach((p) => {
    const r = svgEl("rect", { x: p.x - s / 2, y: -p.y - s / 2, width: s, height: s,
      "data-k": p.k });
    rects.set(p.k, r);
    root.appendChild(r);
  });
  root.addEventListener("mouseover", (ev) => {
    const k = ev.target.getAttribute && ev.target.getAttribute("data-k");
    if (!k) return;
    const c = (S.density && S.density.counts && S.density.counts[k]) || 0;
    $("pix-sub").textContent = "chip-ch " + k + ": " + fmtNum(c, 0) + " hits";
  });
  root.addEventListener("mouseleave", () => drawPixmapSub());
  holder.innerHTML = "";
  holder.appendChild(root);
  S.pix = { rects };
}

function drawPixmapSub() {
  const d = S.density;
  $("pix-sub").textContent = !d ? "" : d.source === "live"
    ? "live · " + (d.file || "") + " · " + fmtNum(d.parsed_msgs, 0) + "/" + fmtNum(d.total_msgs, 0) + " msgs parsed"
    : d.source === "file" ? "newest converted · " + d.file : "no data yet";
}

function drawPixmap() {
  const holder = $("pix-plot");
  if (!S.geo) { emptyMsg(holder, "Loading pixel geometry…"); return; }
  if (!S.pix || !holder.contains(S.pix.rects.values().next().value)) buildPixmap(holder);
  const counts = (S.density && S.density.counts) || {};
  let max = 0;
  for (const k in counts) if (counts[k] > max) max = counts[k];
  const lmax = Math.log1p(Math.max(1, max)), zero = zeroColor();
  S.pix.rects.forEach((r, k) => {
    const v = counts[k] || 0;
    r.setAttribute("fill", v > 0 ? rampColor(Math.log1p(v) / lmax) : zero);
  });
  const stops = [];
  for (let i = 0; i <= 10; i++) stops.push(rampColor(i / 10));
  $("pix-bar").style.background = "linear-gradient(90deg," + stops.join(",") + ")";
  $("pix-max").textContent = fmtNum(max, 0);
  drawPixmapSub();
}

/* ---- event display (two canvas projections) ------------------------------- */
const RAMP = [[40, 60, 160], [30, 150, 200], [60, 190, 110], [230, 200, 60], [220, 70, 50]];
function chargeColor(f) {                                     // as eventdisplay.js
  f = Math.max(0, Math.min(1, f));
  const x = f * (RAMP.length - 1), i = Math.min(RAMP.length - 2, Math.floor(x));
  const t = x - i, a = RAMP[i], b = RAMP[i + 1];
  return "rgb(" + Math.round(a[0] + (b[0] - a[0]) * t) + "," +
    Math.round(a[1] + (b[1] - a[1]) * t) + "," + Math.round(a[2] + (b[2] - a[2]) * t) + ")";
}

function drawEvent() {
  const cv = $("evd-canvas"), ctx = cv.getContext("2d"), ev = S.event;
  // draw at the on-screen size (x devicePixelRatio) so text stays legible
  // instead of a fixed 900 px canvas shrunk by CSS
  const W = Math.max(320, cv.clientWidth || 900), H = Math.round(W * 0.47);
  const dpr = window.devicePixelRatio || 1;
  if (cv.width !== Math.round(W * dpr) || cv.height !== Math.round(H * dpr)) {
    cv.width = Math.round(W * dpr);
    cv.height = Math.round(H * dpr);
  }
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.fillStyle = css("--bg", "#0e1116");
  ctx.fillRect(0, 0, W, H);
  $("evd-bar").style.background = "linear-gradient(90deg," +
    RAMP.map((c) => "rgb(" + c.join(",") + ")").join(",") + ")";
  if (!ev || ev.error || !ev.x) {
    ctx.fillStyle = css("--muted", "#8b97a8");
    ctx.font = "15px sans-serif";
    ctx.textAlign = "center";
    ctx.fillText(ev && ev.error ? ev.error : "Waiting for an event…", W / 2, H / 2);
    return;
  }
  const det = ev.detector, padX = 34, padY = 26, gap = 44;
  const side = Math.min((W - 2 * padX - gap) / 2, H - 2 * padY);
  const qs = ev.q.slice().sort((a, b) => a - b);
  const qlo = qs[Math.floor(qs.length * 0.05)] || 0;
  const qhi = qs[Math.floor(qs.length * 0.95)] || qlo + 1;
  const order = ev.q.map((_, i) => i).sort((a, b) => ev.q[a] - ev.q[b]);  // high q on top
  const panels = [
    { title: "anode view (x–y)", ux: det.x, uy: det.y, gx: ev.x, gy: ev.y, xl: "x [mm]" },
    { title: "side view (drift z–y)", ux: det.z, uy: det.y, gx: ev.z, gy: ev.y, xl: "z drift [mm]" },
  ];
  const muted = css("--muted", "#8b97a8"), axis = css("--axis", "#3a4452");
  panels.forEach((P, pi) => {
    const ox = padX + pi * (side + gap), oy = padY;
    const sx = side / ((P.ux[1] - P.ux[0]) || 1), sy = side / ((P.uy[1] - P.uy[0]) || 1);
    ctx.strokeStyle = axis;
    ctx.lineWidth = 1;
    ctx.strokeRect(ox, oy, side, side);
    ctx.fillStyle = muted;
    ctx.font = "12px sans-serif";
    ctx.textAlign = "left";
    ctx.fillText(P.title, ox, oy - 10);
    ctx.textAlign = "center";
    ctx.fillText(P.xl, ox + side / 2, oy + side + 18);
    ctx.save();
    ctx.translate(ox - 14, oy + side / 2);
    ctx.rotate(-Math.PI / 2);
    ctx.fillText("y [mm]", 0, 0);
    ctx.restore();
    const sz = Math.max(2.5, 4.4 * Math.min(sx, sy));
    order.forEach((i) => {
      const gx = P.gx[i], gy = P.gy[i];
      if (gx == null || gy == null) return;
      ctx.fillStyle = chargeColor((ev.q[i] - qlo) / ((qhi - qlo) || 1));
      ctx.fillRect(ox + (gx - P.ux[0]) * sx - sz / 2, oy + side - (gy - P.uy[0]) * sy - sz / 2,
                   sz, sz);
    });
  });
}

/* ---- lifetime -------------------------------------------------------------- */
function ltPoints() {
  const pts = (S.lifetime && S.lifetime.main && S.lifetime.main.points) || [];
  return pts.filter((p) => !p.point_excluded && p.tau_ms != null && isFinite(p.tau_ms))
    .map((p) => ({ t: parseT(p.time), y: p.tau_ms, n: p.n_tracks,
      lo: p.tau_err_neg_ms != null ? p.tau_ms - p.tau_err_neg_ms : null,
      hi: p.tau_err_pos_ms != null ? p.tau_ms + p.tau_err_pos_ms : null,
      tip: clock(parseT(p.time)) + "  τ = " + fmtNum(p.tau_ms) + " ms" +
           (p.tau_err_pos_ms != null ? " +" + fmtNum(p.tau_err_pos_ms) : " +∞") +
           (p.tau_err_neg_ms != null ? " −" + fmtNum(p.tau_err_neg_ms) : "") +
           "  (" + p.n_tracks + " tracks)" }))
    .filter((p) => isFinite(p.t));
}

function drawLifetime() {
  const d = S.lifetime, holder = $("lt-plot");
  const running = !!(d && d.running);
  $("lt-update").disabled = running;
  const pts = ltPoints();
  const meta = d && d.main && d.main.meta;
  const failed = !running && S.summary && S.summary.last_status &&
                 S.summary.last_status.lifetime === "error";
  $("lt-sub").textContent = running
    ? "computing…" + (meta && meta.n_files_total ? " file " + (meta.n_files_done || 0) +
        "/" + meta.n_files_total : "")
    : [failed ? "last update failed" : "",
       meta && meta.generated ? "computed " + meta.generated.replace("T", " ") : ""]
        .filter(Boolean).join(" · ");
  if (!pts.length) {
    emptyMsg(holder, running ? "Computing lifetime — points appear as tracks accumulate."
      : failed ? "The last lifetime update failed — often too few anode–cathode tracks " +
                 "so far. The Lifetime page has its log."
      : "No lifetime points yet — press Update now (needs converted files).");
    return;
  }
  const taus = pts.map((p) => p.y);
  timeChart(holder, [{ name: "τ", color: ACCENT(), kind: "dots", points: pts }],
            { yLabel: "τ [ms]", yCap: Math.max(...taus) * 2 });
}

function lifetimeBody() {
  const meta = (S.lifetime && S.lifetime.main && S.lifetime.main.meta) || {};
  return { series: "main", source: "converted",
           efield: meta.efield || 500, bin_size: meta.bin_size || 100,
           group_by: meta.group_by === "file" ? "file" : "tracks" };
}

async function startLifetime(auto) {
  try {
    await postJSON("/api/lifetime/compute", lifetimeBody());
    S.lastAutoLt = Date.now();
    toast(auto ? "New converted file — lifetime update started" : "Lifetime update started");
    refreshLifetime();
  } catch (e) { if (!auto) toast(e.message); }
}

function maybeAutoLifetime() {
  const d = S.summary;
  if (!d || !d.files) return;
  const n = d.files.convert_records;
  const grew = S.lastConvRecords != null && n > S.lastConvRecords;
  S.lastConvRecords = n;
  if (!grew || !$("lt-auto").checked || d.running.lifetime) return;
  if (Date.now() - S.lastAutoLt < LT_AUTO_MIN_MS) return;
  startLifetime(true);
}

/* ---- spectrum ------------------------------------------------------------- */
function drawSpectrum() {
  const d = S.spec, holder = $("spec-plot");
  let legend = "";
  if (!d || d.error) {
    emptyMsg(holder, d && d.error ? d.error : "Loading…");
  } else if (!d.n_clusters) {
    emptyMsg(holder, "No clustered files yet — start the cluster watch (step 13).");
  } else {
    const series = [{ name: "all", color: ACCENT(), counts: d.all, fill: true }];
    const tot = d.all.reduce((a, b) => a + b, 0);
    const latTot = d.latest ? d.latest.reduce((a, b) => a + b, 0) : 0;
    if (d.latest && d.n_files > 1 && latTot > 0) {
      const k = tot / latTot;           // shape comparison: scale to the total
      series.push({ name: "newest", color: WARN(), counts: d.latest.map((c) => c * k) });
    }
    histChart(holder, d.edges, series, { logY: $("spec-log").checked,
      xLabel: "cluster charge [ke⁻]", yLabel: "clusters / bin" });
    legend = '<span><i style="background:' + ACCENT() + '"></i>all ' + d.n_files +
      " file(s)</span>" + (series.length > 1 ? '<span><i style="background:' + WARN() +
      '"></i>newest file (scaled to total)</span>' : "") +
      (d.underflow ? "<span>" + fmtNum(d.underflow, 0) + " below " + fmtNum(d.edges[0]) +
       " ke⁻</span>" : "") +
      (d.overflow ? "<span>" + fmtNum(d.overflow, 0) + " above " + fmtNum(d.edges[d.edges.length - 1]) +
       " ke⁻</span>" : "");
  }
  $("spec-legend").innerHTML = legend;
  $("spec-sub").textContent = d && !d.error && d.latest_file ? "newest: " + d.latest_file : "";
}

/* ---- refreshers ------------------------------------------------------------ */
async function refreshSummary() {
  // rate-window mirrors pkt-window except for "Whole run", which only the packets tab has
  const win = $("rate-window").value;
  try { S.summary = await api("/api/monitor/summary?minutes=" + win); }
  catch (e) { $("desc-status").textContent = "Waiting for the server… (" + e.message + ")"; return; }
  const d = S.summary;
  $("desc-status").innerHTML = d.descriptor
    ? "Descriptor: <b>" + esc(d.descriptor) + "</b>"
    : "<span style='color:var(--err)'>No descriptor set — set one on the flow page.</span>";
  const badge = $("run-badge");
  badge.className = "livebadge" + (d.running.self_trigger ? " live" : "");
  badge.textContent = d.running.self_trigger ? "run in progress" : "no run";
  renderKpis();
  renderBanner();
  renderTrigBanner();
  renderTabDot();
  drawRate();
  if (!pktArchiveMode()) {
    redrawPackets();              // live view follows every poll
  } else if (!S.archive || S.archive.run !== pktArchiveRun()) {
    tickArchive();                // whole-run view: first load, or the descriptor changed
  }
  drawStage(d.convert, $("conv-plot"), "packets", ACCENT());
  drawStage(d.clustering, $("clu-plot"), "clusters", ACCENT2());
  maybeAutoLifetime();
  if (!S.booted) {                // first good summary: load the slow panels now
    S.booted = true;              // rather than waiting out their intervals
    tickPix(); tickEvd(); tickLt(); tickSpec(); tickRuns();
  }
}

async function refreshPixmap() {
  if (!S.summary || !S.summary.descriptor) return;
  if (!S.geo) {
    try { S.geo = await api("/api/pixelmap/geometry"); }
    catch (e) { emptyMsg($("pix-plot"), "Pixel geometry unavailable: " + e.message); return; }
  }
  try { S.density = await api("/api/pixelmap/density"); }
  catch (e) { S.density = null; }
  drawPixmap();
}

async function refreshEvent() {
  const d = S.summary;
  if (!d || !d.descriptor) return;
  const minHits = Math.max(1, parseInt($("evd-minhits").value, 10) || 20);
  let qs = "min_hits=" + minHits;
  let label;
  if (d.running.self_trigger) {
    qs += "&src=live";
    label = "live";
  } else {
    const src = await api("/api/evd/sources");
    const newest = src.files && src.files.converted && src.files.converted.newest;
    if (!newest) { S.event = { error: "No converted files yet" }; drawEvent(); return; }
    qs += "&src=file&kind=converted&path=" + encodeURIComponent(newest);
    label = "newest converted · " + basename(newest);
  }
  try {
    const idx = await api("/api/evd/events?" + qs);
    if (!idx.n_events) {
      S.event = { error: "No event with ≥ " + minHits + " hits yet" };
      $("evd-sub").textContent = label;
    } else {
      S.event = await api("/api/evd/event?" + qs + "&index=" + (idx.n_events - 1));
      $("evd-sub").textContent = label + " · event " + idx.n_events + "/" + idx.n_events +
        " · " + S.event.n_hits + " hits · " + fmtNum(S.event.span_us, 0) + " µs";
    }
  } catch (e) {
    S.event = { error: e.message };
  }
  drawEvent();
}

async function refreshLifetime() {
  try { S.lifetime = await api("/api/lifetime/series"); } catch (e) { return; }
  drawLifetime();
  renderKpis();
}

async function refreshSpectrum() {
  if (!S.summary || !S.summary.descriptor) return;
  const min = parseFloat($("spec-min").value) || 0;
  const max = parseFloat($("spec-max").value) || 100;
  const minhit = Math.max(1, parseInt($("spec-minhit").value, 10) || 1);
  try {
    S.spec = await api("/api/monitor/spectrum?bins=100&min_ke=" + min + "&max_ke=" + max +
                       "&min_nhit=" + minhit);
  } catch (e) { S.spec = { error: e.message }; }
  drawSpectrum();
  renderKpis();
}

// Run fn now and every ms; skip a tick while the previous one is in flight
// or the tab is hidden (no point polling a page nobody is looking at).
function every(fn, ms) {
  let busy = false;
  const tick = async () => {
    if (busy || document.hidden) return;
    busy = true;
    try { await fn(); } catch (e) { console.warn(e); } finally { busy = false; }
  };
  setInterval(tick, ms);
  return tick;
}

/* ---- wiring ---------------------------------------------------------------- */
function redrawAll() {
  if (S.summary) {
    drawRate();
    S.trigChipKey = null;               // chip colours follow the theme
    S.ptypeChipKey = null;
    redrawPackets();
    drawStage(S.summary.convert, $("conv-plot"), "packets", ACCENT());
    drawStage(S.summary.clustering, $("clu-plot"), "clusters", ACCENT2());
  }
  drawPixmap();
  drawEvent();
  drawLifetime();
  drawSpectrum();
}

try { $("lt-auto").checked = localStorage.getItem("larpix-mon-lt-auto") === "1"; } catch (e) {}
$("lt-auto").onchange = () => {
  try { localStorage.setItem("larpix-mon-lt-auto", $("lt-auto").checked ? "1" : "0"); } catch (e) {}
};
$("lt-update").onclick = () => startLifetime(false);
$("light-expected").checked = S.lightExpected;
$("light-expected").onchange = () => {
  S.lightExpected = $("light-expected").checked;
  savePref("larpix-light-expected", S.lightExpected);
  renderKpis(); renderTrigBanner();
};
$("spec-log").onchange = drawSpectrum;

const tickSummary = every(refreshSummary, 2500);
const tickPix = every(refreshPixmap, 5000);
const tickEvd = every(refreshEvent, 10000);
const tickLt = every(refreshLifetime, 15000);
const tickSpec = every(refreshSpectrum, 30000);
$("spec-max").onchange = tickSpec;
$("spec-min").onchange = tickSpec;
$("spec-minhit").onchange = tickSpec;
$("evd-minhits").onchange = tickEvd;
// Whole-run data: re-fetched every 30 s only while it can still grow (the
// current descriptor's run); a past run is fetched once when picked.
const tickArchive = every(() => {
  if (!pktArchiveMode()) return null;
  if (S.archive && S.archive.run === pktArchiveRun() && !S.archive.current && !S.archive.error) return null;
  return refreshArchive();
}, 30000);
const tickRuns = every(loadRuns, 60000);

// One time window for both tabs: keep the two selects in step, except that
// "Whole run" exists only on the packets tab (Overview keeps its last window).
$("rate-window").onchange = () => {
  if ($("pkt-window").value !== "run") $("pkt-window").value = $("rate-window").value;
  S.pktZoom = null;
  tickSummary();
};
$("pkt-window").onchange = () => {
  const v = $("pkt-window").value;
  S.pktZoom = null;
  if (v === "run") {
    refreshArchive();
  } else {
    if (S.pktRun) {                       // a past run has no "last N minutes"
      S.pktRun = "";
      savePref("larpix-pkt-run", "");
      $("pkt-run").value = "";
    }
    $("rate-window").value = v;
    tickSummary();
  }
  redrawPackets();
};
$("pkt-run").onchange = () => {
  S.pktRun = $("pkt-run").value;
  savePref("larpix-pkt-run", S.pktRun);
  S.pktZoom = null;
  if (S.pktRun) $("pkt-window").value = "run";   // a picked run is always shown whole
  refreshArchive();
  redrawPackets();
};
$("pkt-zoom-reset").onclick = () => setPktZoom(null);
if (S.pktRun) $("pkt-window").value = "run";     // restore a saved run choice

/* ---- tabs (Overview / Packets & triggers), remembered in the URL hash ------ */
function showTab(name) {
  if (!$("tab-" + name)) name = "overview";
  S.tab = name;
  document.querySelectorAll(".montab").forEach((b) =>
    b.classList.toggle("active", b.dataset.tab === name));
  document.querySelectorAll(".tabpane").forEach((p) => { p.hidden = p.id !== "tab-" + name; });
  const hash = name === "overview" ? "" : "#" + name;
  if (location.hash !== hash) history.replaceState(null, "", location.pathname + location.search + hash);
  // charts size themselves from their holder, which is 0 px wide while hidden
  redrawAll();
  S.bannerKey = null;
  if (S.summary) renderTrigBanner();
}
document.querySelectorAll(".montab").forEach((b) => { b.onclick = () => showTab(b.dataset.tab); });
window.addEventListener("hashchange", () => showTab(location.hash.slice(1)));
showTab(location.hash.slice(1));

let resizeTimer = null;
window.addEventListener("resize", () => {
  clearTimeout(resizeTimer);
  resizeTimer = setTimeout(redrawAll, 150);
});
document.addEventListener("themechange", redrawAll);
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) { tickSummary(); tickPix(); }
});

emptyMsg($("rate-plot"), "Loading…");
emptyMsg($("trig-plot"), "Loading…");
emptyMsg($("ptype-plot"), "Loading…");
emptyMsg($("conv-plot"), "Loading…");
emptyMsg($("clu-plot"), "Loading…");
emptyMsg($("lt-plot"), "Loading…");
drawEvent();
drawSpectrum();
// summary first: the other panels need to know the descriptor / run state,
// and refreshSummary starts them once it has it
tickSummary();

})();
