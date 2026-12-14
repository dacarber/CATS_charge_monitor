#!/usr/bin/env python3
"""Event displays of the per-track steps of the cosmic-track gain (gain_offline.py).

One PNG per track, six panels:
  1. top view (x-y): pixels coloured by charge, core vs non-core pixels, the gain
     skeleton (ends not pinned, extended to the anode) and the old pinned skeleton;
  2. side view (along-track vs drift distance z): hits (core / non-core), the
     skeleton cut into ``seg_mm`` pieces (used for the gain / rejected), the 10 us
     drift bins of the energy test with the track-end bins shaded;
  3. anode zoom: candidate anode pixels, their skeleton chord, the ``center`` pick
     (closest to the skeleton in x-y, d_perp) and the ``start_hit`` pixel;
  4. per piece: dQ/dx / expected MIP [mV/ke-] -- each selected piece is one
     ``segment`` gain measurement; rejected pieces say why;
  5. dE/dx per drift bin (energy test, recombination inverted) with the gain S,
     track-end bins hollow (left out of the dE/dx plot);
  6. the numbers.

    python3 analysis/gain_event_display.py <lifetime_out_dir> [--n 3] [--track KEY ...]
        [--gain 4.345] [--lifetime fit|off] [--out DIR]

Read-only on the results except the output folder
(default <lifetime_out_dir>/gain_event_displays).
"""
import argparse
import os
import sys

import numpy as np
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt                       # noqa: E402
from matplotlib.patches import Rectangle              # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import gain_offline as go                             # noqa: E402

pc, gc, qp, tsk = go.pc, go.gc, go.qp, go.tsk
C_SEL, C_REJ, C_CORE, C_NONCORE = '#2ca02c', '#b0b0b0', '#1f77b4', '#d62728'
C_PIN, C_CENTER, C_START, C_END = '#ff7f0e', '#d62728', '#9467bd', '#ffd8d8'


# ---------------------------------------------------------------- one track's steps
def track_steps(tr, ctx, s, gain_mv_ke, bin_us=10.0):
    """Everything the gain does to one track, kept for drawing."""
    meta, pmap, peds = ctx['meta'], ctx['pmap'], ctx['peds']
    keys = pmap.keys(tr['hx'], tr['hy'])
    _, ped_adc, ped_med = peds.get(int(tr.get('run_idx', 0)), (None, {}, go.FLAT_PED_ADC))
    efield, v_mm = go.track_field(tr, meta, s)
    tau = ctx['tau'].get(tr['cls'])
    drift = np.asarray(tr['drift'], 'f8')
    hx, hy = np.asarray(tr['hx'], 'f8'), np.asarray(tr['hy'], 'f8')
    raw = np.asarray(tr['charge'], 'f8') + go.FLAT_PED_ADC
    ped = np.array([ped_adc.get(int(k), np.nan) for k in keys])
    pmiss = ~np.isfinite(ped)
    ped = np.where(pmiss, ped_med, ped)
    q_mv = go.train_charge((raw - ped) * gc.ADC_LSB_MV, drift, keys, s['train_q'],
                           s['train_gap_us'])
    if tau:
        q_mv = q_mv * np.exp(np.clip(drift, 0, None) / tau)
    xyz, poly, core = go.gain_skeleton(hx, hy, drift, v_mm, ctx['seg_mm'])
    pinned = tsk.skeleton(xyz, seg_mm=ctx['seg_mm'])
    q_use = np.where(core, q_mv, 0.0) if s['hits'] == 'core' else q_mv
    pieces = go.segment_pieces(keys, q_use, raw, pmiss, drift, xyz, poly, core,
                               ctx['seg_mm'])
    sel = set(go.segment_pieces_for_gain(pieces, s))
    for i, p in enumerate(pieces):
        p['used'] = i in sel
        p['why'] = '' if p['used'] else _why_rejected(i, p, len(pieces), s)
        p['exp_ke'] = float(go.expected_mip_dqdx(p['dx'], efield, s['muon_p_gev'], s['recomb']))
        p['ratio'] = p['q'] / p['dx'] / p['exp_ke'] if p['dx'] > 0 else np.nan
    rows = go.measure_track(tr, keys, ped_adc, ped_med, s, v_mm, ctx['pitch'], efield,
                            tau, ctx['seg_mm'], pmap.key_to_xy)
    # energy test (global gain S here; the gain page uses per-pixel gains)
    q_ke = q_use / gain_mv_ke
    nb = max(1, int(np.ceil((drift.max() + 1e-6) / bin_us)))
    dtm = nb * bin_us
    dxb = tsk.path_per_bin(poly, v_mm / 10.0, nb, dtm) * 10.0
    bi = pc.bin_index(drift, nb, dtm)
    qb = np.bincount(bi, weights=q_ke, minlength=nb)
    with np.errstate(divide='ignore', invalid='ignore'):
        dqdx = np.where(dxb >= 3.0, qb / dxb, np.nan)
    dedx = go.dedx_from_dqdx(dqdx * 1e4, efield, s['recomb'])
    end = np.zeros(nb, bool)
    end[[bi.min(), bi.max()]] = True
    return dict(tr=tr, keys=keys, drift=drift, hx=hx, hy=hy, xyz=xyz, poly=poly,
                pinned=pinned, core=core, q_mv=q_mv, pieces=pieces, rows=rows,
                efield=efield, v_mm=v_mm, tau=tau, bin_us=bin_us, nb=nb, dxb=dxb,
                dqdx=dqdx, dedx=dedx, end=end,
                dedx_mip=float(gc.mip_mpv_dedx(10.0, s['muon_p_gev'])))


