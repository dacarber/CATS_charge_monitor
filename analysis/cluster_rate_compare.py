#!/usr/bin/env python3
"""Cluster rate vs total charge (q) or number of hits (nhit), compared across runs.

Looks in ``runs/<run>/clustered_data/clustered_*.h5`` for every run, histograms the
chosen cluster variable, and divides by the run's livetime so runs of different
length can be overlaid as a rate (Hz per bin, or Hz per unit with --per-unit).

Examples
--------
    # list runs that have clustered files
    python3 cluster_rate_compare.py --list

    # interactive run picker, charge spectrum, log y
    python3 cluster_rate_compare.py --var q --logy

    # pick runs by name (substring match), nhit, log-log, ratio to the first run
    python3 cluster_rate_compare.py --runs cosmic neutron_source --var nhit \\
        --logx --logy --ratio -o nhit_compare.png
"""
import argparse
import glob
import os
import sys

import h5py
import matplotlib.pyplot as plt
import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_RUNS_DIR = os.path.join(os.path.dirname(HERE), 'runs')

VAR_LABELS = {'q': 'Cluster total charge q [mV]', 'nhit': 'Cluster nhit'}


# ----------------------------------------------------------------------------- runs
def find_runs(runs_dir):
    """Return {run_name: [clustered file paths]} for runs with at least one file."""
    runs = {}
    for d in sorted(os.listdir(runs_dir)):
        files = sorted(glob.glob(os.path.join(runs_dir, d, 'clustered_data', 'clustered_*.h5')))
        if files:
            runs[d] = files
    return runs


def pick_runs(available, requested):
    """Resolve requested names (exact, substring, or index) or prompt interactively."""
    names = list(available)
    if not requested:
        for i, n in enumerate(names):
            print(f'  [{i}] {n}  ({len(available[n])} files)')
        raw = input('Select runs (indices or names, space/comma separated): ')
        requested = raw.replace(',', ' ').split()
    chosen = []
    for r in requested:
        if r.isdigit() and int(r) < len(names):
            match = [names[int(r)]]
        elif r in names:
            match = [r]
        else:
            match = [n for n in names if r in n]
        if len(match) != 1:
            sys.exit(f'"{r}" matched {match or "no runs"}; be more specific.')
        if match[0] not in chosen:
            chosen.append(match[0])
    if not chosen:
        sys.exit('No runs selected.')
    return chosen


# ----------------------------------------------------------------------------- data
def file_livetime(unix):
    """Livetime in seconds covered by one clustered file, from cluster unix stamps."""
    # unix stamps are whole seconds, so +1 counts both the first and last second.
    # Alternative for dead-time-aware livetime: len(np.unique(unix)) (but that
    # under-counts quiet runs where real seconds can have zero clusters).
    return float(unix.max() - unix.min() + 1)


def load_run(files, var, min_nhit, max_files=None, triggered=False):
    """Concatenate `var` over a run's files and accumulate livetime.

    ``triggered`` keeps only clusters matched to an external (t0) trigger. The
    clusterer marks a match with ``nTriggers > 0``; unmatched clusters have
    ``t0 = 0`` and ``ext_trig_index = 0`` (not -1), so the index can't be used.
    """
    vals, livetime = [], 0.0
    for f in files[:max_files]:
        try:
            with h5py.File(f, 'r') as h:
                cols = [var, 'nhit', 'unix'] + (['nTriggers'] if triggered else [])
                c = h['clusters'].fields(list(dict.fromkeys(cols)))[:]
        except (OSError, KeyError) as e:
            print(f'  skipping {os.path.basename(f)}: {e}')
            continue
        if len(c) == 0:
            continue
        livetime += file_livetime(c['unix'])
        keep = c['nhit'] >= min_nhit
        if triggered:
            keep &= c['nTriggers'] > 0
        c = c[keep]
        vals.append(c[var])
    vals = np.concatenate(vals) if vals else np.array([])
    return vals, livetime


