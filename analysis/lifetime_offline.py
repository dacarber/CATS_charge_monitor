#!/usr/bin/env python3
"""Offline electron lifetime vs time + cluster dT histograms, over one or more runs.

A standalone companion to the GUI's lifetime page. It runs the same pipeline as
``lifetime_vs_tracks.py`` (parse -> DBSCAN cluster -> anode-cathode select ->
exponential fit, via ``quick_purity`` / ``purity_core``) on already-converted files,
so the tau points match what the GUI would produce for the same E-field and binning,
but it never touches the GUI's outputs and is gentle on a machine that is taking data:

  * input files are opened read-only with HDF5 file locking disabled;
  * files modified in the last ``--min_age`` seconds (still being written) are skipped;
  * results and the per-file cache go to ``--out_dir``, never to runs/*/lifetime/;
  * the process lowers its own CPU priority (nice +10).

The same clustering pass also records the drift-time span dT = t_max - t_min of
*every* cluster, so you also get dT histograms per time slice with the anode-cathode
(AC) crosser subset overlaid. Slices either follow the lifetime points
(``--dt_mode lifetime``), are fixed-width windows (``--dt_mode window``), or are
one per input file (``--dt_mode file``).

Inputs may be run directories (``runs/<descriptor>``, whose
``converted_self_trigger_data/`` is used), folders of .h5 files, single files, or
quoted globs -- any mix, so several runs can be pooled into one time series.

Examples
--------
    # one run, one point per 100 AC tracks, dT slices matching the points
    python3 analysis/lifetime_offline.py runs/Cold_cosmics_02_charge_light_112326 -E 465.5

    # two runs pooled, dT in 30-minute windows
    python3 analysis/lifetime_offline.py runs/RunA runs/RunB -E 435.6 \\
        --dt_mode window --dt_window 30 -o lifetime_AB
"""
import argparse
import csv
import glob
import hashlib
import json
import os
import re
import signal
import sys
import time
from datetime import datetime

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import purity_core as pc            # noqa: E402
import quick_purity as qp           # noqa: E402
import lifetime_vs_tracks as lvt    # noqa: E402

import track_skeleton as tsk        # noqa: E402
import hit_trains as ht             # noqa: E402
import lifetime_trend as ltr        # noqa: E402

CONVERTED_SUBDIR = "converted_self_trigger_data"
DEFAULT_MIN_PIXELS = 5
CACHE_VERSION = 5                  # 5: mean-based skeleton + bend angle

# Track classes. "ac": anode-cathode crosser (dT window, no t0 needed). "anode":
# light-trigger t0, first hit at the anode, ends before the cathode. "all": both.
CLASSES = ('ac', 'anode', 'all')
CLASS_CODE = {'ac': 0, 'anode': 1}
REASON = {0: 'ok', 1: 'pixels', 2: 'quality', 3: 'bend'}

DEFAULT_T0_WIN = (-2.0, 2.0)       # us: t_min - t0 for "first hit at the anode"
LOOSE_T0_WIN = (-10.0, 20.0)       # us: anode *candidates* kept in the cache (cuts later)
T0_HIST_WIN = (-100.0, 400.0)      # us: t_min - t0 recorded for every cluster
DEFAULT_TRIG_ROWS = 10000          # packets either side of a cluster to look for triggers
DEFAULT_ANODE_MIN_SPAN = 40.0      # us
LOOSE_ANODE_MIN_SPAN = 10.0        # us (cache superset)
DEFAULT_MAX_PIX_DIST = 13.0        # mm (~3 pixel pitches); 0 = no quality cut
DEFAULT_MIN_PER_BIN = 5            # drift bins with fewer tracks are left out of the fit
DEFAULT_MAX_BEND = 20.0            # deg: max direction change along the skeleton; 0 = off
FAR_MM = 13.0                      # fixed radius for n_far_pix / far_q_frac (cached)
MIN_FAR_PIX = 3                    # quality: >= this many pixels beyond FAR_MM ...
MAX_FAR_Q_FRAC = 0.05              # ... or more than this charge fraction -> reject
DEFAULT_EPS_MM = qp.SCAN_RADIUS    # DBSCAN eps (10 mm) ...
DEFAULT_MIN_SAMPLES = qp.DBSCAN_MIN_SAMPLES


# --------------------------------------------------------------------------- inputs
def resolve_inputs(inputs):
    """Expand run dirs / folders / files / globs -> [(run_label, run_dir, [files])]."""
    # expand globs first so a pattern can match run directories as well as files
    expanded = []
    for item in inputs:
        hits = sorted(glob.glob(item.rstrip("/")))
        dirs = [h for h in hits if os.path.isdir(h)]
        expanded.extend(dirs if dirs else [item])
    runs = []
    seen = set()
    for item in expanded:
        item = item.rstrip("/")
        hot_dir = None
        if os.path.isdir(item):
            sub = os.path.join(item, CONVERTED_SUBDIR)
            if os.path.isdir(sub):
                files = glob.glob(os.path.join(sub, "*.h5"))
                label, hot_dir = os.path.basename(item), item
            else:
                files = glob.glob(os.path.join(item, "*.h5"))
                label = os.path.basename(item)
                parent = os.path.dirname(os.path.abspath(item))
                if os.path.basename(os.path.abspath(item)) == CONVERTED_SUBDIR:
                    label, hot_dir = os.path.basename(parent), parent
        else:
            files = glob.glob(item) or ([item] if os.path.isfile(item) else [])
            parent = os.path.dirname(os.path.abspath(item))
            label = os.path.basename(parent) or item
            if label == CONVERTED_SUBDIR:            # .../runs/<run>/converted_.../*.h5
                hot_dir = os.path.dirname(parent)
                label = os.path.basename(hot_dir)
        files = sorted(os.path.abspath(f) for f in files if os.path.isfile(f))
        files = [f for f in files if f not in seen]       # same file via two inputs
        seen.update(files)
        if not files:
            print(f"[WARN] no .h5 files found for input: {item}")
            continue
        runs.append((label, hot_dir, files))
    return runs


def check_out_dir(out_dir):
    """Refuse to write into a GUI-owned runs/*/lifetime folder."""
    parts = os.path.abspath(out_dir).split(os.sep)
    for i in range(len(parts) - 2):
        if parts[i] == "runs" and parts[i + 2] == "lifetime":
            sys.exit(f"Refusing to write into the GUI's lifetime folder: {out_dir}")


def read_converted_hits(path, cmap_table, exclude_pixels=()):
    """(x, y, t, c, dropped) -- see read_file."""
    h = read_file(path, cmap_table, exclude_pixels)
    return h['x'], h['y'], h['t'], h['c'], h['dropped']


def read_file(path, cmap_table, exclude_pixels=()):
    """Hits + external triggers of one converted file, read-only/unlocked, vectorised.

    Hits: same selection as ``qp.parse_converted_hits`` (packet_type==0,
    valid_parity==1, mapped pixel, hot pixels dropped; t = timestamp ticks,
    c = dataword - pedestal), plus each hit's packet ``row`` in the file.
    Triggers: packet_type==7 (the light system's external trigger), their timestamp
    ticks and rows; ``pps`` = PPS period in ticks from the 'S' sync packets (the
    PACMAN clock resets every second), or None when PPS was off.
    """
    import h5py
    try:
        f = h5py.File(path, "r", locking=False)
    except TypeError:                                   # h5py < 3.5
        f = h5py.File(path, "r")
    with f:
        p = f["packets"]
        ptype = p["packet_type"][:]
        m = (ptype == 0) & (p["valid_parity"][:] == 1)
        rows = np.flatnonzero(m)
        chip = p["chip_id"][:][m].astype(np.int64)
        ch = p["channel_id"][:][m].astype(np.int64)
        ts_all = p["timestamp"][:]
        ts = ts_all[m].astype("f8")
        dw = p["dataword"][:][m].astype("f8")
        tm = ptype == 7
        trig_rows = np.flatnonzero(tm)
        trig_ts = ts_all[tm].astype("i8")
        sm = (ptype == 6) & (p["trigger_type"][:] == 83)
        pps = float(np.median(ts_all[sm])) if sm.any() else None
    xt, yt, okt = cmap_table
    inb = (chip < xt.shape[0]) & (ch < xt.shape[1])
    ok = np.zeros(chip.size, dtype=bool)
    ok[inb] = okt[chip[inb], ch[inb]]
    dropped = {}                       # "chip-ch" -> data hits removed
    if exclude_pixels:
        bad = np.zeros(chip.size, dtype=bool)
        for (ec, ech) in exclude_pixels:
            sel = (chip == ec) & (ch == ech)
            dropped[f"{ec}-{ech}"] = int((sel & ok).sum())
            bad |= sel
        ok &= ~bad
    return {'x': xt[chip[ok], ch[ok]], 'y': yt[chip[ok], ch[ok]], 't': ts[ok],
            'c': dw[ok] - pc.PEDESTAL_ADC, 'row': rows[ok], 'dropped': dropped,
            'trig_ts': trig_ts, 'trig_row': trig_rows, 'pps': pps}


def rundb_hot_pixels(run_dir):
    """{basename: {(chip, ch)}} from runs/<run>/run_db.sqlite, opened read-only.

    Returns (hot_map, names_in_db) or (None, set()) when the run has no DB. A row's
    tags apply to its raw, converted and clustered file names (and to
    ``converted_<raw>``), matching how the main GUI's build_hot_pixel_map looks up a
    file. Later rows win, like RunDB.find_by_file's ``ORDER BY id DESC``.
    """
    import json
    import sqlite3
    path = os.path.join(run_dir, "run_db.sqlite") if run_dir else None
    if not path or not os.path.isfile(path):
        return None, set()
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2.0)
        try:
            rows = con.execute("SELECT raw_file, converted_file, clustered_file, "
                               "hot_pixels FROM runs ORDER BY id ASC").fetchall()
        finally:
            con.close()
    except Exception as exc:
        print(f"[WARN] could not read {path}: {exc}")
        return None, set()
    hot, names = {}, set()
    for raw, conv, clus, tags in rows:
        try:
            keys = json.loads(tags or "[]")
        except (ValueError, TypeError):
            keys = []
        pix = set()
        for k in keys:
            try:
                a, b = str(k).split("-")
                pix.add((int(a), int(b)))
            except ValueError:
                continue
        for n in (raw, conv, clus, ("converted_" + raw) if raw else None):
            if n:
                names.add(n)
                hot[n] = pix
    return hot, names


# Drift field from the cathode HV the main GUI logs per file (larpix_gui.HV_TO_EFIELD:
# E [V/cm] = HV as typed into the run form x 29.038).
HV_TO_EFIELD = 29.038
DEFAULT_EFIELD = 500.0             # V/cm when neither -E nor the run DB gives one


def hv_to_efield(hv_text):
    """Free-text HV ('15', '16.5 kV') -> E [V/cm], or None (same parse as the main GUI)."""
    m = re.search(r"[-+]?\d*\.?\d+", str(hv_text)) if hv_text not in (None, "") else None
    try:
        e = abs(float(m.group())) * HV_TO_EFIELD if m else None
    except ValueError:
        return None
    return e if e else None        # HV 0 (warm tests) -> no field


def rundb_hv(run_dir):
    """{file basename: HV text} from runs/<run>/run_db.sqlite (read-only), {} if none.
    Keyed by raw, converted and clustered names like ``rundb_hot_pixels``."""
    import sqlite3
    path = os.path.join(run_dir, "run_db.sqlite") if run_dir else None
    if not path or not os.path.isfile(path):
        return {}
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2.0)
        try:
            rows = con.execute("SELECT raw_file, converted_file, clustered_file, hv "
                               "FROM runs ORDER BY id ASC").fetchall()
        finally:
            con.close()
    except Exception as exc:
        print(f"[WARN] could not read HV from {path}: {exc}")
        return {}
    out = {}
    for raw, conv, clus, hv in rows:
        for n in (raw, conv, clus, ("converted_" + raw) if raw else None):
            if n:
                out[n] = hv
    return out


