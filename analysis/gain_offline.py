#!/usr/bin/env python3
"""Per-pixel gain from the lifetime analysis' own track sample (track-only mode).

Adapted from the ndlar gain pipeline vendored in ``analysis/gain/``
(``anode_pixel_dqdx.py`` + ``combine_pixel_gains.py``, physics from ``gain_core.py``)
to run on a ``lifetime_offline.py`` results folder instead of CATS_analyzer outputs:

  * tracks   -- the anode-crossing and/or anode-cathode tracks that passed the lifetime
                selection (pixel, skeleton-quality and bend cuts), minus any tracks /
                points removed in the GUI. Nothing is re-parsed.
  * pedestal -- per pixel, from the run's ``pedestal_runs/*recursive-pedestal*.h5``
                (the lifetime fit keeps its flat 78-ADC pedestal; only gain uses this).
  * geometry -- dx of a pixel = length of the track **skeleton** inside the pixel's
                column (so it follows bends), instead of a straight SVD line.
  * measurement -- for pixels at the anode end (drift ~ 0, no attachment loss):
                ratio = (Q [mV] / dx [mm]) / expected MIP dQ/dx [ke-/mm]  ->  mV/ke-.
  * combine  -- no pulser yet, so r_i = 1: a per-chip (or global) scale
                S = kappa * median(ratio), kappa = peak/median of the pooled ratios.
                Pixels with several measurements also get a track-only gain t_i,
                and pulls of t_i vs S show how much pixel-to-pixel spread a pulser
                scan would still have to supply.

    python3 analysis/gain_offline.py <lifetime_out_dir> [--cls both|anode|ac] ...

Read-only on runs/; writes only to <lifetime_out_dir>/gain/.
"""
import argparse
import csv
import glob
import json
import os
import sys
from datetime import datetime

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "gain"))
import gain_core as gc              # noqa: E402  (vendored, unmodified)
import lifetime_offline as lo       # noqa: E402
import purity_core as pc            # noqa: E402
import quick_purity as qp           # noqa: E402
import track_skeleton as tsk        # noqa: E402

METHODS = ('center', 'all', 'start_hit', 'segment', 'track_pieces', 'track')
TRACK_METHODS = ('track_pieces', 'track')    # whole track: always lifetime-corrected
FLAT_DX_METHODS = ('segment',) + TRACK_METHODS   # dx ~ seg_mm: no linearity test
TRACK_MIN_PIECES = 5      # 'track': pieces needed for one per-track value
TRACK_MAX_SPREAD = 3.0    # 'track': skip if piece q84/q16 exceeds this (shower, pile-up)
HIT_SETS = ('core', 'all')         # charge from the skeleton's core hits, or every hit
CLASS_SETS = {'both': ('anode', 'ac'), 'anode': ('anode',), 'ac': ('ac',)}
FLAT_PED_ADC = pc.PEDESTAL_ADC          # what lifetime_offline subtracted (78)
ADC_SAT = gc.ADC_MAX                    # raw dataword >= 255 -> saturated
F_SAT, F_PEDMISS = 1, 2

# Recombination (charge surviving recombination, R = Q*W / dE):
#   birks  -- ICARUS (NIM A523 (2004) 275): R = A / (1 + k*(dE/dx)/(rho*E)),
#             A = 0.800, k = 0.0486 (kV/cm)(g/cm^2)/MeV
#   modbox -- ArgoNeuT (JINST 8 P08005): R = ln(alpha + xi)/xi, xi = beta*(dE/dx)/(rho*E),
#             alpha = 0.93, beta = 0.212 (gain_core's default)
RECOMB_MODELS = ('birks', 'modbox')
BIRKS_A, BIRKS_K = 0.800, 0.0486
MODBOX_ALPHA, MODBOX_BETA = 0.93, 0.212
LAR_RHO, W_ION_EV = 1.396, 23.6


def recombination(dedx_mev_cm, efield_v_cm, model='birks'):
    """Fraction of ionisation charge that survives recombination."""
    dedx = np.asarray(dedx_mev_cm, dtype=float)
    E = efield_v_cm / 1000.0                                  # kV/cm
    if model == 'birks':
        return BIRKS_A / (1.0 + BIRKS_K * dedx / (LAR_RHO * E))
    if model == 'modbox':
        return gc.modbox_recombination(dedx, efield_v_cm, MODBOX_ALPHA, MODBOX_BETA)
    raise ValueError(f"unknown recombination model {model!r}")


def expected_mip_dqdx(dx_mm, efield_v_cm, p_gev=4.0, model='birks'):
    """Expected most-probable dQ/dx [ke-/mm] at the anode for a muon over dx_mm:
    gain_core's Landau-Vavilov MPV dE/dx times the chosen recombination."""
    dedx = gc.mip_mpv_dedx(dx_mm, p_gev)
    return dedx * 1e6 * recombination(dedx, efield_v_cm, model) / W_ION_EV / 1e4


def dedx_from_dqdx(dqdx_e_cm, efield_v_cm, model='birks'):
    """Invert the recombination model: collected dQ/dx [e-/cm] -> dE/dx [MeV/cm].

    Birks saturates at dQ/dx = A*rho*E/(k*W); above it there is no solution (nan)."""
    q = np.asarray(dqdx_e_cm, dtype=float) * W_ION_EV * 1e-6        # MeV/cm before recomb.
    rE = LAR_RHO * efield_v_cm / 1000.0
    if model == 'birks':
        den = BIRKS_A - BIRKS_K * q / rE
        with np.errstate(divide='ignore', invalid='ignore'):
            return np.where(den > 0, q / den, np.nan)
    if model == 'modbox':
        return (np.exp(MODBOX_BETA * q / rE) - MODBOX_ALPHA) * rE / MODBOX_BETA
    raise ValueError(f"unknown recombination model {model!r}")

DEFAULTS = dict(cls='both', method='center', anode_window_us={'anode': 5.0, 'ac': 3.0},
                trig_tol_us=0.5, charge='pixel', min_chord_mm=3.0, center_dmax_mm=2.2,
                center_k=1, max_pixel_z_mm=7.5, lifetime='off', lifetime_us=None,
                muon_p_gev=4.0, recomb='birks', train_q='sum', train_gap_us=3.5,
                scale='chip', min_chip_n=15, n_val=3, pedestal=None,
                n_boot=300, hits='core', seg_max_drift_us=10.0, seg_min_chip_frac=0.8,
                rr_bin_mm=20.0, rr_edge_mm=15.0, rr_cathode_us=10.0, efield_v_cm=None,
                fid_xy_mm=0.0, drift_min_cm=None, drift_max_cm=None)


# ------------------------------------------------------------ stopping-muon curve
def _bethe_mean_dedx(t_mev):
    """Mean (Bethe) dE/dx [MeV/cm] of a muon of kinetic energy t_mev in LAr."""
    m, me = gc._MMU_MEV, gc._ME_MEV
    gam = 1.0 + t_mev / m
    bg2 = gam ** 2 - 1.0
    b2 = bg2 / gam ** 2
    wmax = 2 * me * bg2 / (1 + 2 * gam * me / m + (me / m) ** 2)
    delta = gc._density_effect(np.sqrt(bg2))
    return (gc._K_MEV * gc._LAR_Z_OVER_A * gc._LAR_RHO / b2 *
            (0.5 * np.log(2 * me * bg2 * wmax / gc._LAR_I_MEV ** 2) - b2 - delta / 2))


_RANGE_TABLE = None


def _range_table():
    """(CSDA range [mm], kinetic energy [MeV]) of a muon in LAr, from 1 MeV up."""
    global _RANGE_TABLE
    if _RANGE_TABLE is None:
        t = np.geomspace(1.0, 2.0e4, 4000)
        inv = 1.0 / np.array([_bethe_mean_dedx(x) for x in t])          # cm/MeV
        r_cm = np.concatenate([[0.0], np.cumsum(0.5 * (inv[1:] + inv[:-1]) * np.diff(t))])
        _RANGE_TABLE = (r_cm * 10.0, t)
    return _RANGE_TABLE


def stopping_muon_dedx(rr_mm, dx_mm, p_floor_gev=0.03):
    """Expected (most probable) dE/dx [MeV/cm] of a stopping muon at residual range
    rr_mm, sampled over dx_mm: kinetic energy from the CSDA range (mean Bethe), then
    the Landau-Vavilov MPV at that momentum (the same formula the MIP gain uses).
    Below ~1 cm the Landau-Vavilov MPV is only approximate."""
    r, t = _range_table()
    tk = np.interp(np.asarray(rr_mm, 'f8'), r, t)
    p = np.sqrt(tk ** 2 + 2 * tk * gc._MMU_MEV) / 1000.0
    return np.array([float(gc.mip_mpv_dedx(dx_mm, max(pp, p_floor_gev))) for pp in np.ravel(p)])


def stopping_muon_dqdx(rr_mm, dx_mm, efield_v_cm, model='birks'):
    """Expected collected dQ/dx [ke-/mm] of a stopping muon (recombination applied)."""
    de = stopping_muon_dedx(rr_mm, dx_mm)
    return de * 1e6 * recombination(de, efield_v_cm, model) / W_ION_EV / 1e4


def settings(**kw):
    """DEFAULTS updated with the non-None keyword values (window may be a number)."""
    s = json.loads(json.dumps(DEFAULTS))
    for k, v in kw.items():
        if v is None or v == '':
            continue
        if k == 'anode_window_us' and not isinstance(v, dict):
            v = {'anode': float(v), 'ac': float(v)}
        s[k] = v
    return s


# ------------------------------------------------------------------------ pedestals
_PED_CACHE = {}


def find_pedestal(run_dir, t_first=None):
    """Newest recursive-pedestal .h5 in run_dir/pedestal_runs taken before t_first
    (by mtime), else the newest one; None if the run has none."""
    cands = sorted(glob.glob(os.path.join(run_dir, "pedestal_runs", "*recursive-pedestal*.h5")),
                   key=os.path.getmtime)
    if not cands:
        return None
    if t_first is not None:
        before = [p for p in cands if os.path.getmtime(p) <= t_first]
        if before:
            return before[-1]
    return cands[-1]


