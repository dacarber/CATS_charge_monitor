#!/usr/bin/env python3
"""Absolute per-pixel gain from MIP dQ/dx at the anode end of tracks.

Charge collected with drift time ~ 0 has not been attenuated by electron
attachment, so the dQ/dx of the pixel(s) where a through-going muon meets the
anode is a purity-independent probe of the absolute gain. Input is the output of
CATS_analyzer.py:

    Anode_cathode/*_ac_track_data.h5      (anode-cathode crossers)
    all_tracks/*_all_track_hit_data.h5    (light-triggered tracks, --t0 ext_trig)

Per track:
  1. Charge: the clustering never applied per-pixel pedestals (every hit has
     q = 3.953125*ADC - 292 mV), so the raw ADC is recovered exactly and the
     --pedestal file is subtracted per pixel (see gain_core.recover_adc).
  2. Line: charge-weighted principal-axis (SVD) fit in (x, y, v_drift*t) with
     iterative rejection of hits further than --fit_resid_mm from the line. The
     direction does not depend on t0.
  3. t0 (--t0):
       first_hit  t0 = earliest inlier hit; the inlier time span must match the
                  full drift (--span_us), i.e. an anode-cathode crosser.
       ext_trig   t0 = latest external (light) trigger at or before the cluster;
                  the earliest inlier hit must lie within --anode_window_us of it
                  (anode-piercing or near-anode tracks).
  4. Anode pixels = pixels with an inlier hit of drift time <= W (--anode_window_us).
     Charge and length per anode pixel (--charge):
       pixel   (default) Q = ALL of the pixel's inlier hits on the track, dx = the
               fitted line's full length inside the pixel's column (z >= 0). LArPix
               integrates charge between self-triggers, so only the whole pixel gives
               a charge and a length that describe the same stretch of track. The
               chord must end within --max_pixel_z_mm of the anode (no attenuation).
       window  Q = the pixel's hits with drift time <= W, dx = chord clipped to
               0 <= z <= v_drift*W. Biased low whenever a self-trigger integration
               interval straddles the window edge; kept for comparison.
     --dx pitch replaces the exact chord by the mean chord p/(|ux|+|uy|).
  5. Methods choose which anode pixels become measurements (--methods):
       all        every anode pixel with dx >= --min_chord_mm
       max_q      the highest-charge anode pixel (an order statistic: biased high)
       center     the --center_k pixel(s) nearest the track axis, with d_perp <=
                  --center_dmax_mm (ties go to the longer chord; charge is not used)
       start_hit  the pixel of the earliest inlier hit (CATS's anode-cathode start hit)
       mst_end    the stored Start/End (MST) endpoint that is earlier in time
     plus, per track, the diagnostic track_sum = sum(Q) / anode-segment length.
  6. Each measurement stores ratio = (dQ/dx [mV/mm]) / (expected MIP MPV dQ/dx
     [ke-/mm] for its own dx) -- a gain estimate in mV/ke-.

Per pixel and method: N, median ratio, and an absolute gain
gain = median * (pooled MPV / pooled median); the per-pixel median is converted
to an MPV with the pooled shape, since one pixel rarely has enough entries to fit.

READ THE DIAGNOSTICS BEFORE TRUSTING A GAIN. On the 2025 SingleCube data a LArPix
pixel's MIP charge is NOT proportional to its path length: a hit is digitised a
fixed hold time after the self-trigger, the channel is then dead for ~2.8 us, the
trigger threshold is a large fraction of a MIP pixel signal, and neighbours fire
on induced charge (pixels the track never crosses still read ~40 mV). The ratio
here is therefore an *effective MIP-response* gain that includes those effects;
the 'charge vs dx' panel (intercept vs slope) shows how far from proportional it
is, and the retrigger and per-hit-charge panels show why.

Outputs:
  <prefix>_measurements.h5       tracks + measurements (+ every setting as attrs)
  <prefix>_pixels_<method>.csv   per-pixel gain table for each method
  <prefix>_methods.png, <prefix>_diagnostics.png, <prefix>_maps_<method>.png
  <prefix>_dqdx.png              dQ/dx [mV/mm] over all pixels, one panel per method
  <prefix>_pixel_dqdx.pdf        dQ/dx histogram of every pixel with data, one page per chip
                                 (--pixel_hist_method, default all; --no_pixel_hists skips it)

Usage:
  python3 anode_pixel_dqdx.py ../../../Anode_cathode/*_ac_track_data.h5 \\
      --pedestal ../../pedestal/<pedestal>.json -o gain_ac
  python3 anode_pixel_dqdx.py ../../../all_tracks/*_all_track_hit_data.h5 \\
      --t0 ext_trig --pedestal <ped> -o gain_light
"""

from __future__ import annotations

import argparse
import csv
import glob
import json
import os

import h5py
import numpy as np

import gain_core as gc

METHODS = ('all', 'max_q', 'center', 'start_hit', 'mst_end')
TRACK_STATUS = ('ok', 'too_few_hits', 'bad_fit', 'span_window', 'no_ext_trig',
                'not_at_anode', 'bad_t0', 'no_anode_pixels')
FLAG_SATURATED, FLAG_PED_MISSING, FLAG_START_HIT, FLAG_MST_END, FLAG_MAX_Q = 1, 2, 4, 8, 16
DT_BINS = np.arange(0.0, 20.01, 0.2)        # same-pixel retrigger interval [us]
QHIT_BINS = np.arange(-40.0, 300.01, 4.0)   # pedestal-subtracted charge per hit [mV]

TRACK_DTYPE = np.dtype([
    ('file_idx', 'u2'), ('cluster_row', 'u4'), ('cluster_id', 'i4'), ('status', 'u1'),
    ('n_hits', 'u4'), ('n_inliers', 'u4'), ('rms_mm', 'f4'),
    ('ux', 'f4'), ('uy', 'f4'), ('uz', 'f4'), ('x0', 'f4'), ('y0', 'f4'),
    ('span_us', 'f4'), ('t0_ext_rel_us', 'f4'), ('first_minus_ext_us', 'f4'), ('t0_rel_us', 'f4'),
    ('n_anode_pix', 'u2'), ('anode_len_mm', 'f4'), ('track_sum_dqdx', 'f4'),
    ('track_sum_ratio', 'f4')])
MEAS_DTYPE = np.dtype([
    ('track', 'u4'), ('method', 'u1'), ('chip', 'u1'), ('channel', 'u1'), ('x', 'f4'), ('y', 'f4'),
    ('q_mv', 'f4'), ('dx_mm', 'f4'), ('chord_mm', 'f4'), ('dqdx_mv_mm', 'f4'),
    ('expected_ke_mm', 'f4'), ('ratio', 'f4'), ('d_perp_mm', 'f4'), ('uz', 'f4'),
    ('n_hits', 'u2'), ('td_max_us', 'f4'), ('z_end_mm', 'f4'), ('flags', 'u1')])


