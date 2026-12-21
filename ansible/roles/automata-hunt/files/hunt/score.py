"""Scoring: screen soups for activity, then hunt lone ships and long-lived seeds."""
import numpy as np

from .sim import seeds, soups, step, to_host


def screen(rng, tables, xp, size=64, steps=200, density=0.35):
    """Run one soup per rule. Returns per-rule dict arrays: final density and late activity.

    A rule passes when it neither dies nor floods: late density in 0.2%..30% and cells still change.
    """
    r = tables.shape[0]
    s = soups(rng, r, 1, size, size, density, xp)
    act = xp.zeros(r, dtype=xp.float32)
    n_act = 0
    for t in range(steps):
        nxt = step(s, tables, xp)
        if t >= steps - 50:
            act += (nxt != s).reshape(r, -1).mean(axis=1)
            n_act += 1
        s = nxt
    dens = to_host(s.reshape(r, -1).mean(axis=1), xp)
    act = to_host(act / n_act, xp)
    ok = (dens > 0.002) & (dens < 0.30) & (act > 0.0005)
    return {"density": dens, "activity": act, "ok": ok}


def _centre_shift(a):
    """Integer (dy, dx) roll that puts the circular centre of mass of `a` at the middle."""
    h, w = a.shape
    ys, xs = np.nonzero(a)
    if len(ys) == 0:
        return (0, 0)

    def circ(v, n):
        ang = v * 2 * np.pi / n
        return (np.arctan2(np.sin(ang).mean(), np.cos(ang).mean()) % (2 * np.pi)) * n / (2 * np.pi)

    return (h // 2 - int(round(circ(ys, h))), w // 2 - int(round(circ(xs, w))))


def _crop(a):
    ys, xs = np.nonzero(a)
    if len(ys) == 0:
        return None, (0, 0)
    y0, y1, x0, x1 = ys.min(), ys.max() + 1, xs.min(), xs.max() + 1
    return a[y0:y1, x0:x1], (int(y0), int(x0))


def translation(a, b):
    """If b is a pure translate of a (same cropped shape), return (dy, dx), else None."""
    ca, oa = _crop(a)
    cb, ob = _crop(b)
    if ca is None or cb is None or ca.shape != cb.shape or not np.array_equal(ca, cb):
        return None
    return (ob[0] - oa[0], ob[1] - oa[1])


def hunt_ships(rng, tables, xp, size=80, k=32, seed_size=8, density=0.5, warm=70, max_period=30,
               max_pop=80, max_dim=20, grow_cap=3000, long_steps=250):
    """For each rule, run k small seeds. Look for a lone ship at `warm` and report long-lived seeds.

    Returns a list (one dict per rule) with:
      ships: {(period, smaller |offset|, larger |offset|, ship id): count}   lone ships found (whole grid is one ship)
      long_life: longest step at which a seed with bounded population was still changing
      seeds_run: how many seeds ran
    A "lone ship" is a state that, after p steps, is the same pattern moved by (dy, dx) != (0, 0).
    """
    r = tables.shape[0]
    s = seeds(rng, r, k, size, size, seed_size, density, xp)
    results = [{"ships": {}, "long_life": 0, "seeds_run": k, "examples": {}} for _ in range(r)]
    pops = []
    found = np.zeros((r, k), bool)
    snap = None
    snap_pop = None
    for t in range(1, long_steps + 1):
        nxt = step(s, tables, xp)
        pop = to_host(nxt.reshape(r, k, -1).sum(axis=2), xp)
        pops.append(pop)
        s = nxt
        if t == warm:
            snap = to_host(s, xp)
            snap_pop = pop.copy()
        elif snap is not None and warm < t <= warm + max_period:
            cand = (pop == snap_pop) & (pop >= 3) & (pop <= max_pop) & ~found
            if cand.any():
                cur = None
                for ri, ki in zip(*np.nonzero(cand)):
                    if cur is None:
                        cur = to_host(s, xp)
                    shift = _centre_shift(snap[ri, ki])
                    a = np.roll(snap[ri, ki], shift, axis=(0, 1))
                    b = np.roll(cur[ri, ki], shift, axis=(0, 1))
                    d = translation(a, b)
                    if d is not None and d != (0, 0):
                        shape, _ = _crop(a)
                        if max(shape.shape) > max_dim:  # supported size bound for later stages
                            continue
                        found[ri, ki] = True
                        sid = ship_identity(to_host(tables[ri], xp), shape, t - warm)
                        key = (t - warm, *sorted((abs(d[0]), abs(d[1]))), sid)  # a rotation shares the entry
                        res = results[ri]
                        res["ships"][key] = res["ships"].get(key, 0) + 1
                        res["examples"].setdefault(key, (shape.copy(), (t - warm, d)))
    settle, unsettled = settle_times(np.stack(pops), grow_cap)
    for ri in range(r):
        done = np.where(unsettled[ri], 0, settle[ri])  # only seeds that settled count as long-lived
        results[ri]["long_life"] = int(done.max())
        results[ri]["long_life_seeds"] = int((done >= 100).sum())
        results[ri]["growers"] = int((np.stack(pops)[:, ri].max(axis=0) >= grow_cap).sum())
        results[ri]["unsettled_seeds"] = int(unsettled[ri].sum())
    return results


def settle_times(pops, grow_cap, window=90, max_p=30):
    """pops: (T,R,K) populations. Per seed, the step after which population is periodic.

    A seed is `unsettled` when no period up to max_p fits the last `window` steps, or when its
    population passed grow_cap (it is flooding, not a bounded structure). Unsettled seeds get T.
    """
    t_len = pops.shape[0]
    tail = pops[t_len - window:]
    best = np.zeros(pops.shape[1:], np.int32)
    for p in range(max_p, 0, -1):  # smallest period wins, so assign it last
        ok = (tail == pops[t_len - window - p:t_len - p]).all(axis=0)
        best = np.where(ok, p, best)
    unsettled = (best == 0) | (pops.max(axis=0) >= grow_cap)
    settle = np.full(pops.shape[1:], t_len, np.int32)
    for p in range(1, max_p + 1):
        sel = best == p
        if not sel.any():
            continue
        diff = pops[p:] != pops[:-p]  # (T-p,R,K): True where pop[t] != pop[t-p]
        idx = np.arange(1, t_len - p + 1)[:, None, None]
        last = np.where(diff, idx + p, 0).max(axis=0)
        settle = np.where(sel, last, settle)
    settle = np.where(unsettled, t_len, settle)
    return settle, unsettled


def _d4(a):
    out = []
    for k in range(4):
        r = np.rot90(a, k)
        out += [r, r.T]
    return out


def ship_identity(table, shape, period, grid=None):
    """Phase-independent id of a ship: the smallest D4-canonical cropped phase over one period.

    Two ships with the same period and move but different patterns get different ids.
    """
    grid = grid or max(48, 2 * (max(shape.shape) + period) + 8)
    g = np.zeros((grid, grid), np.uint8)
    y0, x0 = (grid - shape.shape[0]) // 2, (grid - shape.shape[1]) // 2
    g[y0:y0 + shape.shape[0], x0:x0 + shape.shape[1]] = shape
    cur = g[None, None]
    tab = np.asarray(table)[None]
    best = None
    for _ in range(period):
        crop, _ = _crop(cur[0, 0])
        for v in _d4(crop):
            key = (v.shape, v.tobytes())
            if best is None or key < best:
                best = key
        cur = step(cur, tab, np)
    return f"{best[0][0]}x{best[0][1]}-{best[1].hex()}"


def ship_speed(period, dy, dx):
    """(num, den, kind) with speed max(|dy|,|dx|)/period as c-fraction."""
    kind = "orthogonal" if min(dy, dx) == 0 else ("diagonal" if dy == dx else "oblique")
    return (max(dy, dx), period, kind)