def file_efield(name, run_dir, efield_arg, fallback, hv_cache):
    """(E [V/cm], HV text or None, source) for one file. A number given with -E wins;
    with -E db the file's HV in the run DB, else ``fallback``."""
    if efield_arg != 'db':
        return float(efield_arg), None, "manual"
    if run_dir not in hv_cache:
        hv_cache[run_dir] = rundb_hv(run_dir)
    hv = hv_cache[run_dir].get(name)
    e = hv_to_efield(hv)
    if e is not None:
        return round(e, 2), hv, "run DB"
    return float(fallback), hv, "fallback"


def pixel_pitch_mm(cmap_table):
    """Pad pitch from the channel map: the most common nearest-neighbour spacing."""
    xt, yt, okt = cmap_table
    xy = np.unique(np.round(np.column_stack([xt[okt], yt[okt]]), 2), axis=0)
    if len(xy) < 2:
        return 4.43
    from scipy.spatial import cKDTree
    d, _ = cKDTree(xy).query(xy, k=2)
    vals, cnt = np.unique(np.round(d[:, 1], 2), return_counts=True)
    return float(vals[np.argmax(cnt)])


def cmap_to_table(cmap):
    """{(chip, ch): (x, y)} -> dense lookup arrays for vectorised mapping."""
    nchip = max(k[0] for k in cmap) + 1
    nch = max(k[1] for k in cmap) + 1
    xt = np.zeros((nchip, nch))
    yt = np.zeros((nchip, nch))
    okt = np.zeros((nchip, nch), dtype=bool)
    for (c, h), (x, y) in cmap.items():
        xt[c, h], yt[c, h] = x, y
        okt[c, h] = not (x == 0.0 and y == 0.0)
    return xt, yt, okt


# ---------------------------------------------------------------- per-file analysis
def default_cfg(efield=500.0):
    """Settings that change what analyse_file produces (all go into the cache key)."""
    return {'efield': float(efield), 'eps_mm': DEFAULT_EPS_MM,
            'min_samples': DEFAULT_MIN_SAMPLES, 'trig_rows': DEFAULT_TRIG_ROWS,
            'seg_mm': tsk.DEFAULT_SEG_MM, 'far_mm': FAR_MM}


def file_cfg(cfg, efield):
    """``cfg`` for one file at field ``efield``: its own drift velocity and AC window,
    binned on the drift-time grid of cfg['efield'] when the two differ."""
    out = dict(cfg, efield=float(efield))
    if float(efield) != float(cfg['efield']):
        out['grid_efield'] = float(cfg['efield'])
    return out


def cfg_key(cfg):
    return "|".join(f"{k}={cfg[k]:.6g}" for k in sorted(cfg))


def match_t0(t_min, row, trig_ts, trig_row, pps, trig_rows):
    """t_min - t0 [us] of one cluster vs. the light triggers, or NaN.

    Hit and trigger timestamps share the PACMAN clock, which resets every PPS
    second; hit packets arrive out of order across io_channels, so there is no
    reliable per-hit second counter. Instead only triggers within ``trig_rows``
    packets of the cluster in the file stream are considered, the difference is
    wrapped into (-pps/2, pps/2], and the candidate closest to 0 inside
    T0_HIST_WIN is returned.
    """
    lo = np.searchsorted(trig_row, row - trig_rows)
    hi = np.searchsorted(trig_row, row + trig_rows)
    if hi <= lo:
        return np.nan
    dt = t_min - trig_ts[lo:hi].astype('f8')
    if pps:
        dt = np.mod(dt + pps / 2.0, pps) - pps / 2.0
    dt *= qp.TICK_US
    ok = (dt >= T0_HIST_WIN[0]) & (dt <= T0_HIST_WIN[1])
    if not ok.any():
        return np.nan
    dt = dt[ok]
    return float(dt[np.argmin(np.abs(dt))])


def analyse_file(hits, cfg, keep_hits=False):
    """One clustering pass over a file -> dict.

    Every cluster: ``spans`` (dT), ``pos`` (position in file, 0..1), ``nhit``,
    ``t0_dt`` (t_min - matched trigger time [us], NaN if none).

    ``cands``: track candidates, a superset of what any later cut setting can keep:
      * AC window (``is_ac_crosser(dT)``)            -> drift measured from t_min;
      * otherwise t0-matched with t_min - t0 in LOOSE_T0_WIN, dT >= LOOSE_ANODE_MIN_SPAN
        and below the AC window (anode candidate)     -> drift measured from t0.
    Each carries the hits, dxy, dT, t0_dt, pixel count, skeleton quality metrics and
    the skeleton path length per drift bin (``dx_bins``, for dQ/dx). The class /
    pixel / quality cuts are applied by the caller, so they can change without
    re-clustering. ``file_seq`` = the cluster's index in the file (stable key).

    With ``keep_hits`` an ``ev`` dict holds every cluster's hits (x, y, z = drift
    from the cluster's first hit [us], q) + ``off``, in cluster order (event display).
    """
    x, y, t, c, row = hits['x'], hits['y'], hits['t'], hits['c'], hits['row']
    v_drift, dtm, dtr = pc.drift_params(cfg['efield'])
    # dx_bins share one drift-time grid across files (a run whose HV changed): the
    # grid's full drift comes from 'grid_efield' when the file's field differs.
    grid_dtm = pc.drift_params(cfg.get('grid_efield', cfg['efield']))[1]
    ac_lo = dtm - dtr
    spans, pos, nhit, t0s, cands = [], [], [], [], []
    ev = {'x': [], 'y': [], 'z': [], 'q': []}
    n = x.size
    for s in range(0, n, qp.DATA_CHUNK_SIZE):
        e = min(s + qp.DATA_CHUNK_SIZE, n)
        cx, cy, ct, cc, cr = x[s:e], y[s:e], t[s:e], c[s:e], row[s:e]
        for members in qp.find_clusters(cx, cy, ct, eps=cfg['eps_mm'],
                                        min_samples=int(cfg['min_samples'])):
            k = len(spans)
            mt = ct[members]
            t_min = mt.min()
            span_us = (mt.max() - t_min) * qp.TICK_US
            t0_dt = (match_t0(t_min, float(np.median(cr[members])), hits['trig_ts'],
                              hits['trig_row'], hits['pps'], cfg['trig_rows'])
                     if hits['trig_ts'].size else np.nan)
            spans.append(span_us)
            pos.append((s + members.mean()) / max(n - 1, 1))
            nhit.append(members.size)
            t0s.append(t0_dt)
            rel = (mt - t_min) * qp.TICK_US
            if keep_hits:
                ev['x'].append(cx[members])
                ev['y'].append(cy[members])
                ev['z'].append(rel)
                ev['q'].append(cc[members])
            is_ac = pc.is_ac_crosser(span_us, dtm, dtr)
            is_anode = (not is_ac and np.isfinite(t0_dt)
                        and LOOSE_T0_WIN[0] <= t0_dt <= LOOSE_T0_WIN[1]
                        and LOOSE_ANODE_MIN_SPAN <= span_us < ac_lo)
            if not (is_ac or is_anode):
                continue
            hx, hy, q = cx[members], cy[members], cc[members]
            drift = rel if is_ac else rel + t0_dt
            i_min, i_max = np.argmin(mt), np.argmax(mt)
            dxy = float(np.hypot(hx[i_max] - hx[i_min], hy[i_max] - hy[i_min]))
            xyz = tsk.hits_xyz(hx, hy, drift, v_drift)
            poly = tsk.skeleton(xyz, seg_mm=cfg['seg_mm'])
            qual = tsk.track_quality(hx, hy, q, xyz, poly, cfg['far_mm'])
            cands.append({
                'frac': float(pos[-1]), 'file_seq': k, 'is_ac': bool(is_ac),
                'drift': drift, 'charge': q, 'hx': hx, 'hy': hy,
                'dxy': dxy, 'span': span_us, 't0_dt': t0_dt,
                'npx': n_pixels(hx, hy), **qual,
                'dx_bins': tsk.path_per_bin(poly, v_drift, pc.N_BINS, grid_dtm)})
    out = {'cands': cands, 'spans': np.asarray(spans, 'f8'),
           'pos': np.asarray(pos, 'f8'), 'nhit': np.asarray(nhit, 'i4'),
           't0_dt': np.asarray(t0s, 'f8')}
    if keep_hits:
        off = np.zeros(len(nhit) + 1, 'i8')
        off[1:] = np.cumsum(nhit)
        out['ev'] = {k: (np.concatenate(v) if v else np.zeros(0)).astype('f4')
                     for k, v in ev.items()}
        out['ev']['off'] = off
    return out


def classify(tr, args_like):
    """(class, reason code) of a candidate under the current cuts; class None = not
    a track of any class. Reasons: 0 ok, 1 too few pixels, 2 shape (far pixels),
    3 direction change. ``args_like`` needs t0_lo, t0_hi, anode_min_span,
    min_pixels, max_pix_dist, max_bend_deg."""
    a = args_like
    if tr.get('max_bend_deg') is None:      # cache from before the bend metric
        tr['max_bend_deg'] = 0.0
    if tr['is_ac']:
        cls = 'ac'
    elif (np.isfinite(tr['t0_dt']) and a.t0_lo <= tr['t0_dt'] <= a.t0_hi
          and tr['span'] >= a.anode_min_span):
        cls = 'anode'
    else:
        return None, None
    if not passes_pixel_cut(tr['hx'], tr['hy'], tr['dxy'], a.min_pixels):
        return cls, 1
    if a.max_pix_dist and fails_quality(tr, a.max_pix_dist):
        return cls, 2
    if getattr(a, 'max_bend_deg', 0) and tr['max_bend_deg'] > a.max_bend_deg:
        return cls, 3
    return cls, 0


def fails_quality(tr, max_pix_dist):
    """True if a track candidate is rejected for its shape (delta rays, showers).

    Available per candidate (from track_skeleton.track_quality):
      tr['max_pix_dist']  farthest pixel from the skeleton [mm]
      tr['n_far_pix']     pixels farther than FAR_MM (13 mm, fixed) from it
      tr['far_q_frac']    fraction of the charge on hits farther than FAR_MM
      tr['npx'], tr['length_mm'], tr['span']
    """
    # A single far pixel is usually a stray neighbour/noise hit, not topology: on
    # Cold_cosmics_02 the cut candidates split into 1-2 far pixels carrying <= 5 %
    # of the charge, and 10-22 far pixels carrying 10-45 % (showers, delta rays,
    # overlapping tracks). So: reject only when something lies beyond the cut AND it
    # is more than a stray -- several far pixels or a real share of the charge.
    if tr['max_pix_dist'] <= max_pix_dist:
        return False
    return tr['n_far_pix'] >= MIN_FAR_PIX or tr['far_q_frac'] > MAX_FAR_Q_FRAC


# ----------------------------------------------------------------- AC pixel cut
# The AC selection is a dT window only, so one pixel that keeps firing for a full
# drift time (a "column": many hits at one x, y) passes it, and purity_core's
# add_track happily gives it a pitch. These columns were 94 of 116 "AC tracks" in
# the RSDS run. A real track that crosses the full drift also moves across the
# anode, so we require it to cover several pixels.
def n_pixels(hx, hy):
    """Number of distinct pixels (x, y pads) a cluster's hits sit on."""
    if len(hx) == 0:
        return 0
    return int(np.unique(np.round(np.column_stack([hx, hy]), 1), axis=0).shape[0])


