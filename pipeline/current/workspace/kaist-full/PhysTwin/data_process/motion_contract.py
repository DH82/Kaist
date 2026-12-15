"""Versioned forward motion validity; original point columns never renumbered."""
import numpy as np
from scipy.spatial import cKDTree

SCHEMA = {"version": 2, "direction": "forward", "interval": "[t,t+1]",
          "array_layout": "T,N; last row false", "units": "meters",
          "point_identity": "column index persistent across frames"}

def forward_valid(vis):
    vis = np.asarray(vis, dtype=bool)
    out = np.zeros_like(vis)
    out[:-1] = vis[:-1] & vis[1:]
    return out

def legacy_backward_to_forward(mask):
    """Explicit adapter ONLY for legacy MANO backward masks, never object masks."""
    out = np.zeros_like(np.asarray(mask, dtype=bool))
    out[:-1] = mask[1:]
    return out

def frozen_motion_filter(points, vis, neighbor_dist=0.01, eligible=None):
    points = np.asarray(points)
    source = forward_valid(vis)
    if eligible is not None:
        source &= np.asarray(eligible, dtype=bool)[None, :]
    result = source.copy()
    for t in range(len(points)-1):
        ids = np.flatnonzero(source[t])
        if not len(ids): continue
        xyz = points[t, ids]
        if not np.isfinite(xyz).all():
            raise ValueError("Non-finite visible points in motion filter")
        motion = points[t+1, ids] - xyz
        # Every neighbour pair once (i < j). The search radius is padded, then the exact
        # strict "< neighbor_dist" test is applied (Open3D radius search is strict).
        i, j = cKDTree(xyz).query_pairs(neighbor_dist*(1+1e-9), output_type='ndarray').T
        near = np.linalg.norm(xyz[i]-xyz[j], axis=1) < neighbor_dist
        i, j = i[near], j[near]
        agree = np.linalg.norm(motion[i]-motion[j], axis=1) < neighbor_dist/2
        n = len(ids)
        # 1 + ...: each point is its own neighbour and agrees with itself.
        count = 1 + np.bincount(i, minlength=n) + np.bincount(j, minlength=n)
        same = 1 + np.bincount(i[agree], minlength=n) + np.bincount(j[agree], minlength=n)
        result[t, ids[(count < 5) | (same < .5*count)]] = False
    return result

def validate_motion(data, prefix):
    """Fail closed before committing a v2 forward-interval export."""
    if data.get('motion_schema') != SCHEMA:
        raise ValueError('Missing/incompatible motion schema; regenerate upstream tracking')
    points=np.asarray(data[prefix+'_points'])
    vis=np.asarray(data[prefix+'_visibilities'],dtype=bool)
    motion=np.asarray(data[prefix+'_motions_valid'],dtype=bool)
    if points.ndim != 3 or points.shape[-1] != 3 or points.shape[:2] != vis.shape or motion.shape != vis.shape:
        raise ValueError('Motion export dimensions do not match')
    if len(points)==0 or motion[-1].any() or (motion & ~forward_valid(vis)).any():
        raise ValueError('Motion validity is not a supported forward interval')
    if not np.isfinite(points[vis]).all():
        raise ValueError('Visible exported points contain non-finite coordinates')
    return True
