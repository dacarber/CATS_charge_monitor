"""Shared helpers for the per-pixel gain-calibration tools (SingleCube 10x10 tile).

Three front-ends live next to this module and import it:

  * ``pulser_relative_gain.py`` -- RELATIVE gain per pixel from an on-chip
    test-pulse amplitude scan (``larpix-10x10-scripts/pulser_gain_scan.py``).
  * ``anode_pixel_dqdx.py``     -- ABSOLUTE gain per pixel from MIP dQ/dx of the
    pixel(s) at the anode end of tracks (drift time ~ 0, so no attachment loss),
    read from the CATS_analyzer outputs.
  * ``combine_pixel_gains.py``  -- final gains: pulser shape x a per-chip (or
    global) scale fitted from all pulser-normalised track measurements.

Everything here is keyed on a *pixel key* ``chip_id * 64 + channel_id``. The
clustering's ``unique_id`` also folds in io_group/io_channel, and the io_channel
assignment of chips changes between runs, so it is NOT a stable pixel identity.

numpy + scipy (1.10-compatible) + h5py + pyyaml; matplotlib only for plots.
"""

from __future__ import annotations

import json
import os

import numpy as np

# ---------------------------------------------------------------------------
# Tile geometry (layout-2.4.0.yaml) and ADC constants (larpix-10x10-scripts/base.py)
# ---------------------------------------------------------------------------
PITCH_MM = 4.434                    # pixel pitch
N_SIDE = 70                         # 70 x 70 pixels
PIX_CENTER_MIN_MM = -152.973        # outermost pixel centre
TILE_HALF_MM = 155.19               # tile half-width (pixel edges)
NONROUTED_CHANNELS = (6, 7, 8, 9, 22, 23, 24, 25, 38, 39, 40, 54, 55, 56, 57)
ROUTED_CHANNELS = tuple(c for c in range(64) if c not in NONROUTED_CHANNELS)

VDDA_MV = 1800.0
VREF_DAC = 185                      # base.py writes these to every chip
VCM_DAC = 41
VREF_MV = VDDA_MV * VREF_DAC / 256  # 1300.78125
VCM_MV = VDDA_MV * VCM_DAC / 256    # 288.28125
ADC_LSB_MV = (VREF_MV - VCM_MV) / 256   # 3.955 mV per ADC count
ADC_MAX = 255

# The clustering (charge_reco/build_events.py) never finds per-pixel pedestals:
# loading.load_pedestal_and_config keys its dicts with *strings* but they are looked
# up with *int* unique_ids, so every hit falls back to these defaults
# (loading.py:99-105):  q = ADC/256*(1300-288) + 288 - 580 = 3.953125*ADC - 292 mV.
FLAT_VREF_MV, FLAT_VCM_MV, FLAT_PED_MV = 1300.0, 288.0, 580.0
FLAT_LSB_MV = (FLAT_VREF_MV - FLAT_VCM_MV) / 256    # 3.953125

V_DRIFT_MM_US = 1.544               # consts.v_drift = 0.1544 cm/us (~465 V/cm)
DRIFT_LENGTH_MM = 302.7             # consts.drift_distance = 30.27 cm
T_FULL_DRIFT_US = DRIFT_LENGTH_MM / V_DRIFT_MM_US   # ~196.05 us

_HERE = os.path.dirname(os.path.abspath(__file__))
_LAYOUT_CANDIDATES = (
    os.path.join(_HERE, '..', '..', 'charge_layout', 'layout-2.4.0.yaml'),
    os.path.join(_HERE, '..', '..', '..', '..', 'larpix-10x10-scripts', 'layout-2.4.0.yaml'),
)


# ---------------------------------------------------------------------------
# Pixel identity
# ---------------------------------------------------------------------------
def pixel_key(chip, channel):
    """Stable pixel id: chip_id * 64 + channel_id."""
    return np.asarray(chip, dtype=np.int64) * 64 + np.asarray(channel, dtype=np.int64)


def split_key(key):
    key = np.asarray(key, dtype=np.int64)
    return key // 64, key % 64


def decode_uid(uid):
    """(chip_id, channel_id) from the clustering's
    unique_id = ((io_group*256 + io_channel)*256 + chip_id)*64 + channel_id."""
    uid = np.asarray(uid, dtype=np.int64)
    return (uid >> 6) & 255, uid & 63