def passes_pixel_cut(hx, hy, dxy, min_pixels):
    """True if an AC track is kept. ``hx``/``hy`` are its hit positions [mm],
    ``dxy`` the anode-plane distance between its first and last hit in time [mm],
    ``min_pixels`` the --min_pixels setting (0 = no cut)."""
    if not min_pixels:
        return True
    # Distinct pixels only. A stricter variant would also require anode-plane travel,
    # e.g. `and dxy >= 2 * 4.43` (two pixel pitches), which also drops columns with a
    # few noisy neighbours (seen: 6 px, dxy = 0) at the cost of near-perpendicular
    # real tracks.
    return n_pixels(hx, hy) >= min_pixels


# ------------------------------------------------------------- track (un)packing
HIT_COLS = ('drift', 'charge', 'hx', 'hy')
TRACK_COLS = ('frac', 'file_seq', 'is_ac', 'dxy', 'span', 't0_dt', 'npx',
              'max_pix_dist', 'n_far_pix', 'far_q_frac', 'length_mm', 'max_bend_deg')


def pack_tracks(tracks, extra=()):
    """Track dicts -> flat arrays (hits concatenated, ``off`` indexes each track)."""
    n = len(tracks)
    off = np.zeros(n + 1, 'i8')
    for i, tr in enumerate(tracks):
        off[i + 1] = off[i] + len(tr['drift'])
    out = {'off': off}
    for k in HIT_COLS:
        out[k] = (np.concatenate([np.asarray(tr[k], 'f8') for tr in tracks])
                  if n else np.zeros(0))
    for k in TRACK_COLS + tuple(extra):
        out[k] = np.array([float(tr[k]) for tr in tracks], 'f8')
    out['dx_bins'] = (np.array([tr['dx_bins'] for tr in tracks], 'f8') if n
                      else np.zeros((0, pc.N_BINS)))
    return out


def unpack_tracks(z, extra=()):
    """Inverse of pack_tracks; ``extra`` names more per-track columns to carry."""
    off = z['off']
    out = []
    cols = [k for k in TRACK_COLS + tuple(extra) if k in z.files]
    colv = {k: z[k] for k in cols}
    hitv = {k: z[k] for k in HIT_COLS}
    dxb = z['dx_bins'] if 'dx_bins' in z.files else None
    for i in range(len(off) - 1):
        s, e = off[i], off[i + 1]
        tr = {k: hitv[k][s:e] for k in HIT_COLS}
        for k in cols:
            tr[k] = float(colv[k][i])
        tr['file_seq'] = int(tr.get('file_seq', i))
        tr['is_ac'] = bool(tr.get('is_ac', 1))
        if dxb is not None:
            tr['dx_bins'] = dxb[i]
        out.append(tr)
    return out


# ------------------------------------------------------------------------ the cache
def cache_path(cache_dir, fpath, ekey, cfg):
    st = os.stat(fpath)
    key = (f"{CACHE_VERSION}|{fpath}|{st.st_mtime_ns}|{st.st_size}|{ekey}|"
           f"{cfg_key(cfg)}")
    return os.path.join(cache_dir, hashlib.sha1(key.encode()).hexdigest()[:20] + ".npz")


def cache_save(path, res, info):
    import json
    tmp = path + ".tmp"
    with open(tmp, "wb") as fh:
        np.savez_compressed(fh, spans=res['spans'], pos=res['pos'], nhit=res['nhit'],
                            cl_t0_dt=res['t0_dt'], info=json.dumps(info),
                            **pack_tracks(res['cands']))
    os.replace(tmp, path)


def cache_load(path):
    """-> (analyse_file-like dict, info) or None on a miss / unreadable entry."""
    import json
    if not os.path.isfile(path):
        return None
    try:
        z = np.load(path)
        res = {'cands': unpack_tracks(z), 'spans': z['spans'], 'pos': z['pos'],
               'nhit': z['nhit'], 't0_dt': z['cl_t0_dt']}
        return res, json.loads(str(z['info']))
    except Exception:
        return None


# ------------------------------------------------------------------------ dT slices
def lifetime_slice_edges(points, tracks, t_lo, t_hi, gkey='group'):
    """Contiguous slice edges, one slice per fitted lifetime point.

    Each point's group spans [first, last] track time. The edge between point k and
    k+1 is the midpoint of (last track of k, first track of k+1); the outer edges are
    the earliest / latest cluster time. Tracks of groups that were dropped by the fit
    (group == -1) are simply absorbed by whichever slice covers their time, so the
    slices stay 1:1 with the plotted points.
    """
    k = len(points)
    first = np.full(k, np.inf)
    last = np.full(k, -np.inf)
    for tr in tracks:
        g = tr.get(gkey, -1)
        if g >= 0:
            first[g] = min(first[g], tr['time_s'])
            last[g] = max(last[g], tr['time_s'])
    edges = [min(t_lo, first[0])]
    for i in range(k - 1):
        edges.append(0.5 * (last[i] + first[i + 1]))
    edges.append(max(t_hi, last[-1]) + 1e-3)
    return np.asarray(edges)


def window_slice_edges(t_lo, t_hi, minutes):
    w = minutes * 60.0
    n = max(1, int(np.ceil((t_hi - t_lo + 1e-3) / w)))
    return t_lo + w * np.arange(n + 1)


def file_slices(files, cl_time):
    """One slice per input file, in time order: (edges, slice index of each file).
    Edge s is file s's start time; the last edge is just past the latest cluster.
    Clusters and tracks are assigned by their file index, not by time, so a file
    whose clusters spill past the next file's timestamp still gets all of them."""
    order = sorted(range(len(files)), key=lambda i: files[i]['time_s'])
    f2s = np.empty(len(files), 'i8')
    f2s[order] = np.arange(len(order))
    starts = [files[i]['time_s'] for i in order]
    end = max(float(cl_time.max()) if cl_time.size else starts[-1], starts[-1]) + 1e-3
    return np.asarray(starts + [end]), f2s, order


def slice_histograms(edges, cl_time, cl_span, ac_span, ac_slice, dt_edges,
                     cl_slice=None):
    """Per-slice (all-cluster, AC) dT histograms. ``ac_slice`` = slice per AC track
    (-1 = leave out, e.g. an excluded track); ``cl_slice`` overrides the time-based
    slice of each cluster (used for per-file slices)."""
    ns = len(edges) - 1
    h_all = np.zeros((ns, len(dt_edges) - 1), 'i8')
    h_ac = np.zeros_like(h_all)
    idx = (cl_slice if cl_slice is not None else
           np.clip(np.searchsorted(edges, cl_time, side='right') - 1, 0, ns - 1))
    for s in range(ns):
        h_all[s], _ = np.histogram(cl_span[idx == s], bins=dt_edges)
        h_ac[s], _ = np.histogram(ac_span[ac_slice == s], bins=dt_edges)
    return h_all, h_ac


# ------------------------------------------------------------------ fitting
def track_charge(tr, train_q='sum', gap_us=ht.TRAIN_GAP_US):
    """Hit charges [ADC] of a track with its pixel hit trains handled (hit_trains.py);
    'sum' is the raw charge. Cached on the track dict per (estimator, gap)."""
    if train_q in (None, 'sum'):
        return tr['charge']
    ck = f'_q_{train_q}_{float(gap_us):g}'
    if ck not in tr:
        tr[ck] = ht.train_charge(tr['charge'], tr['drift'], ht.pixel_ids(tr['hx'], tr['hy']),
                                 train_q, gap_us)
    return tr[ck]


def add_to_acc(acc, tr, dqdx, train_q='sum'):
    """Feed one track: dQ/dx along the skeleton path, or the straight-line pitch."""
    q = track_charge(tr, train_q)
    if dqdx == 'skeleton' and tr.get('dx_bins') is not None:
        return tsk.add_track_skeleton(acc, tr['drift'], q, tr['dx_bins'])
    return acc.add_track(tr['drift'], q, tr['dxy'], tr['span'])


def drop_edge_bins(med, skip_bins=(0, 0)):
    """NaN out the first skip_bins[0] and last skip_bins[1] drift bins that hold data
    (finite, positive median), so the fit starts / ends further from the anode
    region and from the sparse late bins. -> new median array."""
    a, b = (int(v) for v in (skip_bins or (0, 0)))
    med = np.array(med, 'f8')
    if a <= 0 and b <= 0:
        return med
    idx = np.flatnonzero(np.isfinite(med) & (med > 0))
    drop = np.r_[idx[:max(a, 0)], idx[len(idx) - b:] if b > 0 else []].astype(int)
    med[drop] = np.nan
    return med


def meta_skip_bins(meta):
    return tuple(int(v) for v in meta.get('skip_bins', (0, 0)))


def fit_tracks(group, efield, dqdx='skeleton', min_per_bin=1, train_q='sum',
               skip_bins=(0, 0)):
    """-> (accumulator, tracks used, fit dict or None). Same fit as lvt.fit_group,
    except that drift bins holding fewer than ``min_per_bin`` tracks are left out:
    anode-crossing tracks stop part-way, so the late bins of a group can hold only
    2-3 tracks, whose noisy medians (with deceptively small errors) can drag the
    exponential to tau -> infinity."""
    drift_vel, dtm, _ = pc.drift_params(efield)
    acc = pc.LifetimeAccumulator(charge_scale=pc.GAIN_E_PER_ADC / 1000.0,
                                 drift_time_max_us=dtm, v_drift=drift_vel)
    used = sum(1 for tr in group if add_to_acc(acc, tr, dqdx, train_q))
    if used < 2:
        return acc, used, None
    centers, med, err = acc.profile(cap=pc.DQDX_CAP_KE_PER_CM)
    if min_per_bin > 1:
        med = np.where(np.array([len(b) for b in acc._bins]) < min_per_bin, np.nan, med)
    med = drop_edge_bins(med, skip_bins)
    try:
        fit = pc.fit_lifetime(centers, med, err, drift_time_max_us=dtm)
    except Exception:
        return acc, used, None
    fit['n_tracks'] = used
    fit['bins_used'] = (np.isfinite(med) & (med > 0)).tolist()   # for the plots
    return acc, used, fit


def build_series(tracks, bin_size, efield, min_tracks, group_by, dqdx, gkey,
                 min_per_bin=1, train_q='sum', skip_bins=(0, 0)):
    """lvt.build_series with a choice of dQ/dx and of the group key it writes."""
    tracks.sort(key=lambda r: (r['time_s'], r['seq']))
    for tr in tracks:
        tr[gkey] = -1
    points = []
    for group in lvt._iter_groups(tracks, bin_size, group_by):
        if len(group) < min_tracks:
            if group_by == 'file':
                continue
            break
        _, _, fit = fit_tracks(group, efield, dqdx, min_per_bin, train_q, skip_bins)
        if fit is None:
            continue
        for tr in group:
            tr[gkey] = len(points)
        times = np.array([tr['time_s'] for tr in group])
        points.append({
            'time_s': float(times.mean()), 't_start_s': float(times.min()),
            't_end_s': float(times.max()), 'tau_ms': fit['tau_ms'],
            'tau_err_pos_ms': fit['tau_err_pos_ms'],
            'tau_err_neg_ms': fit['tau_err_neg_ms'],
            'dqdx_at_half_drift': fit['dqdx_at_half_drift'],
            'n_tracks': fit['n_tracks']})
    return points


