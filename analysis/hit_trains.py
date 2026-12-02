"""Hit trains: repeated hits of one LArPix pixel, and how to turn them into charge.

Shared by lifetime_offline.py (dQ/dx for the lifetime fits) and gain_offline.py (gain
measurement, energy test, train diagnostics). Pure numpy.
"""
import numpy as np

TRAIN_GAP_US = 3.5         # hits on one pixel closer than this belong to one train


# A pixel often fires a train of hits ~2.8 us apart (the minimum re-trigger interval).
# On Cold_cosmics_02 the readings of a train look cumulative -- the second hit is
# usually larger than the first, and summing the train gives ~1.8x the charge per mm
# of a single-hit pixel with the same chord -- as if the CSA is not reset after a hit
# (enable_dynamic_reset 0) and only the rolling periodic reset clears it.
# ``train_q`` picks how a train's hits turn into charge; 'sum' (the default) adds
# every hit, as the analyses did before trains were handled.
TRAIN_ESTIMATORS = ('sum', 'incr', 'max', 'last')
TRAIN_LABEL = {'sum': 'sum of hits', 'incr': 'segments (reset-aware)', 'max': 'max of train',
               'last': 'last of train'}


def hit_trains(keys, drift, gap_us):
    """Train id per hit: hits on the same pixel whose consecutive time gap is <= gap_us.
    Returns (train_id, order); ``order`` sorts the hits by train, then time."""
    keys = np.asarray(keys)
    drift = np.asarray(drift, 'f8')
    o = np.lexsort((drift, keys))
    k, t = keys[o], drift[o]
    new = np.ones(len(o), bool)
    new[1:] = (k[1:] != k[:-1]) | (np.diff(t) > gap_us)
    tid = np.empty(len(o), np.int64)
    tid[o] = np.cumsum(new) - 1
    return tid, o


TRAIN_RESET_FRAC = 0.5     # a reading below this fraction of the train's top = reset


def _train_increments(qs, reset_frac=TRAIN_RESET_FRAC):
    """Charge contributed by each hit of ONE train (charges in time order) -> array.

    Model: hits read the CSA's *cumulative* charge; only the rolling periodic reset
    clears it. So a train is a run of segments between resets, and a segment's
    charge is its highest reading. A reset shows up as a large drop (the reading
    after it holds only charge that arrived since); a small drop or wiggle is noise
    on a cumulative value. Each hit therefore adds
      - its whole reading if it is the first hit or reads < reset_frac x the
        segment's top so far (a reset: a new segment starts), otherwise
      - how far it rises above the segment's top (0 if it doesn't).
    Tracking the top, not the previous hit, stops up-down-up noise from being
    counted twice.

    Why reset_frac = 0.5: on Cold_cosmics_02 the "any drop is a reset" rule (1.0)
    counts 2-hit pixels at 28.4 mV/mm vs 20.3 for single hits; 0.3-0.6 all give
    24-26, so the choice is not critical. Flat-track pixels with the same chord read
    20 mV/mm with one hit and 38 with two, which is what pinned the readings as
    cumulative. Not removed by any rule: tracks at |cos theta| 0.4-0.8 still read
    ~30 vs ~22 mV/mm. Pixels that re-trigger are also biased towards larger
    deposits, so "flat vs hits per pixel" is not a perfect test.
    """
    out = np.zeros(len(qs))
    top = 0.0
    for i, q in enumerate(qs):
        if i == 0 or q < reset_frac * top:
            out[i], top = q, q
        else:
            out[i], top = max(q - top, 0.0), max(top, q)
    return out


def train_charge(q, drift, keys, mode='sum', gap_us=TRAIN_GAP_US):
    """Per-hit charge after handling hit trains (same length as q, so drift binning
    still works): 'sum' leaves every hit; 'max' / 'last' keep one hit per train
    carrying that reading; 'incr' gives each hit its _train_increments share."""
    q = np.asarray(q, 'f8')
    if mode == 'sum' or not len(q):
        return q.copy()
    if mode not in TRAIN_ESTIMATORS:
        raise ValueError(f"unknown train estimator {mode!r}")
    keys = np.asarray(keys, np.int64)
    keys = np.where(keys >= 0, keys, -2 - np.arange(len(keys)))   # unmapped: own train
    tid, o = hit_trains(keys, drift, gap_us)
    ts = tid[o]
    starts = np.r_[0, np.flatnonzero(np.diff(ts)) + 1]
    ends = np.r_[starts[1:], len(o)]
    out = np.zeros_like(q)
    for a, b in zip(starts, ends):
        idx = o[a:b]
        if b - a == 1:
            out[idx] = q[idx]
        elif mode == 'last':
            out[idx[-1]] = q[idx[-1]]
        elif mode == 'max':
            j = idx[np.argmax(q[idx])]
            out[j] = q[j]
        else:
            out[idx] = _train_increments(q[idx])
    return out


def pixel_ids(hx, hy):
    """Integer id per hit from its pixel position (for tracks without channel keys)."""
    xy = np.round(np.column_stack([np.asarray(hx, 'f8'), np.asarray(hy, 'f8')]), 1)
    if not len(xy):
        return np.zeros(0, np.int64)
    return np.unique(xy, axis=0, return_inverse=True)[1].reshape(-1).astype(np.int64)