def _why_rejected(i, p, n, s):
    if n > 1 and i == n - 1:
        return 'far end'
    if p['n'] < 3:
        return f"{p['n']} hits"
    if p['q'] <= 0:
        return 'no charge'
    if p['sat']:
        return 'saturated'
    if not np.isfinite(p['drift_min']) or p['drift_min'] > s['seg_max_drift_us']:
        return f"t {p['drift_min']:.0f} us"
    if p['chip_frac'] < s['seg_min_chip_frac']:
        return f"chip {p['chip_frac']:.2f}"
    return '?'


# ----------------------------------------------------------------------- drawing
def _along(poly, pts):
    """Coordinate along the track's x-y direction (anode end = 0)."""
    d = poly[-1, :2] - poly[0, :2]
    n = np.linalg.norm(d)
    d = d / n if n > 1e-6 else np.array([1.0, 0.0])
    return (np.asarray(pts)[..., :2] - poly[0, :2]) @ d


def _poly_at(poly, s_mm):
    s = np.concatenate([[0.0], np.cumsum(np.linalg.norm(np.diff(poly, axis=0), axis=1))])
    return np.column_stack([np.interp(s_mm, s, poly[:, k]) for k in range(3)])


def _piece_poly(poly, s0, s1, n=20):
    return _poly_at(poly, np.linspace(s0, s1, n))