def load_pedestal(path):
    """{pixel key (chip*64+ch): pedestal ADC} from a raw pedestal packet file
    (gain_core.pedestals_from_adc: mean within +-3 ADC of each pixel's mode).
    Opened read-only, without HDF5 file locking; cached by (path, mtime)."""
    import h5py
    key = (path, os.path.getmtime(path))
    if key in _PED_CACHE:
        return _PED_CACHE[key]
    os.environ.setdefault('HDF5_USE_FILE_LOCKING', 'FALSE')
    with h5py.File(path, 'r', locking=False) as f:
        p = f['packets'][:]
    m = (p['packet_type'] == 0) & (p['valid_parity'] == 1)
    keys = p['chip_id'][m].astype(np.int64) * 64 + p['channel_id'][m].astype(np.int64)
    uk, ped = gc.pedestals_from_adc(keys, p['dataword'][m])
    out = dict(zip(uk.tolist(), ped.tolist()))
    _PED_CACHE[key] = out
    return out


class PixelMap:
    """(x, y) mm of a hit -> pixel key, from the run's channel map."""

    def __init__(self, cmap_path):
        cmap = qp.load_channelmap(cmap_path)
        self.xy_to_key = {(round(x, 1), round(y, 1)): c * 64 + ch
                          for (c, ch), (x, y) in cmap.items()}
        self.key_to_xy = {c * 64 + ch: (x, y) for (c, ch), (x, y) in cmap.items()}

    def keys(self, hx, hy):
        return np.array([self.xy_to_key.get((round(float(a), 1), round(float(b), 1)), -1)
                         for a, b in zip(hx, hy)], dtype=np.int64)


# ------------------------------------------------------------------------- geometry
def extend_to_anode(poly, max_ext_mm=5.0):
    """Extend the skeleton's anode end (its lower-z end) straight down to z = 0.

    The skeleton starts at the earliest trunk hit, which sits a fraction of a
    microsecond (~1 mm) above the anode; without this the first pixel's chord
    would be cut short. The direction is taken over the first ~10 mm of track."""
    poly = np.asarray(poly, 'f8')
    if len(poly) < 2:
        return poly
    if poly[-1, 2] < poly[0, 2]:
        poly = poly[::-1]
    p0 = poly[0]
    if p0[2] <= 0:
        return poly
    s = np.concatenate([[0.0], np.cumsum(np.linalg.norm(np.diff(poly, axis=0), axis=1))])
    j = int(min(np.searchsorted(s, 10.0), len(poly) - 1))
    d = poly[j] - p0
    if d[2] <= 1e-6:
        return poly
    ext = p0[2] / d[2] * np.linalg.norm(d)
    if ext > max_ext_mm:
        return poly
    return np.vstack([p0 - d * (p0[2] / d[2]), poly])


def gain_skeleton(hx, hy, drift, v_mm_us, seg_mm=tsk.DEFAULT_SEG_MM):
    """Skeleton for the gain: ends not pinned to raw hits, extended to the anode.
    Returns (xyz (N, 3), poly (anode end first), core mask per hit)."""
    xyz = tsk.hits_xyz(hx, hy, drift, v_mm_us / 10.0)
    parts = tsk.skeleton_parts(xyz, seg_mm=seg_mm, pin_ends=False)
    return xyz, extend_to_anode(parts['poly']), parts['core']


def chord_in_box(poly, x0, x1, y0, y1, z0, z1):
    """Length [mm] of the polyline inside the box, and the largest z it reaches there
    (slab intersection per segment). Returns (length, z_end); z_end = nan if outside."""
    a, b = poly[:-1], poly[1:]
    d = b - a
    lo_b = np.array([x0, y0, z0])
    hi_b = np.array([x1, y1, z1])
    u_in = np.zeros(len(a))
    u_out = np.ones(len(a))
    for k in range(3):
        dk = d[:, k]
        par = np.abs(dk) < 1e-12
        with np.errstate(divide='ignore', invalid='ignore'):
            t1 = (lo_b[k] - a[:, k]) / dk
            t2 = (hi_b[k] - a[:, k]) / dk
        tmin = np.where(par, -np.inf, np.minimum(t1, t2))
        tmax = np.where(par, np.inf, np.maximum(t1, t2))
        outside = par & ((a[:, k] < lo_b[k]) | (a[:, k] > hi_b[k]))
        tmin = np.where(outside, np.inf, tmin)
        u_in = np.maximum(u_in, tmin)
        u_out = np.minimum(u_out, tmax)
    ok = u_out > u_in
    if not ok.any():
        return 0.0, np.nan
    seg = np.linalg.norm(d, axis=1)
    length = float(((u_out - u_in) * seg)[ok].sum())
    z_in = a[ok, 2] + u_in[ok] * d[ok, 2]
    z_out = a[ok, 2] + u_out[ok] * d[ok, 2]
    return length, float(max(z_in.max(), z_out.max()))


def xy_distance(px, py, poly, zmax, step=0.5):
    """2D distance from (px, py) to the part of the polyline with z <= zmax."""
    if len(poly) < 2:
        return np.inf
    _, pts = tsk.resample(poly, step)
    pts = pts[pts[:, 2] <= zmax]
    if not len(pts):
        return np.inf
    return float(np.min(np.hypot(pts[:, 0] - px, pts[:, 1] - py)))


# ----------------------------------------------------------------------- hit trains
# (see hit_trains.py; re-exported here for the GUI and scripts)
from hit_trains import (TRAIN_ESTIMATORS, TRAIN_LABEL, TRAIN_RESET_FRAC,  # noqa: E402,F401
                        TRAIN_GAP_US, hit_trains, train_charge)


# ---------------------------------------------------------------------- measurement
def anode_pixel_mask(first_drift_us, z_end_mm, window_us, trig_tol_us, zcap_mm, charge_mode):
    """Which candidate pixels count as "at the anode" (arrays, one entry per pixel).

    first_drift_us: drift time of the pixel's earliest hit (0 = anode)
    z_end_mm:       deepest z of the skeleton chord inside the pixel's column

    Timing: the earliest hit within [-trig_tol, window] of the anode.
    Depth (pixel mode): the track must leave the pixel's column by zcap
    (max_pixel_z_mm, default 7.5 mm; the ndlar script used 15). On a steep track
    the column collects charge over a long drift range, and induced charge and re-triggers after the ~2.8 us dead time
    pile onto a short chord, so Q/dx reads high. On Cold_cosmics_02 (center pick)
    z_end <= 7.5 mm moves the Q = a*dx + b offset from -1.35 to +0.19 mm and keeps
    96% of the measurements; a tighter time window alone changed little.
    """
    near = (first_drift_us >= -trig_tol_us) & (first_drift_us <= window_us)
    if charge_mode == 'pixel':
        return near & np.isfinite(z_end_mm) & (z_end_mm <= zcap_mm)
    return near


MEAS_FIELDS = ('track', 'cls', 'method', 'chip', 'channel', 'x', 'y', 'q_mv', 'dx_mm',
               'dqdx_mv_mm', 'expected_ke_mm', 'ratio', 'd_perp_mm', 'n_hits', 'z_end_mm',
               'first_drift_us', 'flags', 'run_idx')


def segment_pieces_for_gain(pieces, s):
    """Which skeleton pieces of one track count as gain measurements.

    ``pieces`` is in order along the skeleton starting at the anode end (pieces[0]
    touches the anode). Each piece is a dict:
      dx [mm]           piece length (~seg_mm)
      q [mV]            summed charge of the core hits projected onto it
      n                 number of those hits
      drift_min, drift_mean [us]   earliest / charge-weighted mean drift of its hits
      chip_frac         fraction of its charge on its dominant chip
      sat               any hit saturated
    Settings: s['seg_max_drift_us'], s['seg_min_chip_frac'].
    Returns a list of indices into ``pieces``.
    """
    # Not the far-end piece (the track may leave the active volume or stop inside
    # it), unless the track is a single piece. A piece needs most of its nominal
    # length and a few hits, its charge mostly on one chip, no saturation, and must
    # start near the anode (drift_min) so attachment stays small; deeper pieces
    # still need the lifetime correction (lifetime = fit).
    last = len(pieces) - 1 if len(pieces) > 1 else len(pieces)
    out = []
    for i, p in enumerate(pieces[:last]):
        if (p['n'] >= 3 and p['q'] > 0 and not p['sat']
                and np.isfinite(p['drift_min'])
                and p['drift_min'] <= s['seg_max_drift_us']
                and p['chip_frac'] >= s['seg_min_chip_frac']):
            out.append(i)
    return out


