#!/usr/bin/env python3
"""Final per-pixel gains: pulser relative gain x a track-derived absolute scale.

    g_i = S_chip(i) * r_i        [mV/ke-]

r_i (``pulser_relative_gain.py``, column rel_gain_tile) carries the pixel-to-pixel
shape, but with an unknown overall scale because of the ~10 % uncertain injection
capacitor. S comes from the anode-track measurements of ``anode_pixel_dqdx.py``,
which are absolute but have only ~1 measurement per pixel per run.

Instead of waiting for individual pixels to collect enough tracks, every
measurement k on pixel i is normalised by its pixel's pulser gain,

    y_k = ratio_k / r_i ,

and the y_k are pooled: per chip (``--scale chip``, the default; it absorbs
chip-level differences in injection capacitance or DAC) or over the whole tile
(``--scale global``, also used for chips with fewer than ``--min_chip_n`` entries).
Each pixel then gets a gain even with zero tracks of its own.

Medians are robust at small N but sit above the MPV that the expected MIP dQ/dx
refers to, so S = kappa * median(y), with kappa = MPV/median from one peak fit to
the pool. kappa is common to every pixel: its bootstrap error is printed as a
separate "peak shape" error on the absolute scale, and is left out of the
statistical errors used by the chip-to-chip chi2 and the validation pulls.

For comparison, the "anchor pixel" variant uses only pixels with at least
``--anchor_min_n`` measurements of their own to set the scale. Validation: pixels
with ``>= --n_val`` measurements are compared with S*r_i. If the pulls are wider
than 1, the pulser relative gains are missing per-pixel scatter (e.g.
injection-capacitor mismatch, or per-pixel threshold effects in the MIP
response); its size is estimated and printed.

Without ``--pulser`` every pixel gets r = 1 (track-only mode: per-chip gains).

Usage:
    python3 combine_pixel_gains.py --tracks light_measurements.h5 --pulser pulser_relgain.csv \\
        --method center -o tile_gains
"""

from __future__ import annotations

import argparse
import csv
import glob
import json

import h5py
import numpy as np

import gain_core as gc


def load_measurements(paths, method):
    meas, methods = [], None
    for p in paths:
        with h5py.File(p, 'r') as f:
            m = f['measurements'][:]
            names = json.loads(f.attrs['methods'])
            flags = json.loads(f.attrs['flags'])
        if methods is None:
            methods = names
        if method not in names:
            raise SystemExit(f'{p}: unknown method {method!r} (have {names})')
        sel = (m['method'] == names.index(method)) & ((m['flags'] & flags['saturated']) == 0)
        meas.append(m[sel])
    m = np.concatenate(meas)
    m = m[np.isfinite(m['ratio']) & (m['ratio'] > 0)]
    if len(m) == 0:
        raise SystemExit(f'no usable measurements for method {method!r} -- was it run with '
                         f'--methods including it?')
    return m


def load_pulser(path):
    """pixel key -> (rel_gain_tile, err) for status == ok."""
    out = {}
    with open(path) as f:
        for row in csv.DictReader(f):
            if row['status'] != 'ok':
                continue
            r = float(row['rel_gain_tile'])
            if np.isfinite(r) and r > 0:
                k = int(row['chip_id']) * 64 + int(row['channel_id'])
                out[k] = (r, float(row['rel_gain_tile_err']))
    return out


def boot(fn, x, n_boot, rng):
    if len(x) < 3:
        return np.nan
    vals = [fn(x[rng.integers(0, len(x), len(x))]) for _ in range(n_boot)]
    return float(np.nanstd(vals))


