"""Batch simulation. Works on numpy or cupy: pass the array module as `xp`."""
import numpy as np

SHIFTS = [(dy, dx) for dy in (-1, 0, 1) for dx in (-1, 0, 1)]  # bit k = (dy+1)*3 + dx+1


def step(state, tables, xp):
    """state: (R,K,H,W) uint8 on a torus. tables: (R,512) uint8. One generation for all rules."""
    r, k, h, w = state.shape
    idx = xp.zeros(state.shape, dtype=xp.uint16)
    for bit, (dy, dx) in enumerate(SHIFTS):
        idx |= xp.roll(state, (-dy, -dx), axis=(2, 3)).astype(xp.uint16) << bit
    out = xp.take_along_axis(tables, idx.reshape(r, -1), axis=1)
    return out.reshape(state.shape)


def soups(rng, r, k, h, w, density, xp):
    """Random soups: density is a scalar or an (R,) array."""
    d = xp.asarray(density, dtype=xp.float32).reshape(-1, 1, 1, 1)
    u = xp.asarray(rng.random((r, k, h, w), dtype=np.float32))
    return (u < d).astype(xp.uint8)


def seeds(rng, r, k, h, w, size, density, xp):
    """Small random seeds centred on an empty torus."""
    s = np.zeros((r, k, h, w), np.uint8)
    y0, x0 = (h - size) // 2, (w - size) // 2
    s[:, :, y0:y0 + size, x0:x0 + size] = rng.random((r, k, size, size)) < density
    return xp.asarray(s)


def to_host(a, xp):
    return a if xp is np else a.get()