# ---------------------------------------------------------------------------
# Centre-of-track pixel choice
# ---------------------------------------------------------------------------
def select_center_pixels(d_perp, dx, q, pitch, k_max, d_max):
    """Pick the anode pixel(s) that sit on the track axis ("centre of the track").

    All arrays describe the anode pixels of ONE track, in the same order:
      d_perp : xy distance [mm] from the pixel centre to the track's anode segment
               (0 = the track axis passes right through the pixel centre)
      dx     : track length inside the pixel's column within the anode window [mm]
      q      : pedestal-subtracted charge collected by the pixel [mV]
    Scalars: pitch [mm] (4.434), k_max (--center_k), d_max (--center_dmax_mm).

    Return an integer index array into these arrays (empty if no pixel qualifies).
    Pixels with dx < --min_chord_mm are dropped afterwards in any case.
    """
    # "Centre" = transverse centre: the pixel(s) whose centre lies closest to the
    # fitted anode segment, nearest first, ties going to the longer chord. Only the
    # geometry decides: q is deliberately unused, because choosing on charge turns
    # this into another order statistic like max_q (biased high). d_max (~half a
    # pitch) drops crossings near a pixel corner, where the chord is short and most
    # sensitive to the fitted position.
    if d_max is None:
        d_max = 0.5 * pitch
    d_perp = np.asarray(d_perp, dtype=float)
    dx = np.asarray(dx, dtype=float)
    cand = np.flatnonzero(np.isfinite(d_perp) & (d_perp <= d_max) & (dx > 0))
    order = np.lexsort((-dx[cand], d_perp[cand]))         # primary key: d_perp ascending
    return cand[order[:max(int(k_max), 0)]]


# ---------------------------------------------------------------------------
# Geometry helpers
# ---------------------------------------------------------------------------
def fit_line(P, w, resid_cut, n_iter=5, min_pts=5):
    """Weighted principal-axis line fit with iterative outlier rejection.

    Returns (centroid, unit direction, inlier mask, distance of every point to the
    line), or None if fewer than ``min_pts`` inliers remain.
    """
    inl = np.ones(len(P), dtype=bool)
    for it in range(n_iter + 1):
        if inl.sum() < min_pts:
            return None
        ww = w[inl]
        c = (ww[:, None] * P[inl]).sum(axis=0) / ww.sum()
        _, _, vt = np.linalg.svd((P[inl] - c) * np.sqrt(ww)[:, None], full_matrices=False)
        u = vt[0]
        d = P - c
        dist = np.linalg.norm(d - np.outer(d @ u, u), axis=1)
        new = dist < resid_cut
        if it == n_iter or np.array_equal(new, inl):
            break
        inl = new
    return c, u, inl, dist


def _slab(c_a, u_a, lo, hi):
    """Parameter interval [s_lo, s_hi] where c_a + s*u_a lies in [lo, hi]."""
    lo = np.asarray(lo, dtype=float)
    hi = np.asarray(hi, dtype=float)
    if abs(u_a) < 1e-12:
        inside = (c_a >= lo) & (c_a <= hi)
        return np.where(inside, -np.inf, np.inf), np.where(inside, np.inf, -np.inf)
    s1 = (lo - c_a) / u_a
    s2 = (hi - c_a) / u_a
    return np.minimum(s1, s2), np.maximum(s1, s2)


def box_interval(c, u, xlo, xhi, ylo, yhi, zlo, zhi):
    """Parameter interval of the line inside axis-aligned boxes (vectorised in x/y)."""
    a0, a1 = _slab(c[0], u[0], xlo, xhi)
    b0, b1 = _slab(c[1], u[1], ylo, yhi)
    z0, z1 = _slab(c[2], u[2], zlo, zhi)
    return np.maximum(np.maximum(a0, b0), z0), np.minimum(np.minimum(a1, b1), z1)


def point_segment_dist_2d(px, py, ax, ay, bx, by):
    vx, vy = bx - ax, by - ay
    L2 = vx * vx + vy * vy
    if L2 < 1e-12:
        return np.hypot(px - ax, py - ay)
    t = np.clip(((px - ax) * vx + (py - ay) * vy) / L2, 0.0, 1.0)
    return np.hypot(px - (ax + t * vx), py - (ay + t * vy))


# ---------------------------------------------------------------------------
# Input
# ---------------------------------------------------------------------------
def load_cats_file(path):
    """Clusters, hits and per-cluster hit slices of one CATS output file.

    The analyzer writes each cluster's hits contiguously, in ``clusters`` order, so
    slicing by cumulative ``nhit`` is exact even when cluster ids repeat (merged
    files). Falls back to contiguous ``cluster_index`` runs if that check fails.
    """
    with h5py.File(path, 'r') as f:
        if 'clusters' not in f or 'hits' not in f:
            return None, None, []
        clusters = f['clusters'][:]
        hits = f['hits'][:]
    ends = np.cumsum(clusters['nhit'].astype(np.int64))
    starts = ends - clusters['nhit']
    ok = len(clusters) and ends[-1] == len(hits) and np.array_equal(
        hits['cluster_index'][starts[clusters['nhit'] > 0]], clusters['id'][clusters['nhit'] > 0])
    if not ok:
        ci = hits['cluster_index']
        rs = np.r_[0, np.flatnonzero(np.diff(ci)) + 1]
        re = np.r_[rs[1:], len(ci)]
        if len(rs) == len(clusters) and np.array_equal(ci[rs], clusters['id']):
            starts, ends = rs, re
        else:
            print(f'WARNING: {os.path.basename(path)}: hits are not contiguous per cluster; '
                  'grouping by cluster_index (duplicate ids would be merged)')
            starts = np.array([np.flatnonzero(ci == cid)[0] if (ci == cid).any() else 0
                               for cid in clusters['id']])
            ends = starts + clusters['nhit']
    return clusters, hits, list(zip(starts, ends))