def extra_scatter(t, g, err2):
    """Fractional per-pixel scatter s that makes the pulls (t-g)/sqrt(err2 + (s*g)^2) unit-width."""
    def width(s):
        z = (t - g) / np.sqrt(err2 + (s * g) ** 2)
        return np.sqrt(np.mean(z ** 2))
    if len(t) < 5 or width(0.0) <= 1.0:
        return 0.0
    lo, hi = 0.0, 2.0
    for _ in range(60):
        mid = 0.5 * (lo + hi)
        lo, hi = (mid, hi) if width(mid) > 1.0 else (lo, mid)
    return 0.5 * (lo + hi)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--tracks', nargs='+', required=True,
                    help='anode_pixel_dqdx.py *_measurements.h5 file(s), pooled')
    ap.add_argument('--pulser', help='pulser_relative_gain.py *_relgain.csv (omit for track-only mode)')
    ap.add_argument('--method', default='center', help='track method to use (default %(default)s)')
    ap.add_argument('--scale', choices=('chip', 'global'), default='chip')
    ap.add_argument('--min_chip_n', type=int, default=15,
                    help='chips with fewer measurements use the global scale (default %(default)s)')
    ap.add_argument('--anchor_min_n', type=int, default=10)
    ap.add_argument('--n_val', type=int, default=3, help='min measurements for a validation pull')
    ap.add_argument('--n_boot', type=int, default=300)
    ap.add_argument('--layout')
    ap.add_argument('-o', '--out_prefix', default='tile_gains')
    ap.add_argument('--no_plots', action='store_true')
    args = ap.parse_args(argv)
    rng = np.random.default_rng(1)

    paths = sorted({p for pat in args.tracks for p in (glob.glob(pat) or [pat])})
    m = load_measurements(paths, args.method)
    layout = gc.load_layout(args.layout)
    if args.pulser:
        pulser = load_pulser(args.pulser)
        print(f'pulser: {len(pulser)} pixels with status ok from {args.pulser}')
    else:
        pulser = {int(k): (1.0, 0.0) for k in layout.keys}
        print('no --pulser: track-only mode (r = 1 for every pixel)')

    key = gc.pixel_key(m['chip'], m['channel'])
    has_r = np.array([k in pulser for k in key])
    r_meas = np.array([pulser[k][0] if k in pulser else np.nan for k in key])
    ratio = m['ratio'].astype(float)
    y = ratio[has_r] / r_meas[has_r]
    ykey = key[has_r]
    print(f'{len(m)} measurements ({args.method}) on {len(np.unique(key))} pixels; '
          f'{has_r.sum()} have a pulser gain')

    chips = layout.chips()
    ychip = ykey // 64

    # --- shape: MPV/median factor kappa, measured on chip-normalised values so that
    # chip-to-chip scale differences do not broaden the pool --------------------------
    big = [c for c in chips if (ychip == c).sum() >= args.min_chip_n]
    if len(big) >= 10:
        cmed = {c: np.median(y[ychip == c]) for c in big}
        sel = np.isin(ychip, big)
        kv = y[sel] / np.array([cmed[c] for c in ychip[sel]])
    else:
        kv = y

    def kappa_of(v):
        return gc.peak_mpv(v)[0] / np.median(v)

    kappa = kappa_of(kv)
    kappa_err = np.nan
    if not np.isfinite(kappa):
        print(f'WARNING: only {len(y)} measurements, too few for a peak fit: using medians (kappa = 1)')
        kappa = 1.0
    else:
        # kappa is ONE peak fit: at a few hundred measurements it moves by tens of %
        # between resamples. It is common to every pixel, so it is reported as its own
        # (fully correlated) error on the absolute scale, never mixed into the
        # statistical errors that the chip-to-chip chi2 and the pulls use.
        krng = np.random.default_rng(2)                   # own stream: other errors stay reproducible
        kb = np.array([kappa_of(kv[krng.integers(0, len(kv), len(kv))]) for _ in range(args.n_boot)])
        kb = kb[np.isfinite(kb)]
        if len(kb) >= 10:
            kappa_err = 0.5 * float(np.diff(np.percentile(kb, [16, 84]))[0])
    s_glob = kappa * np.median(y)
    s_glob_err = kappa * boot(np.median, y, args.n_boot, rng)
    s_shape_err = s_glob * kappa_err / kappa

    # --- single-measurement width from pairs on the same pixel: independent of the
    # pixel's gain AND of the pulser, so pulser errors cannot hide in it --------------
    order = np.argsort(key, kind='stable')
    ks, rs = key[order], ratio[order]
    same = ks[1:] == ks[:-1]
    a_, b_ = rs[:-1][same], rs[1:][same]
    rel = (a_ - b_) / (0.5 * (a_ + b_))
    if len(rel) >= 20:
        width = 1.4826 * np.median(np.abs(rel - np.median(rel))) / np.sqrt(2)
        wsrc = f'{len(rel)} same-pixel pairs'
    else:
        width = gc.robust_rel_width(y)
        wsrc = 'pooled (too few same-pixel pairs)'
    print(f'global scale S = {s_glob:.4f} ± {s_glob_err:.4f} (median) ± {s_shape_err:.4f} (peak shape) '
          f'mV/ke-  ({1000 / s_glob:.0f} e-/mV), MPV/median kappa = {kappa:.3f} ± {kappa_err:.3f}, '
          f'single-measurement width {100 * width:.0f} % ({wsrc})')
    if np.isfinite(kappa_err) and kappa_err > 0.1 * kappa:
        print(f'WARNING: with {len(kv)} measurements the peak shape (kappa) is known to only '
              f'±{100 * kappa_err / kappa:.0f} %. That error is common to every absolute gain; '
              f'chip-to-chip and pixel-to-pixel ratios do not carry it.')

    # --- per-chip scales ----------------------------------------------------------
    chip_rows = {}
    for c in chips:
        yc = y[ychip == c]
        if args.scale == 'chip' and len(yc) >= args.min_chip_n:
            s = kappa * np.median(yc)
            se = kappa * boot(np.median, yc, args.n_boot, rng)
            chip_rows[int(c)] = (s, se, len(yc), 'chip')
        else:
            chip_rows[int(c)] = (s_glob, s_glob_err, len(yc), 'global')
    own = [c for c, v in chip_rows.items() if v[3] == 'chip']
    if own:
        s_c = np.array([chip_rows[c][0] for c in own])
        se_c = np.array([chip_rows[c][1] for c in own])
        chi2 = float(np.sum(((s_c - s_glob) / se_c) ** 2))
        from scipy.stats import chi2 as chi2_dist
        p = chi2_dist.sf(chi2, len(own) - 1) if len(own) > 1 else np.nan
        print(f'{len(own)} chips with their own scale (N ≥ {args.min_chip_n}); spread of S_chip '
              f'{100 * np.std(s_c) / np.mean(s_c):.1f} %, chi2/ndf vs one global S = '
              f'{chi2:.1f}/{len(own) - 1} (p = {p:.3g})')
    else:
        print(f'no chip has ≥ {args.min_chip_n} measurements yet: every pixel uses the global scale')

    # --- per-pixel track-only estimates (for anchors + validation) ----------------
    starts = np.r_[0, np.flatnonzero(np.diff(ks)) + 1]
    ends = np.r_[starts[1:], len(ks)]
    track = {}
    for s, e in zip(starts, ends):
        n = e - s
        t_i = kappa * np.median(rs[s:e])
        track[int(ks[s])] = (t_i, t_i * width * 1.2533 / np.sqrt(n), n)
    nmax = max(v[2] for v in track.values())

    # --- final gains ----------------------------------------------------------------
    x_all, y_all = layout.x, layout.y
    rows = []
    for k, xx, yy in zip(layout.keys, x_all, y_all):
        k = int(k)
        c = k // 64
        n_tr = track.get(k, (np.nan, np.nan, 0))[2]
        if k in pulser:
            r, re_ = pulser[k]
            s, se, _, src = chip_rows[c]
            g = s * r
            ge = g * np.sqrt((se / s) ** 2 + ((re_ / r) if r else 0.0) ** 2)
            src = 'pulser*' + src + '_scale'
        elif k in track:
            r = re_ = np.nan
            g, ge = track[k][0], track[k][1]
            src = 'track_only'
        else:
            r = re_ = g = ge = np.nan
            src = 'none'
        t_i, t_e = track.get(k, (np.nan, np.nan, 0))[:2]
        rows.append((c, k % 64, xx, yy, g, ge, 1000 / g if g > 0 else np.nan,
                     1000 * ge / g ** 2 if g > 0 else np.nan, src, r, re_, n_tr, t_i, t_e))

    # --- anchor-pixel variant ------------------------------------------------------
    anchors = [(k, v) for k, v in track.items() if v[2] >= args.anchor_min_n and k in pulser]
    s_anchor = s_anchor_err = np.nan
    if anchors:
        a = np.array([v[0] / pulser[k][0] for k, v in anchors])
        ae = np.array([v[1] / pulser[k][0] for k, v in anchors])
        w = 1 / ae ** 2
        s_anchor = float(np.sum(w * a) / np.sum(w))
        s_anchor_err = float(1 / np.sqrt(np.sum(w)))
        print(f'anchor variant: {len(anchors)} pixels with N ≥ {args.anchor_min_n}: '
              f'S = {s_anchor:.4f} ± {s_anchor_err:.4f}  (pooled: {s_glob:.4f} ± {s_glob_err:.4f})')
    else:
        print(f'anchor variant: no pixel has ≥ {args.anchor_min_n} measurements yet (max N = {nmax})')

    # --- validation pulls -------------------------------------------------------------
    val = [(row[12], row[4], row[13] ** 2 + row[5] ** 2) for row in rows
           if row[11] >= args.n_val and np.isfinite(row[4]) and row[8].startswith('pulser')]
    s_extra = np.nan
    pulls = np.array([])
    if len(val) >= 5:
        t_v, g_v, e2 = map(np.array, zip(*val))
        pulls = (t_v - g_v) / np.sqrt(e2)
        s_extra = extra_scatter(t_v, g_v, e2)
        print(f'validation: {len(val)} pixels with N ≥ {args.n_val}: pull mean {np.mean(pulls):+.2f}, '
              f'RMS {np.sqrt(np.mean(pulls ** 2)):.2f}; extra per-pixel scatter not described by '
              f'the pulser: {100 * s_extra:.1f} %')
    else:
        print(f'validation: only {len(val)} pixels with N ≥ {args.n_val} -- need more tracks')

    # --- statistics forecast -----------------------------------------------------------
    n_meas, n_pix_tile = len(y), len(layout.keys)
    for prec in (0.10, 0.05):
        n_need = (1.2533 * width / prec) ** 2
        print(f'for {100 * prec:.0f} % precision: ~{n_need:.0f} measurements per pixel '
              f'(~{n_need * n_pix_tile / max(n_meas, 1):.0f}x this input) or per chip '
              f'(~{n_need * 100 / max(n_meas, 1):.1f}x this input)')

    # --- write ---------------------------------------------------------------------------
    path = f'{args.out_prefix}_final_gains.csv'
    with open(path, 'w', newline='') as f:
        wr = csv.writer(f)
        wr.writerow(['chip_id', 'channel_id', 'x_mm', 'y_mm', 'gain_mV_per_ke', 'gain_err', 'e_per_mV',
                     'e_per_mV_err', 'source', 'pulser_rel_gain', 'pulser_rel_gain_err', 'n_track',
                     'track_gain', 'track_gain_err'])
        for r in rows:
            wr.writerow([r[0], r[1], f'{r[2]:.3f}', f'{r[3]:.3f}', f'{r[4]:.5g}', f'{r[5]:.3g}',
                         f'{r[6]:.5g}', f'{r[7]:.3g}', r[8], f'{r[9]:.5g}', f'{r[10]:.3g}', r[11],
                         f'{r[12]:.5g}', f'{r[13]:.3g}'])
    js = {f'{r[0]}-{r[1]}': dict(gain_mv_per_ke=r[4], gain_err=r[5], e_per_mv=r[6], source=r[8])
          for r in rows if np.isfinite(r[4])}
    with open(f'{args.out_prefix}_final_gains.json', 'w') as f:
        json.dump(dict(method=args.method, scale=args.scale, global_scale=s_glob,
                       global_scale_err=s_glob_err, global_scale_shape_err=s_shape_err,
                       kappa=kappa, kappa_err=kappa_err, inputs=paths, pulser=args.pulser,
                       gains=js), f, indent=1)
    print(f'wrote {path} and {args.out_prefix}_final_gains.json')
    if not args.no_plots:
        make_plots(args, rows, chip_rows, layout, y, s_glob, s_glob_err, s_anchor, s_anchor_err, pulls)


