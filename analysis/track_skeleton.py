"""Track skeleton (centerline) for LArPix clusters: shape quality and dQ/dx path.

A cluster's hits are put in 3D (x, y on the anode, z = drift distance), and a
centerline that can follow bends is built from them:

  1. minimum spanning tree (MST) over all hits (dense: clusters have < 200 hits);
  2. the MST *diameter* -- the longest path through the tree -- is the trunk. A delta
     ray or a shower branch is a side branch of the tree and so stays off the trunk;
  3. every hit is attributed to its nearest trunk node, the trunk is cut into
     ``seg_mm`` pieces of arclength, and the centerline is the per-piece mean of the
     hits near the trunk (plus the two trunk ends). The means average out the pixel grid,
     while short pieces let the line bend with the track.

From the centerline:

  * ``track_quality`` -- how far the hits/pixels stray from it (delta rays, showers);
  * ``path_per_bin``  -- centerline length inside each drift-time bin, i.e. the dx
    for dQ/dx along the real path instead of one straight-line pitch per track;
  * ``add_track_skeleton`` -- a LifetimeAccumulator feed using those dx.

Pure numpy/scipy, no I/O; purity_core.py (used by the live GUI) is untouched.
"""
import numpy as np
from scipy.sparse.csgraph import dijkstra, minimum_spanning_tree

import purity_core as pc

DEFAULT_SEG_MM = 15.0        # centerline piece length along the trunk
DEFAULT_CORE_MM = 6.6        # ~1.5 pixel pitches: hits this close to the trunk shape it
DEFAULT_ARM_MM = 30.0        # direction-change measured over this much track each side
MIN_DX_CM = 0.3              # a drift bin needs this much path for a dQ/dx sample


def hits_xyz(hx, hy, drift_us, v_drift_cm_us):
    """(N, 3) hit positions in mm: x, y on the anode, z = drift distance."""
    z = np.asarray(drift_us, 'f8') * v_drift_cm_us * 10.0
    return np.column_stack([np.asarray(hx, 'f8'), np.asarray(hy, 'f8'), z])


def _trunk(xyz):
    """Node indices along the MST diameter (ordered end to end)."""
    n = len(xyz)
    if n < 2:
        return np.arange(n)
    d = np.sqrt(((xyz[:, None, :] - xyz[None, :, :]) ** 2).sum(-1))
    d += 1e-6                          # coincident hits must still be connected
    np.fill_diagonal(d, 0.0)
    mst = minimum_spanning_tree(d)
    mst = mst + mst.T
    d0 = dijkstra(mst, indices=0)
    a = int(np.argmax(d0))
    da, pred = dijkstra(mst, indices=a, return_predecessors=True)
    b = int(np.argmax(da))
    path = [b]
    while path[-1] != a:
        path.append(int(pred[path[-1]]))
    return np.asarray(path[::-1])


def skeleton(xyz, seg_mm=DEFAULT_SEG_MM, core_mm=DEFAULT_CORE_MM):
    """Centerline polyline (M, 3) in mm through a cluster's hits."""
    return skeleton_parts(xyz, seg_mm, core_mm)['poly']


def _end_on_line(m_end, m_next, raw_end):
    """Centerline end: from the end mean m_end, continue away from m_next as far as
    the raw trunk end hit reaches along that direction (None if degenerate)."""
    u = m_end - m_next
    n = np.linalg.norm(u)
    if n <= 1e-6:
        return None
    u = u / n
    return m_end + u * max(0.0, float(np.dot(raw_end - m_end, u)))