# ---------------------------------------------------------------------------
# Layout: pixel key -> (x, y)
# ---------------------------------------------------------------------------
class Layout:
    """Pixel centres from layout-2.4.0.yaml, looked up by pixel key."""

    def __init__(self, keys, x, y):
        order = np.argsort(keys)
        self.keys = np.asarray(keys, dtype=np.int64)[order]
        self.x = np.asarray(x, dtype=float)[order]
        self.y = np.asarray(y, dtype=float)[order]

    def xy(self, keys):
        keys = np.asarray(keys, dtype=np.int64)
        i = np.clip(np.searchsorted(self.keys, keys), 0, len(self.keys) - 1)
        ok = self.keys[i] == keys
        return np.where(ok, self.x[i], np.nan), np.where(ok, self.y[i], np.nan)

    def chips(self):
        return np.unique(self.keys // 64)

    def chip_grid(self):
        """chip_id -> (col, row) on the 10x10 chip grid (row 9 = largest y)."""
        chips = self.keys // 64
        out = {}
        block = 7 * PITCH_MM
        for chip in np.unique(chips):
            m = chips == chip
            col = int(np.floor((self.x[m].mean() + TILE_HALF_MM) / block))
            row = int(np.floor((self.y[m].mean() + TILE_HALF_MM) / block))
            out[int(chip)] = (min(max(col, 0), 9), min(max(row, 0), 9))
        return out


def load_layout(path=None):
    """Read layout-2.4.0.yaml (``chips``: [chip_id, [64 pixel ids or null]],
    ``pixels``: [id, x, y, ...]) into a :class:`Layout`."""
    import yaml
    candidates = [path] if path else list(_LAYOUT_CANDIDATES)
    for p in candidates:
        if p and os.path.isfile(p):
            break
    else:
        raise FileNotFoundError(f'layout yaml not found (tried {candidates}); pass --layout')
    loader = getattr(yaml, 'CSafeLoader', yaml.SafeLoader)
    with open(p) as f:
        d = yaml.load(f, Loader=loader)
    pix_xy = {int(row[0]): (float(row[1]), float(row[2])) for row in d['pixels']}
    keys, xs, ys = [], [], []
    for chip_id, pix_ids in d['chips']:
        for ch, pid in enumerate(pix_ids):
            if pid is None:
                continue
            x, y = pix_xy[int(pid)]
            keys.append(int(chip_id) * 64 + ch)
            xs.append(x)
            ys.append(y)
    return Layout(np.array(keys), np.array(xs), np.array(ys))


# ---------------------------------------------------------------------------
# Charge: raw ADC recovery and per-pixel pedestals
# ---------------------------------------------------------------------------
def recover_adc(q_mv):
    """Undo the clustering's flat-pedestal conversion.

    Returns ``(adc, is_flat)``. ``is_flat`` is True when every ``q`` is exactly
    ``3.953125*ADC - 292`` for an integer ADC in [0, 255] -- i.e. the file was made
    by the clustering with the pedestal-lookup bug, and the raw ADC is recovered
    exactly. If False, ``q`` already carries a per-pixel pedestal subtraction (a
    fixed clustering) and ``adc`` should not be used.
    """
    q_mv = np.asarray(q_mv, dtype=float)
    adc_f = (q_mv - FLAT_VCM_MV + FLAT_PED_MV) / FLAT_LSB_MV
    adc = np.rint(adc_f)
    is_flat = bool(len(q_mv)) and bool(np.all(np.abs(adc_f - adc) < 1e-4)) \
        and adc.min() >= 0 and adc.max() <= ADC_MAX
    return adc.astype(np.int16), is_flat


def adc_to_mv(adc):
    """Absolute ADC voltage (before any pedestal) for this tile's VREF/VCM."""
    return np.asarray(adc, dtype=float) * ADC_LSB_MV + VCM_MV


class Pedestals:
    """Per-pixel pedestal in mV (absolute, same scale as :func:`adc_to_mv`)."""

    def __init__(self, keys, ped_mv, source):
        order = np.argsort(keys)
        self.keys = np.asarray(keys, dtype=np.int64)[order]
        self.ped_mv = np.asarray(ped_mv, dtype=float)[order]
        self.source = source
        self.median_mv = float(np.median(self.ped_mv)) if len(self.ped_mv) else np.nan

    def __len__(self):
        return len(self.keys)

    def lookup(self, keys):
        """Return ``(ped_mv, missing)``; missing pixels get the table median."""
        keys = np.asarray(keys, dtype=np.int64)
        if not len(self.keys):
            return np.full(keys.shape, np.nan), np.ones(keys.shape, bool)
        i = np.clip(np.searchsorted(self.keys, keys), 0, len(self.keys) - 1)
        found = self.keys[i] == keys
        return np.where(found, self.ped_mv[i], self.median_mv), ~found


def pedestals_from_adc(keys, adc, window=3):
    """Per-pixel pedestal (mean ADC) as a truncated mean of the integer ADC values
    within +-window counts of each pixel's mode. Returns (unique_keys, ped_adc)."""
    keys = np.asarray(keys, dtype=np.int64)
    adc = np.asarray(adc, dtype=np.int64)
    ukeys, inv = np.unique(keys, return_inverse=True)
    counts = np.bincount(inv * 256 + adc, minlength=len(ukeys) * 256).reshape(len(ukeys), 256)
    mode = counts.argmax(axis=1)
    vals = np.arange(256)
    w = counts * (np.abs(vals[None, :] - mode[:, None]) <= window)
    ped_adc = (w * vals[None, :]).sum(axis=1) / np.maximum(w.sum(axis=1), 1)
    return ukeys, ped_adc


def load_pedestals(path, json_half_lsb_fix=True):
    """Load per-pixel pedestals from either

      * an ndlar ``*_evd_ped.json`` (``{str(unique_id): {"pedestal_mv": v}}``), or
      * a larpix packet ``.h5`` from ``pedestal_qc.py`` (``*recursive-pedestal*.h5``,
        periodic-trigger data), reduced with :func:`pedestals_from_adc`.

    ``json_half_lsb_fix``: ``charge_reco/loading.py:load_pedestals`` (which wrote the
    JSONs) averages ``bins[k] + 0.5`` over integer ADC values, so every stored
    pedestal sits half an ADC count high (~2 mV). Subtract that back by default.
    """
    if path.endswith('.json'):
        with open(path) as f:
            d = json.load(f)
        uids = np.array([int(k) for k in d.keys()], dtype=np.int64)
        ped = np.array([v['pedestal_mv'] for v in d.values()], dtype=float)
        if json_half_lsb_fix:
            ped = ped - 0.5 * ADC_LSB_MV
        chip, ch = decode_uid(uids)
        keys = pixel_key(chip, ch)
        # the same (chip, channel) can appear under two io_channel mappings -> average
        ukeys, inv = np.unique(keys, return_inverse=True)
        ped = np.bincount(inv, weights=ped) / np.bincount(inv)
        src = f'json:{os.path.basename(path)}' + (' (-0.5 LSB fix)' if json_half_lsb_fix else '')
        return Pedestals(ukeys, ped, src)

    import h5py
    with h5py.File(path, 'r') as f:
        pk = f['packets'][:]
    good = (pk['packet_type'] == 0) & (pk['valid_parity'] == 1)
    pk = pk[good]
    keys = pixel_key(pk['chip_id'], pk['channel_id'])
    ukeys, ped_adc = pedestals_from_adc(keys, pk['dataword'])
    return Pedestals(ukeys, adc_to_mv(ped_adc), f'h5:{os.path.basename(path)}')


# ---------------------------------------------------------------------------
# Robust statistics
# ---------------------------------------------------------------------------
def robust_median(x):
    """(median, error) with error = 1.2533 * 1.4826 * MAD / sqrt(N)."""
    x = np.asarray(x, dtype=float)
    x = x[np.isfinite(x)]
    if len(x) == 0:
        return np.nan, np.nan
    med = np.median(x)
    if len(x) < 3:
        return med, np.nan
    mad = np.median(np.abs(x - med))
    return med, 1.2533 * 1.4826 * mad / np.sqrt(len(x))


def robust_rel_width(x):
    """Relative width 1.4826 * MAD / median of a positive-valued sample."""
    x = np.asarray(x, dtype=float)
    x = x[np.isfinite(x)]
    if len(x) < 3:
        return np.nan
    med = np.median(x)
    return 1.4826 * np.median(np.abs(x - med)) / med if med else np.nan


def peak_mpv(x, min_entries=30, n_boot=0, seed=1):
    """Most-probable value of a Landau-like sample.

    A Gaussian fitted to the histogram peak, done as a weighted least-squares
    parabola in log(counts) (closed form, so it cannot diverge) over a +-1 sigma
    window that is re-centred a few times. On Landau(+Gauss)-like shapes this reads
    high by ~+1 % (narrow peaks) to ~+4.5 % (relative widths ~30 %), because the
    window catches more of the long tail. That is a common offset for every pixel
    and method, so it only touches the absolute scale. (A Moyal-shape fit was
    tested as an alternative: it errs the other way, -1 to -5.5 %, on Landau x Gauss
    shapes; a full Landau-convolved-Gauss fit would be needed to do better.)

    The fit-covariance error ignores how the window and the binning move with the
    sample: at a few hundred entries the peak jumps several times that far between
    resamples. ``n_boot > 0`` replaces it by the bootstrap spread (half the 16-84 %
    range of the MPVs of ``n_boot`` resamples) whenever that is larger.

    Returns ``(mpv, mpv_err, peak_sigma)``; NaNs when there are too few entries.
    """
    x = np.asarray(x, dtype=float)
    x = x[np.isfinite(x)]
    if len(x) < min_entries:
        return np.nan, np.nan, np.nan
    lo, hi = np.percentile(x, [0.5, 97.0])
    nb = int(np.clip(1.5 * np.sqrt(len(x)), 20, 120))
    h, e = np.histogram(x, bins=nb, range=(lo, hi))
    bw = e[1] - e[0]
    c = 0.5 * (e[1:] + e[:-1])
    hs = np.convolve(h, np.array([1, 2, 3, 2, 1]) / 9.0, mode='same')
    med = np.median(x)
    mu = c[int(np.argmax(hs))]
    sig = max(0.6 * 1.4826 * np.median(np.abs(x - med)), 2 * bw)
    err = np.nan
    for _ in range(5):
        m = (c > mu - sig) & (c < mu + sig) & (h > 0)
        if m.sum() < 5:                      # widen a too-narrow window
            m = (c > mu - 2 * sig) & (c < mu + 2 * sig) & (h > 0)
            if m.sum() < 5:
                break
        u = c[m] - mu                        # centre for numerical stability
        coef, cov = np.polyfit(u, np.log(h[m]), 2, w=np.sqrt(h[m]), cov='unscaled')
        a2, a1 = coef[0], coef[1]
        if a2 >= 0:                          # no peak in the window
            break
        new_mu = mu - a1 / (2 * a2)
        if not (lo <= new_mu <= hi):
            break
        # error on the vertex -a1/(2 a2) by linear propagation
        g = np.array([a1 / (2 * a2 ** 2), -1 / (2 * a2)])
        err = float(np.sqrt(max(g @ cov[:2, :2] @ g, 0.0)))
        mu, sig = new_mu, max(np.sqrt(-1 / (2 * a2)), bw)
    if n_boot > 0:
        rng = np.random.default_rng(seed)
        bs = np.array([peak_mpv(x[rng.integers(0, len(x), len(x))], min_entries)[0]
                       for _ in range(n_boot)])
        bs = bs[np.isfinite(bs)]
        if len(bs) >= 10:
            p16, p84 = np.percentile(bs, [16, 84])
            err = float(np.nanmax([err, 0.5 * (p84 - p16)]))
    return float(mu), err, float(sig)


# ---------------------------------------------------------------------------
# Expected MIP dQ/dx (PDG Landau-Vavilov MPV x ModBox recombination / W_ion)
# ---------------------------------------------------------------------------
_K_MEV = 0.307075            # MeV cm^2 / mol
_ME_MEV = 0.51099895
_MMU_MEV = 105.6583755
_LAR_Z_OVER_A = 18.0 / 39.948
_LAR_RHO = 1.396             # g/cm^3
_LAR_I_MEV = 188.0e-6
# Sternheimer density-effect parameters for liquid argon (PDG atomic/nuclear tables)
_LAR_CBAR, _LAR_X0, _LAR_X1, _LAR_A, _LAR_K = 5.2146, 0.2000, 3.0000, 0.19559, 3.0000


def _density_effect(betagamma):
    xx = np.log10(betagamma)
    if xx >= _LAR_X1:
        return 2 * np.log(10) * xx - _LAR_CBAR
    if xx >= _LAR_X0:
        return 2 * np.log(10) * xx - _LAR_CBAR + _LAR_A * (_LAR_X1 - xx) ** _LAR_K
    return 0.0


def mip_mpv_dedx(dx_mm, p_gev=4.0):
    """Landau-Vavilov most-probable dE/dx (MeV/cm) of a muon of momentum ``p_gev``
    over a LAr segment of length ``dx_mm`` (PDG eq. 34.12, j = 0.200)."""
    dx_cm = np.maximum(np.asarray(dx_mm, dtype=float), 0.1) / 10.0
    bg = p_gev * 1000.0 / _MMU_MEV
    beta2 = bg ** 2 / (1 + bg ** 2)
    xi = 0.5 * _K_MEV * _LAR_Z_OVER_A * (dx_cm * _LAR_RHO) / beta2      # MeV
    delta_p = xi * (np.log(2 * _ME_MEV * bg ** 2 / _LAR_I_MEV) + np.log(xi / _LAR_I_MEV)
                    + 0.200 - beta2 - _density_effect(bg))
    return delta_p / dx_cm


def modbox_recombination(dedx_mev_cm, efield_v_cm, alpha=0.93, beta=0.212):
    """ArgoNeuT modified-box recombination survival fraction."""
    xi = beta * np.asarray(dedx_mev_cm, dtype=float) / (_LAR_RHO * efield_v_cm / 1000.0)
    return np.log(alpha + xi) / xi


def expected_mip_dqdx(dx_mm, efield_v_cm=475.5, p_gev=4.0, w_ev=23.6):
    """Expected most-probable dQ/dx (ke-/mm) collected at the anode for a
    through-going muon over a segment of length ``dx_mm``."""
    dedx = mip_mpv_dedx(dx_mm, p_gev)
    electrons_per_cm = dedx * 1e6 * modbox_recombination(dedx, efield_v_cm) / w_ev
    return electrons_per_cm / 1e4      # e-/cm -> ke-/mm


# ---------------------------------------------------------------------------
# Plotting
# ---------------------------------------------------------------------------
def tile_image(x, y, values):
    """70x70 image (row 0 = smallest y) with NaN where there is no value."""
    img = np.full((N_SIDE, N_SIDE), np.nan)
    x = np.asarray(x, dtype=float)
    y = np.asarray(y, dtype=float)
    ok = np.isfinite(x) & np.isfinite(y)
    ix = np.rint((x[ok] - PIX_CENTER_MIN_MM) / PITCH_MM).astype(int)
    iy = np.rint((y[ok] - PIX_CENTER_MIN_MM) / PITCH_MM).astype(int)
    inb = (ix >= 0) & (ix < N_SIDE) & (iy >= 0) & (iy < N_SIDE)
    img[iy[inb], ix[inb]] = np.asarray(values, dtype=float)[ok][inb]
    return img


def plot_tile_map(ax, x, y, values, label='', vmin=None, vmax=None, cmap='viridis'):
    import matplotlib.pyplot as plt
    img = tile_image(x, y, values)
    ext = (-TILE_HALF_MM, TILE_HALF_MM, -TILE_HALF_MM, TILE_HALF_MM)
    im = ax.imshow(img, origin='lower', extent=ext, vmin=vmin, vmax=vmax, cmap=cmap,
                   interpolation='nearest')
    for k in range(1, 10):          # chip boundaries
        v = -TILE_HALF_MM + k * 7 * PITCH_MM
        ax.axvline(v, color='0.6', lw=0.3)
        ax.axhline(v, color='0.6', lw=0.3)
    ax.set_xlabel('x [mm]')
    ax.set_ylabel('y [mm]')
    plt.colorbar(im, ax=ax, label=label, fraction=0.046, pad=0.04)
    return im


def plot_chip_map(ax, chip_grid, chips, values, label='', vmin=None, vmax=None,
                  cmap='viridis', annotate=None, fmt='{:.0f}'):
    """10x10 chip map; ``annotate`` (same length as ``chips``) is printed per cell."""
    import matplotlib.pyplot as plt
    img = np.full((10, 10), np.nan)
    for i, chip in enumerate(chips):
        if int(chip) in chip_grid:
            col, row = chip_grid[int(chip)]
            img[row, col] = values[i]
    im = ax.imshow(img, origin='lower', vmin=vmin, vmax=vmax, cmap=cmap,
                   interpolation='nearest')
    for i, chip in enumerate(chips):
        if int(chip) in chip_grid:
            col, row = chip_grid[int(chip)]
            txt = f'{int(chip)}'
            if annotate is not None:
                txt += '\n' + fmt.format(annotate[i])
            ax.text(col, row, txt, ha='center', va='center', fontsize=5, color='w')
    ax.set_xticks([])
    ax.set_yticks([])
    plt.colorbar(im, ax=ax, label=label, fraction=0.046, pad=0.04)
    return im
