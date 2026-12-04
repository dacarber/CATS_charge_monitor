#!/usr/bin/env python3
"""Relative per-pixel gain from an on-chip test-pulse amplitude scan.

Input: one or more scan files written on the DAQ machine by
``larpix-10x10-scripts/pulser_gain_scan.py`` (``<tile>-pulser-gain-scan_<ts>.h5``):

  schedule -- every (chip, channel, dac_step) actually pulsed, with n_pulses
  hits     -- every data packet seen in a pulse window, tagged with the pulsed
              channel, dac_step, pulse_index and window_index
  windows  -- one row per pulse window

For each pixel, the ADC of the first test-pulse hit in each window is averaged per
DAC step, and the efficient (>= --eff_min), unsaturated (mean <= --adc_max) points
are fitted with

    ADC = a + b * dac_step .

The slope b (ADC counts per DAC count) is gain x injection capacitance. It does
not depend on the pedestal, which only moves the intercept a. Relative gains:

    rel_gain_tile = b / median(b over the tile)
    rel_gain_chip = b / median(b over the pixel's own chip)

``csa_testpulse_dac`` is one register per chip, so DAC non-linearity and any
chip-level capacitor offset are common to a chip's pixels: ``rel_gain_chip`` is
immune to them, ``rel_gain_tile`` keeps them (combine_pixel_gains.py rescales
per chip with track data, which absorbs exactly that).

Outputs ``<prefix>_relgain.csv`` (one row per pixel), ``<prefix>_chips.csv`` and
summary / example-fit plots.

Usage:
    python3 pulser_relative_gain.py tile-id-*-pulser-gain-scan_*.h5 -o pulser_run1
    python3 pulser_relative_gain.py scan.h5 --pedestal ped.h5   # + intercept vs pedestal
"""

from __future__ import annotations

import argparse
import csv
import glob
import os

import h5py
import numpy as np

import gain_core as gc

STATUS = ('ok', 'no_hits', 'few_points', 'bad_slope', 'nonlinear')
SCAN_FORMAT = 'larpix-pulser-gain-scan'
# scan-file 'hits' rows (format_version 1.0, written by pulser_gain_scan.py)
HIT_DTYPE = np.dtype([('io_group', 'u1'), ('io_channel', 'u1'), ('chip_id', 'u1'),
                      ('channel_id', 'u1'), ('dataword', 'u1'), ('timestamp', 'u8'),
                      ('trigger_type', 'u1'), ('valid_parity', 'u1'), ('pulse_channel', 'u1'),
                      ('dac_step', 'u1'), ('pulse_index', 'u2'), ('window_index', 'u4')])


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------
def load_scans(paths):
    """Concatenate schedule + hits of several scan files.

    ``window_index`` is offset per file so windows stay unique; repeated
    (chip, channel, dac_step) schedule rows are summed later.
    """
    schedules, hits, attrs = [], [], []
    offset = 0
    for p in paths:
        with h5py.File(p, 'r') as f:
            a = dict(f.attrs)
            if a.get('format', '') not in (SCAN_FORMAT, SCAN_FORMAT.encode()):
                print(f'WARNING: {p} has format={a.get("format")!r}, expected {SCAN_FORMAT!r}')
            s = f['schedule'][:]
            h = f['hits'][:].astype(HIT_DTYPE) if 'hits' in f else np.zeros(0, dtype=HIT_DTYPE)
            n_win = len(f['windows']) if 'windows' in f else 0
        if len(h):
            h = h.copy()
            h['window_index'] = h['window_index'] + offset
            offset = max(offset + n_win, int(h['window_index'].max()) + 1)
        else:
            offset += n_win
        schedules.append(s)
        hits.append(h)
        attrs.append(a)
        print(f'{os.path.basename(p)}: {len(s)} schedule rows, {len(h)} hits, {n_win} windows')
    return np.concatenate(schedules), np.concatenate(hits), attrs