def build_series_by_run(tracks, bin_size, efield, min_tracks, group_by='tracks',
                        dqdx='skeleton', gkey='group', min_per_bin=1, train_q='sum',
                        skip_bins=(0, 0)):
    """build_series run by run, so no lifetime point mixes tracks from two runs.

    Each run's tracks are binned and fit on their own (the last group of a run may
    hold fewer than ``bin_size`` tracks), then the points are concatenated in run
    order and every track's ``gkey`` is shifted to index the combined list.
    """
    by_run = {}
    for tr in tracks:
        by_run.setdefault(tr['run_idx'], []).append(tr)
    points = []
    for r in sorted(by_run, key=lambda r: min(t['time_s'] for t in by_run[r])):
        grp = by_run[r]
        if len(grp) < 2:
            for tr in grp:
                tr[gkey] = -1
            continue
        pts = build_series(grp, bin_size, efield, min_tracks, group_by, dqdx, gkey,
                           min_per_bin, train_q, skip_bins)
        for tr in grp:
            if tr[gkey] >= 0:
                tr[gkey] += len(points)
        points.extend(pts)
    tracks.sort(key=lambda t: (t['time_s'], t['seq']))
    return points


def class_tracks(tracks, cls):
    return tracks if cls == 'all' else [tr for tr in tracks if tr['cls'] == cls]


# ------------------------------------------------------- saved state + exclusions
# Everything the GUI needs to refit and redraw without re-parsing lives in out_dir:
#   run_meta.json  settings, runs, AC window      files.json   per-file report
#   points_by_class.json  {"ac"|"anode"|"all": [original (pre-exclusion) fits]}
#   offline_tracks.npz  selected tracks (all classes; group_<cls> = their point)
#   clusters.npz   every cluster's time, dT, file, nhit, t_min - t0
#   candidates.npz every classified candidate incl. rejects (class, reason, metrics)
#   exclusions.json  {"tracks": [key...], "points": ["<cls>|<key>"...]}  (GUI)
# Track keys are "<file basename>:<cluster index in file>"; a point is keyed by its
# class and earliest track, so exclusions survive a recompute that adds files.
def track_key(files, tr):
    return f"{files[int(tr['file_idx'])]['name']}:{int(tr['file_seq'])}"


def _write_json(path, obj):
    import json
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, indent=1, default=float)
    os.replace(tmp, path)


def _savez(path, **arrays):
    with open(path + ".tmp", "wb") as fh:
        np.savez_compressed(fh, **arrays)
    os.replace(path + ".tmp", path)


TRACK_EXTRA = ('time_s', 'seq', 'file_idx', 'run_idx', 'cls_code',
               'group_ac', 'group_anode', 'group_all')


def save_state(out_dir, meta, files, tracks, series, clusters, cands):
    for tr in tracks:
        tr['cls_code'] = CLASS_CODE[tr['cls']]
    _savez(os.path.join(out_dir, "offline_tracks.npz"), **pack_tracks(tracks, TRACK_EXTRA))
    _savez(os.path.join(out_dir, "clusters.npz"), **clusters)
    _savez(os.path.join(out_dir, "candidates.npz"), **cands)
    for cls, points in series.items():
        gkey = 'group_' + cls
        for k, p in enumerate(points):
            grp = [tr for tr in tracks if tr[gkey] == k]
            first = min(grp, key=lambda t: (t['time_s'], t['seq']))
            p['key'] = f"{cls}|{track_key(files, first)}"
            p['n_group'] = len(grp)
    _write_json(os.path.join(out_dir, "points_by_class.json"), series)
    _write_json(os.path.join(out_dir, "files.json"), files)
    _write_json(os.path.join(out_dir, "run_meta.json"), meta)


def load_state(out_dir):
    import json
    need = ("run_meta.json", "files.json", "offline_tracks.npz", "clusters.npz")
    missing = [n for n in need if not os.path.isfile(os.path.join(out_dir, n))]
    legacy = not os.path.isfile(os.path.join(out_dir, "points_by_class.json"))
    if legacy and not os.path.isfile(os.path.join(out_dir, "points.json")):
        missing.append("points_by_class.json")
    if missing:
        raise FileNotFoundError(f"{out_dir} is not a lifetime_offline output folder "
                                f"(missing {', '.join(missing)})")
    rd = lambda n: json.load(open(os.path.join(out_dir, n)))  # noqa: E731
    files = rd("files.json")
    meta = rd("run_meta.json")
    z = np.load(os.path.join(out_dir, "offline_tracks.npz"))
    tracks = unpack_tracks(z, extra=TRACK_EXTRA + ('group',))
    c = np.load(os.path.join(out_dir, "clusters.npz"))
    if legacy:                         # folder from before track classes
        pts = rd("points.json")
        series = {'ac': pts, 'anode': [], 'all': [dict(p) for p in pts]}
        for tr in tracks:
            tr['group_ac'] = tr['group_all'] = tr.get('group', -1)
            tr['group_anode'] = -1
            tr['cls_code'] = 0
        meta.setdefault('dqdx', 'pitch')
    else:
        series = rd("points_by_class.json")
    inv = {v: k for k, v in CLASS_CODE.items()}
    for tr in tracks:
        tr['cls'] = inv[int(tr['cls_code'])]
        for k in ('seq', 'file_idx', 'run_idx', 'group_ac', 'group_anode', 'group_all'):
            if k in tr:
                tr[k] = int(tr[k])
        tr['key'] = track_key(files, tr)
        # the field of the track's own file (older folders: one field for all)
        tr['efield'] = float(files[tr['file_idx']].get('efield', meta['efield']))
    cp = os.path.join(out_dir, "candidates.npz")
    cands = dict(np.load(cp)) if os.path.isfile(cp) else None
    return {'out_dir': out_dir, 'meta': meta, 'files': files, 'series': series,
            'tracks': tracks, 'cands': cands,
            'cl_time': c['time'], 'cl_span': c['span'], 'cl_file': c['file_idx'],
            'cl_nhit': c['nhit'] if 'nhit' in c.files else None,
            'cl_t0dt': c['t0_dt'] if 't0_dt' in c.files else None}


def load_exclusions(out_dir):
    import json
    try:
        d = json.load(open(os.path.join(out_dir, "exclusions.json")))
    except (OSError, ValueError):
        d = {}
    return {'tracks': set(d.get('tracks', [])), 'points': set(d.get('points', []))}


def save_exclusions(out_dir, excl):
    _write_json(os.path.join(out_dir, "exclusions.json"),
                {'tracks': sorted(excl['tracks']), 'points': sorted(excl['points'])})


def build_point_acc(state, k, excl, cls='all'):
    """Accumulator for point k of class ``cls`` minus excluded tracks."""
    gkey = 'group_' + cls
    group = [tr for tr in state['tracks']
             if tr.get(gkey, -1) == k and tr['key'] not in excl['tracks']]
    meta = state['meta']
    return fit_tracks(group, meta['efield'], meta.get('dqdx', 'pitch'),
                      meta.get('min_per_bin', 1), meta.get('train_q', 'sum'),
                      meta_skip_bins(meta))


def compute_view(state, excl, dt_mode='lifetime', dt_window=30.0, dt_max_us=300.0,
                 dt_bins=150, cls='all'):
    """Apply exclusions for one track class: refit touched points, rebuild dT histograms.

    A point with excluded tracks is refit from its remaining tracks (other points
    are untouched); an excluded point is flagged and left out of the plot/CSV, and
    its tracks leave the selected-track dT histograms, as do excluded tracks.
    """
    meta = state['meta']
    efield, dqdx = meta['efield'], meta.get('dqdx', 'pitch')
    gkey = 'group_' + cls
    tracks = class_tracks(state['tracks'], cls)
    pts = []
    for k, p0 in enumerate(state['series'].get(cls, [])):
        p = dict(p0, index=k, cls=cls, excluded=p0['key'] in excl['points'])
        grp = [tr for tr in tracks if tr[gkey] == k]
        n_ex = sum(1 for tr in grp if tr['key'] in excl['tracks'])
        p['n_excluded'] = n_ex
        if n_ex:
            _, _, fit = fit_tracks([tr for tr in grp if tr['key'] not in excl['tracks']],
                                   efield, dqdx, meta.get('min_per_bin', 1),
                                   meta.get('train_q', 'sum'), meta_skip_bins(meta))
            p['tau_ms_orig'] = p0['tau_ms']
            if fit is None:
                p['fit_failed'] = True
            else:
                p.update(tau_ms=fit['tau_ms'], tau_err_pos_ms=fit['tau_err_pos_ms'],
                         tau_err_neg_ms=fit['tau_err_neg_ms'], n_tracks=fit['n_tracks'])
        pts.append(p)

    cl_time, cl_span = state['cl_time'], state['cl_span']
    t_lo, t_hi = float(cl_time.min()), float(cl_time.max())
    if dt_mode == 'lifetime' and not pts:
        dt_mode = 'window'
    cl_slice = None
    if dt_mode == 'lifetime':
        edges = lifetime_slice_edges(pts, tracks, t_lo, t_hi, gkey)
        ac_slice = np.array([tr[gkey] for tr in tracks], 'i8')
    elif dt_mode == 'file':
        edges, f2s, order = file_slices(state['files'], cl_time)
        cl_slice = f2s[state['cl_file']]
        ac_slice = np.array([f2s[int(tr['file_idx'])] for tr in tracks], 'i8')
    else:
        edges = window_slice_edges(t_lo, t_hi, dt_window)
        tt = np.array([tr['time_s'] for tr in tracks])
        ac_slice = (np.clip(np.searchsorted(edges, tt, side='right') - 1, 0,
                            len(edges) - 2) if tracks else np.zeros(0, 'i8'))
    dropped_pts = {p['index'] for p in pts if p['excluded']}
    for i, tr in enumerate(tracks):
        if tr['key'] in excl['tracks'] or tr[gkey] in dropped_pts:
            ac_slice[i] = -1
    ac_span = np.array([tr['span'] for tr in tracks])
    dt_edges = np.linspace(0.0, dt_max_us, int(dt_bins) + 1)
    if cl_slice is None:
        cl_slice = np.clip(np.searchsorted(edges, cl_time, side='right') - 1, 0,
                           len(edges) - 2)
    h_all, h_ac = slice_histograms(edges, cl_time, cl_span, ac_span, ac_slice, dt_edges,
                                  cl_slice)
    if dt_mode == 'lifetime':
        titles = [f"pt {s + 1}: {_fmt(edges[s])}-{_fmt(edges[s + 1])[6:]}  "
                  + ("[removed]" if pts[s]['excluded'] else
                     "fit failed" if pts[s].get('fit_failed') else
                     f"tau={pts[s]['tau_ms']:.2f} ms") for s in range(len(pts))]
        slice_excluded = [p['excluded'] for p in pts]
    elif dt_mode == 'file':
        fs = state['files']
        titles = []
        for i in order:
            f = fs[i]
            nhp = len(f.get('hot_pixels') or [])
            titles.append(f"{_fmt(f['time_s'])}  {_short_name(f['name'])}"
                          + (f"  [{nhp} hot px]" if nhp else ""))
        slice_excluded = [False] * len(order)
    else:
        titles = [f"{_fmt(edges[s])} - {_fmt(edges[s + 1])[6:]}"
                  for s in range(len(edges) - 1)]
        slice_excluded = [False] * (len(edges) - 1)
    n_excl_cls = sum(1 for tr in tracks if tr['key'] in excl['tracks'])
    return {'points': pts, 'cls': cls, 'dt_mode': dt_mode, 'edges': edges,
            'dt_edges': dt_edges, 'h_all': h_all, 'h_ac': h_ac, 'titles': titles,
            'slice_excluded': slice_excluded, 'cl_slice': cl_slice,
            'n_tracks': len(tracks), 'n_tracks_excluded': n_excl_cls,
            'n_points_excluded': len(dropped_pts)}


def kept_points(view):
    return [p for p in view['points'] if not p['excluded'] and not p.get('fit_failed')]


CLASS_LABEL = {'ac': 'anode-cathode', 'anode': 'anode-crossing', 'all': 'combined'}
CLASS_COLOR = {'ac': 'C0', 'anode': 'C1', 'all': 'C2'}


