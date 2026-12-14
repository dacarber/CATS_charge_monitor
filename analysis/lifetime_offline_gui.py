#!/usr/bin/env python3
"""Standalone GUI for offline electron-lifetime analysis (lifetime_offline.py).

Runs its own small web server, separate from larpix_gui.py, so it can be used while
data is being taken without touching the main GUI or its run folders:

  * pick one or more runs / folders, set the E-field and binning, press Compute
    (runs lifetime_offline.py at low CPU priority; files still being written are
    skipped);
  * click a lifetime point to see its tracks, remove individual tracks (the point
    is refit from the rest) or remove the whole point;
  * dT histograms per time slice (matching the points, or fixed windows), with the
    removed tracks / points taken out of the AC subset;
  * a hot-pixel report: which pixels were dropped from every file (read-only from
    each run's run_db.sqlite) and how many hits that removed, with a warning when
    the run DB tags have changed since the last compute;
  * "Save plots & CSV" writes the final, exclusion-applied outputs.

All results and exclusions live in the chosen output folder.

    python3 analysis/lifetime_offline_gui.py            # http://127.0.0.1:8001
    python3 analysis/lifetime_offline_gui.py --port 8010 --open lifetime_offline_results/xyz
"""
import argparse
import glob
import json
import math
import mimetypes
import os
import signal
import subprocess
import sys
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import numpy as np                  # noqa: E402
import lifetime_offline as lo       # noqa: E402
import lifetime_trend as ltr        # noqa: E402
import gain_offline as go           # noqa: E402
import efield_ac as eac             # noqa: E402

ASSETS = os.path.join(HERE, "offline_gui")
SHARED_ASSETS = os.path.join(REPO, "gui_assets")       # style.css / common.js
RUNS_DIR = os.path.join(REPO, "runs")
SCRIPT = os.path.join(HERE, "lifetime_offline.py")
DEFAULT_RESULTS = os.path.join(REPO, "lifetime_offline_results")