# ---------------------------------------------------------------------------
# Per (pixel, dac_step) points
# ---------------------------------------------------------------------------
def point_stats(schedule, hits):
    """One row per (pixel, dac_step): pulses, windows with a hit, robust ADC stats."""
    # denominators: sum n_pulses over repeated schedule rows
    skey = gc.pixel_key(schedule['chip_id'], schedule['channel_id']) * 256 + schedule['dac_step']
    gkeys, inv = np.unique(skey, return_inverse=True)
    n_pulses = np.bincount(inv, weights=schedule['n_pulses']).astype(int)

    # numerators: first natural-trigger hit on the pulsed channel per (window, chip)
    tgt = hits[(hits['channel_id'] == hits['pulse_channel']) & (hits['valid_parity'] == 1)
               & (hits['trigger_type'] == 0)]
    wc = tgt['window_index'].astype(np.int64) * 256 + tgt['chip_id']
    _, first = np.unique(wc, return_index=True)          # first occurrence = arrival order
    tgt = tgt[np.sort(first)]
    hkey = gc.pixel_key(tgt['chip_id'], tgt['channel_id']) * 256 + tgt['dac_step']

    order = np.argsort(hkey, kind='stable')
    hkey, adc = hkey[order], tgt['dataword'][order].astype(float)
    if len(hkey):
        starts = np.r_[0, np.flatnonzero(np.diff(hkey)) + 1]
        ends = np.r_[starts[1:], len(hkey)]
    else:
        starts = ends = np.zeros(0, dtype=int)

    n = len(gkeys)
    pts = np.zeros(n, dtype=[('key', 'i8'), ('chip', 'i4'), ('channel', 'i4'), ('dac_step', 'i4'),
                             ('n_pulses', 'i4'), ('n_hits', 'i4'), ('n_used', 'i4'), ('eff', 'f8'),
                             ('mean', 'f8'), ('std', 'f8'), ('sem', 'f8'), ('max_adc', 'i4')])
    pts['key'] = gkeys // 256
    pts['chip'], pts['channel'] = gc.split_key(pts['key'])
    pts['dac_step'] = gkeys % 256
    pts['n_pulses'] = n_pulses
    pts['mean'] = pts['std'] = pts['sem'] = np.nan
    pos = np.searchsorted(gkeys, hkey[starts])
    for p, s, e in zip(pos, starts, ends):
        if p >= n or gkeys[p] != hkey[s]:
            continue                                  # hit for a step not in the schedule
        v = adc[s:e]
        med = np.median(v)
        mad = 1.4826 * np.median(np.abs(v - med))
        keep = np.abs(v - med) <= max(4.0, 5.0 * mad)   # drop the odd cosmic/noise hit
        v = v[keep]
        pts['n_hits'][p] = e - s
        pts['n_used'][p] = len(v)
        pts['mean'][p] = v.mean()
        pts['std'][p] = v.std(ddof=1) if len(v) > 1 else np.nan
        pts['max_adc'][p] = int(adc[s:e].max())
    pts['eff'] = pts['n_hits'] / np.maximum(pts['n_pulses'], 1)
    # error on the mean, with a floor for ADC quantisation (1/sqrt(12) per sample)
    sd = np.where(np.isfinite(pts['std']), np.maximum(pts['std'], 0.5), 1.0)
    pts['sem'] = sd / np.sqrt(np.maximum(pts['n_used'], 1))
    return pts


# ---------------------------------------------------------------------------
# Per-pixel fit
# ---------------------------------------------------------------------------
def _eff50(steps, eff):
    """DAC step where the trigger efficiency first reaches 50 % (linear interp)."""
    above = np.flatnonzero(eff >= 0.5)
    if len(above) == 0 or above[0] == 0:
        return np.nan                      # never turns on / already on at the first step
    i = above[0]
    s0, s1, e0, e1 = steps[i - 1], steps[i], eff[i - 1], eff[i]
    return s0 + (0.5 - e0) * (s1 - s0) / (e1 - e0) if e1 != e0 else s1