def render_outputs(state, excl, dt_mode='lifetime', dt_window=30.0, dt_max_us=300.0,
                   dt_bins=150, max_tau_ms=None, cls='all', trend=None):
    """Write every plot/CSV in out_dir with the current exclusions applied. The
    lifetime plot overlays all classes; the dT plots use class ``cls``.

    ``trend`` = {'t_lo', 't_hi', 'model'} (model may be 'best') adds the windowed
    trend fit of every class to the lifetime plot and writes trend_fit.json."""
    out_dir, meta = state['out_dir'], state['meta']
    views = {c: compute_view(state, excl, dt_mode, dt_window, dt_max_us, dt_bins, c)
             for c in CLASSES}
    view = views[cls]
    ac_win = tuple(meta['ac_win'])
    run_starts = [(r['label'], r['start']) for r in meta['runs']]
    written = []
    kept = {c: kept_points(v) for c, v in views.items()}
    curves = None
    if trend and any(kept.values()):
        fits = ltr.fit_trends({c: views[c]['points'] for c in CLASSES},
                              float(trend['t_lo']), float(trend['t_hi']))
        model = trend.get('model', 'best')
        curves = {}
        for c, r in fits.items():
            m = r['best'] if model == 'best' else model
            if m and r['fits'][m]['status'] == 'ok':
                curves[c] = r['fits'][m]
        with open(os.path.join(out_dir, "trend_fit.json"), 'w') as fh:
            json.dump({'t_lo_s': float(trend['t_lo']), 't_hi_s': float(trend['t_hi']),
                       'model': model, 'selected_class': cls, 'fits': fits}, fh, indent=1)
        written.append("trend_fit.json")
    if any(kept.values()):
        binning = ("one point per file" if meta['group_by'] == 'file'
                   else f"{meta['bin_size']} tracks/point")
        note = ""
        ne = len(excl['tracks'])
        npe = sum(v['n_points_excluded'] for v in views.values())
        if ne or npe:
            note = f"  [{ne} tracks, {npe} points removed]"
        plot_lifetime({c: kept[c] for c in CLASSES if kept[c]}, run_starts,
                      os.path.join(out_dir, "lifetime_vs_time.png"),
                      f"Electron lifetime vs time ({binning}, dQ/dx "
                      f"{meta.get('dqdx', 'pitch')}, E = {meta['efield']:g} V/cm){note}",
                      max_tau_ms, trends=curves, sel=cls)
        written.append("lifetime_vs_time.png")
        for c in CLASSES:
            if not kept[c]:
                continue
            lvt.save_csv(kept[c], os.path.join(out_dir, f"lifetime_vs_time_{c}.csv"))
            lvt.save_json(kept[c], os.path.join(out_dir, f"series_{c}.json"),
                          dict(meta, track_class=c, n_points=len(kept[c]),
                               n_tracks_excluded=views[c]['n_tracks_excluded'],
                               n_points_excluded=views[c]['n_points_excluded']))
            written += [f"lifetime_vs_time_{c}.csv", f"series_{c}.json"]
    lab = CLASS_LABEL[cls] + " tracks"
    plot_dt_slices(view['edges'], view['h_all'], view['h_ac'], view['dt_edges'],
                   ac_win, os.path.join(out_dir, "dt_slices.png"), view['titles'], lab)
    plot_dt_overlay(view['edges'], view['h_all'], view['h_ac'], view['dt_edges'],
                    ac_win, os.path.join(out_dir, "dt_overlay.png"), lab)
    plot_dt_vs_time(state['cl_time'], state['cl_span'], view['dt_edges'], ac_win,
                    run_starts, os.path.join(out_dir, "dt_vs_time.png"))
    save_dt_csv(os.path.join(out_dir, "dt_hist.csv"), view['edges'], view['dt_edges'],
                view['h_all'], view['h_ac'])
    written += ["dt_slices.png", "dt_overlay.png", "dt_vs_time.png", "dt_hist.csv"]
    if state.get('cl_t0dt') is not None and np.isfinite(state['cl_t0dt']).any():
        plot_t0(state['cl_t0dt'], state['cl_span'], meta,
                os.path.join(out_dir, "t0_dt.png"))
        written.append("t0_dt.png")
    if state.get('cands') is not None and len(state['cands']['cls']):
        plot_quality(state['cands'], meta, os.path.join(out_dir, "quality.png"))
        written.append("quality.png")
    return view, written


# ---------------------------------------------------------------------------- plots
def _short_name(name):
    """converted_tile-id-id-raw_2026_11_22_05_41_43_MST.h5 -> 05_41_43 (time part)."""
    m = re.search(r'_(\d{2}_\d{2}_\d{2})(?:_[A-Z]{2,4})?\.h5$', name)
    return m.group(1) if m else os.path.splitext(name)[0][-24:]


def _fmt(ts):
    return datetime.fromtimestamp(ts).strftime('%m-%d %H:%M')


def auto_tau_max(tau, pos):
    """Auto y-limit: well-measured points (finite upper error) set the scale; points
    with no upper bound are included unless > 5x that scale (non-converged fits at
    ~1e6 ms), which are then drawn as off-scale markers. Same rule as the GUI."""
    tau, pos = np.asarray(tau, float), np.asarray(pos, float)
    good = np.isfinite(pos)
    base = float(np.max(tau[good] + pos[good])) if good.any() else 0.0
    loose = tau[~good]
    if not base and loose.size:
        base = float(loose.min())
    ok = loose[loose <= 5 * base]
    return 1.3 * max(base, float(ok.max()) if ok.size else 0.0, 1e-3)


def plot_lifetime(series, run_starts, out_png, title, max_tau_ms, trends=None, sel='all'):
    """tau vs time, one colour per track class ({cls: points}), run boundaries.

    Groups whose fit never converged come back with tau of ~1e6+ ms and an infinite
    upper error; left alone they flatten every real point onto the x-axis. Unless
    --max_tau_ms is given, the y-range is set from the well-measured points (finite
    upper error) and anything above it is drawn as a triangle on the top edge.
    """
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    import matplotlib.dates as mdates
    from datetime import timedelta
    if isinstance(series, list):
        series = {'all': series}
    allp = [p for pts in series.values() for p in pts]
    tau_all = np.array([p['tau_ms'] for p in allp])
    pos_all = np.array([p['tau_err_pos_ms'] for p in allp])
    ymax = max_tau_ms if max_tau_ms is not None else auto_tau_max(tau_all, pos_all)
    fig, ax = plt.subplots(figsize=(11, 5))
    offs = {'ac': -1, 'anode': 1, 'all': 0}            # small x offsets so bars separate
    span_s = max(p['time_s'] for p in allp) - min(p['time_s'] for p in allp)
    for cls, points in series.items():
        col = CLASS_COLOR.get(cls, 'C0')
        lab = CLASS_LABEL.get(cls, cls)
        dx = timedelta(seconds=offs.get(cls, 0) * max(span_s, 3600) * 0.004)
        times = np.array([datetime.fromtimestamp(p['time_s']) + dx for p in points])
        tau = np.array([p['tau_ms'] for p in points])
        pos = np.array([p['tau_err_pos_ms'] for p in points])
        neg = np.array([p['tau_err_neg_ms'] for p in points])
        good = np.isfinite(pos)
        over = tau > ymax
        ok = ~over
        if (ok & good).any():
            ax.errorbar(times[ok & good], tau[ok & good],
                        yerr=[neg[ok & good], pos[ok & good]], fmt='o', ms=5, color=col,
                        ecolor=col, alpha=0.9, capsize=3,
                        label=f'{lab} ({sum(p["n_tracks"] for p in points)} tracks)')
        if (ok & ~good).any():
            ax.errorbar(times[ok & ~good], tau[ok & ~good],
                        yerr=[neg[ok & ~good], ymax - tau[ok & ~good]], fmt='o', ms=5,
                        mfc='none', color=col, ecolor=col, alpha=0.5, capsize=0,
                        label=f'{lab}: no upper bound')
        if over.any():
            ax.plot(times[over], np.full(over.sum(), ymax * 0.985), 'v', color=col,
                    ms=7, label=f'{lab}: off scale ({over.sum()})')
    for cls, f in (trends or {}).items():           # windowed trend fits
        isel = cls == sel
        sig = np.asarray(f['curve'].get('sigma_ms') or [], 'f8')
        if isel and sig.size and np.isfinite(sig).all():      # 1-sigma band
            tc = np.asarray(f['curve']['tau_ms'], 'f8')
            ax.fill_between([datetime.fromtimestamp(t) for t in f['curve']['t_s']],
                            np.clip(tc - sig, 0, ymax), np.clip(tc + sig, 0, ymax),
                            color=CLASS_COLOR.get(cls, 'C0'), alpha=0.18, lw=0,
                            label=f"{CLASS_LABEL.get(cls, cls)} {f['label']} fit ±1σ")
        ax.plot([datetime.fromtimestamp(t) for t in f['curve']['t_s']],
                np.minimum(f['curve']['tau_ms'], ymax), '-',
                color=CLASS_COLOR.get(cls, 'C0'), lw=2.2 if isel else 1.0,
                alpha=1.0 if isel else 0.4,
                label=(f"{CLASS_LABEL.get(cls, cls)} {f['label']} fit: " +
                       ", ".join(f"{q['name']}={q['value']:.3g}±{q['error']:.2g} {q['unit']}"
                                 for q in f['params']) +
                       f"  (χ²/ndf {f['chi2_ndf']:.2f})") if isel else None)
    if trends:
        t_lo = next(iter(trends.values()))['t_lo_s']
        t_hi = next(iter(trends.values()))['t_hi_s']
        ax.axvspan(datetime.fromtimestamp(t_lo), datetime.fromtimestamp(t_hi),
                   color='0.5', alpha=0.08, lw=0)
    for label, t0 in run_starts:
        ax.axvline(datetime.fromtimestamp(t0), color='C3', ls='--', lw=0.8)
        ax.text(datetime.fromtimestamp(t0), 0.98, ' ' + label, rotation=90,
                va='top', ha='left', fontsize=7, color='C3',
                transform=ax.get_xaxis_transform())
    tmid = [datetime.fromtimestamp(p['time_s']) for p in allp]
    if span_s < 600 and len(run_starts) <= 1:
        c = tmid[0]
        ax.set_xlim(c - timedelta(hours=1), c + timedelta(hours=1))
    ax.set_ylim(0, ymax)
    ax.set_ylabel(r'Electron lifetime  $\tau$  [ms]')
    ax.set_xlabel('Time')
    ax.set_title(title, fontsize=10)
    ax.grid(True, alpha=0.3)
    ax.legend(fontsize=8, loc='upper left')
    ax.xaxis.set_major_formatter(mdates.DateFormatter('%m-%d %H:%M'))
    fig.autofmt_xdate()
    fig.tight_layout()
    fig.savefig(out_png, dpi=120)
    plt.close(fig)


def plot_t0(t0_dt, span, meta, out_png):
    """t_min - t0 of every trigger-matched cluster: the anode peak at 0, the cathode
    edge at full drift; the flat level before 0 estimates accidental matches."""
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    v = t0_dt[np.isfinite(t0_dt)]
    _, dtm, _ = pc.drift_params(meta['efield'])
    lo, hi = meta.get('t0_win', DEFAULT_T0_WIN)
    fig, (a1, a2) = plt.subplots(1, 2, figsize=(13, 4.5))
    a1.hist(v, bins=np.arange(T0_HIST_WIN[0], T0_HIST_WIN[1] + 2, 2), histtype='step',
            color='k')
    a1.axvspan(lo, hi, color='C1', alpha=0.3, lw=0, label='anode window')
    a1.axvline(dtm, color='C3', ls='--', lw=1, label=f'full drift {dtm:.0f} us')
    a1.set_yscale('log')
    a1.set_xlabel(r'$t_{min} - t_0$ [$\mu$s]  (cluster start - light trigger)')
    a1.set_ylabel('clusters / 2 us')
    pre = ((v >= -100) & (v < -10)).sum() / 90.0
    a1.set_title(f"{v.size} of {t0_dt.size} clusters matched; "
                 f"accidental level ~{pre:.2f} / us", fontsize=9)
    a1.legend(fontsize=8)
    a2.hist(v, bins=np.arange(-10, 20.5, 0.5), histtype='stepfilled', color='0.6')
    a2.axvspan(lo, hi, color='C1', alpha=0.3, lw=0)
    a2.set_xlabel(r'$t_{min} - t_0$ [$\mu$s]')
    a2.set_title('zoom on the anode edge', fontsize=9)
    fig.tight_layout()
    fig.savefig(out_png, dpi=120)
    plt.close(fig)