class App:
    def __init__(self):
        self.lock = threading.RLock()
        self.out_dir = None
        self.state = None
        self.excl = {'tracks': set(), 'points': set()}
        self.job = {'running': False, 'code': None, 'log': [], 'out_dir': None,
                    'started': None}
        self.proc = None
        self.cmap = None                 # (channel-map table, tile extent)
        self.file_locks = {}             # file index -> lock while re-clustering

    # ---- loading ------------------------------------------------------------
    def open(self, out_dir):
        out_dir = os.path.abspath(out_dir)
        st = lo.load_state(out_dir)
        with self.lock:
            self.out_dir, self.state = out_dir, st
            self.excl = lo.load_exclusions(out_dir)
            self.file_locks = {}
            self.gain = None                    # gain page result belongs to a folder
        return st

    def require(self):
        if self.state is None:
            raise ValueError("No results loaded — compute or open an output folder.")
        return self.state

    # ---- compute job --------------------------------------------------------
    def compute(self, p):
        with self.lock:
            if self.job['running']:
                raise ValueError("A compute is already running.")
            inputs = [s.strip() for s in p.get('inputs', []) if s and s.strip()]
            if not inputs:
                raise ValueError("Add at least one run folder / path.")
            out_dir = (p.get('out_dir') or "").strip() or os.path.join(
                DEFAULT_RESULTS, datetime.now().strftime("%Y%m%d_%H%M%S"))
            out_dir = os.path.abspath(os.path.expanduser(out_dir))
            lo.check_out_dir(out_dir)
            cmd = [sys.executable, "-u", SCRIPT, *inputs, "-o", out_dir,
                   "-E", ('db' if p.get('efield_db', True)
                          else str(float(p.get('efield', lo.DEFAULT_EFIELD)))),
                   "--efield_fallback", str(float(p.get('efield', lo.DEFAULT_EFIELD))),
                   "--bin_size", str(int(p.get('bin_size', 100))),
                   "--jobs", str(max(0, int(p.get('jobs') or 0))),
                   "--group_by", 'file' if p.get('group_by') == 'file' else 'tracks',
                   "--file_seconds", str(p.get('file_seconds') or 'auto'),
                   "--min_age", str(float(p.get('min_age', 120))),
                   "--min_pixels", str(int(p.get('min_pixels', lo.DEFAULT_MIN_PIXELS))),
                   "--max_pix_dist", str(float(p.get('max_pix_dist',
                                                     lo.DEFAULT_MAX_PIX_DIST))),
                   "--max_bend_deg", str(float(p.get('max_bend_deg',
                                                     lo.DEFAULT_MAX_BEND))),
                   "--dqdx", 'pitch' if p.get('dqdx') == 'pitch' else 'skeleton',
                   "--train_q", p.get('train_q') if p.get('train_q') in lo.ht.TRAIN_ESTIMATORS
                   else 'sum',
                   "--skip_first_bins", str(max(0, int(p.get('skip_first_bins') or 0))),
                   "--skip_last_bins", str(max(0, int(p.get('skip_last_bins') or 0))),
                   "--min_samples", str(int(p.get('min_samples',
                                                  lo.DEFAULT_MIN_SAMPLES))),
                   "--t0_lo", str(float(p.get('t0_lo', lo.DEFAULT_T0_WIN[0]))),
                   "--t0_hi", str(float(p.get('t0_hi', lo.DEFAULT_T0_WIN[1]))),
                   "--anode_min_span_us", str(float(p.get('anode_min_span',
                                                          lo.DEFAULT_ANODE_MIN_SPAN)))]
            if p.get('eps_pitch') not in (None, ""):
                cmd += ["--eps_pitch", str(float(p['eps_pitch']))]
            self.job = {'running': True, 'code': None, 'out_dir': out_dir,
                        'log': ["$ " + " ".join(cmd)],
                        'started': datetime.now().isoformat(timespec='seconds')}
            self.proc = subprocess.Popen(cmd, cwd=REPO, stdout=subprocess.PIPE,
                                         stderr=subprocess.STDOUT, text=True,
                                         bufsize=1, start_new_session=True)
        threading.Thread(target=self._pump, daemon=True).start()
        return out_dir

    def _pump(self):
        proc = self.proc
        for line in proc.stdout:
            with self.lock:
                self.job['log'].append(line.rstrip("\n"))
                if len(self.job['log']) > 5000:
                    del self.job['log'][:1000]
        code = proc.wait()
        with self.lock:
            self.job['running'] = False
            self.job['code'] = code
        if code == 0:
            try:
                self.open(self.job['out_dir'])
                with self.lock:
                    self.job['log'].append("[GUI] results loaded.")
            except Exception as exc:
                with self.lock:
                    self.job['log'].append(f"[GUI] could not load results: {exc}")
        else:
            with self.lock:
                self.job['log'].append(f"[GUI] compute exited with code {code}.")

    def stop(self):
        with self.lock:
            if self.proc and self.job['running']:
                # the compute runs in its own process group: stop its parse workers too
                try:
                    os.killpg(self.proc.pid, signal.SIGTERM)
                except (ProcessLookupError, PermissionError):
                    self.proc.terminate()

    # ---- views --------------------------------------------------------------
    @staticmethod
    def _cls(q):
        c = q.get('cls', 'all')
        return c if c in lo.CLASSES else 'all'

    def view(self, q):
        st = self.require()
        with self.lock:
            excl = {k: set(v) for k, v in self.excl.items()}
        cls = self._cls(q)
        views = {c: lo.compute_view(st, excl, q.get('dt_mode', 'lifetime'),
                                    float(q.get('dt_window', 30)),
                                    float(q.get('dt_max', 300)),
                                    int(q.get('dt_bins', 150)), c)
                 for c in lo.CLASSES}
        v = views[cls]
        meta = st['meta']
        files = st['files']
        return {
            'out_dir': self.out_dir, 'meta': meta, 'cls': cls,
            'points': v['points'], 'dt_mode': v['dt_mode'],
            'series': {c: views[c]['points'] for c in lo.CLASSES},
            'edges': v['edges'], 'dt_edges': v['dt_edges'],
            'h_all': v['h_all'], 'h_ac': v['h_ac'], 'titles': v['titles'],
            'slice_excluded': v['slice_excluded'],
            'diag': self._diag(st),
            'kpi': {'files': len(files), 'clusters': meta.get('n_clusters'),
                    'matched': meta.get('n_matched'),
                    'n_ac': sum(1 for t in st['tracks'] if t['cls'] == 'ac'),
                    'n_anode': sum(1 for t in st['tracks'] if t['cls'] == 'anode'),
                    'tracks': v['n_tracks'], 'points': len(v['points']),
                    'tracks_excluded': len(excl['tracks']),
                    'cut_pixels': meta.get('n_cut_pixels', meta.get('n_tracks_cut')),
                    'cut_quality': meta.get('n_cut_quality'),
                    'cut_bend': meta.get('n_cut_bend'),
                    'max_bend_deg': meta.get('max_bend_deg'),
                    'min_pixels': meta.get('min_pixels'),
                    'max_pix_dist': meta.get('max_pix_dist'),
                    'points_excluded': v['n_points_excluded'],
                    'hot_files': sum(1 for f in files if f['hot_pixels']),
                    'hits_dropped': sum(f['n_dropped'] for f in files)},
        }

    # ------------------------------------------------------------------ gain page
    def gain_compute(self, p):
        """Measure anode-pixel gains on the loaded results' track sample (seconds:
        no raw files are read; pedestal files are cached after the first use)."""
        st = self.require()
        with self.lock:
            excl = {k: set(v) for k, v in self.excl.items()}
        num = lambda k: (float(p[k]) if p.get(k) not in (None, '') else None)  # noqa: E731
        win = None
        if p.get('win_anode') not in (None, '') or p.get('win_ac') not in (None, ''):
            win = {'anode': num('win_anode') or 5.0, 'ac': num('win_ac') or 3.0}
        s = go.settings(cls=p.get('cls'), method=p.get('method'), anode_window_us=win,
                        charge=p.get('charge'), min_chord_mm=num('min_chord_mm'),
                        center_dmax_mm=num('center_dmax_mm'),
                        max_pixel_z_mm=num('max_pixel_z_mm'), lifetime=p.get('lifetime'),
                        lifetime_us=num('lifetime_us'), muon_p_gev=num('muon_p_gev'),
                        recomb=p.get('recomb') if p.get('recomb') in go.RECOMB_MODELS else None,
                        train_q=p.get('train_q') if p.get('train_q') in go.TRAIN_ESTIMATORS else None,
                        train_gap_us=num('train_gap_us'),
                        pedestal=(os.path.expanduser(p['pedestal']) if p.get('pedestal') else None),
                        scale=p.get('scale'),
                        min_chip_n=int(p['min_chip_n']) if p.get('min_chip_n') else None,
                        hits=p.get('hits') if p.get('hits') in go.HIT_SETS else None,
                        seg_max_drift_us=num('seg_max_drift_us'),
                        seg_min_chip_frac=num('seg_min_chip_frac'),
                        rr_bin_mm=num('rr_bin_mm'), rr_edge_mm=num('rr_edge_mm'),
                        rr_cathode_us=num('rr_cathode_us'),
                        efield_v_cm=num('efield_v_cm'), fid_xy_mm=num('fid_xy_mm'),
                        drift_min_cm=num('drift_min_cm'), drift_max_cm=num('drift_max_cm'))
        if s['method'] not in go.METHODS or s['cls'] not in go.CLASS_SETS:
            raise ValueError('bad method / class')
        res = go.run_gain(st, excl, s)
        with self.lock:
            self.gain = res
        return self.gain_view()

    def gain_trains(self):
        """Hit-train diagnostics on the last computed gain's track sample and settings."""
        st, res = self.require(), self._gain()
        with self.lock:
            excl = {k: set(v) for k, v in self.excl.items()}
        return go.train_diagnostics(st, excl, res['settings'])

    def _gain(self):
        if not getattr(self, 'gain', None):
            raise RuntimeError('no gain computed yet')
        return self.gain

    @staticmethod
    def _angle_payload(en, de, dee, step=10.0):
        """dE/dx against the track's angle to the x, y and z axes: per-axis profiles and
        a sparse (ix, iy, iz, dE/dx bin) cube the browser filters by angle ranges."""
        ang = np.asarray(en.get('dedx_ang', np.zeros((0, 3))), 'f8').reshape(-1, 3)
        ex = np.asarray(en.get('dedx_exp_s', []), 'f8')
        if not len(de) or len(ang) != len(de):
            return None
        ok = np.isfinite(ang).all(1)
        de, ang, ex = de[ok], ang[ok], ex[ok] if len(ex) == len(ok) else np.full(ok.sum(), np.nan)
        nb = int(round(90.0 / step))
        ia = np.clip((ang // step).astype(int), 0, nb - 1)
        prof = {}
        for k, ax in enumerate('xyz'):
            rows = []
            for b in range(nb):
                v = de[ia[:, k] == b]
                if len(v) < 20:
                    continue
                pk = go.gc.peak_mpv(v)[0] if len(v) >= 50 else np.nan
                q1, q2, q3 = np.percentile(v, [25, 50, 75])
                e = ex[ia[:, k] == b]
                rows.append([(b + 0.5) * step, round(float(pk), 4) if np.isfinite(pk) else None,
                             round(float(q2), 4), round(float(q1), 4), round(float(q3), 4),
                             int(len(v)), round(float(np.nanmedian(e)), 4) if np.isfinite(e).any() else None])
            prof[ax] = rows
        ie = np.digitize(de, dee) - 1
        inr = (ie >= 0) & (ie < len(dee) - 1)
        cell = ((ia[:, 0] * nb + ia[:, 1]) * nb + ia[:, 2])
        key = cell[inr] * (len(dee) - 1) + ie[inr]
        u, n = np.unique(key, return_counts=True)
        ne = len(dee) - 1
        cube = [[int(c // ne // nb // nb), int(c // ne // nb % nb), int(c // ne % nb), int(c % ne), int(m)]
                for c, m in zip(u, n)]
        # expected MPV per angle cell (n-weighted mean of the per-sample expectation)
        cu, inv = np.unique(cell, return_inverse=True)
        fe = np.isfinite(ex)
        es = np.bincount(inv[fe], weights=ex[fe], minlength=len(cu))
        en_ = np.bincount(inv[fe], minlength=len(cu))
        cexp = [[int(c // nb // nb), int(c // nb % nb), int(c % nb), int(m),
                 round(float(s_ / m), 4)] for c, s_, m in zip(cu, es, en_) if m]
        return {'step': step, 'nb': nb, 'profile': prof, 'cube': cube, 'cell_exp': cexp,
                'edges': dee.tolist(), 'n': int(len(de))}

    def gain_view(self):
        st = self.require()
        if not getattr(self, 'gain', None):
            return {'empty': True, 'out_dir': self.out_dir}
        res = self.gain
        meas, comb, s = res['meas'], res['combine'], res['settings']
        m = meas['method'] == s['method']
        r = meas['ratio'][m].astype(float)
        hi = float(np.percentile(r, 98) * 1.25) if len(r) else 10.0
        edges = np.linspace(0, hi, 41)
        hist = {c: np.histogram(r[meas['cls'][m] == c], edges)[0].tolist()
                for c in ('anode', 'ac')}
        pmap = go.PixelMap(st['meta'].get('channelmap'))
        pix = {p['key']: p for p in comb.get('pixels', [])}
        chipS = {c['chip']: c for c in comb.get('chips', [])}
        peds = go.run_pedestals(st, s.get('pedestal'))
        ped0 = peds[0][1] if peds else {}
        # per-pixel dQ/dx: median over the measurements of the selected method (the
        # 'track' method has one row per track, so its pieces are used instead)
        mm = meas['method'] == ('track_pieces' if s['method'] == 'track' else s['method'])
        kk = (meas['chip'][mm] * 64 + meas['channel'][mm]).astype(np.int64)
        dq = meas['dqdx_mv_mm'][mm].astype(float)
        okq = np.isfinite(dq) & (kk >= 0)
        pix_dq = {}
        if okq.any():
            o = np.argsort(kk[okq], kind='stable')
            ks, ds = kk[okq][o], dq[okq][o]
            cut = np.flatnonzero(np.diff(ks)) + 1
            for k_, v_ in zip(ks[np.r_[0, cut]], np.split(ds, cut)):
                pix_dq[int(k_)] = float(np.median(v_))
        tile = []
        r4 = lambda v: None if v is None or not np.isfinite(v) else round(float(v), 4)  # noqa: E731
        for k, (x, y) in pmap.key_to_xy.items():
            if x == 0 and y == 0:               # unrouted channels sit at (0, 0)
                continue
            p = pix.get(k, {})
            cs = chipS.get(k // 64)
            fin_g = cs['S'] if cs else comb.get('S')
            dqm = pix_dq.get(k)
            tile.append([k, round(x, 2), round(y, 2), p.get('n', 0), r4(p.get('track_gain')),
                         r4(fin_g), r4(ped0.get(k)), r4(dqm),
                         r4(dqm / fin_g if dqm is not None and fin_g else None)])
        en = res.get('energy') or {}
        d = np.array(en.get('dqdx_ke_mm') or [])
        ehi = float(np.percentile(d, 98) * 1.3) if len(d) else 20.0
        ee = np.linspace(0, ehi, 61)
        E = np.array([t['energy_mev'] for t in en.get('tracks', [])])
        Ee = np.linspace(0, float(np.percentile(E, 98) * 1.2) if len(E) else 100, 41)
        de = np.array(en.get('dedx_mev_cm') or [])
        dt = np.array(en.get('dedx_t_us') or [])
        dc = np.array(en.get('dedx_cls') or [], dtype=object)
        dee = np.linspace(0, 6.0, 61)            # MeV/cm; MIP peak ~1.7-1.8
        prof = {}
        if len(de):
            tb = np.arange(0, float(dt.max()) + en.get('bin_us', 10.0), en.get('bin_us', 10.0))
            for c in sorted(set(dc.tolist())):
                m = dc == c
                ib = np.digitize(dt[m], tb) - 1
                rows = []
                for b in range(len(tb) - 1):
                    v = de[m][ib == b]
                    if len(v) >= 20:
                        rows.append([round(float(tb[b:b + 2].mean()), 2),
                                     round(float(np.median(v)), 4), int(len(v))])
                prof[c] = rows
        dedx_payload = ({'edges': dee.tolist(), 'h': np.histogram(de, dee)[0].tolist(),
                         'n': int(len(de)), 'n_over': int((de > dee[-1]).sum()),
                         'expected': en.get('dedx_expected'), 'mpv': en.get('dedx_mpv'),
                         'median': en.get('dedx_median'), 'profile': prof,
                         'n_beyond_birks': en.get('n_bins_beyond_birks', 0)}
                        if len(de) else None)
        angle_payload = self._angle_payload(en, de, dee)
        rr_payload = None
        if en and len(en.get('rr_mm', [])):
            rr, stop = np.asarray(en['rr_mm']), np.asarray(en['rr_stop'], bool)
            rb = float(en['rr_bin_mm'])
            redges = np.arange(0, 300.0 + rb, rb)
            ctr = 0.5 * (redges[1:] + redges[:-1])

            def prof(v, m):
                rows = []
                ib = np.digitize(rr[m], redges) - 1
                vm = v[m]
                for b in range(len(ctr)):
                    x = vm[ib == b]
                    if len(x) >= 10:
                        q1, q2, q3 = np.percentile(x, [25, 50, 75])
                        # peak (MPV) too: the expected curve and MIP line are MPVs,
                        # and a Landau's median sits several % above its peak
                        pk = go.gc.peak_mpv(x)[0] if len(x) >= 50 else np.nan
                        rows.append([round(float(ctr[b]), 1), round(float(q1), 4),
                                     round(float(q2), 4), round(float(q3), 4), int(len(x)),
                                     round(float(pk), 4) if np.isfinite(pk) else None])
                return rows
            out = {}
            for key, lab, top in (('rr_dqdx', 'dqdx', 25.0), ('rr_dedx', 'dedx', 10.0)):
                v = np.asarray(en[key], 'f8')
                vedges = np.linspace(0, top, 41)
                h2 = (np.histogram2d(rr[stop], v[stop], [redges, vedges])[0].astype(int).tolist()
                      if stop.any() else None)
                out[lab] = {'stop': prof(v, stop), 'through': prof(v, ~stop),
                            'h2': h2, 'vedges': vedges.tolist()}
            rx = np.linspace(rb / 2, 300.0, 120)
            out['expected'] = {'rr': rx.round(2).tolist(),
                               'dedx': go.stopping_muon_dedx(rx, rb).round(4).tolist(),
                               'dqdx': go.stopping_muon_dqdx(rx, rb, en['efield'],
                                                             s['recomb']).round(4).tolist()}
            out.update(redges=redges.tolist(), bin_mm=rb, n_stop=en['rr_n_stop'],
                       n_through=en['rr_n_through'], n_sat=en['rr_n_sat'],
                       mip_dedx=float(go.gc.mip_mpv_dedx(rb, s['muon_p_gev'])),
                       mip_dqdx=float(go.expected_mip_dqdx(rb, en['efield'], s['muon_p_gev'],
                                                           s['recomb'])),
                       edge_mm=s['rr_edge_mm'], cathode_us=s['rr_cathode_us'])
            rr_payload = out
        return {'out_dir': self.out_dir, 'settings': s, 'info': res['info'],
                'dedx': dedx_payload, 'rr': rr_payload, 'angle': angle_payload,
                'combine': {k: v for k, v in comb.items() if k != 'pixels'},
                'n_pixels_meas': len(pix), 'by_method': res['by_method'],
                'linearity': res['linearity'],
                'ratio_hist': {'edges': edges.tolist(), 'h': hist},
                'tile': tile, 'adc_lsb_mv': go.gc.ADC_LSB_MV,
                'lifetime_gain_e_per_adc': go.pc.GAIN_E_PER_ADC,
                'energy': {'edges': ee.tolist(), 'h': np.histogram(d, ee)[0].tolist(),
                           'expected': en.get('expected_ke_mm'), 'mpv': en.get('dqdx_mpv'),
                           'median': en.get('dqdx_median'),
                           'E_edges': Ee.tolist(), 'E_h': np.histogram(E, Ee)[0].tolist(),
                           'n_tracks': len(E)} if en else None}

    def efield(self, q):
        """Drift field from the AC peak of the cluster dT histogram (efield_ac.py)."""
        st = self.require()
        L = q.get('drift_len_cm')
        L = float(L) if L not in (None, '', 'model') else None
        if L is not None and not 5.0 <= L <= 200.0:
            raise ValueError('drift length must be 5-200 cm')
        return eac.efield_from_ac(st, L, q.get('t0_only') in ('1', 'true'), n_boot=100)

    def gain_pixel(self, q):
        res = self._gain()
        meas = res['meas']
        key = int(q['key'])
        m = (meas['chip'].astype(int) * 64 + meas['channel'].astype(int)) == key
        rows = [{f: (meas[f][i].item() if hasattr(meas[f][i], 'item') else meas[f][i])
                 for f in go.MEAS_FIELDS} for i in np.flatnonzero(m)]
        p = next((p for p in res['combine'].get('pixels', []) if p['key'] == key), None)
        return {'key': key, 'chip': key // 64, 'channel': key % 64, 'rows': rows, 'pixel': p}

    def gain_chip(self, q):
        res = self._gain()
        c = int(q['chip'])
        pix = [p for p in res['combine'].get('pixels', []) if p['chip'] == c]
        meas, s = res['meas'], res['settings']
        m = (meas['chip'].astype(int) == c) & (meas['method'] == s['method'])
        chip = next((x for x in res['combine'].get('chips', []) if x['chip'] == c), None)
        return {'chip': c, 'summary': chip, 'pixels': pix,
                'ratios': meas['ratio'][m].astype(float).tolist()}

    def gain_export(self):
        res, st = self._gain(), self.require()
        d = os.path.join(self.out_dir, 'gain')
        return {'dir': d, 'written': go.save_outputs(res, st, d)}

    def trend(self, q):
        """Windowed trend fits (linear / saturating exp / log) of every class's
        lifetime points, with the current track/point exclusions applied."""
        st = self.require()
        with self.lock:
            excl = {k: set(v) for k, v in self.excl.items()}
        series = {c: lo.compute_view(st, excl, cls=c)['points'] for c in lo.CLASSES}
        out = ltr.fit_trends(series, float(q['t_lo']), float(q['t_hi']))
        return {'t_lo': float(q['t_lo']), 't_hi': float(q['t_hi']), 'classes': out,
                'models': list(ltr.MODELS), 'labels': ltr.MODEL_LABEL,
                'formulas': ltr.FORMULA}

    @staticmethod
    def _diag(st):
        """Small histograms for the GUI: t_min - t0, and farthest-pixel distance."""
        out = {}
        t0 = st.get('cl_t0dt')
        if t0 is not None and np.isfinite(t0).any():
            e = np.arange(lo.T0_HIST_WIN[0], lo.T0_HIST_WIN[1] + 2, 2.0)
            ez = np.arange(-10, 20.5, 0.5)
            v = t0[np.isfinite(t0)]
            out['t0'] = {'edges': e, 'h': np.histogram(v, e)[0], 'edges_zoom': ez,
                         'h_zoom': np.histogram(v, ez)[0], 'n_matched': int(v.size),
                         'n_clusters': int(t0.size)}
        c = st.get('cands')
        if c is not None and len(c['cls']):
            pitch = st['meta'].get('pixel_pitch_mm', 4.43)
            e = np.arange(0, 80.0 + pitch / 2, pitch / 2)
            q = {}
            for cls, code in lo.CLASS_CODE.items():
                m = (c['cls'] == code) & (c['reason'] != 1)
                q[cls] = {'h': np.histogram(np.clip(c['max_pix_dist'][m], 0, 79.9), e)[0],
                          'n': int(m.sum()), 'n_cut': int((c['reason'][m] == 2).sum())}
            out['quality'] = {'edges': e, 'by_cls': q}
            if 'max_bend_deg' in c:
                eb = np.arange(0, 185, 5.0)
                qb = {}
                for cls, code in lo.CLASS_CODE.items():
                    m = (c['cls'] == code) & (c['reason'] != 1)
                    qb[cls] = {'h': np.histogram(np.clip(c['max_bend_deg'][m], 0, 179.9),
                                                 eb)[0],
                               'n': int(m.sum()), 'n_cut': int((c['reason'][m] == 3).sum())}
                out['bend'] = {'edges': eb, 'by_cls': qb}
        return out

    def point(self, i, cls='all'):
        st = self.require()
        i = int(i)
        if cls not in lo.CLASSES:
            cls = 'all'
        if not 0 <= i < len(st['series'].get(cls, [])):
            raise ValueError("no such point")
        with self.lock:
            excl = {k: set(v) for k, v in self.excl.items()}
        v = lo.compute_view(st, excl, cls=cls)
        files = st['files']
        gkey = 'group_' + cls
        out = []
        for tr in st['tracks']:
            if tr.get(gkey, -1) != i:
                continue
            out.append({
                'key': tr['key'], 'seq': tr['seq'], 'cls': tr['cls'],
                'file': files[tr['file_idx']]['name'],
                'time_s': tr['time_s'], 'span_us': tr['span'], 'dxy_mm': tr['dxy'],
                't0_dt': tr.get('t0_dt'), 'max_pix_dist': tr.get('max_pix_dist'),
                'max_bend_deg': tr.get('max_bend_deg'),
                'n_hits': int(len(tr['drift'])),
                'excluded': tr['key'] in excl['tracks'],
                'x': [round(float(a), 2) for a in tr['hx']],
                'y': [round(float(a), 2) for a in tr['hy']],
                'z': [round(float(a), 2) for a in tr['drift']],
                'q': [round(float(a), 1) for a in tr['charge']],
            })
        _, _, fit = lo.build_point_acc(st, i, excl, cls)
        fit_info = None if fit is None else {
            'formula': lo.pc.FIT_FORMULA, 'A': fit['A'], 'tau_us': fit['tau_us'],
            'chi2': fit.get('chi2'), 'ndf': fit.get('ndf'), 'n_bins': fit.get('n_points')}
        return {'point': v['points'][i], 'tracks': out, 'cls': cls,
                'efield': st['meta']['efield'], 'fit': fit_info}

    def point_png(self, i, kind, cls='all'):
        st = self.require()
        i = int(i)
        if cls not in lo.CLASSES:
            cls = 'all'
        with self.lock:
            excl = {k: set(v) for k, v in self.excl.items()}
        acc, used, fit = lo.build_point_acc(st, i, excl, cls)
        if fit is None:
            raise ValueError(f"too few tracks to fit ({used})")
        d = os.path.join(self.out_dir, "points")
        os.makedirs(d, exist_ok=True)
        ef = st['meta']['efield']
        dq = st['meta'].get('dqdx', 'pitch')
        if kind == '2d':
            path = os.path.join(d, f"{cls}_point{i + 1}_2d.png")
            lo.pc.plot_dqdx_2d(acc, path, fit=fit,
                               title=f"{lo.CLASS_LABEL[cls]} point {i + 1}  dQ/dx vs "
                                     f"drift time",
                               ylabel="dQ/dx [ke-/cm]",
                               drift_time_max_us=acc.drift_time_max_us)
        else:
            path = os.path.join(d, f"{cls}_point{i + 1}_fit.png")
            centers, med, err = acc.profile(cap=lo.pc.DQDX_CAP_KE_PER_CM)
            lo.pc.plot_lifetime(centers, med, err, fit, path,
                                title=f"{lo.CLASS_LABEL[cls]} point {i + 1} fit  "
                                      f"(E = {ef:g} V/cm, {used} tracks, dQ/dx {dq})",
                                ylabel="Median dQ/dx [ke-/cm]",
                                drift_time_max_us=acc.drift_time_max_us)
        with open(path, "rb") as f:
            return f.read()

    # ---- event display -----------------------------------------------------
    def _cmap(self):
        with self.lock:
            if self.cmap is None:
                path = self.state['meta'].get('channelmap') or lo.qp.DEFAULT_CHANNELMAP
                xt, yt, okt = tab = lo.cmap_to_table(lo.qp.load_channelmap(path))
                ext = [float(xt[okt].min()), float(xt[okt].max()),
                       float(yt[okt].min()), float(yt[okt].max())]
                self.cmap = (tab, ext)
            return self.cmap

    def _cfg(self, fidx=None):
        """The clustering settings the compute used (older folders: defaults); with
        ``fidx``, as used for that file (its own drift field)."""
        meta = self.state['meta']
        cfg = dict(meta.get('cfg') or lo.default_cfg(meta['efield']))
        if fidx is not None:
            cfg = lo.file_cfg(cfg, self.state['files'][fidx].get('efield', cfg['efield']))
        return cfg

    def _cand_lookup(self):
        """(file_idx, cluster index in file) -> (class, reason, max_pix_dist)."""
        with self.lock:
            if getattr(self, '_cand_cache', (None,))[0] is self.state:
                return self._cand_cache[1]
            c = self.state.get('cands')
            d = {}
            if c is not None:
                inv = {v: k for k, v in lo.CLASS_CODE.items()}
                for i in range(len(c['cls'])):
                    d[(int(c['file_idx'][i]), int(c['file_seq'][i]))] = (
                        inv[int(c['cls'][i])], lo.REASON[int(c['reason'][i])],
                        float(c['max_pix_dist'][i]), int(c['npx'][i]),
                        float(c['max_bend_deg'][i]) if 'max_bend_deg' in c else None)
            self._cand_cache = (self.state, d)
            return d

    def file_events(self, fidx):
        """Every cluster's hits for one input file, re-clustered on demand and cached
        in <out_dir>/events/. Re-clustering the same hits with the same hot pixels
        reproduces the compute's clusters in the same order, which is checked
        against the saved spans before anything is shown."""
        st = self.require()
        f = st['files'][fidx]
        with self.lock:
            lk = self.file_locks.setdefault(fidx, threading.Lock())
        with lk:
            excl = {tuple(int(v) for v in p.split('-')) for p in f['hot_pixels']}
            d = os.path.join(self.out_dir, "events")
            os.makedirs(d, exist_ok=True)
            cfg = self._cfg(fidx)
            cp = lo.cache_path(d, f['path'], lo.lvt.excl_hash(excl), cfg)
            ev = None
            if os.path.isfile(cp):
                try:
                    z = np.load(cp)
                    ev = {k: z[k] for k in z.files}
                except Exception:
                    ev = None
            if ev is None:
                if not os.path.isfile(f['path']):
                    raise ValueError(f"{f['name']} is no longer at {f['path']}")
                tab, _ = self._cmap()
                res = lo.analyse_file(lo.read_file(f['path'], tab, excl), cfg,
                                      keep_hits=True)
                ev = res['ev']
                ev['span'] = res['spans']
                with open(cp + ".tmp", "wb") as fh:
                    np.savez_compressed(fh, **ev)
                os.replace(cp + ".tmp", cp)
            saved = st['cl_span'][st['cl_file'] == fidx]
            if ev['span'].size != saved.size or not np.allclose(ev['span'], saved):
                raise ValueError(f"{f['name']}: re-clustering does not match the saved "
                                 "clusters (file or hot pixels changed?) - recompute")
            return ev

    def events(self, q):
        """Clusters of one dT slice, filtered by nhit / dT / AC, one page at a time."""
        st = self.require()
        with self.lock:
            excl = {k: set(v) for k, v in self.excl.items()}
        v = lo.compute_view(st, excl, q.get('dt_mode', 'lifetime'),
                            float(q.get('dt_window', 30)), float(q.get('dt_max', 300)),
                            cls=self._cls(q))
        s = int(q.get('slice', 0))
        if not 0 <= s < len(v['titles']):
            raise ValueError("no such slice")
        num = lambda k, d: float(q[k]) if q.get(k) not in (None, "") else d  # noqa: E731
        nmin, nmax = num('nhit_min', 0), num('nhit_max', np.inf)
        dlo, dhi = num('dt_lo', -np.inf), num('dt_hi', np.inf)
        ac_lo, ac_hi = st['meta']['ac_win']
        per = max(1, min(60, int(q.get('per_page', 12))))
        cands = self._cand_lookup()
        t0dt = st.get('cl_t0dt')
        page = max(0, int(q.get('page', 0)))

        cl_file, cl_span = st['cl_file'], st['cl_span']
        cfg = self._cfg()
        idx = np.flatnonzero(v['cl_slice'] == s)
        first = np.searchsorted(cl_file, np.arange(len(st['files'])))  # cl_file sorted
        nhit = st['cl_nhit']
        if nhit is None:            # older output folder: get nhit by re-clustering
            nhit = np.zeros(cl_span.size, 'i8')
            for fi in np.unique(cl_file[idx]):
                o = self.file_events(int(fi))['off']
                nhit[first[fi]:first[fi] + o.size - 1] = np.diff(o)
        sp = cl_span[idx]
        m = (nhit[idx] >= nmin) & (nhit[idx] <= nmax) & (sp >= dlo) & (sp <= dhi)
        want = q.get('ev_cls', '')
        if want:
            first_l = first.tolist()

            def status(j):
                fi = int(cl_file[j])
                return cands.get((fi, int(j - first_l[fi])))
            if want == 'matched':
                keep = (np.isfinite(t0dt[idx]) if t0dt is not None
                        else np.zeros(idx.size, bool))
            else:
                keep = np.zeros(idx.size, bool)
                for n, j in enumerate(idx):
                    if not m[n]:
                        continue
                    stt = status(j)
                    if stt is None:
                        continue
                    if want in ('ac', 'anode'):
                        keep[n] = stt[0] == want and stt[1] == 'ok'
                    elif want == 'rejected':
                        keep[n] = stt[1] != 'ok'
                    elif want == 'candidates':
                        keep[n] = True
            m &= keep
        sel = idx[m]
        sel = sel[np.argsort(st['cl_time'][sel], kind='stable')]
        pages = max(1, int(np.ceil(sel.size / per)))
        page = min(page, pages - 1)
        out = []
        for j in sel[page * per:(page + 1) * per]:
            fi = int(cl_file[j])
            ev = self.file_events(fi)
            k = int(j - first[fi])
            a, b = ev['off'][k], ev['off'][k + 1]
            span = float(cl_span[j])
            hx, hy, zz = ev['x'][a:b], ev['y'][a:b], ev['z'][a:b]
            stt = cands.get((fi, k))
            v_drift = lo.pc.drift_params(st['files'][fi].get('efield',
                                                             st['meta']['efield']))[0]
            # skeleton drawn in the display frame (drift from the first hit); its
            # shape does not depend on the z offset
            xyz = lo.tsk.hits_xyz(hx, hy, zz, v_drift)
            poly = lo.tsk.skeleton(xyz, seg_mm=cfg['seg_mm'])
            dist, _ = lo.tsk.point_to_polyline(xyz, poly)
            t0v = float(t0dt[j]) if t0dt is not None and np.isfinite(t0dt[j]) else None
            out.append({
                'j': int(j), 'file': st['files'][fi]['name'], 'k': k,
                'time_s': float(st['cl_time'][j]), 'nhit': int(b - a),
                'span_us': span, 't0_dt': t0v, 'npx': lo.n_pixels(hx, hy),
                'cls': stt[0] if stt else None, 'reason': stt[1] if stt else None,
                'max_pix_dist': stt[2] if stt else None,
                'max_bend_deg': (stt[4] if stt and stt[4] is not None
                                 else lo.tsk.max_bend_deg(poly)),
                'poly': {'x': np.round(poly[:, 0], 1), 'y': np.round(poly[:, 1], 1),
                         'z': np.round(poly[:, 2] / (v_drift * 10.0), 2)},
                'hit_dist': np.round(dist, 1),
                'x': np.round(ev['x'][a:b], 1), 'y': np.round(ev['y'][a:b], 1),
                'z': np.round(ev['z'][a:b], 2), 'q': np.round(ev['q'][a:b], 1)})
        _, ext = self._cmap()
        return {'slice': s, 'title': v['titles'][s], 'dt_mode': v['dt_mode'],
                'n_slice': int(idx.size), 'n_match': int(sel.size),
                'page': page, 'pages': pages, 'per_page': per, 'events': out,
                'extent': ext, 'ac_win': [ac_lo, ac_hi],
                'min_pixels': st['meta'].get('min_pixels'),
                'max_pix_dist': st['meta'].get('max_pix_dist'),
                'max_bend_deg': st['meta'].get('max_bend_deg'),
                't0_win': st['meta'].get('t0_win'),
                'nhit_range': [lo.qp.MIN_CLUSTER_SIZE + 1, lo.qp.MAX_CLUSTER_SIZE - 1]}

    def set_excl(self, kind, key, excluded):
        self.require()
        with self.lock:
            s = self.excl[kind]
            (s.add if excluded else s.discard)(key)
            lo.save_exclusions(self.out_dir, self.excl)
            return {'n_tracks_excluded': len(self.excl['tracks']),
                    'n_points_excluded': len(self.excl['points'])}

    def clear_excl(self, which):
        self.require()
        with self.lock:
            for k in (('tracks', 'points') if which == 'all' else (which,)):
                self.excl[k] = set()
            lo.save_exclusions(self.out_dir, self.excl)

    def hotpixels(self):
        """Per-file report + whether each file's run-DB tags changed since compute."""
        st = self.require()
        current = {}
        for r in st['meta'].get('runs', []):
            if r.get('hot_source') == 'run DB' and r.get('run_dir'):
                current[r['label']] = lo.rundb_hot_pixels(r['run_dir'])[0]
        rows, n_stale = [], 0
        for f in st['files']:
            row = dict(f)
            cur = current.get(f['run'])
            if cur is not None:
                now = sorted(f"{a}-{b}" for a, b in cur.get(f['name'], set()))
                row['stale'] = now != f['hot_pixels']
                row['db_now'] = now
                n_stale += row['stale']
            rows.append(row)
        return {'files': rows, 'runs': st['meta'].get('runs', []), 'n_stale': n_stale}

    def export(self, p):
        st = self.require()
        with self.lock:
            excl = {k: set(v) for k, v in self.excl.items()}
        mt = p.get('max_tau_ms')
        _, written = lo.render_outputs(
            st, excl, p.get('dt_mode', 'lifetime'), float(p.get('dt_window', 30)),
            float(p.get('dt_max', 300)), int(p.get('dt_bins', 150)),
            float(mt) if mt not in (None, "", 0) else None,
            p.get('cls') if p.get('cls') in lo.CLASSES else 'all',
            p.get('trend') or None)
        return {'out_dir': self.out_dir, 'written': written}


APP = App()


def list_runs():
    out = []
    for d in sorted(glob.glob(os.path.join(RUNS_DIR, "*"))):
        conv = os.path.join(d, lo.CONVERTED_SUBDIR)
        if not os.path.isdir(d):
            continue
        n = len(glob.glob(os.path.join(conv, "*.h5"))) if os.path.isdir(conv) else 0
        out.append({'name': os.path.basename(d), 'path': os.path.relpath(d, REPO),
                    'n_files': n,
                    'has_db': os.path.isfile(os.path.join(d, "run_db.sqlite"))})
    return out


def clean(o):
    """JSON-safe: numpy -> python, inf/nan -> None."""
    import numpy as np
    if isinstance(o, dict):
        return {str(k): clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple, set)):
        return [clean(v) for v in o]
    if isinstance(o, np.ndarray):
        return clean(o.tolist())
    if isinstance(o, np.generic):
        o = o.item()
    if isinstance(o, float) and not math.isfinite(o):
        return None
    return o


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(clean(obj)).encode(), "application/json")

    def _file(self, path):
        if not os.path.isfile(path):
            return self._json({'error': 'not found'}, 404)
        ctype = mimetypes.guess_type(path)[0] or "application/octet-stream"
        with open(path, "rb") as f:
            self._send(200, f.read(), ctype)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}") if n else {}

    def do_GET(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        path = u.path
        try:
            if path in ("/", "/index.html"):
                return self._file(os.path.join(ASSETS, "index.html"))
            if path in ("/gain", "/gain.html"):
                return self._file(os.path.join(ASSETS, "gain.html"))
            if path == "/api/efield":
                return self._json(APP.efield(q))
            if path == "/api/gain/view":
                return self._json(APP.gain_view())
            if path == "/api/gain/pixel":
                return self._json(APP.gain_pixel(q))
            if path == "/api/gain/chip":
                return self._json(APP.gain_chip(q))
            if path.startswith("/assets/"):
                name = os.path.basename(path)
                for d in (ASSETS, SHARED_ASSETS):
                    if os.path.isfile(os.path.join(d, name)):
                        return self._file(os.path.join(d, name))
                return self._json({'error': 'not found'}, 404)
            if path.startswith("/out/"):
                if not APP.out_dir:
                    return self._json({'error': 'nothing loaded'}, 404)
                return self._file(os.path.join(APP.out_dir, os.path.basename(path)))
            if path == "/api/status":
                with APP.lock:
                    job = dict(APP.job, log=APP.job['log'][-400:])
                    return self._json({'out_dir': APP.out_dir,
                                       'loaded': APP.state is not None, 'job': job,
                                       'default_results': DEFAULT_RESULTS})
            if path == "/api/runs":
                return self._json({'runs': list_runs(), 'repo': REPO})
            if path == "/api/view":
                return self._json(APP.view(q))
            if path == "/api/point":
                return self._json(APP.point(q.get('i', 0), q.get('cls', 'all')))
            if path == "/api/point_png":
                return self._send(200, APP.point_png(q.get('i', 0), q.get('kind', 'fit'),
                                                     q.get('cls', 'all')), "image/png")
            if path == "/api/trend":
                return self._json(APP.trend(q))
            if path == "/api/events":
                return self._json(APP.events(q))
            if path == "/api/hotpixels":
                return self._json(APP.hotpixels())
            return self._json({'error': 'not found'}, 404)
        except Exception as exc:
            return self._json({'error': str(exc)}, 400)

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            b = self._body()
            if path == "/api/compute":
                return self._json({'out_dir': APP.compute(b)})
            if path == "/api/stop":
                APP.stop()
                return self._json({'ok': True})
            if path == "/api/open":
                APP.open(os.path.expanduser(b.get('out_dir', '')))
                return self._json({'ok': True, 'out_dir': APP.out_dir})
            if path == "/api/exclude_track":
                return self._json(APP.set_excl('tracks', b['key'], bool(b['excluded'])))
            if path == "/api/exclude_point":
                return self._json(APP.set_excl('points', b['key'], bool(b['excluded'])))
            if path == "/api/exclude_clear":
                APP.clear_excl(b.get('which', 'all'))
                return self._json({'ok': True})
            if path == "/api/export":
                return self._json(APP.export(b))
            if path == "/api/gain/compute":
                return self._json(APP.gain_compute(b))
            if path == "/api/gain/trains":
                return self._json(APP.gain_trains())
            if path == "/api/gain/export":
                return self._json(APP.gain_export())
            return self._json({'error': 'not found'}, 404)
        except Exception as exc:
            return self._json({'error': str(exc)}, 400)


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8001)
    ap.add_argument("--open", default=None, help="output folder to load at start")
    args = ap.parse_args()
    try:
        os.nice(5)
    except (OSError, AttributeError):
        pass
    if args.open:
        APP.open(args.open)
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"Offline lifetime GUI on http://{args.host}:{args.port}/  (Ctrl-C to stop)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