def fit_pixels(pts, eff_min=0.9, adc_max=230.0, min_points=3, chi2_max=25.0):
    keys, starts = np.unique(pts['key'], return_index=True)
    ends = np.r_[starts[1:], len(pts)]
    out = np.zeros(len(keys), dtype=[
        ('key', 'i8'), ('chip', 'i4'), ('channel', 'i4'), ('status', 'i4'), ('n_points', 'i4'),
        ('slope', 'f8'), ('slope_err', 'f8'), ('intercept', 'f8'), ('intercept_err', 'f8'),
        ('chi2_ndf', 'f8'), ('eff50_dac', 'f8'), ('max_eff', 'f8')])
    out['key'] = keys
    out['chip'], out['channel'] = gc.split_key(keys)
    for f in ('slope', 'slope_err', 'intercept', 'intercept_err', 'chi2_ndf'):
        out[f] = np.nan
    for i, (s, e) in enumerate(zip(starts, ends)):
        p = pts[s:e][np.argsort(pts['dac_step'][s:e])]
        out['max_eff'][i] = p['eff'].max()
        out['eff50_dac'][i] = _eff50(p['dac_step'].astype(float), p['eff'])
        if p['n_hits'].sum() == 0:
            out['status'][i] = STATUS.index('no_hits')
            continue
        good = (p['eff'] >= eff_min) & (p['mean'] <= adc_max) & (p['n_used'] >= 3)
        out['n_points'][i] = good.sum()
        if good.sum() < min_points:
            out['status'][i] = STATUS.index('few_points')
            continue
        x = p['dac_step'][good].astype(float)
        y = p['mean'][good]
        w = 1.0 / p['sem'][good] ** 2
        X = np.column_stack([np.ones_like(x), x])
        cov = np.linalg.inv(X.T @ (w[:, None] * X))
        a, b = cov @ (X.T @ (w * y))
        ndf = len(x) - 2
        chi2 = float(np.sum(w * (y - a - b * x) ** 2))
        chi2_ndf = chi2 / ndf if ndf > 0 else np.nan
        if ndf > 0 and chi2_ndf > 1:
            cov = cov * chi2_ndf              # inflate errors for extra scatter
        out['intercept'][i], out['slope'][i] = a, b
        out['intercept_err'][i], out['slope_err'][i] = np.sqrt(np.diag(cov))
        out['chi2_ndf'][i] = chi2_ndf
        if b <= 0:
            out['status'][i] = STATUS.index('bad_slope')
        elif np.isfinite(chi2_ndf) and chi2_ndf > chi2_max:
            out['status'][i] = STATUS.index('nonlinear')
        else:
            out['status'][i] = STATUS.index('ok')
    return out


def relative_gains(fits, min_chip_ok=5):
    ok = fits['status'] == 0
    med = np.median(fits['slope'][ok]) if ok.any() else np.nan
    rel_tile = fits['slope'] / med
    rel_tile_err = fits['slope_err'] / med
    rel_chip = np.full(len(fits), np.nan)
    chips = np.unique(fits['chip'])
    chip_rows = []
    for chip in chips:
        m = fits['chip'] == chip
        mo = m & ok
        cmed = np.median(fits['slope'][mo]) if mo.sum() >= min_chip_ok else np.nan
        rel_chip[m] = fits['slope'][m] / cmed
        chip_rows.append((int(chip), int(mo.sum()), cmed, cmed / med))
    return med, rel_tile, rel_tile_err, rel_chip, chip_rows


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------
def write_csvs(prefix, fits, x, y, rel_tile, rel_tile_err, rel_chip, chip_rows, ped_adc):
    path = f'{prefix}_relgain.csv'
    with open(path, 'w', newline='') as f:
        wr = csv.writer(f)
        wr.writerow(['chip_id', 'channel_id', 'x_mm', 'y_mm', 'status', 'n_points',
                     'slope_adc_per_dac', 'slope_err', 'intercept_adc', 'intercept_err',
                     'chi2_ndf', 'eff50_dac', 'max_eff', 'rel_gain_tile', 'rel_gain_tile_err',
                     'rel_gain_chip', 'pedestal_adc'])
        for i, r in enumerate(fits):
            wr.writerow([r['chip'], r['channel'], f'{x[i]:.3f}', f'{y[i]:.3f}',
                         STATUS[r['status']], r['n_points'],
                         f'{r["slope"]:.5g}', f'{r["slope_err"]:.3g}', f'{r["intercept"]:.4g}',
                         f'{r["intercept_err"]:.3g}', f'{r["chi2_ndf"]:.3g}', f'{r["eff50_dac"]:.3g}',
                         f'{r["max_eff"]:.3f}', f'{rel_tile[i]:.5f}', f'{rel_tile_err[i]:.5f}',
                         f'{rel_chip[i]:.5f}', f'{ped_adc[i]:.3f}'])
    print(f'wrote {path}')
    path = f'{prefix}_chips.csv'
    with open(path, 'w', newline='') as f:
        wr = csv.writer(f)
        wr.writerow(['chip_id', 'n_ok', 'median_slope_adc_per_dac', 'rel_to_tile'])
        for chip, n_ok, cmed, rel in chip_rows:
            wr.writerow([chip, n_ok, f'{cmed:.5g}', f'{rel:.5f}'])
    print(f'wrote {path}')