def draw(st, s, gain_mv_ke, pitch, out_png):
    tr, poly, xyz, core = st['tr'], st['poly'], st['xyz'], st['core']
    keys, q_mv = st['keys'], st['q_mv']
    half = pitch / 2
    fig = plt.figure(figsize=(17, 10.5))
    gs = fig.add_gridspec(2, 3, width_ratios=[1, 1.25, 1], hspace=0.32, wspace=0.42)

    # ---- 1. top view
    a = fig.add_subplot(gs[0, 0])
    ukeys = np.unique(keys[keys >= 0])
    qpix = {k: q_mv[keys == k].sum() for k in ukeys}
    corepix = {k: core[keys == k].any() for k in ukeys}
    qmax = max(max(qpix.values()), 1.0) if qpix else 1.0
    cmap = plt.get_cmap('viridis')
    for k in ukeys:
        m = keys == k
        x, y = st['hx'][m][0], st['hy'][m][0]
        a.add_patch(Rectangle((x - half, y - half), pitch, pitch,
                              facecolor=cmap(min(qpix[k] / qmax, 1.0)),
                              edgecolor='k' if corepix[k] else C_NONCORE,
                              lw=0.4 if corepix[k] else 1.4, ls='-' if corepix[k] else '--'))
    a.plot(st['pinned'][:, 0], st['pinned'][:, 1], '--', color=C_PIN, lw=1.2,
           label='old skeleton (ends pinned to hits)')
    a.plot(poly[:, 0], poly[:, 1], '-', color='w', lw=3.2)
    a.plot(poly[:, 0], poly[:, 1], '-', color='k', lw=1.6, label='gain skeleton')
    a.plot(*poly[0, :2], 'o', color=C_CENTER, ms=7, label='anode end')
    sm = plt.cm.ScalarMappable(cmap=cmap, norm=plt.Normalize(0, qmax))
    fig.colorbar(sm, ax=a, fraction=0.046, pad=0.03).set_label('pixel charge [mV]', fontsize=8)
    a.plot([], [], 's', mfc='none', mec=C_NONCORE, ls='', label='no core hits (dropped)')
    a.set_aspect('equal')
    a.set_xlabel('x [mm]')
    a.set_ylabel('y [mm]')
    a.set_title('1. top view: pixels, core hits, skeleton', fontsize=10)
    a.legend(fontsize=7, loc='upper center', bbox_to_anchor=(0.5, -0.13), ncol=2)

    # ---- 2. side view
    a = fig.add_subplot(gs[0, 1])
    u_h = _along(poly, xyz)
    z_max = max(float(xyz[:, 2].max()), float(poly[:, 2].max())) + 5
    vz = st['v_mm'] * st['bin_us']
    for b in range(st['nb']):
        z0, z1 = b * vz, (b + 1) * vz
        if st['end'][b]:
            a.axhspan(z0, min(z1, z_max), color=C_END, zorder=0)
        a.axhline(z0, color='0.85', lw=0.6, zorder=0)
    a.scatter(u_h[~core], xyz[~core, 2], s=10, marker='x', color=C_NONCORE,
              label='non-core hits', zorder=2)
    a.scatter(u_h[core], xyz[core, 2], s=9, c=np.clip(q_mv[core], 0, None), cmap='viridis',
              label='core hits', zorder=2)
    a.plot(_along(poly, st['pinned']), st['pinned'][:, 2], '--', color=C_PIN, lw=1.0)
    for i, p in enumerate(st['pieces']):
        pp = _piece_poly(poly, p['s0'], p['s1'])
        a.plot(_along(poly, pp), pp[:, 2], '-', lw=5 if p['used'] else 3,
               color=C_SEL if p['used'] else C_REJ, alpha=0.8, zorder=3,
               solid_capstyle='butt')
        e = _piece_poly(poly, p['s0'], p['s0'], 1)[0]
        a.plot(_along(poly, e[None])[0], e[2], '|', color='k', ms=10, zorder=4)
        mid = _piece_poly(poly, p['s0'], p['s1'], 3)[1]
        a.annotate(str(i), (_along(poly, mid[None])[0], mid[2]), fontsize=7,
                   xytext=(4, 4), textcoords='offset points')
    a.plot([], [], '-', lw=5, color=C_SEL, label='piece used (segment)')
    a.plot([], [], '-', lw=3, color=C_REJ, label='piece rejected')
    a.fill_between([], [], color=C_END, label='track-end drift bin')
    a.set_ylim(-3, z_max)
    a.set_xlabel('along track in x-y [mm]')
    a.set_ylabel(f"drift distance z [mm]  ({st['bin_us']:.0f} us bins)")
    a.set_title(f"2. side view: {len(st['pieces'])} pieces of ~{s['_seg_mm']:.0f} mm, "
                "drift bins", fontsize=10)
    a.legend(fontsize=7, loc='best')

    # ---- 3. anode zoom
    a = fig.add_subplot(gs[0, 2])
    by = {}
    for r in st['rows']:
        by.setdefault(r['method'], []).append(r)
    p0 = poly[0]
    R = 4 * pitch
    near = poly[poly[:, 2] <= max(s['max_pixel_z_mm'] * 2, 15)]
    for k in ukeys:
        m = keys == k
        x, y = st['hx'][m][0], st['hy'][m][0]
        if abs(x - p0[0]) > R + pitch or abs(y - p0[1]) > R + pitch:
            continue
        fd = st['drift'][m].min()
        a.add_patch(Rectangle((x - half, y - half), pitch, pitch, facecolor='0.93',
                              edgecolor='0.6', lw=0.5))
        a.text(x, y - half + 0.4, f"{fd:.1f}", fontsize=6, ha='center', color='0.4',
               clip_on=True)
    for r in by.get('all', []):
        a.add_patch(Rectangle((r['x'] - half, r['y'] - half), pitch, pitch, facecolor='none',
                              edgecolor=C_SEL, lw=1.5))
        a.text(r['x'], r['y'] + half + 0.3, f"dx {r['dx_mm']:.1f} mm, Q {r['q_mv']:.0f} mV",
               fontsize=6.5, ha='center', va='bottom', clip_on=True,
               bbox=dict(fc='w', ec='none', alpha=0.75, pad=0.5))
    for r in by.get('start_hit', []):
        a.add_patch(Rectangle((r['x'] - half + 0.3, r['y'] - half + 0.3), pitch - 0.6,
                              pitch - 0.6, facecolor='none', edgecolor=C_START, lw=1.5, ls=':'))
    for r in by.get('center', []):
        a.add_patch(Rectangle((r['x'] - half, r['y'] - half), pitch, pitch, facecolor='none',
                              edgecolor=C_CENTER, lw=2.6))
        a.plot(r['x'], r['y'], '+', color=C_CENTER, ms=9)
    a.plot(near[:, 0], near[:, 1], '-', color='k', lw=1.6)
    a.plot(*p0[:2], 'o', color=C_CENTER, ms=6)
    a.plot([], [], 's', mfc='none', mec=C_SEL, ls='', label='anode pixel ("all")')
    a.plot([], [], 's', mfc='none', mec=C_CENTER, mew=2.5, ls='', label='"center" pick')
    a.plot([], [], 's', mfc='none', mec=C_START, ls='', label='"start_hit"')
    a.set_xlim(p0[0] - R, p0[0] + R)
    a.set_ylim(p0[1] - R, p0[1] + R)
    a.set_aspect('equal')
    a.set_xlabel('x [mm]')
    a.set_title('3. anode zoom: candidate pixels (grey: first hit [us])', fontsize=10)
    a.legend(fontsize=7, loc='upper center', bbox_to_anchor=(0.5, -0.13), ncol=3)

    # ---- 4. per-piece dQ/dx / expected
    a = fig.add_subplot(gs[1, 0])
    pcs = st['pieces']
    xs = np.arange(len(pcs))
    rat = np.array([p['ratio'] for p in pcs])
    a.bar(xs, np.nan_to_num(rat), color=[C_SEL if p['used'] else C_REJ for p in pcs])
    a.axhline(gain_mv_ke, color='k', ls='--', lw=1, label=f'gain S = {gain_mv_ke:.3f} mV/ke-')
    top = np.nanmax(np.r_[rat, gain_mv_ke]) if len(rat) else gain_mv_ke
    for x, p, r in zip(xs, pcs, rat):
        lab = p['why'] or f"{p['drift_mean']:.0f} us"
        a.text(x, (r if np.isfinite(r) else 0) + 0.02 * top, lab, rotation=90, fontsize=6.5,
               ha='center', va='bottom')
    a.set_ylim(0, top * 1.35)
    a.set_xticks(xs)
    a.set_xlabel('piece (0 = anode end)')
    a.set_ylabel('dQ/dx / expected MIP  [mV/ke-]')
    a.set_title('4. segment method: each green piece is one gain measurement', fontsize=10)
    a.legend(fontsize=7, loc='upper right')

    # ---- 5. dE/dx per drift bin
    a = fig.add_subplot(gs[1, 1])
    tb = (np.arange(st['nb']) + 0.5) * st['bin_us']
    ok = np.isfinite(st['dedx'])
    inner, end = ok & ~st['end'], ok & st['end']
    a.plot(tb[inner], st['dedx'][inner], 'o-', color=C_CORE, ms=5, label='dE/dx (used)')
    a.plot(tb[end], st['dedx'][end], 'o', mfc='none', mec=C_NONCORE, ms=7, mew=1.5,
           label='track-end bin (left out)')
    a.axhline(st['dedx_mip'], color=C_NONCORE, lw=1,
              label=f"MIP MPV {st['dedx_mip']:.2f} MeV/cm")
    for b in np.flatnonzero(st['end']):
        a.axvspan(b * st['bin_us'], (b + 1) * st['bin_us'], color=C_END, zorder=0)
    a2 = a.twinx()
    a2.bar(tb, st['dxb'], width=st['bin_us'] * 0.8, color='0.85', zorder=0)
    a2.set_ylabel('skeleton path in bin [mm]', color='0.5', fontsize=8)
    a2.tick_params(colors='0.5', labelsize=7)
    a.set_zorder(a2.get_zorder() + 1)
    a.patch.set_visible(False)
    hi = np.nanmax(np.r_[st['dedx'][ok], st['dedx_mip']]) if ok.any() else 4
    a.set_ylim(0, min(hi * 1.25, 12))
    a.set_xlabel('drift time [us]')
    a.set_ylabel('dE/dx [MeV/cm]')
    a.set_title('5. energy test: dE/dx per drift bin (grey bars: path length)', fontsize=10)
    a.legend(fontsize=7, loc='upper left')

    # ---- 6. numbers
    a = fig.add_subplot(gs[1, 2])
    a.axis('off')
    L = float(np.linalg.norm(np.diff(poly, axis=0), axis=1).sum())
    used = [p for p in pcs if p['used']]
    ce = by.get('center', [None])[0]
    lines = [f"track  {str(tr['key']).replace('converted_', '')[-40:]}",
             f"class  {tr['cls']}    span {float(tr.get('span', np.nan)):.1f} us",
             f"field  {st['efield']:.0f} V/cm, v = {st['v_mm']:.3f} mm/us",
             f"lifetime correction  " + (f"tau = {st['tau']:.0f} us" if st['tau'] else 'off'),
             f"skeleton length  {L:.0f} mm,  {len(st['xyz'])} hits, "
             f"{int(st['core'].sum())} core ({100 * st['core'].mean():.0f}%)",
             f"charge  {s['train_q']} of hit trains,  hits = {s['hits']}",
             '',
             '"center" pick (anode pixel):']
    if ce:
        lines += [f"   Q {ce['q_mv']:.0f} mV / dx {ce['dx_mm']:.2f} mm = {ce['dqdx_mv_mm']:.1f} mV/mm",
                  f"   expected {ce['expected_ke_mm']:.2f} ke-/mm -> ratio {ce['ratio']:.2f} mV/ke-",
                  f"   d_perp {ce['d_perp_mm']:.2f} mm,  first hit {ce['first_drift_us']:.2f} us"]
    else:
        lines += ['   none (no anode pixel within d_perp / z cuts)']
    lines += ['', f"segment pieces: {len(used)} of {len(pcs)} used"]
    if used:
        r = np.array([p['ratio'] for p in used])
        lines += [f"   ratio median {np.median(r):.2f}, range {r.min():.2f} - {r.max():.2f} mV/ke-"]
    fin = np.isfinite(st['dedx']) & ~st['end']
    lines += ['', f"energy test (global S = {gain_mv_ke:.3f} mV/ke-):"]
    if fin.any():
        lines += [f"   dE/dx median {np.median(st['dedx'][fin]):.2f} MeV/cm over {int(fin.sum())} bins",
                  f"   (MIP MPV {st['dedx_mip']:.2f}; {int(st['end'].sum())} end bins left out)"]
    a.text(0, 1, '\n'.join(lines), va='top', family='monospace', fontsize=8.5,
           transform=a.transAxes)
    fig.suptitle(f"gain steps for one {tr['cls']} track", fontsize=12)
    fig.savefig(out_png, dpi=110, bbox_inches='tight')
    plt.close(fig)