def plot_quality(cands, meta, out_png):
    """Shape metrics per class (pixel-cut survivors): farthest pixel from the skeleton
    and largest direction change along it, each with its cut."""
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    pitch = meta.get('pixel_pitch_mm', 4.43)
    fig, (a1, a2) = plt.subplots(1, 2, figsize=(13, 4.5))
    panels = ((a1, 'max_pix_dist', np.arange(0, 80.5, pitch / 2), 80,
               meta.get('max_pix_dist') or 0, 2, 'farthest pixel from the skeleton [mm]',
               'mm'),
              (a2, 'max_bend_deg', np.arange(0, 181, 5), 180,
               meta.get('max_bend_deg') or 0, 3, 'largest direction change [deg]', 'deg'))
    for ax, key, bins, top, cut, code_r, xl, unit in panels:
        if key not in cands:
            ax.set_visible(False)
            continue
        for cls, code in CLASS_CODE.items():
            m = (cands['cls'] == code) & (cands['reason'] != 1)
            if m.any():
                ax.hist(np.clip(cands[key][m], 0, top - 1e-6), bins=bins, histtype='step',
                        lw=1.5, color=CLASS_COLOR[cls],
                        label=f"{CLASS_LABEL[cls]} ({m.sum()}, "
                              f"{(cands['reason'][m] == code_r).sum()} cut)")
        if cut:
            ax.axvline(cut, color='C3', ls='--', label=f'cut {cut:g} {unit}')
        ax.set_xlabel(xl)
        ax.set_ylabel('candidates')
        ax.legend(fontsize=8)
    a1.set_title('Shape: delta rays / showers have far pixels', fontsize=10)
    a2.set_title('Direction change along the track (kinks, scatters)', fontsize=10)
    fig.tight_layout()
    fig.savefig(out_png, dpi=120)
    plt.close(fig)


