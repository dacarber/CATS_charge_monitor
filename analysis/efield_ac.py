#!/usr/bin/env python3
"""Drift field from anode-cathode (AC) tracks: full drift time -> drift velocity -> E.

A track that crosses both the anode and the cathode spans the full drift time, so the
cluster dT histogram has a peak there (on top of a continuum of shorter tracks that
also ends at the cathode). The peak's position gives the drift velocity
v = L / t_drift; inverting purity_core's v(E) model gives the field.

Estimators of t_drift (all from the cluster dT histogram, ``cl_span``):
  * mean / median of the background-subtracted peak within mu +- 3 sigma
    (background = falling continuum with a step at the cathode + flat pile-up tail);
  * mu of the fit (Gaussian peak);
  * mean / median of the *selected* AC tracks -- what the lifetime analysis calls AC.
    Biased: those sit in the AC window centred on the field that was assumed, and
    include the continuum under the peak. Shown for comparison only.
Errors: Poisson resampling of the histogram, refit (``n_boot`` times).

Drift length L:
  * 'model' (default) -- the length implied by purity_core (v x t_max at 500 V/cm =
    0.155 cm/us x 186 us = 28.83 cm), so the result is consistent with the AC window
    and drift velocities the lifetime analysis uses;
  * a number in cm, e.g. purity_core.DRIFT_LENGTH_CM = 30.27 (geometric drift distance).

    python3 analysis/efield_ac.py <lifetime_out_dir> [--drift_len_cm 30.27] [--t0_only]

Read-only on the results folder.
"""
import argparse
import os
import sys

import numpy as np
from scipy.optimize import brentq, curve_fit
from scipy.special import erfc

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import purity_core as pc            # noqa: E402

MODEL_LEN_CM = pc.DRIFT_VEL_E500_CM_US * pc.DRIFT_TIME_MAX_E500_US     # 28.83 cm
GEOM_LEN_CM = pc.DRIFT_LENGTH_CM                                       # 30.27 cm
E_RANGE = (50.0, 1300.0)          # V/cm searched when inverting v(E); the pol5 model
                                   # peaks near 1350 V/cm and turns over above it
BIN_US = 0.5
FIT_LO_US, FIT_HI_US = 45.0, 25.0  # fit range: t_model - 45 ... t_model + 25 us
MIN_SIGNAL = 50                    # peak entries needed for a result


def drift_velocity(efield):
    return pc.drift_params(float(efield))[0]


def field_from_time(t_us, drift_len_cm=None):
    """E [V/cm] whose drift velocity covers drift_len_cm (default: model length) in t_us."""
    if t_us is None or not np.isfinite(t_us) or t_us <= 0:
        return np.nan
    v = (drift_len_cm or MODEL_LEN_CM) / t_us
    f = lambda e: drift_velocity(e) - v          # noqa: E731
    a, b = E_RANGE
    if f(a) * f(b) > 0:
        return np.nan
    return float(brentq(f, a, b, xtol=1e-3))


def _model(t, b0, lam, A, mu, sig, cst):
    """Continuum b0*exp(-(t-mu)/lam) ending at the cathode (erfc step, same
    resolution as the peak) + Gaussian AC peak + flat pile-up tail."""
    return (b0 * np.exp(-(t - mu) / lam) * 0.5 * erfc((t - mu) / (np.sqrt(2) * sig))
            + A * np.exp(-0.5 * ((t - mu) / sig) ** 2) + cst)


def _background(t, p):
    b0, lam, _, mu, sig, cst = p
    return _model(t, b0, lam, 0.0, mu, sig, cst)