# ---------------------------------------------------------------------------
# One track
# ---------------------------------------------------------------------------
def process_track(x, y, t_ns, qc, key, sat, pmiss, cl, args, expected_fn, have_mst, diag=None):
    """Return (track_record dict, list of measurement tuples without the track index).

    ``diag`` (optional dict of histograms) accumulates, for accepted tracks, the
    interval between consecutive hits on the same pixel and the charge per hit.
    """
    rec = dict(status=0, n_hits=len(x), n_inliers=0, rms_mm=np.nan, ux=np.nan, uy=np.nan,
               uz=np.nan, x0=np.nan, y0=np.nan, span_us=np.nan, t0_ext_rel_us=np.nan,
               first_minus_ext_us=np.nan, t0_rel_us=np.nan, n_anode_pix=0, anode_len_mm=np.nan,
               track_sum_dqdx=np.nan, track_sum_ratio=np.nan)
    if len(x) < args.min_hits:
        rec['status'] = TRACK_STATUS.index('too_few_hits')
        return rec, []

    v = args.v_drift
    t_us = (t_ns - t_ns.min()) / 1000.0                  # relative to the cluster's earliest hit
    P = np.column_stack([x, y, v * t_us])
    fit = fit_line(P, np.clip(qc, 1.0, None), args.fit_resid_mm)
    if fit is None:
        rec['status'] = TRACK_STATUS.index('bad_fit')
        return rec, []
    c, u, inl, dist = fit
    if u[2] < 0:
        u = -u
    rec.update(n_inliers=int(inl.sum()), rms_mm=float(np.sqrt(np.mean(dist[inl] ** 2))),
               ux=u[0], uy=u[1], uz=u[2])
    if (inl.sum() < args.min_hits or rec['rms_mm'] > args.max_rms_mm
            or inl.mean() < args.min_inlier_frac):
        rec['status'] = TRACK_STATUS.index('bad_fit')
        return rec, []

    t_in = t_us[inl]
    i_first = np.flatnonzero(inl)[np.argmin(t_in)]
    t_first = t_us[i_first]
    rec['span_us'] = float(t_in.max() - t_first)

    # external-trigger t0, in the same frame as t_us (cluster t_min and t0 share the
    # clustering's rollover-corrected frame; hits['t'] does not, so use differences)
    t0_ext = np.nan
    if 'nTriggers' in cl.dtype.names and int(cl['nTriggers']) > 0:
        trig = np.atleast_1d(cl['t0'])[:int(cl['nTriggers'])].astype(np.int64)
        rel = (trig - np.int64(cl['t_min'])) / 1000.0 + args.trig_offset_us
        cand = rel[rel <= args.trig_tol_us]
        if len(cand):
            t0_ext = float(cand.max())
            rec['t0_ext_rel_us'] = t0_ext
            rec['first_minus_ext_us'] = float(t_first - t0_ext)

    if args.t0 == 'first_hit':
        if not (args.span_us[0] <= rec['span_us'] <= args.span_us[1]):
            rec['status'] = TRACK_STATUS.index('span_window')
            return rec, []
        t0 = t_first
    else:
        if not np.isfinite(t0_ext):
            rec['status'] = TRACK_STATUS.index('no_ext_trig')
            return rec, []
        t0 = t0_ext
        if t_first - t0 > args.anode_window_us:
            rec['status'] = TRACK_STATUS.index('not_at_anode')
            return rec, []
        if t_in.max() - t0 > 1.1 * gc.DRIFT_LENGTH_MM / v:
            rec['status'] = TRACK_STATUS.index('bad_t0')
            return rec, []
    rec['t0_rel_us'] = float(t0)
    td = t_us - t0                                        # drift time per hit [us]
    c = c.copy()
    c[2] -= v * t0                                        # line in drift-z (z = 0 at the anode)
    if u[2] > 1e-6:
        s0 = -c[2] / u[2]
        rec['x0'], rec['y0'] = c[0] + s0 * u[0], c[1] + s0 * u[1]

    W = args.anode_window_us
    zw = v * W
    a = inl & (td <= W) & (td >= -args.trig_tol_us)
    if not a.any():
        rec['status'] = TRACK_STATUS.index('no_anode_pixels')
        return rec, []
    q_use = qc * np.exp(td / args.lifetime_us) if args.lifetime_us else qc
    ukey, first_idx, inv = np.unique(key[a], return_index=True, return_inverse=True)
    px, py = x[a][first_idx], y[a][first_idx]
    rec['n_anode_pix'] = len(ukey)
    if args.charge == 'pixel':
        hsel = inl & np.isin(key, ukey)                   # every inlier hit on an anode pixel
        hinv = np.searchsorted(ukey, key[hsel])
        z_hi_clip = np.inf
    else:
        hsel = a
        hinv = inv
        z_hi_clip = zw
    Q = np.bincount(hinv, weights=q_use[hsel], minlength=len(ukey))
    nh = np.bincount(hinv, minlength=len(ukey))
    psat = np.bincount(hinv, weights=sat[hsel].astype(float), minlength=len(ukey)) > 0
    pmis = np.bincount(hinv, weights=pmiss[hsel].astype(float), minlength=len(ukey)) > 0
    tdmax = np.full(len(ukey), -np.inf)
    np.maximum.at(tdmax, hinv, td[hsel])

    half = 0.5 * args.pitch
    s_lo, s_hi = box_interval(c, u, px - half, px + half, py - half, py + half, 0.0, z_hi_clip)
    chord = np.clip(s_hi - s_lo, 0.0, None)
    z_end = np.where(chord > 0, c[2] + np.maximum(s_lo, s_hi) * u[2], np.nan)
    if args.dx == 'chord':
        dxv = chord
    else:
        sxy = abs(u[0]) + abs(u[1])
        zcap = zw if args.charge == 'window' else args.max_pixel_z_mm
        dxv = np.full(len(ukey), min(args.pitch / sxy if sxy > 1e-9 else np.inf,
                                     zcap / u[2] if u[2] > 1e-9 else np.inf))
    eligible = dxv >= args.min_chord_mm
    if args.charge == 'pixel':                            # stay near the anode
        eligible &= np.nan_to_num(z_end, nan=np.inf) <= args.max_pixel_z_mm

    # anode segment (clipped to the tile) for d_perp, and the track-level sum
    t_lo, t_hi = box_interval(c, u, -gc.TILE_HALF_MM, gc.TILE_HALF_MM,
                              -gc.TILE_HALF_MM, gc.TILE_HALF_MM, 0.0, zw)
    t_lo, t_hi = float(t_lo), float(t_hi)
    if t_hi > t_lo:
        A, B = c + t_lo * u, c + t_hi * u
        d_perp = point_segment_dist_2d(px, py, A[0], A[1], B[0], B[1])
    else:
        d_perp = np.full(len(ukey), np.nan)
    if args.charge == 'pixel':
        L = dxv[eligible].sum()
        Qsum = Q[eligible].sum()
    else:
        L = max(t_hi - t_lo, 0.0)
        Qsum = Q.sum()
    if L > 0:
        rec['anode_len_mm'] = L
        rec['track_sum_dqdx'] = Qsum / L
        rec['track_sum_ratio'] = rec['track_sum_dqdx'] / expected_fn(L)

    # which anode pixel is the start hit / the earlier MST endpoint / the max-Q pixel
    start_j = np.flatnonzero(ukey == key[i_first])
    mst_j = np.array([], dtype=int)
    if have_mst:
        tmin_us = t_ns.min() / 1000.0
        ends = [(cl['Start_x'], cl['Start_y'], cl['Start_z'] - tmin_us),
                (cl['End_x'], cl['End_y'], cl['End_z'] - tmin_us)]
        ex, ey, _ = min(ends, key=lambda e: e[2])
        mst_j = np.flatnonzero((np.abs(px - ex) < 0.5) & (np.abs(py - ey) < 0.5))
    maxq_j = int(np.argmax(Q))

    sel = {}
    if 'all' in args.methods:
        sel['all'] = np.flatnonzero(eligible)
    if 'max_q' in args.methods:
        sel['max_q'] = np.array([maxq_j])
    if 'center' in args.methods:
        idx = np.asarray(select_center_pixels(d_perp, dxv, Q, args.pitch, args.center_k,
                                              args.center_dmax_mm))
        sel['center'] = np.flatnonzero(idx) if idx.dtype == bool else idx.astype(int)
    if 'start_hit' in args.methods:
        sel['start_hit'] = start_j
    if 'mst_end' in args.methods and have_mst:
        sel['mst_end'] = mst_j

    if diag is not None:                                   # electronics-response diagnostics
        ks, ts = key[inl], t_us[inl]
        o = np.lexsort((ts, ks))
        same = ks[o][1:] == ks[o][:-1]
        diag['dt'] += np.histogram(np.diff(ts[o])[same], bins=DT_BINS)[0]
        diag['qhit'] += np.histogram(qc[inl], bins=QHIT_BINS)[0]

    flags = (psat * FLAG_SATURATED) | (pmis * FLAG_PED_MISSING)
    flags = flags.astype(np.uint8)
    flags[start_j] |= FLAG_START_HIT
    flags[mst_j] |= FLAG_MST_END
    flags[maxq_j] |= FLAG_MAX_Q
    chip, chan = gc.split_key(ukey)
    exp_ke = expected_fn(dxv)
    meas = []
    for m, idx in sel.items():
        for j in np.unique(idx):
            if not eligible[j]:
                continue
            dqdx = Q[j] / dxv[j]
            meas.append((METHODS.index(m), chip[j], chan[j], px[j], py[j], Q[j], dxv[j], chord[j],
                         dqdx, exp_ke[j], dqdx / exp_ke[j], d_perp[j], u[2], nh[j], tdmax[j],
                         z_end[j], flags[j]))
    return rec, meas