# -------------------------------------------------------------------------- main
def pick_tracks(state, excl, s, ctx, n, seed, gain):
    """n typical tracks per class that show every step: a center pick, >= 2 used
    pieces, at least one rejected piece, and used-piece ratios within 25% of the gain
    (so the example is not a hot / multi-hit outlier)."""
    rng = np.random.default_rng(seed)
    out = []
    for cls in go.CLASS_SETS[s['cls']]:
        trs = go.apply_cuts(go.selected_tracks(state, excl, (cls,)), s, state["meta"])[0]
        got = 0
        for i in rng.permutation(len(trs))[:3000]:
            tr = trs[i]
            if len(tr['drift']) < 30:
                continue
            st = track_steps(tr, ctx, s, gain)
            used = sum(p['used'] for p in st['pieces'])
            r = [p['ratio'] for p in st['pieces'] if p['used']]
            if (any(r['method'] == 'center' for r in st['rows']) and used >= 2
                    and used < len(st['pieces'])
                    and abs(np.median(r) / gain - 1) < 0.25):
                out.append(st)
                got += 1
                if got >= n:
                    break
    return out


def main():
    import lifetime_offline as lo
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    ap.add_argument('lifetime_dir')
    ap.add_argument('--n', type=int, default=3, help='tracks per class (default 3)')
    ap.add_argument('--track', nargs='*', default=None, help='track keys to draw instead')
    ap.add_argument('--cls', choices=list(go.CLASS_SETS), default='both')
    ap.add_argument('--gain', type=float, default=4.345,
                    help='global gain S [mV/ke-] for the energy-test panel (default 4.345)')
    ap.add_argument('--lifetime', choices=('fit', 'off'), default='fit')
    ap.add_argument('--hits', choices=go.HIT_SETS, default='core')
    ap.add_argument('--seed', type=int, default=3)
    ap.add_argument('--out', default=None)
    a = ap.parse_args()

    state = lo.load_state(a.lifetime_dir)
    excl = {k: set(v) for k, v in lo.load_exclusions(a.lifetime_dir).items()}
    meta = state['meta']
    s = go.settings(cls=a.cls, hits=a.hits, lifetime=a.lifetime)
    ctx = {'meta': meta, 'pmap': go.PixelMap(meta.get('channelmap', qp.DEFAULT_CHANNELMAP)),
           'peds': go.run_pedestals(state), 'seg_mm': float(meta.get('seg_mm') or tsk.DEFAULT_SEG_MM),
           'pitch': float(meta.get('pixel_pitch_mm') or gc.PITCH_MM), 'tau': {}}
    s['_seg_mm'] = ctx['seg_mm']
    if a.lifetime == 'fit':
        print('fitting the lifetime per class ...')
        ctx['tau'] = {c: go.class_tau_us(state, excl, c, s['train_q'])
                      for c in go.CLASS_SETS[a.cls]}
        print('   ' + ', '.join(f"{c} {t:.0f} us" for c, t in ctx['tau'].items() if t))
    if a.track:
        want = set(a.track)
        sts = [track_steps(t, ctx, s, a.gain) for t in state['tracks'] if t['key'] in want]
    else:
        sts = pick_tracks(state, excl, s, ctx, a.n, a.seed, a.gain)
    out = a.out or os.path.join(a.lifetime_dir, 'gain_event_displays')
    os.makedirs(out, exist_ok=True)
    for st in sts:
        name = f"{st['tr']['cls']}_{str(st['tr']['key']).replace('converted_', '')[-60:]}.png"
        name = ''.join(c if c.isalnum() or c in '._-' else '_' for c in name)
        draw(st, s, a.gain, ctx['pitch'], os.path.join(out, name))
        print(os.path.join(out, name))


if __name__ == '__main__':
    main()