# ----------------------------------------------------------------------------- plot
def make_bins(all_vals, var, nbins, logx, lo, hi):
    if lo is None:  # robust auto range: ignore q <= 0 and the extreme low tail
        pos = all_vals[all_vals > 0]
        lo = 1 if var == 'nhit' else (np.percentile(pos, 0.1) if len(pos) else 1e-3)
    hi = hi if hi is not None else np.percentile(all_vals, 99.9)
    if logx and var == 'nhit':  # log-spaced but snapped to integers: no empty comb bins
        edges = np.unique(np.round(np.geomspace(max(lo, 1), hi + 1, nbins + 1)))
        return edges - 0.5
    if logx:
        return np.geomspace(max(lo, 1e-3), hi, nbins + 1)
    if var == 'nhit':  # integer edges so each bin holds whole hit counts
        step = max(1, int(np.ceil((hi - lo) / nbins)))
        return np.arange(np.floor(lo) - 0.5, hi + step, step)
    return np.linspace(lo, hi, nbins + 1)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--runs-dir', default=DEFAULT_RUNS_DIR)
    ap.add_argument('--list', action='store_true', help='list runs with clustered data and exit')
    ap.add_argument('--runs', nargs='+', help='run names / substrings / indices (prompt if omitted)')
    ap.add_argument('--var', choices=['q', 'nhit'], default='q')
    ap.add_argument('--bins', type=int, default=100)
    ap.add_argument('--min', type=float, dest='lo', help='lower edge of x range')
    ap.add_argument('--max', type=float, dest='hi', help='upper edge of x range')
    ap.add_argument('--min-nhit', type=int, default=1, help='drop clusters with fewer hits')
    ap.add_argument('--triggered', action='store_true',
                    help='only clusters with an associated t0 (external trigger)')
    ap.add_argument('--logx', action='store_true')
    ap.add_argument('--logy', action='store_true')
    ap.add_argument('--per-unit', action='store_true', help='divide rate by bin width (Hz/unit)')
    ap.add_argument('--ratio', action='store_true', help='add a panel of each run / first run')
    ap.add_argument('--max-files', type=int, help='only read the first N files per run (quick look)')
    ap.add_argument('-o', '--output', help='save figure here instead of showing it')
    args = ap.parse_args()

    available = find_runs(args.runs_dir)
    if args.list or not available:
        for i, (n, fs) in enumerate(available.items()):
            print(f'  [{i}] {n}  ({len(fs)} files)')
        if not available:
            print(f'No clustered files under {args.runs_dir}')
        return

    chosen = pick_runs(available, args.runs)
    data = {}
    for run in chosen:
        print(f'Loading {run} ...')
        vals, lt = load_run(available[run], args.var, args.min_nhit, args.max_files,
                            args.triggered)
        if lt <= 0 or len(vals) == 0:
            print(f'  no usable clusters in {run}, skipping')
            continue
        print(f'  {len(vals)} clusters, livetime {lt:.0f} s, mean rate {len(vals) / lt:.2f} Hz')
        data[run] = (vals, lt)
    if not data:
        sys.exit('Nothing to plot.')

    bins = make_bins(np.concatenate([v for v, _ in data.values()]), args.var,
                     args.bins, args.logx, args.lo, args.hi)
    widths, centers = np.diff(bins), 0.5 * (bins[1:] + bins[:-1])

    if args.ratio and len(data) > 1:
        fig, (ax, axr) = plt.subplots(2, 1, sharex=True, figsize=(9, 7),
                                      gridspec_kw={'height_ratios': [3, 1]})
    else:
        fig, ax = plt.subplots(figsize=(9, 5.5))
        axr = None

    rates = {}
    for run, (vals, lt) in data.items():
        counts, _ = np.histogram(vals, bins)
        norm = lt * (widths if args.per_unit else 1.0)
        rate, err = counts / norm, np.sqrt(counts) / norm
        step = ax.stairs(rate, bins, label=f'{run}  ({len(vals) / lt:.2f} Hz)', linewidth=1.4)
        color = step.get_edgecolor()
        rates[run] = (rate, err, color)
        ax.errorbar(centers, rate, yerr=err, fmt='none', alpha=0.35, color=color)

    ax.set_ylabel('Cluster rate [Hz/unit]' if args.per_unit else 'Cluster rate [Hz / bin]')
    trig_txt = ', t0-triggered only' if args.triggered else ''
    ax.set_title(f'Cluster rate vs {args.var}  (nhit ≥ {args.min_nhit}{trig_txt})')
    ax.legend(fontsize=8)
    ax.grid(alpha=0.3)
    if args.logy:
        ax.set_yscale('log')
    if args.logx:
        ax.set_xscale('log')
    ax.set_xlim(bins[0], bins[-1])

    if axr is not None:
        ref_name = next(iter(rates))
        ref, ref_err, _ = rates[ref_name]
        for run, (rate, err, color) in list(rates.items())[1:]:
            with np.errstate(divide='ignore', invalid='ignore'):
                r = rate / ref
                rerr = r * np.sqrt((err / rate) ** 2 + (ref_err / ref) ** 2)
            axr.errorbar(centers, r, yerr=rerr, fmt='.', ms=3, color=color)
        axr.axhline(1, color='k', lw=0.8)
        axr.set_ylabel('ratio to\nfirst run')
        ax.set_title(ax.get_title() + f'\nratio reference: {ref_name}', fontsize=10)
        axr.grid(alpha=0.3)
        if args.logy:
            axr.set_yscale('log')
        axr.set_xlabel(VAR_LABELS[args.var])
    else:
        ax.set_xlabel(VAR_LABELS[args.var])

    fig.tight_layout()
    if args.output:
        fig.savefig(args.output, dpi=150)
        print(f'Saved {args.output}')
    else:
        plt.show()


if __name__ == '__main__':
    main()