def plot_dt_slices(edges, h_all, h_ac, dt_edges, ac_win, out_png, titles,
                   sel_label='AC crossers'):
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    ns = len(h_all)
    ncol = min(4 if ns <= 24 else 6, ns)
    nrow = int(np.ceil(ns / ncol))
    fig, axes = plt.subplots(nrow, ncol, figsize=(3.6 * ncol, 2.6 * nrow),
                             sharex=True, squeeze=False)
    for s in range(nrow * ncol):
        ax = axes[s // ncol][s % ncol]
        if s >= ns:
            ax.axis('off')
            continue
        ax.axvspan(*ac_win, color='C2', alpha=0.12, lw=0)
        ax.stairs(h_all[s], dt_edges, color='k', lw=1, label='all clusters')
        ax.stairs(h_ac[s], dt_edges, color='C1', fill=True, alpha=0.8,
                  label=sel_label)
        ax.set_yscale('log')
        ax.set_ylim(bottom=0.8)
        ax.set_title(titles[s], fontsize=8)
        ax.tick_params(labelsize=7)
        if s == 0:
            ax.legend(fontsize=6, loc='upper right')
    for ax in axes[-1]:
        ax.set_xlabel(r'cluster $\Delta T$ [$\mu$s]', fontsize=8)
    fig.tight_layout()
    fig.savefig(out_png, dpi=110)
    plt.close(fig)


def plot_dt_overlay(edges, h_all, h_ac, dt_edges, ac_win, out_png,
                    sel_label='AC crossers'):
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    from matplotlib import cm, colors
    mids = 0.5 * (edges[:-1] + edges[1:])
    norm = colors.Normalize(mids.min(), mids.max() if len(mids) > 1 else mids.min() + 1)
    cmap = cm.viridis
    fig, (a1, a2) = plt.subplots(1, 2, figsize=(13, 4.8))
    for s in range(len(h_all)):
        col = cmap(norm(mids[s]))
        if h_all[s].sum():
            a1.stairs(h_all[s] / h_all[s].sum(), dt_edges, color=col, lw=1)
        if h_ac[s].sum():
            a2.stairs(h_ac[s] / h_ac[s].sum(), dt_edges, color=col, lw=1)
    for ax, t in ((a1, 'All clusters (normalised)'), (a2, f'{sel_label} (normalised)')):
        ax.axvspan(*ac_win, color='C2', alpha=0.12, lw=0)
        ax.set_xlabel(r'cluster $\Delta T$ [$\mu$s]')
        ax.set_title(t)
        ax.grid(True, alpha=0.3)
    a1.set_yscale('log')
    if sel_label.startswith('anode-cathode'):
        a2.set_xlim(ac_win[0] - 20, ac_win[1] + 20)
    sm = cm.ScalarMappable(norm=norm, cmap=cmap)
    cb = fig.colorbar(sm, ax=[a1, a2])
    ticks = np.linspace(norm.vmin, norm.vmax, 5)
    cb.set_ticks(ticks)
    cb.set_ticklabels([_fmt(t) for t in ticks])
    cb.set_label('slice time')
    fig.savefig(out_png, dpi=120)
    plt.close(fig)


def plot_dt_vs_time(cl_time, cl_span, dt_edges, ac_win, run_starts, out_png):
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    import matplotlib.dates as mdates
    from matplotlib.colors import LogNorm
    t0, t1 = cl_time.min(), cl_time.max()
    nt = int(np.clip((t1 - t0) / 60.0, 20, 300))     # ~1 bin per minute
    tedges = np.linspace(t0, t1 + 1e-3, nt + 1)
    h, _, _ = np.histogram2d(cl_time, cl_span, bins=[tedges, dt_edges])
    td = mdates.date2num([datetime.fromtimestamp(v) for v in tedges])
    fig, ax = plt.subplots(figsize=(11, 5))
    m = ax.pcolormesh(td, dt_edges, h.T, norm=LogNorm(vmin=1), cmap='viridis',
                      shading='flat')
    fig.colorbar(m, ax=ax, label='clusters / bin')
    for v in ac_win:
        ax.axhline(v, color='C3', ls='--', lw=0.9)
    for label, ts in run_starts[1:]:
        ax.axvline(mdates.date2num(datetime.fromtimestamp(ts)), color='r', lw=0.8)
    ax.xaxis_date()
    ax.xaxis.set_major_formatter(mdates.DateFormatter('%m-%d %H:%M'))
    ax.set_ylabel(r'cluster $\Delta T$ [$\mu$s]')
    ax.set_title(r'Cluster $\Delta T$ vs time (dashed: AC window)')
    fig.autofmt_xdate()
    fig.tight_layout()
    fig.savefig(out_png, dpi=120)
    plt.close(fig)


def save_dt_csv(path, edges, dt_edges, h_all, h_ac):
    with open(path, 'w', newline='') as f:
        w = csv.writer(f)
        w.writerow(['slice', 'slice_start', 'slice_end', 'dt_lo_us', 'dt_hi_us',
                    'n_all', 'n_ac'])
        for s in range(len(h_all)):
            a = datetime.fromtimestamp(edges[s]).isoformat(timespec='seconds')
            b = datetime.fromtimestamp(edges[s + 1]).isoformat(timespec='seconds')
            for j in range(len(dt_edges) - 1):
                w.writerow([s + 1, a, b, f"{dt_edges[j]:g}", f"{dt_edges[j + 1]:g}",
                            int(h_all[s, j]), int(h_ac[s, j])])


# ------------------------------------------------------------- parallel parsing
def default_jobs():
    """Worker processes for parsing: all cores but two (one left for the GUI / desktop)."""
    return max(1, (os.cpu_count() or 1) - 2)


def _worker_init():
    """One BLAS / OpenMP thread per worker: N workers x N threads would oversubscribe."""
    try:
        from threadpoolctl import threadpool_limits
        threadpool_limits(1)
    except ImportError:
        pass
    signal.signal(signal.SIGINT, signal.SIG_IGN)     # Ctrl-C is handled by the parent


def parse_to_cache(job):
    """Read + cluster one file and write its cache entry (runs in a worker process).
    -> (path, error text or None, seconds)."""
    f, cmap_table, excl, fcfg, cp = job
    t = time.time()
    try:
        hits = read_file(f, cmap_table, excl)
    except Exception as exc:
        return f, f"read failed: {exc}", time.time() - t
    res = analyse_file(hits, fcfg)
    cache_save(cp, res, {'n_hits': int(hits['x'].size), 'dropped': hits['dropped'],
                         'n_triggers': int(hits['trig_ts'].size), 'pps': hits['pps']})
    return f, None, time.time() - t


def parse_parallel(jobs, n_workers):
    """Run parse_to_cache over ``jobs`` on ``n_workers`` processes, printing progress.
    -> {path: error text} for files that could not be read."""
    import multiprocessing as mp
    from concurrent.futures import ProcessPoolExecutor, as_completed
    failed = {}
    ctx = mp.get_context('fork' if 'fork' in mp.get_all_start_methods() else None)
    t0 = time.time()
    print(f"Parsing {len(jobs)} file(s) on {n_workers} worker process(es) ...", flush=True)
    with ProcessPoolExecutor(n_workers, mp_context=ctx, initializer=_worker_init) as ex:
        # biggest files first: a large file started last would finish long after the
        # others and leave the remaining cores idle
        order = sorted(jobs, key=lambda j: -os.path.getsize(j[0]))
        futs = [ex.submit(parse_to_cache, j) for j in order]
        for i, fu in enumerate(as_completed(futs), 1):
            f, err, dt = fu.result()
            if err:
                failed[f] = err
            print(f"  [{i}/{len(jobs)}] {os.path.basename(f)}  {dt:.1f} s"
                  f"{'  ' + err if err else ''}", flush=True)
    print(f"Parsed {len(jobs)} file(s) in {time.time() - t0:.1f} s.", flush=True)
    return failed


# ----------------------------------------------------------------------------- main
def file_hot_pixels(name, run_dir, db_cache, snapshot_cache, global_excl):
    """(pixels, source, in_db) for one file. Priority: --exclude_pixels JSON, then
    the run's run_db.sqlite (read-only, always current), then the GUI's last
    lifetime/hot_pixels.json snapshot."""
    if global_excl is not None:
        return global_excl.get(name, set()), "--exclude_pixels", None
    if run_dir not in db_cache:
        db_cache[run_dir] = rundb_hot_pixels(run_dir)
    hot, names = db_cache[run_dir]
    if hot is not None:
        return hot.get(name, set()), "run DB", name in names
    if run_dir not in snapshot_cache:
        hp = os.path.join(run_dir, "lifetime", "hot_pixels.json") if run_dir else ""
        snapshot_cache[run_dir] = (lvt.load_exclude_pixels(hp)
                                   if hp and os.path.isfile(hp) else None)
    snap = snapshot_cache[run_dir]
    if snap is not None:
        return snap.get(name, set()), "hot_pixels.json snapshot", None
    return set(), "none", None


def main():
    ap = argparse.ArgumentParser(
        description=__doc__.splitlines()[0],
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="\n".join(__doc__.splitlines()[1:]))
    ap.add_argument('inputs', nargs='+',
                    help="run dir(s) (runs/<descriptor>), folder(s) of .h5, file(s) or "
                         "quoted glob(s)")
    ap.add_argument('-o', '--out_dir', default=None,
                    help="output folder (default ./lifetime_offline_<timestamp>)")
    ap.add_argument('-E', '--efield', default='db',
                    help="drift field in V/cm for every file, or 'db' (default): each "
                         "file's cathode HV from runs/<run>/run_db.sqlite x "
                         f"{HV_TO_EFIELD:g}")
    ap.add_argument('--efield_fallback', type=float, default=DEFAULT_EFIELD,
                    help="with -E db: field for files with no HV in the run DB "
                         f"(default {DEFAULT_EFIELD:g})")
    ap.add_argument('--bin_size', type=int, default=100,
                    help="tracks per lifetime point (default 100), per class")
    ap.add_argument('--group_by', choices=('tracks', 'file'), default='tracks')
    ap.add_argument('--min_tracks', type=int, default=1)
    g = ap.add_argument_group('clustering (DBSCAN on x, y, t/6.5 with t in ticks)')
    g.add_argument('--eps_pitch', type=float, default=None,
                   help="DBSCAN eps in pixel pitches (pitch from the channel map); "
                        f"default = {DEFAULT_EPS_MM:g} mm")
    g.add_argument('--eps_mm', type=float, default=None,
                   help="DBSCAN eps in mm (overrides --eps_pitch)")
    g.add_argument('--min_samples', type=int, default=DEFAULT_MIN_SAMPLES,
                   help=f"DBSCAN min_samples (default {DEFAULT_MIN_SAMPLES})")
    g = ap.add_argument_group('track selection')
    g.add_argument('--min_pixels', type=int, default=DEFAULT_MIN_PIXELS,
                   help="drop tracks covering fewer distinct pixels (single-pixel "
                        f"columns); 0 = off (default {DEFAULT_MIN_PIXELS})")
    g.add_argument('--max_pix_dist', type=float, default=DEFAULT_MAX_PIX_DIST,
                   help="drop tracks whose farthest pixel is more than this many mm "
                        "from the track skeleton (delta rays, showers); 0 = off "
                        f"(default {DEFAULT_MAX_PIX_DIST:g})")
    g.add_argument('--max_bend_deg', type=float, default=DEFAULT_MAX_BEND,
                   help="drop tracks whose skeleton changes direction by more than "
                        "this many degrees (measured over 30 mm each side); 0 = off "
                        f"(default {DEFAULT_MAX_BEND:g})")
    g.add_argument('--t0_lo', type=float, default=DEFAULT_T0_WIN[0],
                   help="anode-crossing: min t_min - t0 [us] (default %(default)s)")
    g.add_argument('--t0_hi', type=float, default=DEFAULT_T0_WIN[1],
                   help="anode-crossing: max t_min - t0 [us] (default %(default)s)")
    g.add_argument('--anode_min_span_us', dest='anode_min_span', type=float,
                   default=DEFAULT_ANODE_MIN_SPAN,
                   help="anode-crossing: min drift span [us] (default %(default)s)")
    g.add_argument('--trig_rows', type=int, default=DEFAULT_TRIG_ROWS,
                   help="look for a cluster's light trigger within this many packets "
                        "in the file stream (default %(default)s)")
    g.add_argument('--dqdx', choices=('skeleton', 'pitch'), default='skeleton',
                   help="dQ/dx path: length of the track skeleton in each drift bin, "
                        "or the straight-line pitch (default skeleton)")
    g.add_argument('--min_per_bin', type=int, default=DEFAULT_MIN_PER_BIN,
                   help="leave drift bins with fewer tracks than this out of each fit "
                        "(default %(default)s)")
    g.add_argument('--skip_first_bins', type=int, default=0,
                   help="leave the first N drift bins that hold data out of each "
                        f"lifetime-point fit ({pc.N_BINS} bins over the full drift; "
                        "default 0)")
    g.add_argument('--skip_last_bins', type=int, default=0,
                   help="leave the last N drift bins that hold data out of each "
                        "lifetime-point fit (default 0)")
    g.add_argument('--train_q', choices=ht.TRAIN_ESTIMATORS, default='sum',
                   help="charge of a pixel's hit train (hits <= %g us apart): sum = every "
                        "hit; incr = reset-aware segments (readings are cumulative); max / "
                        "last = one reading per train (default sum)" % ht.TRAIN_GAP_US)
    g.add_argument('--skel_seg_mm', type=float, default=tsk.DEFAULT_SEG_MM,
                   help="skeleton piece length along the track [mm] (default %(default)s)")
    ap.add_argument('--file_seconds', default='auto',
                    help="spread each file's tracks/clusters over this many seconds; "
                         "'auto' = gap to the next file in the same run (default)")
    ap.add_argument('--dt_mode', choices=('lifetime', 'window', 'file'), default='lifetime',
                    help="dT slices follow the lifetime points, fixed windows, or one per file")
    ap.add_argument('--dt_window', type=float, default=30.0,
                    help="slice width in minutes for --dt_mode window (default 30)")
    ap.add_argument('--dt_max_us', type=float, default=300.0)
    ap.add_argument('--dt_bins', type=int, default=150)
    ap.add_argument('--min_age', type=float, default=120.0,
                    help="skip files modified less than this many seconds ago")
    ap.add_argument('--exclude_pixels', default=None,
                    help="hot-pixel JSON {basename: [\"chip-ch\", ...]} used instead of "
                         "the run DB tags")
    ap.add_argument('--no_hot_pixels', action='store_true')
    ap.add_argument('--max_tau_ms', type=float, default=None)
    g = ap.add_argument_group('trend fit of lifetime vs time')
    g.add_argument('--trend_window', nargs=2, metavar=('START', 'END'), default=None,
                   help='fit the lifetime points between these times (unix seconds or '
                        '"YYYY-mm-dd HH:MM[:SS]") and draw it on lifetime_vs_time.png')
    g.add_argument('--trend_model', choices=ltr.MODELS + ('best',), default='best',
                   help='trend shape; "best" = lowest AIC per class (default)')
    g.add_argument('--trend_class', choices=CLASSES, default='all',
                   help='class whose trend fit is drawn bold / in the legend')
    ap.add_argument('--channelmap', default=qp.DEFAULT_CHANNELMAP)
    ap.add_argument('-j', '--jobs', type=int, default=0,
                    help="worker processes for parsing files not yet in the cache; "
                         f"0 = all cores but two ({default_jobs()} here), 1 = serial")
    args = ap.parse_args()

    try:
        os.nice(10)
    except (OSError, AttributeError):
        pass

    out_dir = args.out_dir or f"lifetime_offline_{datetime.now():%Y%m%d_%H%M%S}"
    check_out_dir(out_dir)
    cache_dir = os.path.join(out_dir, "cache")
    os.makedirs(cache_dir, exist_ok=True)

    runs = resolve_inputs(args.inputs)
    if not runs:
        sys.exit("No input files found.")
    cmap_table = cmap_to_table(qp.load_channelmap(args.channelmap))
    pitch = pixel_pitch_mm(cmap_table)
    eps_mm = (args.eps_mm if args.eps_mm is not None else
              args.eps_pitch * pitch if args.eps_pitch is not None else DEFAULT_EPS_MM)
    if args.efield != 'db':
        try:
            args.efield = float(args.efield)
        except ValueError:
            sys.exit(f"-E must be a number in V/cm or 'db', not {args.efield!r}")
    hv_cache, fields = {}, {}
    for _, run_dir, files in runs:
        for f in files:
            fields[f] = file_efield(os.path.basename(f), run_dir, args.efield,
                                    args.efield_fallback, hv_cache)
    by_e = {}
    for e, hv, src in fields.values():
        by_e.setdefault((e, hv, src), 0)
        by_e[(e, hv, src)] += 1
    for (e, hv, src), n in sorted(by_e.items(), key=lambda kv: kv[0][0]):
        why = {"run DB": f"HV {hv} in run DB", "manual": "-E",
               "fallback": f"no HV in run DB ({hv!r}), fallback"}[src]
        print(f"E = {e:g} V/cm for {n} file(s) ({why})")
    # One drift-time grid for every file: the lowest field (longest drift), so that no
    # file's tracks run off the end of it when the HV changed during a run.
    efield = min(e for e, _, _ in fields.values())
    if len({e for e, _, _ in fields.values()}) > 1:
        print(f"[WARN] the drift field differs between files; dQ/dx is binned on the "
              f"E = {efield:g} V/cm drift-time grid, each file keeps its own drift "
              f"velocity and AC window.")
    cfg = dict(default_cfg(efield), eps_mm=float(eps_mm),
               min_samples=int(args.min_samples), trig_rows=int(args.trig_rows),
               seg_mm=float(args.skel_seg_mm))
    _, dtm, dtr = pc.drift_params(efield)
    ac_win = (dtm - dtr, dtm + dtr)
    print(f"E = {efield:g} V/cm -> full drift {dtm:.1f} us, AC window "
          f"{ac_win[0]:.1f}-{ac_win[1]:.1f} us")
    print(f"DBSCAN eps = {eps_mm:.2f} mm ({eps_mm / pitch:.2f} x {pitch:.2f} mm pitch), "
          f"min_samples = {args.min_samples}; anode window t_min - t0 in "
          f"[{args.t0_lo:g}, {args.t0_hi:g}] us; dQ/dx: {args.dqdx}")

    global_excl = None
    if args.no_hot_pixels:
        global_excl = {}
    elif args.exclude_pixels:
        global_excl = lvt.load_exclude_pixels(args.exclude_pixels)
    db_cache, snap_cache = {}, {}

    # Parse every file that is not cached yet in parallel; the loop below then only
    # reads caches, in file order, so the output is identical to a serial run.
    n_workers = args.jobs if args.jobs > 0 else default_jobs()
    failed, parsed = {}, set()
    if n_workers > 1:
        todo, now = [], time.time()
        for label, run_dir, files in runs:
            for f in files:
                if (lvt.parse_timestamp(f) is None
                        or now - os.path.getmtime(f) < args.min_age):
                    continue
                excl, _, _ = file_hot_pixels(os.path.basename(f), run_dir, db_cache,
                                             snap_cache, global_excl)
                fcfg = file_cfg(cfg, fields[f][0])
                cp = cache_path(cache_dir, f, lvt.excl_hash(excl), fcfg)
                if not os.path.isfile(cp):
                    todo.append((f, cmap_table, excl, fcfg, cp))
        if len(todo) > 1:
            failed = parse_parallel(todo, min(n_workers, len(todo)))
            parsed = {j[0] for j in todo} - set(failed)

    all_tracks, cand_rows = [], []
    cl = {'time': [], 'span': [], 'file_idx': [], 'nhit': [], 't0_dt': []}
    files_info, runs_info = [], []
    gseq = 0
    now = time.time()
    for label, run_dir, files in runs:
        stamped = sorted((ts.timestamp(), f) for f in files
                         if (ts := lvt.parse_timestamp(f)) is not None)
        if not stamped:
            continue
        gaps = np.diff([s for s, _ in stamped])
        typ_gap = float(np.median(gaps)) if gaps.size else 0.0
        _, src, _ = file_hot_pixels(os.path.basename(stamped[0][1]), run_dir,
                                    db_cache, snap_cache, global_excl)
        runs_info.append({'label': label, 'start': stamped[0][0],
                          'run_dir': os.path.abspath(run_dir) if run_dir else None,
                          'hot_source': src})
        print(f"[{label}] {len(stamped)} file(s), hot pixels from: {src}")
        for k, (ft, f) in enumerate(stamped):
            name = os.path.basename(f)
            if now - os.path.getmtime(f) < args.min_age:
                print(f"  SKIP (modified < {args.min_age:g} s ago, may still be "
                      f"written): {name}")
                continue
            fsec = ((gaps[k] if k < gaps.size else typ_gap)
                    if args.file_seconds == 'auto' else float(args.file_seconds))
            excl, src, in_db = file_hot_pixels(name, run_dir, db_cache, snap_cache,
                                               global_excl)
            fe, fhv, fsrc = fields[f]
            fcfg = file_cfg(cfg, fe)
            cp = cache_path(cache_dir, f, lvt.excl_hash(excl), fcfg)
            got = cache_load(cp)
            tag = "parsed" if f in parsed else "cached"
            if got is None and f in failed:
                print(f"  SKIP ({failed[f]}): {name}")
                continue
            if got is None:
                try:
                    hits = read_file(f, cmap_table, excl)
                except Exception as exc:
                    print(f"  SKIP (read failed: {exc}): {name}")
                    continue
                res = analyse_file(hits, fcfg)
                info = {'n_hits': int(hits['x'].size), 'dropped': hits['dropped'],
                        'n_triggers': int(hits['trig_ts'].size),
                        'pps': hits['pps']}
                cache_save(cp, res, info)
                got = (res, info)
                tag = "parsed"
            res, info = got
            fidx = len(files_info)
            count = {'ac': 0, 'anode': 0}
            cut = {'pixels': 0, 'quality': 0, 'bend': 0}
            for tr in res['cands']:
                cls, reason = classify(tr, args)
                if cls is None:
                    continue
                cand_rows.append((fidx, tr['file_seq'], CLASS_CODE[cls], reason,
                                  tr['npx'], tr['max_pix_dist'], tr['n_far_pix'],
                                  tr['t0_dt'], tr['span'], tr['max_bend_deg']))
                if reason:
                    cut[REASON[reason]] += 1
                    continue
                count[cls] += 1
                tr['cls'] = cls
                tr['time_s'] = ft + tr['frac'] * fsec
                tr['seq'] = gseq
                tr['file_idx'] = fidx
                tr['run_idx'] = len(runs_info) - 1
                gseq += 1
                all_tracks.append(tr)
            spans = res['spans']
            files_info.append({
                'name': name, 'path': f, 'run': label, 'time_s': ft,
                'efield': fe, 'hv': fhv, 'efield_source': fsrc,
                'hot_source': src, 'in_db': in_db,
                'hot_pixels': sorted(f"{a}-{b}" for a, b in excl),
                'dropped': info['dropped'], 'n_dropped': sum(info['dropped'].values()),
                'n_hits': info['n_hits'], 'n_clusters': int(spans.size),
                'n_triggers': info.get('n_triggers', 0),
                'n_matched': int(np.isfinite(res['t0_dt']).sum()),
                'n_ac': count['ac'], 'n_anode': count['anode'],
                'n_cut_pixels': cut['pixels'], 'n_cut_quality': cut['quality'],
                'n_cut_bend': cut['bend'],
                # kept for older GUI pages / tables
                'n_ac_cut': cut['pixels'] + cut['quality'] + cut['bend']})
            cl['time'].append(ft + res['pos'] * fsec)
            cl['span'].append(spans)
            cl['file_idx'].append(np.full(spans.size, fidx, 'i4'))
            cl['nhit'].append(res['nhit'])
            cl['t0_dt'].append(res['t0_dt'])
            hot = (f", {len(excl)} hot px -{sum(info['dropped'].values())} hits"
                   if excl else "")
            cuts = (f" (cut: {cut['pixels']} px, {cut['quality']} shape, "
                    f"{cut['bend']} bend)" if any(cut.values()) else "")
            print(f"  {datetime.fromtimestamp(ft):%Y-%m-%d %H:%M:%S}  "
                  f"{spans.size:7d} clusters  {files_info[-1]['n_matched']:6d} t0  "
                  f"{count['ac']:4d} AC  {count['anode']:4d} anode{cuts}  [{tag}{hot}]",
                  flush=True)

    if not cl['span']:
        sys.exit("No files were analysed.")
    clusters = {k: np.concatenate(v) for k, v in cl.items()}
    names = ('file_idx', 'file_seq', 'cls', 'reason', 'npx', 'max_pix_dist',
             'n_far_pix', 't0_dt', 'span', 'max_bend_deg')
    cr = np.array(cand_rows, 'f8') if cand_rows else np.zeros((0, len(names)))
    cands = {n: cr[:, i] for i, n in enumerate(names)}
    for n in ('file_idx', 'file_seq', 'cls', 'reason', 'npx', 'n_far_pix'):
        cands[n] = cands[n].astype('i8')

    n_hot = sum(1 for fi in files_info if fi['hot_pixels'])
    tot = {c: sum(fi[f'n_{c}'] for fi in files_info) for c in ('ac', 'anode')}
    ncp = sum(fi['n_cut_pixels'] for fi in files_info)
    ncq = sum(fi['n_cut_quality'] for fi in files_info)
    ncb = sum(fi['n_cut_bend'] for fi in files_info)
    nm = int(np.isfinite(clusters['t0_dt']).sum())
    print(f"\nTotal: {clusters['span'].size} clusters ({nm} matched to a light "
          f"trigger); tracks: {tot['ac']} AC + {tot['anode']} anode-crossing; cut: "
          f"{ncp} < {args.min_pixels} pixels, {ncq} far pixels > "
          f"{args.max_pix_dist:g} mm, {ncb} bend > {args.max_bend_deg:g} deg; hot pixels removed in {n_hot}/{len(files_info)} "
          f"file(s).")

    skip_bins = (max(0, args.skip_first_bins), max(0, args.skip_last_bins))
    if any(skip_bins):
        print(f"Fits leave out the first {skip_bins[0]} and last {skip_bins[1]} "
              f"populated drift bin(s) of each point.")
    series = {}
    for cls in CLASSES:
        trs = class_tracks(all_tracks, cls)
        gkey = 'group_' + cls
        for tr in all_tracks:
            tr.setdefault(gkey, -1)
        series[cls] = (build_series_by_run(trs, args.bin_size, efield,
                                           args.min_tracks, args.group_by, args.dqdx,
                                           gkey, args.min_per_bin, args.train_q,
                                           skip_bins)
                       if len(trs) >= 2 else [])
        for i, p in enumerate(series[cls], 1):
            pe = p['tau_err_pos_ms']
            print(f"  {cls:5s} point {i:3d}: "
                  f"{datetime.fromtimestamp(p['time_s']):%m-%d %H:%M:%S}  tau = "
                  f"{p['tau_ms']:.3f} +{'inf' if not np.isfinite(pe) else f'{pe:.3f}'}"
                  f" -{p['tau_err_neg_ms']:.3f} ms  ({p['n_tracks']} tracks)")
    all_tracks.sort(key=lambda t: (t['time_s'], t['seq']))
    if not any(series.values()):
        print("[WARN] no lifetime points could be fit -- dT histograms only.")

    meta = {'efield': efield, 'efield_arg': args.efield,
            'efield_fallback': args.efield_fallback,
            'efields': sorted({fi['efield'] for fi in files_info}),
            'bin_size': args.bin_size, 'seg_mm': float(args.skel_seg_mm),
            'group_by': args.group_by, 'min_tracks': args.min_tracks,
            'file_seconds': args.file_seconds, 'ac_win': list(ac_win),
            'channelmap': os.path.abspath(args.channelmap),
            'pixel_pitch_mm': pitch, 'eps_mm': eps_mm, 'eps_pitch': eps_mm / pitch,
            'min_samples': args.min_samples, 'cfg': cfg,
            'min_pixels': args.min_pixels, 'max_pix_dist': args.max_pix_dist,
            'max_bend_deg': args.max_bend_deg, 'n_cut_bend': ncb,
            'quality_rule': {'far_mm': FAR_MM, 'min_far_pix': MIN_FAR_PIX,
                             'max_far_q_frac': MAX_FAR_Q_FRAC},
            't0_win': [args.t0_lo, args.t0_hi], 'anode_min_span': args.anode_min_span,
            'trig_rows': args.trig_rows, 'dqdx': args.dqdx,
            'min_per_bin': args.min_per_bin, 'train_q': args.train_q,
            'skip_bins': list(skip_bins),
            'n_tracks_cut': ncp + ncq + ncb, 'n_cut_pixels': ncp, 'n_cut_quality': ncq,
            'n_ac': tot['ac'], 'n_anode': tot['anode'], 'n_matched': nm,
            'inputs': args.inputs, 'runs': runs_info,
            'n_files': len(files_info), 'n_tracks': len(all_tracks),
            'n_clusters': int(clusters['span'].size),
            'generated': datetime.now().isoformat(timespec='seconds')}
    save_state(out_dir, meta, files_info, all_tracks, series, clusters, cands)
    state = load_state(out_dir)
    excl = load_exclusions(out_dir)
    if excl['tracks'] or excl['points']:
        print(f"Applying saved exclusions: {len(excl['tracks'])} track(s), "
              f"{len(excl['points'])} point(s).")
    trend = None
    if args.trend_window:
        lo_s, hi_s = (_parse_when(v) for v in args.trend_window)
        trend = {'t_lo': lo_s, 't_hi': hi_s, 'model': args.trend_model}
    view, _ = render_outputs(state, excl, args.dt_mode, args.dt_window, args.dt_max_us,
                             args.dt_bins, args.max_tau_ms, args.trend_class, trend)
    print_equations()
    if trend:
        print_trends(os.path.join(out_dir, "trend_fit.json"))
    print(f"\n{len(view['edges']) - 1} dT slice(s) ({view['dt_mode']}). "
          f"Outputs in {out_dir}/")


def _parse_when(v):
    """Unix seconds or a local 'YYYY-mm-dd HH:MM[:SS]' / ISO time -> unix seconds."""
    try:
        return float(v)
    except ValueError:
        return datetime.fromisoformat(v.replace(' ', 'T')).timestamp()


def print_equations():
    """The fit equations, printed once with the results."""
    print("\nFit equations:")
    print(f"  lifetime point : median dQ/dx per drift bin fitted with {pc.FIT_FORMULA},"
          " chi2 with the bin errors as absolute; tau errors from MINOS (delta chi2 = 1);"
          " --skip_first_bins / --skip_last_bins drop populated bins at either end")
    for m in ltr.MODELS:
        print(f"  trend {m:9s}: {ltr.FORMULA[m]}   ({ltr.MODEL_LABEL[m]})")
    print("  trend fits: t in hours from the window start; chi2 with the side-correct "
          "asymmetric tau error; AIC = chi2 + 2k; band = ±1 sigma from the parameter "
          "covariance (sigma_f^2 = J C J^T)")


def print_trends(path):
    with open(path) as fh:
        d = json.load(fh)
    print(f"\nTrend fit {_fmt(d['t_lo_s'])} .. {_fmt(d['t_hi_s'])} "
          f"(t in hours from the window start):")
    for cls, r in d['fits'].items():
        for m, f in r['fits'].items():
            if f['status'] != 'ok':
                print(f"  {cls:6s} {m:8s} {f['status']} ({f['n_points']} points)")
                continue
            ps = ", ".join(f"{q['name']}={q['value']:.4g}±{q['error']:.2g} {q['unit']}"
                           for q in f['params'])
            print(f"  {cls:6s} {m:8s} {ps}  chi2/ndf={f['chi2']:.1f}/{f['ndf']}  "
                  f"AIC={f['aic']:.1f}{'  <- best' if f['best'] else ''}")
            if f.get('derived'):
                print("  " + " " * 16 + ", ".join(
                    f"{q['name']}~{q['value']:.3g}±{q['error']:.2g} {q['unit']}"
                    for q in f['derived']))


if __name__ == '__main__':
    main()