def segment_pieces(keys, q_mv, raw, pmiss, drift, xyz, poly, core, seg_mm):
    """Skeleton pieces with the attributes segment_pieces_for_gain() looks at."""
    good = keys >= 0
    pieces = []
    for p in tsk.segment_charge(xyz, q_mv, poly, core & good, seg_mm):
        idx = p['idx']
        if not len(idx) or p['q'] <= 0:
            pieces.append(dict(p, n=len(idx), drift_min=np.nan, drift_mean=np.nan,
                               chip_frac=0.0, sat=False, key=-1, pmiss=False))
            continue
        qi = np.clip(q_mv[idx], 0, None)
        w = qi.sum()
        ki = keys[idx]
        chips, inv = np.unique(ki // 64, return_inverse=True)
        qc = np.bincount(inv.ravel(), weights=qi)
        pk, pinv = np.unique(ki, return_inverse=True)
        pieces.append(dict(p, n=len(idx), drift_min=float(drift[idx].min()),
                           drift_mean=float((drift[idx] * qi).sum() / w) if w > 0
                           else float(drift[idx].mean()),
                           chip_frac=float(qc.max() / w) if w > 0 else 0.0,
                           sat=bool((raw[idx] >= ADC_SAT).any()),
                           key=int(pk[np.argmax(np.bincount(pinv.ravel(), weights=qi))]),
                           pmiss=bool(pmiss[idx].any())))
    return pieces


def segment_rows(tr, keys, q_mv, raw, pmiss, drift, xyz, poly, core, seg_mm, s,
                 efield, pmap_xy, method='segment'):
    """'segment' method: dQ/dx of whole skeleton pieces from their core hits.
    method='track_pieces': the same pieces along the whole track (no drift cut)."""
    pieces = segment_pieces(keys, q_mv, raw, pmiss, drift, xyz, poly, core, seg_mm)
    sel_s = dict(s, seg_max_drift_us=np.inf) if method == 'track_pieces' else s
    out = []
    for i in segment_pieces_for_gain(pieces, sel_s):
        p = pieces[i]
        if p['key'] < 0 or p['dx'] <= 0:
            continue
        exp_ke = float(expected_mip_dqdx(p['dx'], efield, s['muon_p_gev'], s['recomb']))
        dqdx = p['q'] / p['dx']
        x, y = pmap_xy.get(p['key'], (np.nan, np.nan))
        out.append(dict(track=tr['key'], cls=tr['cls'], method=method, chip=p['key'] // 64,
                        channel=p['key'] % 64, x=x, y=y, q_mv=p['q'], dx_mm=p['dx'],
                        dqdx_mv_mm=dqdx, expected_ke_mm=exp_ke, ratio=dqdx / exp_ke,
                        d_perp_mm=0.0, n_hits=p['n'],
                        z_end_mm=float(xyz[p['idx'], 2].max()),
                        first_drift_us=p['drift_min'],
                        flags=(F_SAT if p['sat'] else 0) | (F_PEDMISS if p['pmiss'] else 0),
                        run_idx=int(tr.get('run_idx', 0))))
    return out


def track_value(ratios):
    """One track's gain ratio from the ratios of its pieces along the whole track
    ('track' method) -> float, or None to skip the track.

    ``ratios``: numpy array of dQ/dx / expected MIP [mV/ke-], one per used 15 mm piece
    (lifetime-corrected, every drift depth, far-end piece excluded). Each is one
    Landau sample, so the array has a long high tail. combine() later multiplies the
    median over tracks by kappa (peak/median) taken from the pooled single pieces.
    """
    r = np.asarray(ratios, 'f8')
    r = r[np.isfinite(r) & (r > 0)]
    if len(r) < TRACK_MIN_PIECES:
        return None
    # median, not a truncated mean: the median over tracks of per-track medians estimates
    # the pooled piece median, which is what kappa (peak/median of the pieces) converts to
    # the MPV. A truncated mean would need its own, different kappa.
    med = float(np.median(r))
    # pieces scattered far more than a Landau allows -> shower / pile-up, skip the track
    q16, q84 = np.percentile(r, [16, 84])
    if q84 / max(q16, 1e-9) > TRACK_MAX_SPREAD:
        return None
    return med


def whole_track_rows(tr, keys, q_mv, raw, pmiss, drift, xyz, poly, core, seg_mm, s,
                     efield, pmap_xy):
    """'track_pieces' rows (every good piece of the whole track) and at most one
    'track' row (track_value() of those pieces' ratios)."""
    rows = segment_rows(tr, keys, q_mv, raw, pmiss, drift, xyz, poly, core, seg_mm, s,
                        efield, pmap_xy, method='track_pieces')
    if not rows:
        return rows
    v = track_value(np.array([r['ratio'] for r in rows], 'f8'))
    if v is None or not np.isfinite(v):
        return rows
    big = max(rows, key=lambda r: r['q_mv'])             # bookkeeping only
    q = float(sum(r['q_mv'] for r in rows))
    dx = float(sum(r['dx_mm'] for r in rows))
    rows.append(dict(big, method='track', q_mv=q, dx_mm=dx, dqdx_mv_mm=q / dx,
                     expected_ke_mm=float(np.mean([r['expected_ke_mm'] for r in rows])),
                     ratio=float(v), n_hits=int(sum(r['n_hits'] for r in rows)),
                     z_end_mm=float(max(r['z_end_mm'] for r in rows)),
                     first_drift_us=float(min(r['first_drift_us'] for r in rows)),
                     flags=int(np.bitwise_or.reduce([int(r['flags']) for r in rows]))))
    return rows


def measure_track(tr, keys, ped_adc, ped_med, s, v_mm_us, pitch, efield, tau_us=None,
                  seg_mm=tsk.DEFAULT_SEG_MM, pmap_xy=None, tau_track_us=None):
    """Anode-pixel measurements of one track -> list of dicts (all methods)."""
    cls = tr['cls']
    W = float(s['anode_window_us'][cls])
    drift = np.asarray(tr['drift'], 'f8')
    raw = np.asarray(tr['charge'], 'f8') + FLAT_PED_ADC          # back to dataword
    ped = np.array([ped_adc.get(int(k), np.nan) for k in keys])
    pmiss = ~np.isfinite(ped)
    ped = np.where(pmiss, ped_med, ped)
    q0 = train_charge((raw - ped) * gc.ADC_LSB_MV, drift, keys, s['train_q'],
                      s['train_gap_us'])
    life = np.exp(np.clip(drift, 0, None) / tau_us) if tau_us else 1.0
    q_mv = q0 * life
    hx, hy = np.asarray(tr['hx'], 'f8'), np.asarray(tr['hy'], 'f8')
    xyz, poly, core = gain_skeleton(hx, hy, drift, v_mm_us, seg_mm)
    if len(poly) < 2:
        return []
    if s['hits'] == 'core':
        q0 = np.where(core, q0, 0.0)
        q_mv = np.where(core, q_mv, 0.0)
    seg_out = segment_rows(tr, keys, q_mv, raw, pmiss, drift, xyz, poly, core, seg_mm, s,
                           efield, pmap_xy or {})
    # whole track: deep pieces need the lifetime correction whatever the setting
    tt = tau_track_us or tau_us
    q_tr = q0 * np.exp(np.clip(drift, 0, None) / tt) if tt else q_mv
    seg_out += whole_track_rows(tr, keys, q_tr, raw, pmiss, drift, xyz, poly, core, seg_mm,
                                s, efield, pmap_xy or {})
    zcap = s['max_pixel_z_mm'] if s['charge'] == 'pixel' else v_mm_us * W
    zbox = 1e6 if s['charge'] == 'pixel' else zcap
    zlim = max(zcap, v_mm_us * W)
    good = keys >= 0
    ukeys = np.unique(keys[good])
    half = pitch / 2.0
    rows = []
    first_all = np.array([drift[keys == k].min() for k in ukeys])
    cand = (first_all >= -s['trig_tol_us']) & (first_all <= W + 5.0)   # cheap pre-cut
    for k, fd, c in zip(ukeys, first_all, cand):
        if not c:
            continue
        m = keys == k
        px, py = float(hx[m][0]), float(hy[m][0])
        dx, zend = chord_in_box(poly, px - half, px + half, py - half, py + half, 0.0, zbox)
        sel = m if s['charge'] == 'pixel' else (m & (drift <= W))
        rows.append(dict(key=int(k), x=px, y=py, first=float(fd), dx=dx, zend=zend,
                         q=float(q_mv[sel].sum()), n=int(sel.sum()),
                         sat=bool((raw[sel] >= ADC_SAT).any()),
                         pmiss=bool(pmiss[m].any()),
                         dperp=xy_distance(px, py, poly, zlim)))
    if not rows:
        return seg_out
    first = np.array([r['first'] for r in rows])
    zend = np.array([r['zend'] for r in rows])
    dxs = np.array([r['dx'] for r in rows])
    ok = anode_pixel_mask(first, zend, W, s['trig_tol_us'], zcap, s['charge'])
    ok &= dxs >= s['min_chord_mm']
    ok &= np.array([r['n'] > 0 and r['q'] > 0 for r in rows])
    idx_ok = np.flatnonzero(ok)
    if not len(idx_ok):
        return seg_out
    picks = {'all': list(idx_ok)}
    dperp = np.array([rows[i]['dperp'] for i in idx_ok])
    cen = idx_ok[dperp <= s['center_dmax_mm']]
    if len(cen):
        order = np.lexsort((-dxs[cen], [rows[i]['dperp'] for i in cen]))
        picks['center'] = list(cen[order][:int(s['center_k'])])
    picks['start_hit'] = [i for i in idx_ok if rows[i]['first'] == first[idx_ok].min()][:1]
    out = []
    for meth, ids in picks.items():
        for i in ids:
            r = rows[i]
            exp_ke = float(expected_mip_dqdx(r['dx'], efield, s['muon_p_gev'], s['recomb']))
            dqdx = r['q'] / r['dx']
            out.append(dict(track=tr['key'], cls=cls, method=meth, chip=r['key'] // 64,
                            channel=r['key'] % 64, x=r['x'], y=r['y'], q_mv=r['q'],
                            dx_mm=r['dx'], dqdx_mv_mm=dqdx, expected_ke_mm=exp_ke,
                            ratio=dqdx / exp_ke, d_perp_mm=r['dperp'], n_hits=r['n'],
                            z_end_mm=r['zend'], first_drift_us=r['first'],
                            flags=(F_SAT if r['sat'] else 0) | (F_PEDMISS if r['pmiss'] else 0),
                            run_idx=int(tr.get('run_idx', 0))))
    return out + seg_out


# ----------------------------------------------------------------------- the sample
HIT_FIELDS = ('hx', 'hy', 'drift', 'charge')     # per-hit arrays of a lifetime track


def cuts_active(s):
    return bool(float(s.get('fid_xy_mm') or 0) > 0 or s.get('drift_min_cm') is not None
                or s.get('drift_max_cm') is not None)


def apply_cuts(trs, s, meta, min_hits=3):
    """Hit-level fiducial cuts -> (tracks, stats). Removes the charge of hits on pixels
    within ``fid_xy_mm`` of the pixel-plane edge (|x| or |y| > TILE_HALF_MM - margin) and
    of hits outside the drift-length window [drift_min_cm, drift_max_cm] (drift time x
    each track's drift velocity). Tracks left with < min_hits hits are dropped. Cut tracks
    are shallow copies; the lifetime results are not touched."""
    if not cuts_active(s):
        return trs, None
    lim = gc.TILE_HALF_MM - float(s.get('fid_xy_mm') or 0)
    dmin = s.get('drift_min_cm')
    dmax = s.get('drift_max_cm')
    out, n_hit, n_cut, q_tot, q_cut, n_drop = [], 0, 0, 0.0, 0.0, 0
    for tr in trs:
        hx, hy = np.asarray(tr['hx'], 'f8'), np.asarray(tr['hy'], 'f8')
        dcm = np.asarray(tr['drift'], 'f8') * track_field(tr, meta, s)[1] / 10.0
        keep = (np.abs(hx) <= lim) & (np.abs(hy) <= lim)
        if dmin is not None:
            keep &= dcm >= float(dmin)
        if dmax is not None:
            keep &= dcm <= float(dmax)
        q = np.clip(np.asarray(tr['charge'], 'f8'), 0, None)
        n_hit += len(keep)
        n_cut += int((~keep).sum())
        q_tot += float(q.sum())
        q_cut += float(q[~keep].sum())
        if keep.all():
            out.append(tr)
            continue
        if keep.sum() < min_hits:
            n_drop += 1
            continue
        t2 = dict(tr)
        for f in HIT_FIELDS:
            t2[f] = np.asarray(tr[f])[keep]
        out.append(t2)
    return out, {'n_hits': n_hit, 'n_hits_cut': n_cut, 'q_frac_cut': q_cut / q_tot if q_tot else 0.0,
                 'n_tracks_in': len(trs), 'n_tracks_dropped': n_drop,
                 'fid_xy_mm': float(s.get('fid_xy_mm') or 0), 'drift_min_cm': dmin,
                 'drift_max_cm': dmax}


def selected_tracks(state, excl, classes):
    """Lifetime tracks of the given classes, minus removed tracks and the tracks of
    removed lifetime points (same exclusions as the lifetime page)."""
    gone = set(excl.get('tracks', ()))
    dead = {}
    for c in ('ac', 'anode', 'all'):
        dead[c] = {k for k, p in enumerate(state['series'].get(c, []))
                   if p.get('key') in excl.get('points', ())}
    out = []
    for tr in state['tracks']:
        if tr['cls'] not in classes or tr['key'] in gone:
            continue
        if tr.get('group_' + tr['cls'], -1) in dead[tr['cls']] or \
                tr.get('group_all', -1) in dead['all']:
            continue
        out.append(tr)
    return out


def run_pedestals(state, override=None):
    """Per run index: (pedestal file, {key: ADC}, tile median)."""
    out = {}
    for i, r in enumerate(state['meta']['runs']):
        path = override or find_pedestal(r.get('run_dir', ''), r.get('start'))
        if path and os.path.isfile(path):
            ped = load_pedestal(path)
            out[i] = (path, ped, float(np.median(list(ped.values()))) if ped else FLAT_PED_ADC)
        else:
            out[i] = (None, {}, FLAT_PED_ADC)
    return out


def track_field(tr, meta, s=None):
    """(E [V/cm], drift velocity [mm/us]) of a track: the manual field ``s['efield_v_cm']``
    when set, else its own file's field when the lifetime results record one per file
    (HV read from the run DB), else meta's."""
    e = float((s or {}).get('efield_v_cm') or tr.get('efield') or meta['efield'])
    return e, pc.drift_params(e)[0] * 10.0


def class_tau_us(state, excl, cls, train_q='sum'):
    """Pooled lifetime [us] of one class from the lifetime results (all its tracks)."""
    meta = state['meta']
    trs = selected_tracks(state, excl, (cls,))
    _, _, fit = lo.fit_tracks(trs, meta['efield'], meta.get('dqdx', 'skeleton'),
                              meta.get('min_per_bin', 1), train_q, lo.meta_skip_bins(meta))
    if fit is None or not np.isfinite(fit.get('tau_us', np.nan)) or fit['tau_us'] <= 0:
        return None
    return float(fit['tau_us'])


def measure_all(state, excl, s):
    """All measurements for settings ``s`` -> (measurement dict of arrays, info)."""
    meta = state['meta']
    efield = meta['efield']
    v_cm, _, _ = pc.drift_params(efield)
    v_mm = v_cm * 10.0
    pitch = float(meta.get('pixel_pitch_mm') or gc.PITCH_MM)
    pmap = PixelMap(meta.get('channelmap', qp.DEFAULT_CHANNELMAP))
    peds = run_pedestals(state, s.get('pedestal'))
    classes = CLASS_SETS[s['cls']]
    seg_mm = float(meta.get('seg_mm') or tsk.DEFAULT_SEG_MM)
    tau = {c: None for c in classes}
    if s['lifetime'] == 'value' and s.get('lifetime_us'):
        tau = {c: float(s['lifetime_us']) for c in classes}
    elif s['lifetime'] == 'fit':
        tau = {c: class_tau_us(state, excl, c, s['train_q']) for c in classes}
    # the whole-track methods always use a lifetime: the fitted one when off
    tau_track = dict(tau)
    if s['lifetime'] == 'off':
        tau_track = {c: class_tau_us(state, excl, c, s['train_q']) for c in classes}
    rows = []
    trs, cut_info = apply_cuts(selected_tracks(state, excl, classes), s, meta)
    for tr in trs:
        keys = pmap.keys(tr['hx'], tr['hy'])
        _, ped, pmed = peds.get(int(tr.get('run_idx', 0)), (None, {}, FLAT_PED_ADC))
        te, tv = track_field(tr, meta, s)
        rows += measure_track(tr, keys, ped, pmed, s, tv, pitch, te, tau[tr['cls']],
                              seg_mm, pmap.key_to_xy, tau_track[tr['cls']])
    efs = [track_field(t, meta, s)[0] for t in trs]
    if efs:                      # the field most tracks had (KPIs, recombination factor)
        efield = max(set(efs), key=efs.count)
        v_mm = pc.drift_params(efield)[0] * 10.0
    meas = {f: np.array([r[f] for r in rows]) for f in MEAS_FIELDS} if rows else \
        {f: np.zeros(0) for f in MEAS_FIELDS}
    info = {'n_tracks': len(trs),
            'n_tracks_cls': {c: sum(1 for t in trs if t['cls'] == c) for c in classes},
            'pedestals': [{'run': meta['runs'][i]['label'], 'file': p[0],
                           'n_pixels': len(p[1]), 'median_adc': p[2]} for i, p in peds.items()],
            'tau_us': tau, 'tau_track_us': tau_track, 'v_drift_mm_us': v_mm, 'seg_mm': seg_mm, 'hits': s['hits'], 'pitch_mm': pitch, 'efield': efield,
            'efields': sorted(set(efs)),
            'efield_manual': bool(s.get('efield_v_cm')),
            'cuts': cut_info,
            'recomb': s['recomb'], 'train_q': s['train_q'], 'train_gap_us': s['train_gap_us'],
            'recomb_R_mip': {m: float(recombination(gc.mip_mpv_dedx(10.0, s['muon_p_gev']),
                                                    efield, m)) for m in RECOMB_MODELS},
            'mip_dedx_mev_cm': float(gc.mip_mpv_dedx(10.0, s['muon_p_gev']))}
    return meas, info


# -------------------------------------------------------------------------- combine
def _boot(fn, x, n, seed):
    rng = np.random.default_rng(seed)
    return np.array([fn(x[rng.integers(0, len(x), len(x))]) for _ in range(n)])


def combine(meas, s, method=None, kappa_from=None):
    """Track-only port of combine_pixel_gains (r_i = 1) for one method.

    kappa_from: (kappa, kappa_err) to use instead of this sample's own peak/median.
    The 'track' method takes it from 'track_pieces' (per-track medians are ~Gaussian,
    so their own peak/median says nothing about the single-piece Landau MPV), and is
    always a global scale: one track spans many chips and pixels.

    Returns dict: kappa (+err), global scale S (+ stat, shape errors), per-chip
    scales, chi2 test, single-measurement width, per-pixel table (final gain =
    chip scale; track gain t_i where measured), pulls and extra scatter."""
    method = method or s['method']
    one_per_track = method == 'track'
    if one_per_track:
        s = dict(s, scale='global')
    m = (meas['method'] == method) & ((meas['flags'].astype(int) & F_SAT) == 0) & \
        np.isfinite(meas['ratio']) & (meas['ratio'] > 0)
    y = meas['ratio'][m].astype('f8')
    chip = meas['chip'][m].astype(int)
    key = chip * 64 + meas['channel'][m].astype(int)
    res = {'method': method, 'n': int(m.sum()), 'n_pixels': int(len(np.unique(key))),
           'status': 'ok'}
    if len(y) < 10:
        res['status'] = f'too few measurements ({len(y)})'
        return res
    nmin = int(s['min_chip_n'])
    uchips, ccount = np.unique(chip, return_counts=True)
    big = uchips[ccount >= nmin]
    if len(big) >= 10:
        med_c = {c: np.median(y[chip == c]) for c in big}
        v = np.array([y[i] / med_c[chip[i]] for i in range(len(y)) if chip[i] in med_c])
        res['kappa_pool'] = 'chip-normalised'
    else:
        v = y
        res['kappa_pool'] = 'raw'

    def kap(x):
        mp = gc.peak_mpv(x)[0]
        return mp / np.median(x) if np.isfinite(mp) else np.nan
    if kappa_from is not None:
        kappa, kappa_err = (float(x) for x in kappa_from)
        res['kappa_pool'] = 'from track_pieces'
    else:
        kappa = kap(v)
        if not np.isfinite(kappa):
            kappa, res['kappa_note'] = 1.0, 'peak fit failed; kappa = 1 (median scale)'
        kb = _boot(kap, v, int(s['n_boot']) // 3, 2)
        kb = kb[np.isfinite(kb)]
        kappa_err = 0.5 * float(np.percentile(kb, 84) - np.percentile(kb, 16)) if len(kb) > 5 else np.nan
    med = float(np.median(y))
    med_err = float(np.std(_boot(np.median, y, int(s['n_boot']), 3)))
    S = kappa * med
    res.update(kappa=float(kappa), kappa_err=kappa_err, median=med, median_err=med_err,
               S=float(S), S_err_stat=float(kappa * med_err),
               S_err_shape=float(S * kappa_err / kappa) if np.isfinite(kappa_err) else np.nan,
               mpv=float(gc.peak_mpv(y)[0]))
    # single-measurement width from same-pixel pairs
    o = np.argsort(key, kind='stable')
    ks, ys = key[o], y[o]
    same = ks[1:] == ks[:-1]
    if same.sum() >= 20 and not one_per_track:
        a, b = ys[1:][same], ys[:-1][same]
        rel = (a - b) / (0.5 * (a + b))
        width = 1.4826 * np.median(np.abs(rel - np.median(rel))) / np.sqrt(2)
        res['width_from'] = f'{int(same.sum())} same-pixel pairs'
    else:
        width = gc.robust_rel_width(y)
        res['width_from'] = 'whole sample (too few same-pixel pairs)'
    res['width'] = float(width)
    # chip scales
    chips = []
    chi2 = 0.0
    nchi = 0
    for c in uchips:
        yc = y[chip == c]
        row = {'chip': int(c), 'n': int(len(yc)), 'median': float(np.median(yc))}
        if s['scale'] == 'chip' and len(yc) >= nmin:
            se = float(kappa * np.std(_boot(np.median, yc, int(s['n_boot']) // 3, 10 + int(c))))
            row.update(S=float(kappa * row['median']), S_err=se, own=True)
            if se > 0:
                chi2 += ((row['S'] - S) / se) ** 2
                nchi += 1
        else:
            row.update(S=float(S), S_err=float(kappa * med_err), own=False)
        chips.append(row)
    res['chips'] = chips
    res['n_chip_scales'] = sum(1 for c in chips if c['own'])
    if nchi >= 2:
        from scipy.stats import chi2 as chi2d
        res['chip_chi2'] = float(chi2)
        res['chip_ndf'] = nchi - 1
        res['chip_p'] = float(chi2d.sf(chi2, nchi - 1))
    chipS = {c['chip']: (c['S'], c['S_err'], c['own']) for c in chips}
    # per-pixel
    pix = []
    pulls = []
    for k in ([] if one_per_track else np.unique(key)):    # 'track': no pixel of its own
        yk = y[key == k]
        c = int(k) // 64
        g, ge, own = chipS.get(c, (S, kappa * med_err, False))
        t = kappa * float(np.median(yk))
        te = t * width * 1.2533 / np.sqrt(len(yk))
        row = {'key': int(k), 'chip': c, 'channel': int(k) % 64, 'n': int(len(yk)),
               'gain': float(g), 'gain_err': float(ge),
               'source': 'chip_scale' if own else 'global_scale',
               'track_gain': t, 'track_gain_err': float(te)}
        if len(yk) >= int(s['n_val']) and te > 0:
            p = (t - g) / np.hypot(te, ge)
            row['pull'] = float(p)
            pulls.append((t, te, g, ge))
        pix.append(row)
    res['pixels'] = pix
    if len(pulls) >= 5:
        P = np.array(pulls)
        pv = (P[:, 0] - P[:, 2]) / np.hypot(P[:, 1], P[:, 3])
        res['pull_rms'] = float(np.sqrt(np.mean(pv ** 2)))
        res['n_pulls'] = len(pulls)

        def rms(f):
            return np.sqrt(np.mean((P[:, 0] - P[:, 2]) ** 2 /
                                   (P[:, 1] ** 2 + P[:, 3] ** 2 + (f * P[:, 2]) ** 2)))
        lo_, hi_ = 0.0, 2.0
        if rms(0) > 1:
            for _ in range(40):
                mid = 0.5 * (lo_ + hi_)
                lo_, hi_ = (mid, hi_) if rms(mid) > 1 else (lo_, mid)
            res['extra_scatter'] = float(0.5 * (lo_ + hi_))
        else:
            res['extra_scatter'] = 0.0
    # precision outlook: measurements per chip for 10% / 5% chip scales
    res['n_per_chip_10pct'] = float((1.2533 * width / 0.10) ** 2)
    res['n_per_chip_5pct'] = float((1.2533 * width / 0.05) ** 2)
    return res


def linearity(meas, method, cls=None, edges=np.arange(2.5, 8.51, 0.5)):
    """Q = a*dx + b from binned medians of the method's measurements (README check)."""
    m = (meas['method'] == method) & ((meas['flags'].astype(int) & F_SAT) == 0)
    if cls:
        m &= meas['cls'] == cls
    q, dx = meas['q_mv'][m].astype('f8'), meas['dx_mm'][m].astype('f8')
    out = {'cls': cls or 'all', 'n': int(m.sum()), 'bins': []}
    for a, b in zip(edges[:-1], edges[1:]):
        s = (dx >= a) & (dx < b)
        if s.sum() >= 5:
            med, err = gc.robust_median(q[s])
            out['bins'].append({'dx': float(np.median(dx[s])), 'q': float(med),
                                'q_err': float(err) if np.isfinite(err) else None,
                                'n': int(s.sum())})
    if len(out['bins']) >= 3:
        X = np.array([b['dx'] for b in out['bins']])
        Y = np.array([b['q'] for b in out['bins']])
        w = np.sqrt([b['n'] for b in out['bins']])
        slope, icpt = np.polyfit(X, Y, 1, w=w)
        out.update(slope=float(slope), intercept=float(icpt),
                   offset_mm=float(icpt / slope) if slope else None)
    return out


# --------------------------------------------------------------------- energy test
def gain_lookup(comb):
    g = {p['key']: p['gain'] for p in comb.get('pixels', [])}
    chip = {c['chip']: c['S'] for c in comb.get('chips', [])}
    return g, chip, comb.get('S', np.nan)


def track_energy(state, excl, s, comb, info, bin_us=10.0):
    """Apply the gains to the selected tracks: hit charge -> ke- (pixel gain, else its
    chip scale, else the global scale), lifetime-corrected; dQ/dx [ke-/mm] per drift
    bin along the skeleton; dE/dx by inverting the chosen recombination model
    (Birks or ModBox); total Q [ke-] and E [MeV].

    A self-test of the gains on the same sample: the dQ/dx peak should sit on the
    expected MIP value."""
    meta = state['meta']
    pmap = PixelMap(meta.get('channelmap', qp.DEFAULT_CHANNELMAP))
    peds = run_pedestals(state, s.get('pedestal'))
    gpix, gchip, gS = gain_lookup(comb)
    if not np.isfinite(gS):
        return None
    dqdx_all, tracks, exp_w = [], [], []
    dedx_all, dedx_t, dedx_cls, dedx_exp = [], [], [], []
    dedx_ang = []                       # per sample: track angles to x, y, z [deg]
    rr_all, rr_q, rr_e, rr_stop = [], [], [], []
    n_stop = n_through = n_rr_sat = 0
    rb = float(s['rr_bin_mm'])
    lim_xy = gc.TILE_HALF_MM - float(s['rr_edge_mm'])
    n_sat = 0
    for tr in apply_cuts(selected_tracks(state, excl, CLASS_SETS[s['cls']]), s, meta)[0]:
        keys = pmap.keys(tr['hx'], tr['hy'])
        _, ped, pmed = peds.get(int(tr.get('run_idx', 0)), (None, {}, FLAT_PED_ADC))
        drift = np.asarray(tr['drift'], 'f8')
        efield, v_mm = track_field(tr, meta, s)
        p = np.array([ped.get(int(k), pmed) for k in keys])
        q_mv = train_charge((np.asarray(tr['charge'], 'f8') + FLAT_PED_ADC - p) * gc.ADC_LSB_MV,
                            drift, keys, s['train_q'], s['train_gap_us'])
        g = np.array([gpix.get(int(k), gchip.get(int(k) // 64, gS)) for k in keys])
        q_ke = q_mv / g
        tau = info['tau_us'].get(tr['cls'])
        if tau:
            q_ke = q_ke * np.exp(np.clip(drift, 0, None) / tau)
        xyz_h, poly, core = gain_skeleton(np.asarray(tr['hx'], 'f8'), np.asarray(tr['hy'], 'f8'),
                                      drift, v_mm, info.get('seg_mm', tsk.DEFAULT_SEG_MM))
        if len(poly) < 2:
            continue
        if s['hits'] == 'core':
            q_ke = np.where(core, q_ke, 0.0)
        # residual range always lifetime-corrected (fitted tau when the setting is off)
        tt = (info.get('tau_track_us') or {}).get(tr['cls'])
        q_rr = q_ke * np.exp(np.clip(drift, 0, None) / tt) if (tt and not tau) else q_ke
        nb = max(1, int(np.ceil((drift.max() + 1e-6) / bin_us)))
        dtm = nb * bin_us
        dx = tsk.path_per_bin(poly, v_mm / 10.0, nb, dtm) * 10.0          # mm
        qb = np.bincount(pc.bin_index(drift, nb, dtm), weights=q_ke, minlength=nb)
        ok = dx >= 3.0
        if cuts_active(s):       # skeleton may run past the kept hits (e.g. to the anode)
            bh = pc.bin_index(drift, nb, dtm)
            ok &= (np.arange(nb) >= bh.min()) & (np.arange(nb) <= bh.max())
        dqdx = qb[ok] / dx[ok]                                            # ke-/mm
        dedx = dedx_from_dqdx(dqdx * 1e4, efield, s['recomb'])          # MeV/cm
        fin = np.isfinite(dedx)
        n_sat += int((~fin).sum())
        t_mid = ((np.arange(nb) + 0.5) * bin_us)[ok]
        # dE/dx sample: drop the drift bins holding the track's ends (anode / cathode /
        # stopping point) -- the track covers them only partly and their path length is
        # least reliable. Energy and dQ/dx above still use every bin.
        bi = pc.bin_index(drift, nb, dtm)
        b_ok = np.arange(nb)[ok]
        fin = fin & (b_ok > bi.min()) & (b_ok < bi.max())
        dedx_all += dedx[fin].tolist()
        dedx_t += t_mid[fin].tolist()
        dedx_cls += [tr['cls']] * int(fin.sum())
        # MPV of a MIP depends (weakly) on the thickness: expectation per bin
        dedx_exp += [float(gc.mip_mpv_dedx(x, s['muon_p_gev'])) for x in dx[ok][fin]]
        # track direction (end to end, sign folded) -> angle to each axis [deg]
        dv = poly[-1] - poly[0]
        nv = float(np.linalg.norm(dv))
        ang = (np.degrees(np.arccos(np.clip(np.abs(dv) / nv, 0, 1))) if nv > 0
               else np.full(3, np.nan))
        dedx_ang += [ang.tolist()] * int(fin.sum())
        dedx = np.where(np.isfinite(dedx), dedx, 0.0)
        # residual range: path still to go to the skeleton's far end (poly[-1]; the
        # anode end is poly[0]). Only that end can be a stopping point.
        L = float(np.linalg.norm(np.diff(poly, axis=0), axis=1).sum())
        far = poly[-1]
        stop = (tr['cls'] == 'anode' and abs(far[0]) <= lim_xy and abs(far[1]) <= lim_xy
                and far[2] / v_mm < pc.drift_params(efield)[1] - float(s['rr_cathode_us']))
        n_stop += int(stop)
        n_through += int(not stop)
        _, s_h = tsk.point_to_polyline(xyz_h, poly)
        nrb = int(L // rb)                       # whole bins only
        if nrb >= 1:
            ib = np.floor((L - s_h) / rb).astype(int)
            ok_h = (ib >= 0) & (ib < nrb)
            qr = np.bincount(ib[ok_h], weights=q_rr[ok_h], minlength=nrb)
            has = qr > 0
            dq = qr[has] / rb                                           # ke-/mm
            de = dedx_from_dqdx(dq * 1e4, efield, s['recomb'])
            fin_r = np.isfinite(de)
            n_rr_sat += int((~fin_r).sum())
            rr_all += ((np.flatnonzero(has) + 0.5) * rb)[fin_r].tolist()
            rr_q += dq[fin_r].tolist()
            rr_e += de[fin_r].tolist()
            rr_stop += [stop] * int(fin_r.sum())
        dqdx_all += dqdx.tolist()
        exp_w.append((efield, int(ok.sum())))
        tracks.append({'key': tr['key'], 'cls': tr['cls'], 'q_ke': float(q_ke.sum()),
                       'length_mm': float(np.linalg.norm(np.diff(poly, axis=0), axis=1).sum()),
                       'energy_mev': float(np.sum(dedx * dx[ok] / 10.0))})
    # expected MIP dQ/dx: one field -> its value; mixed fields -> weighted by the number
    # of drift bins each field contributes to the histogram
    w = sum(n for _, n in exp_w)
    exp_mip = (float(sum(n * expected_mip_dqdx(10.0, e, s['muon_p_gev'], s['recomb'])
                         for e, n in exp_w) / w) if w else
               float(expected_mip_dqdx(10.0, meta['efield'], s['muon_p_gev'], s['recomb'])))
    d = np.array(dqdx_all)
    de = np.array(dedx_all)
    return {'rr_mm': np.array(rr_all, 'f4'), 'rr_dqdx': np.array(rr_q, 'f4'),
            'rr_dedx': np.array(rr_e, 'f4'), 'rr_stop': np.array(rr_stop, bool),
            'rr_n_stop': n_stop, 'rr_n_through': n_through, 'rr_n_sat': n_rr_sat,
            'rr_bin_mm': rb, 'efield': float(info.get('efield', meta['efield'])),
            'dedx_mev_cm': de.tolist(), 'dedx_t_us': dedx_t, 'dedx_cls': dedx_cls,
            'dedx_ang': np.array(dedx_ang, 'f4').reshape(-1, 3), 'dedx_exp_s': np.array(dedx_exp, 'f4'),
            'dedx_expected': float(np.median(dedx_exp)) if dedx_exp else None,
            'dedx_mpv': float(gc.peak_mpv(de)[0]) if len(de) >= 30 else None,
            'dedx_median': float(np.median(de)) if len(de) else None,
            'dqdx_ke_mm': d.tolist(), 'expected_ke_mm': exp_mip,
            'dqdx_mpv': float(gc.peak_mpv(d)[0]) if len(d) >= 30 else None,
            'dqdx_median': float(np.median(d)) if len(d) else None,
            'tracks': tracks, 'bin_us': bin_us, 'n_bins_beyond_birks': n_sat}


# ------------------------------------------------------------------ train diagnostics
ANGLE_EDGES = (0.0, 0.4, 0.6, 0.8, 1.0001)        # |cos theta| to the drift axis


def _apparent_tau(t_us, med, n, min_n=20):
    """Lifetime [us] from a weighted straight line through ln(median dQ/dx) vs drift."""
    t, y, w = np.asarray(t_us), np.asarray(med, 'f8'), np.asarray(n, 'f8')
    ok = (w >= min_n) & (y > 0)
    if ok.sum() < 3:
        return None
    b = np.polyfit(t[ok], np.log(y[ok]), 1, w=np.sqrt(w[ok]))[0]
    return float(-1.0 / b) if b < 0 else None


def train_diagnostics(state, excl, s, bin_us=10.0, near_mm=1.5, min_chord=2.0,
                      angle_bins_us=40.0):
    """How hit trains change the charge, for every estimator, on the selected tracks
    (no gains, no lifetime correction; charges in mV, pedestal-subtracted per pixel).

    - dt between consecutive hits on one pixel (the ~2.8 us re-trigger interval);
    - consecutive pairs inside a train: how often the later hit reads more;
    - pixels near the track axis (2D distance <= near_mm, chord >= min_chord):
      median Q/chord per estimator by hits on the pixel -- a correct estimator is flat;
    - drift bins in the first ``angle_bins_us``: median dQ/dx per estimator by track
      |cos theta| -- a correct estimator does not depend on angle;
    - every drift bin: median dQ/dx per estimator, the fraction of hits in trains of
      >= 2, and the lifetime each estimator would imply.
    """
    meta = state['meta']
    half = float(meta.get('pixel_pitch_mm') or gc.PITCH_MM) / 2.0
    pmap = PixelMap(meta.get('channelmap', qp.DEFAULT_CHANNELMAP))
    peds = run_pedestals(state, s.get('pedestal'))
    gap = float(s['train_gap_us'])
    E = TRAIN_ESTIMATORS
    dts, pairs, pix, ang, drf = [], [], [], [], []
    trs = apply_cuts(selected_tracks(state, excl, CLASS_SETS[s['cls']]), s, meta)[0]
    for tr in trs:
        keys = pmap.keys(tr['hx'], tr['hy'])
        _, ped, pmed = peds.get(int(tr.get('run_idx', 0)), (None, {}, FLAT_PED_ADC))
        v_mm = track_field(tr, meta, s)[1]
        drift = np.asarray(tr['drift'], 'f8')
        p = np.array([ped.get(int(k), pmed) for k in keys])
        q = (np.asarray(tr['charge'], 'f8') + FLAT_PED_ADC - p) * gc.ADC_LSB_MV
        qe = {e: train_charge(q, drift, keys, e, gap) for e in E}
        hx, hy = np.asarray(tr['hx'], 'f8'), np.asarray(tr['hy'], 'f8')
        poly = extend_to_anode(tsk.skeleton(tsk.hits_xyz(hx, hy, drift, v_mm / 10.0)))
        if len(poly) < 2:
            continue
        good = keys >= 0
        tid, o = hit_trains(np.where(good, keys, -2 - np.arange(len(keys))), drift, gap)
        # consecutive hits on one pixel (any gap) and pairs inside trains
        ko, to, qo, io = keys[o], drift[o], q[o], tid[o]
        same = (ko[1:] == ko[:-1]) & (ko[1:] >= 0)
        dts += np.diff(to)[same].tolist()
        intr = same & (io[1:] == io[:-1])
        pairs += list(zip(qo[:-1][intr], qo[1:][intr]))
        tsize = np.bincount(tid)[tid]
        # pixels near the axis
        _, pts = tsk.resample(poly, 0.5)
        for k in np.unique(keys[good]):
            m = keys == k
            px, py = hx[m][0], hy[m][0]
            if np.min(np.hypot(pts[:, 0] - px, pts[:, 1] - py)) > near_mm:
                continue
            c, _ = chord_in_box(poly, px - half, px + half, py - half, py + half, -1e6, 1e6)
            if c < min_chord:
                continue
            pix.append([int(m.sum()), c] + [float(qe[e][m].sum()) for e in E])
        # drift bins
        L = float(np.linalg.norm(np.diff(poly, axis=0), axis=1).sum())
        cos = abs(poly[-1, 2] - poly[0, 2]) / L if L > 0 else 0.0
        nb = max(1, int(np.ceil((drift.max() + 1e-6) / bin_us)))
        dtm = nb * bin_us
        dx = tsk.path_per_bin(poly, v_mm / 10.0, nb, dtm) * 10.0
        bi = pc.bin_index(drift, nb, dtm)
        qb = {e: np.bincount(bi, weights=qe[e], minlength=nb) for e in E}
        nmulti = np.bincount(bi, weights=(tsize >= 2).astype(float), minlength=nb)
        nall = np.bincount(bi, minlength=nb)
        for i in np.flatnonzero(dx >= 3.0):
            row = [cos, i, nmulti[i] / max(nall[i], 1)] + [qb[e][i] / dx[i] for e in E]
            drf.append(row)
            if (i + 1) * bin_us <= angle_bins_us:
                ang.append(row)
    est = lambda a, j0: {e: float(np.median(a[:, j0 + j])) for j, e in enumerate(E)}  # noqa: E731
    P = np.array(pix) if pix else np.zeros((0, 2 + len(E)))
    by_nhits = []
    for n in (1, 2, 3, 4):
        m = P[:, 0] == n if n < 4 else P[:, 0] >= 4
        if m.sum() >= 5:
            Q = P[m]
            Q = np.column_stack([Q[:, :2], Q[:, 2:] / Q[:, 1:2]])
            by_nhits.append({'nhits': n, 'label': f'{n}+' if n == 4 else str(n), 'n': int(m.sum()),
                             'chord_mm': float(np.median(Q[:, 1])), 'est': est(Q, 2)})
    A = np.array(ang) if ang else np.zeros((0, 3 + len(E)))
    by_angle = []
    for lo_, hi_ in zip(ANGLE_EDGES[:-1], ANGLE_EDGES[1:]):
        m = (A[:, 0] >= lo_) & (A[:, 0] < hi_)
        if m.sum() >= 10:
            by_angle.append({'lo': lo_, 'hi': min(hi_, 1.0), 'n': int(m.sum()), 'est': est(A[m], 3)})
    D = np.array(drf) if drf else np.zeros((0, 3 + len(E)))
    by_drift = []
    for i in range(int(D[:, 1].max()) + 1 if len(D) else 0):
        m = D[:, 1] == i
        if m.sum() >= 10:
            by_drift.append({'t0': i * bin_us, 't1': (i + 1) * bin_us, 'n': int(m.sum()),
                             'multi_frac': float(D[m, 2].mean()), 'est': est(D[m], 3)})
    tau = {e: _apparent_tau([0.5 * (b['t0'] + b['t1']) for b in by_drift],
                            [b['est'][e] for b in by_drift], [b['n'] for b in by_drift])
           for e in E}
    dts = np.array(dts)
    dedges = np.arange(0.0, 10.01, 0.2)
    pr = np.array(pairs) if pairs else np.zeros((0, 2))
    okp = pr[:, 0] > 0
    return {'gap_us': gap, 'n_tracks': len(trs), 'estimators': list(E), 'labels': TRAIN_LABEL,
            'dt_hist': {'edges': dedges.tolist(), 'h': np.histogram(dts, dedges)[0].tolist(),
                        'n': int(len(dts)),
                        'median': float(np.median(dts)) if len(dts) else None},
            'pairs': {'n': int(len(pr)),
                      'frac_rising': float((pr[:, 1] > pr[:, 0]).mean()) if len(pr) else None,
                      'median_ratio': float(np.median(pr[okp, 1] / pr[okp, 0])) if okp.any() else None},
            'by_nhits': by_nhits, 'by_angle': by_angle, 'by_drift': by_drift,
            'apparent_tau_us': tau, 'bin_us': bin_us, 'angle_bins_us': angle_bins_us}


def print_trains(d):
    E = d['estimators']
    print(f"hit trains (gap <= {d['gap_us']} us, {d['n_tracks']} tracks): consecutive-hit dt median "
          f"{d['dt_hist']['median']:.2f} us; in-train pairs {d['pairs']['n']}, later hit larger in "
          f"{100 * (d['pairs']['frac_rising'] or 0):.0f}% (median ratio {d['pairs']['median_ratio'] or 0:.2f})")
    head = ''.join(f'{e:>8s}' for e in E)
    print(f"  Q/chord [mV/mm], pixels near the axis\n  {'hits':>5s} {'n':>6s} {'chord':>6s}{head}")
    for b in d['by_nhits']:
        print(f"  {b['label']:>5s} {b['n']:6d} {b['chord_mm']:6.1f}" + ''.join(f"{b['est'][e]:8.1f}" for e in E))
    print(f"  dQ/dx [mV/mm], drift bins in the first {d['angle_bins_us']:.0f} us, by |cos theta|\n"
          f"  {'cos':>9s} {'n':>6s}{head}")
    for b in d['by_angle']:
        print(f"  {b['lo']:.1f}-{b['hi']:.1f}   {b['n']:6d}" + ''.join(f"{b['est'][e]:8.1f}" for e in E))
    print("  apparent lifetime [us]: " + ', '.join(
        f"{e} {t:.0f}" if t else f"{e} -" for e, t in d['apparent_tau_us'].items()))


# ---------------------------------------------------------------------------- run
def run_gain(state, excl, s):
    """Everything the GUI / CLI needs for one settings set."""
    meas, info = measure_all(state, excl, s)
    # 'track' borrows kappa from the single pieces ('track_pieces')
    tp = combine(meas, s, 'track_pieces')
    k_tp = (tp['kappa'], tp.get('kappa_err', np.nan)) if tp.get('status') == 'ok' else None
    comb = (tp if s['method'] == 'track_pieces' else
            combine(meas, s, kappa_from=k_tp if s['method'] == 'track' else None))
    lin_m = 'center' if s['method'] in FLAT_DX_METHODS else s['method']   # dx ~ constant
    lin = {c: dict(linearity(meas, lin_m, c if c != 'all' else None), method=lin_m)
           for c in ('all',) + CLASS_SETS[s['cls']]}
    by_method = {}
    for meth in METHODS:
        c = (comb if meth == s['method'] else tp if meth == 'track_pieces' else
             combine(meas, s, meth, kappa_from=k_tp if meth == 'track' else None))
        by_method[meth] = {k: c.get(k) for k in ('n', 'n_pixels', 'S', 'S_err_stat',
                                                 'S_err_shape', 'kappa', 'median', 'mpv',
                                                 'width', 'status')}
    energy = track_energy(state, excl, s, comb, info) if comb.get('status') == 'ok' else None
    return {'settings': s, 'info': info, 'meas': meas, 'combine': comb, 'linearity': lin,
            'by_method': by_method, 'energy': energy}


def save_outputs(res, state, gain_dir):
    """final_gains.csv/json (combine_pixel_gains format), measurements, summary PNG."""
    os.makedirs(gain_dir, exist_ok=True)
    comb, meta = res['combine'], state['meta']
    pmap = PixelMap(meta.get('channelmap', qp.DEFAULT_CHANNELMAP))
    written = []
    np.savez_compressed(os.path.join(gain_dir, "gain_measurements.npz"),
                        **{k: np.asarray(v) for k, v in res['meas'].items()})
    written.append("gain_measurements.npz")
    if comb.get('status') == 'ok':
        tg = {p['key']: p for p in comb['pixels']}
        chipS = {c['chip']: c for c in comb['chips']}
        rows, gains = [], {}
        for k, (x, y) in sorted(pmap.key_to_xy.items()):
            if x == 0 and y == 0:                   # unrouted channels sit at (0, 0)
                continue
            c = k // 64
            cs = chipS.get(c)
            g, ge = (cs['S'], cs['S_err']) if cs else (comb['S'], comb['S_err_stat'])
            src = ('chip_scale' if cs and cs['own'] else 'global_scale')
            t = tg.get(k, {})
            rows.append([c, k % 64, x, y, g, ge, 1000 / g, 1000 * ge / g ** 2, src,
                         1.0, 0.0, t.get('n', 0), t.get('track_gain', ''),
                         t.get('track_gain_err', '')])
            gains[f"{c}-{k % 64}"] = {'gain_mv_per_ke': g, 'gain_err': ge,
                                      'e_per_mv': 1000 / g, 'source': src}
        with open(os.path.join(gain_dir, "final_gains.csv"), 'w', newline='') as fh:
            w = csv.writer(fh)
            w.writerow(['chip_id', 'channel_id', 'x_mm', 'y_mm', 'gain_mV_per_ke', 'gain_err',
                        'e_per_mV', 'e_per_mV_err', 'source', 'pulser_rel_gain',
                        'pulser_rel_gain_err', 'n_track', 'track_gain', 'track_gain_err'])
            w.writerows(rows)
        with open(os.path.join(gain_dir, "final_gains.json"), 'w') as fh:
            json.dump({'method': comb['method'], 'scale': res['settings']['scale'],
                       'global_scale': comb['S'], 'global_scale_err': comb['S_err_stat'],
                       'global_scale_shape_err': comb['S_err_shape'],
                       'kappa': comb['kappa'], 'kappa_err': comb['kappa_err'],
                       'adc_lsb_mv': gc.ADC_LSB_MV, 'inputs': state['out_dir'],
                       'pulser': None, 'settings': res['settings'],
                       'pedestals': res['info']['pedestals'],
                       'generated': datetime.now().isoformat(timespec='seconds'),
                       'gains': gains}, fh, indent=1, default=float)
        written += ["final_gains.csv", "final_gains.json"]
    plot_summary(res, state, os.path.join(gain_dir, "gain_summary.png"))
    written.append("gain_summary.png")
    return written


def plot_summary(res, state, out_png):
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    comb, meas, s = res['combine'], res['meas'], res['settings']
    fig, ax = plt.subplots(2, 2, figsize=(12, 9))
    m = meas['method'] == s['method']
    r = meas['ratio'][m].astype(float)
    a = ax[0, 0]
    if len(r):
        hi = np.percentile(r, 98) * 1.2
        for c, col in (('anode', 'C1'), ('ac', 'C0')):
            rc = r[meas['cls'][m] == c]
            if len(rc):
                a.hist(rc, bins=40, range=(0, hi), histtype='step', color=col, lw=1.5,
                       label=f"{lo.CLASS_LABEL[c]} ({len(rc)})")
        if comb.get('status') == 'ok':
            a.axvline(comb['S'], color='k', label=f"S = {comb['S']:.2f} mV/ke-")
            a.axvline(comb['median'], color='k', ls='--', label=f"median {comb['median']:.2f}")
    a.set_xlabel('ratio = dQ/dx / expected MIP  [mV/ke-]')
    a.set_title(f"anode-pixel measurements ({s['method']})", fontsize=10)
    a.legend(fontsize=8)
    a = ax[0, 1]
    pix = comb.get('pixels', [])
    if pix:
        pmap = PixelMap(state['meta'].get('channelmap', qp.DEFAULT_CHANNELMAP))
        xy = np.array([pmap.key_to_xy.get(p['key'], (np.nan, np.nan)) for p in pix])
        sc = a.scatter(xy[:, 0], xy[:, 1], c=[p['track_gain'] for p in pix], s=10,
                       marker='s', cmap='viridis')
        fig.colorbar(sc, ax=a, label='track gain t_i [mV/ke-]')
    a.set_aspect('equal')
    a.set_title('pixels with measurements', fontsize=10)
    a = ax[1, 0]
    for c, col in (('all', 'k'), ('anode', 'C1'), ('ac', 'C0')):
        L = res['linearity'].get(c)
        if not L or not L['bins']:
            continue
        X = [b['dx'] for b in L['bins']]
        Y = [b['q'] for b in L['bins']]
        a.plot(X, Y, 'o', color=col, label=f"{c}: " + (
            f"Q = {L['slope']:.1f}·dx {L['intercept']:+.1f} mV" if 'slope' in L else 'no fit'))
        if 'slope' in L:
            xx = np.linspace(0, max(X) + 1, 10)
            a.plot(xx, L['slope'] * xx + L['intercept'], '-', color=col, lw=0.8)
    a.set_xlabel('chord dx [mm]')
    a.set_ylabel('pixel charge Q [mV] (binned median)')
    a.set_title('charge vs path length (proportional if intercept ~ 0)', fontsize=10)
    a.legend(fontsize=8)
    a = ax[1, 1]
    en = res.get('energy')
    if en and en['dqdx_ke_mm']:
        d = np.array(en['dqdx_ke_mm'])
        a.hist(d, bins=60, range=(0, np.percentile(d, 98) * 1.3), histtype='step', color='C2')
        a.axvline(en['expected_ke_mm'], color='C3',
                  label=f"expected MIP {en['expected_ke_mm']:.2f} ke-/mm")
        if en['dqdx_mpv']:
            a.axvline(en['dqdx_mpv'], color='k', ls='--', label=f"peak {en['dqdx_mpv']:.2f}")
        a.legend(fontsize=8)
    a.set_xlabel('gain-corrected dQ/dx along the skeleton [ke-/mm]')
    a.set_title('energy test: all drift bins of the selected tracks', fontsize=10)
    t = (f"S = {comb.get('S', np.nan):.3f} ± {comb.get('S_err_stat', np.nan):.3f} (stat) "
         f"± {comb.get('S_err_shape', np.nan):.3f} (shape) mV/ke-, κ = {comb.get('kappa', np.nan):.3f}, "
         f"{comb.get('n', 0)} measurements on {comb.get('n_pixels', 0)} pixels")
    fig.suptitle(t, fontsize=10)
    fig.tight_layout()
    fig.savefig(out_png, dpi=110)
    plt.close(fig)


def print_summary(res):
    c, info = res['combine'], res['info']
    print(f"tracks: {info['n_tracks']} {info['n_tracks_cls']}   lifetime correction "
          f"(us): {info['tau_us']}")
    R = info['recomb_R_mip']
    print(f"recombination: {info['recomb']} (MIP dE/dx {info['mip_dedx_mev_cm']:.3f} MeV/cm at "
          f"{info['efield']:g} V/cm: R birks {R['birks']:.3f}, modbox {R['modbox']:.3f})")
    for p in info['pedestals']:
        print(f"  pedestal {p['run']}: {p['file'] and os.path.basename(p['file'])} "
              f"({p['n_pixels']} px, median {p['median_adc']:.1f} ADC)")
    print(f"\n{'method':10s} {'n':>5s} {'pix':>5s} {'median':>8s} {'MPV':>8s} {'S':>8s} width")
    for m, b in res['by_method'].items():
        if b.get('status') != 'ok':
            print(f"{m:10s} {b.get('n', 0):5d}   {b.get('status')}")
            continue
        print(f"{m:10s} {b['n']:5d} {b['n_pixels']:5d} {b['median']:8.3f} {b['mpv']:8.3f} "
              f"{b['S']:8.3f} {b['width']:.2f}")
    if c.get('status') != 'ok':
        print('\ncombine:', c.get('status'))
        return
    print(f"\nglobal scale S = {c['S']:.3f} ± {c['S_err_stat']:.3f} (stat) ± "
          f"{c['S_err_shape']:.3f} (peak shape) mV/ke-   = {1000 / c['S']:.0f} e-/mV "
          f"= {1000 / c['S'] * gc.ADC_LSB_MV:.0f} e-/ADC   (kappa {c['kappa']:.3f}, "
          f"{c['kappa_pool']})")
    print(f"chips with their own scale: {c['n_chip_scales']} (min {res['settings']['min_chip_n']}"
          f" measurements)" + (f"; chi2/ndf = {c['chip_chi2']:.1f}/{c['chip_ndf']}, "
                               f"p = {c['chip_p']:.3g}" if 'chip_chi2' in c else ""))
    print(f"single-measurement width {c['width']:.2f} ({c['width_from']}); "
          f"~{c['n_per_chip_10pct']:.0f} / {c['n_per_chip_5pct']:.0f} measurements per chip for "
          f"10% / 5% chip scales")
    if 'pull_rms' in c:
        print(f"pulls of track gains vs chip scale: rms {c['pull_rms']:.2f} on {c['n_pulls']} "
              f"pixels -> extra pixel-to-pixel scatter {100 * c['extra_scatter']:.0f}%")
    for k, L in res['linearity'].items():
        if 'slope' in L:
            print(f"linearity {k:5s}: Q = {L['slope']:.2f} mV/mm · dx {L['intercept']:+.1f} mV "
                  f"(offset {L['offset_mm']:+.2f} mm, {L['n']} meas.)")
    en = res.get('energy')
    if en:
        print(f"energy test: gain-corrected dQ/dx peak {en['dqdx_mpv'] or float('nan'):.3f}, "
              f"median {en['dqdx_median'] or float('nan'):.3f} ke-/mm vs expected MIP "
              f"{en['expected_ke_mm']:.3f}; {len(en['tracks'])} tracks")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    ap.add_argument('lifetime_dir', help='a lifetime_offline.py results folder')
    ap.add_argument('--cls', choices=tuple(CLASS_SETS), default='both')
    ap.add_argument('--method', choices=METHODS, default='center')
    ap.add_argument('--anode_window_us', type=float, default=None,
                    help='drift window that counts as the anode (default 5 anode / 3 AC)')
    ap.add_argument('--charge', choices=('pixel', 'window'), default='pixel')
    ap.add_argument('--hits', choices=HIT_SETS, default='core',
                    help="charge from the skeleton's core hits (no delta rays) or every hit")
    ap.add_argument('--seg_max_drift_us', type=float, default=10.0,
                    help='segment method: pieces must start within this drift of the anode')
    ap.add_argument('--rr_bin_mm', type=float, default=20.0,
                    help='residual-range bin [mm] (default 20)')
    ap.add_argument('--rr_edge_mm', type=float, default=15.0,
                    help='stopping candidate: far end this far inside the tile edge (default 15)')
    ap.add_argument('--rr_cathode_us', type=float, default=10.0,
                    help='stopping candidate: far end this long before the cathode (default 10)')
    ap.add_argument('--efield_v_cm', type=float, default=None,
                    help='drift field [V/cm] for every track (default: per file from the run DB)')
    ap.add_argument('--fid_xy_mm', type=float, default=0.0,
                    help='fiducial cut: drop hits on pixels this close to the pixel-plane edge [mm]')
    ap.add_argument('--drift_min_cm', type=float, default=None, help='drop hits at shorter drift [cm]')
    ap.add_argument('--drift_max_cm', type=float, default=None, help='drop hits at longer drift [cm]')
    ap.add_argument('--seg_min_chip_frac', type=float, default=0.8,
                    help='segment method: min. fraction of a piece\'s charge on one chip')
    ap.add_argument('--min_chord_mm', type=float, default=3.0)
    ap.add_argument('--center_dmax_mm', type=float, default=2.2)
    ap.add_argument('--center_k', type=int, default=1)
    ap.add_argument('--max_pixel_z_mm', type=float, default=7.5,
                    help='pixel mode: the chord must leave the column by this depth')
    g = ap.add_mutually_exclusive_group()
    g.add_argument('--lifetime_us', type=float, default=None)
    g.add_argument('--lifetime_from_fit', action='store_true',
                   help='correct with the pooled lifetime of each class')
    ap.add_argument('--muon_p_gev', type=float, default=4.0)
    ap.add_argument('--recomb', choices=RECOMB_MODELS, default='birks',
                    help='recombination model for the expected MIP charge (default birks)')
    ap.add_argument('--train_q', choices=TRAIN_ESTIMATORS, default='sum',
                    help='charge of a pixel hit train (default sum = every hit)')
    ap.add_argument('--train_gap_us', type=float, default=3.5,
                    help='hits on one pixel closer than this belong to one train')
    ap.add_argument('--trains', action='store_true', help='print the hit-train diagnostics')
    ap.add_argument('--pedestal', default=None, help='pedestal .h5 for every run')
    ap.add_argument('--scale', choices=('chip', 'global'), default='chip')
    ap.add_argument('--min_chip_n', type=int, default=15)
    ap.add_argument('-o', '--out', default=None, help='default <lifetime_dir>/gain')
    a = ap.parse_args()
    state = lo.load_state(a.lifetime_dir)
    excl = lo.load_exclusions(a.lifetime_dir)
    s = settings(cls=a.cls, method=a.method, anode_window_us=a.anode_window_us,
                 charge=a.charge, min_chord_mm=a.min_chord_mm,
                 center_dmax_mm=a.center_dmax_mm, center_k=a.center_k,
                 max_pixel_z_mm=a.max_pixel_z_mm,
                 lifetime='fit' if a.lifetime_from_fit else ('value' if a.lifetime_us else 'off'),
                 lifetime_us=a.lifetime_us, muon_p_gev=a.muon_p_gev, recomb=a.recomb,
                 train_q=a.train_q, train_gap_us=a.train_gap_us, pedestal=a.pedestal,
                 scale=a.scale, min_chip_n=a.min_chip_n, hits=a.hits,
                 seg_max_drift_us=a.seg_max_drift_us, seg_min_chip_frac=a.seg_min_chip_frac,
                 rr_bin_mm=a.rr_bin_mm, rr_edge_mm=a.rr_edge_mm, rr_cathode_us=a.rr_cathode_us, efield_v_cm=a.efield_v_cm,
                 fid_xy_mm=a.fid_xy_mm, drift_min_cm=a.drift_min_cm, drift_max_cm=a.drift_max_cm)
    res = run_gain(state, excl, s)
    print_summary(res)
    if a.trains:
        print_trains(train_diagnostics(state, excl, s))
    out = a.out or os.path.join(a.lifetime_dir, 'gain')
    written = save_outputs(res, state, out)
    print(f"\nwrote {', '.join(written)} to {out}/")


if __name__ == '__main__':
    main()
