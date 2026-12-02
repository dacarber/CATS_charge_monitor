"""Trend fits of electron lifetime vs time over a chosen time window.

Given lifetime points (``time_s``, ``tau_ms`` with asymmetric MINOS errors), fit one
of three shapes inside ``[t_lo, t_hi]``:

  linear   tau(t) = a + b*t
  exp      tau(t) = tau_inf - (tau_inf - tau0) * exp(-t/T)     (saturating; T > 0)
  log      tau(t) = a + b*ln(1 + t/c)                          (c > 0)
  impurity 1/tau(t) = 1/tau_inf + (1/tau0 - 1/tau_inf) * exp(-t/T)
           i.e. the impurity level rho ~ 1/tau relaxes exponentially -- the
           purifier-vs-outgassing balance d(rho)/dt = -rho/T + S, rho_inf = S*T

with t in hours from the window start. Starting values are found automatically
(closed-form where possible, a small grid of seeds otherwise) and refined with
``scipy.optimize.least_squares``; models are compared with AIC = chi2 + 2k.

Pure numpy/scipy, no I/O.
"""
import numpy as np
from scipy.optimize import least_squares

MODELS = ('linear', 'exp', 'log', 'impurity')
MODEL_LABEL = {'linear': 'linear', 'exp': 'exponential (saturating)',
               'log': 'logarithmic', 'impurity': 'exponential in 1/τ (impurity)'}
PARAMS = {'linear': [('a', 'ms'), ('b', 'ms/h')],
          'exp': [('tau0', 'ms'), ('tau_inf', 'ms'), ('T', 'h')],
          'log': [('a', 'ms'), ('b', 'ms'), ('c', 'h')],
          'impurity': [('tau0', 'ms'), ('tau_inf', 'ms'), ('T', 'h')]}
FORMULA = {'linear': 'τ = a + b·t',
           'exp': 'τ = τ∞ − (τ∞ − τ0)·exp(−t/T)',
           'log': 'τ = a + b·ln(1 + t/c)',
           'impurity': '1/τ = 1/τ∞ + (1/τ0 − 1/τ∞)·exp(−t/T)'}
# Attachment: rho [ppb O2-equivalent] ~ PPB_MS / tau [ms]  (~300 us*ppb near
# 0.5 kV/cm; field dependent, so the ppb numbers are estimates)
PPB_MS = 0.3
TAU_MIN_MS = 1e-4                  # lower bound for fitted lifetimes (1/tau finite)
N_CURVE = 200


def evaluate(model, p, t_h):
    """Model value [ms] at t_h hours after the window start; p = physical params."""
    t = np.asarray(t_h, 'f8')
    if model == 'linear':
        return p[0] + p[1] * t
    if model == 'exp':
        return p[1] - (p[1] - p[0]) * np.exp(-t / p[2])
    if model == 'log':
        return p[0] + p[1] * np.log1p(t / p[2])
    if model == 'impurity':
        return 1.0 / (1.0 / p[1] + (1.0 / p[0] - 1.0 / p[1]) * np.exp(-t / p[2]))
    raise ValueError(model)


def pick_sigma(model_val, y, err_pos, err_neg):
    """Per-point sigma for the residual (model - y) / sigma, from asymmetric errors.

    MINOS errors say how far tau can move up (err_pos) or down (err_neg) for
    delta-chi2 = 1, so the error that applies is the one on the side where the
    model sits: model above the point -> err_pos, below -> err_neg.

    A hard switch makes chi2 jump each time the curve crosses a point, which
    upsets the gradient-based minimiser. Instead blend smoothly with tanh over a
    scale s = the smaller of the two errors: within ~s of the point sigma is close
    to the mean error, beyond it the side-correct error. Far from the point this
    is identical to the hard switch.
    """
    mean = 0.5 * (err_pos + err_neg)
    half = 0.5 * (err_pos - err_neg)
    s = np.minimum(err_pos, err_neg)
    return mean + half * np.tanh((model_val - y) / s)


def _usable(points, t_lo, t_hi):
    """Points in the window with a finite, positive tau and finite errors."""
    out = []
    for p in points:
        if p.get('excluded') or p.get('fit_failed'):
            continue
        t, tau = p.get('time_s'), p.get('tau_ms')
        ep, en = p.get('tau_err_pos_ms'), p.get('tau_err_neg_ms')
        if t is None or tau is None or ep is None or en is None:
            continue
        if not (t_lo <= t <= t_hi) or not np.isfinite([tau, ep, en]).all():
            continue
        if ep <= 0 or en <= 0:
            continue
        out.append(p)
    return out