def _estimate(c, h, p0):
    """Fit one histogram -> (params, mean, median, n_signal, n_bkg) or None."""
    try:
        p, _ = curve_fit(_model, c, h, p0=p0, sigma=np.sqrt(h + 1.0), maxfev=5000,
                         bounds=([0, 1, 0, c[0], 0.2, 0], [np.inf, 1e4, np.inf, c[-1], 20, np.inf]))
    except (RuntimeError, ValueError):
        return None
    mu, sig = p[3], p[4]
    w = (c >= mu - 3 * sig) & (c <= mu + 3 * sig)
    bkg = _background(c[w], p)
    ex = np.clip(h[w] - bkg, 0, None)
    tot = ex.sum()
    if tot < MIN_SIGNAL:
        return None
    mean = float((c[w] * ex).sum() / tot)
    cum = np.cumsum(ex) / tot
    edges_hi = c[w] + BIN_US / 2
    median = float(np.interp(0.5, np.r_[0.0, cum], np.r_[edges_hi[0] - BIN_US, edges_hi]))
    return p, mean, median, float(tot), float(bkg.sum())


def peak_fit(spans, t_guess, n_boot=100, seed=1):
    """AC peak of a dT sample -> dict of estimators (+ bootstrap errors) and the
    histogram / background curve for plotting; None if no peak is found."""
    edges = np.arange(t_guess - FIT_LO_US, t_guess + FIT_HI_US + 1e-9, BIN_US)
    h, _ = np.histogram(spans, edges)
    h = h.astype('f8')
    c = 0.5 * (edges[1:] + edges[:-1])
    if h.sum() < MIN_SIGNAL:
        return None
    near = np.abs(c - t_guess) <= 15
    mu0 = float(c[near][np.argmax(h[near])])
    p0 = [max(h[c < mu0 - 5].mean(), 1.0) if (c < mu0 - 5).any() else 1.0, 30.0,
          max(h.max() / 2, 1.0), mu0, 2.0, max(h[c > mu0 + 10].mean(), 0.0)
          if (c > mu0 + 10).any() else 0.0]
    best = _estimate(c, h, p0)
    if best is None:
        return None
    p, mean, median, nsig, nbkg = best
    rng = np.random.default_rng(seed)
    boots = []
    for _ in range(int(n_boot)):
        r = _estimate(c, rng.poisson(h).astype('f8'), p)
        if r is not None:
            boots.append((r[0][3], r[1], r[2]))
    B = np.array(boots) if boots else np.full((0, 3), np.nan)
    err = (lambda j: float(np.std(B[:, j])) if len(B) >= 10 else np.nan)
    return {'mu': float(p[3]), 'mu_err': err(0), 'sigma_us': float(p[4]),
            'mean': mean, 'mean_err': err(1), 'median': median, 'median_err': err(2),
            'n_signal': nsig, 'n_bkg_window': nbkg, 'n_boot': len(B),
            'edges': edges.tolist(), 'h': h.tolist(), 'fit': _model(c, *p).tolist(),
            'bkg': _background(c, p).tolist()}


def _with_fields(est, L, t_key):
    t, dt = est[t_key], est[t_key + '_err']
    e = field_from_time(t, L)
    # error from the slope of E(t); asymmetric errors are negligible here
    de = (abs(field_from_time(t - dt, L) - field_from_time(t + dt, L)) / 2
          if np.isfinite(dt) and dt > 0 else np.nan)
    return {'t_us': t, 't_err': dt, 'efield': e, 'efield_err': de}