def skeleton_parts(xyz, seg_mm=DEFAULT_SEG_MM, core_mm=DEFAULT_CORE_MM, pin_ends=True):
    """The centerline and the hits that built it.

    Returns {'poly': (M, 3) centerline [mm], 'core': bool per hit -- the hits within
    ``core_mm`` of the MST trunk, i.e. the ones whose per-piece means are the
    centerline points (delta-ray / branch hits are False)}.

    ``pin_ends=True`` (what ``skeleton`` and the lifetime selection use) ends the line
    on the two raw trunk-end hits. Those sit on pixel centres, so the end pixel always
    looks perfectly centred and its chord is forced through the centre. With
    ``pin_ends=False`` the ends continue straight from the first / last two means
    instead, stopping level with the raw end hits.
    """
    xyz = np.asarray(xyz, 'f8')
    n = len(xyz)
    if n < 3:
        return {'poly': xyz.copy(), 'core': np.ones(n, bool)}
    trunk = _trunk(xyz)
    tp = xyz[trunk]
    s_node = np.concatenate([[0.0], np.cumsum(np.linalg.norm(np.diff(tp, axis=0), axis=1))])
    length = s_node[-1]
    if length <= 0:
        return {'poly': tp[:1].copy(), 'core': np.ones(n, bool)}
    # Only hits close to the raw trunk vote for the centerline: otherwise a delta ray
    # leaving the track mid-way drags its piece's median onto itself (it can easily
    # out-number the track hits in one 15 mm piece).
    d_trunk, s_hit = point_to_polyline(xyz, tp)
    core = d_trunk <= core_mm
    nseg = max(1, int(round(length / seg_mm)))
    seg = np.minimum((s_hit / length * nseg).astype(int), nseg - 1)
    means = []
    for k in range(nseg):
        m = (seg == k) & core
        if m.any():
            # mean, not median: pixel x/y only take grid values, so a median snaps
            # to a pad centre and the line staircases; delta-ray hits are already
            # excluded by the core cut above
            means.append(xyz[m].mean(axis=0))
    start, end = tp[0], tp[-1]
    if not pin_ends and len(means) >= 2:
        a = _end_on_line(means[0], means[1], tp[0])
        b = _end_on_line(means[-1], means[-2], tp[-1])
        start = a if a is not None else start
        end = b if b is not None else end
    poly = np.asarray([start] + means + [end])
    keep = np.concatenate([[True], np.linalg.norm(np.diff(poly, axis=0), axis=1) > 1e-6])
    return {'poly': poly[keep], 'core': core}


def segment_charge(xyz, q, poly, use, seg_mm=DEFAULT_SEG_MM):
    """Cut the centerline into equal pieces of ~``seg_mm`` and give each piece the
    charge of the ``use`` hits (e.g. the core hits) that project onto it.

    Returns a list (in arclength order from poly[0]) of dicts: s0, s1 [mm], dx [mm]
    (= s1 - s0), idx (hit indices), q (their summed charge). Pieces are L / round(L /
    seg_mm) long, so there is no sliver at the far end.
    """
    poly = np.asarray(poly, 'f8')
    if len(poly) < 2:
        return []
    L = float(np.linalg.norm(np.diff(poly, axis=0), axis=1).sum())
    if L <= 0:
        return []
    _, s = point_to_polyline(xyz, poly)
    nseg = max(1, int(round(L / seg_mm)))
    edges = np.linspace(0.0, L, nseg + 1)
    k = np.clip(np.searchsorted(edges, s, side='right') - 1, 0, nseg - 1)
    q = np.asarray(q, 'f8')
    use = np.asarray(use, bool)
    out = []
    for i in range(nseg):
        idx = np.flatnonzero(use & (k == i))
        out.append({'s0': float(edges[i]), 's1': float(edges[i + 1]),
                    'dx': float(edges[i + 1] - edges[i]), 'idx': idx,
                    'q': float(q[idx].sum())})
    return out


def point_to_polyline(xyz, poly):
    """Per point: (distance to the polyline [mm], arclength of the closest point)."""
    xyz = np.asarray(xyz, 'f8')
    if len(poly) < 2:
        d = np.linalg.norm(xyz - poly[0], axis=1) if len(poly) else np.zeros(len(xyz))
        return d, np.zeros(len(xyz))
    a, b = poly[:-1], poly[1:]
    ab = b - a
    L2 = np.maximum((ab ** 2).sum(1), 1e-12)
    u = np.clip(((xyz[:, None, :] - a[None]) * ab[None]).sum(-1) / L2[None], 0.0, 1.0)
    proj = a[None] + u[..., None] * ab[None]
    dist = np.linalg.norm(xyz[:, None, :] - proj, axis=-1)
    k = np.argmin(dist, axis=1)
    seg_s = np.concatenate([[0.0], np.cumsum(np.sqrt(L2))])
    rows = np.arange(len(xyz))
    return dist[rows, k], seg_s[k] + u[rows, k] * np.sqrt(L2[k])


def pixel_distance(hx, hy, hit_dist):
    """Per-pixel distance from the centerline, from the per-hit distances.

    Returns (pixel keys (P, 2) in mm, distance per pixel [mm]).
    """
    keys, inv = np.unique(np.round(np.column_stack([hx, hy]), 1), axis=0,
                          return_inverse=True)
    inv = inv.ravel()
    # A pixel's distance is its *closest* hit, so a pixel the centerline passes
    # through is at ~0 even though its column of hits spreads along the drift; a
    # pixel that only belongs to a delta ray / shower branch is far for every hit.
    pd = np.full(len(keys), np.inf)
    np.minimum.at(pd, inv, hit_dist)
    return keys, pd