# internal (fit) parameters: T and c are fitted as log(T), log(c) to stay positive
def _to_phys(model, q):
    q = np.asarray(q, 'f8')
    if model == 'linear':
        return q.copy()
    return np.array([q[0], q[1], np.exp(q[2])])


def _seeds(model, t, y, w, span):
    """Starting internal parameter vectors (several for the nonlinear models)."""
    if model == 'linear':
        return [_wlin(t, y, w)]
    if model in ('exp', 'impurity'):
        k = max(1, len(y) // 3)
        o = np.argsort(t)
        y0, y1 = float(np.mean(y[o[:k]])), float(np.mean(y[o[-k:]]))
        return [np.array([y0, y1, np.log(span * f)]) for f in (0.1, 0.3, 1.0, 3.0)]
    seeds = []
    for f in (0.01, 0.1, 1.0):
        c = span * f
        a, b = _wlin(np.log1p(t / c), y, w)       # linear in ln(1 + t/c)
        seeds.append(np.array([a, b, np.log(c)]))
    return seeds


def _wlin(x, y, w):
    """Weighted straight line y = a + b x (closed form); w = 1/sigma^2."""
    W = w.sum()
    xm, ym = (w * x).sum() / W, (w * y).sum() / W
    sxx = (w * (x - xm) ** 2).sum()
    b = (w * (x - xm) * (y - ym)).sum() / sxx if sxx > 0 else 0.0
    return np.array([ym - b * xm, b])


def fit_trend(points, t_lo, t_hi, model):
    """Fit ``model`` to the lifetime points with time_s in [t_lo, t_hi].

    Returns a dict: model, status ('ok' / 'too few points' / 'failed'), t_ref_s
    (= t_lo; t in the formula is hours since then), params [{name, unit, value,
    error}], chi2, ndf, chi2_ndf, aic, n_points, used (point indices), curve
    {t_s, tau_ms}. Parameter errors come from the Jacobian at the minimum with the
    point errors taken as absolute (no chi2/ndf rescaling), like the lifetime fits.
    """
    if model not in MODELS:
        raise ValueError(f"unknown model {model!r}")
    t_lo, t_hi = float(min(t_lo, t_hi)), float(max(t_lo, t_hi))
    pts = _usable(points, t_lo, t_hi)
    k = len(PARAMS[model])
    res = {'model': model, 'label': MODEL_LABEL[model], 'formula': FORMULA[model],
           't_ref_s': t_lo, 't_lo_s': t_lo, 't_hi_s': t_hi, 'n_points': len(pts),
           'used': [p.get('index') for p in pts], 'n_params': k}
    if len(pts) < k + 1:
        res['status'] = 'too few points'
        return res
    t = np.array([(p['time_s'] - t_lo) / 3600.0 for p in pts])
    y = np.array([p['tau_ms'] for p in pts], 'f8')
    ep = np.array([p['tau_err_pos_ms'] for p in pts], 'f8')
    en = np.array([p['tau_err_neg_ms'] for p in pts], 'f8')
    w = 1.0 / (0.5 * (ep + en)) ** 2
    span = max((t_hi - t_lo) / 3600.0, float(np.ptp(t)), 1e-3)

    def resid(q):
        m = evaluate(model, _to_phys(model, q), t)
        return (m - y) / pick_sigma(m, y, ep, en)

    lo = np.full(k, -np.inf)
    hi = np.full(k, np.inf)
    if model != 'linear':                      # keep T, c within 1e-3 .. 1e3 spans
        lo[2], hi[2] = np.log(span * 1e-3), np.log(span * 1e3)
    if model == 'exp':                         # a lifetime is never negative
        lo[0] = lo[1] = 0.0
    if model == 'impurity':                    # 1/tau must stay finite
        lo[0] = lo[1] = TAU_MIN_MS
    best = None
    for q0 in _seeds(model, t, y, w, span):
        q0 = np.clip(q0, lo + 1e-9, hi - 1e-9)
        try:
            r = least_squares(resid, q0, bounds=(lo, hi), method='trf',
                              x_scale='jac', max_nfev=2000)
        except (ValueError, FloatingPointError):
            continue
        if np.isfinite(r.cost) and (best is None or r.cost < best.cost):
            best = r
    if best is None:
        res['status'] = 'failed'
        return res

    q = best.x
    phys = _to_phys(model, q)
    chi2 = float(2.0 * best.cost)
    ndf = len(pts) - k
    try:
        cov = np.linalg.pinv(best.jac.T @ best.jac)
        err_q = np.sqrt(np.clip(np.diag(cov), 0, None))
    except np.linalg.LinAlgError:
        cov, err_q = None, np.full(k, np.nan)
    err = err_q.copy()
    if model != 'linear':                      # d exp(u) = exp(u) du
        err[2] = phys[2] * err_q[2]
    at_bound = bool(model != 'linear' and (np.isclose(q[2], lo[2]) or np.isclose(q[2], hi[2])))
    if model == 'impurity':
        res['derived'] = _impurity_derived(phys, err)
    tc = np.linspace(t_lo, t_hi, N_CURVE)
    tau_c = evaluate(model, phys, (tc - t_lo) / 3600.0)
    sig_c = (band(model, q, cov, (tc - t_lo) / 3600.0) if cov is not None
             else np.full(tc.size, np.nan))
    res.update(
        status='ok', chi2=chi2, ndf=ndf, chi2_ndf=chi2 / ndf, aic=chi2 + 2 * k,
        at_bound=at_bound,
        params=[{'name': n, 'unit': u, 'value': float(v), 'error': float(e)}
                for (n, u), v, e in zip(PARAMS[model], phys, err)],
        curve={'t_s': tc.tolist(), 'tau_ms': tau_c.tolist(),
               'sigma_ms': sig_c.tolist()})       # 1-sigma band: tau_ms +- sigma_ms
    return res


def band(model, q, cov, t_h):
    """1-sigma half-width [ms] of the fitted curve at t_h hours: linear error
    propagation, sigma_f^2 = J C J^T with J = df/dq (central differences) and C the
    covariance of the internal parameters q (log T, log c), correlations included."""
    q = np.asarray(q, 'f8')
    t = np.asarray(t_h, 'f8')
    J = np.empty((t.size, q.size))
    for j in range(q.size):
        h = 1e-6 * max(1.0, abs(q[j]))
        up, dn = q.copy(), q.copy()
        up[j] += h
        dn[j] -= h
        J[:, j] = (evaluate(model, _to_phys(model, up), t) -
                   evaluate(model, _to_phys(model, dn), t)) / (2 * h)
    return np.sqrt(np.clip(np.einsum('ij,jk,ik->i', J, cov, J), 0, None))


def _impurity_derived(p, e):
    """Impurity levels and source rate from (tau0, tau_inf, T) and their errors.

    rho = PPB_MS / tau; the source rate from rho_inf = S*T is S = rho_inf / T.
    Errors are first-order and ignore parameter correlations.
    """
    tau0, tinf, T = p
    s0, sinf, sT = e
    r0, rinf = PPB_MS / tau0, PPB_MS / tinf
    er0, erinf = r0 * s0 / tau0, rinf * sinf / tinf
    S = rinf / T
    eS = S * np.hypot(erinf / rinf if rinf else 0.0, sT / T if T else 0.0)
    return [{'name': 'rho0', 'unit': 'ppb', 'value': float(r0), 'error': float(er0)},
            {'name': 'rho_inf', 'unit': 'ppb', 'value': float(rinf), 'error': float(erinf)},
            {'name': 'S', 'unit': 'ppb/h', 'value': float(S), 'error': float(eS)}]


def fit_trends(series_by_class, t_lo, t_hi, models=MODELS):
    """{cls: {model: fit}} for every class; the lowest-AIC ok fit of each class gets
    ``best = True`` and ``{cls: {'best': model}}`` names it."""
    out = {}
    for cls, pts in series_by_class.items():
        fits = {m: fit_trend(pts, t_lo, t_hi, m) for m in models}
        ok = [m for m, f in fits.items() if f['status'] == 'ok']
        best = min(ok, key=lambda m: fits[m]['aic']) if ok else None
        for m, f in fits.items():
            f['best'] = (m == best)
        out[cls] = {'fits': fits, 'best': best}
    return out