# ---------------------------------------------------------------------------
# Summaries and plots
# ---------------------------------------------------------------------------
def pixel_summary(meas, method):
    """Per-pixel table for one method (saturated measurements excluded)."""
    m = meas[(meas['method'] == METHODS.index(method)) & ((meas['flags'] & FLAG_SATURATED) == 0)]
    if len(m) == 0:
        return None, None
    r = m['ratio'].astype(float)
    mpv, mpv_err, _ = gc.peak_mpv(r, n_boot=200)
    med_pool = np.median(r)
    kappa = mpv / med_pool if np.isfinite(mpv) else 1.0
    width = gc.robust_rel_width(r)
    key = gc.pixel_key(m['chip'], m['channel'])
    order = np.argsort(key, kind='stable')
    key, m, r = key[order], m[order], r[order]
    starts = np.r_[0, np.flatnonzero(np.diff(key)) + 1]
    ends = np.r_[starts[1:], len(key)]
    rows = []
    for s, e in zip(starts, ends):
        n = e - s
        med = float(np.median(r[s:e]))
        err = med * width * 1.2533 / np.sqrt(n)        # pooled single-measurement width
        g = med * kappa
        rows.append((int(m['chip'][s]), int(m['channel'][s]), float(m['x'][s]), float(m['y'][s]), n,
                     med, err, g, err * kappa, 1000.0 / g if g > 0 else np.nan,
                     float(np.mean(m['dx_mm'][s:e])),
                     float(np.mean((m['flags'][s:e] & FLAG_PED_MISSING) > 0))))
    pooled = dict(method=method, n_meas=len(m), mpv=mpv, mpv_err=mpv_err, median=med_pool,
                  kappa=kappa, rel_width=width, n_pix=len(rows),
                  n_pix5=sum(1 for row in rows if row[4] >= 5),
                  n_pix10=sum(1 for row in rows if row[4] >= 10))
    return rows, pooled


def write_pixel_csv(path, rows):
    with open(path, 'w', newline='') as f:
        wr = csv.writer(f)
        wr.writerow(['chip_id', 'channel_id', 'x_mm', 'y_mm', 'n', 'median_ratio_mV_per_ke',
                     'median_err', 'gain_mV_per_ke', 'gain_err', 'e_per_mV', 'mean_dx_mm',
                     'frac_ped_missing'])
        for r in rows:
            wr.writerow([r[0], r[1], f'{r[2]:.3f}', f'{r[3]:.3f}', r[4], f'{r[5]:.5g}', f'{r[6]:.3g}',
                         f'{r[7]:.5g}', f'{r[8]:.3g}', f'{r[9]:.5g}', f'{r[10]:.3f}', f'{r[11]:.2f}'])


def _binned_median(xv, yv, bins):
    idx = np.digitize(xv, bins) - 1
    cen = 0.5 * (bins[1:] + bins[:-1])
    med = np.array([np.median(yv[idx == i]) if (idx == i).sum() >= 10 else np.nan
                    for i in range(len(cen))])
    return cen, med


def charge_linearity(meas, method):
    """Fit median pixel charge vs dx: Q = slope*dx + intercept (proportional -> intercept ~ 0)."""
    m = meas[(meas['method'] == METHODS.index(method)) & ((meas['flags'] & FLAG_SATURATED) == 0)]
    if len(m) < 50:
        return None
    bins = np.linspace(2.5, 8.0, 12)        # above the threshold-dominated short chords
    dx = m['dx_mm'].astype(float)
    c, med = _binned_median(dx, m['q_mv'].astype(float), bins)
    n = np.histogram(dx, bins=bins)[0]
    ok = np.isfinite(med)
    if ok.sum() < 3:
        return None
    slope, icpt = np.polyfit(c[ok], med[ok], 1, w=np.sqrt(n[ok]))
    return dict(method=method, slope=float(slope), intercept=float(icpt))