def track_quality(hx, hy, charge, xyz, poly, far_mm):
    """Shape metrics: farthest pixel from the centerline and how much lies beyond
    ``far_mm`` (pixels, charge fraction); plus the centerline length."""
    hit_d, _ = point_to_polyline(xyz, poly)
    _, pix_d = pixel_distance(hx, hy, hit_d)
    q = np.clip(np.asarray(charge, 'f8'), 0, None)
    qs = q.sum()
    length = float(np.linalg.norm(np.diff(poly, axis=0), axis=1).sum()) if len(poly) > 1 else 0.0
    return {'max_pix_dist': float(pix_d.max()) if pix_d.size else 0.0,
            'n_far_pix': int((pix_d > far_mm).sum()),
            'far_q_frac': float(q[hit_d > far_mm].sum() / qs) if qs > 0 else 0.0,
            'length_mm': length, 'max_bend_deg': max_bend_deg(poly)}


def resample(poly, step_mm):
    """Points every ``step_mm`` of arclength along a polyline -> (s, points)."""
    seg = np.linalg.norm(np.diff(poly, axis=0), axis=1)
    s_node = np.concatenate([[0.0], np.cumsum(seg)])
    s = np.arange(0.0, s_node[-1] + 1e-9, step_mm)
    pts = np.column_stack([np.interp(s, s_node, poly[:, k]) for k in range(3)])
    return s, pts


def bend_profile(poly, arm_mm=DEFAULT_ARM_MM, step_mm=5.0):
    """Direction change along the skeleton: at each point, the angle [deg] between
    the direction over the ``arm_mm`` before it and the ``arm_mm`` after it.

    Measuring over arms (not segment to segment) keeps the pixel-grid jitter of the
    centerline from looking like a bend: ~2 mm of wobble over a 30 mm arm is a few
    degrees, while a kink (scatter, decay, two tracks joined) shows up as one large
    angle at the kink. Short tracks use arms of half their length.
    Returns (arclength [mm], angle [deg]) at the evaluated points.
    """
    if len(poly) < 2:
        return np.zeros(0), np.zeros(0)
    s, pts = resample(poly, step_mm)
    L = s[-1] if s.size else 0.0
    arm = min(arm_mm, L / 2.0)
    if arm < step_mm:
        return np.zeros(0), np.zeros(0)
    k = int(round(arm / step_mm))
    if len(pts) < 2 * k + 1:
        return np.zeros(0), np.zeros(0)
    a = pts[k:-k] - pts[:-2 * k]
    b = pts[2 * k:] - pts[k:-k]
    cos = (a * b).sum(1) / np.maximum(np.linalg.norm(a, axis=1) *
                                       np.linalg.norm(b, axis=1), 1e-12)
    return s[k:-k], np.degrees(np.arccos(np.clip(cos, -1.0, 1.0)))


def max_bend_deg(poly, arm_mm=DEFAULT_ARM_MM):
    """Largest direction change along the skeleton [deg] (0 for a straight track)."""
    _, ang = bend_profile(poly, arm_mm)
    return float(ang.max()) if ang.size else 0.0


def path_per_bin(poly, v_drift_cm_us, n_bins, drift_time_max_us, step_mm=1.0):
    """Centerline length [cm] inside each drift-time bin (z of the polyline -> time)."""
    out = np.zeros(n_bins)
    if len(poly) < 2:
        return out
    for a, b in zip(poly[:-1], poly[1:]):
        L = float(np.linalg.norm(b - a))
        if L <= 0:
            continue
        k = max(1, int(np.ceil(L / step_mm)))
        f = (np.arange(k) + 0.5) / k
        z = a[2] + f * (b[2] - a[2])
        t = z / (v_drift_cm_us * 10.0)
        idx = pc.bin_index(t, n_bins, drift_time_max_us)
        out += np.bincount(idx, minlength=n_bins) * (L / k / 10.0)
    return out


def add_track_skeleton(acc, drift_us, charge, dx_bins_cm):
    """Like LifetimeAccumulator.add_track, but dQ/dx = Q_bin / (path length in bin).

    Edge bins are dropped as in add_track; bins with < MIN_DX_CM of path are skipped
    (a sliver of track gives a wildly scattered ratio). Returns True if used.
    """
    idx = pc.bin_index(np.asarray(drift_us), acc.n_bins, acc.drift_time_max_us)
    q = np.bincount(idx, weights=np.asarray(charge, 'f8'), minlength=acc.n_bins)
    dx = np.asarray(dx_bins_cm, 'f8')
    used = False
    for i in range(1, acc.n_bins - 1):
        if q[i] > 0 and dx[i] >= MIN_DX_CM:
            acc._bins[i].append(acc.charge_scale * q[i] / dx[i])
            used = True
    if used:
        acc.n_tracks += 1
    return used