def make_plots(args, rows, chip_rows, layout, y, s_glob, s_glob_err, s_anchor, s_anchor_err, pulls):
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    g = np.array([r[4] for r in rows])
    fig, axs = plt.subplots(2, 3, figsize=(17, 10))
    gc.plot_tile_map(axs[0, 0], [r[2] for r in rows], [r[3] for r in rows], g, 'gain [mV/ke-]',
                     vmin=0.8 * s_glob, vmax=1.2 * s_glob, cmap='coolwarm')
    axs[0, 0].set_title(f'final gains ({args.method}, {args.scale} scale)')
    chips = sorted(chip_rows)
    gc.plot_chip_map(axs[0, 1], layout.chip_grid(), chips, [chip_rows[c][0] / s_glob for c in chips],
                     'S_chip / S_global', vmin=0.8, vmax=1.2, cmap='coolwarm',
                     annotate=[chip_rows[c][2] for c in chips], fmt='n={:.0f}')
    axs[0, 1].set_title('per-chip scale (n = measurements; chips below --min_chip_n use the global S)',
                        fontsize=9)
    a = axs[0, 2]
    a.hist(y, bins=np.linspace(0, np.percentile(y, 98), 60), histtype='stepfilled', alpha=0.6)
    a.axvline(s_glob, color='r', label=f'pooled S = {s_glob:.3f} ± {s_glob_err:.3f}')
    if np.isfinite(s_anchor):
        a.axvspan(s_anchor - s_anchor_err, s_anchor + s_anchor_err, color='g', alpha=0.3,
                  label=f'anchor S = {s_anchor:.3f} ± {s_anchor_err:.3f}')
    a.set_xlabel('ratio / pulser rel. gain  [mV/ke-]')
    a.legend(fontsize=8)
    a.set_title('pulser-normalised track measurements')
    a = axs[1, 0]
    if len(pulls):
        a.hist(np.clip(pulls, -6, 6), bins=np.linspace(-6, 6, 49), histtype='stepfilled', alpha=0.6)
        a.set_title(f'validation pulls: mean {np.mean(pulls):+.2f}, RMS {np.sqrt(np.mean(pulls ** 2)):.2f}')
    else:
        a.text(0.5, 0.5, f'no pixel with ≥ {args.n_val} measurements yet', ha='center', transform=a.transAxes)
    a.set_xlabel('(track gain - S·r) / σ')
    a = axs[1, 1]
    sel = [r for r in rows if r[11] >= args.n_val and np.isfinite(r[12]) and np.isfinite(r[9])]
    if sel:
        a.errorbar([r[9] for r in sel], [r[12] for r in sel], yerr=[r[13] for r in sel], fmt='o', ms=3,
                   alpha=0.6)
        xx = np.array([min(r[9] for r in sel), max(r[9] for r in sel)])
        a.plot(xx, s_glob * xx, 'r-', lw=1, label='S_global · r')
        a.legend(fontsize=8)
    a.set_xlabel('pulser relative gain r')
    a.set_ylabel('track-only pixel gain [mV/ke-]')
    a.set_title(f'pixels with ≥ {args.n_val} track measurements')
    a = axs[1, 2]
    n = np.array([r[11] for r in rows])
    a.hist(n, bins=np.arange(-0.5, max(n.max(), 5) + 1.5, 1))
    a.set_xlabel('track measurements per pixel')
    a.set_yscale('log')
    a.set_title(f'{(n > 0).sum()} of {len(n)} pixels have ≥ 1')
    fig.tight_layout()
    fig.savefig(f'{args.out_prefix}_combine.png', dpi=110)
    plt.close(fig)
    print(f'wrote {args.out_prefix}_combine.png')


if __name__ == '__main__':
    main()