def efield_from_ac(state, drift_len_cm=None, t0_only=False, n_boot=100):
    """Overall and per-run drift field from the AC peak of the cluster dT histogram."""
    meta = state['meta']
    L = drift_len_cm or MODEL_LEN_CM
    span = np.asarray(state['cl_span'], 'f8')
    t0 = state.get('cl_t0dt')
    sel = np.ones(len(span), bool)
    if t0_only:
        if t0 is None:
            raise ValueError('these results have no light-trigger match (t0)')
        sel = np.isfinite(t0) & (np.abs(np.asarray(t0)) <= 5.0)
    run_of_file = np.array([f.get('run') for f in state['files']], dtype=object)
    cl_run = run_of_file[np.asarray(state['cl_file'], int)]
    # AC tracks as the lifetime analysis selected them (biased comparison)
    ac = {}
    for tr in state['tracks']:
        if tr['cls'] == 'ac':
            ac.setdefault(state['files'][tr['file_idx']].get('run'), []).append(tr['span'])

    def one(mask, label, e_nom, ac_spans):
        # only places the fit window (the peak is searched within +-15 us of it)
        t_guess = pc.drift_params(e_nom)[1]
        est = peak_fit(span[mask], t_guess, n_boot)
        row = {'label': label, 'n_clusters': int(mask.sum()), 'efield_nominal': e_nom,
               't_model_us': float(pc.drift_params(e_nom)[1])}
        if est is None:
            row['status'] = 'no AC peak found'
            return row, None
        row['status'] = 'ok'
        row.update({k: est[k] for k in ('sigma_us', 'n_signal', 'n_bkg_window', 'n_boot')})
        row['est'] = {k: _with_fields(est, L, k) for k in ('mean', 'median', 'mu')}
        a = np.asarray(ac_spans, 'f8')
        if len(a):
            row['ac_tracks'] = {'n': int(len(a)),
                                'mean': {'t_us': float(a.mean()),
                                         'efield': field_from_time(float(a.mean()), L)},
                                'median': {'t_us': float(np.median(a)),
                                           'efield': field_from_time(float(np.median(a)), L)}}
        return row, est

    efs = [float(f.get('efield') or meta['efield']) for f in state['files']]
    e_all = max(set(efs), key=efs.count)
    overall, est = one(sel, 'all runs', e_all, sum(ac.values(), []))
    runs = []
    for r in meta.get('runs', []):
        lab = r['label']
        m = sel & (cl_run == lab)
        if not m.any():
            continue
        ef = [e for e, f in zip(efs, state['files']) if f.get('run') == lab]
        runs.append(one(m, lab, max(set(ef), key=ef.count), ac.get(lab, []))[0])
    return {'drift_len_cm': L, 'model_len_cm': MODEL_LEN_CM, 'geom_len_cm': GEOM_LEN_CM,
            't0_only': bool(t0_only), 'overall': overall, 'runs': runs,
            'hist': ({k: est[k] for k in ('edges', 'h', 'fit', 'bkg')} if est else None)}


def print_result(res):
    print(f"drift length {res['drift_len_cm']:.2f} cm "
          f"(model {res['model_len_cm']:.2f}, geometric {res['geom_len_cm']:.2f})"
          + ("; t0-matched clusters only" if res['t0_only'] else ""))
    for row in [res['overall']] + res['runs']:
        head = (f"{row['label']}: nominal {row['efield_nominal']:.1f} V/cm "
                f"(model t_drift {row['t_model_us']:.1f} us)")
        if row['status'] != 'ok':
            print(f"{head} -- {row['status']}")
            continue
        print(f"{head}; peak sigma {row['sigma_us']:.2f} us, "
              f"{row['n_signal']:.0f} AC over {row['n_bkg_window']:.0f} background")
        for k, e in row['est'].items():
            print(f"   {k:7s} t = {e['t_us']:7.2f} ± {e['t_err']:.2f} us  ->  "
                  f"E = {e['efield']:6.1f} ± {e['efield_err']:.1f} V/cm")
        if 'ac_tracks' in row:
            a = row['ac_tracks']
            print(f"   (selected AC tracks, biased: n {a['n']}, mean {a['mean']['t_us']:.2f} us -> "
                  f"{a['mean']['efield']:.1f}, median {a['median']['t_us']:.2f} us -> "
                  f"{a['median']['efield']:.1f} V/cm)")


def main():
    import lifetime_offline as lo
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    ap.add_argument('lifetime_dir')
    ap.add_argument('--drift_len_cm', type=float, default=None,
                    help=f'anode-cathode distance [cm] (default: the model length '
                         f'{MODEL_LEN_CM:.2f}; geometric {GEOM_LEN_CM})')
    ap.add_argument('--t0_only', action='store_true',
                    help='only clusters matched to a light trigger within 5 us')
    ap.add_argument('--n_boot', type=int, default=100)
    a = ap.parse_args()
    print_result(efield_from_ac(lo.load_state(a.lifetime_dir), a.drift_len_cm, a.t0_only,
                                a.n_boot))


if __name__ == '__main__':
    main()