def make_plots(prefix, tracks, meas, pooled, pixel_rows, args, diag=None, lin=None):
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt

    present = [p['method'] for p in pooled]
    unsat = (meas['flags'] & FLAG_SATURATED) == 0
    ok_tr = tracks['status'] == 0
    lo, hi = np.nanpercentile(meas['ratio'][unsat], [0.5, 99]) if unsat.any() else (0, 10)
    bins = np.linspace(max(lo, 0), hi, 70)

    # 1) pooled ratio per method
    n_pan = len(present) + 2
    ncol = 3
    nrow = int(np.ceil(n_pan / ncol))
    fig, axs = plt.subplots(nrow, ncol, figsize=(5 * ncol, 3.8 * nrow))
    axs = np.atleast_1d(axs).ravel()
    for a, p in zip(axs, pooled):
        r = meas['ratio'][unsat & (meas['method'] == METHODS.index(p['method']))]
        a.hist(r, bins=bins, histtype='stepfilled', alpha=0.6)
        a.axvline(p['mpv'], color='r', lw=1.2)
        a.set_title(f"{p['method']}: N={p['n_meas']}, pixels={p['n_pix']} (≥5: {p['n_pix5']})",
                    fontsize=9)
        a.text(0.97, 0.95, f"MPV {p['mpv']:.3f}±{p['mpv_err']:.3f} mV/ke-\n"
                           f"= {1000 / p['mpv']:.0f} e-/mV\nwidth {100 * p['rel_width']:.0f} %",
               transform=a.transAxes, ha='right', va='top', fontsize=8)
        a.set_xlabel('dQ/dx / expected MIP  [mV/ke-]')
    a = axs[len(pooled)]
    ts = tracks['track_sum_ratio'][ok_tr]
    ts = ts[np.isfinite(ts)]
    a.hist(ts, bins=bins, histtype='stepfilled', alpha=0.6, color='tab:gray')
    mpv_t = gc.peak_mpv(ts)[0]
    a.axvline(mpv_t, color='r', lw=1.2)
    a.set_title(f'track_sum (all anode charge / anode length): N={len(ts)}', fontsize=9)
    a.text(0.97, 0.95, f'MPV {mpv_t:.3f} mV/ke-', transform=a.transAxes, ha='right', va='top',
           fontsize=8)
    a.set_xlabel('dQ/dx / expected MIP  [mV/ke-]')
    a = axs[len(pooled) + 1]
    for p in pooled:
        r = meas['ratio'][unsat & (meas['method'] == METHODS.index(p['method']))]
        a.hist(r, bins=bins, histtype='step', density=True, lw=1.3, label=p['method'])
    a.hist(ts, bins=bins, histtype='step', density=True, lw=1.3, color='k', ls='--',
           label='track_sum')
    a.legend(fontsize=8)
    a.set_title('normalised overlay', fontsize=9)
    a.set_xlabel('dQ/dx / expected MIP  [mV/ke-]')
    for a in axs[n_pan:]:
        a.axis('off')
    fig.tight_layout()
    fig.savefig(f'{prefix}_methods.png', dpi=120)
    plt.close(fig)

    # 2) diagnostics
    fig, axs = plt.subplots(3, 3, figsize=(16, 13))
    sp = tracks['span_us'][np.isfinite(tracks['span_us'])]
    axs[0, 0].hist(sp, bins=np.arange(0, 400, 4), histtype='step', label='all fitted tracks')
    axs[0, 0].hist(tracks['span_us'][ok_tr], bins=np.arange(0, 400, 4), histtype='stepfilled',
                   alpha=0.5, label='accepted')
    if args.t0 == 'first_hit':
        for v_ in args.span_us:
            axs[0, 0].axvline(v_, color='r', ls='--', lw=1)
    axs[0, 0].set_xlabel('inlier time span [µs]')
    axs[0, 0].legend(fontsize=8)
    axs[0, 0].set_title(f'full drift = {gc.DRIFT_LENGTH_MM / args.v_drift:.1f} µs at '
                        f'v = {args.v_drift} mm/µs', fontsize=9)
    d = tracks['first_minus_ext_us'][np.isfinite(tracks['first_minus_ext_us'])]
    axs[0, 1].hist(np.clip(d, -5, 40), bins=np.arange(-5, 40.5, 0.5), histtype='stepfilled', alpha=0.6)
    axs[0, 1].set_xlabel('earliest inlier hit - external trigger t0 [µs]  (clipped)')
    axs[0, 1].set_title(f't0 cross-check: {len(d)} tracks with a trigger, '
                        f'median {np.median(d) if len(d) else np.nan:.2f} µs', fontsize=9)
    panels = [('uz', np.linspace(0, 1, 11), 'track |cos θ_drift| (u_z)', axs[0, 2]),
              ('dx_mm', np.linspace(0, 12, 13), 'dx [mm]', axs[1, 0]),
              ('d_perp_mm', np.linspace(0, 6, 13), 'd_perp [mm]', axs[1, 1]),
              ('n_hits', np.arange(0.5, 8.5, 1), 'hits on the pixel', axs[1, 2])]
    for field, b, lab, a in panels:
        for p in pooled:
            mm = unsat & (meas['method'] == METHODS.index(p['method']))
            cen, med = _binned_median(meas[field][mm].astype(float), meas['ratio'][mm], b)
            a.plot(cen, med, 'o-', ms=3, label=p['method'])
        a.set_xlabel(lab)
        a.set_ylabel('median ratio [mV/ke-]')
        a.legend(fontsize=7)
    # electronics-response row: is pixel charge proportional to path length, and why not
    a = axs[2, 0]
    for p in pooled:
        mm = unsat & (meas['method'] == METHODS.index(p['method']))
        cen, med = _binned_median(meas['dx_mm'][mm].astype(float), meas['q_mv'][mm].astype(float),
                                  np.linspace(0, 12, 13))
        a.plot(cen, med, 'o-', ms=3, label=p['method'])
    if lin:
        xx = np.linspace(0, 12, 2)
        a.plot(xx, lin['slope'] * xx + lin['intercept'], 'k--', lw=1,
               label=f"fit ({lin['method']}): {lin['slope']:.1f}·dx + {lin['intercept']:.0f} mV")
    a.set_xlim(0, 12)
    a.set_ylim(bottom=0)
    a.set_xlabel('dx [mm]')
    a.set_ylabel('median pixel charge [mV]')
    a.set_title('charge vs path length (proportional = line through 0)', fontsize=9)
    a.legend(fontsize=7)
    if diag is not None:
        a = axs[2, 1]
        a.step(DT_BINS[:-1], diag['dt'], where='post')
        if diag['dt'].sum():
            mode = DT_BINS[np.argmax(diag['dt'])] + 0.1
            a.axvline(mode, color='r', ls=':', lw=1)
            a.set_title(f'same-pixel retrigger interval: peak at {mode:.1f} µs '
                        f'(channel dead time)', fontsize=9)
        a.set_xlabel('time between consecutive hits on one pixel [µs]')
        a.set_yscale('log')
        a = axs[2, 2]
        a.step(QHIT_BINS[:-1], diag['qhit'], where='post')
        a.set_xlabel('charge per hit, pedestal-subtracted [mV]')
        sec = a.secondary_xaxis('top', functions=(lambda v: v / gc.ADC_LSB_MV,
                                                  lambda v: v * gc.ADC_LSB_MV))
        sec.set_xlabel('[ADC counts]', fontsize=8)
        a.set_title('per-hit charge on accepted tracks', fontsize=9)
    fig.suptitle('Look for trends: an unbiased method is flat in the ratio panels; '
                 'bottom row = LArPix response', fontsize=10)
    fig.tight_layout()
    fig.savefig(f'{prefix}_diagnostics.png', dpi=110)
    plt.close(fig)

    # 3) per-method maps
    for p in pooled:
        rows = pixel_rows[p['method']]
        x = np.array([r[2] for r in rows])
        y = np.array([r[3] for r in rows])
        n = np.array([r[4] for r in rows], dtype=float)
        g = np.array([r[7] for r in rows])
        fig, axs = plt.subplots(1, 2, figsize=(13, 5.5))
        gc.plot_tile_map(axs[0], x, y, n, 'measurements per pixel', vmin=0,
                         vmax=max(np.percentile(n, 99), 1))
        axs[0].set_title(f"{p['method']}: {len(rows)} pixels with ≥1 measurement")
        gm = np.where(n >= args.map_min_n, g, np.nan)
        gc.plot_tile_map(axs[1], x, y, gm, 'gain [mV/ke-]', vmin=0.7 * p['mpv'], vmax=1.3 * p['mpv'],
                         cmap='coolwarm')
        axs[1].set_title(f"per-pixel gain (pixels with N ≥ {args.map_min_n})")
        fig.tight_layout()
        fig.savefig(f"{prefix}_maps_{p['method']}.png", dpi=110)
        plt.close(fig)
    print(f'wrote {prefix}_methods.png, {prefix}_diagnostics.png, {prefix}_maps_<method>.png')