def make_plots(prefix, fits, pts, x, y, rel_tile, rel_chip, chip_rows, chip_grid, ped_adc,
               eff_min=0.9, adc_max=230.0):
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt

    ok = fits['status'] == 0
    fig, ax = plt.subplots(2, 2, figsize=(13, 11))
    gc.plot_tile_map(ax[0, 0], x, np.asarray(y), np.where(ok, rel_tile, np.nan),
                     'relative gain (tile-normalised)', vmin=0.8, vmax=1.2, cmap='coolwarm')
    ax[0, 0].set_title(f'pulser relative gain: {ok.sum()} ok / {len(fits)} pixels')
    bins = np.linspace(0.6, 1.4, 81)
    for vals, lab in ((rel_tile, 'tile-normalised'), (rel_chip, 'chip-normalised')):
        v = vals[ok & np.isfinite(vals)]
        ax[0, 1].hist(v, bins=bins, histtype='step', lw=1.5,
                      label=f'{lab}: robust RMS {100 * gc.robust_rel_width(v):.1f} %')
    ax[0, 1].set_xlabel('relative gain')
    ax[0, 1].set_ylabel('pixels')
    ax[0, 1].legend()
    counts = ', '.join(f'{s}: {(fits["status"] == k).sum()}' for k, s in enumerate(STATUS))
    ax[0, 1].set_title(counts, fontsize=8)
    chips = [r[0] for r in chip_rows]
    gc.plot_chip_map(ax[1, 0], chip_grid, chips, [r[3] for r in chip_rows],
                     'chip median slope / tile median', vmin=0.85, vmax=1.15, cmap='coolwarm',
                     annotate=[r[1] for r in chip_rows], fmt='n={:.0f}')
    ax[1, 0].set_title('per-chip median slope (chip-level injection/DAC + gain)')
    gc.plot_tile_map(ax[1, 1], x, np.asarray(y), fits['eff50_dac'], '50 % trigger point [DAC]',
                     cmap='viridis')
    ax[1, 1].set_title('trigger turn-on [DAC]  (white: on below first step, or never)', fontsize=10)
    fig.tight_layout()
    fig.savefig(f'{prefix}_summary.png', dpi=130)
    plt.close(fig)
    print(f'wrote {prefix}_summary.png')

    # example fits: random ok pixels + the worst chi2
    rng = np.random.default_rng(0)
    okidx = np.flatnonzero(ok)
    pick = list(rng.choice(okidx, size=min(6, len(okidx)), replace=False)) if len(okidx) else []
    fitted = np.flatnonzero(np.isfinite(fits['chi2_ndf']))
    worst = fitted[np.argsort(fits['chi2_ndf'][fitted])[::-1][:3]] if len(fitted) else []
    pick += [i for i in worst if i not in pick]
    fig, axs = plt.subplots(3, 3, figsize=(13, 10))
    for a, i in zip(axs.flat, pick):
        r = fits[i]
        p = pts[pts['key'] == r['key']]
        p = p[np.argsort(p['dac_step'])]
        used = (p['eff'] >= eff_min) & (p['mean'] <= adc_max) & (p['n_used'] >= 3)
        a.errorbar(p['dac_step'][used], p['mean'][used], yerr=p['sem'][used], fmt='o', ms=4,
                   color='tab:blue', label='mean ADC (fitted)')
        a.errorbar(p['dac_step'][~used], p['mean'][~used], yerr=p['sem'][~used], fmt='o', ms=4,
                   mfc='none', color='tab:blue', label='not fitted (eff/saturation)')
        if np.isfinite(r['slope']):
            xx = np.array([0, p['dac_step'].max()])
            a.plot(xx, r['intercept'] + r['slope'] * xx, 'r-', lw=1,
                   label=f'b={r["slope"]:.3f}±{r["slope_err"]:.3f}, χ²/ndf={r["chi2_ndf"]:.2g}')
        if np.isfinite(ped_adc[i]):
            a.axhline(ped_adc[i], color='0.5', ls=':', lw=1, label='pedestal')
        a2 = a.twinx()
        a2.plot(p['dac_step'], p['eff'], 's--', color='tab:green', ms=3, lw=0.8)
        a2.set_ylim(0, 1.15)
        a2.set_ylabel('efficiency', color='tab:green', fontsize=7)
        a.set_title(f'chip {r["chip"]} ch {r["channel"]} [{STATUS[r["status"]]}]', fontsize=9)
        a.set_xlabel('DAC step')
        a.set_ylabel('ADC')
        a.legend(fontsize=6, loc='upper left')
    for a in list(axs.flat)[len(pick):]:
        a.axis('off')
    fig.tight_layout()
    fig.savefig(f'{prefix}_fits.png', dpi=120)
    plt.close(fig)
    print(f'wrote {prefix}_fits.png')

    if np.isfinite(ped_adc).any():
        fig, a = plt.subplots(figsize=(6, 5))
        m = ok & np.isfinite(ped_adc)
        a.scatter(ped_adc[m], fits['intercept'][m], s=3, alpha=0.5)
        lim = [np.nanmin(ped_adc[m]) - 2, np.nanmax(ped_adc[m]) + 2]
        a.plot(lim, lim, 'r--', lw=1)
        a.set_xlabel('pedestal [ADC]')
        a.set_ylabel('fit intercept [ADC]')
        d = fits['intercept'][m] - ped_adc[m]
        a.set_title(f'intercept - pedestal: median {np.median(d):+.2f}, '
                    f'robust RMS {1.4826 * np.median(np.abs(d - np.median(d))):.2f} ADC', fontsize=9)
        fig.tight_layout()
        fig.savefig(f'{prefix}_pedestal.png', dpi=120)
        plt.close(fig)
        print(f'wrote {prefix}_pedestal.png')