def plot_dqdx_hists(prefix, tracks, meas, pooled, args):
    """dQ/dx [mV/mm] histograms, saturated measurements excluded:

    <prefix>_dqdx.png        all pixels pooled, one panel per method (+ track_sum)
    <prefix>_pixel_dqdx.pdf  one histogram per pixel with data (--pixel_hist_method), one page
                             per chip, each cell placed where its pixel sits on the tile
    """
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    from matplotlib.backends.backend_pdf import PdfPages
    from matplotlib.ticker import MaxNLocator

    unsat = (meas['flags'] & FLAG_SATURATED) == 0
    present = [p['method'] for p in pooled]
    ok_tr = tracks['status'] == 0
    ts = tracks['track_sum_dqdx'][ok_tr].astype(float)
    series = [(m, meas['dqdx_mv_mm'][unsat & (meas['method'] == METHODS.index(m))].astype(float))
              for m in present] + [('track_sum', ts[np.isfinite(ts)])]
    v_all = np.concatenate([v for _, v in series])
    bins = np.linspace(0.0, max(np.nanpercentile(v_all, 99), 1.0) if len(v_all) else 50.0, 70)

    # 1) all pixels pooled, per method
    n_pan = len(series) + 1
    ncol = 3
    nrow = int(np.ceil(n_pan / ncol))
    fig, axs = plt.subplots(nrow, ncol, figsize=(5 * ncol, 3.8 * nrow))
    axs = np.atleast_1d(axs).ravel()
    for a, (name, v) in zip(axs, series):
        is_ts = name == 'track_sum'
        a.hist(v, bins=bins, histtype='stepfilled', alpha=0.6, color='tab:gray' if is_ts else None)
        txt = f'median {np.median(v):.1f} mV/mm' if len(v) else 'no entries'
        mpv, err, _ = gc.peak_mpv(v, n_boot=200)
        if np.isfinite(mpv):
            a.axvline(mpv, color='r', lw=1.2)
            txt = f'MPV {mpv:.1f}±{err:.1f} mV/mm\n' + txt
        a.text(0.97, 0.95, txt, transform=a.transAxes, ha='right', va='top', fontsize=8)
        a.set_title(f'{name}: N={len(v)}' + (' (per track: anode charge / anode length)'
                                              if is_ts else ''), fontsize=9)
        a.set_xlabel('dQ/dx  [mV/mm]')
    a = axs[len(series)]
    for name, v in series:
        if len(v):
            style = dict(color='k', ls='--') if name == 'track_sum' else {}
            a.hist(v, bins=bins, histtype='step', density=True, lw=1.3, label=name, **style)
    a.legend(fontsize=8)
    a.set_title('normalised overlay', fontsize=9)
    a.set_xlabel('dQ/dx  [mV/mm]')
    for a in axs[n_pan:]:
        a.axis('off')
    fig.suptitle('dQ/dx over all pixels (pedestal-subtracted pixel charge / path length; '
                 'saturated measurements excluded)', fontsize=10)
    fig.tight_layout()
    fig.savefig(f'{prefix}_dqdx.png', dpi=120)
    plt.close(fig)
    if args.no_pixel_hists:
        print(f'wrote {prefix}_dqdx.png')
        return

    # 2) one histogram per pixel with data, one page per chip
    method = args.pixel_hist_method
    if method not in present:
        print(f'per-pixel dQ/dx: no {method} measurements, using {present[0]} instead')
        method = present[0]
    m = meas[unsat & (meas['method'] == METHODS.index(method))]
    key = gc.pixel_key(m['chip'], m['channel'])
    order = np.argsort(key, kind='stable')
    key, v = key[order], m['dqdx_mv_mm'][order].astype(float)
    ukey, first = np.unique(key, return_index=True)
    per_pix = dict(zip(ukey.tolist(), np.split(v, first[1:])))
    pbins = np.linspace(0.0, max(np.percentile(v, 99) * 1.1, 1.0), 26)
    nb = len(pbins) - 1

    def counts(vals):                                    # out-of-range values go to the edge bins
        return np.histogram(np.clip(vals, pbins[0], pbins[-1]), pbins)[0]

    ref = counts(v) / len(v)                             # pooled shape, per entry
    pool_med = float(np.median(v))

    layout = gc.load_layout()
    lchip = layout.keys // 64
    pages = []                                           # (chip, keys, row, col) per chip with data
    for chip in np.unique(ukey // 64):
        sel = lchip == chip
        if not sel.any():
            print(f'per-pixel dQ/dx: chip {chip} is not in the layout, skipped')
            continue
        # positions in half-pitch units: pixel centres sit on half-integer multiples of the
        # pitch, where np.round (round half to even) would merge neighbouring rows
        ix = np.round(2 * layout.x[sel] / args.pitch).astype(int)
        iy = np.round(2 * layout.y[sel] / args.pitch).astype(int)
        ux, uy = np.unique(ix), np.unique(iy)
        rows, cols = len(uy) - 1 - np.searchsorted(uy, iy), np.searchsorted(ux, ix)
        if len(set(zip(rows.tolist(), cols.tolist()))) < len(rows):
            print(f'WARNING per-pixel dQ/dx: pixels of chip {chip} share a cell in the page grid')
        pages.append((int(chip), layout.keys[sel], rows, cols))
    if not pages:
        print(f'wrote {prefix}_dqdx.png')
        return
    nr = max(int(p[2].max()) + 1 for p in pages)
    nc = max(int(p[3].max()) + 1 for p in pages)

    # Drawing ~100 pages of 49 axes from scratch is slow, so build one page and refill it.
    fig, axs = plt.subplots(nr, nc, figsize=(1.9 * nc, 1.5 * nr + 0.8), sharex=True, squeeze=False)
    art = {}
    for ax in axs.ravel():
        r_ = ax.stairs(np.zeros(nb), pbins, color='0.55', lw=0.8)
        h_ = ax.stairs(np.zeros(nb), pbins, fill=True, color='tab:blue', alpha=0.75)
        ax.axvline(pool_med, color='0.55', ls=':', lw=0.8)
        m_ = ax.axvline(pool_med, color='r', lw=0.9)
        ax.set_title(' ', fontsize=7, pad=2)
        ax.tick_params(labelsize=6, length=2, pad=1)
        ax.yaxis.set_major_locator(MaxNLocator(nbins=3, integer=True))
        art[ax] = (r_, h_, m_)
    axs[0, 0].set_xlim(pbins[0], pbins[-1])
    for ax in axs[-1]:
        ax.set_xlabel('dQ/dx [mV/mm]', fontsize=7)
    sup = fig.suptitle(' ', fontsize=10)
    fig.text(0.5, 0.004, "blue: this pixel; grey: all pixels pooled, scaled to this pixel's N; "
             "red: pixel median; dotted: pooled median. Cells sit where the pixels sit on the tile.",
             ha='center', va='bottom', fontsize=7)
    fig.tight_layout(rect=(0, 0.015, 1, 0.97))

    n_per = np.array([len(x) for x in per_pix.values()])
    with PdfPages(f'{prefix}_pixel_dqdx.pdf') as pdf:
        f0, a0 = plt.subplots(figsize=(8.5, 5))
        a0.hist(np.clip(v, pbins[0], pbins[-1]), bins=pbins, histtype='stepfilled', alpha=0.6)
        a0.axvline(pool_med, color='0.4', ls=':', label=f'median {pool_med:.1f} mV/mm')
        a0.legend(fontsize=9)
        a0.set_xlabel('dQ/dx  [mV/mm]')
        a0.set_title(f'{method}: {len(v)} measurements on {len(ukey)} pixels, {len(pages)} chips '
                     f'(measurements per pixel: median {np.median(n_per):.0f}, max {n_per.max()})',
                     fontsize=10)
        a0.text(0.97, 0.75, 'All pixels pooled: this is the grey reference\n'
                'shape in every cell on the following pages,\none page per chip.\n'
                'Values beyond the range sit in the edge bins.',
                transform=a0.transAxes, ha='right', va='top', fontsize=9)
        f0.tight_layout()
        pdf.savefig(f0)
        plt.close(f0)
        for chip, keys, rows, cols in pages:
            used = np.zeros((nr, nc), dtype=bool)
            n_data = 0
            for k, row, col in zip(keys.tolist(), rows, cols):
                ax = axs[row, col]
                used[row, col] = True
                r_, h_, m_ = art[ax]
                vals = per_pix.get(k)
                ax.set_visible(True)
                if vals is None:
                    h_.set_data(np.zeros(nb))
                    r_.set_data(np.zeros(nb))
                    m_.set_visible(False)
                    ax.set_title(f'ch {k % 64}: no data', fontsize=7, pad=2, color='0.5')
                    ax.set_facecolor('0.94')
                    ax.set_ylim(0, 1)
                    continue
                n_data += 1
                c = counts(vals)
                med = float(np.median(vals))
                h_.set_data(c)
                r_.set_data(ref * len(vals))
                m_.set_xdata([med, med])
                m_.set_visible(True)
                ax.set_title(f'ch {k % 64}: N={len(vals)}, med {med:.0f}', fontsize=7, pad=2,
                             color='k')
                ax.set_facecolor('white')
                ax.set_ylim(0, max(c.max(), (ref * len(vals)).max()) * 1.25)
            for ax in axs[~used]:
                ax.set_visible(False)
            sup.set_text(f'chip {chip}: dQ/dx per pixel ({method}), {n_data} of {len(keys)} '
                         f'pixels have data')
            pdf.savefig(fig)
    plt.close(fig)
    print(f'wrote {prefix}_dqdx.png and {prefix}_pixel_dqdx.pdf ({len(ukey)} pixels with data '
          f'on {len(pages)} chip pages, method {method})')


# ---------------------------------------------------------------------------
def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('inputs', nargs='+',
                    help='CATS output file(s), pooled into one analysis. Wildcards are allowed (quote '
                         'them to let the script expand them); files that are not CATS outputs, '
                         'or not HDF5 at all, are skipped with a message')
    ap.add_argument('-o', '--out_prefix', default='anode_gain')
    ap.add_argument('--pedestal', help='per-pixel pedestals: ndlar *_evd_ped.json or pedestal_qc .h5 '
                                       '(strongly recommended)')
    ap.add_argument('--no_ped_json_fix', action='store_true',
                    help='do not remove the +0.5 ADC offset of ndlar pedestal JSONs')
    ap.add_argument('--t0', choices=('first_hit', 'ext_trig'), default='first_hit')
    ap.add_argument('--span_us', type=float, nargs=2, default=None, metavar=('LO', 'HI'),
                    help='first_hit: accepted inlier time span (default 0.98-1.06 x full drift)')
    ap.add_argument('--anode_window_us', type=float, default=None,
                    help='drift-time window that counts as "at the anode" (default 3 µs ~ one pitch '
                         'of drift for first_hit; 5 µs for ext_trig, since the first hit lags the '
                         'light trigger by the 0-5 µs it takes to reach threshold)')
    ap.add_argument('--trig_tol_us', type=float, default=0.5,
                    help='tolerance for hits/triggers slightly before t0 (default %(default)s)')
    ap.add_argument('--trig_offset_us', type=float, default=0.0,
                    help='ext_trig: added to the light-trigger time to align it with the charge clock. '
                         'Run-dependent latency: read it off the t0 cross-check panel on AC tracks '
                         '(Oct 2025 AC data: first hit ~0.4 µs BEFORE the trigger -> about -0.5)')
    ap.add_argument('--methods', default=','.join(METHODS),
                    help='comma-separated subset of ' + ','.join(METHODS))
    ap.add_argument('--charge', choices=('pixel', 'window'), default='pixel',
                    help='pixel: all hits of an anode pixel + its full chord (default); '
                         'window: only hits within --anode_window_us + chord clipped to it')
    ap.add_argument('--max_pixel_z_mm', type=float, default=15.0,
                    help='charge=pixel: drop pixels whose chord reaches deeper than this '
                         '(default %(default)s mm ~ 10 µs of drift)')
    ap.add_argument('--dx', choices=('chord', 'pitch'), default='chord')
    ap.add_argument('--min_chord_mm', type=float, default=3.0,
                    help='drop pixels with a shorter dx (default %(default)s mm): a pixel only fires '
                         'once it collects ~a threshold of charge (~50 mV here), so short chords '
                         'that do fire carry inflated dQ/dx')
    ap.add_argument('--center_k', type=int, default=1, help='max pixels for the center method')
    ap.add_argument('--center_dmax_mm', type=float, default=2.2,
                    help='max d_perp for the center method (default ~ half a pitch)')
    ap.add_argument('--lifetime_us', type=float, default=None,
                    help='optional electron lifetime for a per-hit exp(t_drift/tau) correction')
    ap.add_argument('--min_hits', type=int, default=20)
    ap.add_argument('--fit_resid_mm', type=float, default=8.0)
    ap.add_argument('--max_rms_mm', type=float, default=5.0)
    ap.add_argument('--min_inlier_frac', type=float, default=0.75)
    ap.add_argument('--v_drift', type=float, default=gc.V_DRIFT_MM_US, help='mm/µs')
    ap.add_argument('--pitch', type=float, default=gc.PITCH_MM)
    ap.add_argument('--efield', type=float, default=475.5, help='V/cm, for recombination')
    ap.add_argument('--muon_p_gev', type=float, default=4.0)
    ap.add_argument('--expected_ke_per_mm', type=float, default=None,
                    help='override the expected MIP dQ/dx with a constant')
    ap.add_argument('--map_min_n', type=int, default=3)
    ap.add_argument('--pixel_hist_method', choices=METHODS, default='all',
                    help='method whose measurements fill the per-pixel dQ/dx histograms (default '
                         '%(default)s: every anode pixel, which includes every other method\'s picks)')
    ap.add_argument('--no_pixel_hists', action='store_true',
                    help='skip <prefix>_pixel_dqdx.pdf (one page per chip)')
    ap.add_argument('--max_tracks', type=int, default=None)
    ap.add_argument('--no_plots', action='store_true')
    args = ap.parse_args(argv)

    args.methods = [m.strip() for m in args.methods.split(',') if m.strip()]
    bad = [m for m in args.methods if m not in METHODS]
    if bad:
        ap.error(f'unknown method(s) {bad}; choose from {METHODS}')
    if args.span_us is None:
        tf = gc.DRIFT_LENGTH_MM / args.v_drift
        args.span_us = [0.98 * tf, 1.06 * tf]
    if args.anode_window_us is None:
        args.anode_window_us = 3.0 if args.t0 == 'first_hit' else 5.0
    if args.expected_ke_per_mm:
        expected_fn = lambda dx: np.full(np.shape(dx), args.expected_ke_per_mm, dtype=float)  # noqa: E731
    else:
        expected_fn = lambda dx: gc.expected_mip_dqdx(dx, args.efield, args.muon_p_gev)  # noqa: E731

    paths = sorted({p for pat in args.inputs for p in (glob.glob(pat) or [pat])})
    peds = gc.load_pedestals(args.pedestal, not args.no_ped_json_fix) if args.pedestal else None
    if peds:
        print(f'pedestals: {peds.source}, {len(peds)} pixels, median {peds.median_mv:.1f} mV')
    else:
        print('WARNING: no --pedestal given: using the clustering\'s flat 580 mV pedestal. Pixel-to-'
              'pixel pedestal spread (~+-4 ADC) will show up as fake gain variation.')

    track_rows, meas_rows = [], []
    flat_files, skipped = [], []                           # flat_files lines up with paths
    n_done = 0
    diag = dict(dt=np.zeros(len(DT_BINS) - 1), qhit=np.zeros(len(QHIT_BINS) - 1))
    for fi, path in enumerate(paths):
        if os.path.isdir(path):
            clusters, reason = None, 'is a folder'
        elif not os.path.exists(path):
            clusters, reason = None, 'no such file'
        else:
            try:
                clusters, hits, slices = load_cats_file(path)
                reason = 'no clusters/hits datasets (not a CATS output)'
            except OSError as e:                           # not HDF5, or unreadable
                msg = (str(e).splitlines() or [type(e).__name__])[0]
                clusters, reason = None, ('not an HDF5 file' if 'signature not found' in msg
                                          else f'cannot be opened: {msg[:120]}')
        if clusters is None:
            print(f'{path}: {reason}, skipped')
            skipped.append([path, reason])
            flat_files.append(None)
            continue
        have_mst = all(f in clusters.dtype.names for f in ('Start_x', 'Start_z', 'End_x', 'End_z'))
        adc, flat = gc.recover_adc(hits['q'])
        flat_files.append(bool(flat))
        chip, chan = gc.decode_uid(hits['unique_id'])
        key = gc.pixel_key(chip, chan)
        if flat:
            if peds:
                ped_mv, pmiss = peds.lookup(key)
            else:
                ped_mv, pmiss = np.full(len(hits), gc.FLAT_PED_MV), np.zeros(len(hits), bool)
            qc = gc.adc_to_mv(adc) - ped_mv
            sat = adc >= gc.ADC_MAX
        else:
            if peds:
                print(f'WARNING: {os.path.basename(path)}: q is already per-pixel pedestal-subtracted; '
                      '--pedestal ignored for this file')
            qc = hits['q'].astype(float)
            sat = np.zeros(len(hits), bool)
            pmiss = np.zeros(len(hits), bool)
        n_ok0 = len(track_rows)
        for row, (s, e) in enumerate(slices):
            if args.max_tracks and n_done >= args.max_tracks:
                break
            n_done += 1
            rec, meas = process_track(hits['x'][s:e], hits['y'][s:e], hits['t'][s:e].astype(np.int64),
                                      qc[s:e], key[s:e], sat[s:e], pmiss[s:e], clusters[row], args,
                                      expected_fn, have_mst, diag)
            rec.update(file_idx=fi, cluster_row=row, cluster_id=int(clusters['id'][row]))
            ti = len(track_rows)
            track_rows.append(tuple(rec[n] for n in TRACK_DTYPE.names))
            meas_rows.extend((ti,) + mrow for mrow in meas)
        tr = np.array(track_rows[n_ok0:], dtype=TRACK_DTYPE)
        print(f'{os.path.basename(path)}: {len(tr)} clusters, {(tr["status"] == 0).sum()} accepted, '
              f'flat-pedestal q: {flat}, MST endpoints: {have_mst}')

    if len(skipped) == len(paths):
        raise SystemExit(f'ERROR: none of the {len(paths)} input(s) could be read as a CATS output file')
    tracks = np.array(track_rows, dtype=TRACK_DTYPE)
    meas = np.array(meas_rows, dtype=MEAS_DTYPE)
    print('\ntrack status:', ', '.join(f'{s}={(tracks["status"] == k).sum()}'
                                       for k, s in enumerate(TRACK_STATUS)))

    pooled, pixel_rows = [], {}
    print(f'\n{"method":10s} {"N":>6s} {"pixels":>6s} {"≥5":>5s} {"≥10":>5s} '
          f'{"MPV mV/ke-":>14s} {"e-/mV":>7s} {"width":>6s}')
    for m in args.methods:
        rows, p = pixel_summary(meas, m)
        if rows is None:
            print(f'{m:10s} no measurements')
            continue
        pooled.append(p)
        pixel_rows[m] = rows
        write_pixel_csv(f'{args.out_prefix}_pixels_{m}.csv', rows)
        print(f"{m:10s} {p['n_meas']:6d} {p['n_pix']:6d} {p['n_pix5']:5d} {p['n_pix10']:5d} "
              f"{p['mpv']:7.3f}±{p['mpv_err']:.3f} {1000 / p['mpv']:7.0f} {100 * p['rel_width']:5.0f}%")
    ok = tracks['status'] == 0
    ts = tracks['track_sum_ratio'][ok]
    mpv_t = gc.peak_mpv(ts[np.isfinite(ts)], n_boot=200)
    print(f'{"track_sum":10s} {np.isfinite(ts).sum():6d} {"":6s} {"":5s} {"":5s} '
          f'{mpv_t[0]:7.3f}±{mpv_t[1]:.3f} {1000 / mpv_t[0]:7.0f}')

    lin = None
    for ref in ('all',) + tuple(p['method'] for p in pooled):
        if ref in pixel_rows:
            lin = charge_linearity(meas, ref)
            if lin:
                break
    if lin:
        off_mm = lin['intercept'] / lin['slope'] if lin['slope'] > 0 else np.inf
        print(f"\npixel charge vs path length ({lin['method']}): Q ≈ {lin['slope']:.1f} mV/mm · dx "
              f"+ {lin['intercept']:.1f} mV  (intercept = {off_mm:.1f} mm of track)")
        if not (abs(off_mm) < 2.0):
            print('WARNING: pixel charge is far from proportional to path length, so dQ/dx depends on '
                  'dx and on the method. Treat the gains as an effective MIP response and see the '
                  'bottom row of the diagnostics plot.')
    if diag['dt'].sum():
        print(f"same-pixel retrigger interval peaks at {DT_BINS[np.argmax(diag['dt'])] + 0.1:.1f} µs")

    out = f'{args.out_prefix}_measurements.h5'
    settings = {k: v for k, v in vars(args).items()}
    with h5py.File(out, 'w') as f:
        f.create_dataset('tracks', data=tracks)
        f.create_dataset('measurements', data=meas)
        f.attrs['inputs'] = json.dumps(paths)
        f.attrs['settings'] = json.dumps(settings)
        f.attrs['methods'] = json.dumps(list(METHODS))
        f.attrs['track_status'] = json.dumps(list(TRACK_STATUS))
        f.attrs['flags'] = json.dumps(dict(saturated=FLAG_SATURATED, ped_missing=FLAG_PED_MISSING,
                                           start_hit=FLAG_START_HIT, mst_end=FLAG_MST_END,
                                           max_q=FLAG_MAX_Q))
        f.attrs['pedestal_source'] = peds.source if peds else 'flat 580 mV (clustering default)'
        f.attrs['flat_pedestal_inputs'] = json.dumps(flat_files)
        f.attrs['skipped_inputs'] = json.dumps(skipped)
        f.attrs['pooled'] = json.dumps(pooled, default=float)
        f.attrs['charge_linearity'] = json.dumps(lin or {})
        f.create_dataset('diag_retrigger_dt_hist', data=diag['dt'])
        f.create_dataset('diag_charge_per_hit_hist', data=diag['qhit'])
    print(f'wrote {out} and {args.out_prefix}_pixels_<method>.csv')
    if not args.no_plots and pooled:
        make_plots(args.out_prefix, tracks, meas, pooled, pixel_rows, args, diag, lin)
        plot_dqdx_hists(args.out_prefix, tracks, meas, pooled, args)


if __name__ == '__main__':
    main()