# ---------------------------------------------------------------------------
def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('inputs', nargs='+', help='pulser scan file(s) (globs allowed)')
    ap.add_argument('-o', '--out_prefix', default='pulser_relgain')
    ap.add_argument('--eff_min', type=float, default=0.9,
                    help='min trigger efficiency for a point to enter the fit (default %(default)s)')
    ap.add_argument('--adc_max', type=float, default=230.0,
                    help='max mean ADC of a fitted point, to stay clear of 255 saturation (default %(default)s)')
    ap.add_argument('--min_points', type=int, default=3)
    ap.add_argument('--chi2_max', type=float, default=25.0,
                    help='flag a pixel "nonlinear" above this chi2/ndf (default %(default)s)')
    ap.add_argument('--pedestal', help='optional pedestal (ndlar *_evd_ped.json or pedestal_qc .h5) '
                                       'to compare with the fit intercepts')
    ap.add_argument('--layout', help='layout-2.4.0.yaml (default: charge_reco/charge_layout)')
    ap.add_argument('--no_plots', action='store_true')
    args = ap.parse_args(argv)

    paths = sorted({p for pat in args.inputs for p in (glob.glob(pat) or [pat])})
    schedule, hits, _ = load_scans(paths)
    pts = point_stats(schedule, hits)
    fits = fit_pixels(pts, args.eff_min, args.adc_max, args.min_points, args.chi2_max)
    med, rel_tile, rel_tile_err, rel_chip, chip_rows = relative_gains(fits)

    layout = gc.load_layout(args.layout)
    x, y = layout.xy(fits['key'])
    ped_adc = np.full(len(fits), np.nan)
    if args.pedestal:
        peds = gc.load_pedestals(args.pedestal)
        ped_mv, missing = peds.lookup(fits['key'])
        ped_adc = np.where(missing, np.nan, (ped_mv - gc.VCM_MV) / gc.ADC_LSB_MV)
        print(f'pedestals: {peds.source}, {len(peds)} pixels')

    ok = fits['status'] == 0
    print()
    for k, s in enumerate(STATUS):
        print(f'  {s:12s} {(fits["status"] == k).sum():5d}')
    print(f'tile median slope: {med:.4f} ADC/DAC')
    print(f'relative-gain spread (robust RMS): tile {100 * gc.robust_rel_width(rel_tile[ok]):.2f} %, '
          f'within chip {100 * gc.robust_rel_width(rel_chip[ok & np.isfinite(rel_chip)]):.2f} %, '
          f'chip-to-chip {100 * gc.robust_rel_width(np.array([r[3] for r in chip_rows])):.2f} %')

    write_csvs(args.out_prefix, fits, x, y, rel_tile, rel_tile_err, rel_chip, chip_rows, ped_adc)
    if not args.no_plots:
        make_plots(args.out_prefix, fits, pts, x, y, rel_tile, rel_chip, chip_rows,
                   layout.chip_grid(), ped_adc, args.eff_min, args.adc_max)


if __name__ == '__main__':
    main()
